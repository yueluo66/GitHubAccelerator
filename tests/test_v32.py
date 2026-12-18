# -*- coding: utf-8 -*-
"""v3.2.0 回归测试：GUI 冒烟模式。

在 Windows 桌面上真实创建一次界面与本地代理，1.2 秒后自动退出；用于发现
“进程能起但界面初始化/清理链路坏了”的问题。非 Windows 环境跳过。

    python -m unittest tests.test_v32 -v
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class GuiSelftest(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "GUI smoke 只在 Windows 桌面运行")
    def test_gui_selftest_exits_zero(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        proc = subprocess.run(
            [sys.executable, os.path.join(ROOT, "github_accelerator.py"),
             "--selftest-gui", "--port", str(port)],
            cwd=ROOT, capture_output=True, timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace")[-800:])


if __name__ == "__main__":
    unittest.main()