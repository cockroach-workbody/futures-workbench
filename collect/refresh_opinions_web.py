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

2026-12-18 口径纠偏（曲合网）：
  曲合网「品种频道」本质是新闻列表，旧实现把所有文章标题都当机构观点（含期市收评、
  交易所通知、其它品种行情），并把正文里出现的「红枣期货/螺纹钢期货」误当期货公司机构名。
  现在改为：只从文章详情的「机构观点：」段落逐家抽取真实机构观点；没有该段落的文章
  一律归为「相关新闻」，写入按品种归档的 collect/news_<CODE>.json，不进入观点/情绪统计。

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
import html as html_lib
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
# 从标题/正文判立场（按顺序匹配，命中即停）
QUHE_STANCE_PATTERNS = [
    # 「乐观」需排除「难言乐观」，「反弹」需排除「反弹乏力」，否则立场会被反向误判
    ("bullish", re.compile(r'看多|偏多|偏强|做多|多头|上涨|涨超|涨停|走强|持续反弹|反弹上行|上行|看涨|逢低多|重心上移|偏乐观')),
    ("bearish", re.compile(r'看空|偏空|偏弱|做空|空头|下跌|跌超|跌停|走弱|下滑|下行|看跌|逢高空|承压|磨底|压价|增仓下跌|难言乐观|反弹乏力|弱势')),
    ("neutral", re.compile(r'震荡|整理|观望|中性|区间|盘整|窄幅')),
]
# 从正文提取期货公司/机构名（旧逻辑保留兼容，但不再作为曲合观点机构名来源）
FILM_RE = re.compile(r'([\u4e00-\u9fa5]{2,8}(?:期货|证券|研究院|投资))')

# 曲合网频道主列表：<div class="list_article"><ul>...</ul>
QUHE_LIST_RE = re.compile(r'<div class="list_article">\s*<ul>(?P<items>.*?)</ul>', re.S)
QUHE_DESC_RE = re.compile(r'<div class="desc">(?P<desc>.*?)</div>', re.S)
QUHE_PUBTIME_RE = re.compile(r'<span class="pubtime[^"]*">\s*(?P<d>\d{4}-\d{2}-\d{2})\s*</span>')
# 详情正文里的「机构观点：」段落，到关键词/上一篇/免责声明为止
QUHE_OPINION_SECTION_RE = re.compile(
    r'机构观点\s*[:：]?\s*(?P<body>.*?)(?=关键词|上一篇|下一篇|相关阅读|免责声明|$)', re.S)
# 机构名 + 冒号 + 观点正文；用 split 形式逐家切分，避免跨机构串行
INST_TOKEN = r'[\u4e00-\u9fa5A-Za-z0-9·（）()]{2,16}?(?:期货|证券|研究院|研究所|投资咨询|资产管理|基金|国际)'
INST_VIEW_SPLIT_RE = re.compile(r'(?P<inst>' + INST_TOKEN + r')\s*[:：]')
GENERIC_INST = {
    "农产品期货", "金属期货", "能源期货", "化工期货", "金融期货", "商品期货",
    "期货公司", "期货市场", "今日期货", "本站", "该机构", "机构",
}
# 新闻跨品种归位用别名（标题/摘要命中即归到对应品种）
CODE_ALIAS = {
    "螺纹钢": "RB", "热卷": "HC", "铁矿石": "I", "铁矿": "I", "焦炭": "J", "焦煤": "JM",
    "玻璃": "FG", "纯碱": "SA", "豆粕": "M", "玉米": "C", "白糖": "SR", "棉花": "CF",
    "豆一": "A", "豆油": "Y", "棕榈油": "P", "苹果": "AP", "鸡蛋": "JD", "红枣": "CJ",
    "生猪": "LH", "PTA": "TA", "甲醇": "MA", "天然橡胶": "RU", "橡胶": "RU", "聚丙烯": "PP",
    "沥青": "BU", "聚氯乙烯": "V", "PVC": "V", "尿素": "UR", "沪铜": "CU", "铜": "CU",
    "沪铝": "AL", "铝": "AL", "沪金": "AU", "黄金": "AU", "沪镍": "NI", "镍": "NI",
    "沪锌": "ZN", "锌": "ZN", "沪银": "AG", "白银": "AG", "沪铅": "PB", "铅": "PB",
    "沪锡": "SN", "锡": "SN", "工业硅": "SI", "碳酸锂": "LC", "多晶硅": "PS",
}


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


