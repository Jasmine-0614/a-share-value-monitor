import datetime as dt
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

import trading_calendar

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = REPO_ROOT / "config.json"
BJ = ZoneInfo("Asia/Shanghai")


class _FakeHTTPResp:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self._body = body
        self.status = status

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeHTTPResp":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


class TestTradingCalendar(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_trading_cal_")
        self.tmp_dir = Path(self._tmp.name)
        self.cache_path = self.tmp_dir / "trading_calendar_cache.json"
        self.config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        # Forbid accidental real network access during unit tests
        self._urlopen_patcher = mock.patch(
            "urllib.request.urlopen",
            side_effect=AssertionError("Real network call forbidden in unit tests"),
        )
        self.mock_urlopen = self._urlopen_patcher.start()

    def tearDown(self) -> None:
        self._urlopen_patcher.stop()
        self._tmp.cleanup()

    def test_weekend_always_closed_even_without_network_or_makeup_workday(self) -> None:
        szse_called = {"n": 0}

        def fail_if_called(_):
            szse_called["n"] += 1
            raise AssertionError("Should not call network on weekend")

        # 2026-02-14 (Saturday) is a China makeup workday, but A-shares are ALWAYS closed!
        res = trading_calendar.resolve_trading_day(
            dt.date(2026, 2, 14),
            config=self.config,
            now_bj=dt.datetime(2026, 2, 14, 10, 0, tzinfo=BJ),
            cache_path=self.cache_path,
            szse_fetcher=fail_if_called,
            holiday_cn_fetcher=fail_if_called,
            live_index_fetcher=lambda: fail_if_called(None),
        )
        self.assertFalse(res.is_trading_day)
        self.assertEqual(res.source, "weekend")
        self.assertEqual(szse_called["n"], 0)
        self.assertFalse(self.cache_path.exists())

    def test_szse_primary_fetch_and_persistent_cache_hit(self) -> None:
        calls = {"szse": 0}

        def mock_szse(ym: str) -> dict[str, bool]:
            calls["szse"] += 1
            self.assertEqual(ym, "2027-02")
            return {
                "2027-02-05": False,  # Spring Festival holiday
                "2027-02-15": True,   # Trading day
            }

        now_bj = dt.datetime(2027, 2, 5, 9, 32, tzinfo=BJ)
        r1 = trading_calendar.resolve_trading_day(
            dt.date(2027, 2, 5),
            config=self.config,
            now_bj=now_bj,
            cache_path=self.cache_path,
            szse_fetcher=mock_szse,
        )
        self.assertFalse(r1.is_trading_day)
        self.assertEqual(r1.source, "szse_api")
        self.assertTrue(r1.cache_updated)
        self.assertTrue(self.cache_path.exists())
        self.assertEqual(calls["szse"], 1)

        # Second call within 14-day TTL hits local cache with 0 network calls
        r2 = trading_calendar.resolve_trading_day(
            dt.date(2027, 2, 15),
            config=self.config,
            now_bj=dt.datetime(2027, 2, 15, 9, 32, tzinfo=BJ),
            cache_path=self.cache_path,
            szse_fetcher=mock_szse,
        )
        self.assertTrue(r2.is_trading_day)
        self.assertEqual(r2.source, "szse_cache")
        self.assertFalse(r2.cache_updated)
        self.assertEqual(calls["szse"], 1)

    def test_szse_empty_or_error_falls_back_to_holiday_cn_and_caches_year(self) -> None:
        hcn_calls = {"n": 0}

        def mock_szse_empty(ym: str) -> dict[str, bool]:
            return {}  # Exchange hasn't published next month yet (like 2027-01 in Dec 2026)

        def mock_hcn(year: int) -> list[str]:
            hcn_calls["n"] += 1
            self.assertEqual(year, 2027)
            return ["2027-01-01", "2027-02-05", "2027-02-08"]

        # 2027-02-05 is NOT in config.json["sse_holidays"]["2027"], yet automatically detected as closed!
        r_holiday = trading_calendar.resolve_trading_day(
            dt.date(2027, 2, 5),
            config=self.config,
            now_bj=dt.datetime(2027, 2, 5, 9, 32, tzinfo=BJ),
            cache_path=self.cache_path,
            szse_fetcher=mock_szse_empty,
            holiday_cn_fetcher=mock_hcn,
            live_index_fetcher=lambda: {},
        )
        self.assertFalse(r_holiday.is_trading_day)
        self.assertEqual(r_holiday.source, "holiday_cn_api")
        self.assertTrue(r_holiday.cache_updated)
        self.assertEqual(hcn_calls["n"], 1)

        # Second check on 2027-02-08 hits holiday_cn_cache (SZSE still empty)
        r_cached = trading_calendar.resolve_trading_day(
            dt.date(2027, 2, 8),
            config=self.config,
            now_bj=dt.datetime(2027, 2, 8, 9, 32, tzinfo=BJ),
            cache_path=self.cache_path,
            szse_fetcher=mock_szse_empty,
            holiday_cn_fetcher=mock_hcn,
            live_index_fetcher=lambda: {},
        )
        self.assertFalse(r_cached.is_trading_day)
        self.assertEqual(r_cached.source, "holiday_cn_cache")
        self.assertEqual(hcn_calls["n"], 1)

    def test_live_index_cross_check_catches_special_exchange_only_closure(self) -> None:
        # Simulate rare Spring Festival Eve (除夕) or emergency exchange closure not in holiday-cn,
        # while SZSE API is temporarily unreachable and live sh000001 stays at previous trading day.
        def mock_szse_fail(ym: str) -> dict[str, bool]:
            raise RuntimeError("connection reset")

        def mock_hcn_open(year: int) -> list[str]:
            return ["2028-01-01"]  # Does not include 2028-01-25

        r_closed = trading_calendar.resolve_trading_day(
            dt.date(2028, 1, 25),
            config=self.config,
            now_bj=dt.datetime(2028, 1, 25, 9, 35, tzinfo=BJ),
            cache_path=self.cache_path,
            szse_fetcher=mock_szse_fail,
            holiday_cn_fetcher=mock_hcn_open,
            live_index_fetcher=lambda: {"sina_sh000001": "2028-01-24", "eastmoney_sh000001": "2028-01-24"},
        )
        self.assertFalse(r_closed.is_trading_day)
        self.assertEqual(r_closed.source, "live_index_override")

        # When live index HAS updated to today -> confirmed open!
        r_open = trading_calendar.resolve_trading_day(
            dt.date(2028, 1, 26),
            config=self.config,
            now_bj=dt.datetime(2028, 1, 26, 9, 35, tzinfo=BJ),
            cache_path=self.cache_path,
            szse_fetcher=mock_szse_fail,
            holiday_cn_fetcher=mock_hcn_open,
            live_index_fetcher=lambda: {"sina_sh000001": "2028-01-26"},
        )
        self.assertTrue(r_open.is_trading_day)
        self.assertIn("+live_index", r_open.source)

    def test_unpublished_future_year_uses_live_index_fallback(self) -> None:
        def fail(_):
            raise RuntimeError("not published yet")

        r_closed = trading_calendar.resolve_trading_day(
            dt.date(2029, 5, 1),
            config=self.config,
            now_bj=dt.datetime(2029, 5, 1, 10, 0, tzinfo=BJ),
            cache_path=self.cache_path,
            szse_fetcher=fail,
            holiday_cn_fetcher=fail,
            live_index_fetcher=lambda: {"sina_sh000001": "2029-04-30"},
        )
        self.assertFalse(r_closed.is_trading_day)
        self.assertEqual(r_closed.source, "live_index_fallback")

        r_open = trading_calendar.resolve_trading_day(
            dt.date(2029, 5, 4),
            config=self.config,
            now_bj=dt.datetime(2029, 5, 4, 10, 0, tzinfo=BJ),
            cache_path=self.cache_path,
            szse_fetcher=fail,
            holiday_cn_fetcher=fail,
            live_index_fetcher=lambda: {"eastmoney_sh000001": "2029-05-04"},
        )
        self.assertTrue(r_open.is_trading_day)
        self.assertEqual(r_open.source, "live_index_fallback")

    def test_total_outage_falls_back_to_stale_cache_then_config_then_weekday(self) -> None:
        def fail(_):
            raise RuntimeError("offline")

        # 1) Stale SZSE cache (>14 days old) still rescues offline check
        stale_cache = {
            "schema_version": 1,
            "szse_months": {
                "2027-10": {
                    "fetched_at_bj": "2027-09-01 10:00:00",
                    "days": {"2027-10-01": False},
                }
            },
            "holiday_cn_years": {},
        }
        self.cache_path.write_text(json.dumps(stale_cache), encoding="utf-8")
        r_stale = trading_calendar.resolve_trading_day(
            dt.date(2027, 10, 1),
            config=self.config,
            now_bj=dt.datetime(2027, 10, 1, 9, 20, tzinfo=BJ),  # before 09:28 live check
            cache_path=self.cache_path,
            szse_fetcher=fail,
            holiday_cn_fetcher=fail,
            live_index_fetcher=lambda: {},
        )
        self.assertFalse(r_stale.is_trading_day)
        self.assertEqual(r_stale.source, "szse_stale_cache")

        # 2) No cache for 2026-10-01 -> falls back to config.json sse_holidays
        r_cfg = trading_calendar.resolve_trading_day(
            dt.date(2026, 10, 1),
            config=self.config,
            now_bj=dt.datetime(2026, 10, 1, 9, 20, tzinfo=BJ),
            cache_path=self.cache_path,
            szse_fetcher=fail,
            holiday_cn_fetcher=fail,
            live_index_fetcher=lambda: {},
        )
        self.assertFalse(r_cfg.is_trading_day)
        self.assertEqual(r_cfg.source, "config_fallback")

        # 3) Future year 2030 with zero cache & total outage -> weekday default + warning
        r_def = trading_calendar.resolve_trading_day(
            dt.date(2030, 3, 12),
            config=self.config,
            now_bj=dt.datetime(2030, 3, 12, 9, 20, tzinfo=BJ),
            cache_path=self.cache_path,
            szse_fetcher=fail,
            holiday_cn_fetcher=fail,
            live_index_fetcher=lambda: {},
        )
        self.assertTrue(r_def.is_trading_day)
        self.assertEqual(r_def.source, "weekday_default_fallback")
        self.assertTrue(len(r_def.warnings) >= 1)

    def test_persist_cache_false_never_writes_or_mutates_cache_file(self) -> None:
        self.cache_path.write_text('{"schema_version":1,"szse_months":{},"holiday_cn_years":{}}\n', encoding="utf-8")
        before_hash = hashlib.sha256(self.cache_path.read_bytes()).hexdigest()

        r = trading_calendar.resolve_trading_day(
            dt.date(2027, 2, 5),
            config=self.config,
            now_bj=dt.datetime(2027, 2, 5, 10, 0, tzinfo=BJ),
            cache_path=self.cache_path,
            persist_cache=False,
            szse_fetcher=lambda ym: {"2027-02-05": False},
        )
        self.assertFalse(r.is_trading_day)
        self.assertFalse(r.cache_updated)
        self.assertEqual(hashlib.sha256(self.cache_path.read_bytes()).hexdigest(), before_hash)

    def test_http_parsers_and_retry_with_mocked_urlopen(self) -> None:
        # 1) fetch_szse_month retries once on ConnectionResetError then succeeds
        attempts = {"n": 0}

        def flaky_szse_urlopen(req, timeout=8):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise ConnectionResetError("Connection reset by peer")
            payload = {"data": [{"jyrq": "2027-01-01", "jybz": "0"}, {"jyrq": "2027-01-04", "jybz": "1"}]}
            return _FakeHTTPResp(json.dumps(payload).encode("utf-8"))

        self.mock_urlopen.side_effect = flaky_szse_urlopen
        days = trading_calendar.fetch_szse_month("2027-01", retries=1)
        self.assertEqual(days, {"2027-01-01": False, "2027-01-04": True})
        self.assertEqual(attempts["n"], 2)

        # 2) fetch_holiday_cn_year ignores weekend makeup workdays and keeps only Mon-Fri isOffDay=True
        hcn_payload = {
            "year": 2027,
            "days": [
                {"date": "2027-01-01", "isOffDay": True},   # Fri -> keep
                {"date": "2027-01-02", "isOffDay": True},   # Sat -> ignore (layer 0 handles weekends)
                {"date": "2027-02-14", "isOffDay": False},  # Sun makeup workday -> ignore
                {"date": "2027-02-05", "isOffDay": True},   # Fri -> keep
            ],
        }
        self.mock_urlopen.side_effect = lambda req, timeout=8: _FakeHTTPResp(json.dumps(hcn_payload).encode("utf-8"))
        wk_off = trading_calendar.fetch_holiday_cn_year(2027, retries=0)
        self.assertEqual(wk_off, ["2027-01-01", "2027-02-05"])

        # 3) fetch_live_index_dates parses both Sina (GBK) and Eastmoney (UNIX ts -> BJ date)
        ts_2027_01_04 = int(dt.datetime(2027, 1, 4, 10, 0, tzinfo=BJ).timestamp())

        def mock_index_urlopen(req, timeout=8):
            if "sinajs.cn" in req.full_url:
                sina_line = 'var hq_str_sh000001="上证指数,' + ",".join(["0"] * 29) + ',2027-01-04,10:00:00,00,";\n'
                return _FakeHTTPResp(sina_line.encode("gbk"))
            return _FakeHTTPResp(json.dumps({"data": {"f43": 360000, "f86": ts_2027_01_04}}).encode("utf-8"))

        self.mock_urlopen.side_effect = mock_index_urlopen
        dates = trading_calendar.fetch_live_index_dates()
        self.assertEqual(dates, {"sina_sh000001": "2027-01-04", "eastmoney_sh000001": "2027-01-04"})


if __name__ == "__main__":
    unittest.main()
