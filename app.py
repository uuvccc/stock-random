# -*- coding: utf-8 -*-
"""
随机 A 股行情 Flask 服务
- 启动时一次性加载全 A 股代码/名称到内存
- /api/random-five 随机抽取 5 只，获取实时行情
- host=0.0.0.0:8080，局域网可访问
"""
import json
import random
import logging
import math
import os
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from pathlib import Path

import akshare as ak
import pandas as pd
from flask import Blueprint, Flask, jsonify, render_template, request

# ---------------------------------------------------------------------------
# 日志
# ---------------------------------------------------------------------------
log = logging.getLogger(__name__)

app = Flask(__name__, template_folder="templates")
# 蓝图：独立运行时挂在根路径，嵌入主站时由 register_into() 挂到 /stock
bp = Blueprint("stock_random", __name__, template_folder="templates")

# ---------------------------------------------------------------------------
# 内存缓存：全 A 股列表 [(code, name), ...]，启动时加载一次
# ---------------------------------------------------------------------------
ALL_STOCKS: list[tuple[str, str]] = []


# ---------------------------------------------------------------------------
# 接口调用计数：按自然日累计，持久化到 api_usage.state
# ---------------------------------------------------------------------------
API_USAGE_FILE = Path(__file__).resolve().parent / "api_usage.state"
_usage_lock = threading.Lock()
_usage_cache: dict | None = None


