# -*- coding: utf-8 -*-
"""生成应用图标 assets/app.ico（纯标准库，不依赖 Pillow）。

图案：圆角方块（蓝色渐变）+ 白色向下箭头（下载/加速）。多尺寸 16/32/48/64/128/256，PNG 压缩后装入 ICO。
用法：python tools/make_icon.py [输出路径]
"""
import os
import struct
import sys
import zlib

SIZES = (16, 32, 48, 64, 128, 256)


def _png(width: int, height: int, pixels: bytes) -> bytes:
    """pixels: RGBA 行序，每行 width*4 字节。"""
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + pixels[y * width * 4:(y + 1) * width * 4] for y in range(height))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9))
            + chunk(b"IEND", b""))


def _in_rounded_rect(x: float, y: float, x0: float, y0: float, x1: float, y1: float, r: float) -> bool:
    if x < x0 or x > x1 or y < y0 or y > y1:
        return False
    cx = min(max(x, x0 + r), x1 - r)
    cy = min(max(y, y0 + r), y1 - r)
    return (x - cx) ** 2 + (y - cy) ** 2 <= r * r


def _in_polygon(x: float, y: float, pts) -> bool:
    inside = False
    n = len(pts)
    j = n - 1
    for i in range(n):
        xi, yi = pts[i]
        xj, yj = pts[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def render(size: int) -> bytes:
    """按尺寸直接绘制（不做缩放），返回 RGBA 字节。"""
    s = float(size)
    # 归一化坐标 0..1 后描述图形
    radius = 0.225
    # 向下箭头：竖杆 + 三角箭头（指向下方，代表下载/加速）
    shaft = ((0.365, 0.16), (0.365, 0.47), (0.635, 0.47), (0.635, 0.16))
    head = ((0.22, 0.50), (0.78, 0.50), (0.50, 0.84))
    # 顶部三条速度线（右侧偏上，表现“加速”）
    speed_bars = (
        ((0.13, 0.17), (0.24, 0.17), (0.24, 0.225), (0.13, 0.225)),
        ((0.10, 0.30), (0.24, 0.30), (0.24, 0.355), (0.10, 0.355)),
        ((0.13, 0.43), (0.24, 0.43), (0.24, 0.485), (0.13, 0.485)),
    )
    out = bytearray()
    for py in range(size):
        for px in range(size):
            x = (px + 0.5) / s
            y = (py + 0.5) / s
            # 圆角方块：上浅下深的蓝色渐变
            if not _in_rounded_rect(x, y, 0.03, 0.03, 0.97, 0.97, radius):
                # 边缘抗锯齿：对紧邻边界的像素做简单羽化
                if _in_rounded_rect(x, y, 0.005, 0.005, 0.995, 0.995, radius + 0.03):
                    alpha = 90
                    out += bytes((31, 111, 235, alpha))
                else:
                    out += b"\x00\x00\x00\x00"
                continue
            t = y
            r = int(47 * (1 - t) + 11 * t)
            g = int(129 * (1 - t) + 79 * t)
            b = int(247 * (1 - t) + 191 * t)
            # 顶部高光
            if y < 0.5:
                r = min(255, r + int(18 * (0.5 - y) * 2))
                g = min(255, g + int(22 * (0.5 - y) * 2))
            # 白色前景：箭头 + 速度线
            if _in_polygon(x, y, shaft) or _in_polygon(x, y, head) or any(_in_polygon(x, y, p) for p in speed_bars):
                out += bytes((255, 255, 255, 255))
            else:
                out += bytes((r, g, b, 255))
    return bytes(out)


def build_ico(path: str) -> None:
    images = []
    for size in SIZES:
        png = _png(size, size, render(size))
        images.append((size, png))
    header = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    entries = b""
    data = b""
    for size, png in images:
        dim = 0 if size >= 256 else size
        entries += struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(png), offset)
        offset += len(png)
        data += png
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(header + entries + data)


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets", "app.ico")
    build_ico(target)
    print("icon written:", target, os.path.getsize(target), "bytes")
