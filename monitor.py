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
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

BEIJING_TZ = ZoneInfo("Asia/Shanghai")
ALERT_LEVELS = ("L1", "L2", "L3", "L4")
TIER_LABELS: dict[int, str] = {
    1: "高于合理价值区间",
    2: "处于合理价值区间",
    3: "低于合理价格均值",
}


def tier_label(tier: int) -> str:
    """将内部档位编号映射为推送展示文案。"""
    return TIER_LABELS.get(int(tier), f"未知估值状态({tier})")


def compute_change_pct(price: float, prev_close: Optional[float]) -> Optional[float]:
    """根据现价与昨收计算涨跌幅（百分比，保留 2 位小数）。"""
    if prev_close is None or prev_close <= 0:
        return None
    return round((float(price) - float(prev_close)) / float(prev_close) * 100.0, 2)


def format_change_pct(change_pct: Optional[float]) -> str:
    """格式化涨跌幅展示字符串（带正负号，两位小数）。"""
    if change_pct is None:
        return "未知"
    val = float(change_pct)
    if val > 0:
        return f"+{val:.2f}%"
    if val < 0:
        return f"{val:.2f}%"
    return "0.00%"


def _extract_secret_fragments(raw_val: str) -> list[str]:
    """从单个或多个 Bark Key/URL 中提取待脱敏完整值与路径密钥片段。"""
    fragments: list[str] = []
    for item in re.split(r"[\n,;]+", raw_val):
        s = item.strip()
        if not s or len(s) < 4:
            continue
        fragments.append(s)
        stripped = s.rstrip("/")
        if stripped and stripped != s:
            fragments.append(stripped)
        if "://" in s:
            parsed = urllib.parse.urlsplit(s)
            for seg in parsed.path.split("/"):
                seg = seg.strip()
                if len(seg) >= 4:
                    fragments.append(seg)
    return fragments


def mask_secrets(text: str, extra_secrets: Optional[list[str]] = None) -> str:
    """对日志、SQLite 和推送文本中的潜在密钥/凭据进行脱敏。"""
    if not text:
        return text
    masked = text
    candidates: list[str] = []
    for s in extra_secrets or []:
        if s:
            candidates.extend(_extract_secret_fragments(s))
    for env_key in ("BARK_KEY", "BARK_URL_2", "BARK_EXTRA_URLS", "API_KEY", "TOKEN"):
        val = os.environ.get(env_key)
        if val:
            candidates.extend(_extract_secret_fragments(val))
    # Mask longer strings first so full URLs are replaced before inner key segments.
    for secret in sorted(set(candidates), key=len, reverse=True):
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


def get_mos15_info(stock: dict[str, Any]) -> tuple[str, float]:
    """返回标的的 15% 安全边际估值方法标签（PE法/PB法）与阈值价格。"""
    if stock.get("pb_mos15") is not None:
        return "PB法", float(stock["pb_mos15"])
    if stock.get("pe_mos15") is not None:
        return "PE法", float(stock["pe_mos15"])
    method = str(stock.get("valuation_method", "")).strip()
    label = f"{method}法" if method and not method.endswith("法") else method
    return label, float(stock["mos15"])


def get_level_thresholds(stock: dict[str, Any]) -> dict[str, float]:
    _, mos15 = get_mos15_info(stock)
    return {
        "L1": float(stock["fair_high"]),
        "L2": float(stock["buy_high"]),
        "L3": mos15,
        "L4": float(stock["buy_low"]),
    }


def is_in_buy_zone_or_mos15(stock: dict[str, Any], price: float) -> bool:
    """判断价格是否处于/跌破理想买入区间（<= buy_high）或小于等于 15% 安全边际阈值。"""
    buy_high = float(stock["buy_high"])
    _, mos_price = get_mos15_info(stock)
    return price <= buy_high or price <= mos_price


