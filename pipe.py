"""双向转发与被动测速（select + 非阻塞 socket + 背压）。

为什么保留 select 而不改成 asyncio：这里的调用方是「每个连接一个线程」的 HTTP 代理
（ProxyServer），握手拆分、被动测速、上游错误回调都发生在线程模型里。改成 asyncio 只有两条路：
把整个代理重写成单个事件循环（等于重写，且 TLS 握手拆分与背压逻辑要全部重来），
或者用 run_in_executor 把同步等待包一层（线程照旧存在，只是多了一层间接）。
当前实现已经做到「读写在 select 里由事件驱动、待写数据超过 PIPE_HIGH_WATER 就暂停读另一侧」，
大文件传输不会假死、空闲连接会自动回收，所以这里独立成模块只是为了可读性，不改变实现方式。

运行期设置（是否拆分、拆分策略、两段之间的等待）由调用方按参数传入。
"""
from __future__ import annotations

import collections
import select
import socket
import time

from config import METER_GAP, METER_MIN_ACTIVE, METER_MIN_BYTES
from handshake import HandshakeSplitter, note_split

class ConnMeter:
    """被动观测一条代理连接上「服务器 → 客户端」方向的实际下载速度，不产生任何额外流量。

    每段数据到达时记下时刻：相邻两段间隔超过 METER_GAP 视为一次停顿，这段停顿不计入耗时，停顿后的
    第一段也不计入字节数；其余各段用「上一段到这一段的时间差」作为这段数据的传输耗时。
    样本太小（小页面、小接口）时返回 None，避免误判。
    """

    __slots__ = ("last_at", "active", "size")

    def __init__(self):
        self.last_at: float | None = None
        self.active = 0.0          # 真正在传输的累计时间（秒）
        self.size = 0              # 这段时间内收到的字节数

    def feed(self, nbytes: int, now: float) -> None:
        if self.last_at is not None:
            gap = now - self.last_at
            if gap <= METER_GAP:
                self.active += gap
                self.size += nbytes
        self.last_at = now

    def speed(self) -> float | None:
        """观测到的单连接下载速度（KB/s）；样本不足返回 None。"""
        if self.size < METER_MIN_BYTES or self.active < METER_MIN_ACTIVE:
            return None
        return self.size / self.active / 1024


PIPE_HIGH_WATER = 1 << 20      # 某一侧待写数据超过这个量就暂停从另一侧读取（背压）


def pipe(client: socket.socket, upstream: socket.socket, split: bool, on_upstream_error=None,
         meter: ConnMeter | None = None, *, split_enabled: bool = True,
         strategy: str = "classic", split_delay: float = 0.0) -> None:
    """双向转发。仅在 split 且 split_enabled 时对「客户端 → 服务器」的 ClientHello 做记录拆分；meter 用于被动观测下载速度。

    split_enabled / strategy / split_delay 由调用方（主程序）按当前设置传入，界面切换后新建连接立刻生效。

    两端都设为非阻塞，待写数据放在队列里按可写事件分批写出：
    以前写用的是阻塞 sendall，客户端读得慢、上游发得快时会卡在「写客户端」上而不再读上游，
    两端缓冲区互相顶满，表现为大文件传输中途假死。现在读和写都由 select 驱动，并带背压。
    """
    splitter = HandshakeSplitter(strategy) if (split and split_enabled) else None
    for sock in (client, upstream):
        sock.setblocking(False)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)   # 收到多少就立刻转发多少，不攒包
        except OSError:
            pass
    socks = (client, upstream)
    other = {client: upstream, upstream: client}
    queues: dict[socket.socket, collections.deque] = {client: collections.deque(), upstream: collections.deque()}
    queued = {client: 0, upstream: 0}        # 每个方向待写出的字节数
    reading = {client: True, upstream: True}  # 这一侧还能不能继续读
    half_closed = {client: False, upstream: False}
    split_noted = False
    started = time.perf_counter()

    def failed(sock: socket.socket) -> None:
        if sock is upstream and on_upstream_error and time.perf_counter() - started < 15:
            on_upstream_error()              # 连接刚建立就被重置才算线路故障；空闲连接被对端回收不算

    while True:
        rlist = [s for s in socks if reading[s] and queued[other[s]] < PIPE_HIGH_WATER]
        wlist = [s for s in socks if queued[s] > 0]
        if not rlist and not wlist:
            return
        try:
            readable, writable, broken = select.select(rlist, wlist, socks, 600)
        except (OSError, ValueError):
            return
        if broken:
            for sock in broken:
                failed(sock)
            return
        if not readable and not writable:
            return                            # 600 秒没有任何数据：空闲连接，回收
        for sock in writable:
            # 写完一段后立刻继续写下一段，不必回到 select 再等一轮：省掉一次往返延迟
            while queues[sock]:
                chunk = queues[sock][0]
                try:
                    sent = sock.send(chunk)
                except (BlockingIOError, InterruptedError):
                    break
                except OSError:
                    failed(sock)
                    return
                if sent < len(chunk):
                    queues[sock][0] = chunk[sent:]
                else:
                    queues[sock].popleft()
                queued[sock] -= sent
            if queued[sock] <= 0 and not reading[other[sock]] and not half_closed[sock]:
                half_closed[sock] = True      # 对端已结束发送、我们这边也写完了：把写方向也关掉
                try:
                    sock.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
        for sock in readable:
            try:
                data = sock.recv(262144)
            except (BlockingIOError, InterruptedError):
                continue
            except OSError:                   # 上游被重置：通知线路表切换 IP
                failed(sock)
                return
            if not data:
                reading[sock] = False          # 对端关闭了发送方向：继续把已收到的数据写完
                if queued[other[sock]] <= 0 and not half_closed[other[sock]]:
                    half_closed[other[sock]] = True
                    try:
                        other[sock].shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
                continue
            target = other[sock]
            if sock is client and splitter is not None:
                parts = splitter.feed(data)
                if parts and not split_noted:
                    split_noted = True
                    note_split(len(parts) > 1)  # 记录这次连接的握手是否真的被拆开
                for i, part in enumerate(parts):
                    if i and split_delay:
                        time.sleep(split_delay)
                    queues[target].append(part)
                    queued[target] += len(part)
            else:
                queues[target].append(data)
                queued[target] += len(data)
            if sock is upstream and meter is not None:
                meter.feed(len(data), time.perf_counter())
