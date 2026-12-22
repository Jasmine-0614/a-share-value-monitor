#!/usr/bin/env python3
"""A 股长期价值投资监控主程序 — 云端精简版（Antigravity Remote Agents + Web /automation）。

特性：
- 纯 Python 标准库实现（零第三方依赖），云端直连行情源（无代理/合盖/launchd 逻辑）。
- 所有时间严格使用北京时间（Asia/Shanghai）。
- 保留主备数据源自动切换、超时重试、以及“异常/超时/连续3次失败/恢复/切换原因”透明报告。
- 严禁在日志、SQLite 或 Bark 推送中输出任何明文密钥或凭据。
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import logging
import os
import re
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

BEIJING_TZ = ZoneInfo("Asia/Shanghai")
ALERT_LEVELS = ("L1", "L2", "L3", "L4")


def mask_secrets(text: str, extra_secrets: Optional[list[str]] = None) -> str:
    """对日志、SQLite 和推送文本中的潜在密钥/凭据进行脱敏。"""
    if not text:
        return text
    masked = text
    candidates = list(extra_secrets or [])
    for env_key in ("BARK_KEY", "API_KEY", "TOKEN"):
        val = os.environ.get(env_key)
        if val and len(val) >= 4:
            candidates.append(val)
    for secret in candidates:
        if secret and secret in masked:
            masked = masked.replace(secret, "***REDACTED***")
    masked = re.sub(r"(://[^:/@\s]+:)([^@/\s]+)(@)", r"\1***\3", masked)
    return masked


def load_dotenv_file(dotenv_path: Path) -> None:
    """轻量读取 .env 文件（不覆盖已存在的环境变量）。"""
    if not dotenv_path.exists():
        return
    for raw in dotenv_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def load_config(config_path: Path) -> dict[str, Any]:
    return json.loads(config_path.read_text(encoding="utf-8"))


def is_sse_trading_day(day: dt.date, config: dict[str, Any]) -> bool:
    """判断是否上交所交易日（排除周末及配置节假日）。"""
    if day.weekday() >= 5:
        return False
    year_str = str(day.year)
    holidays = set(config.get("sse_holidays", {}).get(year_str, []))
    return day.isoformat() not in holidays


def due_stocks_for_slot(
    stocks: list[dict[str, Any]],
    states: dict[str, dict[str, Any]],
    slot_hm: str,
    config: dict[str, Any],
) -> list[dict[str, Any]]:
    """逐股检查 SQLite 中当前档位，仅返回本次候选时点到点的股票。"""
    tier_schedules = config["tier_schedules"]
    due: list[dict[str, Any]] = []
    for stock in stocks:
        code = stock["code"]
        tier = int(states[code]["current_tier"])
        allowed_slots = tier_schedules.get(str(tier), [])
        if slot_hm in allowed_slots:
            due.append(stock)
    return due


def get_level_thresholds(stock: dict[str, Any]) -> dict[str, float]:
    return {
        "L1": float(stock["fair_high"]),
        "L2": float(stock["buy_high"]),
        "L3": float(stock["pe_mos15"]),
        "L4": float(stock["buy_low"]),
    }


def _level_triggered(level: str, price: float, threshold: float) -> bool:
    if level == "L4":
        return price < threshold
    return price <= threshold


@dataclasses.dataclass
class EvaluationResult:
    new_state: dict[str, Any]
    events: list[dict[str, Any]]
    immediate_bark_messages: list[str]


def _default_state_for_stock(stock: dict[str, Any]) -> dict[str, Any]:
    return {
        "code": stock["code"],
        "current_tier": int(stock.get("initial_tier", 1)),
        "high_recovery_streak": 0,
        "mid_recovery_streak": 0,
        "last_close_date": None,
        "last_close_price": None,
        "last_price": None,
        "last_price_time": None,
        "buy_zone_state": "none",  # none | in_zone | below_low
        "alerts_active": {lv: False for lv in ALERT_LEVELS},
        "alert_recovery_streaks": {lv: 0 for lv in ALERT_LEVELS},
    }


def evaluate_price_update(
    stock: dict[str, Any],
    state: dict[str, Any],
    price: float,
    trade_date: str,
    timestamp_bj: str,
    is_close_check: bool,
    config: dict[str, Any],
    intraday_low: Optional[float] = None,
) -> EvaluationResult:
    """核心状态机：单股独立升降档、跳空穿多档合并、四级预警去重与两日收盘恢复、理想买入区间即时推送。"""
    s = json.loads(json.dumps(state))
    events: list[dict[str, Any]] = []
    immediate_msgs: list[str] = []

    buffer_mult = 1.0 + float(config.get("downgrade_buffer_pct", 0.02))
    req_days = int(config.get("consecutive_close_days_required", 2))
    use_low = bool(config.get("trigger_tier_on_intraday_low", False))

    check_price = price
    if use_low and intraday_low is not None:
        check_price = min(price, intraday_low)

    fair_high = float(stock["fair_high"])
    fair_mid = float(stock["fair_mid"])
    buy_high = float(stock["buy_high"])
    buy_low = float(stock["buy_low"])
    code = stock["code"]
    name = stock["name"]

    s["last_price"] = round(price, 4)
    s["last_price_time"] = timestamp_bj

    # 1) 盘中/监测时刻立即升档（支持跳空穿多档合并）
    old_tier = int(s["current_tier"])
    target_tier = old_tier
    if check_price < fair_mid:
        target_tier = max(target_tier, 3)
    elif check_price <= fair_high:
        target_tier = max(target_tier, 2)

    if target_tier > old_tier:
        s["current_tier"] = target_tier
        if target_tier == 3:
            s["mid_recovery_streak"] = 0
            s["high_recovery_streak"] = 0
        elif target_tier == 2:
            s["high_recovery_streak"] = 0
        msg = (
            f"【档位上调】{name}({code}) 现价 {price:.2f}元 "
            f"（核验价 {check_price:.2f}元）：档位 {old_tier} → 档位 {target_tier}"
        )
        events.append({"type": "tier_upgrade", "code": code, "from": old_tier, "to": target_tier, "message": msg})

    # 2) 收盘检查：同一交易日幂等（15:30 仅核实收盘数据，不重复累加天数）
    if is_close_check:
        prev_date = s.get("last_close_date")
        is_new_day = prev_date != trade_date
        s["last_close_date"] = trade_date
        s["last_close_price"] = round(price, 4)

        if is_new_day:
            s["_prev_high_recovery_streak"] = int(s.get("high_recovery_streak", 0))
            s["_prev_mid_recovery_streak"] = int(s.get("mid_recovery_streak", 0))
            s["_prev_alert_recovery_streaks"] = dict(s.get("alert_recovery_streaks", {}))

        base_high = int(s.get("_prev_high_recovery_streak", 0))
        base_mid = int(s.get("_prev_mid_recovery_streak", 0))
        base_alerts = dict(s.get("_prev_alert_recovery_streaks", {lv: 0 for lv in ALERT_LEVELS}))

        s["high_recovery_streak"] = (base_high + 1) if price > fair_high * buffer_mult else 0
        s["mid_recovery_streak"] = (base_mid + 1) if price > fair_mid * buffer_mult else 0

        cur_tier = int(s["current_tier"])
        downgraded_to = cur_tier
        if cur_tier == 3:
            if s["high_recovery_streak"] >= req_days:
                downgraded_to = 1
            elif s["mid_recovery_streak"] >= req_days:
                downgraded_to = 2
        elif cur_tier == 2:
            if s["high_recovery_streak"] >= req_days:
                downgraded_to = 1

        if downgraded_to < cur_tier:
            s["current_tier"] = downgraded_to
            msg = (
                f"【自动降档】{name}({code}) 连续 {req_days} 个交易日收盘高于阈值上方 2% "
                f"(收盘 {price:.2f}元)：档位 {cur_tier} → 档位 {downgraded_to}"
            )
            events.append(
                {"type": "tier_downgrade", "code": code, "from": cur_tier, "to": downgraded_to, "message": msg}
            )

        thresholds = get_level_thresholds(stock)
        recovered_levels: list[str] = []
        for lv in ALERT_LEVELS:
            th = thresholds[lv]
            if price > th * buffer_mult:
                s["alert_recovery_streaks"][lv] = int(base_alerts.get(lv, 0)) + 1
                if s["alerts_active"].get(lv) and s["alert_recovery_streaks"][lv] >= req_days:
                    s["alerts_active"][lv] = False
                    recovered_levels.append(lv)
            else:
                s["alert_recovery_streaks"][lv] = 0
        if recovered_levels:
            events.append(
                {
                    "type": "alert_recovered",
                    "code": code,
                    "levels": recovered_levels,
                    "message": f"【预警资格恢复】{name}({code}) {','.join(recovered_levels)} 已连续 {req_days} 日收盘高于阈值 2% 以上",
                }
            )

    # 3) 四级预警触发（跳空穿多级合并为 1 条，去重）
    thresholds = get_level_thresholds(stock)
    newly_triggered: list[str] = []
    for lv in ALERT_LEVELS:
        th = thresholds[lv]
        if _level_triggered(lv, price, th) and not s["alerts_active"].get(lv):
            s["alerts_active"][lv] = True
            s["alert_recovery_streaks"][lv] = 0
            newly_triggered.append(f"{lv}(≤{th:.2f})" if lv != "L4" else f"{lv}(<{th:.2f})")
    if newly_triggered:
        events.append(
            {
                "type": "alert_triggered",
                "code": code,
                "levels": newly_triggered,
                "message": f"【价格预警】{name}({code}) 现价 {price:.2f}元 触发 {' / '.join(newly_triggered)}",
            }
        )

    # 4) 理想买入区间即时 Bark 推送（状态去重）
    old_buy_state = s.get("buy_zone_state", "none")
    if price < buy_low:
        new_buy_state = "below_low"
    elif price <= buy_high:
        new_buy_state = "in_zone"
    else:
        new_buy_state = "none"

    if new_buy_state != old_buy_state:
        s["buy_zone_state"] = new_buy_state
        if new_buy_state == "in_zone":
            msg = (
                f"【理想买入区间】{name}({code}) 现价 {price:.2f}元，"
                f"已进入理想买入区间 [{buy_low:.2f}, {buy_high:.2f}]（北京时间 {timestamp_bj}）"
            )
            immediate_msgs.append(msg)
            events.append({"type": "ideal_buy_zone", "code": code, "zone": "in_zone", "message": msg})
        elif new_buy_state == "below_low":
            msg = (
                f"【跌破理想买入下限】{name}({code}) 现价 {price:.2f}元，"
                f"已低于下限 {buy_low:.2f}元（北京时间 {timestamp_bj}）"
            )
            immediate_msgs.append(msg)
            events.append({"type": "ideal_buy_zone", "code": code, "zone": "below_low", "message": msg})

    return EvaluationResult(new_state=s, events=events, immediate_bark_messages=immediate_msgs)


class QuoteSourceError(RuntimeError):
    """单个行情源抓取失败。"""


@dataclasses.dataclass
class QuoteResult:
    code: str
    price: float
    prev_close: Optional[float]
    intraday_low: Optional[float]
    source: str
    quote_time: str


class StockMonitorDB:
    """SQLite 持久化存储：单股状态、价格快照、事件日志、数据源健康状态。"""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(db_path))
        self.conn.row_factory = sqlite3.Row
        self.init_schema()

    def init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS stock_state (
                code TEXT PRIMARY KEY,
                state_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS quotes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trade_date TEXT NOT NULL,
                slot_hm TEXT NOT NULL,
                code TEXT NOT NULL,
                price REAL NOT NULL,
                prev_close REAL,
                intraday_low REAL,
                source TEXT NOT NULL,
                quote_time TEXT NOT NULL,
                recorded_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trade_date TEXT NOT NULL,
                code TEXT,
                event_type TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS source_health (
                source_name TEXT PRIMARY KEY,
                consecutive_failures INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                updated_at TEXT NOT NULL
            );
            """
        )
        self.conn.commit()

    def load_or_init_states(self, stocks: list[dict[str, Any]], now_str: str) -> dict[str, dict[str, Any]]:
        states: dict[str, dict[str, Any]] = {}
        for stock in stocks:
            code = stock["code"]
            row = self.conn.execute("SELECT state_json FROM stock_state WHERE code = ?", (code,)).fetchone()
            if row:
                states[code] = json.loads(row["state_json"])
            else:
                st = _default_state_for_stock(stock)
                self.save_state(code, st, now_str)
                states[code] = st
        return states

    def save_state(self, code: str, state: dict[str, Any], now_str: str) -> None:
        self.conn.execute(
            """
            INSERT INTO stock_state (code, state_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(code) DO UPDATE SET state_json = excluded.state_json, updated_at = excluded.updated_at
            """,
            (code, json.dumps(state, ensure_ascii=False), now_str),
        )
        self.conn.commit()

    def record_quote(self, trade_date: str, slot_hm: str, q: QuoteResult, now_str: str) -> None:
        self.conn.execute(
            """
            INSERT INTO quotes (trade_date, slot_hm, code, price, prev_close, intraday_low, source, quote_time, recorded_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (trade_date, slot_hm, q.code, q.price, q.prev_close, q.intraday_low, q.source, q.quote_time, now_str),
        )
        self.conn.commit()

    def record_event(self, trade_date: str, code: Optional[str], event_type: str, message: str, now_str: str) -> None:
        self.conn.execute(
            "INSERT INTO events (trade_date, code, event_type, message, created_at) VALUES (?, ?, ?, ?, ?)",
            (trade_date, code, event_type, mask_secrets(message), now_str),
        )
        self.conn.commit()

    def update_source_health(self, source_name: str, ok: bool, error: Optional[str], now_str: str) -> tuple[int, int]:
        row = self.conn.execute(
            "SELECT consecutive_failures FROM source_health WHERE source_name = ?", (source_name,)
        ).fetchone()
        prev_fail = int(row["consecutive_failures"]) if row else 0
        new_fail = 0 if ok else prev_fail + 1
        self.conn.execute(
            """
            INSERT INTO source_health (source_name, consecutive_failures, last_error, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(source_name) DO UPDATE SET
                consecutive_failures = excluded.consecutive_failures,
                last_error = excluded.last_error,
                updated_at = excluded.updated_at
            """,
            (source_name, new_fail, mask_secrets(error or "") if error else None, now_str),
        )
        self.conn.commit()
        return prev_fail, new_fail

    def close(self) -> None:
        self.conn.close()


def fetch_quote_eastmoney(stock: dict[str, Any], timeout: int = 8) -> QuoteResult:
    """主数据源：东方财富公开行情接口（云端直连，未复权实时/收盘价）。"""
    secid = stock["eastmoney_secid"]
    url = (
        f"https://push2.eastmoney.com/api/qt/stock/get?"
        f"secid={urllib.parse.quote(secid)}&fields=f43,f44,f45,f46,f57,f58,f60,f86"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        data = payload.get("data") or {}
        raw_price = data.get("f43")
        if raw_price in (None, "-"):
            raise QuoteSourceError("东方财富返回空价格")
        price = float(raw_price) / 100.0
        prev_close = float(data["f60"]) / 100.0 if data.get("f60") not in (None, "-") else None
        low = float(data["f45"]) / 100.0 if data.get("f45") not in (None, "-") else None
        ts = data.get("f86")
        quote_time = (
            dt.datetime.fromtimestamp(int(ts), tz=BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")
            if ts
            else dt.datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")
        )
        return QuoteResult(
            code=stock["code"],
            price=price,
            prev_close=prev_close,
            intraday_low=low,
            source="eastmoney",
            quote_time=quote_time,
        )
    except Exception as exc:
        raise QuoteSourceError(f"eastmoney 抓取失败: {type(exc).__name__}: {exc}") from exc


def fetch_quote_sina(stock: dict[str, Any], timeout: int = 8) -> QuoteResult:
    """备数据源：新浪财经行情接口（云端直连，未复权实时/收盘价）。"""
    sym = stock["sina_symbol"]
    url = f"https://hq.sinajs.cn/list={urllib.parse.quote(sym)}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("gbk", errors="replace")
        m = re.search(r'"([^"]+)"', raw)
        if not m:
            raise QuoteSourceError("新浪行情返回格式异常")
        parts = m.group(1).split(",")
        if len(parts) < 32:
            raise QuoteSourceError("新浪行情字段不足")
        prev_close = float(parts[2])
        price = float(parts[3])
        low = float(parts[5])
        if price <= 0:
            raise QuoteSourceError("新浪行情当前价为 0")
        quote_time = f"{parts[30]} {parts[31]}"
        return QuoteResult(
            code=stock["code"],
            price=price,
            prev_close=prev_close,
            intraday_low=low,
            source="sina",
            quote_time=quote_time,
        )
    except Exception as exc:
        raise QuoteSourceError(f"sina 抓取失败: {type(exc).__name__}: {exc}") from exc


class DataSourceManager:
    """主备行情切换管理器（含超时重试）：错误/超时/连续3次失败/恢复/切换原因全部显式报告。"""

    def __init__(
        self,
        db: StockMonitorDB,
        fetchers: Optional[dict[str, Callable[[dict[str, Any], int], QuoteResult]]] = None,
        primary: str = "eastmoney",
        backup: str = "sina",
        timeout: int = 8,
        retries_per_source: int = 1,
        fail_threshold: int = 3,
    ) -> None:
        self.db = db
        self.fetchers = fetchers or {
            "eastmoney": fetch_quote_eastmoney,
            "sina": fetch_quote_sina,
        }
        self.primary = primary
        self.backup = backup
        self.timeout = timeout
        self.retries_per_source = max(0, int(retries_per_source))
        self.fail_threshold = fail_threshold

    def _try_source(self, source_name: str, stock: dict[str, Any]) -> tuple[Optional[QuoteResult], list[str]]:
        errs: list[str] = []
        attempts = 1 + self.retries_per_source
        for i in range(1, attempts + 1):
            try:
                return self.fetchers[source_name](stock, self.timeout), errs
            except Exception as exc:
                errs.append(mask_secrets(f"第{i}次({type(exc).__name__}: {exc})"))
        return None, errs

    def fetch_with_failover(
        self, stock: dict[str, Any], now_str: str
    ) -> tuple[Optional[QuoteResult], list[str]]:
        notices: list[str] = []

        # 1) 主源（含重试）
        q, p_errs = self._try_source(self.primary, stock)
        if q is not None:
            prev_fail, _ = self.db.update_source_health(self.primary, True, None, now_str)
            if prev_fail >= self.fail_threshold:
                notices.append(f"【数据源恢复】主源 {self.primary} 已恢复正常（此前连续失败 {prev_fail} 次）")
            if p_errs:
                notices.append(
                    f"【重试成功】{stock['code']} 主源 {self.primary} 经重试成功（此前错误：{'；'.join(p_errs)}）"
                )
            return q, notices

        primary_err_text = "；".join(p_errs)
        _, new_fail = self.db.update_source_health(self.primary, False, primary_err_text, now_str)
        if new_fail >= self.fail_threshold:
            notices.append(f"【数据源异常】主源 {self.primary} 已连续失败 {new_fail} 次，原因：{primary_err_text}")

        # 2) 主源失败后切换备源（含重试），显式写明切换原因
        bq, b_errs = self._try_source(self.backup, stock)
        if bq is not None:
            prev_b_fail, _ = self.db.update_source_health(self.backup, True, None, now_str)
            notices.append(
                f"【通道切换】{stock['code']} 主源 {self.primary} 失败（{primary_err_text}），已切换备源 {self.backup} 成功取数"
            )
            if prev_b_fail >= self.fail_threshold:
                notices.append(f"【数据源恢复】备源 {self.backup} 已恢复正常")
            return bq, notices

        backup_err_text = "；".join(b_errs)
        _, new_b_fail = self.db.update_source_health(self.backup, False, backup_err_text, now_str)
        notices.append(
            f"【双源均失败】{stock['code']} 主源 {self.primary}({primary_err_text}) 与备源 {self.backup}({backup_err_text}) 均不可用"
            f"（备源连续失败 {new_b_fail} 次）"
        )
        return None, notices


def send_bark_notification(
    title: str,
    body: str,
    config: dict[str, Any],
    dry_run: bool = False,
) -> dict[str, Any]:
    """发送 Bark 推送（分组固定 StockMonitor，日志与返回严格脱敏）。"""
    bark_cfg = config.get("bark", {})
    group = bark_cfg.get("group", "StockMonitor")
    enabled = os.environ.get(bark_cfg.get("enabled_env", "BARK_ENABLED"), "false").lower() == "true"
    server = os.environ.get(bark_cfg.get("server_url_env", "BARK_SERVER_URL"), "https://api.day.app").rstrip("/")
    key = os.environ.get(bark_cfg.get("key_env", "BARK_KEY"), "").strip()

    safe_title = mask_secrets(title)
    safe_body = mask_secrets(body)

    if dry_run or not enabled or not key or key == "YOUR_BARK_KEY_HERE":
        return {"sent": False, "reason": "dry_run_or_disabled_or_missing_key", "group": group, "title": safe_title}

    url = f"{server}/{urllib.parse.quote(key)}/"
    payload = json.dumps(
        {"title": safe_title, "body": safe_body, "group": group},
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        timeout = int(bark_cfg.get("timeout_seconds", 8))
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return {"sent": resp.status == 200, "status": resp.status, "group": group}
    except Exception as exc:
        return {"sent": False, "reason": mask_secrets(f"{type(exc).__name__}: {exc}"), "group": group}


def build_daily_summary(
    stocks: list[dict[str, Any]],
    states: dict[str, dict[str, Any]],
    trade_date: str,
) -> str:
    """构建每日 15:00 Bark 汇总消息（仅读取 SQLite 状态，不额外触发抓数）。"""
    lines = [f"A股价值监控日报（{trade_date} 北京时间）"]
    for stock in stocks:
        code = stock["code"]
        st = states[code]
        tier = st["current_tier"]
        lp = st.get("last_price")
        lt = st.get("last_price_time") or "今日未抓取"
        price_str = f"{lp:.2f}元" if isinstance(lp, (int, float)) else "无数据"
        lines.append(
            f"- {stock['name']}({code}) | 档位{tier} | 最新:{price_str} ({lt}) "
            f"| 高上沿连涨:{st.get('high_recovery_streak',0)}日"
        )
    return "\n".join(lines)


def configure_logging(log_path: Path) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.FileHandler(log_path, encoding="utf-8"), logging.StreamHandler(sys.stdout)],
    )


def run_once(
    config: dict[str, Any],
    base_dir: Path,
    slot_hm: str,
    trade_date: dt.date,
    dry_run: bool = False,
    fetchers: Optional[dict[str, Callable[[dict[str, Any], int], QuoteResult]]] = None,
) -> int:
    logger = logging.getLogger("stock_monitor_cloud")
    trade_date_str = trade_date.isoformat()
    now_str = dt.datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")

    if not is_sse_trading_day(trade_date, config):
        logger.info("%s 非上交所交易日，直接退出。", trade_date_str)
        return 0

    db = StockMonitorDB(base_dir / config["db_path"])
    try:
        stocks = config["stocks"]
        states = db.load_or_init_states(stocks, now_str)
        due = due_stocks_for_slot(stocks, states, slot_hm, config)
        logger.info("时点 %s 到点需抓取股票: %s", slot_hm, [s["code"] for s in due] or "无")

        is_close_check = slot_hm in config.get("close_check_slots", ["15:00", "15:30"])
        immediate_alerts: list[str] = []
        source_notices: list[str] = []

        if due and not dry_run:
            ds_cfg = config.get("data_sources", {})
            dsm = DataSourceManager(
                db=db,
                fetchers=fetchers,
                primary=ds_cfg.get("primary", "eastmoney"),
                backup=ds_cfg.get("backup", "sina"),
                timeout=int(ds_cfg.get("timeout_seconds", 8)),
                retries_per_source=int(ds_cfg.get("retries_per_source", 1)),
                fail_threshold=int(ds_cfg.get("consecutive_failure_alert_threshold", 3)),
            )
            for stock in due:
                q, notices = dsm.fetch_with_failover(stock, now_str)
                source_notices.extend(notices)
                for n in notices:
                    db.record_event(trade_date_str, stock["code"], "source_notice", n, now_str)
                if q is None:
                    continue
                db.record_quote(trade_date_str, slot_hm, q, now_str)
                ev = evaluate_price_update(
                    stock=stock,
                    state=states[stock["code"]],
                    price=q.price,
                    trade_date=trade_date_str,
                    timestamp_bj=q.quote_time,
                    is_close_check=is_close_check,
                    config=config,
                    intraday_low=q.intraday_low,
                )
                states[stock["code"]] = ev.new_state
                db.save_state(stock["code"], ev.new_state, now_str)
                for e in ev.events:
                    db.record_event(trade_date_str, stock["code"], e["type"], e["message"], now_str)
                immediate_alerts.extend(ev.immediate_bark_messages)

        # 即时推送：理想买入区间 / 数据源异常、重试、切换与恢复
        for msg in immediate_alerts + source_notices:
            res = send_bark_notification("StockMonitor 重要提醒", msg, config, dry_run=dry_run)
            logger.info("Bark 即时通知结果: %s", mask_secrets(str(res)))

        # 每日 15:00 统一汇总推送
        if slot_hm == config.get("daily_summary_slot", "15:00"):
            summary = build_daily_summary(stocks, states, trade_date_str)
            res = send_bark_notification(f"StockMonitor 日报 {trade_date_str}", summary, config, dry_run=dry_run)
            logger.info("Bark 15:00 汇总结果: %s", mask_secrets(str(res)))
        return 0
    finally:
        db.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="A 股长期价值投资监控脚本（云端精简版）")
    parser.add_argument("--config", default="config.json", help="配置文件路径")
    parser.add_argument("--slot", default=None, help="指定监测时点 HH:MM（北京时间），默认取当前北京时间")
    parser.add_argument("--date", default=None, help="指定日期 YYYY-MM-DD（北京时间），默认今日")
    parser.add_argument("--dry-run", action="store_true", help="仅做日历与到点股票检查，不联网抓数与推送")
    parser.add_argument("--init-db", action="store_true", help="仅初始化 SQLite 数据库")
    args = parser.parse_args()

    base_dir = Path(__file__).resolve().parent
    load_dotenv_file(base_dir / ".env")
    config = load_config(base_dir / args.config)
    configure_logging(base_dir / config.get("log_path", "logs/stock_monitor.log"))

    now_bj = dt.datetime.now(BEIJING_TZ)
    trade_date = dt.date.fromisoformat(args.date) if args.date else now_bj.date()
    slot_hm = args.slot or now_bj.strftime("%H:%M")

    if args.init_db:
        db = StockMonitorDB(base_dir / config["db_path"])
        db.load_or_init_states(config["stocks"], now_bj.strftime("%Y-%m-%d %H:%M:%S"))
        db.close()
        logging.getLogger("stock_monitor_cloud").info("SQLite 数据库初始化完成。")
        return 0

    if slot_hm not in config.get("candidate_slots", []):
        logging.getLogger("stock_monitor_cloud").info("当前北京时间 %s 不在候选时点内，跳过。", slot_hm)
        return 0

    return run_once(config=config, base_dir=base_dir, slot_hm=slot_hm, trade_date=trade_date, dry_run=args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
