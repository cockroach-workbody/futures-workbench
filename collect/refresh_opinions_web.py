#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
期货分析工作台 —— 全网机构观点纯 HTTP 抓取（CI / 本机通用）

背景：原先「WebSearch 全网抓取」依赖 WorkBuddy 代理在会话里执行，11-24 起停摆；
      本脚本改为纯 HTTP 直抓，无代理、无 WebSearch 工具也能每天产出新鲜观点，
      让 GitHub Actions（干净检出、无代理）也能独立刷新全网补丁。

数据源：奇货可查（qhkch）机构观点页，服务端直接渲染，41 品种全覆盖、每日更新。
        https://x.qhkch.com/reports/viewpoint?variety=<品种中文名>
        —— 实测每品种约 10 条、多机构、含日期/立场/摘要，是唯一稳定可脚本化的品种观点源。
        （99期货品种频道页已下线；东方财富 reportapi 是个股研报，均不适合做期货品种观点。）

数据流（与现有管线完全兼容）：
  qhkch 直抓 → 按 6 板块写 collect/_websearch_partial_<板块>.json（本机钩子判据用）
             → 直接以入库补丁 _websearch_opinions.json 为基准，只替换「交易可查」族群写回
               （不调用 _merge_websearch.py 从分片重建——CI 干净检出无分片，重建会把补丁缩水）
             → cloud_cron.py opinion 内 apply_websearch_opinions.py 按族群合并进 opinions_<CODE>.json

族群安全：本脚本产出观点统一打 source="交易可查"（属 FRESH_SOURCES 动态可刷新族群）。
        apply/build_all 按 source 族群替换，只替换同族群旧观点，不碰 qhkch 直抓源与其他历史源。
        为保证与 refresh_opinions_daily.py 的 qhkch 直抓不重复，本脚本 url 里的 qhkch.com
        保持原样（会被 is_qhkch_view 识别为 qhkch 族群）——为避免两套管线重复计数，
        本脚本仅写「分片 + 补丁」，由 cloud_cron.py opinion 统一合并，不直接写 opinions_<CODE>.json。

用法：
  python collect/refresh_opinions_web.py                # 抓取全部 41 品种并合并补丁
  python collect/refresh_opinions_web.py --only RB AU   # 仅调试指定品种（不合并）
  python collect/refresh_opinions_web.py --no-merge     # 只写分片不合并
  python collect/refresh_opinions_web.py --dry-run      # 只探测不落盘