def clean_text(fragment):
    """把 HTML 片段转为可判读的纯文本。"""
    t = re.sub(r"<script.*?</script>|<style.*?</style>", "", fragment or "", flags=re.S)
    t = re.sub(r"<[^>]+>", " ", t)
    return re.sub(r"\s+", " ", html_lib.unescape(t)).strip()


def extract_quhe_articles(html):
    """只取曲合网品种频道「最新消息」主列表，避免侧栏全站文章混入本品种。"""
    m = QUHE_LIST_RE.search(html or "")
    block = m.group("items") if m else ""
    if not block:
        return []
    arts, seen = [], set()
    for a in QUHE_ART_RE.finditer(block):
        ymd = a.group("ymd")
        title = re.sub(r"\s+", " ", a.group("title")).strip()
        href = a.group("href")
        url = href if href.startswith("http") else ("https://www.quheqihuo.com" + href)
        if url in seen:
            continue
        seen.add(url)
        tail = block[a.end(): a.end() + 900]
        dm = QUHE_DESC_RE.search(tail)
        desc = clean_text(dm.group("desc")) if dm else ""
        pm = QUHE_PUBTIME_RE.search(tail)
        date = pm.group("d") if pm else f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:8]}"
        arts.append({"title": title, "date": date, "url": url, "desc": desc})
    return arts


def _valid_inst(inst, variety):
    """只允许真正的机构名；品种名+期货（如「红枣期货」）不是机构。"""
    inst = (inst or "").strip()
    if len(inst) < 3 or inst in GENERIC_INST:
        return False
    if inst == (variety or "") + "期货" or inst.startswith(("今日", "本周", "本站", "该")):
        return False
    return bool(re.search(r"(?:期货|证券|研究院|研究所|投资咨询|资产管理|基金|国际)$", inst))


def view_stance(text, title):
    """机构立场：显式看多/看空优先；标题为震荡/区间但正文只是描述外盘偏强时按中性处理。"""
    if re.search(r'看多|看空|偏多|偏空|强烈看多|强烈看空', text or ""):
        return title_stance(text)
    if re.search(r'震荡|窄幅|区间|上下两难|盘整|观望|磨底', title or ""):
        return "neutral"
    return title_stance(text)


def is_global_news(title):
    """全站通用快讯/通知不归到任何单一品种。"""
    return bool(re.search(r"日期市收评|交易所.*通知|关于.*通知|挂牌基准价|多品种.*涨停", title or ""))


def route_quhe_code(text, default_code):
    """文章标题/摘要若明确指向其它品种，归到对应品种；否则留在当前频道品种。"""
    hits = [c for alias, c in CODE_ALIAS.items() if alias in (text or "")]
    if default_code in hits:
        return default_code
    return hits[0] if hits else default_code


def _news_item(art, code, source=SOURCE_QUHE):
    return {
        "code": code,
        "title": art.get("title", "")[:160],
        "date": art.get("date", ""),
        "summary": (art.get("desc") or art.get("title") or "")[:300],
        "url": art.get("url", ""),
        "source": source,
        "kind": "news",
    }


def parse_quhe_detail(url, code, variety, art):
    """抓单篇文章详情：仅「机构观点：」段落逐家抽取观点；否则返回新闻条目。
    返回 (views, news)，news 始终保留（同一文章可同时含资讯与机构观点）。"""
    news = [_news_item(art, route_quhe_code(art.get("title", "") + " " + art.get("desc", ""), code))]
    det, _ = fetch_html(url, retries=1, timeout=10)
    if not det:
        return [], news
    body = clean_text(det)
    sec = QUHE_OPINION_SECTION_RE.search(body)
    if not sec:
        return [], news
    pieces = INST_VIEW_SPLIT_RE.split(sec.group("body"))
    views = []
    for i in range(1, len(pieces) - 1, 2):
        inst = pieces[i].strip()
        text = pieces[i + 1].strip()
        if not _valid_inst(inst, variety) or len(text) < 20:
            continue
        views.append({
            "institution": inst,
            "date": art.get("date", ""),
            "stance": view_stance(text, art.get("title", "")),
            "title": art.get("title", "")[:120],
            "summary": text[:400],
            "url": url,
            "source": SOURCE_QUHE,
        })
    return views, news


# 每个品种抓取详情的篇数（频道主列表实测 16 篇；需读正文「机构观点」段落）。
QUHE_DETAIL_N = 16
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