def describe_buy_zone_or_mos15(stock: dict[str, Any], price: float) -> str:
    """生成明确标明理想买入区间与 15% 安全边际触发情况的描述文案。"""
    buy_low = float(stock["buy_low"])
    buy_high = float(stock["buy_high"])
    mos_method, mos_price = get_mos15_info(stock)
    parts: list[str] = []
    if price < buy_low:
        parts.append(f"跌破理想买入区间（下限 {buy_low:.2f}元）")
    elif price <= buy_high:
        parts.append(f"处于理想买入区间 [{buy_low:.2f}, {buy_high:.2f}]")
    if price <= mos_price:
        parts.append(f"小于等于{mos_method}15%安全边际 {mos_price:.2f}元")
    return "，且".join(parts)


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
        "last_change_pct": None,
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
    change_pct: Optional[float] = None,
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
    s["last_change_pct"] = round(float(change_pct), 2) if change_pct is not None else None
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

    # 2) 收盘检查：同一交易日幂等（重复触发不累加天数）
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
    l3_newly_triggered = False
    for lv in ALERT_LEVELS:
        th = thresholds[lv]
        if _level_triggered(lv, price, th) and not s["alerts_active"].get(lv):
            s["alerts_active"][lv] = True
            s["alert_recovery_streaks"][lv] = 0
            if lv == "L3":
                l3_newly_triggered = True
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
    cur_val_label = tier_label(int(s["current_tier"]))
    pct_str = format_change_pct(s.get("last_change_pct"))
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
                f"【处于理想买入区间】{name}({code}) 现价 {price:.2f}元（涨跌幅 {pct_str}），"
                f"处于理想买入区间 [{buy_low:.2f}, {buy_high:.2f}]，"
                f"当前估值：{cur_val_label}（北京时间 {timestamp_bj}）"
            )
            immediate_msgs.append(msg)
            events.append({"type": "ideal_buy_zone", "code": code, "zone": "in_zone", "message": msg})
        elif new_buy_state == "below_low":
            msg = (
                f"【跌破理想买入区间】{name}({code}) 现价 {price:.2f}元（涨跌幅 {pct_str}），"
                f"跌破理想买入区间（下限 {buy_low:.2f}元），"
                f"当前估值：{cur_val_label}（北京时间 {timestamp_bj}）"
            )
            immediate_msgs.append(msg)
            events.append({"type": "ideal_buy_zone", "code": code, "zone": "below_low", "message": msg})

    # 5) 15% 安全边际（L3）即时 Bark 推送（与 L3 预警去重及连续 2 日收盘 +2% 恢复联动，对所有标的生效）
    if l3_newly_triggered:
        mos_method, mos_price = get_mos15_info(stock)
        mos_msg = (
            f"【触及15%安全边际】{name}({code}) 现价 {price:.2f}元（涨跌幅 {pct_str}），"
            f"小于等于{mos_method}15%安全边际 {mos_price:.2f}元，"
            f"当前估值：{cur_val_label}（北京时间 {timestamp_bj}）"
        )
        immediate_msgs.append(mos_msg)
        events.append({"type": "mos15_alert", "code": code, "method": mos_method, "threshold": mos_price, "message": mos_msg})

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
    change_pct: Optional[float] = None

    def __post_init__(self) -> None:
        if self.change_pct is None:
            self.change_pct = compute_change_pct(self.price, self.prev_close)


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
                change_pct REAL,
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
        # Seamlessly migrate existing SQLite DBs created before change_pct was added
        cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(quotes)").fetchall()}
        if "change_pct" not in cols:
            self.conn.execute("ALTER TABLE quotes ADD COLUMN change_pct REAL")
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
            INSERT INTO quotes (trade_date, slot_hm, code, price, prev_close, intraday_low, change_pct, source, quote_time, recorded_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                trade_date,
                slot_hm,
                q.code,
                q.price,
                q.prev_close,
                q.intraday_low,
                q.change_pct,
                q.source,
                q.quote_time,
                now_str,
            ),
        )
        self.conn.commit()

    def get_quotes_by_date_window(
        self,
        trade_date: str,
        *,
        before_slot: Optional[str] = None,
        from_slot: Optional[str] = None,
        to_slot: Optional[str] = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """按交易日与时点区间查询已抓取快照（before_slot 为 <，from_slot 为 >=，to_slot 为 <=）。"""
        sql = "SELECT slot_hm, code, price, prev_close, change_pct, quote_time FROM quotes WHERE trade_date = ?"
        params: list[Any] = [trade_date]
        if before_slot is not None:
            sql += " AND slot_hm < ?"
            params.append(before_slot)
        if from_slot is not None:
            sql += " AND slot_hm >= ?"
            params.append(from_slot)
        if to_slot is not None:
            sql += " AND slot_hm <= ?"
            params.append(to_slot)
        sql += " ORDER BY slot_hm ASC, id ASC"
        rows = self.conn.execute(sql, tuple(params)).fetchall()
        grouped: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            pct = r["change_pct"]
            if pct is None:
                pct = compute_change_pct(r["price"], r["prev_close"])
            grouped.setdefault(r["code"], []).append(
                {
                    "slot_hm": r["slot_hm"],
                    "price": float(r["price"]),
                    "change_pct": float(pct) if pct is not None else None,
                    "quote_time": r["quote_time"],
                }
            )
        return grouped

    def record_event(self, trade_date: str, code: Optional[str], event_type: str, message: str, now_str: str) -> None:
        self.conn.execute(
            "INSERT INTO events (trade_date, code, event_type, message, created_at) VALUES (?, ?, ?, ?, ?)",
            (trade_date, code, event_type, mask_secrets(message), now_str),
        )
        self.conn.commit()

    def has_today_buy_or_mos15_push(self, trade_date: str, code: str) -> bool:
        """检查标的当日是否已产生理想买入区间或 15% 安全边际推送记录。"""
        row = self.conn.execute(
            """
            SELECT 1 FROM events
            WHERE trade_date = ? AND code = ?
              AND event_type IN ('ideal_buy_zone', 'mos15_alert', 'close_buy_or_mos15_alert')
            LIMIT 1
            """,
            (trade_date, code),
        ).fetchone()
        return row is not None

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


def fetch_quote_eastmoney(stock: dict[str, Any], timeout: int = 10) -> QuoteResult:
    """备数据源（三源兜底）：东方财富公开行情接口（云端直连，未复权实时/收盘价与涨跌幅）。"""
    secid = stock["eastmoney_secid"]
    url = (
        f"https://push2.eastmoney.com/api/qt/stock/get?"
        f"secid={urllib.parse.quote(secid)}&fields=f43,f44,f45,f46,f57,f58,f60,f86,f170"
    )
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Referer": "https://quote.eastmoney.com/",
            "Accept": "application/json, text/plain, */*",
            "Connection": "close",
        },
    )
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
        raw_pct = data.get("f170")
        change_pct = (
            round(float(raw_pct) / 100.0, 2)
            if raw_pct not in (None, "-")
            else compute_change_pct(price, prev_close)
        )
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
            change_pct=change_pct,
        )
    except Exception as exc:
        raise QuoteSourceError(f"eastmoney 抓取失败: {type(exc).__name__}: {exc}") from exc


