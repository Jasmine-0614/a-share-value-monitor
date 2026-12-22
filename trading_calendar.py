#!/usr/bin/env python3
"""Automatic A-share (SSE/SZSE) trading-day resolver (pure Python stdlib).

Eliminates manual yearly updates to config.json["sse_holidays"] by combining:
  Layer 0: Hard exchange invariant — Saturdays & Sundays are ALWAYS closed
           (even on State Council weekend makeup workdays / 调休补班).
  Layer 1: Persistent local JSON cache (data/trading_calendar_cache.json,
           synced on private monitor-state branch; 14-day refresh TTL).
  Layer 2: Primary online source — Official SZSE trading calendar API
           (same A-share trading calendar as SSE; 1 retry on transient resets).
  Layer 3: Backup online source — holiday-cn State Council holiday JSON
           (GitHub Raw + jsDelivr mirror; Mon-Fri isOffDay=true => closed).
  Layer 4: Live index cross-check / fallback — SSE Composite Index (sh000001)
           via Sina & Eastmoney when checking today >= 09:31 CST (catches
           exchange-only closures like Spring Festival Eve / emergencies or
           unpublished future years).
  Layer 5: Graceful offline fallback — expired cache -> config.json sse_holidays
           -> weekday default with transparent warning notice.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import logging
import re
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

BEIJING_TZ = ZoneInfo("Asia/Shanghai")
CALENDAR_CACHE_FILENAME = "trading_calendar_cache.json"
CACHE_TTL_DAYS = 14
DEFAULT_TIMEOUT_SECONDS = 8
DEFAULT_RETRIES = 1

SZSE_MONTH_URL = "https://www.szse.cn/api/report/exchange/onepersistenthour/monthList?month={ym}"
HOLIDAY_CN_URLS: tuple[str, ...] = (
    "https://raw.githubusercontent.com/NateScarlet/holiday-cn/master/{year}.json",
    "https://cdn.jsdelivr.net/gh/NateScarlet/holiday-cn@master/{year}.json",
)
SINA_SH_INDEX_URL = "https://hq.sinajs.cn/list=sh000001"
EASTMONEY_SH_INDEX_URL = "https://push2.eastmoney.com/api/qt/stock/get?secid=1.000001&fields=f43,f58,f86"

LOGGER = logging.getLogger("stock_monitor_calendar")


@dataclasses.dataclass(frozen=True)
class TradingDayResult:
    trade_date: dt.date
    is_trading_day: bool
    source: str
    detail: str
    cache_updated: bool = False
    warnings: tuple[str, ...] = ()


def default_calendar_cache() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "szse_months": {},
        "holiday_cn_years": {},
    }


def load_calendar_cache(cache_path: Optional[Path]) -> dict[str, Any]:
    if cache_path is None or not cache_path.exists():
        return default_calendar_cache()
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return default_calendar_cache()
        szse = data.get("szse_months")
        hcn = data.get("holiday_cn_years")
        if not isinstance(szse, dict) or not isinstance(hcn, dict):
            return default_calendar_cache()
        return {"schema_version": 1, "szse_months": szse, "holiday_cn_years": hcn}
    except Exception as exc:
        LOGGER.warning("读取交易日历缓存 %s 失败，将重新拉取: %s: %s", cache_path.name, type(exc).__name__, exc)
        return default_calendar_cache()


def save_calendar_cache(cache_path: Path, cache: dict[str, Any], today_bj: dt.date) -> None:
    """Persist calendar cache atomically, pruning entries older than ~2 years."""
    min_year = today_bj.year - 1
    szse_months = {
        ym: v
        for ym, v in cache.get("szse_months", {}).items()
        if isinstance(ym, str) and len(ym) >= 4 and ym[:4].isdigit() and int(ym[:4]) >= min_year
    }
    holiday_cn_years = {
        yr: v
        for yr, v in cache.get("holiday_cn_years", {}).items()
        if isinstance(yr, str) and yr.isdigit() and int(yr) >= min_year
    }
    payload = {
        "schema_version": 1,
        "szse_months": dict(sorted(szse_months.items())),
        "holiday_cn_years": dict(sorted(holiday_cn_years.items())),
    }
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(cache_path)


def _is_entry_fresh(entry: Any, now_bj: dt.datetime, ttl_days: int = CACHE_TTL_DAYS) -> bool:
    if not isinstance(entry, dict):
        return False
    fetched = entry.get("fetched_at_bj")
    if not isinstance(fetched, str):
        return False
    try:
        fetched_dt = dt.datetime.strptime(fetched, "%Y-%m-%d %H:%M:%S").replace(tzinfo=BEIJING_TZ)
    except ValueError:
        return False
    return (now_bj - fetched_dt) <= dt.timedelta(days=ttl_days)


def fetch_szse_month(ym: str, timeout: int = DEFAULT_TIMEOUT_SECONDS, retries: int = DEFAULT_RETRIES) -> dict[str, bool]:
    """Fetch official SZSE trading calendar for YYYY-MM -> {YYYY-MM-DD: bool}.

    Returns an empty dict if the exchange has not published that month yet.
    Raises RuntimeError if all attempts fail due to network/parse error.
    """
    url = SZSE_MONTH_URL.format(ym=ym)
    headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://www.szse.cn/"}
    last_exc: Optional[Exception] = None
    for _ in range(1 + max(0, retries)):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            rows = payload.get("data")
            if not isinstance(rows, list):
                raise ValueError("SZSE 返回缺少 data 列表")
            if not rows:
                return {}
            days: dict[str, bool] = {}
            for item in rows:
                if not isinstance(item, dict):
                    continue
                jyrq = str(item.get("jyrq", "")).strip()
                jybz = str(item.get("jybz", "")).strip()
                if re.fullmatch(r"\d{4}-\d{2}-\d{2}", jyrq) and jybz in ("0", "1"):
                    days[jyrq] = jybz == "1"
            if not days:
                raise ValueError("SZSE 返回 data 非空但未解析到有效 jyrq/jybz")
            return days
        except Exception as exc:
            last_exc = exc
    raise RuntimeError(f"SZSE 日历拉取失败 ({ym}): {type(last_exc).__name__}: {last_exc}") from last_exc


def fetch_holiday_cn_year(
    year: int,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    retries: int = DEFAULT_RETRIES,
) -> list[str]:
    """Fetch China statutory weekday holidays for `year` from holiday-cn mirrors.

    Returns sorted list of Mon-Fri YYYY-MM-DD dates with isOffDay == True.
    """
    errors: list[str] = []
    for template in HOLIDAY_CN_URLS:
        url = template.format(year=year)
        for _ in range(1 + max(0, retries)):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                days_list = payload.get("days")
                if not isinstance(days_list, list):
                    raise ValueError("holiday-cn 返回缺少 days 列表")
                weekday_off = sorted(
                    {
                        entry["date"]
                        for entry in days_list
                        if isinstance(entry, dict)
                        and entry.get("isOffDay") is True
                        and isinstance(entry.get("date"), str)
                        and re.fullmatch(r"\d{4}-\d{2}-\d{2}", entry["date"])
                        and dt.date.fromisoformat(entry["date"]).weekday() < 5
                    }
                )
                return weekday_off
            except Exception as exc:
                errors.append(f"{url}: {type(exc).__name__}: {exc}")
    raise RuntimeError(f"holiday-cn {year} 拉取失败: {' | '.join(errors)}")


def fetch_live_index_dates(timeout: int = DEFAULT_TIMEOUT_SECONDS) -> dict[str, str]:
    """Query live SSE Composite Index (sh000001) quote dates from Sina and Eastmoney.

    Returns mapping {source_name: 'YYYY-MM-DD'} for each responding source.
    """
    result: dict[str, str] = {}

    # 1) Sina sh000001
    try:
        req = urllib.request.Request(
            SINA_SH_INDEX_URL,
            headers={"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("gbk", errors="replace")
        m = re.search(r'"([^"]+)"', raw)
        if m:
            parts = m.group(1).split(",")
            if len(parts) >= 31 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", parts[30].strip()):
                result["sina_sh000001"] = parts[30].strip()
    except Exception as exc:
        LOGGER.info("实时指数日期检查 sina_sh000001 不可用: %s: %s", type(exc).__name__, exc)

    # 2) Eastmoney 1.000001
    try:
        req = urllib.request.Request(EASTMONEY_SH_INDEX_URL, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        data = payload.get("data") or {}
        ts = data.get("f86")
        if ts:
            qdate = dt.datetime.fromtimestamp(int(ts), tz=BEIJING_TZ).date().isoformat()
            result["eastmoney_sh000001"] = qdate
    except Exception as exc:
        LOGGER.info("实时指数日期检查 eastmoney_sh000001 不可用: %s: %s", type(exc).__name__, exc)

    return result


def resolve_trading_day(
    trade_date: dt.date,
    *,
    config: dict[str, Any],
    now_bj: Optional[dt.datetime] = None,
    cache_path: Optional[Path] = None,
    allow_network: bool = True,
    persist_cache: bool = True,
    szse_fetcher: Callable[[str], dict[str, bool]] = fetch_szse_month,
    holiday_cn_fetcher: Callable[[int], list[str]] = fetch_holiday_cn_year,
    live_index_fetcher: Callable[[], dict[str, str]] = fetch_live_index_dates,
) -> TradingDayResult:
    """Resolve whether `trade_date` is an SSE/SZSE A-share trading day automatically."""
    now_bj = now_bj or dt.datetime.now(BEIJING_TZ)
    if now_bj.tzinfo is None:
        now_bj = now_bj.replace(tzinfo=BEIJING_TZ)
    else:
        now_bj = now_bj.astimezone(BEIJING_TZ)

    # Layer 0: Weekends are ALWAYS closed on A-share exchanges (even on makeup workdays).
    if trade_date.weekday() >= 5:
        return TradingDayResult(
            trade_date=trade_date,
            is_trading_day=False,
            source="weekend",
            detail=f"{trade_date.isoformat()} 为周末，A股休市。",
        )

    date_str = trade_date.isoformat()
    ym = trade_date.strftime("%Y-%m")
    year_str = str(trade_date.year)
    now_str = now_bj.strftime("%Y-%m-%d %H:%M:%S")
    cache = load_calendar_cache(cache_path)
    cache_updated = False
    warnings: list[str] = []

    def _maybe_save_cache() -> bool:
        if persist_cache and cache_path is not None and cache_updated:
            save_calendar_cache(cache_path, cache, now_bj.date())
            return True
        return False

    # Layer 1A: Fresh cached official SZSE month
    szse_entry = cache["szse_months"].get(ym)
    if _is_entry_fresh(szse_entry, now_bj) and isinstance(szse_entry.get("days"), dict) and date_str in szse_entry["days"]:
        is_open = bool(szse_entry["days"][date_str])
        return TradingDayResult(
            trade_date=trade_date,
            is_trading_day=is_open,
            source="szse_cache",
            detail=f"{date_str} 命中交易所日历缓存 (SZSE {ym}): {'交易日' if is_open else '休市'}。",
        )

    # Layer 2: Primary online source — official SZSE monthList
    if allow_network:
        try:
            days = szse_fetcher(ym)
            if days:
                cache["szse_months"][ym] = {"fetched_at_bj": now_str, "days": days}
                cache_updated = True
                if date_str in days:
                    wrote_cache = _maybe_save_cache()
                    is_open = bool(days[date_str])
                    return TradingDayResult(
                        trade_date=trade_date,
                        is_trading_day=is_open,
                        source="szse_api",
                        detail=f"{date_str} 来自官方交易所日历 (SZSE {ym}): {'交易日' if is_open else '休市'}。",
                        cache_updated=wrote_cache,
                    )
                warnings.append(f"SZSE {ym} 返回数据未包含 {date_str}")
            else:
                warnings.append(f"SZSE {ym} 尚未发布月度交易日历，自动回退至备选源")
        except Exception as exc:
            warnings.append(f"SZSE 日历源不可用: {exc}")

    # Layer 1B / Layer 3: Backup source — holiday-cn statutory holiday table (cached or fetched)
    hcn_entry = cache["holiday_cn_years"].get(year_str)
    hcn_holidays: Optional[set[str]] = None
    hcn_source = ""

    if _is_entry_fresh(hcn_entry, now_bj) and isinstance(hcn_entry.get("weekday_holidays"), list):
        hcn_holidays = set(hcn_entry["weekday_holidays"])
        hcn_source = "holiday_cn_cache"
    elif allow_network:
        try:
            fetched_holidays = holiday_cn_fetcher(trade_date.year)
            cache["holiday_cn_years"][year_str] = {
                "fetched_at_bj": now_str,
                "weekday_holidays": fetched_holidays,
            }
            cache_updated = True
            hcn_holidays = set(fetched_holidays)
            hcn_source = "holiday_cn_api"
        except Exception as exc:
            warnings.append(f"holiday-cn {year_str} 不可用: {exc}")

    is_today_after_open_override = (
        trade_date == now_bj.date() and (now_bj.hour, now_bj.minute) >= (9, 31)
    )
    is_today_after_open_fallback = (
        trade_date == now_bj.date() and (now_bj.hour, now_bj.minute) >= (9, 28)
    )

    if hcn_holidays is not None:
        wrote_cache = _maybe_save_cache()
        if date_str in hcn_holidays:
            return TradingDayResult(
                trade_date=trade_date,
                is_trading_day=False,
                source=hcn_source,
                detail=f"{date_str} 命中法定节假日日历 ({hcn_source}): 休市。",
                cache_updated=wrote_cache,
                warnings=tuple(warnings),
            )

        # Layer 4A: When falling back to holiday-cn on a weekday >= 09:31 CST today,
        # cross-check live sh000001 date to catch rare exchange-only closures (e.g. 除夕/临时休市).
        if allow_network and is_today_after_open_override:
            live_dates = live_index_fetcher()
            if live_dates:
                if any(qd == date_str for qd in live_dates.values()):
                    return TradingDayResult(
                        trade_date=trade_date,
                        is_trading_day=True,
                        source=f"{hcn_source}+live_index",
                        detail=f"{date_str} 法定日历非休市且上证指数实时日期已更新为当日 ({live_dates}): 交易日。",
                        cache_updated=wrote_cache,
                        warnings=tuple(warnings),
                    )
                if all(qd < date_str for qd in live_dates.values()):
                    return TradingDayResult(
                        trade_date=trade_date,
                        is_trading_day=False,
                        source="live_index_override",
                        detail=(
                            f"{date_str} 虽未列于法定节假日，但已过 09:31 北京时间且上证指数最新日期仍停留在历史日 "
                            f"({live_dates})，判定为交易所休市。"
                        ),
                        cache_updated=wrote_cache,
                        warnings=tuple(warnings),
                    )

        return TradingDayResult(
            trade_date=trade_date,
            is_trading_day=True,
            source=hcn_source,
            detail=f"{date_str} 来自法定节假日日历 ({hcn_source}): 交易日。",
            cache_updated=wrote_cache,
            warnings=tuple(warnings),
        )

    # Layer 4B: Both calendar APIs unavailable -> live sh000001 check for today >= 09:28 CST
    if allow_network and is_today_after_open_fallback:
        live_dates = live_index_fetcher()
        if live_dates:
            wrote_cache = _maybe_save_cache()
            is_open = any(qd == date_str for qd in live_dates.values())
            return TradingDayResult(
                trade_date=trade_date,
                is_trading_day=is_open,
                source="live_index_fallback",
                detail=(
                    f"{date_str} 日历源均不可用，经上证指数实时日期 ({live_dates}) "
                    f"判定为: {'交易日' if is_open else '休市'}。"
                ),
                cache_updated=wrote_cache,
                warnings=tuple(warnings),
            )

    # Layer 5: Offline fallback -> expired cache -> config.json sse_holidays -> weekday default
    if isinstance(szse_entry, dict) and isinstance(szse_entry.get("days"), dict) and date_str in szse_entry["days"]:
        is_open = bool(szse_entry["days"][date_str])
        warnings.append("使用过期 SZSE 缓存兜底")
        return TradingDayResult(
            trade_date=trade_date,
            is_trading_day=is_open,
            source="szse_stale_cache",
            detail=f"{date_str} 使用过期 SZSE 缓存兜底: {'交易日' if is_open else '休市'}。",
            warnings=tuple(warnings),
        )

    if isinstance(hcn_entry, dict) and isinstance(hcn_entry.get("weekday_holidays"), list):
        is_open = date_str not in set(hcn_entry["weekday_holidays"])
        warnings.append("使用过期 holiday-cn 缓存兜底")
        return TradingDayResult(
            trade_date=trade_date,
            is_trading_day=is_open,
            source="holiday_cn_stale_cache",
            detail=f"{date_str} 使用过期 holiday-cn 缓存兜底: {'交易日' if is_open else '休市'}。",
            warnings=tuple(warnings),
        )

    static_years = config.get("sse_holidays", {})
    if year_str in static_years:
        is_open = date_str not in set(static_years[year_str])
        warnings.append(f"在线日历源不可用，回退至 config.json 静态节假日表 ({year_str})")
        return TradingDayResult(
            trade_date=trade_date,
            is_trading_day=is_open,
            source="config_fallback",
            detail=f"{date_str} 回退至 config.json 静态表: {'交易日' if is_open else '休市'}。",
            warnings=tuple(warnings),
        )

    warnings.append(f"所有日历源均不可用且无 {year_str} 静态配置，按工作日默认放行")
    return TradingDayResult(
        trade_date=trade_date,
        is_trading_day=True,
        source="weekday_default_fallback",
        detail=f"{date_str} 所有日历源均不可用，按工作日默认放行。",
        warnings=tuple(warnings),
    )
