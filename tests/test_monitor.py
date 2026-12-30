#!/usr/bin/env python3
"""A 股价值监控云端精简版单元测试（覆盖升降档、跳空多档合并、去重、两日收盘重置、非交易日、主备重试切换与脱敏）。"""

from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import monitor  # noqa: E402


class TestCloudStockMonitor(unittest.TestCase):
    def setUp(self) -> None:
        self.config = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
        self.stocks_by_code = {s["code"]: s for s in self.config["stocks"]}
        self.shenhua = self.stocks_by_code["601088.SH"]
        self.yangtze = self.stocks_by_code["600900.SH"]
        self.youngor = self.stocks_by_code["600177.SH"]
        self.icbc = self.stocks_by_code["601398.SH"]
        self.cmb = self.stocks_by_code["600036.SH"]

    def test_no_local_proxy_or_lid_modules_present(self) -> None:
        self.assertFalse((ROOT / "proxy_lid_guard.py").exists())
        self.assertFalse((ROOT / "com.stockmonitor.ashare.plist").exists())

    def test_trading_calendar_skips_weekend_and_holiday(self) -> None:
        self.assertTrue(monitor.is_sse_trading_day(dt.date(2026, 12, 22), self.config))
        self.assertFalse(monitor.is_sse_trading_day(dt.date(2026, 12, 26), self.config))
        self.assertFalse(monitor.is_sse_trading_day(dt.date(2026, 10, 1), self.config))

    def test_independent_due_slots_by_tier(self) -> None:
        states = {
            "601088.SH": {"current_tier": 1},
            "600900.SH": {"current_tier": 2},
            "600177.SH": {"current_tier": 3},
            "601398.SH": {"current_tier": 1},
            "600036.SH": {"current_tier": 3},
        }
        stocks = self.config["stocks"]
        self.assertEqual(
            [s["code"] for s in monitor.due_stocks_for_slot(stocks, states, "09:30", self.config)],
            ["600177.SH", "600036.SH"],
        )
        self.assertEqual([s["code"] for s in monitor.due_stocks_for_slot(stocks, states, "10:00", self.config)], ["600900.SH"])
        self.assertEqual(
            [s["code"] for s in monitor.due_stocks_for_slot(stocks, states, "12:00", self.config)],
            ["601088.SH", "600900.SH", "601398.SH"],
        )
        self.assertEqual(monitor.due_stocks_for_slot(stocks, states, "12:30", self.config), [])
        self.assertEqual(
            [s["code"] for s in monitor.due_stocks_for_slot(stocks, states, "14:30", self.config)],
            ["600900.SH", "600177.SH", "600036.SH"],
        )
        self.assertEqual(monitor.due_stocks_for_slot(stocks, states, "15:00", self.config), [])
        self.assertEqual(
            [s["code"] for s in monitor.due_stocks_for_slot(stocks, states, "15:30", self.config)],
            ["601088.SH", "600900.SH", "600177.SH", "601398.SH", "600036.SH"],
        )

    def test_gap_down_tier1_to_tier3_merged(self) -> None:
        st = monitor._default_state_for_stock(self.shenhua)
        res = monitor.evaluate_price_update(
            self.shenhua, st, price=43.50, trade_date="2026-12-23", timestamp_bj="2026-12-23 12:00:00",
            is_close_check=False, config=self.config
        )
        self.assertEqual(res.new_state["current_tier"], 3)
        upgrades = [e for e in res.events if e["type"] == "tier_upgrade"]
        self.assertEqual(len(upgrades), 1)
        self.assertIn("档位 1 → 档位 3", upgrades[0]["message"])

    def test_downgrade_boundary_strictly_above_2pct_and_reset(self) -> None:
        st = monitor._default_state_for_stock(self.shenhua)
        st["current_tier"] = 3
        r1 = monitor.evaluate_price_update(
            self.shenhua, st, price=45.00, trade_date="2026-12-23", timestamp_bj="2026-12-23 14:30:00",
            is_close_check=True, config=self.config
        )
        self.assertEqual(r1.new_state["mid_recovery_streak"], 1)

        # 同日重复收盘检查不累加天数
        r1_verify = monitor.evaluate_price_update(
            self.shenhua, r1.new_state, price=45.00, trade_date="2026-12-23", timestamp_bj="2026-12-23 14:35:00",
            is_close_check=True, config=self.config
        )
        self.assertEqual(r1_verify.new_state["mid_recovery_streak"], 1)

        # 精确等于 44.88 清零
        r2 = monitor.evaluate_price_update(
            self.shenhua, r1_verify.new_state, price=44.88, trade_date="2026-12-24", timestamp_bj="2026-12-24 14:30:00",
            is_close_check=True, config=self.config
        )
        self.assertEqual(r2.new_state["mid_recovery_streak"], 0)
        self.assertEqual(r2.new_state["current_tier"], 3)

        r3 = monitor.evaluate_price_update(
            self.shenhua, r2.new_state, price=45.10, trade_date="2026-12-25", timestamp_bj="2026-12-25 14:30:00",
            is_close_check=True, config=self.config
        )
        r4 = monitor.evaluate_price_update(
            self.shenhua, r3.new_state, price=45.20, trade_date="2026-12-28", timestamp_bj="2026-12-28 14:30:00",
            is_close_check=True, config=self.config
        )
        self.assertEqual(r4.new_state["current_tier"], 2)

    def test_downgrade_tier3_directly_to_tier1(self) -> None:
        st = monitor._default_state_for_stock(self.yangtze)
        st["current_tier"] = 3
        r1 = monitor.evaluate_price_update(
            self.yangtze, st, price=29.60, trade_date="2026-12-23", timestamp_bj="2026-12-23 14:30:00",
            is_close_check=True, config=self.config
        )
        r2 = monitor.evaluate_price_update(
            self.yangtze, r1.new_state, price=29.80, trade_date="2026-12-24", timestamp_bj="2026-12-24 14:30:00",
            is_close_check=True, config=self.config
        )
        self.assertEqual(r2.new_state["current_tier"], 1)

    def test_alerts_merge_dedupe_and_two_day_recovery(self) -> None:
        st = monitor._default_state_for_stock(self.youngor)
        r1 = monitor.evaluate_price_update(
            self.youngor, st, price=7.10, trade_date="2026-12-23", timestamp_bj="2026-12-23 10:00:00",
            is_close_check=False, config=self.config, change_pct=-2.47
        )
        alert_evs = [e for e in r1.events if e["type"] == "alert_triggered"]
        self.assertEqual(len(alert_evs), 1)
        # 7.10 is in ideal buy zone [7.00, 7.50] AND <= pe_mos15 (7.11) -> 2 immediate messages
        self.assertEqual(len(r1.immediate_bark_messages), 2)
        self.assertIn("处于理想买入区间", r1.immediate_bark_messages[0])
        self.assertIn("-2.47%", r1.immediate_bark_messages[0])
        self.assertIn("低于合理价格均值", r1.immediate_bark_messages[0])
        self.assertNotIn("档位3", r1.immediate_bark_messages[0])
        self.assertIn("触及15%安全边际", r1.immediate_bark_messages[1])
        self.assertIn("PE法15%安全边际 7.11元", r1.immediate_bark_messages[1])

        r2 = monitor.evaluate_price_update(
            self.youngor, r1.new_state, price=7.08, trade_date="2026-12-23", timestamp_bj="2026-12-23 11:30:00",
            is_close_check=False, config=self.config, change_pct=-2.75
        )
        self.assertEqual(r2.immediate_bark_messages, [])

        # Break below buy_low -> 跌破理想买入区间 (L3 already active so no duplicate mos15 push)
        r2_below = monitor.evaluate_price_update(
            self.youngor, r2.new_state, price=6.80, trade_date="2026-12-23", timestamp_bj="2026-12-23 13:00:00",
            is_close_check=False, config=self.config, change_pct=-6.59
        )
        self.assertEqual(len(r2_below.immediate_bark_messages), 1)
        self.assertIn("跌破理想买入区间", r2_below.immediate_bark_messages[0])
        self.assertIn("-6.59%", r2_below.immediate_bark_messages[0])
        self.assertIn("低于合理价格均值", r2_below.immediate_bark_messages[0])

        r3 = monitor.evaluate_price_update(
            self.youngor, r2_below.new_state, price=9.35, trade_date="2026-12-24", timestamp_bj="2026-12-24 14:30:00",
            is_close_check=True, config=self.config, change_pct=3.10
        )
        r4 = monitor.evaluate_price_update(
            self.youngor, r3.new_state, price=9.40, trade_date="2026-12-25", timestamp_bj="2026-12-25 14:30:00",
            is_close_check=True, config=self.config, change_pct=0.53
        )
        self.assertFalse(r4.new_state["alerts_active"]["L1"])
        self.assertFalse(r4.new_state["alerts_active"]["L2"])
        self.assertFalse(r4.new_state["alerts_active"]["L3"])

    def test_retry_and_failover_with_transparent_notices(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = monitor.StockMonitorDB(Path(td) / "test.db")
            try:
                calls = {"p": 0}

                def flaky_primary(stock, timeout):
                    calls["p"] += 1
                    if calls["p"] == 1:
                        raise monitor.QuoteSourceError("temp timeout")
                    return monitor.QuoteResult(
                        code=stock["code"], price=51.08, prev_close=50.15, intraday_low=49.76,
                        source="eastmoney", quote_time="2026-12-22 12:00:00"
                    )

                def ok_backup(stock, timeout):
                    return monitor.QuoteResult(
                        code=stock["code"], price=51.08, prev_close=50.15, intraday_low=49.76,
                        source="sina", quote_time="2026-12-22 12:00:00"
                    )

                dsm = monitor.DataSourceManager(
                    db=db, fetchers={"eastmoney": flaky_primary, "sina": ok_backup},
                    retries_per_source=1, retry_backoff_seconds=0.0, fail_threshold=3
                )
                q, notices = dsm.fetch_with_failover(self.shenhua, "2026-12-22 12:00:00")
                self.assertIsNotNone(q)
                self.assertEqual(q.source, "eastmoney")
                self.assertAlmostEqual(q.change_pct, 1.85, places=2)
                self.assertTrue(any("重试成功" in n for n in notices))

                def always_fail(stock, timeout):
                    raise monitor.QuoteSourceError("502 bad gateway")

                dsm2 = monitor.DataSourceManager(
                    db=db, fetchers={"eastmoney": always_fail, "sina": ok_backup},
                    retries_per_source=1, retry_backoff_seconds=0.0, fail_threshold=3
                )
                for i in range(3):
                    q2, n2 = dsm2.fetch_with_failover(self.shenhua, f"2026-12-22 12:0{i}:00")
                    self.assertEqual(q2.source, "sina")
                    self.assertTrue(any("通道切换" in x for x in n2))
                    if i == 2:
                        self.assertTrue(any("连续失败 3 次" in x for x in n2))
            finally:
                db.close()

    def test_tencent_parser_and_three_source_failover_with_backoff(self) -> None:
        from unittest import mock

        sample_qt = (
            'v_sh600036="1~招商银行~600036~45.29~44.75~44.85~1005371~564883~440488~'
            '45.28~37~45.27~59~45.26~91~45.25~216~45.24~34~45.29~1581~45.30~3449~'
            '45.31~305~45.32~787~45.33~2962~~20261230161457~0.54~1.21~45.33~44.68~'
            '45.29/1005371/4537907851";'
        ).encode("gbk")

        class _QtResp:
            def read(self): return sample_qt
            def __enter__(self): return self
            def __exit__(self, *a): return False

        with mock.patch("urllib.request.urlopen", return_value=_QtResp()):
            q = monitor.fetch_quote_tencent(self.cmb, timeout=10)
        self.assertEqual(q.code, "600036.SH")
        self.assertEqual(q.source, "tencent")
        self.assertAlmostEqual(q.price, 45.29, places=2)
        self.assertAlmostEqual(q.prev_close, 44.75, places=2)
        self.assertAlmostEqual(q.intraday_low, 44.68, places=2)
        self.assertAlmostEqual(q.change_pct, 1.21, places=2)
        self.assertEqual(q.quote_time, "2026-12-30 16:14:57")

        # 3-source failover chain (sina -> tencent -> eastmoney) + retry backoff verification
        with tempfile.TemporaryDirectory() as td:
            db = monitor.StockMonitorDB(Path(td) / "test3.db")
            try:
                sleeps: list[float] = []

                def fail_src(name):
                    def _f(stock, timeout):
                        raise monitor.QuoteSourceError(f"{name} down")
                    return _f

                def ok_em(stock, timeout):
                    return monitor.QuoteResult(
                        stock["code"], 45.29, 44.75, 44.68, "eastmoney", "2026-12-30 14:00:00", 1.21
                    )

                dsm = monitor.DataSourceManager(
                    db=db,
                    fetchers={"sina": fail_src("sina"), "tencent": fail_src("tencent"), "eastmoney": ok_em},
                    primary="sina",
                    backup="tencent",
                    fallback_sources=["tencent", "eastmoney"],
                    retries_per_source=1,
                    retry_backoff_seconds=1.5,
                    sleep_fn=sleeps.append,
                )
                q3, notices3 = dsm.fetch_with_failover(self.cmb, "2026-12-30 14:00:00")
                self.assertIsNotNone(q3)
                self.assertEqual(q3.source, "eastmoney")
                self.assertEqual(sleeps, [1.5, 1.5])
                self.assertTrue(any("【通道切换】" in n and "eastmoney" in n for n in notices3))

                # All 3 sources fail -> 【全源均失败】
                sleeps.clear()
                dsm_all_fail = monitor.DataSourceManager(
                    db=db,
                    fetchers={
                        "sina": fail_src("sina"),
                        "tencent": fail_src("tencent"),
                        "eastmoney": fail_src("eastmoney"),
                    },
                    primary="sina",
                    backup="tencent",
                    fallback_sources=["tencent", "eastmoney"],
                    retries_per_source=1,
                    retry_backoff_seconds=1.5,
                    sleep_fn=sleeps.append,
                )
                q_none, notices_none = dsm_all_fail.fetch_with_failover(self.cmb, "2026-12-30 14:01:00")
                self.assertIsNone(q_none)
                self.assertEqual(sleeps, [1.5, 1.5, 1.5])
                self.assertTrue(any("【全源均失败】" in n for n in notices_none))
            finally:
                db.close()

    def test_mask_secrets(self) -> None:
        s = "Bark failed https://api.day.app/SecretKeyABC123/ and https://bark2.example.com/SecondSecretXYZ99/"
        masked = monitor.mask_secrets(
            s, extra_secrets=["SecretKeyABC123", "https://bark2.example.com/SecondSecretXYZ99"]
        )
        self.assertNotIn("SecretKeyABC123", masked)
        self.assertNotIn("SecondSecretXYZ99", masked)
        self.assertIn("***REDACTED***", masked)

    def test_tier1_cancels_daily_report_and_only_pushes_when_abs_change_ge_1pct(self) -> None:
        import os
        from unittest import mock

        class _Resp:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): return False

        sent_payloads: list[dict] = []

        def fake_urlopen(req, timeout=8):
            sent_payloads.append(json.loads(req.data.decode("utf-8")))
            return _Resp()

        # All 5 stocks explicitly set to Tier 1 (> fair_high):
        # 601088: +0.50% (no), 600900: -1.00% (push), 600177: +2.20% (push), 601398: +0.45% (no), 600036: +0.30% (no)
        quotes_map = {
            "601088.SH": monitor.QuoteResult("601088.SH", 50.25, 50.00, 49.90, "eastmoney", "2026-12-23 12:00:00", 0.50),
            "600900.SH": monitor.QuoteResult("600900.SH", 30.69, 31.00, 30.60, "eastmoney", "2026-12-23 12:00:00", -1.00),
            "600177.SH": monitor.QuoteResult("600177.SH", 9.71, 9.50, 9.48, "eastmoney", "2026-12-23 12:00:00", 2.20),
            "601398.SH": monitor.QuoteResult("601398.SH", 8.85, 8.81, 8.79, "eastmoney", "2026-12-23 12:00:00", 0.45),
            "600036.SH": monitor.QuoteResult("600036.SH", 48.00, 47.86, 47.80, "eastmoney", "2026-12-23 12:00:00", 0.30),
        }
        fetch = lambda stock, timeout: quotes_map[stock["code"]]

        with tempfile.TemporaryDirectory() as td, mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            old_env = {k: os.environ.get(k) for k in ("BARK_ENABLED", "BARK_KEY", "BARK_URL_2", "BARK_EXTRA_URLS")}
            os.environ["BARK_ENABLED"] = "true"
            os.environ["BARK_KEY"] = "FAKE_PRIMARY_KEY_111"
            os.environ.pop("BARK_URL_2", None)
            os.environ.pop("BARK_EXTRA_URLS", None)
            try:
                base = Path(td)
                db_init = monitor.StockMonitorDB(base / self.config["db_path"])
                init_states = db_init.load_or_init_states(self.config["stocks"], "2026-12-23 09:00:00")
                for code, st in init_states.items():
                    st["current_tier"] = 1
                    db_init.save_state(code, st, "2026-12-23 09:00:00")
                db_init.close()

                monitor.run_once(self.config, base, "12:00", dt.date(2026, 12, 23), dry_run=False, fetchers={"eastmoney": fetch, "sina": fetch})
                self.assertEqual(len(sent_payloads), 2)
                bodies = "\n".join(p["body"] for p in sent_payloads)
                self.assertNotIn("601088.SH", bodies)
                self.assertNotIn("601398.SH", bodies)
                self.assertNotIn("600036.SH", bodies)
                self.assertIn("600900.SH", bodies)
                self.assertIn("-1.00%", bodies)
                self.assertIn("600177.SH", bodies)
                self.assertIn("+2.20%", bodies)
                self.assertIn("高于合理价值区间", bodies)
                self.assertNotIn("档位1", bodies)

                # 12:30 and 14:30 silently skip when all stocks are Tier 1
                sent_payloads.clear()
                monitor.run_once(self.config, base, "12:30", dt.date(2026, 12, 23), dry_run=False, fetchers={"eastmoney": fetch, "sina": fetch})
                monitor.run_once(self.config, base, "14:30", dt.date(2026, 12, 23), dry_run=False, fetchers={"eastmoney": fetch, "sina": fetch})
                self.assertEqual(sent_payloads, [])
            finally:
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_split_1230_and_1430_reports_legacy_db_migration_and_multi_bark(self) -> None:
        import os
        import sqlite3
        from unittest import mock

        class _Resp:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): return False

        sent_urls: list[str] = []
        sent_payloads: list[dict] = []

        def fake_urlopen(req, timeout=8):
            sent_urls.append(req.full_url)
            sent_payloads.append(json.loads(req.data.decode("utf-8")))
            return _Resp()

        with tempfile.TemporaryDirectory() as td, mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            base = Path(td)
            db_path = base / self.config["db_path"]
            db_path.parent.mkdir(parents=True, exist_ok=True)
            # Create legacy quotes table WITHOUT change_pct column to verify seamless ALTER TABLE migration
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE stock_state (code TEXT PRIMARY KEY, state_json TEXT NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE quotes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, trade_date TEXT NOT NULL, slot_hm TEXT NOT NULL,
                    code TEXT NOT NULL, price REAL NOT NULL, prev_close REAL, intraday_low REAL,
                    source TEXT NOT NULL, quote_time TEXT NOT NULL, recorded_at TEXT NOT NULL
                );
                """
            )
            conn.commit()
            conn.close()

            # Initialize via StockMonitorDB -> triggers migration; set 601088 Tier 2, 600900 Tier 3, others Tier 1
            db = monitor.StockMonitorDB(db_path)
            states = db.load_or_init_states(self.config["stocks"], "2026-12-23 09:00:00")
            states["601088.SH"]["current_tier"] = 2
            states["600900.SH"]["current_tier"] = 3
            states["600177.SH"]["current_tier"] = 1
            states["601398.SH"]["current_tier"] = 1
            states["600036.SH"]["current_tier"] = 1
            for code, st in states.items():
                db.save_state(code, st, "2026-12-23 09:00:00")
            db.close()

            old_env = {k: os.environ.get(k) for k in ("BARK_ENABLED", "BARK_KEY", "BARK_SERVER_URL", "BARK_URL_2", "BARK_EXTRA_URLS")}
            os.environ["BARK_ENABLED"] = "true"
            os.environ["BARK_SERVER_URL"] = "https://api.day.app"
            os.environ["BARK_KEY"] = "PRIMARY_KEY_AAA"
            os.environ["BARK_URL_2"] = "https://bark2.example.com/SECOND_KEY_BBB"
            os.environ.pop("BARK_EXTRA_URLS", None)

            try:
                # Morning quotes (< 12:30): 09:30 (T3), 10:00 (T2), 12:00 (T1 + T2)
                def make_fetcher(slot_label: str, prices: dict[str, tuple[float, float]]):
                    def _f(stock, timeout):
                        p, pc = prices[stock["code"]]
                        return monitor.QuoteResult(stock["code"], p, pc, p - 0.1, "eastmoney", f"2026-12-23 {slot_label}:00")
                    return _f

                f0930 = make_fetcher("09:30", {"600900.SH": (25.50, 26.00)})
                f1000 = make_fetcher("10:00", {"601088.SH": (45.00, 46.00)})
                f1200 = make_fetcher(
                    "12:00",
                    {"601088.SH": (45.20, 46.00), "600177.SH": (9.52, 9.50), "601398.SH": (8.83, 8.81), "600036.SH": (47.50, 47.40)},
                )
                monitor.run_once(self.config, base, "09:30", dt.date(2026, 12, 23), fetchers={"eastmoney": f0930, "sina": f0930})
                monitor.run_once(self.config, base, "10:00", dt.date(2026, 12, 23), fetchers={"eastmoney": f1000, "sina": f1000})
                monitor.run_once(self.config, base, "12:00", dt.date(2026, 12, 23), fetchers={"eastmoney": f1200, "sina": f1200})

                # 12:30 midday report: sends to BOTH Bark targets, only < 12:30 data for Tier 2 & 3
                sent_urls.clear()
                sent_payloads.clear()
                monitor.run_once(self.config, base, "12:30", dt.date(2026, 12, 23))
                self.assertEqual(len(sent_urls), 2)
                self.assertIn("https://api.day.app/PRIMARY_KEY_AAA/", sent_urls)
                self.assertIn("https://bark2.example.com/SECOND_KEY_BBB/", sent_urls)
                midday_body = sent_payloads[0]["body"]
                self.assertIn("12:30前数据", midday_body)
                self.assertIn("处于合理价值区间", midday_body)
                self.assertIn("低于合理价格均值", midday_body)
                self.assertIn("09:30 25.50元(-1.92%)", midday_body)
                self.assertIn("10:00 45.00元(-2.17%)", midday_body)
                self.assertIn("12:00 45.20元(-1.74%)", midday_body)
                self.assertNotIn("600177.SH", midday_body)
                self.assertNotIn("601398.SH", midday_body)
                self.assertNotIn("600036.SH", midday_body)
                self.assertNotIn("档位", midday_body)

                # Afternoon quotes (>= 12:30): 13:00 (T3), 14:30 (T2 + T3 + 14:30 report)
                f1300 = make_fetcher("13:00", {"600900.SH": (25.80, 26.00)})
                f1430 = make_fetcher("14:30", {"601088.SH": (45.60, 46.00), "600900.SH": (25.90, 26.00)})
                monitor.run_once(self.config, base, "13:00", dt.date(2026, 12, 23), fetchers={"eastmoney": f1300, "sina": f1300})

                sent_urls.clear()
                sent_payloads.clear()
                monitor.run_once(self.config, base, "14:30", dt.date(2026, 12, 23), fetchers={"eastmoney": f1430, "sina": f1430})
                self.assertEqual(len(sent_urls), 2)
                aft_body = sent_payloads[0]["body"]
                self.assertIn("12:30后余下数据", aft_body)
                self.assertIn("13:00 25.80元(-0.77%)", aft_body)
                self.assertIn("14:30 25.90元(-0.38%)", aft_body)
                self.assertIn("14:30 45.60元(-0.87%)", aft_body)
                # Must NOT repeat morning slots already sent in 12:30 midday report
                self.assertNotIn("09:30", aft_body)
                self.assertNotIn("10:00", aft_body)
                self.assertNotIn("12:00", aft_body)
                self.assertNotIn("600177.SH", aft_body)
                self.assertNotIn("档位", aft_body)
            finally:
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_1430_not_close_check_and_1530_silent_close_check_no_push(self) -> None:
        import os
        from unittest import mock

        class _Resp:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): return False

        sent_payloads: list[dict] = []

        def fake_urlopen(req, timeout=8):
            sent_payloads.append(json.loads(req.data.decode("utf-8")))
            return _Resp()

        with tempfile.TemporaryDirectory() as td, mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            base = Path(td)
            db_path = base / self.config["db_path"]
            db = monitor.StockMonitorDB(db_path)
            states = db.load_or_init_states(self.config["stocks"], "2026-12-23 09:00:00")
            # 601088 Tier 2 with 1 prior close day above fair_high*1.02 (46*1.02=46.92) -> next close >= 47.50 downgrades to Tier 1
            states["601088.SH"]["current_tier"] = 2
            states["601088.SH"]["high_recovery_streak"] = 1
            states["601088.SH"]["last_close_date"] = "2026-12-22"
            # 600900 Tier 3 -> drops into ideal buy zone [22, 24] at 15:30 (normally triggers immediate Bark!)
            states["600900.SH"]["current_tier"] = 3
            states["600177.SH"]["current_tier"] = 1
            states["601398.SH"]["current_tier"] = 1
            states["600036.SH"]["current_tier"] = 1
            for code, st in states.items():
                db.save_state(code, st, "2026-12-23 09:00:00")
            db.close()

            old_env = {k: os.environ.get(k) for k in ("BARK_ENABLED", "BARK_KEY", "BARK_SERVER_URL", "BARK_URL_2", "BARK_EXTRA_URLS")}
            os.environ["BARK_ENABLED"] = "true"
            os.environ["BARK_SERVER_URL"] = "https://api.day.app"
            os.environ["BARK_KEY"] = "PRIMARY_KEY_AAA"
            os.environ.pop("BARK_URL_2", None)
            os.environ.pop("BARK_EXTRA_URLS", None)

            try:
                # 1) 14:30 fetch: 601088 at 47.50 (> 46.92) must NOT trigger close-check downgrade!
                def f1430(stock, timeout):
                    if stock["code"] == "601088.SH":
                        return monitor.QuoteResult("601088.SH", 47.50, 46.00, 46.20, "eastmoney", "2026-12-23 14:30:00", 3.26)
                    return monitor.QuoteResult("600900.SH", 25.00, 25.50, 24.90, "eastmoney", "2026-12-23 14:30:00", -1.96)

                monitor.run_once(self.config, base, "14:30", dt.date(2026, 12, 23), fetchers={"eastmoney": f1430, "sina": f1430})
                self.assertEqual(len(sent_payloads), 1)  # 14:30 afternoon report only

                db_mid = monitor.StockMonitorDB(db_path)
                st_after_1430 = db_mid.load_or_init_states(self.config["stocks"], "2026-12-23 14:31:00")
                db_mid.close()
                # Close check did NOT execute at 14:30
                self.assertEqual(st_after_1430["601088.SH"]["current_tier"], 2)
                self.assertEqual(st_after_1430["601088.SH"]["high_recovery_streak"], 1)
                self.assertEqual(st_after_1430["601088.SH"]["last_close_date"], "2026-12-22")

                # 2) 15:30 fetch (all 5 stocks above buy_high & mos15):
                #    triggers close-check downgrade (601088 Tier 2->1 with +3.26%) AND primary failover notice
                #    -> MUST send ZERO Bark pushes!
                sent_payloads.clear()

                def primary_fail(stock, timeout):
                    raise monitor.QuoteSourceError("simulated 502 at 15:30")

                def backup_1530(stock, timeout):
                    prices = {
                        "601088.SH": (47.50, 46.00, 3.26),
                        "600900.SH": (25.10, 25.50, -1.57),
                        "600177.SH": (9.50, 9.30, 2.15),
                        "601398.SH": (8.90, 8.80, 1.14),
                        "600036.SH": (47.20, 46.50, 1.51),
                    }
                    p, pc, pct = prices[stock["code"]]
                    return monitor.QuoteResult(stock["code"], p, pc, p - 0.1, "sina", "2026-12-23 15:00:00", pct)

                with mock.patch("time.sleep"):
                    monitor.run_once(
                        self.config, base, "15:30", dt.date(2026, 12, 23),
                        fetchers={"sina": primary_fail, "tencent": backup_1530, "eastmoney": primary_fail},
                    )
                self.assertEqual(sent_payloads, [], "Normal 15:30 close check (outside buy-zone/MOS15) must send ZERO Bark pushes")

                db_end = monitor.StockMonitorDB(db_path)
                st_after_1530 = db_end.load_or_init_states(self.config["stocks"], "2026-12-23 15:31:00")
                aft_window = db_end.get_quotes_by_date_window("2026-12-23", from_slot="12:30", to_slot="14:30")
                db_end.close()

                # Close-check state updates persisted accurately
                self.assertEqual(st_after_1530["601088.SH"]["current_tier"], 1)
                self.assertEqual(st_after_1530["601088.SH"]["high_recovery_streak"], 2)
                self.assertEqual(st_after_1530["601088.SH"]["last_close_date"], "2026-12-23")
                self.assertEqual(st_after_1530["601088.SH"]["last_close_price"], 47.5)
                self.assertEqual(st_after_1530["600900.SH"]["last_close_date"], "2026-12-23")
                self.assertEqual(st_after_1530["600900.SH"]["last_close_price"], 25.1)
                # 14:30 report window bounded by to_slot="14:30" never leaks 15:30 quotes
                for qlist in aft_window.values():
                    self.assertTrue(all(q["slot_hm"] <= "14:30" for q in qlist))
            finally:
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_1530_conditional_push_for_all_stocks_buy_zone_and_mos15(self) -> None:
        import os
        from unittest import mock

        class _Resp:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): return False

        sent_payloads: list[dict] = []

        def fake_urlopen(req, timeout=8):
            sent_payloads.append(json.loads(req.data.decode("utf-8")))
            return _Resp()

        with tempfile.TemporaryDirectory() as td, mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            base = Path(td)
            db_path = base / self.config["db_path"]
            db = monitor.StockMonitorDB(db_path)
            states = db.load_or_init_states(self.config["stocks"], "2026-12-25 09:00:00")
            # Scenario setup across all 5 stocks:
            # - 601088.SH (Tier 1): 12:00 above fair_high (50.00), 15:30 plunges to 34.50 (< buy_low 35 & <= pe_mos15 36.98) -> PUSH!
            states["601088.SH"]["current_tier"] = 1
            # - 600900.SH (Tier 3): 14:30 at 25.00 (not buy/mos15), 15:30 drops to 23.50 (in [22,24] & <= pe_mos15 23.58) -> PUSH!
            states["600900.SH"]["current_tier"] = 3
            # - 601398.SH (Tier 1): 12:00 at 8.80, 15:30 drops to 6.30 (in [6.05,6.40], > pb_mos15 6.21) -> PUSH (buy zone only)!
            states["601398.SH"]["current_tier"] = 1
            # - 600036.SH (Tier 3, already in_zone from yesterday -> 0 intraday immediate push today!):
            #   14:30 daily report quote at 39.50 (already in buy zone [37,40]), 15:30 at 37.50 -> NO PUSH (Clause 2: prior report quote hit)!
            states["600036.SH"]["current_tier"] = 3
            states["600036.SH"]["buy_zone_state"] = "in_zone"
            # - 600177.SH (Tier 3): 10:30 triggered immediate buy-zone push (7.30), 14:30 bounced to 7.60, 15:30 drops to 7.10 -> NO PUSH (Clause 2 & 3)!
            states["600177.SH"]["current_tier"] = 3
            for code, st in states.items():
                db.save_state(code, st, "2026-12-25 09:00:00")
            db.close()

            old_env = {k: os.environ.get(k) for k in ("BARK_ENABLED", "BARK_KEY", "BARK_SERVER_URL", "BARK_URL_2", "BARK_EXTRA_URLS")}
            os.environ["BARK_ENABLED"] = "true"
            os.environ["BARK_SERVER_URL"] = "https://api.day.app"
            os.environ["BARK_KEY"] = "PRIMARY_KEY_1530"
            os.environ.pop("BARK_URL_2", None)
            os.environ.pop("BARK_EXTRA_URLS", None)

            try:
                def make_fetcher(slot_hm: str, price_map: dict[str, tuple[float, float]]):
                    def _f(stock, timeout):
                        p, pc = price_map[stock["code"]]
                        return monitor.QuoteResult(stock["code"], p, pc, p - 0.1, "eastmoney", f"2026-12-25 {slot_hm}:00")
                    return _f

                # 10:30 (Tier 3: 600900, 600177, 600036): 600177 triggers intraday buy-zone push; 600036 already in_zone so no push
                f1030 = make_fetcher("10:30", {"600900.SH": (25.20, 25.50), "600177.SH": (7.30, 7.60), "600036.SH": (40.50, 41.00)})
                monitor.run_once(self.config, base, "10:30", dt.date(2026, 12, 25), fetchers={"eastmoney": f1030, "sina": f1030})
                # Note: 600036 went to 40.50 above buy_high (resetting buy_zone_state to none), let's make 14:30 put 600036 in buy zone without push:
                # Re-set 600036 buy_zone_state="in_zone" before 14:30 to specifically test Clause 2 alone (prior report quote in buy zone, zero intraday pushes!)
                db_fix = monitor.StockMonitorDB(db_path)
                st_fix = db_fix.load_or_init_states(self.config["stocks"], "2026-12-25 11:00:00")
                st_fix["600036.SH"]["buy_zone_state"] = "in_zone"
                db_fix.save_state("600036.SH", st_fix["600036.SH"], "2026-12-25 11:00:00")
                db_fix.close()

                # 12:00 (Tier 1: 601088, 601398): both above fair_high
                f1200 = make_fetcher("12:00", {"601088.SH": (50.00, 49.80), "601398.SH": (8.80, 8.78)})
                monitor.run_once(self.config, base, "12:00", dt.date(2026, 12, 25), fetchers={"eastmoney": f1200, "sina": f1200})

                # 14:30 (Tier 3: 600900=25.00, 600177=7.60, 600036=39.50 in buy zone -> appears in daily report, 0 immediate push for 600036)
                f1430 = make_fetcher("14:30", {"600900.SH": (25.00, 25.50), "600177.SH": (7.60, 7.60), "600036.SH": (39.50, 41.00)})
                monitor.run_once(self.config, base, "14:30", dt.date(2026, 12, 25), fetchers={"eastmoney": f1430, "sina": f1430})

                # Verify 600036 has NO intraday immediate push events in DB (so ONLY Clause 2 blocks it at 15:30)
                db_chk = monitor.StockMonitorDB(db_path)
                self.assertFalse(db_chk.has_today_buy_or_mos15_push("2026-12-25", "600036.SH"))
                self.assertTrue(db_chk.has_today_buy_or_mos15_push("2026-12-25", "600177.SH"))
                db_chk.close()

                # Now run 15:30 for ALL 5 stocks:
                sent_payloads.clear()
                f1530 = make_fetcher(
                    "15:30",
                    {
                        "601088.SH": (34.50, 49.80),  # below buy_low (35.0) & <= pe_mos15 (36.98) -> PUSH
                        "600900.SH": (23.50, 25.50),  # in [22.0, 24.0] & <= pe_mos15 (23.58) -> PUSH
                        "601398.SH": (6.30, 8.78),    # in [6.05, 6.40], > pb_mos15 (6.21) -> PUSH
                        "600036.SH": (37.50, 41.00),  # blocked by Clause 2 (14:30 report had 39.50 in buy zone) -> NO PUSH
                        "600177.SH": (7.10, 7.60),    # blocked by Clause 2 & 3 (10:30 had 7.30 + immediate push) -> NO PUSH
                    },
                )
                monitor.run_once(self.config, base, "15:30", dt.date(2026, 12, 25), fetchers={"eastmoney": f1530, "sina": f1530})

                self.assertEqual(len(sent_payloads), 3)
                by_code = {}
                for p in sent_payloads:
                    for code in ("601088.SH", "600900.SH", "601398.SH", "600036.SH", "600177.SH"):
                        if code in p["body"]:
                            by_code[code] = p["body"]

                self.assertEqual(set(by_code.keys()), {"601088.SH", "600900.SH", "601398.SH"})
                # 601088: 跌破理想买入区间 + PE法15%安全边际
                self.assertIn("跌破理想买入区间（下限 35.00元）", by_code["601088.SH"])
                self.assertIn("小于等于PE法15%安全边际 36.98元", by_code["601088.SH"])
                # 600900: 处于理想买入区间 + PE法15%安全边际
                self.assertIn("处于理想买入区间 [22.00, 24.00]", by_code["600900.SH"])
                self.assertIn("小于等于PE法15%安全边际 23.58元", by_code["600900.SH"])
                # 601398: 处于理想买入区间 only (6.30 > 6.21)
                self.assertIn("处于理想买入区间 [6.05, 6.40]", by_code["601398.SH"])
                self.assertNotIn("15%安全边际", by_code["601398.SH"])

                # Also verify Clause 3 standalone: a stock with an intraday push event but NO prior quote in buy zone
                # (e.g., manual replay of 15:30) does NOT double-push
                sent_payloads.clear()
                monitor.run_once(self.config, base, "15:30", dt.date(2026, 12, 25), fetchers={"eastmoney": f1530, "sina": f1530})
                self.assertEqual(sent_payloads, [])
            finally:
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_icbc_pb_mos15_and_valuation_tiers(self) -> None:
        self.assertEqual(self.icbc["code"], "601398.SH")
        self.assertEqual(self.icbc["name"], "工商银行")
        self.assertEqual(self.icbc["eastmoney_secid"], "1.601398")
        self.assertEqual(self.icbc["sina_symbol"], "sh601398")
        self.assertEqual(self.icbc["valuation_method"], "PB")
        self.assertEqual(
            monitor.get_level_thresholds(self.icbc),
            {"L1": 7.87, "L2": 6.40, "L3": 6.21, "L4": 6.05},
        )

        st = monitor._default_state_for_stock(self.icbc)
        # 8.83 > 7.87 -> stays Tier 1
        r0 = monitor.evaluate_price_update(
            self.icbc, st, price=8.83, trade_date="2026-12-24", timestamp_bj="2026-12-24 12:00:00",
            is_close_check=False, config=self.config, change_pct=0.23
        )
        self.assertEqual(r0.new_state["current_tier"], 1)
        self.assertEqual(r0.immediate_bark_messages, [])

        # 7.87 <= fair_high (7.87) and >= fair_mid (7.305) -> Tier 2, L1 triggered
        r1 = monitor.evaluate_price_update(
            self.icbc, r0.new_state, price=7.87, trade_date="2026-12-25", timestamp_bj="2026-12-25 12:00:00",
            is_close_check=False, config=self.config, change_pct=-1.50
        )
        self.assertEqual(r1.new_state["current_tier"], 2)
        self.assertTrue(r1.new_state["alerts_active"]["L1"])
        self.assertFalse(r1.new_state["alerts_active"]["L2"])

        # 6.21 <= pb_mos15 (6.21) & within [6.05, 6.40] -> Tier 3, L2+L3 triggered, immediate buy-zone + PB法 MOS15 pushes
        r2 = monitor.evaluate_price_update(
            self.icbc, r1.new_state, price=6.21, trade_date="2026-12-28", timestamp_bj="2026-12-28 10:00:00",
            is_close_check=False, config=self.config, change_pct=-3.12
        )
        self.assertEqual(r2.new_state["current_tier"], 3)
        self.assertTrue(r2.new_state["alerts_active"]["L2"])
        self.assertTrue(r2.new_state["alerts_active"]["L3"])
        self.assertFalse(r2.new_state["alerts_active"]["L4"])
        self.assertEqual(len(r2.immediate_bark_messages), 2)
        self.assertIn("处于理想买入区间 [6.05, 6.40]", r2.immediate_bark_messages[0])
        self.assertIn("低于合理价格均值", r2.immediate_bark_messages[0])
        self.assertIn("触及15%安全边际", r2.immediate_bark_messages[1])
        self.assertIn("PB法15%安全边际 6.21元", r2.immediate_bark_messages[1])

        # 6.04 < buy_low (6.05) -> L4 triggered, immediate breach push (L3 already active so no duplicate MOS15)
        r3 = monitor.evaluate_price_update(
            self.icbc, r2.new_state, price=6.04, trade_date="2026-12-28", timestamp_bj="2026-12-28 10:30:00",
            is_close_check=False, config=self.config, change_pct=-5.77
        )
        self.assertTrue(r3.new_state["alerts_active"]["L4"])
        self.assertEqual(len(r3.immediate_bark_messages), 1)
        self.assertIn("跌破理想买入区间（下限 6.05元）", r3.immediate_bark_messages[0])

        # Two consecutive closes strictly above 7.87 * 1.02 = 8.0274 -> auto-downgrade to Tier 1 & recover all alerts
        c1 = monitor.evaluate_price_update(
            self.icbc, r3.new_state, price=8.05, trade_date="2026-12-29", timestamp_bj="2026-12-29 15:30:00",
            is_close_check=True, config=self.config, change_pct=2.00
        )
        self.assertEqual(c1.new_state["current_tier"], 3)
        self.assertEqual(c1.new_state["high_recovery_streak"], 1)

        c2 = monitor.evaluate_price_update(
            self.icbc, c1.new_state, price=8.06, trade_date="2026-12-30", timestamp_bj="2026-12-30 15:30:00",
            is_close_check=True, config=self.config, change_pct=0.12
        )
        self.assertEqual(c2.new_state["current_tier"], 1)
        self.assertFalse(any(c2.new_state["alerts_active"].values()))

    def test_cmb_and_all_five_stocks_mos15_push_dedupe_and_recovery(self) -> None:
        import os
        from unittest import mock

        # 1) Verify CMB (600036.SH) exact config & default initial_tier=3 (43.80 < fair_mid 44.525)
        self.assertEqual(self.cmb["code"], "600036.SH")
        self.assertEqual(self.cmb["name"], "招商银行")
        self.assertEqual(self.cmb["eastmoney_secid"], "1.600036")
        self.assertEqual(self.cmb["sina_symbol"], "sh600036")
        self.assertEqual(self.cmb["fair_low"], 42.18)
        self.assertEqual(self.cmb["fair_high"], 46.87)
        self.assertEqual(self.cmb["fair_mid"], 44.525)
        self.assertEqual(self.cmb["buy_low"], 37.0)
        self.assertEqual(self.cmb["buy_high"], 40.0)
        self.assertEqual(self.cmb["pb_mos15"], 37.85)
        self.assertEqual(self.cmb["initial_tier"], 3)

        # 2) Verify ALL 5 stocks have exact 15% safety margin method & threshold and trigger/dedupe/recover cleanly
        expected_mos15 = {
            "601088.SH": ("PE法", 36.98),
            "600900.SH": ("PE法", 23.58),
            "600177.SH": ("PE法", 7.11),
            "601398.SH": ("PB法", 6.21),
            "600036.SH": ("PB法", 37.85),
        }
        self.assertEqual(set(self.stocks_by_code.keys()), set(expected_mos15.keys()))

        for code, (method_label, mos_price) in expected_mos15.items():
            stock = self.stocks_by_code[code]
            self.assertEqual(monitor.get_mos15_info(stock), (method_label, mos_price))

            # Step A: enter buy zone above mos_price -> ONLY buy-zone push (no MOS15 yet)
            st = monitor._default_state_for_stock(stock)
            above_mos = round((mos_price + float(stock["buy_high"])) / 2.0, 2)
            self.assertGreater(above_mos, mos_price)
            r_zone = monitor.evaluate_price_update(
                stock, st, price=above_mos, trade_date="2026-12-25", timestamp_bj="2026-12-25 10:00:00",
                is_close_check=False, config=self.config, change_pct=-1.20
            )
            self.assertEqual(len(r_zone.immediate_bark_messages), 1)
            self.assertIn("处于理想买入区间", r_zone.immediate_bark_messages[0])
            self.assertFalse(r_zone.new_state["alerts_active"]["L3"])

            # Step B: touch exact mos_price (<= mos15) -> triggers ONLY MOS15 push (buy zone already in_zone)
            r_mos = monitor.evaluate_price_update(
                stock, r_zone.new_state, price=mos_price, trade_date="2026-12-25", timestamp_bj="2026-12-25 10:30:00",
                is_close_check=False, config=self.config, change_pct=-2.50
            )
            self.assertTrue(r_mos.new_state["alerts_active"]["L3"])
            self.assertEqual(len(r_mos.immediate_bark_messages), 1)
            msg = r_mos.immediate_bark_messages[0]
            self.assertIn("【触及15%安全边际】", msg)
            self.assertIn(f"小于等于{method_label}15%安全边际 {mos_price:.2f}元", msg)
            self.assertIn("-2.50%", msg)
            self.assertIn("低于合理价格均值", msg)

            # Step C: repeat price <= mos_price -> deduplicated (0 messages)
            r_dup = monitor.evaluate_price_update(
                stock, r_mos.new_state, price=round(mos_price - 0.02, 2), trade_date="2026-12-25", timestamp_bj="2026-12-25 11:30:00",
                is_close_check=False, config=self.config, change_pct=-2.80
            )
            self.assertEqual(r_dup.immediate_bark_messages, [])

            # Step D: 2 consecutive closes strictly above mos_price * 1.02 -> L3 recovers, next hit re-pushes
            recover_price = round(mos_price * 1.025, 2)
            c1 = monitor.evaluate_price_update(
                stock, r_dup.new_state, price=recover_price, trade_date="2026-12-28", timestamp_bj="2026-12-28 15:30:00",
                is_close_check=True, config=self.config, change_pct=1.00
            )
            self.assertTrue(c1.new_state["alerts_active"]["L3"])
            c2 = monitor.evaluate_price_update(
                stock, c1.new_state, price=recover_price, trade_date="2026-12-29", timestamp_bj="2026-12-29 15:30:00",
                is_close_check=True, config=self.config, change_pct=0.50
            )
            self.assertFalse(c2.new_state["alerts_active"]["L3"])

            r_again = monitor.evaluate_price_update(
                stock, c2.new_state, price=round(mos_price - 0.01, 2), trade_date="2026-12-30", timestamp_bj="2026-12-30 10:30:00",
                is_close_check=False, config=self.config, change_pct=-3.00
            )
            self.assertTrue(any("【触及15%安全边际】" in m for m in r_again.immediate_bark_messages))

        # 3) End-to-end run_once Bark delivery check for CMB at 09:30 (Tier 3 default)
        class _Resp:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): return False

        sent_payloads: list[dict] = []

        def fake_urlopen(req, timeout=8):
            sent_payloads.append(json.loads(req.data.decode("utf-8")))
            return _Resp()

        with tempfile.TemporaryDirectory() as td, mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            old_env = {k: os.environ.get(k) for k in ("BARK_ENABLED", "BARK_KEY", "BARK_URL_2", "BARK_EXTRA_URLS")}
            os.environ["BARK_ENABLED"] = "true"
            os.environ["BARK_KEY"] = "FAKE_KEY_CMB"
            os.environ.pop("BARK_URL_2", None)
            os.environ.pop("BARK_EXTRA_URLS", None)
            try:
                base = Path(td)
                f0930 = lambda stock, timeout: monitor.QuoteResult(
                    stock["code"], 37.80, 39.00, 37.70, "eastmoney", "2026-12-25 09:30:00", -3.08
                )
                monitor.run_once(self.config, base, "09:30", dt.date(2026, 12, 25), fetchers={"eastmoney": f0930, "sina": f0930})
                self.assertEqual(len(sent_payloads), 2)
                self.assertIn("处于理想买入区间 [37.00, 40.00]", sent_payloads[0]["body"])
                self.assertIn("【触及15%安全边际】招商银行(600036.SH)", sent_payloads[1]["body"])
                self.assertIn("PB法15%安全边际 37.85元", sent_payloads[1]["body"])
            finally:
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
