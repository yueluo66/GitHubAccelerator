# -*- coding: utf-8 -*-
"""纯标准库的语句覆盖率统计工具（不依赖 coverage 包）。

用法（在项目根目录）：

    .venv\\Scripts\\python.exe tools\\coverage_run.py
    .venv\\Scripts\\python.exe tools\\coverage_run.py --out coverage-report.txt
    .venv\\Scripts\\python.exe tools\\coverage_run.py --include downloader_ui.py,transfer.py,installer.py

只统计项目根目录下的 .py 文件；tests/、tools/、.venv/、build/、dist/ 不计入。
统计口径是「可执行行」：来自编译后 code object 的行号表，不是物理行数。
"""
from __future__ import annotations

import argparse
import os
import sys
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TESTS = os.path.join(ROOT, "tests")
SKIP_DIRS = {"tests", "tools", ".venv", "build", "dist", "__pycache__"}


class LineCounter:
    """极简行覆盖收集器：只给项目根目录下的 .py 挂行事件。"""

    def __init__(self, root: str):
        self.root = os.path.normcase(os.path.abspath(root))
        self.counts: dict[tuple[str, int], int] = {}

    def _is_target(self, filename: str) -> bool:
        path = os.path.normcase(os.path.abspath(filename))
        if not path.startswith(self.root + os.sep) or not path.endswith(".py"):
            return False
        rel = os.path.relpath(path, self.root)
        parts = rel.split(os.sep)
        return len(parts) == 1 or parts[0] not in SKIP_DIRS

    def globaltrace(self, frame, event, _arg):
        if event == "call" and self._is_target(frame.f_code.co_filename):
            return self.localtrace
        return None

    def localtrace(self, frame, event, _arg):
        if event == "line":
            key = (os.path.normcase(os.path.abspath(frame.f_code.co_filename)), frame.f_lineno)
            self.counts[key] = self.counts.get(key, 0) + 1
        return self.localtrace


def executable_lines(path: str) -> set[int]:
    """编译源文件并展开所有嵌套 code object，得到可能执行的行号集合。"""
    with open(path, "rb") as fh:
        code = compile(fh.read(), path, "exec")
    lines: set[int] = set()
    stack = [code]
    while stack:
        current = stack.pop()
        for _start, _end, line in current.co_lines():
            if line:            # 0 是编译器的模块序言行，不对应源码
                lines.add(line)
        stack.extend(const for const in current.co_consts if hasattr(const, "co_lines"))
    return lines


def compress_ranges(numbers: list[int]) -> str:
    """把 [1,2,3,7,9,10] 压成 "1-3, 7, 9-10"。"""
    if not numbers:
        return ""
    parts: list[str] = []
    start = prev = numbers[0]
    for num in numbers[1:]:
        if num == prev + 1:
            prev = num
            continue
        parts.append(f"{start}-{prev}" if start != prev else str(start))
        start = prev = num
    parts.append(f"{start}-{prev}" if start != prev else str(start))
    return ", ".join(parts)


def run_tests() -> unittest.TestResult:
    sys.path.insert(0, ROOT)
    os.chdir(ROOT)
    suite = unittest.TestLoader().discover(TESTS, pattern="test_*.py")
    return unittest.TextTestRunner(verbosity=1).run(suite)


def collect_rows(paths: list[str], counts: dict[tuple[str, int], int]) -> list[dict]:
    rows: list[dict] = []
    for path in paths:
        lines = executable_lines(path)
        hit = {line for (filename, line), times in counts.items()
               if times and filename == os.path.normcase(os.path.abspath(path))}
        covered = lines & hit
        missing = sorted(lines - hit)
        rows.append({
            "name": os.path.basename(path),
            "total": len(lines),
            "covered": len(covered),
            "percent": (len(covered) * 100.0 / len(lines)) if lines else 100.0,
            "missing": missing,
        })
    return rows


def render(rows: list[dict]) -> str:
    width = max([len(row["name"]) for row in rows] + [4])
    lines = [f"{'模块':<{width}}  {'可执行':>6}  {'已覆盖':>6}  {'覆盖率':>7}", "-" * (width + 28)]
    for row in rows:
        lines.append(f"{row['name']:<{width}}  {row['total']:>6}  {row['covered']:>6}  "
                     f"{row['percent']:>6.1f}%")
    total = sum(row["total"] for row in rows)
    covered = sum(row["covered"] for row in rows)
    percent = (covered * 100.0 / total) if total else 100.0
    lines.append("-" * (width + 28))
    lines.append(f"{'合计':<{width}}  {total:>6}  {covered:>6}  {percent:>6.1f}%")
    lines.append("")
    lines.append("未覆盖行：")
    for row in rows:
        if row["missing"]:
            lines.append(f"  {row['name']}: {compress_ranges(row['missing'])}")
        else:
            lines.append(f"  {row['name']}: （无）")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="纯标准库语句覆盖率统计")
    parser.add_argument("--include", default="", help="只统计这些文件（逗号分隔的文件名）")
    parser.add_argument("--out", default="", help="把完整报告写入这个文件")
    args = parser.parse_args()

    names = sorted(name for name in os.listdir(ROOT)
                   if name.endswith(".py") and os.path.isfile(os.path.join(ROOT, name)))
    if args.include:
        wanted = {item.strip().lower() for item in args.include.split(",") if item.strip()}
        names = [name for name in names if name.lower() in wanted]
        if not names:
            print("没有匹配的文件：" + args.include)
            return 2

    counter = LineCounter(ROOT)
    started = time.time()
    old_trace = sys.gettrace()
    threading.settrace(counter.globaltrace)
    sys.settrace(counter.globaltrace)
    try:
        result = run_tests()
    finally:
        sys.settrace(old_trace)
        threading.settrace(None)
    elapsed = time.time() - started

    rows = collect_rows([os.path.join(ROOT, name) for name in names], counter.counts)
    report = render(rows)
    print()
    print(report)
    print()
    print(f"用时 {elapsed:.1f}s；测试结果：{'通过' if result.wasSuccessful() else '失败'}，"
          f"失败 {len(result.failures)}，错误 {len(result.errors)}")

    if args.out:
        with open(args.out, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(f"# 覆盖率报告（{time.strftime('%Y-%m-%d %H:%M:%S')}）\n\n")
            fh.write(report + "\n")
        print(f"报告已写入 {args.out}")
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())