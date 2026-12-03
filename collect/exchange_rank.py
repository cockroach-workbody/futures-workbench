#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
交易所官方会员持仓三榜统一采集层（2026-12-02 新增）。

背景
----
旧实现只走新浪镜像 vFutures_Positions_cjcc.php：
  - DCE 品种（A/C/JD/LH/M/P/Y/L/PP/V/I/JM/J）自 11-30 起返回空榜；
  - 广期所（SI/LC/PS/PT/PD）新浪镜像从不公布会员排名。
实测（2026-12-02）交易所官方接口全部可用：
  - SHFE  get_shfe_rank_table(date, vars_list=[code])
  - CZCE  get_rank_table_czce(date)
  - GFEX  futures_gfex_position_rank(date, vars_list=[code])
  - DCE   官方下载口返回 412 反爬、备用口超时 —— DCE 仍保留新浪源。

本模块把官方 DataFrame 归一成三榜行结构（与新浪解析结果同构）：
  {"long":[{"name","val","chg"}], "short":[...], "vol":[...]}
供 capflow_all_months.py（全月份）与 akshare_capital_flow.py（主力合约）共用。

交易所官方列名统一为：
  vol_party_name / vol / vol_chg
  long_party_name / long_open_interest / long_open_interest_chg
  short_party_name / short_open_interest / short_open_interest_chg
CZCE 数值带千分位逗号（"71,712"），需清洗。