def in_src_family(v, tags):
    """来源族群判定：'曲合网/东吴期货' 同属 '曲合网' 族群，必须一起替换。"""
    src = (v.get("source") or "").strip()
    return any(src == t or src.startswith(t + "/") for t in tags)


def dedupe_news(items):
    seen, out = set(), []
    for v in items:
        key = (v.get("url"), v.get("title"), v.get("date"))
        if key in seen:
            continue
        seen.add(key)
        out.append(v)
    return out


def write_news(news_by_code, today):
    """按品种写入新闻归档；只替换曲合网族群，保留其它来源的新闻。"""
    patch_path = os.path.join(COLLECT_DIR, "_websearch_news.json")
    old = load_json_map(patch_path)
    for code, items in news_by_code.items():
        kept = [v for v in old.get(code, []) if not in_src_family(v, {SOURCE_QUHE})]
        old[code] = dedupe_news(kept + items)
    json.dump(old, open(patch_path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    for code, items in old.items():
        path = os.path.join(COLLECT_DIR, f"news_{code}.json")
        json.dump({"code": code, "as_of": today.strftime("%Y-%m-%d"),
                   "source": "曲合网", "news": items},
                  open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    log(f"新闻归档完成：{len(old)} 品种 / {sum(len(v) for v in old.values())} 条")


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
    news_by_code = {}
    stats = []

    def fetch_product(p):
        """单品种多源抓取（线程池并发），返回 (code, 观点, 新闻, 日志)。"""
        code = p["code"]
        lines = []
        code_views = []
        code_news = []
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
        # --- 源 2：曲合网品种频道（新闻列表 → 详情页「机构观点」段落才入库） ---
        if args.source in ("quhe", "all") and code in QUHE_SLUG:
            channel = QUHE_CHANNEL.format(QUHE_SLUG[code])
            html, err = fetch_html(channel)
            if err or not html:
                lines.append(f"{code} 曲合网 失败/无频道: {err}")
            else:
                arts = [a for a in extract_quhe_articles(html) if within_age(a, today)][:QUHE_DETAIL_N]
                parsed = []
                if arts:
                    with concurrent.futures.ThreadPoolExecutor(max_workers=QUHE_DETAIL_N) as dex:
                        parsed = list(dex.map(
                            lambda a: parse_quhe_detail(a["url"], code, p["name"], a), arts))
                for views, news in parsed:
                    code_views.extend(views)
                    code_news.extend(news)
                # 全站快讯/交易所通知不属于任何单一品种，直接丢弃
                code_news = [n for n in code_news if not is_global_news(n.get("title", ""))]
                lines.append(f"{code} 曲合网 观点{len(code_views)}条 / 新闻{len(code_news)}条")
        return code, dedupe(code_views), dedupe_news(code_news), lines

    # 品种级并发：把 41 品种的频道请求从串行压到 FETCH_WORKERS 并发
    with concurrent.futures.ThreadPoolExecutor(max_workers=FETCH_WORKERS) as ex:
        results = list(ex.map(fetch_product, products))
    for (code, fresh, news, lines), p in zip(results, products):
        for ln in lines:
            log(ln)
        parts[part_for(p)][code] = fresh
        if args.source in ("quhe", "all"):
            news_by_code.setdefault(code, []).extend(news)
        stats.append((code, len(fresh), ""))

    ok = sum(1 for _, n, _ in stats if n > 0)
    total = sum(n for _, n, _ in stats)
    log(f"抓取完成：{ok}/{len(stats)} 品种有机构观点，共 {total} 条")

    if not args.dry_run and args.source in ("quhe", "all"):
        write_news(news_by_code, today)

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
            kept = [v for v in old.get(code, []) if not in_src_family(v, src_tags)]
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
            kept = [v for v in patch.get(code, []) if not in_src_family(v, src_tags)]
            patch[code] = dedupe(kept + new_views)
        # 记录本次实际覆盖的来源族群：某品种本次抓到 0 条时也要清掉该族群旧观点。
        patch["__families__"] = sorted(src_tags)
        json.dump(patch, open(patch_path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
        log(f"合并补丁完成：{len(patch) - 1} 品种 / "
            f"{sum(len(v) for k, v in patch.items() if not k.startswith('__'))} 条 "
            f"（以入库补丁为基准，仅替换 {sorted(src_tags)} 族群）")

    return 0


if __name__ == "__main__":
    sys.exit(main())
