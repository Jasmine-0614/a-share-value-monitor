import datetime as dt
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

import keepalive

REPO_ROOT = Path(__file__).resolve().parent.parent
KEEPALIVE_WF_PATH = REPO_ROOT / ".github" / "workflows" / "keepalive.yml"
UTC = ZoneInfo("UTC")


class TestKeepAlive(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_keepalive_")
        self.tmp_dir = Path(self._tmp.name)
        self._urlopen_patcher = mock.patch(
            "urllib.request.urlopen",
            side_effect=AssertionError("Real network call forbidden in unit tests"),
        )
        self._urlopen_patcher.start()

    def tearDown(self) -> None:
        self._urlopen_patcher.stop()
        self._tmp.cleanup()

    def _init_repo_with_commit(self, commit_dt_utc: dt.datetime) -> tuple[Path, Path]:
        bare = self.tmp_dir / "remote.git"
        work = self.tmp_dir / "work"
        subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
        work.mkdir()
        subprocess.run(["git", "init", "-b", "main"], cwd=work, check=True, capture_output=True)
        subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=work, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "tester"], cwd=work, check=True)
        subprocess.run(["git", "config", "user.email", "tester@local"], cwd=work, check=True)
        (work / "README.md").write_text("hello\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=work, check=True)
        ts = commit_dt_utc.isoformat()
        env = {"GIT_AUTHOR_DATE": ts, "GIT_COMMITTER_DATE": ts}
        subprocess.run(
            ["git", "commit", "-m", "initial"],
            cwd=work,
            env={**subprocess.os.environ, **env},
            check=True,
            capture_output=True,
        )
        subprocess.run(["git", "push", "-u", "origin", "main"], cwd=work, check=True, capture_output=True)
        return bare, work

    def test_keepalive_workflow_yaml_guardrails(self) -> None:
        text = KEEPALIVE_WF_PATH.read_text(encoding="utf-8")
        self.assertIn("- cron: '15 0 1,15 * *'", text)
        self.assertIn("contents: write", text)
        self.assertIn("actions: write", text)
        self.assertIn("cancel-in-progress: false", text)
        self.assertIn("default: true", text)
        self.assertIn("python3 keepalive.py", text)

    def test_refresh_workflows_states_dry_run_and_secret_redaction(self) -> None:
        calls: list[tuple[str, str]] = []
        fake_token = "ghs_FAKE_WORKFLOW_TOKEN_XYZ987"
        states = {
            "stock_monitor.yml": "disabled_inactivity",
            "keepalive.yml": "active",
            "paused.yml": "disabled_manually",
        }

        def mock_api(method: str, url: str, token: str):
            calls.append((method, url))
            if method == "GET":
                wf = url.rsplit("/", 1)[-1]
                return 200, {"state": states[wf]}
            return 204, {}

        # Dry-run: GET only, zero PUT calls
        res_dry = keepalive.refresh_workflows(
            repo="owner/repo",
            workflows=("stock_monitor.yml", "keepalive.yml", "paused.yml"),
            token=fake_token,
            dry_run=True,
            api_request=mock_api,
        )
        self.assertEqual([m for m, _ in calls], ["GET", "GET", "GET"])
        self.assertEqual([r["action"] for r in res_dry], ["dry_run_skip", "dry_run_skip", "skipped_manual_disable"])

        # Live run: re-enables disabled_inactivity, refreshes active, respects disabled_manually
        calls.clear()
        res_live = keepalive.refresh_workflows(
            repo="owner/repo",
            workflows=("stock_monitor.yml", "keepalive.yml", "paused.yml"),
            token=fake_token,
            dry_run=False,
            api_request=mock_api,
        )
        put_urls = [u for m, u in calls if m == "PUT"]
        self.assertEqual(len(put_urls), 2)
        self.assertTrue(any("stock_monitor.yml/enable" in u for u in put_urls))
        self.assertTrue(any("keepalive.yml/enable" in u for u in put_urls))
        self.assertEqual([r["action"] for r in res_live], ["re_enabled", "refreshed", "skipped_manual_disable"])

        # Explicit force_enable_manual re-enables disabled_manually too
        calls.clear()
        res_force = keepalive.refresh_workflows(
            repo="owner/repo",
            workflows=("paused.yml",),
            token=fake_token,
            dry_run=False,
            force_enable_manual=True,
            api_request=mock_api,
        )
        self.assertEqual(res_force[0]["action"], "re_enabled")

        # API error must redact token
        def failing_api(method: str, url: str, token: str):
            raise RuntimeError(f"403 AUTHORIZATION: Bearer {fake_token}")

        res_err = keepalive.refresh_workflows(
            repo="owner/repo",
            workflows=("stock_monitor.yml",),
            token=fake_token,
            dry_run=False,
            api_request=failing_api,
        )
        self.assertEqual(res_err[0]["action"], "error")
        self.assertNotIn(fake_token, res_err[0]["detail"])
        self.assertIn("***REDACTED***", res_err[0]["detail"])

    def test_keepalive_empty_commit_threshold_and_dry_run_isolation(self) -> None:
        base_dt = dt.datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC)
        bare, work = self._init_repo_with_commit(base_dt)

        def commit_count() -> int:
            out = subprocess.run(
                ["git", "--git-dir", str(bare), "rev-list", "--count", "main"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()
            return int(out)

        def tree_hash() -> str:
            return subprocess.run(
                ["git", "--git-dir", str(bare), "rev-parse", "main^{tree}"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()

        initial_tree = tree_hash()
        self.assertEqual(commit_count(), 1)

        # 1) 10 days elapsed (< 45) -> no commit
        r_recent = keepalive.maybe_push_keepalive_commit(
            repo_dir=work,
            now_utc=base_dt + dt.timedelta(days=10),
            threshold_days=45,
            dry_run=False,
        )
        self.assertFalse(r_recent["pushed"])
        self.assertEqual(r_recent["reason"], "recent_commit")
        self.assertEqual(commit_count(), 1)

        # 2) 50 days elapsed (>= 45) in dry-run -> still no commit
        r_dry = keepalive.maybe_push_keepalive_commit(
            repo_dir=work,
            now_utc=base_dt + dt.timedelta(days=50),
            threshold_days=45,
            dry_run=True,
        )
        self.assertFalse(r_dry["pushed"])
        self.assertEqual(r_dry["reason"], "dry_run")
        self.assertEqual(commit_count(), 1)

        # 3) 46 days elapsed (>= 45) in live mode -> pushes 1 --allow-empty commit with identical tree!
        r_push = keepalive.maybe_push_keepalive_commit(
            repo_dir=work,
            now_utc=base_dt + dt.timedelta(days=46),
            threshold_days=45,
            dry_run=False,
        )
        self.assertTrue(r_push["pushed"])
        self.assertEqual(r_push["reason"], "pushed")
        self.assertEqual(commit_count(), 2)
        self.assertEqual(tree_hash(), initial_tree)


if __name__ == "__main__":
    unittest.main()