最佳努力：单品种失败跳过、保留旧数据；全局不抛异常，由调用方（cloud_cron / CI）吞掉。
"""
import argparse
import datetime
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import urllib.error

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COLLECT_DIR = os.path.join(BASE, "collect")
sys.path.insert(0, COLLECT_DIR)

import build_all  # noqa: E402  (取 PRODUCTS 品种清单/中文名)

QHKCH_VIEWPOINT = "https://x.qhkch.com/reports/viewpoint?variety={}"
UA = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36",
    "Referer": "https://x.qhkch.com/",
}
SOURCE_TAG = "交易可查"   # 动态可刷新族群（已在 apply_websearch_opinions.FRESH_SOURCES 中）
MAX_AGE_DAYS = 45          # 与 build_all.is_recent_opinion 的 30 天窗口对齐，留 15 天缓冲

STANCE_MAP = {
    "看多": "bullish", "强烈看多": "bullish", "偏多": "bullish", "多": "bullish",
    "看空": "bearish", "强烈看空": "bearish", "偏空": "bearish", "空": "bearish",
    "震荡": "neutral", "中性": "neutral", "观望": "neutral",
}

# qhkch 品种名与工作台显示名不一致的品种
NAME_OVERRIDE = {
    "RU": "天然橡胶", "PP": "PP", "CU": "沪铜", "AL": "沪铝", "AU": "沪金",
    "NI": "沪镍", "ZN": "沪锌", "AG": "沪银", "PB": "沪铅", "SN": "沪锡",
}

# 板块 → 分片文件名（与 collect/_merge_websearch.py 的 PARTS 一致）
CAT_TO_PART = {
    "黑色建材": "black",
    "化工品": "chem",
    "有色金属": "metal",
    "广期板块": "gfex",
}
# 农产品按既有分片划分拆 A/B（与六板块抓取指令一致，避免 agrib 永不更新）
AGRI_A = {"A", "C", "CF", "M", "P", "SR", "Y"}
AGRI_B = {"AP", "CJ", "JD", "LH", "OI", "RM"}


def part_for(p):
    cat = p.get("cat") or p.get("category")
    code = p["code"]
    if code in AGRI_A:
        return "agria"
    if code in AGRI_B:
        return "agrib"
    return CAT_TO_PART.get(cat, "agria")
PARTS = ("black", "agria", "agrib", "chem", "metal", "gfex")

# 与 refresh_opinions_daily.py 一致的条目解析正则
ITEM_RE = re.compile(
    r'<a class="h2 me-3 link-blue"[^>]*href="([^"]*)"[^>]*>(?P<inst>[^<]+)</a>'
    r'.*?机构观点：\s*(?:<span[^>]*>(?P<stance_s>[^<]+)</span>|(?P<stance_t>[^<]+?))\s*(?:</div>|<div)'
    r'.*?强烈程度：(?P<intensity>[^<]+?)\s*(?:</div>|<div)'
    r'.*?发布日期：(?P<date>\d{4}-\d{2}-\d{2})'
    r'.*?<div class="fw-bold">\s*(?P<summary>.*?)\s*</div>',
    re.S,
)


def log(msg):
    ts = datetime.datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def fetch_html(url, retries=3):
    last_err = ""
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.read().decode("utf-8", "ignore"), ""
        except urllib.error.HTTPError as e:
            last_err = f"HTTP {e.code}"
        except Exception as e:  # noqa
            last_err = str(e)[:80]
        if attempt < retries:
            time.sleep(1.2 * attempt)
    return "", last_err


def parse_items(html, variety):
    items = []
    for m in ITEM_RE.finditer(html or ""):
        inst = m.group("inst").strip()
        stance_raw = (m.group("stance_s") or m.group("stance_t") or "").strip()
        date = m.group("date").strip()
        summary = re.sub(r"<[^>]+>", "", m.group("summary")).strip()
        stance = STANCE_MAP.get(stance_raw)
        if stance is None:
            if "多" in stance_raw:
                stance = "bullish"
            elif "空" in stance_raw:
                stance = "bearish"
            else:
                stance = "neutral"
        href = m.group(1).strip()
        url = href if href.startswith("http") else ("https://x.qhkch.com" + href)
        items.append({
            "institution": inst,
            "date": date,
            "stance": stance,
            "title": f"{variety}机构观点(交易可查)",
            "summary": summary,
            "url": url,
            "source": SOURCE_TAG,
        })
    return items


def within_age(v, today):
    try:
        d = datetime.date.fromisoformat(str(v.get("date") or "")[:10])
    except Exception:  # noqa
        return False
    return 0 <= (today - d).days <= MAX_AGE_DAYS


def dedupe(items):
    seen = set()
    out = []
    for v in items:
        key = (v.get("institution"), v.get("date"), v.get("stance"))
        if key in seen:
            continue
        seen.add(key)
        out.append(v)
    return out


def load_part(path):
    if not os.path.exists(path):
        return []
    try:
        d = json.load(open(path, encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa
        return {}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", nargs="*", help="仅抓取指定品种代码（调试用）")
    ap.add_argument("--no-merge", action="store_true", help="只写分片，不合并补丁")
    ap.add_argument("--dry-run", action="store_true", help="只探测，不落盘")
    args = ap.parse_args()

    today = datetime.date.today()
    products = build_all.PRODUCTS
    if args.only:
        want = {c.upper() for c in args.only}
        products = [p for p in products if p["code"] in want]

    # 分片缓冲：{part: {code: [views]}}
    parts = {k: {} for k in PARTS}
    stats = []
    for i, p in enumerate(products, 1):
        code = p["code"]
        variety = NAME_OVERRIDE.get(code) or p["name"]
        url = QHKCH_VIEWPOINT.format(urllib.parse.quote(variety))
        html, err = fetch_html(url)
        if err or not html:
            stats.append((code, 0, err or "空响应"))
            log(f"[{i}/{len(products)}] {code} 失败: {err}")
            continue
        items = parse_items(html, variety)
        fresh = dedupe([v for v in items if within_age(v, today)])
        part = part_for(p)
        parts[part][code] = fresh
        stats.append((code, len(fresh), ""))
        log(f"[{i}/{len(products)}] {code} {len(fresh)} 条")

    ok = sum(1 for _, n, _ in stats if n > 0)
    total = sum(n for _, n, _ in stats)
    failed = [(c, e) for c, n, e in stats if n == 0]
    log(f"抓取完成：{ok}/{len(stats)} 品种有观点，共 {total} 条；失败 {len(failed)} 个")

    if args.dry_run:
        log("dry-run：未落盘")
        return 0

    # 写分片：合并「历史分片 + 本次同族群观点」，只替换交易可查族群，保留其他来源
    written = 0
    for part, by_code in parts.items():
        if not by_code:
            continue
        path = os.path.join(COLLECT_DIR, f"_websearch_partial_{part}.json")
        old = load_part(path)
        for code, new_views in by_code.items():
            kept = [v for v in old.get(code, [])
                    if (v.get("source") or "") != SOURCE_TAG]
            old[code] = dedupe(kept + new_views)
        json.dump(old, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
        written += 1
        log(f"写入分片 {part}: {sum(len(v) for v in old.values())} 条 / {len(old)} 品种")

    log(f"分片写入 {written} 个板块")

    if not args.no_merge and written > 0:
        # 合并到入库补丁（_websearch_opinions.json），而非从分片重建：
        # CI 是干净检出、分片未入库，若用 _merge_websearch.py 从分片重建会把补丁
        # 从千条级覆盖成仅本次抓的 326 条。故直接以补丁历史为基准，只替换交易可查族群。
        patch_path = os.path.join(COLLECT_DIR, "_websearch_opinions.json")
        patch = load_part(patch_path)   # 复用 dict 读取（结构相同：{code: [views]}）
        new_by_code = {}
        for by_code in parts.values():
            for code, views in by_code.items():
                new_by_code.setdefault(code, []).extend(views)
        for code, new_views in new_by_code.items():
            kept = [v for v in patch.get(code, [])
                    if (v.get("source") or "") != SOURCE_TAG]
            patch[code] = dedupe(kept + new_views)
        json.dump(patch, open(patch_path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
        log(f"合并补丁完成：{len(patch)} 品种 / {sum(len(v) for v in patch.values())} 条 "
            f"（以入库补丁为基准，仅替换交易可查族群）")

    return 0


if __name__ == "__main__":
    sys.exit(main())
