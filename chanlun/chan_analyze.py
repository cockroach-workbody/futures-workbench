#!/usr/bin/env python3
"""缠论分析统一入口。

用法：
    python3 chan_analyze.py <csv> [--strict-bars] [--no-macd] [--json out.json]

CSV 需含表头，列名支持：date/time/timestamp、open、high、low、close、volume（大小写不敏感）。
也可直接用 --demo 跑内置合成行情验证管线。

分析管线（严格对应缠师原文的构造顺序）：
    原始 K 线
      → 包含处理（merge_klines）
      → 分型（find_fractals）
      → 笔（build_bis）
      → 线段（build_segments，特征序列 + 笔破坏双判据）
      → 中枢（build_centers）
      → 背驰（find_divergences）
      → 三类买卖点（find_trade_points）
"""

import argparse
import csv
import json
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from chan_core import merge_klines, find_fractals, build_bis, build_segments
from chan_macd import macd
from chan_center import build_centers, classify_trend, center_state, find_divergences
from chan_trade import find_trade_points, interval_nest


def load_csv(path):
    """读取 OHLCV CSV。自动识别列名。"""
    alias = {
        "open": {"open", "o", "开盘", "开盘价"},
        "high": {"high", "h", "最高", "最高价"},
        "low": {"low", "l", "最低", "最低价"},
        "close": {"close", "c", "收盘", "收盘价"},
        "volume": {"volume", "vol", "v", "成交量"},
        "date": {"date", "time", "datetime", "timestamp", "日期", "时间", "trade_date"},
    }
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            raise SystemExit("CSV 缺少表头")
        colmap = {}
        for field in reader.fieldnames:
            k = field.strip().lower()
            for canon, names in alias.items():
                if k in names and canon not in colmap:
                    colmap[canon] = field
        for need in ("high", "low", "close"):
            if need not in colmap:
                raise SystemExit(f"CSV 缺少必需列：{need}")

        bars, labels = [], []
        for row in reader:
            try:
                bars.append({
                    "high": float(row[colmap["high"]]),
                    "low": float(row[colmap["low"]]),
                    "close": float(row[colmap["close"]]),
                    "open": float(row[colmap["open"]]) if "open" in colmap else 0.0,
                    "volume": float(row[colmap["volume"]]) if "volume" in colmap else 0.0,
                })
                labels.append(row.get(colmap.get("date", ""), ""))
            except (TypeError, ValueError):
                continue
    return bars, labels


def analyze(bars, labels=None, strict_bars=True, use_macd=True):
    """跑完整管线，返回结构化结果字典。"""
    labels = labels or [str(i) for i in range(len(bars))]

    merged = merge_klines(bars)
    fractals = find_fractals(merged)
    bis = build_bis(merged, fractals, strict=strict_bars)
    segments = build_segments(bis)

    m = macd([b["close"] for b in bars]) if use_macd else None
    centers = build_centers(segments)
    trend = classify_trend(centers, segments)

    for i, c in enumerate(centers):
        nxt = centers[i + 1] if i + 1 < len(centers) else None
        c.state = center_state(c, nxt)

    divs = find_divergences(segments, centers, m)
    points = find_trade_points(segments, centers, divs)

    return {
        "input_bars": len(bars),
        "merged_bars": len(merged),
        "fractals": len(fractals),
        "bi_count": len(bis),
        "segment_count": len(segments),
        "center_count": len(centers),
        "trend": trend,
        "centers": [c.to_dict() for c in centers],
        "segments": [s.to_dict() for s in segments],
        "divergences": [d.to_dict() for d in divs],
        "trade_points": [p.to_dict() for p in points],
        "bis": [b.to_dict() for b in bis],
        "labels": labels[:5] + (["..."] if len(labels) > 5 else []),
        # 内部对象（不参与 JSON 序列化），供 fusion 等下游技能精细消费
        "_segments_obj": segments,
        "_centers_obj": centers,
        "_trade_points": points,
        "_bis_obj": bis,
    }