def _usage_ensure_locked() -> dict:
    global _usage_cache
    today = date.today().isoformat()
    if _usage_cache is None or _usage_cache.get("date") != today:
        _usage_cache = {"date": today, "asharehub": 0, "akshare": 0}
        try:
            raw = json.loads(API_USAGE_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and raw.get("date") == today:
                _usage_cache["asharehub"] = int(raw.get("asharehub", 0) or 0)
                _usage_cache["akshare"] = int(raw.get("akshare", 0) or 0)
        except Exception:
            pass
    return _usage_cache


def _save_usage_locked(usage: dict) -> None:
    try:
        tmp = API_USAGE_FILE.with_name(API_USAGE_FILE.name + ".tmp")
        tmp.write_text(json.dumps(usage, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, API_USAGE_FILE)
    except Exception as exc:
        log.warning("保存接口计数失败: %s", exc)


def _count_api(provider: str) -> None:
    """记录一次接口请求，provider 为 asharehub 或 akshare。"""
    with _usage_lock:
        usage = _usage_ensure_locked()
        usage[provider] = int(usage.get(provider, 0)) + 1
        _save_usage_locked(usage)


def get_api_usage() -> dict:
    with _usage_lock:
        return dict(_usage_ensure_locked())


def load_all_stocks() -> list[tuple[str, str]]:
    """启动时拉取全部 A 股代码、名称：优先 AShareHub，失败回退东方财富。"""
    stocks = _load_all_stocks_asharehub()
    if stocks:
        return stocks
    return _load_all_stocks_akshare()


def _load_all_stocks_asharehub() -> list[tuple[str, str]]:
    """从 AShareHub 股票列表接口一次取全市场代码和名称。"""
    try:
        rows = _asharehub_get("/v2/reference/stocks", timeout=20.0)
    except Exception as exc:
        log.warning("asharehub 股票列表获取失败: %s", exc)
        return []
    if not isinstance(rows, list):
        return []

    stocks: list[tuple[str, str]] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        if (row.get("list_status") or "L") != "L":
            continue
        code = str(row.get("symbol", "")).split(".")[0].strip()
        name = str(row.get("name", "")).strip()
        if len(code) == 6 and code.isdigit() and name and code not in seen:
            seen.add(code)
            stocks.append((code, name))

    if stocks:
        log.info("asharehub 加载全 A 股列表成功，共 %d 只", len(stocks))
    return stocks


def _load_all_stocks_akshare() -> list[tuple[str, str]]:
    """东方财富股票列表，作为 AShareHub 的兜底。失败返回空列表。"""
    _count_api("akshare")
    try:
        df = ak.stock_info_a_code_name()
        if df is None or df.empty:
            log.warning("ak.stock_info_a_code_name() 返回空 DataFrame")
            return []

        # 字段名根据 akshare 版本可能略有差异，兼容两种常见命名
        col_code = "code" if "code" in df.columns else "代码"
        col_name = "name" if "name" in df.columns else "名称"

        stocks: list[tuple[str, str]] = []
        for _, row in df.iterrows():
            code = str(row[col_code]).strip()
            name = str(row[col_name]).strip()
            if code and name:
                stocks.append((code, name))

        log.info("东方财富加载全 A 股列表成功，共 %d 只", len(stocks))
        return stocks

    except Exception as exc:
        log.exception("加载全 A 股列表失败: %s", exc)
        return []


# ---------------------------------------------------------------------------
# 实时行情抓取：优先 AShareHub 批量接口，缺失的再用东方财富逐只补齐
# ---------------------------------------------------------------------------
_quote_item_map = {
    # 统一字段名 -> stock_bid_ask_em 返回的 item 名
    "最新价": "最新",
    "涨跌幅": "涨幅",
    "成交量": "总手",
    "换手率": "换手",
}

_QUOTE_TIMEOUT = 10.0  # 单只请求软超时（秒），防止某只卡死拖垮整个请求


def _to_float(v) -> float | None:
    try:
        return float(v) if v is not None and pd.notna(v) else None
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# AShareHub 行情（优先）：一次请求一组代码，支持实时价格/涨跌幅/成交量
# 换手率实时接口不提供，按天缓存全市场每日指标里的 turnover_rate
# ---------------------------------------------------------------------------
ASHAREHUB_BASE_URL = "https://asharehub.com"
_asharehub_key_cache: str | None = None


def _read_env_value(name: str) -> str:
    """从子模块或仓库根目录的 .env 读取配置，找不到返回空串。"""
    base = Path(__file__).resolve().parent
    for path in (base / ".env", base.parent / ".env"):
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                if key.strip() == name:
                    return value.strip().strip("'\"")
        except OSError:
            continue
    return ""


def _asharehub_api_key() -> str:
    global _asharehub_key_cache
    if _asharehub_key_cache is None:
        _asharehub_key_cache = (
            os.environ.get("ASHAREHUB_API_KEY", "").strip()
            or _read_env_value("ASHAREHUB_API_KEY")
        )
    return _asharehub_key_cache


def _ashare_symbol(code: str) -> str:
    if code.startswith(("4", "8")) or code.startswith("92"):
        return code + ".BJ"
    if code.startswith(("6", "9")):
        return code + ".SH"
    return code + ".SZ"


def _asharehub_get(path: str, timeout: float = 15.0):
    key = _asharehub_api_key()
    if not key:
        return None
    _count_api("asharehub")
    req = urllib.request.Request(
        ASHAREHUB_BASE_URL + path, headers={"X-API-Key": key}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


_turnover_cache: dict = {"date": None, "map": {}}
_turnover_lock = threading.Lock()


def _turnover_rate_map() -> dict[str, float]:
    """按天缓存全市场换手率；一次请求拿全市场，避免逐只调用。"""
    today = date.today()
    with _turnover_lock:
        if _turnover_cache["date"] == today:
            return _turnover_cache["map"]

    rows = None
    # 当天指标通常收盘后才更新，往前找最近一个有数据的交易日
    for delta in range(0, 8):
        d = today - timedelta(days=delta)
        if d.weekday() >= 5:
            continue
        try:
            data = _asharehub_get(
                f"/v2/market/fundamentals?trade_date={d:%Y%m%d}", timeout=20.0
            )
        except Exception as exc:
            log.warning("asharehub 换手率获取失败 %s: %s", d, exc)
            continue
        if isinstance(data, list) and data:
            rows = data
            break

    mapping: dict[str, float] = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        code = str(row.get("symbol", "")).split(".")[0]
        rate = _to_float(row.get("turnover_rate"))
        if code and rate is not None:
            mapping[code] = rate

    with _turnover_lock:
        _turnover_cache["date"] = today
        _turnover_cache["map"] = mapping
    log.info("asharehub 换手率缓存完成，共 %d 只", len(mapping))
    return mapping


def _fetch_quotes_asharehub(codes: list[str]) -> dict[str, dict]:
    """批量拉 AShareHub 实时行情，失败返回已拿到的部分。"""
    if not _asharehub_api_key() or not codes:
        return {}

    symbols = ",".join(_ashare_symbol(c) for c in codes)
    try:
        rows = _asharehub_get(f"/v2/market/realtime?symbol={symbols}")
    except Exception as exc:
        log.warning("asharehub 实时行情失败: %s", exc)
        return {}
    if not isinstance(rows, list):
        return {}

    turnover = _turnover_rate_map()
    result: dict[str, dict] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        code = str(row.get("symbol", "")).split(".")[0]
        price = _to_float(row.get("price"))
        if not code or price is None:
            continue
        volume = _to_float(row.get("volume"))
        result[code] = {
            "代码": code,
            "名称": row.get("name") or "",
            "最新价": price,
            "涨跌幅": _to_float(row.get("pct_chg")),
            # AShareHub 成交量单位为股，统一换算成手
            "成交量": volume / 100 if volume is not None else None,
            "换手率": turnover.get(code),
        }
    log.info("asharehub 实时行情命中 %d / %d", len(result), len(codes))
    return result


def _fetch_one_quote(code: str) -> dict | None:
    """拉单只个股实时行情，返回统一字段；失败返回 None。"""
    _count_api("akshare")
    try:
        df = ak.stock_bid_ask_em(symbol=code)
        if df is None or df.empty:
            return None
        kv = dict(zip(df["item"], df["value"]))
        item = {"代码": code}
        for field, key in _quote_item_map.items():
            item[field] = _to_float(kv.get(key))
        return item
    except Exception as exc:
        log.warning("个股行情获取失败 %s: %s", code, exc)
        return None


def _fetch_quotes_akshare(codes: list[str]) -> dict[str, dict]:
    """东方财富逐只行情，作为 AShareHub 的兜底。"""
    result: dict[str, dict] = {}
    workers = max(1, min(5, len(codes)))
    pool = ThreadPoolExecutor(max_workers=workers)
    futures = {pool.submit(_fetch_one_quote, c): c for c in codes}
    try:
        for fut in as_completed(futures, timeout=_QUOTE_TIMEOUT):
            code = futures[fut]
            try:
                item = fut.result()
            except Exception as exc:
                log.warning("个股行情异常 %s: %s", code, exc)
                continue
            if item is None:
                continue
            # 名称从 ALL_STOCKS 缓存补
            item["名称"] = next((n for c, n in ALL_STOCKS if c == code), "")
            result[code] = item
    except TimeoutError:
        log.warning("实时行情整体超时（%ds），已返回 %d 只", _QUOTE_TIMEOUT, len(result))
    finally:
        # 不等待卡住的线程，立即返回已拿到的结果
        pool.shutdown(wait=False, cancel_futures=True)

    log.info("东方财富行情命中 %d / %d", len(result), len(codes))
    return result


def fetch_realtime_quotes(codes: list[str]) -> dict[str, dict]:
    """
    返回 {code: {代码, 名称, 最新价, 涨跌幅, 成交量, 换手率}}
    优先 AShareHub，缺失的代码再用东方财富补齐。
    """
    if not codes:
        return {}
    result = _fetch_quotes_asharehub(codes)
    missing = [c for c in codes if c not in result]
    if missing:
        result.update(_fetch_quotes_akshare(missing))
    return result


# ---------------------------------------------------------------------------
# 评分：换手率（健康区间） + 成交量（绝对值，单位：手）
# 综合分 = 换手率 70% + 成交量 30%；星级由综合分映射
# ---------------------------------------------------------------------------
_TURNOVER_CURVE = [
    (0.0, 10.0),   # 几乎没换手
    (0.5, 30.0),
    (1.0, 45.0),
    (2.0, 65.0),
    (3.0, 80.0),
    (5.0, 95.0),
    (8.0, 100.0),  # 活跃但不极端
    (15.0, 70.0),  # 偏过热
    (25.0, 45.0),
    (40.0, 20.0),  # 极端换手
]

# 成交量按对数刻度映射（1 手 = 100 股）：
# 5000 手 20 分、1 万手 35 分、5 万手 60 分、20 万手 80 分、100 万手 95 分
_VOLUME_CURVE = [
    (1e3, 0.0),
    (5e3, 20.0),
    (1e4, 35.0),
    (5e4, 60.0),
    (2e5, 80.0),
    (1e6, 95.0),
    (3e6, 100.0),
]

_STAR_LEVELS = [
    (85.0, 5, "极热"),
    (70.0, 4, "活跃"),
    (55.0, 3, "温和"),
    (40.0, 2, "平淡"),
    (0.0, 1, "冷清"),
]


def _interp(x: float, points: list[tuple[float, float]]) -> float:
    """分段线性插值，超出两端时取端点值。"""
    if x <= points[0][0]:
        return points[0][1]
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        if x <= x1:
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return points[-1][1]


def _turnover_score(turnover: float | None) -> float | None:
    """换手率 0-100 分：3%~8% 为健康活跃区间，过低或过高都扣分。"""
    if turnover is None or turnover < 0:
        return None
    return _interp(float(turnover), _TURNOVER_CURVE)


def _volume_score(volume: float | None) -> float | None:
    """成交量 0-100 分：按手数取对数映射，量越大分越高。"""
    if volume is None or volume < 0:
        return None
    if volume == 0:
        return 0.0
    curve = [(math.log10(x), y) for x, y in _VOLUME_CURVE]
    return _interp(math.log10(volume), curve)


def score_stocks(stocks: list[dict]) -> None:
    """就地写入 成交量评分 / 换手率评分 / 综合评分 / 星级 / 评级。"""
    for stock in stocks:
        vol_score = _volume_score(stock.get("成交量"))
        turn_score = _turnover_score(stock.get("换手率"))
        stock["成交量评分"] = round(vol_score) if vol_score is not None else None
        stock["换手率评分"] = round(turn_score) if turn_score is not None else None

        parts = []
        if turn_score is not None:
            parts.append((turn_score, 0.7))
        if vol_score is not None:
            parts.append((vol_score, 0.3))

        if not parts:
            stock["综合评分"] = None
            stock["星级"] = None
            stock["评级"] = "无数据"
            continue

        # 缺失某项时按剩余权重归一化
        total_weight = sum(w for _, w in parts)
        score = sum(v * w for v, w in parts) / total_weight
        stock["综合评分"] = round(score)

        for threshold, stars, label in _STAR_LEVELS:
            if score >= threshold:
                stock["星级"] = stars
                stock["评级"] = label
                break


# ---------------------------------------------------------------------------
# 建议：仅供学习参考的简化规则 —— 综合评分 × 涨跌幅
# 买入：综合评分 ≥ 75（活跃/极热）且 涨跌幅 ≥ 0
# 卖出：涨跌幅 < -2（弱势），或 综合评分 < 35（冷清）
# 不动：其他
# ---------------------------------------------------------------------------
def advice_stocks(stocks: list[dict]) -> None:
    """就地写入 建议 / 建议原因。"""
    for s in stocks:
        score = s.get("综合评分")
        pct = s.get("涨跌幅")
        has_data = score is not None and pct is not None

        if not has_data:
            s["建议"] = "—"
            s["建议原因"] = "行情数据不全"
            continue

        if score >= 75 and pct >= 0:
            s["建议"] = "买入"
            s["建议原因"] = f"{score}分·活跃且上涨"
        elif pct < -2:
            s["建议"] = "卖出"
            s["建议原因"] = f"跌{pct:.1f}%·弱势"
        elif score < 35:
            s["建议"] = "卖出"
            s["建议原因"] = f"{score}分·冷清"
        else:
            s["建议"] = "不动"
            s["建议原因"] = f"{score}分·温和"


# ---------------------------------------------------------------------------
# 模拟账户：初始资金 10000 元，每个交易日结算一次
# 规则：
#   1. 每个交易日用当天页面上的五只股票作为候选
#   2. 候选里建议“买入”的股票随机顺序买入（每次 100 股），最多持有 5 只
#   3. 已持仓股票按当天建议操作：卖出→清仓，买入→加仓，不动→继续持有
#   4. 账户状态持久化到 paper_account.state，服务重启后继续
# ---------------------------------------------------------------------------
PAPER_INITIAL_CASH = 10000.0
PAPER_MAX_POSITIONS = 5
# 用 .state 后缀而不是 .json：主站 service_guardian 会监听 .json 变更并重启 run_day
PAPER_STATE_FILE = Path(__file__).resolve().parent / "paper_account.state"

_paper_lock = threading.Lock()


def _paper_default_state() -> dict:
    return {
        "initial_cash": PAPER_INITIAL_CASH,
        "cash": PAPER_INITIAL_CASH,
        "holdings": {},     # code -> {name, shares, cost_total}
        "favorites": [],    # 前端收藏的代码，后台随机候选优先使用
        "last_price": {},   # code -> 最近一次行情价
        "last_run": None,   # 最近结算的交易日 YYYY-MM-DD
        "schedule_date": None,  # 随机交易时间所属日期 YYYY-MM-DD
        "schedule_at": None,    # 当天随机交易时间 YYYY-MM-DDTHH:MM:SS
        "trades": {},       # date -> [成交记录]
        "history": [],      # [{date, total_value, profit, profit_pct}]
    }


def _load_paper_state() -> dict:
    state = _paper_default_state()
    try:
        raw = json.loads(PAPER_STATE_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return state
    except Exception as exc:
        log.warning("读取模拟账户失败，使用初始状态: %s", exc)
        return state

    if not isinstance(raw, dict):
        return state

    try:
        state["initial_cash"] = float(raw.get("initial_cash") or PAPER_INITIAL_CASH)
        state["cash"] = float(raw.get("cash", state["initial_cash"]))
    except (TypeError, ValueError):
        return state

    if isinstance(raw.get("holdings"), dict):
        state["holdings"] = raw["holdings"]
    favs = raw.get("favorites")
    if isinstance(favs, list):
        cleaned: list[str] = []
        for c in favs:
            c = str(c).strip()
            if len(c) == 6 and c.isdigit() and c not in cleaned:
                cleaned.append(c)
        state["favorites"] = cleaned[:5]
    if isinstance(raw.get("last_price"), dict):
        state["last_price"] = raw["last_price"]
    state["last_run"] = raw.get("last_run")
    state["schedule_date"] = raw.get("schedule_date")
    state["schedule_at"] = raw.get("schedule_at")
    if isinstance(raw.get("trades"), dict):
        state["trades"] = raw["trades"]
    if isinstance(raw.get("history"), list):
        state["history"] = raw["history"]
    return state


def _save_paper_state(state: dict) -> None:
    try:
        tmp = PAPER_STATE_FILE.with_name(PAPER_STATE_FILE.name + ".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, PAPER_STATE_FILE)
    except Exception as exc:
        log.warning("保存模拟账户失败: %s", exc)


# A 股连续竞价时段（秒）：9:30-11:30、13:00-15:00
_TRADING_SESSIONS = (
    (9 * 3600 + 30 * 60, 11 * 3600 + 30 * 60),
    (13 * 3600, 15 * 3600),
)

# 行情失败后的重试间隔（秒），避免被限流时反复请求
_PAPER_QUOTE_RETRY_SECONDS = 120
_paper_retry_at = 0.0


def _seconds_of_day(now: datetime) -> int:
    return now.hour * 3600 + now.minute * 60 + now.second


def _in_trading_session(now: datetime) -> bool:
    sec = _seconds_of_day(now)
    return any(start <= sec <= end for start, end in _TRADING_SESSIONS)


def _session_state(now: datetime) -> str:
    """pre=未开盘，open=交易中，break=午间休市，closed=已收盘。"""
    sec = _seconds_of_day(now)
    if sec < _TRADING_SESSIONS[0][0]:
        return "pre"
    if any(start <= sec <= end for start, end in _TRADING_SESSIONS):
        return "open"
    if _TRADING_SESSIONS[0][1] < sec < _TRADING_SESSIONS[1][0]:
        return "break"
    return "closed"


def _random_session_time(day: date, after: datetime | None = None) -> datetime | None:
    """在当天 A 股交易时段内随机取一个时间点；after 之后已无时段则返回 None。"""
    sessions = _TRADING_SESSIONS
    if after is not None:
        sec_now = _seconds_of_day(after)
        sessions = [(max(start, sec_now), end) for start, end in sessions if end > sec_now]
        if not sessions:
            return None
    start, end = random.choice(sessions)
    sec = random.randint(start, end - 1)
    return datetime(day.year, day.month, day.day) + timedelta(seconds=sec)


def _ensure_schedule(state: dict, day: date,
                     after: datetime | None = None) -> datetime | None:
    """确保当天有随机交易时间，返回该时间；周末或已过交易时段返回 None。"""
    day_str = day.isoformat()
    if state.get("schedule_date") != day_str:
        state["schedule_date"] = day_str
        if day.weekday() < 5:
            scheduled = _random_session_time(day, after)
            state["schedule_at"] = (
                scheduled.isoformat(timespec="seconds") if scheduled else None
            )
        else:
            state["schedule_at"] = None
    raw = state.get("schedule_at")
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None


def _paper_snapshot(state: dict) -> dict:
    """把账户状态换算成总资产、持仓和盈亏。"""
    positions: list[dict] = []
    holdings_value = 0.0

    for code, pos in state["holdings"].items():
        try:
            shares = int(pos.get("shares", 0))
            cost_total = float(pos.get("cost_total", 0.0))
        except (TypeError, ValueError):
            continue
        if shares <= 0:
            continue

        price = state["last_price"].get(code)
        try:
            price = float(price) if price is not None else cost_total / shares
        except (TypeError, ValueError):
            price = cost_total / shares

        value = price * shares
        pnl = value - cost_total
        holdings_value += value
        positions.append({
            "代码": code,
            "名称": pos.get("name", ""),
            "股数": shares,
            "成本价": round(cost_total / shares, 3),
            "现价": round(price, 3),
            "市值": round(value, 2),
            "盈亏": round(pnl, 2),
            "盈亏率": round(pnl / cost_total * 100, 2) if cost_total else 0.0,
        })

    positions.sort(key=lambda p: p["市值"], reverse=True)
    total = state["cash"] + holdings_value
    profit = total - state["initial_cash"]
    return {
        "initial_cash": round(state["initial_cash"], 2),
        "cash": round(state["cash"], 2),
        "holdings_value": round(holdings_value, 2),
        "total_value": round(total, 2),
        "profit": round(profit, 2),
        "profit_pct": round(profit / state["initial_cash"] * 100, 2)
        if state["initial_cash"] else 0.0,
        "positions": positions,
    }


def _execute_paper_cycle(state: dict, stock_list: list[dict], quotes: dict[str, dict]) -> list[dict]:
    """执行一个交易日的随机买卖，返回当日操作记录。"""
    trades: list[dict] = []

    for code, quote in quotes.items():
        price = quote.get("最新价")
        if price is not None:
            state["last_price"][code] = price

    def price_of(code: str) -> float | None:
        q = quotes.get(code) or {}
        price = q.get("最新价") or state["last_price"].get(code)
        try:
            return float(price) if price is not None else None
        except (TypeError, ValueError):
            return None

    # 1) 已持仓股票：按当天五只里的建议操作，而不是随机掷骰
    #    建议卖出 -> 清仓；建议买入 -> 加仓；建议不动/无数据 -> 继续持有
    signal = {s.get("代码"): s for s in stock_list}
    holding_codes = sorted(
        state["holdings"].keys(),
        key=lambda c: (signal.get(c) or {}).get("综合评分") or -1,
        reverse=True,
    )
    for code in holding_codes:
        pos = state["holdings"].get(code)
        if not pos:
            continue

        name = pos.get("name", "")
        shares = int(pos.get("shares", 0))
        cost_total = float(pos.get("cost_total", 0.0))
        price = price_of(code)
        stock = signal.get(code)
        advice = stock.get("建议") if stock else None
        reason = (stock.get("建议原因") if stock else "") or ""

        if price is None or price <= 0:
            trades.append({
                "代码": code, "名称": name, "动作": "持有",
                "价格": None, "股数": shares, "金额": 0.0, "盈亏": None,
                "原因": "行情缺失，继续持有",
            })
            continue

        if advice == "卖出":
            amount = price * shares
            state["cash"] += amount
            pnl = amount - cost_total
            trades.append({
                "代码": code, "名称": name, "动作": "卖出",
                "价格": round(price, 3), "股数": shares, "金额": round(amount, 2),
                "盈亏": round(pnl, 2), "原因": reason or "建议卖出",
            })
            del state["holdings"][code]
        elif advice == "买入":
            # 加仓：每次只买 100 股
            cost = price * 100
            if state["cash"] >= cost:
                state["cash"] -= cost
                pos["shares"] = shares + 100
                pos["cost_total"] = cost_total + cost
                state["last_price"][code] = price
                trades.append({
                    "代码": code, "名称": name, "动作": "加仓",
                    "价格": round(price, 3), "股数": 100, "金额": round(cost, 2),
                    "盈亏": None, "原因": reason or "建议买入",
                })
            else:
                trades.append({
                    "代码": code, "名称": name, "动作": "持有",
                    "价格": round(price, 3), "股数": shares, "金额": 0.0, "盈亏": None,
                    "原因": "建议买入，但现金不足",
                })
        else:
            trades.append({
                "代码": code, "名称": name, "动作": "持有",
                "价格": round(price, 3), "股数": shares, "金额": 0.0, "盈亏": None,
                "原因": reason or "不在今日五只，继续持有",
            })

    # 2) 当天五只里建议“买入”的：随机顺序买入，最多持有 5 只
    candidates = [
        s for s in stock_list
        if s.get("建议") == "买入" and s.get("最新价")
    ]
    random.shuffle(candidates)

    for s in candidates:
        slots = PAPER_MAX_POSITIONS - len(state["holdings"])
        if slots <= 0:
            break

        code = s["代码"]
        if code in state["holdings"]:
            continue

        price = s.get("最新价")
        try:
            price = float(price)
        except (TypeError, ValueError):
            continue
        if price <= 0:
            continue

        # 每次买入只买 100 股
        cost = price * 100
        if state["cash"] < cost:
            continue

        state["cash"] -= cost
        state["holdings"][code] = {
            "name": s.get("名称", ""),
            "shares": 100,
            "cost_total": cost,
        }
        state["last_price"][code] = price
        trades.append({
            "代码": code, "名称": s.get("名称", ""), "动作": "买入",
            "价格": round(price, 3), "股数": 100, "金额": round(cost, 2),
            "盈亏": None, "原因": f"{s.get('综合评分')}分·建议买入",
        })

    return trades


def _merge_holdings_codes(state: dict, codes: list[str], limit: int = 5) -> list[str]:
    """把当前持仓并入当天候选，保证持仓一定在五只里。"""
    merged = [str(c) for c in state["holdings"].keys()]
    for c in codes:
        c = str(c).strip()
        if c and c not in merged:
            merged.append(c)
    return merged[:limit]


def _paper_try_execute(state: dict, codes: list[str], today_str: str) -> tuple[bool, bool]:
    """在锁内执行当日结算；返回 (是否已结算, 是否因行情缺失未结算)。"""
    global _paper_retry_at

    if time.time() < _paper_retry_at:
        return False, True

    codes = _merge_holdings_codes(state, codes)
    quote_codes = list(dict.fromkeys(codes + list(state["holdings"].keys())))
    quotes = fetch_realtime_quotes(quote_codes)
    if not any((quotes.get(c) or {}).get("最新价") is not None for c in codes):
        _paper_retry_at = time.time() + _PAPER_QUOTE_RETRY_SECONDS
        return False, True

    name_map = {c: n for c, n in ALL_STOCKS}
    stock_list: list[dict] = []
    for c in codes:
        q = quotes.get(c)
        if q:
            q["名称"] = q.get("名称") or name_map.get(c, "")
            stock_list.append(q)
        else:
            stock_list.append({
                "代码": c,
                "名称": name_map.get(c, ""),
                "最新价": None,
                "涨跌幅": None,
                "成交量": None,
                "换手率": None,
            })
    score_stocks(stock_list)
    advice_stocks(stock_list)

    trades = _execute_paper_cycle(state, stock_list, quotes)
    state["last_run"] = today_str
    state["trades"][today_str] = trades

    # 只保留最近 60 个交易日的操作记录
    for d in sorted(state["trades"])[:-60]:
        state["trades"].pop(d, None)

    snap = _paper_snapshot(state)
    state["history"] = [h for h in state["history"] if h.get("date") != today_str]
    state["history"].append({
        "date": today_str,
        "total_value": snap["total_value"],
        "profit": snap["profit"],
        "profit_pct": snap["profit_pct"],
    })
    state["history"] = state["history"][-120:]
    _save_paper_state(state)

    _paper_retry_at = 0.0
    return True, False


def _paper_candidate_codes(state: dict, limit: int = 5) -> list[str]:
    """当天候选：持仓必选，其次收藏，剩余名额随机补足。"""
    known = {c for c, _ in ALL_STOCKS}
    codes: list[str] = []

    for c in state["holdings"].keys():
        if len(codes) >= limit:
            break
        c = str(c).strip()
        if not c or c in codes:
            continue
        if known and c not in known:
            continue
        codes.append(c)

    for c in state.get("favorites", []):
        if len(codes) >= limit:
            break
        c = str(c).strip()
        if not c or c in codes:
            continue
        if known and c not in known:
            continue
        codes.append(c)

    need = limit - len(codes)
    if need > 0 and ALL_STOCKS:
        pool = [c for c, _ in ALL_STOCKS if c not in codes]
        if pool:
            codes.extend(random.sample(pool, min(need, len(pool))))
    return codes


def _paper_scheduler_tick() -> None:
    """到达当天随机时间后自动结算一次，不依赖页面是否打开。"""
    now = datetime.now()
    day = now.date()
    if day.weekday() >= 5 or not _in_trading_session(now):
        return

    with _paper_lock:
        state = _load_paper_state()
        before = (state.get("schedule_date"), state.get("schedule_at"))
        scheduled = _ensure_schedule(state, day, now)
        if (state.get("schedule_date"), state.get("schedule_at")) != before:
            _save_paper_state(state)

        if scheduled is None or now < scheduled:
            return
        if state.get("last_run") == day.isoformat():
            return
        if not ALL_STOCKS:
            warmup()
            return

        codes = _paper_candidate_codes(state)
        _paper_try_execute(state, codes, day.isoformat())


def _paper_scheduler_loop() -> None:
    while True:
        try:
            _paper_scheduler_tick()
        except Exception as exc:
            log.warning("模拟账户定时结算异常: %s", exc)
        time.sleep(20)


_paper_scheduler_started = False
_paper_scheduler_guard = threading.Lock()


def _start_paper_scheduler() -> None:
    global _paper_scheduler_started
    with _paper_scheduler_guard:
        if _paper_scheduler_started:
            return
        _paper_scheduler_started = True
    threading.Thread(
        target=_paper_scheduler_loop, daemon=True, name="paper-trade-scheduler"
    ).start()


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------
@bp.route("/")
def index():
    return render_template("stock_random.html")


@bp.get("/api/random-five")
def api_random_five():
    if not ALL_STOCKS:
        warmup()  # 首次加载失败后按间隔重试
        return jsonify({"ok": False, "msg": "股票列表尚未加载完成，请稍后重试"}), 503

    known = {c for c, _ in ALL_STOCKS}
    name_map = {c: n for c, n in ALL_STOCKS}

    # 1) 当前持仓必须进入当天五只
    paper_state = _load_paper_state()
    picks: list[tuple[str, str]] = []
    for code, pos in paper_state["holdings"].items():
        if len(picks) >= 5:
            break
        code = str(code).strip()
        if code in known and all(code != c for c, _ in picks):
            picks.append((code, pos.get("name") or name_map.get(code, "")))

    # 2) 收藏其次（前端传 ?favorites=code1,code2,...）
    favs_raw = request.args.get("favorites", "")
    fav_codes: list[str] = []
    for c in (favs_raw.split(",") if favs_raw else []):
        if len(fav_codes) >= 5:
            break
        c = c.strip()
        if not c or c not in known or c in fav_codes:
            continue
        fav_codes.append(c)
        if len(picks) < 5 and all(c != code for code, _ in picks):
            picks.append((c, name_map[c]))

    # 3) 剩余名额随机补足
    need = max(0, 5 - len(picks))
    if need > 0:
        chosen = {c for c, _ in picks}
        pool = [(c, n) for c, n in ALL_STOCKS if c not in chosen]
        extra = random.sample(pool, min(need, len(pool))) if pool else []
        picks.extend(extra)

    codes = [c for c, _ in picks]

    quotes = fetch_realtime_quotes(codes)

    # 把没取到行情的也带上（仅代码名称），前端可区分
    stocks_out = []
    for code, name in picks:
        q = quotes.get(code)
        if q:
            stocks_out.append(q)
        else:
            stocks_out.append({
                "代码": code,
                "名称": name,
                "最新价": None,
                "涨跌幅": None,
                "成交量": None,
                "换手率": None,
            })

    score_stocks(stocks_out)
    advice_stocks(stocks_out)

    ok_count = sum(1 for s in stocks_out if s["最新价"] is not None)
    return jsonify({
        "ok": True,
        "requested": 5,
        "fetched": ok_count,
        "favorites": fav_codes,
        "stocks": stocks_out,
        "usage": get_api_usage(),
    })


@bp.route("/api/favorites", methods=["POST"])
def api_update_favorites():
    """同步前端收藏列表，供后台随机时间结算时优先使用。"""
    payload = request.get_json(silent=True) or {}
    raw = payload.get("favorites")
    if raw is None:
        raw = request.args.get("favorites", "")
    if isinstance(raw, str):
        raw = raw.split(",")

    codes: list[str] = []
    for c in raw or []:
        c = str(c).strip()
        if len(c) == 6 and c.isdigit() and c not in codes:
            codes.append(c)
        if len(codes) >= 5:
            break

    with _paper_lock:
        state = _load_paper_state()
        if state.get("favorites") != codes:
            state["favorites"] = codes
            _save_paper_state(state)
    return jsonify({"ok": True, "favorites": codes})


@bp.route("/api/paper-trade/step", methods=["GET", "POST"])
def api_paper_trade_step():
    """
    返回模拟账户状态。
    每个交易日会在固定的随机交易时间由后台线程自动结算一次；
    这里也做一次到期检查，方便页面打开时立即看到结果。
    """
    payload = request.get_json(silent=True) or {}
    raw_codes = payload.get("codes")
    if raw_codes is None:
        raw_codes = request.args.get("codes", "")
    if isinstance(raw_codes, str):
        raw_codes = raw_codes.split(",")

    codes: list[str] = []
    for c in raw_codes or []:
        c = str(c).strip()
        if len(c) == 6 and c.isdigit() and c not in codes:
            codes.append(c)
        if len(codes) >= 5:
            break

    with _paper_lock:
        state = _load_paper_state()
        today = date.today()
        today_str = today.isoformat()
        now = datetime.now()

        before = (state.get("schedule_date"), state.get("schedule_at"))
        scheduled = _ensure_schedule(state, today, now)
        if (state.get("schedule_date"), state.get("schedule_at")) != before:
            _save_paper_state(state)

        is_trading_day = today.weekday() < 5
        ran_today = state.get("last_run") == today_str
        session_state = _session_state(now)
        no_quotes = False

        # 到达当天随机交易时间后结算一次
        if (is_trading_day and not ran_today and scheduled is not None
                and session_state == "open" and now >= scheduled):
            if not codes and ALL_STOCKS:
                codes = _paper_candidate_codes(state)
            if codes:
                ran_today, no_quotes = _paper_try_execute(state, codes, today_str)
            elif not ALL_STOCKS:
                warmup()

        snap = _paper_snapshot(state)
        return jsonify({
            "ok": True,
            "date": today_str,
            "is_trading_day": is_trading_day,
            "ran_today": ran_today,
            "no_quotes": no_quotes,
            "session_state": session_state,
            "schedule_time": scheduled.strftime("%H:%M:%S") if scheduled else None,
            "trades": state["trades"].get(today_str, []) if ran_today else [],
            "usage": get_api_usage(),
            **snap,
        })


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def _warmup():
    global ALL_STOCKS
    ALL_STOCKS = load_all_stocks()


_load_state = {"loading": False, "last_attempt": 0.0}
_load_lock = threading.Lock()
_LOAD_RETRY_INTERVAL = 60.0  # 加载失败后再次尝试的最小间隔（秒）


def warmup() -> bool:
    """后台线程加载全 A 股列表；已加载、正在加载或刚失败过则跳过。"""
    with _load_lock:
        if ALL_STOCKS or _load_state["loading"]:
            return False
        if time.time() - _load_state["last_attempt"] < _LOAD_RETRY_INTERVAL:
            return False
        _load_state["loading"] = True
        _load_state["last_attempt"] = time.time()

    def _run():
        try:
            _warmup()
        finally:
            with _load_lock:
                _load_state["loading"] = False

    threading.Thread(target=_run, daemon=True, name="stock-random-load").start()
    return True


def register_into(host: Flask, url_prefix: str = "/stock") -> None:
    """嵌入其他 Flask 应用：页面 <prefix>/，接口 <prefix>/api/random-five。"""
    host.register_blueprint(bp, url_prefix=url_prefix)
    warmup()
    _start_paper_scheduler()


app.register_blueprint(bp)


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
    _warmup()
    _start_paper_scheduler()
    log.info("Flask 启动，监听 0.0.0.0:8080")
    app.run(host="0.0.0.0", port=8080, debug=False)
