#!/usr/bin/env python3
"""GitHub Actions orchestration wrapper for monitor.py (pure Python stdlib).

Responsibilities (without modifying monitor.py or config.json):
- Explicit 1-to-1 mapping of 9 independent UTC cron expressions to Asia/Shanghai slots.
- Strict staleness / early-skew / unrecognized-schedule rejection so late triggers
  never masquerade as on-time snapshots.
- Per-(trade_date, slot) deduplication via data/runner_state.json + SQLite fallback.
- Safe dry-run isolation: forces BARK_ENABLED=false, copies DB into a temp directory,
  never mutates real data/ files, and never commits/pushes state.
- Private state-branch persistence (state-restore / state-save) allowing ONLY
  allowlisted state files (stock_monitor.db, runner_state.json) via fast-forward
  pushes (never --force, never .env or secrets).
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

import monitor
import trading_calendar

BEIJING_TZ = ZoneInfo("Asia/Shanghai")
UTC_TZ = ZoneInfo("UTC")

# Exact 1-to-1 mapping: UTC cron (Mon-Fri) -> Asia/Shanghai candidate slot (UTC+8, no DST).
# All 10 slots fall on 01:30-07:30 UTC of the SAME calendar weekday (1-5).
SCHEDULE_TO_SLOT: dict[str, str] = {
    "30 1 * * 1-5": "09:30",
    "0 2 * * 1-5": "10:00",
    "30 2 * * 1-5": "10:30",
    "30 3 * * 1-5": "11:30",
    "0 4 * * 1-5": "12:00",
    "30 4 * * 1-5": "12:30",
    "0 5 * * 1-5": "13:00",
    "0 6 * * 1-5": "14:00",
    "30 6 * * 1-5": "14:30",
    "30 7 * * 1-5": "15:30",
}

# Continuous intraday slots (including 14:30) allow up to 20 minutes to absorb occasional
# GitHub Actions runner queue spikes while staying safely 10 minutes clear of adjacent 30m slots.
# Lunch-break (12:00, 12:30) slots allow 25 minutes; post-close (15:30) allows 60 minutes.
STATIONARY_SLOTS: frozenset[str] = frozenset({"12:00", "12:30"})
CLOSE_SLOTS: frozenset[str] = frozenset({"15:30"})
MAX_EARLY_SECONDS: int = 120
EARLY_ALIGN_BUFFER_SECONDS: int = 2
INTRADAY_MAX_DELAY_SECONDS: int = 1200
STATIONARY_MAX_DELAY_SECONDS: int = 1500
CLOSE_MAX_DELAY_SECONDS: int = 3600

RUNNER_STATE_FILENAME = "runner_state.json"
MAX_AUDIT_ENTRIES = 200
COMPLETED_RETENTION_DAYS = 90
STATE_ALLOWLIST: tuple[str, ...] = (
    "stock_monitor.db",
    RUNNER_STATE_FILENAME,
    trading_calendar.CALENDAR_CACHE_FILENAME,
)

LOGGER = logging.getLogger("stock_monitor_gha")


class RunnerStateError(RuntimeError):
    """Raised when runner_state.json is unreadable or structurally invalid."""


class StateSyncError(RuntimeError):
    """Raised when state branch restore/save fails."""


@dataclasses.dataclass(frozen=True)
class TriggerDecision:
    action: str  # "run" | "skip" | "error"
    reason: str
    slot_hm: Optional[str]
    trade_date: Optional[dt.date]
    scheduled_bj: Optional[dt.datetime]
    actual_bj: dt.datetime
    delay_seconds: Optional[float]
    detail: str
    calendar_source: Optional[str] = None
    calendar_cache_updated: bool = False
    calendar_warnings: tuple[str, ...] = ()


def _parse_bool(value: Optional[str], default: bool = False) -> bool:
    if value is None or str(value).strip() == "":
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "y", "on")


def _parse_int_env(raw: Optional[str], default: int, min_val: int, max_val: int) -> int:
    if raw is None or str(raw).strip() == "":
        return default
    try:
        val = int(str(raw).strip())
    except ValueError:
        return default
    return max(min_val, min(max_val, val))


def max_delay_for_slot(
    slot_hm: str,
    intraday_max_delay: int = INTRADAY_MAX_DELAY_SECONDS,
    stationary_max_delay: int = STATIONARY_MAX_DELAY_SECONDS,
    close_max_delay: int = CLOSE_MAX_DELAY_SECONDS,
) -> int:
    if slot_hm in CLOSE_SLOTS:
        return close_max_delay
    if slot_hm in STATIONARY_SLOTS:
        return stationary_max_delay
    return intraday_max_delay


def resolve_trigger(
    *,
    event_name: str,
    schedule_expr: Optional[str],
    manual_slot: Optional[str],
    manual_date: Optional[str],
    now_utc: dt.datetime,
    config: dict[str, Any],
    enforce_window: bool = False,
    max_early_seconds: int = MAX_EARLY_SECONDS,
    intraday_max_delay_seconds: int = INTRADAY_MAX_DELAY_SECONDS,
    stationary_max_delay_seconds: int = STATIONARY_MAX_DELAY_SECONDS,
    close_max_delay_seconds: int = CLOSE_MAX_DELAY_SECONDS,
    calendar_checker: Optional[Callable[[dt.date, dt.datetime], trading_calendar.TradingDayResult]] = None,
) -> TriggerDecision:
    """Resolve trigger context into run/skip/error without guessing late/unknown slots."""
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=UTC_TZ)
    actual_bj = now_utc.astimezone(BEIJING_TZ)
    candidate_slots = set(config.get("candidate_slots", []))

    def _check_calendar(day: dt.date) -> trading_calendar.TradingDayResult:
        if calendar_checker is not None:
            return calendar_checker(day, actual_bj)
        return trading_calendar.resolve_trading_day(
            day,
            config=config,
            now_bj=actual_bj,
            cache_path=None,
            allow_network=False,
            persist_cache=False,
        )

    def _check_time_window(
        slot_hm: str, trade_date: dt.date
    ) -> tuple[dt.datetime, float, int, Optional[TriggerDecision]]:
        hour, minute = map(int, slot_hm.split(":"))
        scheduled_bj = dt.datetime(
            trade_date.year, trade_date.month, trade_date.day, hour, minute, 0, tzinfo=BEIJING_TZ
        )
        delay_seconds = (actual_bj - scheduled_bj).total_seconds()
        max_delay = max_delay_for_slot(
            slot_hm, intraday_max_delay_seconds, stationary_max_delay_seconds, close_max_delay_seconds
        )

        if trade_date.weekday() >= 5:
            return (
                scheduled_bj,
                delay_seconds,
                max_delay,
                TriggerDecision(
                    action="skip",
                    reason="non_trading_day",
                    slot_hm=slot_hm,
                    trade_date=trade_date,
                    scheduled_bj=scheduled_bj,
                    actual_bj=actual_bj,
                    delay_seconds=delay_seconds,
                    detail=f"{trade_date.isoformat()} 为周末，A股休市，跳过时点 {slot_hm}。",
                    calendar_source="weekend",
                ),
            )

        if delay_seconds < -max_early_seconds:
            return (
                scheduled_bj,
                delay_seconds,
                max_delay,
                TriggerDecision(
                    action="skip",
                    reason="early_trigger",
                    slot_hm=slot_hm,
                    trade_date=trade_date,
                    scheduled_bj=scheduled_bj,
                    actual_bj=actual_bj,
                    delay_seconds=delay_seconds,
                    detail=(
                        f"时点 {slot_hm} 实际触发时间 {actual_bj.strftime('%Y-%m-%d %H:%M:%S')} "
                        f"早于计划时间 {-delay_seconds:.0f}s（超过容差 {max_early_seconds}s），跳过执行。"
                    ),
                ),
            )

        if delay_seconds > max_delay:
            return (
                scheduled_bj,
                delay_seconds,
                max_delay,
                TriggerDecision(
                    action="skip",
                    reason="stale_trigger",
                    slot_hm=slot_hm,
                    trade_date=trade_date,
                    scheduled_bj=scheduled_bj,
                    actual_bj=actual_bj,
                    delay_seconds=delay_seconds,
                    detail=(
                        f"时点 {slot_hm} 触发已迟到 {delay_seconds:.0f}s（上限 {max_delay}s，"
                        f"实际北京时间 {actual_bj.strftime('%Y-%m-%d %H:%M:%S')}），跳过执行以防迟到数据冒充准点快照。"
                    ),
                ),
            )

        return scheduled_bj, delay_seconds, max_delay, None

    if event_name == "schedule":
        expr = (schedule_expr or "").strip()
        slot_hm = SCHEDULE_TO_SLOT.get(expr)
        if not slot_hm or slot_hm not in candidate_slots:
            return TriggerDecision(
                action="skip",
                reason="unrecognized_schedule",
                slot_hm=None,
                trade_date=actual_bj.date(),
                scheduled_bj=None,
                actual_bj=actual_bj,
                delay_seconds=None,
                detail=f"无法可靠识别 schedule 表达式 {expr!r}，跳过执行。",
            )

        trade_date = actual_bj.date()
        scheduled_bj, delay_seconds, max_delay, window_skip = _check_time_window(slot_hm, trade_date)
        if window_skip is not None:
            return window_skip

        cal = _check_calendar(trade_date)
        if not cal.is_trading_day:
            return TriggerDecision(
                action="skip",
                reason="non_trading_day",
                slot_hm=slot_hm,
                trade_date=trade_date,
                scheduled_bj=scheduled_bj,
                actual_bj=actual_bj,
                delay_seconds=delay_seconds,
                detail=f"{cal.detail} 跳过时点 {slot_hm}。",
                calendar_source=cal.source,
                calendar_cache_updated=cal.cache_updated,
                calendar_warnings=cal.warnings,
            )

        return TriggerDecision(
            action="run",
            reason="ok",
            slot_hm=slot_hm,
            trade_date=trade_date,
            scheduled_bj=scheduled_bj,
            actual_bj=actual_bj,
            delay_seconds=delay_seconds,
            detail=(
                f"定时触发匹配 schedule={expr!r} -> slot={slot_hm}，"
                f"延迟 {delay_seconds:.0f}s（上限 {max_delay}s），交易日判定来源={cal.source}，允许执行。"
            ),
            calendar_source=cal.source,
            calendar_cache_updated=cal.cache_updated,
            calendar_warnings=cal.warnings,
        )

    if event_name == "workflow_dispatch":
        slot_hm = (manual_slot or "").strip()
        if not slot_hm or slot_hm not in candidate_slots:
            return TriggerDecision(
                action="error",
                reason="invalid_manual_slot",
                slot_hm=None,
                trade_date=None,
                scheduled_bj=None,
                actual_bj=actual_bj,
                delay_seconds=None,
                detail=f"手动触发的 slot={slot_hm!r} 不在 candidate_slots 中。",
            )

        date_str = (manual_date or "").strip()
        if date_str:
            try:
                trade_date = dt.date.fromisoformat(date_str)
            except ValueError:
                return TriggerDecision(
                    action="error",
                    reason="invalid_manual_date",
                    slot_hm=slot_hm,
                    trade_date=None,
                    scheduled_bj=None,
                    actual_bj=actual_bj,
                    delay_seconds=None,
                    detail=f"手动触发的 date={date_str!r} 不是合法 YYYY-MM-DD 格式。",
                )
        else:
            trade_date = actual_bj.date()

        scheduled_bj: Optional[dt.datetime] = None
        delay_seconds: Optional[float] = None
        max_delay: Optional[int] = None
        if enforce_window:
            scheduled_bj, delay_seconds, max_delay, window_skip = _check_time_window(slot_hm, trade_date)
            if window_skip is not None:
                return window_skip

        cal = _check_calendar(trade_date)
        if not cal.is_trading_day:
            return TriggerDecision(
                action="skip",
                reason="non_trading_day",
                slot_hm=slot_hm,
                trade_date=trade_date,
                scheduled_bj=scheduled_bj,
                actual_bj=actual_bj,
                delay_seconds=delay_seconds,
                detail=f"{cal.detail} 跳过{'外部定时' if enforce_window else '手动'}触发时点 {slot_hm}。",
                calendar_source=cal.source,
                calendar_cache_updated=cal.cache_updated,
                calendar_warnings=cal.warnings,
            )

        if enforce_window:
            detail = (
                f"外部定时触发 workflow_dispatch (enforce_window=true) -> date={trade_date.isoformat()} slot={slot_hm}，"
                f"延迟 {delay_seconds:.0f}s（上限 {max_delay}s），交易日判定来源={cal.source}，允许执行。"
            )
        else:
            detail = f"手动触发 workflow_dispatch -> date={trade_date.isoformat()} slot={slot_hm}（交易日来源={cal.source}）。"

        return TriggerDecision(
            action="run",
            reason="ok",
            slot_hm=slot_hm,
            trade_date=trade_date,
            scheduled_bj=scheduled_bj,
            actual_bj=actual_bj,
            delay_seconds=delay_seconds,
            detail=detail,
            calendar_source=cal.source,
            calendar_cache_updated=cal.cache_updated,
            calendar_warnings=cal.warnings,
        )

    return TriggerDecision(
        action="skip",
        reason="unsupported_event",
        slot_hm=None,
        trade_date=actual_bj.date(),
        scheduled_bj=None,
        actual_bj=actual_bj,
        delay_seconds=None,
        detail=f"不支持的触发事件类型 {event_name!r}，跳过执行。",
    )


def default_runner_state() -> dict[str, Any]:
    return {"schema_version": 1, "completed_slots": {}, "recent_audit": []}


def load_runner_state(state_path: Path) -> dict[str, Any]:
    if not state_path.exists():
        return default_runner_state()
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise RunnerStateError(f"无法解析 {state_path.name}: {type(exc).__name__}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("completed_slots"), dict) or not isinstance(
        data.get("recent_audit"), list
    ):
        raise RunnerStateError(f"{state_path.name} 结构损坏，缺少 completed_slots 或 recent_audit。")
    return data


def save_runner_state(state_path: Path, state: dict[str, Any], today_bj: dt.date) -> None:
    cutoff = (today_bj - dt.timedelta(days=COMPLETED_RETENTION_DAYS)).isoformat()
    completed = {
        k: v
        for k, v in state.get("completed_slots", {}).items()
        if isinstance(k, str) and k.split("|", 1)[0] >= cutoff
    }
    audit = list(state.get("recent_audit", []))[-MAX_AUDIT_ENTRIES:]
    payload = {
        "schema_version": 1,
        "completed_slots": completed,
        "recent_audit": audit,
    }
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(state_path)


def slot_key(trade_date: dt.date, slot_hm: str) -> str:
    return f"{trade_date.isoformat()}|{slot_hm}"


def sqlite_has_slot_quotes(db_path: Path, trade_date: dt.date, slot_hm: str) -> bool:
    if not db_path.exists():
        return False
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        tbl = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='quotes'").fetchone()
        if not tbl:
            return False
        row = conn.execute(
            "SELECT 1 FROM quotes WHERE trade_date = ? AND slot_hm = ? LIMIT 1",
            (trade_date.isoformat(), slot_hm),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def is_duplicate_slot(
    runner_state: dict[str, Any],
    db_path: Path,
    trade_date: dt.date,
    slot_hm: str,
) -> tuple[bool, str]:
    key = slot_key(trade_date, slot_hm)
    if key in runner_state.get("completed_slots", {}):
        return True, "runner_state"
    if sqlite_has_slot_quotes(db_path, trade_date, slot_hm):
        return True, "sqlite_quotes"
    return False, ""


def _max_event_id(db_path: Path) -> int:
    if not db_path.exists():
        return 0
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        tbl = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='events'").fetchone()
        if not tbl:
            return 0
        row = conn.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()
        return int(row[0]) if row else 0
    finally:
        conn.close()


def _new_events_since(db_path: Path, prev_max_id: int) -> list[dict[str, str]]:
    if not db_path.exists():
        return []
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT event_type, code, message FROM events WHERE id > ? ORDER BY id ASC",
            (prev_max_id,),
        ).fetchall()
        return [{"event_type": r[0], "code": r[1] or "", "message": r[2]} for r in rows]
    finally:
        conn.close()


def _append_audit(
    state: dict[str, Any],
    *,
    now_bj: dt.datetime,
    trade_date: Optional[dt.date],
    slot_hm: Optional[str],
    status: str,
    reason: str,
    detail: str,
    event_name: str,
    schedule_expr: Optional[str],
    run_id: str,
    delay_seconds: Optional[float],
) -> None:
    entry: dict[str, Any] = {
        "timestamp_bj": now_bj.strftime("%Y-%m-%d %H:%M:%S"),
        "trade_date": trade_date.isoformat() if trade_date else None,
        "slot": slot_hm,
        "status": status,
        "reason": reason,
        "detail": monitor.mask_secrets(detail),
        "event_name": event_name,
        "schedule_expr": (schedule_expr or "").strip() or None,
        "run_id": run_id or None,
    }
    if delay_seconds is not None:
        entry["delay_seconds"] = round(delay_seconds, 1)
    state.setdefault("recent_audit", []).append(entry)


def _write_step_summary(lines: list[str]) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    try:
        with open(summary_path, "a", encoding="utf-8") as fh:
            for line in lines:
                fh.write(monitor.mask_secrets(line) + "\n")
    except OSError:
        pass


def _ensure_logging(log_path: Path) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    if not any(isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler) for h in root.handlers):
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        root.addHandler(sh)
    resolved = str(log_path.resolve())
    if not any(
        isinstance(h, logging.FileHandler) and str(Path(getattr(h, "baseFilename", "")).resolve()) == resolved
        for h in root.handlers
    ):
        fh = logging.FileHandler(log_path, encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)


class _BarkFailureCaptureHandler(logging.Handler):
    """Captures monitor.py Bark send failure log lines without leaking secrets."""

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.failures: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        msg = monitor.mask_secrets(record.getMessage())
        if "Bark " in msg and "'sent': False" in msg and "dry_run_or_disabled_or_missing_key" not in msg:
            self.failures.append(msg)


def execute_run(
    *,
    base_dir: Path,
    config_rel: str = "config.json",
    event_name: str,
    schedule_expr: Optional[str] = None,
    manual_slot: Optional[str] = None,
    manual_date: Optional[str] = None,
    dry_run: bool = False,
    force_rerun: bool = False,
    enforce_window: bool = False,
    run_id: str = "",
    now_utc: Optional[dt.datetime] = None,
    fetchers: Optional[dict[str, Callable[[dict[str, Any], int], monitor.QuoteResult]]] = None,
    calendar_checker: Optional[Callable[[dt.date, dt.datetime], trading_calendar.TradingDayResult]] = None,
    max_early_seconds: int = MAX_EARLY_SECONDS,
    intraday_max_delay_seconds: int = INTRADAY_MAX_DELAY_SECONDS,
    stationary_max_delay_seconds: int = STATIONARY_MAX_DELAY_SECONDS,
    close_max_delay_seconds: int = CLOSE_MAX_DELAY_SECONDS,
    sleep_fn: Optional[Callable[[float], None]] = None,
) -> dict[str, Any]:
    """Execute one GitHub Actions monitor invocation with full safety guardrails."""
    now_utc = now_utc or dt.datetime.now(UTC_TZ)
    config_path = base_dir / config_rel
    config = monitor.load_config(config_path)

    log_path = base_dir / config.get("log_path", "logs/stock_monitor.log")
    _ensure_logging(log_path)

    real_db_path = base_dir / config["db_path"]
    state_path = real_db_path.parent / RUNNER_STATE_FILENAME
    cal_cache_path = real_db_path.parent / trading_calendar.CALENDAR_CACHE_FILENAME

    effective_calendar_checker = calendar_checker
    if effective_calendar_checker is None:
        def _live_calendar_checker(day: dt.date, now_bj_dt: dt.datetime) -> trading_calendar.TradingDayResult:
            return trading_calendar.resolve_trading_day(
                day,
                config=config,
                now_bj=now_bj_dt,
                cache_path=cal_cache_path,
                allow_network=True,
                persist_cache=not dry_run,
            )

        effective_calendar_checker = _live_calendar_checker

    decision = resolve_trigger(
        event_name=event_name,
        schedule_expr=schedule_expr,
        manual_slot=manual_slot,
        manual_date=manual_date,
        now_utc=now_utc,
        config=config,
        enforce_window=enforce_window,
        max_early_seconds=max_early_seconds,
        intraday_max_delay_seconds=intraday_max_delay_seconds,
        stationary_max_delay_seconds=stationary_max_delay_seconds,
        close_max_delay_seconds=close_max_delay_seconds,
        calendar_checker=effective_calendar_checker,
    )

    for w in decision.calendar_warnings:
        LOGGER.warning("交易日历回退提示: %s", monitor.mask_secrets(w))
    if decision.calendar_source:
        LOGGER.info("交易日历判定来源: %s (date=%s)", decision.calendar_source, decision.trade_date)

    if decision.action == "error":
        LOGGER.error("触发参数校验失败 (%s): %s", decision.reason, decision.detail)
        _write_step_summary([f"### Monitor Error ({decision.reason})", f"- {decision.detail}"])
        return {
            "exit_code": 2,
            "status": "error",
            "reason": decision.reason,
            "slot": decision.slot_hm,
            "trade_date": None,
            "state_dirty": False,
            "calendar_source": decision.calendar_source,
            "detail": decision.detail,
        }

    runner_state = load_runner_state(state_path)

    if decision.action == "skip":
        log_fn = LOGGER.warning if decision.reason in ("stale_trigger", "early_trigger", "unrecognized_schedule") else LOGGER.info
        log_fn("跳过执行 (%s): %s", decision.reason, decision.detail)
        if decision.reason in ("stale_trigger", "early_trigger", "unrecognized_schedule"):
            print(f"::warning::{monitor.mask_secrets(decision.detail)}")

        state_dirty = bool(not dry_run and decision.calendar_cache_updated)
        # Persist audit trail for stale/early/unrecognized schedule triggers on non-dry-run
        # without touching stock_monitor.db; skip runner_state writes for non_trading_day or dry_run.
        if not dry_run and decision.reason in ("stale_trigger", "early_trigger", "unrecognized_schedule"):
            _append_audit(
                runner_state,
                now_bj=decision.actual_bj,
                trade_date=decision.trade_date,
                slot_hm=decision.slot_hm,
                status=f"skipped_{decision.reason}",
                reason=decision.reason,
                detail=decision.detail,
                event_name=event_name,
                schedule_expr=schedule_expr,
                run_id=run_id,
                delay_seconds=decision.delay_seconds,
            )
            save_runner_state(state_path, runner_state, decision.actual_bj.date())
            state_dirty = True

        _write_step_summary(
            [
                f"### Monitor Skipped ({decision.reason})",
                f"- Beijing Time: `{decision.actual_bj.strftime('%Y-%m-%d %H:%M:%S')}`",
                f"- Slot: `{decision.slot_hm or 'N/A'}`",
                f"- Calendar Source: `{decision.calendar_source or 'N/A'}`",
                f"- Detail: {decision.detail}",
            ]
        )
        return {
            "exit_code": 0,
            "status": f"skipped_{decision.reason}",
            "reason": decision.reason,
            "slot": decision.slot_hm,
            "trade_date": decision.trade_date.isoformat() if decision.trade_date else None,
            "state_dirty": state_dirty,
            "calendar_source": decision.calendar_source,
            "detail": decision.detail,
        }

    assert decision.slot_hm is not None and decision.trade_date is not None
    effective_force = bool(force_rerun and event_name == "workflow_dispatch" and not enforce_window)
    is_dup, dup_source = is_duplicate_slot(runner_state, real_db_path, decision.trade_date, decision.slot_hm)
    if is_dup and not effective_force:
        detail = (
            f"时点 {decision.trade_date.isoformat()} {decision.slot_hm} 已完成执行"
            f"（去重来源: {dup_source}），跳过重复触发。"
        )
        LOGGER.info("%s", detail)
        state_dirty = False
        if not dry_run:
            _append_audit(
                runner_state,
                now_bj=decision.actual_bj,
                trade_date=decision.trade_date,
                slot_hm=decision.slot_hm,
                status="skipped_duplicate",
                reason=f"duplicate_slot:{dup_source}",
                detail=detail,
                event_name=event_name,
                schedule_expr=schedule_expr,
                run_id=run_id,
                delay_seconds=decision.delay_seconds,
            )
            save_runner_state(state_path, runner_state, decision.actual_bj.date())
            state_dirty = True
        _write_step_summary(
            [
                "### Monitor Skipped (duplicate_slot)",
                f"- Trade Date / Slot: `{decision.trade_date.isoformat()} {decision.slot_hm}`",
                f"- Dedup Source: `{dup_source}`",
            ]
        )
        return {
            "exit_code": 0,
            "status": "skipped_duplicate",
            "reason": "duplicate_slot",
            "slot": decision.slot_hm,
            "trade_date": decision.trade_date.isoformat(),
            "state_dirty": state_dirty,
            "detail": detail,
        }

    if dry_run:
        # Strict dry-run isolation: never send notifications and never mutate real DB/state files.
        with tempfile.TemporaryDirectory(prefix="stock_monitor_dryrun_") as tmpdir:
            tmp_base = Path(tmpdir)
            tmp_db = tmp_base / config["db_path"]
            tmp_db.parent.mkdir(parents=True, exist_ok=True)
            if real_db_path.exists():
                shutil.copy2(real_db_path, tmp_db)

            old_bark_enabled = os.environ.get("BARK_ENABLED")
            os.environ["BARK_ENABLED"] = "false"
            try:
                rc = monitor.run_once(
                    config=config,
                    base_dir=tmp_base,
                    slot_hm=decision.slot_hm,
                    trade_date=decision.trade_date,
                    dry_run=True,
                    fetchers=fetchers,
                )
            finally:
                if old_bark_enabled is None:
                    os.environ.pop("BARK_ENABLED", None)
                else:
                    os.environ["BARK_ENABLED"] = old_bark_enabled

        detail = (
            f"dry-run 完成：date={decision.trade_date.isoformat()} slot={decision.slot_hm}，"
            f"未调用行情/Bark，未修改真实状态。"
        )
        LOGGER.info("%s", detail)
        _write_step_summary(
            [
                "### Monitor Dry-Run Completed",
                f"- Trade Date / Slot: `{decision.trade_date.isoformat()} {decision.slot_hm}`",
                "- Notifications sent: `0` (disabled)",
                "- Real state modified: `false`",
            ]
        )
        return {
            "exit_code": rc,
            "status": "dry_run_completed",
            "reason": "ok",
            "slot": decision.slot_hm,
            "trade_date": decision.trade_date.isoformat(),
            "state_dirty": False,
            "detail": detail,
        }

    # Early-arrival alignment: when pre-dispatched ahead of :00/:30 UTC spikes, wait cleanly
    # until scheduled_bj + EARLY_ALIGN_BUFFER_SECONDS so intraday quotes never precede market open.
    if decision.delay_seconds is not None and decision.delay_seconds < 0:
        wait_seconds = min(
            float(max_early_seconds + EARLY_ALIGN_BUFFER_SECONDS),
            -decision.delay_seconds + EARLY_ALIGN_BUFFER_SECONDS,
        )
        LOGGER.info(
            "提前到达时点 %s（早到 %.1fs），等待 %.1fs 至计划时间 +%ds 后执行抓数。",
            decision.slot_hm,
            -decision.delay_seconds,
            wait_seconds,
            EARLY_ALIGN_BUFFER_SECONDS,
        )
        (sleep_fn or time.sleep)(wait_seconds)

    # Live (or mocked-live) execution against real_db_path
    bark_cfg = config.get("bark", {})
    bark_enabled = os.environ.get(bark_cfg.get("enabled_env", "BARK_ENABLED"), "false").lower() == "true"
    bark_targets_set = bool(monitor.resolve_bark_targets(config))
    if bark_enabled and not bark_targets_set:
        warn = "BARK_ENABLED=true 但未配置任何 Bark 推送地址（BARK_KEY / BARK_URL_2），本次运行不会发送 Bark 推送。"
        LOGGER.warning("%s", warn)
        print(f"::warning::{warn}")

    prev_event_id = _max_event_id(real_db_path)
    bark_capture = _BarkFailureCaptureHandler()
    mon_logger = logging.getLogger("stock_monitor_cloud")
    mon_logger.addHandler(bark_capture)
    try:
        rc = monitor.run_once(
            config=config,
            base_dir=base_dir,
            slot_hm=decision.slot_hm,
            trade_date=decision.trade_date,
            dry_run=False,
            fetchers=fetchers,
        )
    finally:
        mon_logger.removeHandler(bark_capture)

    new_events = _new_events_since(real_db_path, prev_event_id)
    dual_source_failures = [
        e
        for e in new_events
        if e["event_type"] == "source_notice"
        and ("【双源均失败】" in e["message"] or "【全源均失败】" in e["message"])
    ]
    bark_failures = list(bark_capture.failures)

    if rc != 0 or dual_source_failures:
        # Persist source_health/events in SQLite & audit log, but do NOT lock slot as completed
        # so an operator can intentionally retry after the outage resolves.
        status = "failed_dual_source" if dual_source_failures else "failed_monitor"
        detail = (
            f"监控执行异常 ({status})：rc={rc}，双源失败数={len(dual_source_failures)}，"
            f"Bark 失败数={len(bark_failures)}。"
        )
        LOGGER.error("%s", detail)
        print(f"::error::{monitor.mask_secrets(detail)}")
        _append_audit(
            runner_state,
            now_bj=decision.actual_bj,
            trade_date=decision.trade_date,
            slot_hm=decision.slot_hm,
            status=status,
            reason=status,
            detail=detail,
            event_name=event_name,
            schedule_expr=schedule_expr,
            run_id=run_id,
            delay_seconds=decision.delay_seconds,
        )
        save_runner_state(state_path, runner_state, decision.actual_bj.date())
        _write_step_summary(
            [
                f"### Monitor Failure ({status})",
                f"- Trade Date / Slot: `{decision.trade_date.isoformat()} {decision.slot_hm}`",
                f"- Dual-source failures: `{len(dual_source_failures)}`",
                f"- Bark send failures: `{len(bark_failures)}`",
            ]
        )
        return {
            "exit_code": rc if rc != 0 else 1,
            "status": status,
            "reason": status,
            "slot": decision.slot_hm,
            "trade_date": decision.trade_date.isoformat(),
            "state_dirty": True,
            "bark_failures": bark_failures,
            "dual_source_failures": len(dual_source_failures),
            "detail": detail,
        }

    # Normal completion: lock slot in completed_slots so duplicate triggers cannot re-run it.
    key = slot_key(decision.trade_date, decision.slot_hm)
    runner_state.setdefault("completed_slots", {})[key] = {
        "completed_at_bj": decision.actual_bj.strftime("%Y-%m-%d %H:%M:%S"),
        "event_name": event_name,
        "schedule_expr": (schedule_expr or "").strip() or None,
        "run_id": run_id or None,
    }
    status = "completed_with_bark_warning" if bark_failures else "completed"
    detail = f"监控完成：date={decision.trade_date.isoformat()} slot={decision.slot_hm}，事件数={len(new_events)}。"
    if bark_failures:
        warn = f"Bark 推送存在 {len(bark_failures)} 次失败，请检查密钥或网络日志。"
        LOGGER.warning("%s", warn)
        print(f"::warning::{warn}")
        detail += f" {warn}"

    _append_audit(
        runner_state,
        now_bj=decision.actual_bj,
        trade_date=decision.trade_date,
        slot_hm=decision.slot_hm,
        status=status,
        reason="ok",
        detail=detail,
        event_name=event_name,
        schedule_expr=schedule_expr,
        run_id=run_id,
        delay_seconds=decision.delay_seconds,
    )
    save_runner_state(state_path, runner_state, decision.actual_bj.date())
    _write_step_summary(
        [
            f"### Monitor Completed ({status})",
            f"- Trade Date / Slot: `{decision.trade_date.isoformat()} {decision.slot_hm}`",
            f"- New DB events: `{len(new_events)}`",
            f"- Bark send failures: `{len(bark_failures)}`",
        ]
    )
    return {
        "exit_code": 0,
        "status": status,
        "reason": "ok",
        "slot": decision.slot_hm,
        "trade_date": decision.trade_date.isoformat(),
        "state_dirty": True,
        "bark_failures": bark_failures,
        "dual_source_failures": 0,
        "detail": detail,
    }


def _redact_git_text(text: str) -> str:
    safe = monitor.mask_secrets(text)
    safe = re.sub(r"(?i)(authorization:\s*(?:basic|bearer)\s+)[^\s'\"]+", r"\1***REDACTED***", safe)
    return safe


def _run_git(
    args: list[str],
    cwd: Path,
    check: bool = True,
    extra_env: Optional[dict[str, str]] = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    if check and proc.returncode != 0:
        err = _redact_git_text((proc.stderr or proc.stdout or "").strip())
        safe_cmd = _redact_git_text(" ".join(args))
        raise StateSyncError(f"git {safe_cmd} 失败 (rc={proc.returncode}): {err}")
    return proc


def _resolve_remote_url(repo_dir: Path, remote: str) -> str:
    if Path(remote).exists() or "://" in remote or remote.startswith("git@"):
        return remote
    proc = _run_git(["remote", "get-url", remote], cwd=repo_dir, check=True)
    return proc.stdout.strip()


def _git_auth_env(repo_dir: Path) -> dict[str, str]:
    """Preserve actions/checkout extraheader auth via GIT_CONFIG_* env vars (never CLI argv)."""
    proc = _run_git(["config", "--get-all", "http.https://github.com/.extraheader"], cwd=repo_dir, check=False)
    headers = [line.strip() for line in proc.stdout.splitlines() if line.strip()] if proc.returncode == 0 else []
    if not headers:
        return {}
    base_count = int(os.environ.get("GIT_CONFIG_COUNT", "0") or "0")
    env: dict[str, str] = {"GIT_CONFIG_COUNT": str(base_count + len(headers))}
    for idx, val in enumerate(headers):
        slot = base_count + idx
        env[f"GIT_CONFIG_KEY_{slot}"] = "http.https://github.com/.extraheader"
        env[f"GIT_CONFIG_VALUE_{slot}"] = val
    return env


def restore_state_from_branch(
    *,
    repo_dir: Path,
    remote: str = "origin",
    branch: str = "monitor-state",
    data_dir: Path,
) -> dict[str, Any]:
    """Restore ONLY allowlisted state files from the private state branch into data_dir."""
    remote_url = _resolve_remote_url(repo_dir, remote)
    auth_env = _git_auth_env(repo_dir)

    with tempfile.TemporaryDirectory(prefix="stock_state_restore_") as tmpdir:
        tmp = Path(tmpdir)
        ls_proc = _run_git(
            ["ls-remote", "--heads", remote_url, f"refs/heads/{branch}"],
            cwd=tmp,
            check=True,
            extra_env=auth_env,
        )
        if not ls_proc.stdout.strip():
            LOGGER.info("状态分支 %s 尚不存在，本次将作为首次运行初始化状态。", branch)
            return {"restored": False, "files": [], "branch_existed": False}

        clone_dir = tmp / "state_repo"
        _run_git(
            ["clone", "--depth=1", "--single-branch", "--branch", branch, remote_url, str(clone_dir)],
            cwd=tmp,
            check=True,
            extra_env=auth_env,
        )

        data_dir.mkdir(parents=True, exist_ok=True)
        restored_files: list[str] = []
        src_data = clone_dir / "data"
        for filename in STATE_ALLOWLIST:
            src = src_data / filename
            if src.exists() and src.is_file() and not src.is_symlink():
                shutil.copy2(src, data_dir / filename)
                restored_files.append(filename)

        LOGGER.info("已从状态分支 %s 恢复文件: %s", branch, restored_files or "无")
        return {"restored": bool(restored_files), "files": restored_files, "branch_existed": True}


def save_state_to_branch(
    *,
    repo_dir: Path,
    remote: str = "origin",
    branch: str = "monitor-state",
    data_dir: Path,
    dry_run: bool = False,
    commit_message: Optional[str] = None,
) -> dict[str, Any]:
    """Persist ONLY allowlisted state files to private state branch via fast-forward push."""
    if dry_run:
        LOGGER.info("dry-run 模式禁止写入或推送状态分支 %s。", branch)
        return {"pushed": False, "reason": "dry_run", "files": []}

    existing_allowlisted = [
        fn
        for fn in STATE_ALLOWLIST
        if (data_dir / fn).exists() and (data_dir / fn).is_file() and not (data_dir / fn).is_symlink()
    ]
    if not existing_allowlisted:
        LOGGER.info("未发现需要持久化的状态文件，跳过状态分支推送。")
        return {"pushed": False, "reason": "no_state_files", "files": []}

    remote_url = _resolve_remote_url(repo_dir, remote)
    auth_env = _git_auth_env(repo_dir)

    with tempfile.TemporaryDirectory(prefix="stock_state_save_") as tmpdir:
        tmp = Path(tmpdir)
        work = tmp / "state_repo"
        ls_proc = _run_git(
            ["ls-remote", "--heads", remote_url, f"refs/heads/{branch}"],
            cwd=tmp,
            check=True,
            extra_env=auth_env,
        )
        branch_existed = bool(ls_proc.stdout.strip())

        if branch_existed:
            _run_git(
                ["clone", "--depth=1", "--single-branch", "--branch", branch, remote_url, str(work)],
                cwd=tmp,
                check=True,
                extra_env=auth_env,
            )
        else:
            work.mkdir(parents=True, exist_ok=True)
            _run_git(["init", "-b", branch], cwd=work, check=True)
            _run_git(["remote", "add", "origin", remote_url], cwd=work, check=True)

        _run_git(["config", "user.name", "github-actions[bot]"], cwd=work, check=True)
        _run_git(["config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"], cwd=work, check=True)

        dst_data = work / "data"
        dst_data.mkdir(parents=True, exist_ok=True)
        for fn in existing_allowlisted:
            shutil.copy2(data_dir / fn, dst_data / fn)

        _run_git(["add", "data"], cwd=work, check=True)
        status_proc = _run_git(["status", "--porcelain"], cwd=work, check=True)
        if not status_proc.stdout.strip():
            LOGGER.info("状态文件无变化，跳过提交与推送。")
            return {"pushed": False, "reason": "no_changes", "files": existing_allowlisted}

        now_bj = dt.datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")
        msg = commit_message or f"chore(state): update monitor state ({now_bj} CST)"
        _run_git(["commit", "-m", msg], cwd=work, check=True)
        # Strict non-force push prevents silent overwrite on concurrent updates.
        _run_git(["push", "origin", f"HEAD:refs/heads/{branch}"], cwd=work, check=True, extra_env=auth_env)
        LOGGER.info("已将状态文件 %s 推送至分支 %s。", existing_allowlisted, branch)
        return {"pushed": True, "reason": "pushed", "files": existing_allowlisted, "branch_created": not branch_existed}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="GitHub Actions runner wrapper for A-share value monitor")
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Validate trigger, deduplicate, and run monitor.py")
    run_p.add_argument("--config", default="config.json")
    run_p.add_argument("--event-name", default=os.environ.get("GITHUB_EVENT_NAME", ""))
    run_p.add_argument("--schedule", default=os.environ.get("GITHUB_EVENT_SCHEDULE", ""))
    run_p.add_argument("--manual-slot", default=os.environ.get("MANUAL_SLOT", ""))
    run_p.add_argument("--manual-date", default=os.environ.get("MANUAL_DATE", ""))
    run_p.add_argument("--dry-run", default=os.environ.get("DRY_RUN", "false"))
    run_p.add_argument("--force-rerun", default=os.environ.get("FORCE_RERUN", "false"))
    run_p.add_argument("--enforce-window", default=os.environ.get("ENFORCE_WINDOW", "false"))
    run_p.add_argument("--run-id", default=os.environ.get("GITHUB_RUN_ID", ""))

    rest_p = sub.add_parser("state-restore", help="Restore allowlisted state files from private state branch")
    rest_p.add_argument("--remote", default="origin")
    rest_p.add_argument("--branch", default="monitor-state")
    rest_p.add_argument("--data-dir", default="data")

    save_p = sub.add_parser("state-save", help="Save allowlisted state files to private state branch")
    save_p.add_argument("--remote", default="origin")
    save_p.add_argument("--branch", default="monitor-state")
    save_p.add_argument("--data-dir", default="data")
    save_p.add_argument("--dry-run", default=os.environ.get("DRY_RUN", "false"))

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    base_dir = Path(__file__).resolve().parent

    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            handlers=[logging.StreamHandler(sys.stdout)],
        )

    if args.command == "run":
        result = execute_run(
            base_dir=base_dir,
            config_rel=args.config,
            event_name=args.event_name,
            schedule_expr=args.schedule,
            manual_slot=args.manual_slot,
            manual_date=args.manual_date,
            dry_run=_parse_bool(args.dry_run, default=False),
            force_rerun=_parse_bool(args.force_rerun, default=False),
            enforce_window=_parse_bool(args.enforce_window, default=False),
            run_id=args.run_id,
            intraday_max_delay_seconds=_parse_int_env(
                os.environ.get("INTRADAY_MAX_DELAY_SECONDS"), INTRADAY_MAX_DELAY_SECONDS, 60, 1740
            ),
            stationary_max_delay_seconds=_parse_int_env(
                os.environ.get("STATIONARY_MAX_DELAY_SECONDS"), STATIONARY_MAX_DELAY_SECONDS, 60, 3600
            ),
            close_max_delay_seconds=_parse_int_env(
                os.environ.get("CLOSE_MAX_DELAY_SECONDS"), CLOSE_MAX_DELAY_SECONDS, 60, 7200
            ),
        )
        return int(result["exit_code"])

    if args.command == "state-restore":
        restore_state_from_branch(
            repo_dir=base_dir,
            remote=args.remote,
            branch=args.branch,
            data_dir=base_dir / args.data_dir,
        )
        return 0

    if args.command == "state-save":
        save_state_to_branch(
            repo_dir=base_dir,
            remote=args.remote,
            branch=args.branch,
            data_dir=base_dir / args.data_dir,
            dry_run=_parse_bool(args.dry_run, default=False),
        )
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