def fetch_quote_sina(stock: dict[str, Any], timeout: int = 10) -> QuoteResult:
    """主数据源：新浪财经行情接口（云端直连，未复权实时/收盘价与涨跌幅）。"""
    sym = stock["sina_symbol"]
    url = f"https://hq.sinajs.cn/list={urllib.parse.quote(sym)}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://finance.sina.com.cn",
            "Connection": "close",
        },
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
        change_pct = compute_change_pct(price, prev_close)
        quote_time = f"{parts[30]} {parts[31]}"
        return QuoteResult(
            code=stock["code"],
            price=price,
            prev_close=prev_close,
            intraday_low=low,
            source="sina",
            quote_time=quote_time,
            change_pct=change_pct,
        )
    except Exception as exc:
        raise QuoteSourceError(f"sina 抓取失败: {type(exc).__name__}: {exc}") from exc


def fetch_quote_tencent(stock: dict[str, Any], timeout: int = 10) -> QuoteResult:
    """备数据源：腾讯行情接口（qt.gtimg.cn，云端海外直连稳定，未复权实时/收盘价与涨跌幅）。"""
    sym = stock.get("tencent_symbol") or stock["sina_symbol"]
    url = f"https://qt.gtimg.cn/q={urllib.parse.quote(sym)}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://gu.qq.com/",
            "Connection": "close",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("gbk", errors="replace")
        m = re.search(r'"([^"]+)"', raw)
        if not m:
            raise QuoteSourceError("腾讯行情返回格式异常")
        parts = m.group(1).split("~")
        if len(parts) < 35:
            raise QuoteSourceError("腾讯行情字段不足")
        expected_digits = re.sub(r"\D", "", sym)
        if expected_digits and parts[2].strip() != expected_digits:
            raise QuoteSourceError(f"腾讯行情代码不匹配: {parts[2]!r} != {expected_digits!r}")
        price = float(parts[3])
        if price <= 0:
            raise QuoteSourceError("腾讯行情当前价为 0")
        prev_close = float(parts[4]) if parts[4].strip() not in ("", "0", "0.00") else None
        low = float(parts[34]) if parts[34].strip() not in ("", "0", "0.00") else None
        raw_pct = parts[32].strip()
        if raw_pct not in ("", "-"):
            change_pct: Optional[float] = round(float(raw_pct), 2)
        else:
            change_pct = compute_change_pct(price, prev_close)
        ts_digits = re.sub(r"\D", "", parts[30])
        if len(ts_digits) >= 14:
            quote_time = (
                f"{ts_digits[0:4]}-{ts_digits[4:6]}-{ts_digits[6:8]} "
                f"{ts_digits[8:10]}:{ts_digits[10:12]}:{ts_digits[12:14]}"
            )
        else:
            quote_time = dt.datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")
        return QuoteResult(
            code=stock["code"],
            price=price,
            prev_close=prev_close,
            intraday_low=low,
            source="tencent",
            quote_time=quote_time,
            change_pct=change_pct,
        )
    except Exception as exc:
        raise QuoteSourceError(f"tencent 抓取失败: {type(exc).__name__}: {exc}") from exc