缓存策略
--------
官方接口按「品种 + 交易日」一次返回全部合约三榜，比新浪「单合约」请求更省。
在 fetch_exchange_day() 层做品种级内存缓存，同一次运行中多合约共用一次请求；
落盘仍走原有 amrank/<CODE>/<DATE>.json 的单合约结构，不改动下游。
"""
import re
import warnings
from concurrent.futures import ThreadPoolExecutor

warnings.filterwarnings("ignore")

import pandas as pd
import akshare as ak

DCE_CODES = {"A", "B", "C", "CS", "JD", "LH", "M", "P", "Y", "L", "PP", "V",
             "I", "J", "JM", "EG", "RR", "EB", "PG", "FB", "BB", "BZ", "LG"}
GFEX_CODES = {"SI", "LC", "PS", "PT", "PD"}

# 同一进程内缓存：(kind, code_upper, date8) -> {sym_upper: 三榜} 或 None(失败)
_MEM_CACHE = {}
# 全局压力表：官方接口对全品种并发敏感，限制同时在途请求数
_SEM = None
_SEM_LIMIT = 4


def _get_sem():
    global _SEM
    if _SEM is None:
        from threading import BoundedSemaphore
        _SEM = BoundedSemaphore(_SEM_LIMIT)
    return _SEM


def exchange_of(code):
    """返回 'DCE' / 'GFEX' / 'SHFE' / 'CZCE'。未知品种按新浪处理。"""
    c = (code or "").upper()
    if c in DCE_CODES:
        return "DCE"
    if c in GFEX_CODES:
        return "GFEX"
    # 上期所品种（含贵金属/有色/黑色成材/能源化工）
    if c in {"RB", "HC", "BU", "RU", "CU", "AL", "ZN", "PB", "NI", "SN", "AU", "AG",
             "FU", "WR", "SS", "SP", "SC", "NR", "LU", "AO", "BR", "EC", "AD", "OP"}:
        return "SHFE"
    # 其余按郑商所处理（FG/SA/SR/CF/RM/OI/AP/CJ/TA/MA/UR/...）
    return "CZCE"


def _num(v):
    """清洗数值：去千分位逗号、全角空格；失败返回 0.0。"""
    if v is None:
        return 0.0
    if isinstance(v, str):
        v = v.replace(",", "").replace("，", "").strip()
    try:
        return float(pd.to_numeric(v, errors="coerce") or 0)
    except Exception:
        return 0.0


def _rows(df, name_col, val_col, chg_col):
    """官方 DataFrame → [{"name","val","chg"}]，与 capflow_all_months._rows_of 同构。"""
    out = []
    if df is None or not hasattr(df, "iterrows"):
        return out
    for _, x in df.iterrows():
        name = str(x.get(name_col, "") or "").strip()
        if not name or name in ("合计", "小计", "名次", "nan", "None"):
            continue
        out.append({"name": name, "val": _num(x.get(val_col)), "chg": _num(x.get(chg_col))})
    return out


def _frame_to_rank(df):
    """单个合约的官方 DataFrame → 三榜 dict。"""
    return {
        "long": _rows(df, "long_party_name", "long_open_interest", "long_open_interest_chg"),
        "short": _rows(df, "short_party_name", "short_open_interest", "short_open_interest_chg"),
        "vol": _rows(df, "vol_party_name", "vol", "vol_chg"),
    }


def _norm_sym(raw):
    """官方合约 key → 本项目 4 位年份大写符号。

    SHFE/GFEX: 'rb2705' / 'si2701' → 'RB2705' / 'SI2701'
    CZCE:      'UR707'  → 'UR2707'（郑商所 3 位月份，补 20 世纪头位 '2'）
               'AP'     → None（品种级排名，非合约，跳过避免与合约级重复累加）
    日线/新浪缓存统一用 4 位年份，故必须归一。
    """
    s = str(raw or "").strip().upper()
    m = re.fullmatch(r"([A-Z]{2,3})(\d{3})", s)
    if m:
        # 郑商所 3 位：年份个位 + 月份两位 → 20YYMM
        return f"{m.group(1)}2{m.group(2)}"
    if re.fullmatch(r"[A-Z]{2,3}\d{4}", s):
        return s
    return None


def fetch_exchange_day(code, date8):
    """按品种+交易日抓官方三榜，返回 {SYM_UPPER: 三榜}；失败返回 {}。

    并发安全：同一 (交易所, 品种, 日期) 只请求一次，结果写入进程内缓存。
    DCE 直接返回 {}（由调用方回退新浪）。
    """
    code = (code or "").upper()
    d8 = re.sub(r"\D", "", str(date8 or ""))[:8]
    exch = exchange_of(code)
    if exch == "DCE" or len(d8) != 8:
        return {}

    key = (exch, code, d8)
    if key in _MEM_CACHE:
        return _MEM_CACHE[key] or {}

    import time
    result = {}
    last_err = None
    # 广期所官方接口偶发限流（返回空 dict 而非抛异常），单靠 1 次请求不稳定。
    # 2026-12-03 加强：最多 3 次、空结果也重试、递增退避（0.8/1.6s）。
    for attempt in range(3):
        with _get_sem():
            try:
                if exch == "GFEX":
                    raw = ak.futures_gfex_position_rank(date=d8, vars_list=[code])
                elif exch == "SHFE":
                    raw = ak.get_shfe_rank_table(date=d8, vars_list=[code])
                else:  # CZCE: 接口不支持 vars_list，返回全部品种后按 code 过滤
                    raw = ak.get_rank_table_czce(date=d8)
                result = {}
                if isinstance(raw, dict):
                    for sym_raw, df in raw.items():
                        if exch == "CZCE" and str(sym_raw).upper() != code and not str(sym_raw).upper().startswith(code):
                            continue
                        sym = _norm_sym(sym_raw)
                        if not sym or not sym.startswith(code):
                            continue
                        rank = _frame_to_rank(df)
                        if rank["long"] or rank["short"] or rank["vol"]:
                            result[sym] = rank
                last_err = None
                if result:
                    break  # 真正拿到数据才停；空结果继续重试
                last_err = TimeoutError("官方接口返回空榜（疑似限流），重试")
            except Exception as e:
                last_err = e
                result = {}
        if last_err:
            time.sleep(0.8 * (attempt + 1))
    # 缓存策略（2026-12-03 修正）：
    # 广期所官方接口对并发敏感——预热阶段多线程打过去会限流，返回空 dict（非异常）。
    # 若把空结果也缓存，后续并发阶段会命中空缓存而永久跳过该 (品种,日期)，
    # 这正是 12-02 广期所三榜全空、rank_month_count=0 的根因。
    # 修正：只有真正取到榜（result 非空）才缓存；空结果不缓存，给后续重试机会。
    # 代价：确实无榜的日期（如节假日/无持仓）会多请求几次，但正确性优先。
    if last_err is None and result:
        _MEM_CACHE[key] = result
    return result


def prefetch(codes, date8, workers=4):
    """批量预热官方三榜缓存（按品种并发）。返回成功品种数。"""
    todo = [c for c in dict.fromkeys([x.upper() for x in codes])
            if exchange_of(c) != "DCE"]
    if not todo:
        return 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(fetch_exchange_day, c, date8) for c in todo]
        ok = 0
        for fu in futs:
            try:
                ok += 1 if fu.result() else 0
            except Exception:
                pass
    return ok


def clear_cache():
    _MEM_CACHE.clear()
