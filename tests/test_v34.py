# -*- coding: utf-8 -*-
"""v3.4.0 回归测试：首屏线路选择不再同步阻塞。

    python -m unittest tests.test_v34 -v
"""
from __future__ import annotations

import threading
import time
import unittest
from unittest import mock

import github_accelerator as ga


class FirstRequestFallback(unittest.TestCase):
    def test_returns_seed_immediately_while_refresh_runs_in_background(self):
        routes = ga.Routes(lambda *_a, **_k: None)
        route = routes.route("github.com")
        route.ips = []
        route.tested_at = 0.0
        started = threading.Event()

        def fake_refresh(_route, *_a, **_k):
            started.set()
            time.sleep(0.2)

        with mock.patch.object(routes, "_run_refresh", side_effect=fake_refresh), \
                mock.patch.object(ga, "seed_ips_for", return_value=["1.2.3.4"]):
            t0 = time.perf_counter()
            ip = routes.get_ip("github.com")
            elapsed = time.perf_counter() - t0
            self.assertEqual(ip, "1.2.3.4")
            self.assertLess(elapsed, 0.3, "首请求不应同步等待整轮 refresh")
            self.assertTrue(started.wait(1), "refresh 应转到后台线程启动")

    def test_probe_wait_is_not_the_old_fifteen_seconds(self):
        self.assertLessEqual(ga.PROBE_PATH_WAIT, 5.0)


if __name__ == "__main__":
    unittest.main()