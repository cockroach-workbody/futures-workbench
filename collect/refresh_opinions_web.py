#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
期货分析工作台 —— 全网机构观点纯 HTTP 抓取（CI / 本机通用，多源扩大版）

背景：原先「WebSearch 全网抓取」依赖 WorkBuddy 代理在会话里执行，11-24 起停摆；
      本脚本改为纯 HTTP 直抓，无代理、无 WebSearch 工具也能每天产出新鲜全网观点，
      让 GitHub Actions（干净检出、无代理）也能独立刷新全网补丁。

2026-12-17 扩大全网搜索范围（用户明确要求「GitHub 加入 WebSearch 全网源，尽最大可能扩大全网搜索范围」）：
  从原先「只抓 qhkch 一个源」扩展为多源并行：
    1) 奇货可查 qhkch  —— 机构观点页，41 品种，多机构、含日期/立场/摘要（source=交易可查）
    2) 曲合网 quheqihuo —— 按品种频道页（如 /hongzao/ 红枣），文章标题含立场、URL 含日期，
                           覆盖 38+ 品种（source=曲合网），每天新鲜更新
  所有源统一按「来源族群」写入补丁，由 apply_websearch_opinions.py 安全合并。
  单源失败不影响其它源（最佳努力）。

数据流（与现有管线完全兼容）：
  多源直抓 → 按 6 板块写 collect/_websearch_partial_<板块>.json（本机钩子判据用）
           → 以入库补丁 _websearch_opinions.json 为基准，只替换本次抓到的来源族群写回
             （不调用 _merge_websearch.py 从分片重建——CI 干净检出无分片，重建会把补丁缩水）
           → cloud_cron.py / refresh_daily.py 内 apply_websearch_opinions.py 按族群合并进 opinions_<CODE>.json

族群安全：产出观点统一打 source（交易可查 / 曲合网），均属 FRESH_SOURCES 动态可刷新族群；
        apply/build_all 按 source 族群替换，只替换同族群旧观点，不碰 qhkch 直抓源与其他历史源。

用法：
  python collect/refresh_opinions_web.py                  # 抓取全部 41 品种、全部源并合并补丁
  python collect/refresh_opinions_web.py --only RB AU     # 仅调试指定品种（不合并）
  python collect/refresh_opinions_web.py --no-merge       # 只写分片不合并
  python collect/refresh_opinions_web.py --source qhkch   # 只抓指定源（qhkch/quhe/all，默认 all）
  python collect/refresh_opinions_web.py --dry-run        # 只探测不落盘