class DataSourceManager:
    """多源行情切换管理器（含退避重试）：错误/超时/连续3次失败/恢复/切换原因全部显式报告。"""

    def __init__(
        self,
        db: StockMonitorDB,
        fetchers: Optional[dict[str, Callable[[dict[str, Any], int], QuoteResult]]] = None,
        primary: str = "eastmoney",
        backup: str = "sina",
        fallback_sources: Optional[list[str]] = None,
        timeout: int = 10,
        retries_per_source: int = 1,
        retry_backoff_seconds: float = 1.5,
        fail_threshold: int = 3,
        sleep_fn: Optional[Callable[[float], None]] = None,
    ) -> None:
        self.db = db
        self.fetchers = fetchers or {
            "eastmoney": fetch_quote_eastmoney,
            "sina": fetch_quote_sina,
            "tencent": fetch_quote_tencent,
        }
        self.primary = primary
        self.backup = backup
        self.timeout = timeout
        self.retries_per_source = max(0, int(retries_per_source))
        self.retry_backoff_seconds = max(0.0, float(retry_backoff_seconds))
        self.fail_threshold = fail_threshold
        self.sleep_fn = sleep_fn

        raw_chain: list[str] = [primary]
        if fallback_sources:
            raw_chain.extend(fallback_sources)
        elif backup:
            raw_chain.append(backup)
        # Preserve order, deduplicate, and restrict to configured fetchers (supports custom test mocks)
        ordered: list[str] = []
        for name in raw_chain:
            if name and name in self.fetchers and name not in ordered:
                ordered.append(name)
        if not ordered:
            ordered = list(self.fetchers.keys())
        self.source_chain: list[str] = ordered
        self.primary = ordered[0]
        self.backup = ordered[1] if len(ordered) > 1 else ordered[0]

    def _try_source(self, source_name: str, stock: dict[str, Any]) -> tuple[Optional[QuoteResult], list[str]]:
        errs: list[str] = []
        attempts = 1 + self.retries_per_source
        for i in range(1, attempts + 1):
            try:
                return self.fetchers[source_name](stock, self.timeout), errs
            except Exception as exc:
                errs.append(mask_secrets(f"第{i}次({type(exc).__name__}: {exc})"))
                if i < attempts and self.retry_backoff_seconds > 0:
                    (self.sleep_fn or time.sleep)(self.retry_backoff_seconds * i)
        return None, errs

    def fetch_with_failover(
        self, stock: dict[str, Any], now_str: str
    ) -> tuple[Optional[QuoteResult], list[str]]:
        notices: list[str] = []
        failed_details: list[str] = []

        for idx, source_name in enumerate(self.source_chain):
            q, errs = self._try_source(source_name, stock)
            if q is not None:
                prev_fail, _ = self.db.update_source_health(source_name, True, None, now_str)
                if idx == 0:
                    if prev_fail >= self.fail_threshold:
                        notices.append(f"【数据源恢复】主源 {source_name} 已恢复正常（此前连续失败 {prev_fail} 次）")
                    if errs:
                        notices.append(
                            f"【重试成功】{stock['code']} 主源 {source_name} 经重试成功（此前错误：{'；'.join(errs)}）"
                        )
                else:
                    retry_hint = f"（备源重试后成功：{'；'.join(errs)}）" if errs else ""
                    notices.append(
                        f"【通道切换】{stock['code']} {'；'.join(failed_details)}，"
                        f"已切换备源 {source_name} 成功取数{retry_hint}"
                    )
                    if prev_fail >= self.fail_threshold:
                        notices.append(f"【数据源恢复】备源 {source_name} 已恢复正常")
                return q, notices

            err_text = "；".join(errs)
            _, new_fail = self.db.update_source_health(source_name, False, err_text, now_str)
            role = "主源" if idx == 0 else "备源"
            failed_details.append(f"{role} {source_name} 失败（{err_text}）")
            if idx == 0 and new_fail >= self.fail_threshold:
                notices.append(f"【数据源异常】主源 {source_name} 已连续失败 {new_fail} 次，原因：{err_text}")

        label = "双源均失败" if len(self.source_chain) <= 2 else "全源均失败"
        notices.append(f"【{label}】{stock['code']} {'；'.join(failed_details)}，全部数据源均不可用")
        return None, notices


