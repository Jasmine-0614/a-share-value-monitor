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
        }
        stocks = self.config["stocks"]
        self.assertEqual([s["code"] for s in monitor.due_stocks_for_slot(stocks, states, "09:30", self.config)], ["600177.SH"])
        self.assertEqual([s["code"] for s in monitor.due_stocks_for_slot(stocks, states, "10:00", self.config)], ["600900.SH"])
        self.assertEqual(
            [s["code"] for s in monitor.due_stocks_for_slot(stocks, states, "12:00", self.config)],
            ["601088.SH", "600900.SH", "601398.SH"],
        )
        self.assertEqual(monitor.due_stocks_for_slot(stocks, states, "12:30", self.config), [])
        self.assertEqual(
            [s["code"] for s in monitor.due_stocks_for_slot(stocks, states, "14:30", self.config)],
            ["600900.SH", "600177.SH"],
        )
        self.assertEqual(monitor.due_stocks_for_slot(stocks, states, "15:00", self.config), [])
        self.assertEqual(
            [s["code"] for s in monitor.due_stocks_for_slot(stocks, states, "15:30", self.config)],
            ["600900.SH", "600177.SH"],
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
        self.assertEqual(len(r1.immediate_bark_messages), 1)
        self.assertIn("处于理想买入区间", r1.immediate_bark_messages[0])
        self.assertIn("-2.47%", r1.immediate_bark_messages[0])
        self.assertIn("低于合理价格均值", r1.immediate_bark_messages[0])
        self.assertNotIn("档位3", r1.immediate_bark_messages[0])

        r2 = monitor.evaluate_price_update(
            self.youngor, r1.new_state, price=7.08, trade_date="2026-12-23", timestamp_bj="2026-12-23 11:30:00",
            is_close_check=False, config=self.config, change_pct=-2.75
        )
        self.assertEqual(r2.immediate_bark_messages, [])

        # Break below buy_low -> 跌破理想买入区间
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
                    retries_per_source=1, fail_threshold=3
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
                    retries_per_source=1, fail_threshold=3
                )
                for i in range(3):
                    q2, n2 = dsm2.fetch_with_failover(self.shenhua, f"2026-12-22 12:0{i}:00")
                    self.assertEqual(q2.source, "sina")
                    self.assertTrue(any("通道切换" in x for x in n2))
                    if i == 2:
                        self.assertTrue(any("连续失败 3 次" in x for x in n2))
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

        # All 4 stocks remain Tier 1 (> fair_high):
        # 601088: +0.50% (no push), 600900: -1.00% (push), 600177: +2.20% (push), 601398: +0.45% (no push)
        quotes_map = {
            "601088.SH": monitor.QuoteResult("601088.SH", 50.25, 50.00, 49.90, "eastmoney", "2026-12-23 12:00:00", 0.50),
            "600900.SH": monitor.QuoteResult("600900.SH", 30.69, 31.00, 30.60, "eastmoney", "2026-12-23 12:00:00", -1.00),
            "600177.SH": monitor.QuoteResult("600177.SH", 9.71, 9.50, 9.48, "eastmoney", "2026-12-23 12:00:00", 2.20),
            "601398.SH": monitor.QuoteResult("601398.SH", 8.85, 8.81, 8.79, "eastmoney", "2026-12-23 12:00:00", 0.45),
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
                monitor.run_once(self.config, base, "12:00", dt.date(2026, 12, 23), dry_run=False, fetchers={"eastmoney": fetch, "sina": fetch})
                self.assertEqual(len(sent_payloads), 2)
                bodies = "\n".join(p["body"] for p in sent_payloads)
                self.assertNotIn("601088.SH", bodies)
                self.assertNotIn("601398.SH", bodies)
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

            # Initialize via StockMonitorDB -> triggers migration; set 601088 Tier 2, 600900 Tier 3, 600177 & 601398 Tier 1
            db = monitor.StockMonitorDB(db_path)
            states = db.load_or_init_states(self.config["stocks"], "2026-12-23 09:00:00")
            states["601088.SH"]["current_tier"] = 2
            states["600900.SH"]["current_tier"] = 3
            states["600177.SH"]["current_tier"] = 1
            states["601398.SH"]["current_tier"] = 1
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
                f1200 = make_fetcher("12:00", {"601088.SH": (45.20, 46.00), "600177.SH": (9.52, 9.50), "601398.SH": (8.83, 8.81)})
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
                self.assertNotIn("档位", midday_body)

                # Afternoon quotes (>= 12:30): 13:00 (T3), 14:30 (T2 + T3 + close check + 14:30 report)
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

                # 2) 15:30 fetch: triggers close-check downgrade (601088 Tier 2->1 with +3.26%),
                #    buy-zone entry (600900 -> 23.50), AND primary failover notice — MUST send ZERO Bark pushes!
                sent_payloads.clear()

                def primary_fail(stock, timeout):
                    raise monitor.QuoteSourceError("simulated 502 at 15:30")

                def backup_1530(stock, timeout):
                    if stock["code"] == "601088.SH":
                        return monitor.QuoteResult("601088.SH", 47.50, 46.00, 46.20, "sina", "2026-12-23 15:00:00", 3.26)
                    return monitor.QuoteResult("600900.SH", 23.50, 25.50, 23.40, "sina", "2026-12-23 15:00:00", -7.84)

                monitor.run_once(
                    self.config, base, "15:30", dt.date(2026, 12, 23),
                    fetchers={"eastmoney": primary_fail, "sina": backup_1530},
                )
                self.assertEqual(sent_payloads, [], "15:30 close-check slot must NEVER send any Bark push")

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
                self.assertEqual(st_after_1530["600900.SH"]["last_close_price"], 23.5)
                # 14:30 report window bounded by to_slot="14:30" never leaks 15:30 quotes
                for qlist in aft_window.values():
                    self.assertTrue(all(q["slot_hm"] <= "14:30" for q in qlist))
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

        # 6.21 <= pb_mos15 (6.21) & within [6.05, 6.40] -> Tier 3, L2+L3 triggered, immediate buy-zone push
        r2 = monitor.evaluate_price_update(
            self.icbc, r1.new_state, price=6.21, trade_date="2026-12-28", timestamp_bj="2026-12-28 10:00:00",
            is_close_check=False, config=self.config, change_pct=-3.12
        )
        self.assertEqual(r2.new_state["current_tier"], 3)
        self.assertTrue(r2.new_state["alerts_active"]["L2"])
        self.assertTrue(r2.new_state["alerts_active"]["L3"])
        self.assertFalse(r2.new_state["alerts_active"]["L4"])
        self.assertEqual(len(r2.immediate_bark_messages), 1)
        self.assertIn("处于理想买入区间 [6.05, 6.40]", r2.immediate_bark_messages[0])
        self.assertIn("低于合理价格均值", r2.immediate_bark_messages[0])

        # 6.04 < buy_low (6.05) -> L4 triggered, immediate breach push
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


if __name__ == "__main__":
    unittest.main()
