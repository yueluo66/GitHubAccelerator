"""TLS 握手记录拆分（从 github_accelerator.py 拆出的纯逻辑模块，不依赖任何第三方库）。

TLS 记录层本身不受完整性保护（握手消息的校验在 Finished 消息里，针对的是握手消息内容，
而不是记录的切分方式），所以按任意字节边界重切 ClientHello 对浏览器和服务器都是透明的合法行为。
三种切法：
  classic —— 切在 ClientHello 第一个字节之后（兼容性最好）
  sni     —— 切在 SNI 主机名字段开始处，把域名本身切进第二条记录
  multi   —— 在 SNI 前后各切一刀，拆成三条记录
"""
from __future__ import annotations

import threading

SPLIT_STRATEGIES = ("classic", "sni", "multi")

# 拆分效果统计：split = 成功拆成多条记录；intact = 启用拆分但没能拆开。
_split_stats = {"split": 0, "intact": 0}
_split_stats_lock = threading.Lock()


def note_split(split: bool) -> None:
    with _split_stats_lock:
        _split_stats["split" if split else "intact"] += 1


def split_stats() -> dict:
    with _split_stats_lock:
        return dict(_split_stats)


def reset_stats() -> None:
    with _split_stats_lock:
        _split_stats["split"] = _split_stats["intact"] = 0


def _client_hello_sni_range(payload: bytes) -> tuple[int, int] | None:
    """在 ClientHello（handshake 消息，类型 1）里定位 SNI 主机名的字节区间。

    返回的是「payload 内的偏移」，切分记录时直接使用。解析只接受结构完全对得上的报文：
    任何一处长度越界都返回 None，由调用方退回经典切法，绝不猜测偏移。
    """
    try:
        if not payload or payload[0] != 0x01:
            return None
        pos = 4                                       # handshake type(1) + length(3)
        if len(payload) < pos + 34:
            return None
        pos += 2 + 32                                 # legacy_version + random
        pos += 1 + payload[pos]                       # legacy_session_id
        if pos + 2 > len(payload):
            return None
        pos += 2 + int.from_bytes(payload[pos:pos + 2], "big")    # cipher_suites
        if pos + 1 > len(payload):
            return None
        pos += 1 + payload[pos]                       # compression_methods
        if pos + 2 > len(payload):
            return None
        end = min(len(payload), pos + 2 + int.from_bytes(payload[pos:pos + 2], "big"))
        pos += 2                                      # extensions
        while pos + 4 <= end:
            etype = int.from_bytes(payload[pos:pos + 2], "big")
            elen = int.from_bytes(payload[pos + 2:pos + 4], "big")
            body = pos + 4
            if body + elen > end:
                return None
            if etype == 0:                            # server_name
                p = body
                if p + 2 > body + elen:
                    return None
                stop = min(body + elen, p + 2 + int.from_bytes(payload[p:p + 2], "big"))
                p += 2
                while p + 3 <= stop:
                    ntype = payload[p]
                    nlen = int.from_bytes(payload[p + 1:p + 3], "big")
                    start, end_name = p + 3, p + 3 + nlen
                    if end_name > stop:
                        return None
                    if ntype == 0:
                        return (start, end_name)
                    p = end_name
                return None
            pos = body + elen
    except (IndexError, ValueError):
        return None
    return None


class HandshakeSplitter:
    """跟踪「客户端 → 服务器」方向的 TLS 记录流，把明文的 ClientHello 记录拆成多条记录。

    拆在哪一刀由策略决定：classic 切第一个字节，sni 切在 SNI 主机名开始处，multi 在 SNI 前后各切一刀。
    """

    def __init__(self, strategy: str = "", default: str = "classic"):
        chosen = (strategy or default or "classic").lower()
        self.strategy = chosen if chosen in SPLIT_STRATEGIES else "classic"
        self.skip = 0        # 上一条不完整记录还需要跳过的字节数
        self.pending = b""   # 第一条记录尚未收全时先缓存起来，收全后再拆分

    def _cut_points(self, payload: bytes) -> list[int]:
        """返回 ClientHello payload 上的切分点（不含 0 和末尾），保证严格递增且落在区间内。"""
        sni = _client_hello_sni_range(payload)
        if self.strategy == "sni" and sni:
            points = [sni[0]]
        elif self.strategy == "multi":
            if sni:
                # SNI 通常是最后一个扩展，主机名结尾正好是 payload 末尾；这时在主机名开始处切两刀
                # （间隔 1 字节），保证仍然拆成三条记录，而不是退化成两条。
                second = sni[1] if sni[1] < len(payload) else min(len(payload) - 1, sni[0] + 1)
                points = [sni[0], second]
            else:
                points = [len(payload) // 3, len(payload) * 2 // 3]
        else:
            points = [1]
        return sorted({p for p in points if 0 < p < len(payload)})

    @staticmethod
    def _records(version: bytes, payload: bytes, points: list[int]) -> list[bytes]:
        cuts = [0] + points + [len(payload)]
        out = []
        for start, stop in zip(cuts, cuts[1:]):
            if stop <= start:
                continue
            piece = payload[start:stop]
            out.append(b"\x16" + version + len(piece).to_bytes(2, "big") + piece)
        return out

    def feed(self, data: bytes) -> list[bytes]:
        data = self.pending + data
        self.pending = b""
        out: list[bytes] = []
        if self.skip:
            n = min(self.skip, len(data))
            out.append(data[:n])
            self.skip -= n
            data = data[n:]
            if not data:
                return out
        pos = 0
        while pos + 5 <= len(data) and data[pos] == 0x16:
            length = int.from_bytes(data[pos + 3:pos + 5], "big")
            end = pos + 5 + length
            if end > len(data):          # 记录尚未收全
                if pos == 0 and not out:
                    self.pending = data  # 开头这条就是 ClientHello：等收全，确保一定按记录拆开
                    return out
                out.append(data[pos:])
                self.skip = end - len(data)
                return out
            payload = data[pos + 5:end]
            version = data[pos + 1:pos + 3]
            if payload[:1] == b"\x01":   # handshake 类型 1 = ClientHello
                out.extend(self._records(version, payload, self._cut_points(payload)))
            else:
                out.append(data[pos:end])
            pos = end
        if pos < len(data):
            out.append(data[pos:])
        return out


def split_first_handshake(data: bytes, strategy: str = "", default: str = "classic") -> list[bytes]:
    return HandshakeSplitter(strategy, default).feed(data)