_BARK_PLACEHOLDERS = frozenset({"", "YOUR_BARK_KEY_HERE", "YOUR_SECOND_BARK_URL_HERE"})


def _normalize_bark_target(raw_value: str, default_server: str) -> Optional[str]:
    """将完整 Bark 地址或纯设备 Key 规范化为可 POST 的目标 URL。"""
    s = raw_value.strip()
    if not s or s in _BARK_PLACEHOLDERS:
        return None
    if s.startswith("http://") or s.startswith("https://"):
        return f"{s.rstrip('/')}/"
    server = default_server.rstrip("/") or "https://api.day.app"
    return f"{server}/{urllib.parse.quote(s)}/"


def resolve_bark_targets(config: dict[str, Any]) -> list[str]:
    """解析全部 Bark 推送目标（主地址 BARK_KEY + 额外地址 BARK_URL_2 / BARK_EXTRA_URLS），去重保序。"""
    bark_cfg = config.get("bark", {})
    primary_server = (
        os.environ.get(bark_cfg.get("server_url_env", "BARK_SERVER_URL"), "").strip() or "https://api.day.app"
    )
    primary_key = os.environ.get(bark_cfg.get("key_env", "BARK_KEY"), "").strip()

    extra_server = (
        os.environ.get(bark_cfg.get("extra_server_url_env", "BARK_SERVER_URL_2"), "").strip() or primary_server
    )
    extra_envs = bark_cfg.get("extra_url_envs", ["BARK_URL_2", "BARK_EXTRA_URLS"])

    urls: list[str] = []
    seen: set[str] = set()

    primary_url = _normalize_bark_target(primary_key, primary_server)
    if primary_url and primary_url not in seen:
        seen.add(primary_url)
        urls.append(primary_url)

    for env_name in extra_envs:
        raw_env = os.environ.get(env_name, "").strip()
        if not raw_env:
            continue
        for item in re.split(r"[\n,;]+", raw_env):
            target = _normalize_bark_target(item, extra_server)
            if target and target not in seen:
                seen.add(target)
                urls.append(target)

    return urls


