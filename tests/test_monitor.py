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
        }
        stocks = self.config["stocks"]
        self.assertEqual([s["code"] for s in monitor.due_stocks_for_slot(stocks, states, "09:30", self.config)], ["600177.SH"])
        self.assertEqual([s["code"] for s in monitor.due_stocks_for_slot(stocks, states, "10:00", self.config)], ["600900.SH"])
        self.assertEqual(
            [s["code"] for s in monitor.due_stocks_for_slot(stocks, states, "12:00", self.config)],
            ["601088.SH", "600900.SH"],
        )
        self.assertEqual(
            [s["code"] for s in monitor.due_stocks_for_slot(stocks, states, "15:00", self.config)],
            ["600900.SH", "600177.SH"],
        )
        self.assertEqual([s["code"] for s in monitor.due_stocks_for_slot(stocks, states, "15:30", self.config)], ["600177.SH"])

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
            self.shenhua, st, price=45.00, trade_date="2026-12-23", timestamp_bj="2026-12-23 15:00:00",
            is_close_check=True, config=self.config
        )
        self.assertEqual(r1.new_state["mid_recovery_streak"], 1)

        # 15:30 同日核实不重复累加
        r1_verify = monitor.evaluate_price_update(
            self.shenhua, r1.new_state, price=45.00, trade_date="2026-12-23", timestamp_bj="2026-12-23 15:30:00",
            is_close_check=True, config=self.config
        )
        self.assertEqual(r1_verify.new_state["mid_recovery_streak"], 1)

        # 精确等于 44.88 清零
        r2 = monitor.evaluate_price_update(
            self.shenhua, r1_verify.new_state, price=44.88, trade_date="2026-12-24", timestamp_bj="2026-12-24 15:00:00",
            is_close_check=True, config=self.config
        )
        self.assertEqual(r2.new_state["mid_recovery_streak"], 0)
        self.assertEqual(r2.new_state["current_tier"], 3)

        r3 = monitor.evaluate_price_update(
            self.shenhua, r2.new_state, price=45.10, trade_date="2026-12-25", timestamp_bj="2026-12-25 15:00:00",
            is_close_check=True, config=self.config
        )
        r4 = monitor.evaluate_price_update(
            self.shenhua, r3.new_state, price=45.20, trade_date="2026-12-28", timestamp_bj="2026-12-28 15:00:00",
            is_close_check=True, config=self.config
        )
        self.assertEqual(r4.new_state["current_tier"], 2)

    def test_downgrade_tier3_directly_to_tier1(self) -> None:
        st = monitor._default_state_for_stock(self.yangtze)
        st["current_tier"] = 3
        r1 = monitor.evaluate_price_update(
            self.yangtze, st, price=29.60, trade_date="2026-12-23", timestamp_bj="2026-12-23 15:00:00",
            is_close_check=True, config=self.config
        )
        r2 = monitor.evaluate_price_update(
            self.yangtze, r1.new_state, price=29.80, trade_date="2026-12-24", timestamp_bj="2026-12-24 15:00:00",
            is_close_check=True, config=self.config
        )
        self.assertEqual(r2.new_state["current_tier"], 1)

    def test_alerts_merge_dedupe_and_two_day_recovery(self) -> None:
        st = monitor._default_state_for_stock(self.youngor)
        r1 = monitor.evaluate_price_update(
            self.youngor, st, price=7.10, trade_date="2026-12-23", timestamp_bj="2026-12-23 10:00:00",
            is_close_check=False, config=self.config
        )
        alert_evs = [e for e in r1.events if e["type"] == "alert_triggered"]
        self.assertEqual(len(alert_evs), 1)
        self.assertEqual(len(r1.immediate_bark_messages), 1)

        r2 = monitor.evaluate_price_update(
            self.youngor, r1.new_state, price=7.08, trade_date="2026-12-23", timestamp_bj="2026-12-23 11:30:00",
            is_close_check=False, config=self.config
        )
        self.assertEqual(r2.immediate_bark_messages, [])

        r3 = monitor.evaluate_price_update(
            self.youngor, r2.new_state, price=9.35, trade_date="2026-12-24", timestamp_bj="2026-12-24 15:00:00",
            is_close_check=True, config=self.config
        )
        r4 = monitor.evaluate_price_update(
            self.youngor, r3.new_state, price=9.40, trade_date="2026-12-25", timestamp_bj="2026-12-25 15:00:00",
            is_close_check=True, config=self.config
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
        s = "Bark failed https://api.day.app/SecretKeyABC123/"
        masked = monitor.mask_secrets(s, extra_secrets=["SecretKeyABC123"])
        self.assertNotIn("SecretKeyABC123", masked)
        self.assertIn("***REDACTED***", masked)


if __name__ == "__main__":
    unittest.main()
