import datetime as dt
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

import gha_runner
import monitor
import trading_calendar

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "stock_monitor.yml"
CONFIG_PATH = REPO_ROOT / "config.json"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class _FakeHTTPResponse:
    def __init__(self, status: int = 200, body: bytes = b'{"code":200,"message":"success"}') -> None:
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


class TestGhaRunnerAndWorkflow(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_gha_monitor_")
        self.tmp_dir = Path(self._tmp.name)
        shutil.copy2(CONFIG_PATH, self.tmp_dir / "config.json")
        self.config = monitor.load_config(self.tmp_dir / "config.json")

        # Hard safety guard: forbid any unmocked real network call during tests.
        self._urlopen_patcher = mock.patch(
            "urllib.request.urlopen",
            side_effect=AssertionError("Real network call is forbidden in unit tests!"),
        )
        self.mock_urlopen = self._urlopen_patcher.start()

        # Isolate environment variables so local shell/VM env never leaks into tests.
        self._saved_env = {
            k: os.environ.get(k)
            for k in (
                "BARK_ENABLED",
                "BARK_SERVER_URL",
                "BARK_KEY",
                "BARK_URL_2",
                "BARK_SERVER_URL_2",
                "BARK_EXTRA_URLS",
                "GITHUB_STEP_SUMMARY",
            )
        }
        os.environ["BARK_ENABLED"] = "false"
        os.environ["BARK_SERVER_URL"] = "https://mock-bark.local"
        for k in ("BARK_KEY", "BARK_URL_2", "BARK_SERVER_URL_2", "BARK_EXTRA_URLS", "GITHUB_STEP_SUMMARY"):
            os.environ.pop(k, None)

    def _offline_calendar(self, day: dt.date, now_bj: dt.datetime) -> trading_calendar.TradingDayResult:
        return trading_calendar.resolve_trading_day(
            day,
            config=self.config,
            now_bj=now_bj,
            cache_path=None,
            allow_network=False,
            persist_cache=False,
        )

    def tearDown(self) -> None:
        self._urlopen_patcher.stop()
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        # Close any temporary file handlers attached to root logger pointing inside tmp_dir
        root = gha_runner.logging.getLogger()
        for h in list(root.handlers):
            if isinstance(h, gha_runner.logging.FileHandler):
                if str(self.tmp_dir.resolve()) in str(Path(h.baseFilename).resolve()):
                    root.removeHandler(h)
                    h.close()
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # 1. Timezone conversion, 9 independent UTC crons, & workflow YAML
    # ------------------------------------------------------------------
    def test_ten_independent_utc_crons_match_config_and_workflow_yaml(self) -> None:
        self.assertEqual(len(gha_runner.SCHEDULE_TO_SLOT), 10)
        self.assertEqual(set(gha_runner.SCHEDULE_TO_SLOT.values()), set(self.config["candidate_slots"]))

        # Verify UTC -> Asia/Shanghai conversion on both winter & summer weekdays (no DST in China)
        for sample_date in (dt.date(2026, 12, 22), dt.date(2026, 7, 15)):
            for cron_expr, expected_slot in gha_runner.SCHEDULE_TO_SLOT.items():
                parts = cron_expr.split()
                self.assertEqual(len(parts), 5)
                minute_s, hour_s, dom, month, dow = parts
                self.assertEqual((dom, month, dow), ("*", "*", "1-5"))
                # Must be single exact minute & hour (no comma lists / ranges)
                self.assertTrue(minute_s.isdigit(), f"Non-independent minute in {cron_expr}")
                self.assertTrue(hour_s.isdigit(), f"Non-independent hour in {cron_expr}")
                utc_dt = dt.datetime(
                    sample_date.year, sample_date.month, sample_date.day,
                    int(hour_s), int(minute_s), tzinfo=ZoneInfo("UTC"),
                )
                bj_dt = utc_dt.astimezone(ZoneInfo("Asia/Shanghai"))
                self.assertEqual(bj_dt.date(), sample_date, "Must not shift weekday across UTC midnight")
                self.assertEqual(bj_dt.strftime("%H:%M"), expected_slot)

        # Verify workflow YAML uses Cloudflare workflow_dispatch (no delayed native schedule block)
        # while retaining security/concurrency guardrails and all 10 slot options.
        wf_text = WORKFLOW_PATH.read_text(encoding="utf-8")
        yaml_crons = re.findall(r"-\s+cron:\s*'([^']+)'", wf_text)
        self.assertEqual(yaml_crons, [])
        self.assertNotIn("\n  schedule:\n", wf_text)
        self.assertIn("permissions:\n  contents: write", wf_text)
        self.assertIn("cancel-in-progress: false", wf_text)
        self.assertIn("GITHUB_EVENT_SCHEDULE: ${{ github.event.schedule }}", wf_text)
        self.assertIn("BARK_URL_2: ${{ secrets.BARK_URL_2 }}", wf_text)
        self.assertIn("steps.restore.outcome == 'success'", wf_text)
        self.assertIn("!(github.event_name == 'workflow_dispatch' && inputs.dry_run)", wf_text)

        # Verify workflow_dispatch slot options cover all 10 candidate slots
        for slot in self.config["candidate_slots"]:
            self.assertIn(f"- '{slot}'", wf_text)

    def test_cross_utc_midnight_derives_beijing_date_and_rejects_early(self) -> None:
        # 2026-12-21 16:30 UTC == 2026-12-22 00:30 Asia/Shanghai
        now_utc = dt.datetime(2026, 12, 21, 16, 30, 0, tzinfo=ZoneInfo("UTC"))
        dec = gha_runner.resolve_trigger(
            event_name="schedule",
            schedule_expr="30 1 * * 1-5",  # 09:30 CST
            manual_slot=None,
            manual_date=None,
            now_utc=now_utc,
            config=self.config,
        )
        self.assertEqual(dec.trade_date, dt.date(2026, 12, 22))
        self.assertEqual(dec.action, "skip")
        self.assertEqual(dec.reason, "early_trigger")

    # ------------------------------------------------------------------
    # 2. Staleness, early skew, unrecognized trigger, non-trading days
    # ------------------------------------------------------------------
    def test_intraday_and_stationary_staleness_boundaries(self) -> None:
        # Intraday 14:30 CST (06:30 UTC): 19m59s delay -> run; 20m01s delay -> stale_trigger
        ok_intraday = gha_runner.resolve_trigger(
            event_name="schedule",
            schedule_expr="30 6 * * 1-5",
            manual_slot=None,
            manual_date=None,
            now_utc=dt.datetime(2026, 12, 22, 6, 49, 59, tzinfo=ZoneInfo("UTC")),
            config=self.config,
        )
        self.assertEqual(ok_intraday.action, "run")
        self.assertEqual(ok_intraday.slot_hm, "14:30")

        late_intraday = gha_runner.resolve_trigger(
            event_name="schedule",
            schedule_expr="30 6 * * 1-5",
            manual_slot=None,
            manual_date=None,
            now_utc=dt.datetime(2026, 12, 22, 6, 50, 1, tzinfo=ZoneInfo("UTC")),
            config=self.config,
        )
        self.assertEqual(late_intraday.action, "skip")
        self.assertEqual(late_intraday.reason, "stale_trigger")

        # Stationary lunch-break 12:30 CST (04:30 UTC): 24m59s -> run; 25m01s -> stale_trigger
        ok_midday = gha_runner.resolve_trigger(
            event_name="schedule",
            schedule_expr="30 4 * * 1-5",
            manual_slot=None,
            manual_date=None,
            now_utc=dt.datetime(2026, 12, 22, 4, 54, 59, tzinfo=ZoneInfo("UTC")),
            config=self.config,
        )
        self.assertEqual(ok_midday.action, "run")
        self.assertEqual(ok_midday.slot_hm, "12:30")

        late_midday = gha_runner.resolve_trigger(
            event_name="schedule",
            schedule_expr="30 4 * * 1-5",
            manual_slot=None,
            manual_date=None,
            now_utc=dt.datetime(2026, 12, 22, 4, 55, 1, tzinfo=ZoneInfo("UTC")),
            config=self.config,
        )
        self.assertEqual(late_midday.action, "skip")
        self.assertEqual(late_midday.reason, "stale_trigger")

        # Post-close 15:30 CST (07:30 UTC): 59m59s -> run; 60m01s -> stale_trigger
        ok_close = gha_runner.resolve_trigger(
            event_name="schedule",
            schedule_expr="30 7 * * 1-5",
            manual_slot=None,
            manual_date=None,
            now_utc=dt.datetime(2026, 12, 22, 8, 29, 59, tzinfo=ZoneInfo("UTC")),
            config=self.config,
        )
        self.assertEqual(ok_close.action, "run")
        self.assertEqual(ok_close.slot_hm, "15:30")

        late_close = gha_runner.resolve_trigger(
            event_name="schedule",
            schedule_expr="30 7 * * 1-5",
            manual_slot=None,
            manual_date=None,
            now_utc=dt.datetime(2026, 12, 22, 8, 30, 1, tzinfo=ZoneInfo("UTC")),
            config=self.config,
        )
        self.assertEqual(late_close.action, "skip")
        self.assertEqual(late_close.reason, "stale_trigger")

        # Removed legacy 15:00 cron must still be rejected as unrecognized_schedule
        dec_removed = gha_runner.resolve_trigger(
            event_name="schedule",
            schedule_expr="0 7 * * 1-5",
            manual_slot=None,
            manual_date=None,
            now_utc=dt.datetime(2026, 12, 22, 7, 1, 0, tzinfo=ZoneInfo("UTC")),
            config=self.config,
        )
        self.assertEqual(dec_removed.action, "skip")
        self.assertEqual(dec_removed.reason, "unrecognized_schedule")

        # Early skew > 120s -> early_trigger
        early = gha_runner.resolve_trigger(
            event_name="schedule",
            schedule_expr="0 2 * * 1-5",
            manual_slot=None,
            manual_date=None,
            now_utc=dt.datetime(2026, 12, 22, 1, 57, 59, tzinfo=ZoneInfo("UTC")),
            config=self.config,
        )
        self.assertEqual(early.action, "skip")
        self.assertEqual(early.reason, "early_trigger")

    def test_stale_and_unrecognized_triggers_skip_without_mutating_db_or_notifying(self) -> None:
        fetch_calls = []

        def fake_fetch(stock, timeout):
            fetch_calls.append(stock["code"])
            return monitor.QuoteResult(stock["code"], 40.0, 41.0, 39.5, "eastmoney", "2026-12-22 10:15:00")

        # 1) Late 10:00 trigger arriving at 10:25 CST (02:25 UTC -> 1500s > 1200s)
        res_stale = gha_runner.execute_run(
            base_dir=self.tmp_dir,
            event_name="schedule",
            schedule_expr="0 2 * * 1-5",
            now_utc=dt.datetime(2026, 12, 22, 2, 25, 0, tzinfo=ZoneInfo("UTC")),
            run_id="run-stale-1",
            fetchers={"sina": fake_fetch, "tencent": fake_fetch, "eastmoney": fake_fetch},
        )
        self.assertEqual(res_stale["exit_code"], 0)
        self.assertEqual(res_stale["status"], "skipped_stale_trigger")
        self.assertEqual(fetch_calls, [])
        self.assertFalse((self.tmp_dir / "data" / "stock_monitor.db").exists())

        # 2) Unrecognized cron expression (e.g. old combined cron or empty string)
        for bad_expr in ("", "0 9 * * *", "0 2,4,5,6,7 * * 1-5"):
            res_bad = gha_runner.execute_run(
                base_dir=self.tmp_dir,
                event_name="schedule",
                schedule_expr=bad_expr,
                now_utc=dt.datetime(2026, 12, 22, 4, 1, 0, tzinfo=ZoneInfo("UTC")),
                run_id="run-bad-1",
                fetchers={"eastmoney": fake_fetch, "sina": fake_fetch},
            )
            self.assertEqual(res_bad["exit_code"], 0)
            self.assertEqual(res_bad["status"], "skipped_unrecognized_schedule")

        # Verify audit records exist in runner_state.json while completed_slots remains empty
        st = gha_runner.load_runner_state(self.tmp_dir / "data" / "runner_state.json")
        self.assertEqual(st["completed_slots"], {})
        self.assertEqual(len(st["recent_audit"]), 4)
        self.assertEqual(st["recent_audit"][0]["status"], "skipped_stale_trigger")
        self.assertEqual(st["recent_audit"][1]["status"], "skipped_unrecognized_schedule")

    def test_non_trading_day_and_invalid_manual_inputs(self) -> None:
        # Weekend (2026-12-26 Saturday) & SSE National Day holiday (2026-10-01)
        for d in (dt.date(2026, 12, 26), dt.date(2026, 10, 1)):
            res = gha_runner.execute_run(
                base_dir=self.tmp_dir,
                event_name="schedule",
                schedule_expr="0 4 * * 1-5",
                now_utc=dt.datetime(d.year, d.month, d.day, 4, 2, 0, tzinfo=ZoneInfo("UTC")),
            )
            self.assertEqual(res["exit_code"], 0)
            self.assertEqual(res["status"], "skipped_non_trading_day")
            self.assertFalse(res["state_dirty"])

        # Unsupported event type
        res_ev = gha_runner.execute_run(
            base_dir=self.tmp_dir,
            event_name="push",
            now_utc=dt.datetime(2026, 12, 22, 4, 1, 0, tzinfo=ZoneInfo("UTC")),
        )
        self.assertEqual(res_ev["exit_code"], 0)
        self.assertEqual(res_ev["status"], "skipped_unsupported_event")

        # Invalid manual slot / date -> exit_code 2
        res_bad_slot = gha_runner.execute_run(
            base_dir=self.tmp_dir,
            event_name="workflow_dispatch",
            manual_slot="08:00",
            manual_date="2026-12-22",
        )
        self.assertEqual(res_bad_slot["exit_code"], 2)
        self.assertEqual(res_bad_slot["reason"], "invalid_manual_slot")

        res_bad_date = gha_runner.execute_run(
            base_dir=self.tmp_dir,
            event_name="workflow_dispatch",
            manual_slot="12:00",
            manual_date="2026-13-40",
        )
        self.assertEqual(res_bad_date["exit_code"], 2)
        self.assertEqual(res_bad_date["reason"], "invalid_manual_date")

    # ------------------------------------------------------------------
    # 3. Deduplication (runner_state + SQLite fallback + force_rerun)
    # ------------------------------------------------------------------
    def test_dedup_prevents_duplicate_quotes_and_duplicate_bark_summary(self) -> None:
        bark_calls = []

        def fake_urlopen(req, timeout=8):
            bark_calls.append(json.loads(req.data.decode("utf-8")))
            return _FakeHTTPResponse(200)

        self.mock_urlopen.side_effect = fake_urlopen
        os.environ["BARK_ENABLED"] = "true"
        os.environ["BARK_KEY"] = "TEST_FAKE_BARK_SECRET_12345"

        fetch_calls = []

        def fake_fetch(stock, timeout):
            fetch_calls.append(stock["code"])
            return monitor.QuoteResult(stock["code"], 45.0, 45.0, 44.5, "eastmoney", "2026-12-22 12:00:10")

        # Run 12:00 once
        res1 = gha_runner.execute_run(
            base_dir=self.tmp_dir,
            event_name="schedule",
            schedule_expr="0 4 * * 1-5",  # 12:00 CST
            now_utc=dt.datetime(2026, 12, 22, 4, 2, 0, tzinfo=ZoneInfo("UTC")),
            run_id="run-1200-1",
            fetchers={"eastmoney": fake_fetch, "sina": fake_fetch},
            calendar_checker=self._offline_calendar,
        )
        n_due_1200 = sum(
            1
            for s in self.config["stocks"]
            if "12:00" in self.config["tier_schedules"][str(s.get("initial_tier", 1))]
        )
        self.assertEqual(res1["exit_code"], 0)
        self.assertEqual(res1["status"], "completed")
        self.assertEqual(len(fetch_calls), n_due_1200)

        # Duplicate 12:00 schedule trigger (even if force_rerun=True on schedule, schedule ignores force_rerun)
        res2 = gha_runner.execute_run(
            base_dir=self.tmp_dir,
            event_name="schedule",
            schedule_expr="0 4 * * 1-5",
            force_rerun=True,
            now_utc=dt.datetime(2026, 12, 22, 4, 5, 0, tzinfo=ZoneInfo("UTC")),
            run_id="run-1200-dup",
            fetchers={"eastmoney": fake_fetch, "sina": fake_fetch},
            calendar_checker=self._offline_calendar,
        )
        self.assertEqual(res2["exit_code"], 0)
        self.assertEqual(res2["status"], "skipped_duplicate")
        self.assertEqual(len(fetch_calls), n_due_1200)

        # SQLite fallback dedup: remove runner_state.json, verify 12:00 is still detected via quotes table
        (self.tmp_dir / "data" / "runner_state.json").unlink()
        res3 = gha_runner.execute_run(
            base_dir=self.tmp_dir,
            event_name="schedule",
            schedule_expr="0 4 * * 1-5",
            now_utc=dt.datetime(2026, 12, 22, 4, 6, 0, tzinfo=ZoneInfo("UTC")),
            run_id="run-1200-dup-sqlite",
            fetchers={"eastmoney": fake_fetch, "sina": fake_fetch},
            calendar_checker=self._offline_calendar,
        )
        self.assertEqual(res3["status"], "skipped_duplicate")
        self.assertIn("sqlite_quotes", res3["detail"])
        self.assertEqual(len(fetch_calls), n_due_1200)

        # Run 14:30 once -> sends 1 afternoon report Bark (601088 is Tier 2); duplicate 14:30 -> 0 extra Bark
        res_1430 = gha_runner.execute_run(
            base_dir=self.tmp_dir,
            event_name="schedule",
            schedule_expr="30 6 * * 1-5",  # 14:30 CST
            now_utc=dt.datetime(2026, 12, 22, 6, 33, 0, tzinfo=ZoneInfo("UTC")),
            run_id="run-1430-1",
            fetchers={"eastmoney": fake_fetch, "sina": fake_fetch},
            calendar_checker=self._offline_calendar,
        )
        self.assertEqual(res_1430["status"], "completed")
        self.assertEqual(len(bark_calls), 1)
        self.assertIn("StockMonitor 尾盘日报 2026-12-22 14:30", bark_calls[0]["title"])
        self.assertIn("处于合理价值区间", bark_calls[0]["body"])
        self.assertNotIn("档位", bark_calls[0]["body"])

        res_1430_dup = gha_runner.execute_run(
            base_dir=self.tmp_dir,
            event_name="schedule",
            schedule_expr="30 6 * * 1-5",
            now_utc=dt.datetime(2026, 12, 22, 6, 36, 0, tzinfo=ZoneInfo("UTC")),
            run_id="run-1430-dup",
            fetchers={"eastmoney": fake_fetch, "sina": fake_fetch},
            calendar_checker=self._offline_calendar,
        )
        self.assertEqual(res_1430_dup["status"], "skipped_duplicate")
        self.assertEqual(len(bark_calls), 1)

        # Explicit manual workflow_dispatch with force_rerun=True is allowed
        res_force = gha_runner.execute_run(
            base_dir=self.tmp_dir,
            event_name="workflow_dispatch",
            manual_slot="14:30",
            manual_date="2026-12-22",
            force_rerun=True,
            now_utc=dt.datetime(2026, 12, 22, 6, 38, 0, tzinfo=ZoneInfo("UTC")),
            run_id="run-1430-manual-force",
            fetchers={"eastmoney": fake_fetch, "sina": fake_fetch},
            calendar_checker=self._offline_calendar,
        )
        self.assertEqual(res_force["status"], "completed")
        self.assertEqual(len(bark_calls), 2)

    # ------------------------------------------------------------------
    # 4. Dry-run strict isolation (zero notifications, zero real state mutation)
    # ------------------------------------------------------------------
    def test_dry_run_sends_no_bark_and_does_not_mutate_real_db_or_state(self) -> None:
        # Prepare existing DB with Tier 2 stock and runner_state.json
        db_path = self.tmp_dir / "data" / "stock_monitor.db"
        db = monitor.StockMonitorDB(db_path)
        states = db.load_or_init_states(self.config["stocks"], "2026-12-22 09:00:00")
        states["601088.SH"]["current_tier"] = 2
        db.save_state("601088.SH", states["601088.SH"], "2026-12-22 09:00:00")
        db.close()

        state_path = self.tmp_dir / "data" / "runner_state.json"
        gha_runner.save_runner_state(state_path, gha_runner.default_runner_state(), dt.date(2026, 12, 22))

        db_hash_before = _sha256(db_path)
        state_hash_before = _sha256(state_path)

        os.environ["BARK_ENABLED"] = "true"
        os.environ["BARK_KEY"] = "FAKE_KEY_SHOULD_NOT_SEND"
        os.environ["BARK_URL_2"] = "https://bark2.local/FAKE_KEY_2"

        def fail_if_called(stock, timeout):
            raise AssertionError("Fetcher must not be called in dry-run")

        # 14:30 dry-run would fetch + trigger afternoon report if dry-run were broken!
        res = gha_runner.execute_run(
            base_dir=self.tmp_dir,
            event_name="workflow_dispatch",
            manual_slot="14:30",
            manual_date="2026-12-22",
            dry_run=True,
            now_utc=dt.datetime(2026, 12, 22, 6, 31, 0, tzinfo=ZoneInfo("UTC")),
            fetchers={"eastmoney": fail_if_called, "sina": fail_if_called},
            calendar_checker=self._offline_calendar,
        )
        self.assertEqual(res["exit_code"], 0)
        self.assertEqual(res["status"], "dry_run_completed")
        self.assertFalse(res["state_dirty"])
        self.assertEqual(self.mock_urlopen.call_count, 0)
        self.assertEqual(_sha256(db_path), db_hash_before)
        self.assertEqual(_sha256(state_path), state_hash_before)
        self.assertFalse((self.tmp_dir / "data" / trading_calendar.CALENDAR_CACHE_FILENAME).exists())
        # Ensure BARK_ENABLED restored to original value
        self.assertEqual(os.environ.get("BARK_ENABLED"), "true")

    # ------------------------------------------------------------------
    # 5. Private state-branch persistence, allowlist & concurrency conflict
    # ------------------------------------------------------------------
    def test_private_state_branch_bootstrap_restore_nochange_and_conflict(self) -> None:
        bare_remote = self.tmp_dir / "remote.git"
        subprocess.run(["git", "init", "--bare", str(bare_remote)], check=True, capture_output=True)

        # Workspace A (initial run)
        ws_a = self.tmp_dir / "ws_a"
        ws_a.mkdir()
        shutil.copy2(CONFIG_PATH, ws_a / "config.json")
        (ws_a / "data").mkdir()
        # Plant a forbidden secret file inside data/ and workspace root to ensure it is NEVER persisted
        (ws_a / ".env").write_text("BARK_KEY=DO_NOT_COMMIT\n", encoding="utf-8")
        (ws_a / "data" / ".env").write_text("BARK_KEY=DO_NOT_COMMIT_DATA\n", encoding="utf-8")
        (ws_a / "data" / "extra_temp.txt").write_text("should be ignored\n", encoding="utf-8")

        # First restore when monitor-state branch doesn't exist yet
        r0 = gha_runner.restore_state_from_branch(
            repo_dir=ws_a, remote=str(bare_remote), branch="monitor-state", data_dir=ws_a / "data"
        )
        self.assertFalse(r0["branch_existed"])
        self.assertFalse(r0["restored"])

        # Run a mocked live 12:00 execution that upgrades 中国神华 (601088.SH) to Tier 2 (price 45.0 <= 46.0)
        def fake_fetch(stock, timeout):
            prices = {"601088.SH": 45.0, "600900.SH": 30.5, "600177.SH": 9.3, "601398.SH": 8.83, "600036.SH": 43.80}
            return monitor.QuoteResult(stock["code"], prices[stock["code"]], 46.0, 44.8, "eastmoney", "2026-12-22 12:00:05")

        res = gha_runner.execute_run(
            base_dir=ws_a,
            event_name="schedule",
            schedule_expr="0 4 * * 1-5",  # 12:00 CST
            now_utc=dt.datetime(2026, 12, 22, 4, 1, 0, tzinfo=ZoneInfo("UTC")),
            run_id="run-ws-a-1",
            fetchers={"eastmoney": fake_fetch, "sina": fake_fetch},
            calendar_checker=self._offline_calendar,
        )
        self.assertEqual(res["exit_code"], 0)
        self.assertTrue(res["state_dirty"])

        # Dry-run save must NOT create branch or push anything
        dry_save = gha_runner.save_state_to_branch(
            repo_dir=ws_a, remote=str(bare_remote), branch="monitor-state", data_dir=ws_a / "data", dry_run=True
        )
        self.assertFalse(dry_save["pushed"])
        self.assertEqual(dry_save["reason"], "dry_run")
        ls_check = subprocess.run(
            ["git", "ls-remote", "--heads", str(bare_remote), "monitor-state"],
            capture_output=True, text=True, check=True,
        )
        self.assertEqual(ls_check.stdout.strip(), "")

        # Real save bootstraps orphan monitor-state branch with ONLY allowlisted files
        s1 = gha_runner.save_state_to_branch(
            repo_dir=ws_a, remote=str(bare_remote), branch="monitor-state", data_dir=ws_a / "data", dry_run=False
        )
        self.assertTrue(s1["pushed"])
        self.assertTrue(s1["branch_created"])
        self.assertEqual(set(s1["files"]), {"stock_monitor.db", "runner_state.json"})

        # Inspect tree on bare remote: MUST contain ONLY data/stock_monitor.db and data/runner_state.json
        tree = subprocess.run(
            ["git", "--git-dir", str(bare_remote), "ls-tree", "-r", "--name-only", "monitor-state"],
            capture_output=True, text=True, check=True,
        ).stdout.splitlines()
        self.assertEqual(set(tree), {"data/stock_monitor.db", "data/runner_state.json"})

        # Second save with no changes -> no new commit
        s_noop = gha_runner.save_state_to_branch(
            repo_dir=ws_a, remote=str(bare_remote), branch="monitor-state", data_dir=ws_a / "data", dry_run=False
        )
        self.assertFalse(s_noop["pushed"])
        self.assertEqual(s_noop["reason"], "no_changes")

        # Workspace B (fresh runner): restore and verify Tier 2 state + dedup ledger persisted!
        ws_b = self.tmp_dir / "ws_b"
        ws_b.mkdir()
        shutil.copy2(CONFIG_PATH, ws_b / "config.json")
        r1 = gha_runner.restore_state_from_branch(
            repo_dir=ws_b, remote=str(bare_remote), branch="monitor-state", data_dir=ws_b / "data"
        )
        self.assertTrue(r1["branch_existed"])
        self.assertTrue(r1["restored"])

        db_b = monitor.StockMonitorDB(ws_b / "data" / "stock_monitor.db")
        states_b = db_b.load_or_init_states(self.config["stocks"], "2026-12-22 15:00:00")
        db_b.close()
        self.assertEqual(states_b["601088.SH"]["current_tier"], 2)
        self.assertEqual(states_b["600900.SH"]["current_tier"], 1)
        self.assertEqual(states_b["601398.SH"]["current_tier"], 1)
        self.assertEqual(states_b["600036.SH"]["current_tier"], 3)

        # Simulate concurrent push conflict: verify non-fast-forward is rejected (no force overwrite!)
        stale_clone = self.tmp_dir / "stale_clone"
        subprocess.run(
            ["git", "clone", "--single-branch", "--branch", "monitor-state", str(bare_remote), str(stale_clone)],
            check=True, capture_output=True,
        )
        # Advance bare remote via ws_b updating runner_state.json
        st_b = gha_runner.load_runner_state(ws_b / "data" / "runner_state.json")
        st_b["recent_audit"].append({"timestamp_bj": "2026-12-22 15:00:01", "status": "concurrent_marker"})
        gha_runner.save_runner_state(ws_b / "data" / "runner_state.json", st_b, dt.date(2026, 12, 22))
        s2 = gha_runner.save_state_to_branch(
            repo_dir=ws_b, remote=str(bare_remote), branch="monitor-state", data_dir=ws_b / "data", dry_run=False
        )
        self.assertTrue(s2["pushed"])

        # Now try pushing from the stale clone without --force -> must fail with non-fast-forward
        subprocess.run(["git", "config", "user.name", "test"], cwd=stale_clone, check=True)
        subprocess.run(["git", "config", "user.email", "test@local"], cwd=stale_clone, check=True)
        (stale_clone / "data" / "runner_state.json").write_text('{"schema_version":1,"completed_slots":{},"recent_audit":[]}\n', encoding="utf-8")
        subprocess.run(["git", "add", "data"], cwd=stale_clone, check=True)
        subprocess.run(["git", "commit", "-m", "stale update"], cwd=stale_clone, check=True, capture_output=True)
        with self.assertRaises(gha_runner.StateSyncError):
            gha_runner._run_git(["push", "origin", "HEAD:refs/heads/monitor-state"], cwd=stale_clone, check=True)

    # ------------------------------------------------------------------
    # 6. Error paths: failover, dual-source failure, Bark failure, corrupt state, redaction
    # ------------------------------------------------------------------
    def test_failover_dual_source_failure_bark_failure_and_secret_redaction(self) -> None:
        fake_secret = "SUPER_SECRET_BARK_KEY_987654"
        os.environ["BARK_ENABLED"] = "true"
        os.environ["BARK_KEY"] = fake_secret

        bark_payloads = []
        bark_should_fail = {"flag": False}

        def fake_urlopen(req, timeout=8):
            if bark_should_fail["flag"]:
                raise urllib.error.HTTPError(
                    url=req.full_url, code=500, msg="Internal Error", hdrs=None, fp=io.BytesIO(b"fail")
                )
            bark_payloads.append(json.loads(req.data.decode("utf-8")))
            return _FakeHTTPResponse(200)

        self.mock_urlopen.side_effect = fake_urlopen

        # A) Primary fails -> backup succeeds -> failover notice sent & slot completes
        def primary_timeout(stock, timeout):
            raise TimeoutError(f"timeout leaking {fake_secret}")

        def backup_ok(stock, timeout):
            return monitor.QuoteResult(stock["code"], 47.0, 47.0, 46.5, "tencent", "2026-12-22 12:00:05")

        with mock.patch("time.sleep"):
            res_failover = gha_runner.execute_run(
                base_dir=self.tmp_dir,
                event_name="schedule",
                schedule_expr="0 4 * * 1-5",  # 12:00 CST
                now_utc=dt.datetime(2026, 12, 22, 4, 1, 0, tzinfo=ZoneInfo("UTC")),
                run_id="run-failover",
                fetchers={"sina": primary_timeout, "tencent": backup_ok, "eastmoney": primary_timeout},
                calendar_checker=self._offline_calendar,
            )
        self.assertEqual(res_failover["exit_code"], 0)
        self.assertEqual(res_failover["status"], "completed")
        n_due_1200 = sum(
            1
            for s in self.config["stocks"]
            if "12:00" in self.config["tier_schedules"][str(s.get("initial_tier", 1))]
        )
        fail_threshold = int(self.config["data_sources"]["consecutive_failure_alert_threshold"])
        expected_consec = max(0, n_due_1200 - fail_threshold + 1)
        self.assertEqual(len(bark_payloads), n_due_1200 + expected_consec)
        failover_msgs = [p["body"] for p in bark_payloads if "【通道切换】" in p["body"]]
        consec_msgs = [p["body"] for p in bark_payloads if "【数据源异常】" in p["body"]]
        self.assertEqual(len(failover_msgs), n_due_1200)
        self.assertEqual(len(consec_msgs), expected_consec)
        for p in bark_payloads:
            self.assertNotIn(fake_secret, p["body"])
            self.assertIn("***REDACTED***", p["body"])

        # B) All-source failure on next trading day -> returns exit_code 1, persists source_health, does NOT lock slot
        def both_fail(stock, timeout):
            raise ConnectionError(f"conn refused {fake_secret}")

        with mock.patch("time.sleep"):
            res_dual = gha_runner.execute_run(
                base_dir=self.tmp_dir,
                event_name="schedule",
                schedule_expr="0 4 * * 1-5",  # 2026-12-23 12:00 CST
                now_utc=dt.datetime(2026, 12, 23, 4, 1, 0, tzinfo=ZoneInfo("UTC")),
                run_id="run-dual-fail",
                fetchers={"sina": both_fail, "tencent": both_fail, "eastmoney": both_fail},
                calendar_checker=self._offline_calendar,
            )
        self.assertEqual(res_dual["exit_code"], 1)
        self.assertEqual(res_dual["status"], "failed_dual_source")
        self.assertEqual(res_dual["dual_source_failures"], n_due_1200)
        self.assertTrue(res_dual["state_dirty"])

        # Slot 2026-12-23|12:00 must NOT be locked in completed_slots so retry is allowed
        st = gha_runner.load_runner_state(self.tmp_dir / "data" / "runner_state.json")
        self.assertNotIn("2026-12-23|12:00", st["completed_slots"])

        # Verify source_health persisted failure counts & redacted secrets in DB
        conn = sqlite3.connect(str(self.tmp_dir / "data" / "stock_monitor.db"))
        health_rows = dict(conn.execute("SELECT source_name, consecutive_failures FROM source_health").fetchall())
        event_msgs = [r[0] for r in conn.execute("SELECT message FROM events").fetchall()]
        conn.close()
        self.assertGreaterEqual(health_rows["sina"], 3)
        self.assertGreaterEqual(health_rows["tencent"], 3)
        self.assertGreaterEqual(health_rows["eastmoney"], 3)
        for m in event_msgs:
            self.assertNotIn(fake_secret, m)

        # C) Bark HTTP 500 failure on 14:30 afternoon report (Tier 2 stock) -> warning without secret leak
        db_tmp = monitor.StockMonitorDB(self.tmp_dir / "data" / "stock_monitor.db")
        st_tmp = db_tmp.load_or_init_states(self.config["stocks"], "2026-12-23 14:00:00")
        st_tmp["601088.SH"]["current_tier"] = 2
        db_tmp.save_state("601088.SH", st_tmp["601088.SH"], "2026-12-23 14:00:00")
        db_tmp.close()

        fake_secret_2 = "SECOND_SECRET_BARK_URL_KEY_654321"
        os.environ["BARK_URL_2"] = f"https://bark2.example.com/{fake_secret_2}"
        bark_should_fail["flag"] = True
        with mock.patch("time.sleep"):
            res_bark_err = gha_runner.execute_run(
                base_dir=self.tmp_dir,
                event_name="schedule",
                schedule_expr="30 6 * * 1-5",  # 2026-12-23 14:30 CST
                now_utc=dt.datetime(2026, 12, 23, 6, 31, 0, tzinfo=ZoneInfo("UTC")),
                run_id="run-bark-err",
                fetchers={"sina": backup_ok, "tencent": backup_ok, "eastmoney": backup_ok},
                calendar_checker=self._offline_calendar,
            )
        self.assertEqual(res_bark_err["exit_code"], 0)
        self.assertEqual(res_bark_err["status"], "completed_with_bark_warning")
        # 2 Bark pushes failed with HTTP 500: eastmoney recovery notice + 14:30 afternoon report
        self.assertEqual(len(res_bark_err["bark_failures"]), 2)
        for fail_msg in res_bark_err["bark_failures"]:
            self.assertNotIn(fake_secret, fail_msg)
            self.assertNotIn(fake_secret_2, fail_msg)

        # D) Git auth header redaction
        redacted = gha_runner._redact_git_text(f"fatal: AUTHORIZATION: basic dGVzdDp0b2tlbg== {fake_secret}")
        self.assertNotIn("dGVzdDp0b2tlbg==", redacted)
        self.assertNotIn(fake_secret, redacted)
        self.assertIn("***REDACTED***", redacted)

    def test_corrupted_runner_state_raises_without_touching_db(self) -> None:
        db_path = self.tmp_dir / "data" / "stock_monitor.db"
        db = monitor.StockMonitorDB(db_path)
        db.load_or_init_states(self.config["stocks"], "2026-12-22 09:00:00")
        db.close()
        db_hash = _sha256(db_path)

        state_path = self.tmp_dir / "data" / "runner_state.json"
        state_path.write_text("{corrupt json", encoding="utf-8")

        with self.assertRaises(gha_runner.RunnerStateError):
            gha_runner.execute_run(
                base_dir=self.tmp_dir,
                event_name="schedule",
                schedule_expr="0 4 * * 1-5",
                now_utc=dt.datetime(2026, 12, 22, 4, 1, 0, tzinfo=ZoneInfo("UTC")),
            )
        self.assertEqual(_sha256(db_path), db_hash)

    def test_auto_calendar_skips_unlisted_2027_holiday_and_persists_cache(self) -> None:
        import trading_calendar

        bare_remote = self.tmp_dir / "cal_remote.git"
        subprocess.run(["git", "init", "--bare", str(bare_remote)], check=True, capture_output=True)

        ws = self.tmp_dir / "ws_cal"
        ws.mkdir()
        shutil.copy2(CONFIG_PATH, ws / "config.json")
        cache_path = ws / "data" / trading_calendar.CALENDAR_CACHE_FILENAME

        # 2027-02-05 is NOT in config.json["sse_holidays"]["2027"]
        self.assertNotIn("2027-02-05", self.config["sse_holidays"].get("2027", []))

        def make_checker(persist: bool):
            return lambda day, now_bj: trading_calendar.resolve_trading_day(
                day,
                config=self.config,
                now_bj=now_bj,
                cache_path=cache_path,
                allow_network=True,
                persist_cache=persist,
                szse_fetcher=lambda ym: {},
                holiday_cn_fetcher=lambda yr: ["2027-01-01", "2027-02-05"],
                live_index_fetcher=lambda: {},
            )

        # Dry-run skips 2027-02-05 automatically without writing cache file
        res_dry = gha_runner.execute_run(
            base_dir=ws,
            event_name="workflow_dispatch",
            manual_slot="12:00",
            manual_date="2027-02-05",
            dry_run=True,
            now_utc=dt.datetime(2027, 2, 5, 4, 1, 0, tzinfo=ZoneInfo("UTC")),
            calendar_checker=make_checker(persist=False),
        )
        self.assertEqual(res_dry["status"], "skipped_non_trading_day")
        self.assertEqual(res_dry["calendar_source"], "holiday_cn_api")
        self.assertFalse(res_dry["state_dirty"])
        self.assertFalse(cache_path.exists())

        # Live scheduled run skips 2027-02-05 automatically AND caches 2027 holidays -> persisted to monitor-state
        res_live = gha_runner.execute_run(
            base_dir=ws,
            event_name="schedule",
            schedule_expr="0 4 * * 1-5",  # 2027-02-05 12:00 CST
            dry_run=False,
            now_utc=dt.datetime(2027, 2, 5, 4, 2, 0, tzinfo=ZoneInfo("UTC")),
            calendar_checker=make_checker(persist=True),
        )
        self.assertEqual(res_live["status"], "skipped_non_trading_day")
        self.assertEqual(res_live["calendar_source"], "holiday_cn_api")
        self.assertTrue(res_live["state_dirty"])
        self.assertTrue(cache_path.exists())

        saved = gha_runner.save_state_to_branch(
            repo_dir=ws, remote=str(bare_remote), branch="monitor-state", data_dir=ws / "data", dry_run=False
        )
        self.assertTrue(saved["pushed"])
        self.assertIn(trading_calendar.CALENDAR_CACHE_FILENAME, saved["files"])

        ws2 = self.tmp_dir / "ws_cal_2"
        ws2.mkdir()
        restored = gha_runner.restore_state_from_branch(
            repo_dir=ws2, remote=str(bare_remote), branch="monitor-state", data_dir=ws2 / "data"
        )
        self.assertTrue(restored["restored"])
        self.assertIn(trading_calendar.CALENDAR_CACHE_FILENAME, restored["files"])

    def test_workflow_dispatch_enforce_window_and_fallback_schedule_dedup(self) -> None:
        # 1) On-time external dispatch (09:30:15 CST == 01:30:15 UTC) -> run
        ok_ext = gha_runner.resolve_trigger(
            event_name="workflow_dispatch",
            schedule_expr=None,
            manual_slot="09:30",
            manual_date="",
            now_utc=dt.datetime(2026, 12, 22, 1, 30, 15, tzinfo=ZoneInfo("UTC")),
            config=self.config,
            enforce_window=True,
        )
        self.assertEqual(ok_ext.action, "run")
        self.assertEqual(ok_ext.slot_hm, "09:30")
        self.assertEqual(ok_ext.delay_seconds, 15.0)

        # 1b) Runner queue spike (09:48:34 CST -> 1114s <= 1200s) is now absorbed cleanly
        spike_ext = gha_runner.resolve_trigger(
            event_name="workflow_dispatch",
            schedule_expr=None,
            manual_slot="09:30",
            manual_date="",
            now_utc=dt.datetime(2026, 12, 22, 1, 48, 34, tzinfo=ZoneInfo("UTC")),
            config=self.config,
            enforce_window=True,
        )
        self.assertEqual(spike_ext.action, "run")
        self.assertEqual(spike_ext.delay_seconds, 1114.0)

        # 2) Late external dispatch (09:50:05 CST -> 1205s > 1200s) -> stale_trigger
        late_ext = gha_runner.resolve_trigger(
            event_name="workflow_dispatch",
            schedule_expr=None,
            manual_slot="09:30",
            manual_date="",
            now_utc=dt.datetime(2026, 12, 22, 1, 50, 5, tzinfo=ZoneInfo("UTC")),
            config=self.config,
            enforce_window=True,
        )
        self.assertEqual(late_ext.action, "skip")
        self.assertEqual(late_ext.reason, "stale_trigger")

        # 3) Early external dispatch (09:27:00 CST -> -180s < -120s) -> early_trigger
        early_ext = gha_runner.resolve_trigger(
            event_name="workflow_dispatch",
            schedule_expr=None,
            manual_slot="09:30",
            manual_date="",
            now_utc=dt.datetime(2026, 12, 22, 1, 27, 0, tzinfo=ZoneInfo("UTC")),
            config=self.config,
            enforce_window=True,
        )
        self.assertEqual(early_ext.action, "skip")
        self.assertEqual(early_ext.reason, "early_trigger")

        # 3b) Pre-dispatched early arrival (09:29:20 CST -> -40s) aligns cleanly via sleep_fn(42.0) before fetching
        aligned_sleeps: list[float] = []
        early_fetches: list[str] = []

        def fake_early_fetch(stock, timeout):
            early_fetches.append(stock["code"])
            return monitor.QuoteResult(stock["code"], 45.0, 44.75, 44.68, "sina", "2026-12-22 09:30:02", 0.56)

        res_aligned = gha_runner.execute_run(
            base_dir=self.tmp_dir,
            event_name="workflow_dispatch",
            manual_slot="09:30",
            dry_run=False,
            enforce_window=True,
            run_id="run-cf-early-align",
            now_utc=dt.datetime(2026, 12, 22, 1, 29, 20, tzinfo=ZoneInfo("UTC")),
            fetchers={"sina": fake_early_fetch, "tencent": fake_early_fetch, "eastmoney": fake_early_fetch},
            calendar_checker=self._offline_calendar,
            sleep_fn=aligned_sleeps.append,
        )
        self.assertEqual(res_aligned["exit_code"], 0)
        self.assertEqual(res_aligned["status"], "completed")
        self.assertEqual(aligned_sleeps, [42.0])
        self.assertGreater(len(early_fetches), 0)

        # 4) Manual UI dispatch (enforce_window=False) at 16:00 CST still runs freely
        manual_late = gha_runner.resolve_trigger(
            event_name="workflow_dispatch",
            schedule_expr=None,
            manual_slot="09:30",
            manual_date="2026-12-22",
            now_utc=dt.datetime(2026, 12, 22, 8, 0, 0, tzinfo=ZoneInfo("UTC")),
            config=self.config,
            enforce_window=False,
        )
        self.assertEqual(manual_late.action, "run")
        self.assertIsNone(manual_late.delay_seconds)

        # 5) End-to-end dedup: Cloudflare dispatch runs 12:00, then fallback GitHub schedule skips as duplicate;
        #    also verify enforce_window=True ignores force_rerun=True.
        fetch_calls = []

        def fake_fetch(stock, timeout):
            fetch_calls.append(stock["code"])
            return monitor.QuoteResult(stock["code"], 40.0, 41.0, 39.5, "eastmoney", "2026-12-22 12:00:05", change_pct=0.5)

        res_ext = gha_runner.execute_run(
            base_dir=self.tmp_dir,
            event_name="workflow_dispatch",
            manual_slot="12:00",
            dry_run=False,
            enforce_window=True,
            run_id="run-cf-1",
            now_utc=dt.datetime(2026, 12, 22, 4, 0, 5, tzinfo=ZoneInfo("UTC")),
            fetchers={"eastmoney": fake_fetch, "sina": fake_fetch},
            calendar_checker=self._offline_calendar,
        )
        self.assertEqual(res_ext["exit_code"], 0)
        self.assertEqual(res_ext["status"], "completed")
        first_fetch_count = len(fetch_calls)
        self.assertGreater(first_fetch_count, 0)

        # Fallback schedule arriving 5 min later skips without refetching
        res_sched = gha_runner.execute_run(
            base_dir=self.tmp_dir,
            event_name="schedule",
            schedule_expr="0 4 * * 1-5",
            dry_run=False,
            run_id="run-gha-fallback-1",
            now_utc=dt.datetime(2026, 12, 22, 4, 5, 0, tzinfo=ZoneInfo("UTC")),
            fetchers={"eastmoney": fake_fetch, "sina": fake_fetch},
            calendar_checker=self._offline_calendar,
        )
        self.assertEqual(res_sched["exit_code"], 0)
        self.assertEqual(res_sched["status"], "skipped_duplicate")
        self.assertEqual(len(fetch_calls), first_fetch_count)

        # Even if force_rerun=True is passed alongside enforce_window=True, dedup still blocks re-run
        res_dup_ext = gha_runner.execute_run(
            base_dir=self.tmp_dir,
            event_name="workflow_dispatch",
            manual_slot="12:00",
            dry_run=False,
            force_rerun=True,
            enforce_window=True,
            run_id="run-cf-dup",
            now_utc=dt.datetime(2026, 12, 22, 4, 1, 0, tzinfo=ZoneInfo("UTC")),
            fetchers={"eastmoney": fake_fetch, "sina": fake_fetch},
            calendar_checker=self._offline_calendar,
        )
        self.assertEqual(res_dup_ext["status"], "skipped_duplicate")
        self.assertEqual(len(fetch_calls), first_fetch_count)

    def test_workflow_enforce_window_and_cloudflare_worker_slot_consistency(self) -> None:
        wf_text = WORKFLOW_PATH.read_text(encoding="utf-8")
        self.assertIn("enforce_window:", wf_text)
        self.assertIn("ENFORCE_WINDOW: ${{ github.event_name == 'workflow_dispatch' && inputs.enforce_window }}", wf_text)

        worker_path = REPO_ROOT / "cloudflare-worker" / "worker.js"
        worker_text = worker_path.read_text(encoding="utf-8")
        pairs = dict(re.findall(r'"(\d{2}:\d{2})":\s*"(\d{2}:\d{2})"', worker_text))
        self.assertEqual(len(pairs), 10)
        self.assertEqual(set(pairs.values()), set(self.config["candidate_slots"]))
        # Each UTC pre-dispatch tick must be exactly 1 minute before its canonical UTC slot
        expected_utc_map = {}
        for expr, slot in gha_runner.SCHEDULE_TO_SLOT.items():
            utc_min = int(expr.split()[1]) * 60 + int(expr.split()[0]) - 1
            expected_utc_map[f"{utc_min // 60:02d}:{utc_min % 60:02d}"] = slot
        self.assertEqual(pairs, expected_utc_map)


if __name__ == "__main__":
    unittest.main()