def send_bark_notification(
    title: str,
    body: str,
    config: dict[str, Any],
    dry_run: bool = False,
) -> dict[str, Any]:
    """发送 Bark 推送到全部已配置地址（分组固定 StockMonitor，日志与返回严格脱敏）。"""
    bark_cfg = config.get("bark", {})
    group = bark_cfg.get("group", "StockMonitor")
    enabled = os.environ.get(bark_cfg.get("enabled_env", "BARK_ENABLED"), "false").lower() == "true"
    targets = resolve_bark_targets(config)

    safe_title = mask_secrets(title)
    safe_body = mask_secrets(body)

    if dry_run or not enabled or not targets:
        return {
            "sent": False,
            "reason": "dry_run_or_disabled_or_missing_key",
            "group": group,
            "title": safe_title,
            "total_targets": len(targets),
        }

    payload = json.dumps(
        {"title": safe_title, "body": safe_body, "group": group},
        ensure_ascii=False,
    ).encode("utf-8")
    timeout = int(bark_cfg.get("timeout_seconds", 8))

    target_results: list[dict[str, Any]] = []
    for idx, url in enumerate(targets, start=1):
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                target_results.append({"target": f"target_{idx}", "sent": resp.status == 200, "status": resp.status})
        except Exception as exc:
            target_results.append(
                {
                    "target": f"target_{idx}",
                    "sent": False,
                    "reason": mask_secrets(f"{type(exc).__name__}: {exc}", extra_secrets=[url]),
                }
            )

    sent_count = sum(1 for r in target_results if r["sent"])
    all_sent = sent_count == len(target_results)
    summary_res: dict[str, Any] = {
        "sent": all_sent,
        "sent_count": sent_count,
        "total_targets": len(target_results),
        "group": group,
        "results": target_results,
    }
    if len(target_results) == 1 and "status" in target_results[0]:
        summary_res["status"] = target_results[0]["status"]
    elif not all_sent:
        failed_reasons = [f"{r['target']}:{r.get('reason', r.get('status'))}" for r in target_results if not r["sent"]]
        summary_res["reason"] = "; ".join(failed_reasons)
    return summary_res


def build_daily_summary(
    stocks: list[dict[str, Any]],
    states: dict[str, dict[str, Any]],
    trade_date: str,
) -> str:
    """构建通用汇总消息（使用估值区间文案并包含涨跌幅）。"""
    lines = [f"A股价值监控日报（{trade_date} 北京时间）"]
    for stock in stocks:
        code = stock["code"]
        st = states[code]
        tier = int(st["current_tier"])
        lp = st.get("last_price")
        pct = st.get("last_change_pct")
        lt = st.get("last_price_time") or "今日未抓取"
        price_str = f"{lp:.2f}元({format_change_pct(pct)})" if isinstance(lp, (int, float)) else "无数据"
        lines.append(
            f"- {stock['name']}({code}) | {tier_label(tier)} | 最新:{price_str} ({lt}) "
            f"| 高于合理上沿连涨:{st.get('high_recovery_streak', 0)}日"
        )
    return "\n".join(lines)