def render_text(res, top=8):
    """生成可读文本报告。"""
    lines = []
    lines.append("=" * 62)
    lines.append("缠论结构分析报告")
    lines.append("=" * 62)
    lines.append(f"原始K线 {res['input_bars']}  合并后 {res['merged_bars']}  "
                 f"分型 {res['fractals']}  笔 {res['bi_count']}  "
                 f"线段 {res['segment_count']}  中枢 {res['center_count']}")
    lines.append(f"整体走势类型：{_trend_cn(res['trend'])}")
    lines.append("")

    lines.append("--- 走势中枢 ---")
    if not res["centers"]:
        lines.append("  尚未形成有效中枢（数据不足或处于单边单中枢段）")
    for c in res["centers"][-top:]:
        lines.append(f"  #{c['index']} [{c['zd']:.2f}, {c['zg']:.2f}] "
                     f"DD={c['dd']:.2f} GG={c['gg']:.2f} "
                     f"方向={_dir_cn(c['dir'])} 段数={c['segments']} "
                     f"状态={_state_cn(c['state'])} K线[{c['start_idx']},{c['end_idx']}]")
    lines.append("")

    lines.append("--- 背驰 ---")
    if not res["divergences"]:
        lines.append("  无背驰")
    for d in res["divergences"][-top:]:
        kind = "趋势背驰" if d["kind"] == "trend" else "盘整背驰"
        direction = "顶背驰" if d["dir"] > 0 else "底背驰"
        lines.append(f"  {kind}/{direction} 价格 {d['price'][0]:.2f}->{d['price'][1]:.2f} "
                     f"力度 {d['power'][0]:.4f}->{d['power'][1]:.4f} "
                     f"比值={d['ratio']:.3f} ({d['metric']})")
    lines.append("")

    lines.append("--- 三类买卖点 ---")
    if not res["trade_points"]:
        lines.append("  无明确买卖点")
    for p in res["trade_points"][-top:]:
        lines.append(f"  {p['label']} @K{p['idx']} 价 {p['price']:.2f}  "
                     f"强度={p['strength']:.2f}  {p['reason']}")
    lines.append("")
    lines.append("提示：本报告为结构化技术分析输出，不构成投资建议。")
    return "\n".join(lines)


def _trend_cn(t):
    return {
        "uptrend": "上涨趋势（至少两个依次同向上移中枢）",
        "downtrend": "下跌趋势（至少两个依次同向下移中枢）",
        "consolidation": "盘整（仅一个中枢）",
        "expanded_consolidation": "中枢扩展后的高级别盘整",
        "undefined": "未定义（中枢尚未形成）",
    }.get(t, t)


def _dir_cn(d):
    return "向上" if d > 0 else "向下"


def _state_cn(s):
    return {"extend": "延伸", "expand": "扩展", "reborn": "新生"}.get(s, s)


def make_demo_bars(n=800, seed=42):
    """合成带趋势与震荡交替的行情，用于快速验证管线（无需外部数据）。

    刻意让趋势段与震荡段交替：全用强单边趋势会使中枢自然稀缺，
    那不是算法问题，而是数据问题。
    """
    rnd = random.Random(seed)
    bars, price, phase = [], 100.0, 0
    while len(bars) < n:
        phase += 1
        mode = phase % 3
        length = rnd.randint(30, 50) if mode else rnd.randint(35, 60)
        drift = (0.30 if (phase % 6 in (1, 2)) else -0.30) if mode else 0.0
        osc = 0.55 if mode else 1.30
        anchor = price
        for _ in range(length):
            price = max(5.0, price + drift + rnd.gauss(0, osc))
            bars.append({
                "open": price,
                "high": price + abs(rnd.gauss(0, 0.45)) + 0.1,
                "low": price - abs(rnd.gauss(0, 0.45)) - 0.1,
                "close": price,
                "volume": rnd.randint(900, 5000),
            })
        if mode == 0:
            price = anchor
    return bars[:n]


def main():
    ap = argparse.ArgumentParser(description="缠论结构分析")
    ap.add_argument("csv", nargs="?", help="OHLCV CSV 路径")
    ap.add_argument("--demo", action="store_true", help="使用内置合成行情")
    ap.add_argument("--strict-bars", dest="strict", action="store_true", default=True,
                    help="使用老笔严格定义（默认）")
    ap.add_argument("--loose-bars", dest="strict", action="store_false",
                    help="使用新笔放宽定义")
    ap.add_argument("--no-macd", action="store_true", help="力度度量退化��价格振幅")
    ap.add_argument("--json", help="将完整结果写入 JSON 文件")
    ap.add_argument("--quiet", action="store_true", help="只输出摘要")
    args = ap.parse_args()

    if args.demo:
        bars = make_demo_bars()
        labels = [f"D{i}" for i in range(len(bars))]
    elif args.csv:
        bars, labels = load_csv(args.csv)
    else:
        ap.print_help()
        return

    if len(bars) < 30:
        print(f"警告：K线仅 {len(bars)} 根，结构可能不可靠（建议 ≥ 200 根）",
              file=sys.stderr)

    res = analyze(bars, labels, strict_bars=args.strict, use_macd=not args.no_macd)
    if args.quiet:
        print(json.dumps({k: v for k, v in res.items()
                          if not k.startswith("_") and k not in ("bis", "labels")},
                         ensure_ascii=False, indent=2))
    else:
        print(render_text(res))

    if args.json:
        out = {k: v for k, v in res.items() if not k.startswith("_") and k != "bis"}
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=2)
        print(f"\n完整 JSON 已写入 {args.json}")


if __name__ == "__main__":
    main()
