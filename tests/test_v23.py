# -*- coding: utf-8 -*-
"""v2.3.0 回归测试：测速分批（DNS 优先发布）、失败线路延长跳过、IPv6 优先、首个可用线路指标。

运行：python tests/test_v23.py
"""
from __future__ import annotations

import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import github_accelerator as ga  # noqa: E402
import routes as routes_mod  # noqa: E402


class _Base(unittest.TestCase):
    def setUp(self):
        self.logs: list[tuple[str, str]] = []
        self.routes = ga.Routes(lambda message, level="info": self.logs.append((level, message)))
        self.route = self.routes.route("github.com")
        self._saved = (ga.doh_query, ga.doh_query6, ga.seed_ips_for)
        ga.doh_query = lambda host: []
        ga.doh_query6 = lambda host: []
        ga.seed_ips_for = lambda host: []
        self.routes._rank = lambda *a, **k: None
        self.routes._background_refresh = lambda *a, **k: None
        self.addCleanup(self._restore)

    def _restore(self):
        ga.doh_query, ga.doh_query6, ga.seed_ips_for = self._saved

    def probe_recorder(self, status=200):
        """假探测：记录每一批被探测的候选，并把它们都算作连通。"""
        batches: list[list[str]] = []

        def probe(host, candidates, on_partial=None):
            batches.append(list(candidates))
            for ip in candidates:
                if on_partial:
                    on_partial([(ip, 0.1, status)])
            return [(ip, (0.1, status)) for ip in candidates]

        self.routes._probe_candidates = probe
        return batches


class StagedProbing(_Base):
    """DNS 给出的地址先探测、先发布；内置候选留到第二批。"""

    def test_dns_batch_is_probed_before_builtin_candidates(self):
        ga.doh_query = lambda host: ["10.0.0.1", "10.0.0.2"]
        ga.doh_query6 = lambda host: []
        ga.seed_ips_for = lambda host: ["10.0.1.1", "10.0.1.2", "10.0.0.1"]   # 与 DNS 重叠的那条不该重复探测
        batches = self.probe_recorder()
        self.routes.refresh(self.route)
        self.assertEqual(batches[0], ["10.0.0.1", "10.0.0.2"])
        self.assertEqual(batches[1], ["10.0.1.1", "10.0.1.2"])

    def test_ipv6_candidates_ride_along_second_batch(self):
        ga.doh_query = lambda host: ["10.0.0.1"]
        ga.doh_query6 = lambda host: ["2001:db8::1"]
        ga.seed_ips_for = lambda host: ["10.0.1.1"]
        batches = self.probe_recorder()
        self.routes.refresh(self.route)
        self.assertEqual(batches[0], ["10.0.0.1"])
        self.assertEqual(batches[1], ["2001:db8::1", "10.0.1.1"])
        v6 = next(line for line in self.route.ips if line.ip == "2001:db8::1")
        self.assertEqual(v6.rank, 0)          # 来自加密 DNS，属于权威地址

    def test_first_line_is_published_before_second_batch_finishes(self):
        """第一批探完就该有可用线路，并且已经记下「首个可用线路用时」。"""
        ga.doh_query = lambda host: ["10.0.0.1"]
        ga.seed_ips_for = lambda host: ["10.0.1.1"]
        seen: list[int] = []

        def probe(host, candidates, on_partial=None):
            if candidates and candidates[0] == "10.0.1.1":
                seen.append(len(self.route.ips))       # 第二批开跑时，第一批已经发布了
            for ip in candidates:
                if on_partial:
                    on_partial([(ip, 0.1, 200)])
            return [(ip, (0.1, 200)) for ip in candidates]

        self.routes._probe_candidates = probe
        self.routes.refresh(self.route)
        self.assertEqual(seen, [1])
        self.assertIsNotNone(self.routes.first_line_seconds)
        self.assertGreaterEqual(self.routes.first_line_seconds, 0.0)

    def test_first_line_metric_is_recorded_once(self):
        ga.doh_query = lambda host: ["10.0.0.1"]
        self.probe_recorder()
        self.routes.refresh(self.route)
        first = self.routes.first_line_seconds
        self.routes.refresh(self.route)
        self.assertEqual(self.routes.first_line_seconds, first)


class Ipv6Preference(unittest.TestCase):
    def _line(self, ip, score):
        line = ga.Line(ip, 0.1)
        line.score = score
        return line

    def test_ipv6_wins_when_almost_as_fast(self):
        v4 = self._line("10.0.0.1", 1.00)
        v6 = self._line("2001:db8::1", 1.02)       # 只慢 2%，在 5% 折让之内
        self.assertEqual(sorted([v4, v6], key=routes_mod._line_order)[0].ip, v6.ip)

    def test_ipv4_kept_when_ipv6_is_clearly_slower(self):
        v4 = self._line("10.0.0.1", 1.00)
        v6 = self._line("2001:db8::1", 1.10)       # 慢 10%，超出折让
        self.assertEqual(sorted([v4, v6], key=routes_mod._line_order)[0].ip, v4.ip)

    def test_unscored_lines_stay_last(self):
        v4 = self._line("10.0.0.1", 3.0)
        unknown = self._line("2001:db8::1", None)
        self.assertEqual(sorted([v4, unknown], key=routes_mod._line_order)[0].ip, v4.ip)

    def test_effective_score_only_discounts_ipv6(self):
        self.assertEqual(routes_mod._effective_score(self._line("10.0.0.1", 2.0)), 2.0)
        self.assertLess(routes_mod._effective_score(self._line("2001:db8::1", 2.0)), 2.0)
        self.assertIsNone(routes_mod._effective_score(self._line("2001:db8::1", None)))


class FailureEscalation(_Base):
    """连续失败的线路按倍数延长跳过时间，恢复连通后立即解除。"""

    def _remaining(self, ip):
        return self.route.cooldown[ip] - time.time()

    def test_cooldown_grows_with_consecutive_failures(self):
        ip = "10.0.9.9"
        spans = []
        for _ in range(5):
            self.routes.report_failure("github.com", ip)
            spans.append(self._remaining(ip))
        self.assertAlmostEqual(spans[0], routes_mod.COOLDOWN, delta=1.0)
        self.assertAlmostEqual(spans[1], routes_mod.COOLDOWN * 2, delta=1.0)
        self.assertAlmostEqual(spans[2], routes_mod.COOLDOWN * 4, delta=1.0)
        self.assertAlmostEqual(spans[-1], routes_mod.COOLDOWN_MAX, delta=1.0)

    def test_extended_skip_is_logged(self):
        self.routes.report_failure("github.com", "10.0.9.9")
        self.routes.report_failure("github.com", "10.0.9.9")
        levels = [level for level, message in self.logs if "连续失败" in message]
        self.assertIn("warn", levels)

    def test_successful_probe_clears_cooldown_and_strikes(self):
        ip = "10.0.9.9"
        self.routes.report_failure("github.com", ip)
        self.routes.report_failure("github.com", ip)
        self.assertIn(ip, self.route.cooldown)
        ga.doh_query = lambda host: [ip]           # 这次探测它通了
        self.probe_recorder()
        self.routes.refresh(self.route)
        self.assertNotIn(ip, self.route.cooldown)
        self.assertNotIn(ip, self.route.strikes)

    def test_other_lines_keep_their_own_count(self):
        self.routes.report_failure("github.com", "10.0.9.9")
        self.routes.report_failure("github.com", "10.0.9.9")
        self.routes.report_failure("github.com", "10.0.9.8")
        self.assertGreater(self._remaining("10.0.9.9"), self._remaining("10.0.9.8"))


if __name__ == "__main__":
    unittest.main()