def build_period_summary(
    stocks: list[dict[str, Any]],
    states: dict[str, dict[str, Any]],
    quotes_by_code: dict[str, list[dict[str, Any]]],
    trade_date: str,
    slot_hm: str,
    pre_tiers: Optional[dict[str, int]] = None,
) -> Optional[tuple[str, str]]:
    """构建 12:30 午间日报（12:30 前数据）或 14:30 尾盘日报（12:30 后余下数据）。

    仅覆盖处于合理价值区间（档位2）与低于合理价格均值（档位3）的标的；
    若无符合条件的标的，返回 None（静默跳过不推送）。
    """
    is_midday = slot_hm == "12:30"
    title = (
        f"StockMonitor 午间日报 {trade_date} 12:30"
        if is_midday
        else f"StockMonitor 尾盘日报 {trade_date} 14:30"
    )
    header = (
        f"A股价值监控午间日报（{trade_date} 12:30前数据）"
        if is_midday
        else f"A股价值监控尾盘日报（{trade_date} 12:30后余下数据）"
    )

    body_lines: list[str] = []
    for stock in stocks:
        code = stock["code"]
        st = states[code]
        tier = int(st["current_tier"])
        prev_tier = int(pre_tiers[code]) if pre_tiers and code in pre_tiers else tier
        qlist = quotes_by_code.get(code, [])

        if is_midday:
            if tier not in (2, 3):
                continue
        else:
            # 14:30 report covers current Tier 2/3 stocks plus any Tier 2/3 stock captured in this window.
            if tier not in (2, 3) and prev_tier not in (2, 3) and not qlist:
                continue

        status_text = tier_label(tier)
        if not is_midday and prev_tier in (2, 3) and tier == 1:
            status_text = f"{status_text}（已自动降档）"

        if qlist:
            snap_str = " | ".join(
                f"{q['slot_hm']} {q['price']:.2f}元({format_change_pct(q.get('change_pct'))})" for q in qlist
            )
        else:
            snap_str = "本时段无抓数记录"

        streak_part = f" | 高于合理上沿连涨:{st.get('high_recovery_streak', 0)}日" if tier in (2, 3) else ""
        body_lines.append(f"- {stock['name']}({code}) | {status_text}{streak_part}\n  {snap_str}")

    if not body_lines:
        return None

    return title, "\n".join([header, *body_lines])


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
        pre_tiers = {s["code"]: int(states[s["code"]]["current_tier"]) for s in stocks}
        due = due_stocks_for_slot(stocks, states, slot_hm, config)
        logger.info("时点 %s 到点需抓取股票: %s", slot_hm, [s["code"] for s in due] or "无")

        is_close_check = slot_hm in config.get("close_check_slots", ["15:30"])
        is_silent_slot = slot_hm in config.get("silent_slots", ["15:30"])
        tier1_move_threshold = float(config.get("tier1_move_alert_pct", 1.0))
        immediate_alerts: list[str] = []
        tier1_move_alerts: list[str] = []
        close_buy_or_mos15_alerts: list[str] = []
        source_notices: list[str] = []

        # 15:30 静默收盘抓数前，先快照当日盘中/日报抓数与当日已触发的买入区间/15%安全边际推送记录
        prior_quotes_by_code: dict[str, list[dict[str, Any]]] = {}
        prior_push_flags: dict[str, bool] = {}
        if is_silent_slot and is_close_check and due and not dry_run:
            prior_quotes_by_code = db.get_quotes_by_date_window(trade_date_str, before_slot=slot_hm)
            prior_push_flags = {s["code"]: db.has_today_buy_or_mos15_push(trade_date_str, s["code"]) for s in due}

        if due and not dry_run:
            ds_cfg = config.get("data_sources", {})
            dsm = DataSourceManager(
                db=db,
                fetchers=fetchers,
                primary=ds_cfg.get("primary", "sina"),
                backup=ds_cfg.get("backup", "tencent"),
                fallback_sources=ds_cfg.get("fallback_sources"),
                timeout=int(ds_cfg.get("timeout_seconds", 10)),
                retries_per_source=int(ds_cfg.get("retries_per_source", 1)),
                retry_backoff_seconds=float(ds_cfg.get("retry_backoff_seconds", 1.5)),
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
                    change_pct=q.change_pct,
                )
                states[stock["code"]] = ev.new_state
                db.save_state(stock["code"], ev.new_state, now_str)
                for e in ev.events:
                    db.record_event(trade_date_str, stock["code"], e["type"], e["message"], now_str)
                immediate_alerts.extend(ev.immediate_bark_messages)

                # 高于合理价值区间（档位1）：取消日报，仅在非静默时点且涨跌幅绝对值 >= 1% 时推送
                if not is_silent_slot and int(ev.new_state["current_tier"]) == 1 and q.change_pct is not None:
                    if abs(q.change_pct) >= tier1_move_threshold:
                        move_msg = (
                            f"【波动提醒】{stock['name']}({stock['code']}) 现价 {q.price:.2f}元"
                            f"（涨跌幅 {format_change_pct(q.change_pct)}），"
                            f"估值状态：{tier_label(1)}（北京时间 {q.quote_time}）"
                        )
                        db.record_event(trade_date_str, stock["code"], "tier1_move_alert", move_msg, now_str)
                        tier1_move_alerts.append(move_msg)

                # 全标的 15:30 收盘兜底推送：
                # 1) 15:30 抓数处于/跌破理想买入区间或 <= 15% 安全边际阈值；
                # 2) 当日此前日报/盘中抓数均未处于理想买入区间或 <= 15% 安全边际阈值；
                # 3) 当日未发送过理想买入区间或 <= 15% 安全边际阈值的即时推送。
                if is_silent_slot and is_close_check and is_in_buy_zone_or_mos15(stock, q.price):
                    prior_hit = any(
                        is_in_buy_zone_or_mos15(stock, pq["price"])
                        for pq in prior_quotes_by_code.get(stock["code"], [])
                    )
                    if not prior_hit and not prior_push_flags.get(stock["code"], False):
                        cond_desc = describe_buy_zone_or_mos15(stock, q.price)
                        cur_val_label = tier_label(int(ev.new_state["current_tier"]))
                        close_msg = (
                            f"【收盘触及提醒】{stock['name']}({stock['code']}) {slot_hm}收盘抓数 {q.price:.2f}元"
                            f"（涨跌幅 {format_change_pct(q.change_pct)}），{cond_desc}，"
                            f"当前估值：{cur_val_label}（北京时间 {q.quote_time}）"
                        )
                        db.record_event(trade_date_str, stock["code"], "close_buy_or_mos15_alert", close_msg, now_str)
                        close_buy_or_mos15_alerts.append(close_msg)

        if is_silent_slot:
            for msg in close_buy_or_mos15_alerts:
                res = send_bark_notification("StockMonitor 收盘重要提醒", msg, config, dry_run=dry_run)
                logger.info("Bark %s 收盘触及通知结果: %s", slot_hm, mask_secrets(str(res)))
            suppressed = len(immediate_alerts) + len(source_notices) + len(tier1_move_alerts)
            logger.info(
                "时点 %s 为静默收盘判据抓数，已完成收盘核实与状态更新；发送收盘触及推送 %d 条，跳过其余 Bark 推送 %d 条。",
                slot_hm,
                len(close_buy_or_mos15_alerts),
                suppressed,
            )
            return 0

        # 即时推送：处于/跌破理想买入区间、数据源异常/重试/切换/恢复
        for msg in immediate_alerts + source_notices:
            res = send_bark_notification("StockMonitor 重要提醒", msg, config, dry_run=dry_run)
            logger.info("Bark 即时通知结果: %s", mask_secrets(str(res)))

        # 高于合理价值区间（档位1）涨跌幅 >= 1% 波动推送
        for msg in tier1_move_alerts:
            res = send_bark_notification("StockMonitor 波动提醒", msg, config, dry_run=dry_run)
            logger.info("Bark 波动提醒结果: %s", mask_secrets(str(res)))

        # 12:30 午间日报（12:30前数据）与 14:30 尾盘日报（12:30后至14:30余下数据），仅针对档位2/3
        summary_slots = config.get("summary_slots", ["12:30", "14:30"])
        if slot_hm in summary_slots:
            if slot_hm == "12:30":
                quotes_window = db.get_quotes_by_date_window(trade_date_str, before_slot="12:30")
            else:
                quotes_window = db.get_quotes_by_date_window(trade_date_str, from_slot="12:30", to_slot="14:30")
            report = build_period_summary(
                stocks=stocks,
                states=states,
                quotes_by_code=quotes_window,
                trade_date=trade_date_str,
                slot_hm=slot_hm,
                pre_tiers=pre_tiers,
            )
            if report is None:
                logger.info("时点 %s 无处于/低于合理价值区间的标的，静默跳过日报推送。", slot_hm)
            else:
                rep_title, rep_body = report
                res = send_bark_notification(rep_title, rep_body, config, dry_run=dry_run)
                logger.info("Bark %s 日报结果: %s", slot_hm, mask_secrets(str(res)))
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
