#!/usr/bin/env python3
"""Automated GitHub Actions workflow keep-alive & inactivity re-enabler (pure stdlib).

Prevents scheduled workflows from ever hitting GitHub's 60-day inactivity cutoff:
1. Calls the official GitHub REST API (`PUT /repos/{repo}/actions/workflows/{wf}/enable`)
   using the built-in GITHUB_TOKEN (`actions: write`) to refresh active workflows and
   automatically re-enable any workflow in `disabled_inactivity` state (while respecting
   deliberate `disabled_manually` unless explicitly forced).
2. Checks the age of the latest commit on the default branch (`main`). Only when
   >= 45 days have elapsed without a commit does it push a single `--allow-empty`
   keep-alive commit (`contents: write`, zero file modifications).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

import monitor

UTC_TZ = ZoneInfo("UTC")
DEFAULT_WORKFLOWS: tuple[str, ...] = ("stock_monitor.yml", "keepalive.yml")
DEFAULT_INACTIVITY_COMMIT_DAYS = 45
GITHUB_API_BASE = "https://api.github.com"

LOGGER = logging.getLogger("stock_monitor_keepalive")


def _parse_bool(value: Optional[str], default: bool = False) -> bool:
    if value is None or str(value).strip() == "":
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "y", "on")


def _redact(text: str, token: Optional[str] = None) -> str:
    extra = [token] if token else []
    safe = monitor.mask_secrets(text, extra_secrets=extra)
    safe = re.sub(r"(?i)(authorization:\s*(?:basic|bearer)\s+)[^\s'\"]+", r"\1***REDACTED***", safe)
    return safe


def _github_api_request(
    method: str,
    url: str,
    token: str,
    timeout: int = 10,
) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(
        url,
        method=method,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "a-share-value-monitor-keepalive",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        data = json.loads(raw.decode("utf-8")) if raw else {}
        return resp.status, data


def refresh_workflows(
    *,
    repo: str,
    workflows: tuple[str, ...],
    token: str,
    dry_run: bool = False,
    force_enable_manual: bool = False,
    api_request: Callable[[str, str, str], tuple[int, dict[str, Any]]] = _github_api_request,
) -> list[dict[str, Any]]:
    """Inspect each workflow state and re-enable active or inactivity-disabled workflows."""
    results: list[dict[str, Any]] = []
    if not repo or not token:
        LOGGER.warning("缺少 GITHUB_REPOSITORY 或 GITHUB_TOKEN，跳过工作流 API 保活。")
        return results

    for wf in workflows:
        get_url = f"{GITHUB_API_BASE}/repos/{repo}/actions/workflows/{wf}"
        enable_url = f"{get_url}/enable"
        try:
            _, info = api_request("GET", get_url, token)
            state = str(info.get("state", "unknown"))
        except Exception as exc:
            err = _redact(f"{type(exc).__name__}: {exc}", token)
            LOGGER.error("查询工作流 %s 状态失败: %s", wf, err)
            results.append({"workflow": wf, "state": "error", "action": "error", "detail": err})
            continue

        if state == "disabled_manually" and not force_enable_manual:
            LOGGER.info("工作流 %s 当前为手动停用 (disabled_manually)，尊重手动设置跳过自动启用。", wf)
            results.append({"workflow": wf, "state": state, "action": "skipped_manual_disable"})
            continue

        if dry_run:
            LOGGER.info("dry-run 模式：工作流 %s 当前状态=%s，不调用启用接口。", wf, state)
            results.append({"workflow": wf, "state": state, "action": "dry_run_skip"})
            continue

        try:
            status, _ = api_request("PUT", enable_url, token)
            action = "re_enabled" if state != "active" else "refreshed"
            LOGGER.info("工作流 %s (%s) 已通过 API %s (HTTP %d)。", wf, state, action, status)
            results.append({"workflow": wf, "state": state, "action": action, "http_status": status})
        except Exception as exc:
            err = _redact(f"{type(exc).__name__}: {exc}", token)
            LOGGER.error("启用工作流 %s 失败: %s", wf, err)
            results.append({"workflow": wf, "state": state, "action": "error", "detail": err})

    return results


def _run_git(args: list[str], cwd: Path, token: Optional[str] = None) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(["git", *args], cwd=str(cwd), text=True, capture_output=True, check=False)
    if proc.returncode != 0:
        err = _redact((proc.stderr or proc.stdout or "").strip(), token)
        raise RuntimeError(f"git {' '.join(args)} 失败 (rc={proc.returncode}): {err}")
    return proc


def days_since_last_commit(repo_dir: Path, now_utc: dt.datetime) -> float:
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=UTC_TZ)
    proc = _run_git(["log", "-1", "--format=%ct", "HEAD"], cwd=repo_dir)
    ts = int(proc.stdout.strip())
    last_dt = dt.datetime.fromtimestamp(ts, tz=UTC_TZ)
    return max(0.0, (now_utc - last_dt).total_seconds() / 86400.0)


def maybe_push_keepalive_commit(
    *,
    repo_dir: Path,
    branch: str = "main",
    remote: str = "origin",
    threshold_days: int = DEFAULT_INACTIVITY_COMMIT_DAYS,
    now_utc: Optional[dt.datetime] = None,
    dry_run: bool = False,
    force_empty_commit: bool = False,
    token: Optional[str] = None,
) -> dict[str, Any]:
    """Push a single --allow-empty commit to default branch only when >= threshold_days elapsed."""
    now_utc = now_utc or dt.datetime.now(UTC_TZ)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=UTC_TZ)

    age_days = days_since_last_commit(repo_dir, now_utc)
    needs_commit = force_empty_commit or (age_days >= float(threshold_days))

    if not needs_commit:
        LOGGER.info(
            "默认分支 %s 距上次提交仅 %.1f 天（阈值 %d 天），无需创建空提交。",
            branch, age_days, threshold_days,
        )
        return {"pushed": False, "reason": "recent_commit", "age_days": round(age_days, 2)}

    if dry_run:
        LOGGER.info(
            "dry-run 模式：默认分支 %s 距上次提交 %.1f 天（阈值 %d 天），跳过空提交与推送。",
            branch, age_days, threshold_days,
        )
        return {"pushed": False, "reason": "dry_run", "age_days": round(age_days, 2)}

    _run_git(["config", "user.name", "github-actions[bot]"], cwd=repo_dir, token=token)
    _run_git(
        ["config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"],
        cwd=repo_dir,
        token=token,
    )
    msg = f"chore(keepalive): keep scheduled workflows active ({now_utc.strftime('%Y-%m-%d')} UTC)"
    _run_git(["commit", "--allow-empty", "-m", msg], cwd=repo_dir, token=token)
    _run_git(["push", remote, f"HEAD:refs/heads/{branch}"], cwd=repo_dir, token=token)
    LOGGER.info("已向默认分支 %s 推送保活空提交（距上次提交 %.1f 天）。", branch, age_days)
    return {"pushed": True, "reason": "pushed", "age_days": round(age_days, 2)}


def _write_step_summary(lines: list[str], token: Optional[str] = None) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    try:
        with open(summary_path, "a", encoding="utf-8") as fh:
            for line in lines:
                fh.write(_redact(line, token) + "\n")
    except OSError:
        pass


def run_keepalive(
    *,
    repo_dir: Path,
    repo: str,
    token: str,
    workflows: tuple[str, ...] = DEFAULT_WORKFLOWS,
    branch: str = "main",
    remote: str = "origin",
    threshold_days: int = DEFAULT_INACTIVITY_COMMIT_DAYS,
    now_utc: Optional[dt.datetime] = None,
    dry_run: bool = False,
    force_empty_commit: bool = False,
    force_enable_manual: bool = False,
    api_request: Callable[[str, str, str], tuple[int, dict[str, Any]]] = _github_api_request,
) -> dict[str, Any]:
    wf_results = refresh_workflows(
        repo=repo,
        workflows=workflows,
        token=token,
        dry_run=dry_run,
        force_enable_manual=force_enable_manual,
        api_request=api_request,
    )
    commit_result = maybe_push_keepalive_commit(
        repo_dir=repo_dir,
        branch=branch,
        remote=remote,
        threshold_days=threshold_days,
        now_utc=now_utc,
        dry_run=dry_run,
        force_empty_commit=force_empty_commit,
        token=token,
    )
    has_error = any(r.get("action") == "error" for r in wf_results)

    summary_lines = [
        f"### Workflow Keep-Alive ({'dry-run' if dry_run else 'live'})",
        f"- Default branch `{branch}` age: `{commit_result['age_days']} days` (threshold: `{threshold_days} days`)",
        f"- Keep-alive commit: `{commit_result['reason']}` (pushed=`{commit_result['pushed']}`)",
    ]
    for r in wf_results:
        summary_lines.append(f"- Workflow `{r['workflow']}`: state=`{r['state']}` → action=`{r['action']}`")
    _write_step_summary(summary_lines, token=token)

    return {
        "exit_code": 1 if has_error else 0,
        "workflows": wf_results,
        "commit": commit_result,
    }


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Keep scheduled GitHub Actions workflows active automatically")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--branch", default="main")
    parser.add_argument("--remote", default="origin")
    parser.add_argument("--threshold-days", type=int, default=DEFAULT_INACTIVITY_COMMIT_DAYS)
    parser.add_argument("--dry-run", default=os.environ.get("DRY_RUN", "false"))
    parser.add_argument("--force-empty-commit", default=os.environ.get("FORCE_EMPTY_COMMIT", "false"))
    parser.add_argument("--force-enable-manual", default=os.environ.get("FORCE_ENABLE_MANUAL", "false"))
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )

    res = run_keepalive(
        repo_dir=Path(__file__).resolve().parent,
        repo=args.repo,
        token=os.environ.get("GITHUB_TOKEN", "").strip(),
        branch=args.branch,
        remote=args.remote,
        threshold_days=args.threshold_days,
        dry_run=_parse_bool(args.dry_run, default=False),
        force_empty_commit=_parse_bool(args.force_empty_commit, default=False),
        force_enable_manual=_parse_bool(args.force_enable_manual, default=False),
    )
    return int(res["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