最佳努力：单品种/单源失败跳过、保留旧数据；全局不抛异常，由调用方（cloud_cron / CI）吞掉。
"""
import argparse
import concurrent.futures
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
QUHE_CHANNEL = "https://www.quheqihuo.com/{}/"
UA = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36",
    "Referer": "https://x.qhkch.com/",
}
SOURCE_QHKCH = "交易可查"   # 动态可刷新族群（已在 apply_websearch_opinions.FRESH_SOURCES）
SOURCE_QUHE = "曲合网"      # 动态可刷新族群（已在 FRESH_SOURCES）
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

# 曲合网频道 slug（品种 code → quheqihuo.com/<slug>/）。已实测覆盖 38/41；
# RM/OI/L/SI/PS/PT/PD 等曲合无独立频道或名称为其它写法，抓不到时跳过即可。
QUHE_SLUG = {
    "RB": "luowengang", "HC": "rejuan", "I": "tiekuangshi", "J": "jiaotan",
    "JM": "jiaomei", "FG": "boli", "SA": "chunjian",
    "M": "doupo", "C": "yumi", "SR": "baitang", "CF": "mianhua", "A": "douyi",
    "Y": "douyou", "P": "zongluyou", "AP": "pingguo", "JD": "jidan",
    "CJ": "hongzao", "LH": "shengzhu",
    "TA": "pta", "MA": "jiachun", "RU": "xiangjiao", "PP": "juyixi",
    "BU": "liqing", "V": "pvc", "UR": "niaosu", "L": "juyixi",
    "CU": "tong", "AL": "lv", "AU": "huangjin", "NI": "nie", "ZN": "xin",
    "AG": "baiyin", "PB": "qian", "SN": "xi",
    "SI": "gongyegui", "LC": "tansuanli",
}

# 板块 → 分片文件名（与 collect/_merge_websearch.py 的 PARTS 一致）
CAT_TO_PART = {
    "黑色建材": "black",
    "化工品": "chem",
    "有色金属": "metal",
    "广期板块": "gfex",
}
AGRI_A = {"A", "C", "CF", "M", "P", "SR", "Y"}
AGRI_B = {"AP", "CJ", "JD", "LH", "OI", "RM"}
PARTS = ("black", "agria", "agrib", "chem", "metal", "gfex")

# qhkch 条目解析正则
ITEM_RE = re.compile(
    r'<a class="h2 me-3 link-blue"[^>]*href="([^"]*)"[^>]*>(?P<inst>[^<]+)</a>'
    r'.*?机构观点：\s*(?:<span[^>]*>(?P<stance_s>[^<]+)</span>|(?P<stance_t>[^<]+?))\s*(?:</div>|<div)'
    r'.*?强烈程度：(?P<intensity>[^<]+?)\s*(?:</div>|<div)'
    r'.*?发布日期：(?P<date>\d{4}-\d{2}-\d{2})'
    r'.*?<div class="fw-bold">\s*(?P<summary>.*?)\s*</div>',
    re.S,
)
# 曲合网频道文章：<a href="/news/202612174508016.html" ... title="标题">
QUHE_ART_RE = re.compile(
    r'<a[^>]+href="(?P<href>(?:https?://(?:www|m)\.quheqihuo\.com)?/news/(?P<ymd>\d{8})\d+\.html?)"[^>]*title="(?P<title>[^"]+)"',
    re.I,
)
# 从标题判立场（按顺序匹配，命中即停）
QUHE_STANCE_PATTERNS = [
    ("bullish", re.compile(r'看多|偏多|做多|多头|上涨|涨超|涨停|走强|反弹|上行|看涨|逢低多|重心上移')),
    ("bearish", re.compile(r'看空|偏空|做空|空头|下跌|跌超|跌停|走弱|下滑|下行|看跌|逢高空|低位|磨底|压价|增仓下跌')),
    ("neutral", re.compile(r'震荡|整理|观望|中性|区间|盘整|窄幅')),
]
# 从正文提取期货公司/机构名
FILM_RE = re.compile(r'([\u4e00-\u9fa5]{2,8}(?:期货|证券|研究院|投资))')


def log(msg):
    ts = datetime.datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def fetch_html(url, retries=2, timeout=25):
    last_err = ""
    for attempt in range(1, retries + 1):
        try:
            hdr = dict(UA)
            hdr["Referer"] = url
            req = urllib.request.Request(url, headers=hdr)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", "ignore"), ""
        except urllib.error.HTTPError as e:
            last_err = f"HTTP {e.code}"
        except Exception as e:  # noqa
            last_err = str(e)[:80]
        if attempt < retries:
            time.sleep(0.8 * attempt)
    return "", last_err


def norm_stance(raw):
    raw = (raw or "").strip()
    if raw in STANCE_MAP:
        return STANCE_MAP[raw]
    if "强烈看多" in raw or "偏多" in raw:
        return "bullish"
    if "强烈看空" in raw or "偏空" in raw:
        return "bearish"
    if "多" in raw:
        return "bullish"
    if "空" in raw:
        return "bearish"
    return "neutral"


def parse_qhkch(html, variety):
    items = []
    for m in ITEM_RE.finditer(html or ""):
        inst = m.group("inst").strip()
        stance_raw = (m.group("stance_s") or m.group("stance_t") or "").strip()
        date = m.group("date").strip()
        summary = re.sub(r"<[^>]+>", "", m.group("summary")).strip()
        href = m.group(1).strip()
        url = href if href.startswith("http") else ("https://x.qhkch.com" + href)
        items.append({
            "institution": inst,
            "date": date,
            "stance": norm_stance(stance_raw),
            "title": f"{variety}机构观点(交易可查)",
            "summary": summary,
            "url": url,
            "source": SOURCE_QHKCH,
        })
    return items


def title_stance(title):
    for stance, pat in QUHE_STANCE_PATTERNS:
        if pat.search(title):
            return stance
    return "neutral"


def _quhe_detail_inst(url):
    """抓单篇曲合文章详情，提取期货公司/机构名。返回机构名或「曲合网」占位。
    抽出为独立函数以便外层并发调度（CI 里 41 品种 × 详情页串行会拖垮 1800s 超时）。"""
    det, _ = fetch_html(url, retries=1, timeout=10)
    if det:
        body = re.sub(r"<script.*?</script>|<style.*?</style>", "", det, flags=re.S)
        body = re.sub(r"<[^>]+>", " ", body)
        firms = [f for f in FILM_RE.findall(body)
                 if f not in ("期货公司", "农产品期货", "金属期货", "能源期货",
                              "化工期货", "金融期货", "红枣期货", "原油期货")]
        if firms:
            return firms[0]
    return "曲合网"


def parse_quhe(html, variety, code, detail_insts=None):
    """从曲合网品种频道页抓文章。日期取自 URL 8 位数字，立场取自标题。
    机构名：detail_insts 为外层并发预取的前 N 篇详情机构名列表（下标对应候选顺序）；
    未提供时退化为「曲合网」占位（仍属真实来源，非编造机构）。"""
    if not html:
        return []
    seen_url = set()
    cands = []
    for m in QUHE_ART_RE.finditer(html):
        ymd = m.group("ymd")
        title = re.sub(r"\s+", " ", m.group("title")).strip()
        href = m.group("href")
        url = href if href.startswith("http") else ("https://www.quheqihuo.com" + href)
        if url in seen_url:
            continue
        seen_url.add(url)
        try:
            date = f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:8]}"
        except Exception:  # noqa
            continue
        cands.append({"title": title, "date": date, "url": url})

    out = []
    detail_insts = detail_insts or []
    for i, c in enumerate(cands):
        inst = detail_insts[i] if i < len(detail_insts) else "曲合网"
        out.append({
            "institution": inst or "曲合网",
            "date": c["date"],
            "stance": title_stance(c["title"]),
            "title": c["title"][:120],
            "summary": c["title"][:200],
            "url": c["url"],
            "source": SOURCE_QUHE,
        })
    return out


# 每个品种预取详情正文的篇数（提取机构名用）。降到 4 篇 + 并发，显著压缩 CI 耗时。
QUHE_DETAIL_N = 4
# 全源抓取的最大并发线程数（奇货可查 + 曲合频道 + 详情）。源站为普通站点，8 线程足够温和。
FETCH_WORKERS = 8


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
        key = (v.get("institution"), v.get("date"), v.get("stance"), v.get("url"))
        if key in seen:
            continue
        seen.add(key)
        out.append(v)
    return out


def load_json_map(path):
    if not os.path.exists(path):
        return {}
    try:
        d = json.load(open(path, encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa
        return {}


def part_for(p):
    cat = p.get("cat") or p.get("category")
    code = p["code"]
    if code in AGRI_A:
        return "agria"
    if code in AGRI_B:
        return "agrib"
    return CAT_TO_PART.get(cat, "agria")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", nargs="*", help="仅抓取指定品种代码（调试用）")
    ap.add_argument("--no-merge", action="store_true", help="只写分片，不合并补丁")
    ap.add_argument("--source", choices=["qhkch", "quhe", "all"], default="all",
                    help="抓取来源：qhkch / quhe / all（默认 all）")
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

    def fetch_product(p):
        """单品种多源抓取（在线程池中并发执行），返回 (code, fresh_views, log_lines)。
        fetch_html 每次新建 Request、无共享状态，可安全并发；主线程统一写 parts 避免竞态。"""
        code = p["code"]
        lines = []
        code_views = []
        # --- 源 1：奇货可查 ---
        if args.source in ("qhkch", "all"):
            variety = NAME_OVERRIDE.get(code) or p["name"]
            url = QHKCH_VIEWPOINT.format(urllib.parse.quote(variety))
            html, err = fetch_html(url)
            if err or not html:
                lines.append(f"{code} qhkch 失败: {err}")
            else:
                items = [v for v in parse_qhkch(html, variety) if within_age(v, today)]
                code_views.extend(items)
                lines.append(f"{code} qhkch {len(items)} 条")
        # --- 源 2：曲合网按品种频道 ---
        if args.source in ("quhe", "all") and code in QUHE_SLUG:
            channel = QUHE_CHANNEL.format(QUHE_SLUG[code])
            html, err = fetch_html(channel)
            if err or not html:
                lines.append(f"{code} 曲合网 失败/无频道: {err}")
            else:
                # 并发预取前 N 篇详情的机构名（原串行 6 篇/品种 × 41 品种是超时主因）
                art_urls = []
                for m in QUHE_ART_RE.finditer(html or ""):
                    href = m.group("href")
                    u = href if href.startswith("http") else ("https://www.quheqihuo.com" + href)
                    if u not in art_urls:
                        art_urls.append(u)
                    if len(art_urls) >= QUHE_DETAIL_N:
                        break
                detail_insts = []
                if art_urls:
                    with concurrent.futures.ThreadPoolExecutor(max_workers=QUHE_DETAIL_N) as dex:
                        detail_insts = list(dex.map(_quhe_detail_inst, art_urls))
                items = [v for v in parse_quhe(html, p["name"], code, detail_insts)
                         if within_age(v, today)]
                code_views.extend(items)
                lines.append(f"{code} 曲合网 {len(items)} 条")
        return code, dedupe(code_views), lines

    # 品种级并发：把 41 品种的频道请求从串行压到 FETCH_WORKERS 并发
    with concurrent.futures.ThreadPoolExecutor(max_workers=FETCH_WORKERS) as ex:
        results = list(ex.map(fetch_product, products))
    for (code, fresh, lines), p in zip(results, products):
        for ln in lines:
            log(ln)
        parts[part_for(p)][code] = fresh
        stats.append((code, len(fresh), ""))

    ok = sum(1 for _, n, _ in stats if n > 0)
    total = sum(n for _, n, _ in stats)
    log(f"抓取完成：{ok}/{len(stats)} 品种有观点，共 {total} 条")

    if args.dry_run:
        log("dry-run：未落盘")
        return 0

    # 写分片：合并「历史分片 + 本次同来源族群观点」，只替换本次抓到的来源，保留其他来源
    src_tags = {SOURCE_QHKCH} if args.source == "qhkch" else \
               {SOURCE_QUHE} if args.source == "quhe" else {SOURCE_QHKCH, SOURCE_QUHE}
    written = 0
    for part, by_code in parts.items():
        if not by_code:
            continue
        path = os.path.join(COLLECT_DIR, f"_websearch_partial_{part}.json")
        old = load_json_map(path)
        for code, new_views in by_code.items():
            kept = [v for v in old.get(code, []) if (v.get("source") or "") not in src_tags]
            old[code] = dedupe(kept + new_views)
        json.dump(old, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
        written += 1
        log(f"写入分片 {part}: {sum(len(v) for v in old.values())} 条 / {len(old)} 品种")

    log(f"分片写入 {written} 个板块")

    if not args.no_merge and written > 0:
        # 合并到入库补丁（_websearch_opinions.json），而非从分片重建：
        # CI 是干净检出、分片未入库，若用 _merge_websearch.py 从分片重建会把补丁
        # 从千条级覆盖成仅本次抓的条数。故直接以补丁历史为基准，只替换本次来源族群。
        patch_path = os.path.join(COLLECT_DIR, "_websearch_opinions.json")
        patch = load_json_map(patch_path)
        new_by_code = {}
        for by_code in parts.values():
            for code, views in by_code.items():
                new_by_code.setdefault(code, []).extend(views)
        for code, new_views in new_by_code.items():
            kept = [v for v in patch.get(code, []) if (v.get("source") or "") not in src_tags]
            patch[code] = dedupe(kept + new_views)
        json.dump(patch, open(patch_path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
        log(f"合并补丁完成：{len(patch)} 品种 / {sum(len(v) for v in patch.values())} 条 "
            f"（以入库补丁为基准，仅替换 {sorted(src_tags)} 族群）")

    return 0


if __name__ == "__main__":
    sys.exit(main())
