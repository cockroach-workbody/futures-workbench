#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WorkBuddy SessionStart 钩子：运行 WorkBuddy 后自动抓取机构观点（全网 WebSearch + qhkch 直抓，来源不缩水）。

机制：只要运行 WorkBuddy、打开任意会话（不限项目、不限工作目录、含 resume/clear/compact）
即触发一次。脚本检查"今天是否真正完成全网抓取"，判据是【三件事同时满足】：
  1) collect/_websearch_opinions.json 的 mtime 是今天（6 板块合并已执行）；
  2) 6 个 collect/_websearch_partial_<板块>.json 中至少 5 个 mtime 是今天（真正跑过 WebSearch）；
  3) collect/opinions_RB.json / opinions_CU.json 的 mtime 是今天（观点已合并进库）。
- 今天已抓：静默输出 continue=true，不打扰会话。
- 今天未抓：向会话注入一条完整指令，由当前代理执行与旧 08:30 定时任务等价的全流程：
  WebSearch 按 6 板块分批检索 41 品种观点 -> _merge_websearch.py 合并 ->
  cloud_cron.py opinion（qhkch 直抓 + 安全合并各来源补丁 + build_all + build_web）-> 发布到 WorkBuddy 链接
  -> 同步完整观点库（websearch + 41 个 opinions_*.json）到 GitHub（保持 Pages 离线版与在线版数量一致）
  -> IMA 归档。
  代理执行成功后 opinions_RB.json 的 mtime 会更新为今天，下次会话即自动跳过。

触发条件的变更（2026-12-02，用户要求）：
- 旧：settings.json matcher="startup" 且脚本强制 cwd 必须是本项目目录——必须"进入设计界面
  本项目的对话"才会触发，导致 11-25 之后 8 天未抓、在线版快照停在 11-19。
- 新：matcher="*"（覆盖 startup/resume/clear/compact）+ 脚本不再校验 cwd，
  只要运行 WorkBuddy、打开任意会话即判断；指令内写死工作区绝对路径，代理会自动切到本项目执行。

判据修复（2026-12-04，用户追问"WebSearch 为何停摆"）：
- 旧判据仅看 opinions_RB/CU 的 mtime，但 cloud_cron.py opinion 每天只合并【旧补丁】+ qhkch
  直抓也会刷新这两个文件，导致 11-24~12-03 全网补丁停在 579 条/11-24 却天天被判"已抓"，
  WebSearch 全网抓取静默停摆 10 天。
- 新判据要求分片(≥5/6) + 合并补丁 + 观点库三者 mtime 均为今天，缺任一即注入补跑指令；
  单独跑 cloud_cron.py opinion 不再能骗过钩子。

防重复触发：WebSearch 全流程耗时较长（约 10-20 分钟），期间若用户新开会话，
opinions mtime 尚未更新，会重复注入。故额外用系统临时目录里的 stamp 记录"今天已注入"，
90 分钟内不重复注入；超过 90 分钟视为上次失败/中断，允许重新注入补跑。

注意：
- 发布必须由代理调用发布工具完成，脚本本身不发布（无 CLI 发布通道）。
"""
import hashlib
import json
import os
import sys
import tempfile
import time

PROJECT_DIR = r"E:\workbuddy\2026-10-28-11-22-26"
# 观点库落地标记（RB 主，CU 兜底）——必须配合全网分片与合并补丁才算完成
SENTINELS = [
    os.path.join(PROJECT_DIR, "collect", "opinions_RB.json"),
    os.path.join(PROJECT_DIR, "collect", "opinions_CU.json"),
]
# 真正跑过 WebSearch 的标记：6 个板块分片至少 5 个今天写入（留 1 个板块容错）
PARTS = [
    os.path.join(PROJECT_DIR, "collect", f"_websearch_partial_{k}.json")
    for k in ("black", "agria", "agrib", "chem", "metal", "gfex")
]
MIN_PARTS_FRESH = 5
# 6 板块合并产物：由 collect/_merge_websearch.py 写，cloud_cron.py opinion 只读不写
PATCH = os.path.join(PROJECT_DIR, "collect", "_websearch_opinions.json")
# "当天已注入"锁：放系统临时目录，按项目路径哈希命名，不污染项目 git 工作区
STAMP = os.path.join(
    tempfile.gettempdir(),
    "wb_opinion_hook_" + hashlib.md5(PROJECT_DIR.encode("utf-8")).hexdigest()[:10] + ".json",
)
STAMP_TTL_SEC = 90 * 60  # 90 分钟内不重复注入；超时视为失败允许补跑

INSTRUCTION = (
    "【开机自动任务·机构观点全网抓取】检测到今天尚未完成 WebSearch 全网抓取，"
    "请自动执行以下完整流程，完成后简要汇报结果（无需等待用户确认）：\n"
    "★ 必须按 1→2→3→4→5 顺序完整执行。禁止跳过第 1、2 步直接跑第 3 步："
    "cloud_cron.py opinion 只合并已有补丁，跳过前两步不会抓取任何新观点，"
    "且会被开机钩子判定为未完成而在下次会话重复注入。\n"
    "1) 在工作区 E:/workbuddy/2026-10-28-11-22-26，用 WebSearch 按以下 6 个板块【分批】检索 41 品种"
    "最新机构研报与多空观点，【每批单独写入对应板块的部分文件】（不要一次把全部 41 品种写进一个文件，"
    "避免单次输出过长被截断）：\n"
    "   - black（黑色/建材）：FG HC I J JM RB SA\n"
    "   - agria（农产品A）：A C CF M P SR Y\n"
    "   - agrib（农产品B）：AP CJ JD LH OI RM\n"
    "   - chem（能源化工）：BU L MA PP RU TA UR V\n"
    "   - metal（金属）：AG AL AU CU NI PB SN ZN\n"
    "   - gfex（广期所）：LC PD PS PT SI\n"
    "   每批写入 collect/_websearch_partial_<板块>.json，格式：\n"
    "   {\"CODE\":[{\"institution\":机构名,\"date\":\"YYYY-MM-DD\","
    "\"stance\":\"看多/看空/震荡 或 bullish/bearish/neutral\",\"title\":标题,"
    "\"summary\":摘要,\"url\":来源链接,\"source\":来源名},...],...}\n"
    "   ★ 每品种至少 10-15 条观点，尽量覆盖 5 家以上不同机构，优先近 30 天有明确立场者；"
    "未检索到的品种不要写；不要编造或重复同一条。\n"
    "   ★ 搜索源清单（按优先级，尽量覆盖；99期货99qh.com品种频道已下线，不要再检索）："
    "交易可查(qhkch.com)、新浪财经(stock.finance.sina.com.cn 研报/finance.sina.com.cn 期货日报)、"
    "同花顺财经(m.10jqka.com.cn 交易参考/交易早参)、东方财富、金十数据、文华财经、"
    "曲合网(quheqihuo.com)、慧博投研资讯(hibor.com.cn)、迈博汇金(microbell.cn)、"
    "中国金融信息网(cnfin.com 机构看金市)、腾讯新闻、叩富问财、发现报告、"
    "期货公司官方研报（中信/国泰君安/五矿/光大/长江/南华/广州/上海中期/华泰/瑞达/国投/银河等）；"
    "每条观点的 source 字段按实际网站名填写（如「新浪财经」「同花顺财经」「曲合网」"
    "「慧博投研资讯」「迈博汇金」「交易可查」「东方财富期货资讯」），"
    "便于族群合并；同一网站同一品种可多条，但不要跨网站重复同一篇。\n"
    "2) 6 个板块全部写完后，运行 python collect/_merge_websearch.py "
    "合并为 collect/_websearch_opinions.json。\n"
    "3) 运行 python cloud_cron.py opinion（qhkch 直抓 + 按来源安全合并 WebSearch/金十/东方财富补丁"
    " + build_all + build_web，约 1 分钟）。\n"
    "4) 确认 web/ 重建成功后，调用 workbuddy_sites_deploy 工具把 "
    "E:/workbuddy/2026-10-28-11-22-26/web 发布到已上线应用 "
    "（appId wbapp_45EKXpSZ4nC4gVsPZbfE2U，domainPrefix futures-workbench，"
    "startCmd 'python app/main.py'，port 8011，action deploy，userAskedToPublish true），"
    "复用同一应用、分享链接不变，切勿新建应用。\n"
    "5) 【关键·保持两个通道观点完全一致】运行 python collect/sync_websearch_to_github.py，"
    "把本次抓取后的完整观点库安全同步推送到 GitHub——含 collect/_websearch_opinions.json "
    "和全部 41 个 collect/opinions_*.json（观点库已解禁入库，共约 1.6 万条观点）。"
    "脚本自动逐个比对内容、stash 本地数据改动、rebase、只提交变化文件、推送后恢复工作区；"
    "内容无变化时自动跳过。这样 GitHub Pages 离线版下次构建会用同一份观点库，"
    "抓取口径、来源、条数与 WorkBuddy 在线版一致。此步失败会导致两边数量不一致，必须汇报。\n"
    "6) 将本次运行结果写入 IMA 个人知识库「微信用户的知识库」"
    "(knowledge_base_id=ima_kb_b8Cbi5UB)：标题「期货工作台云端运行报告-机构观点-YYYY-MM-DD」，"
    "正文含执行日期、WebSearch 覆盖品种数（读 collect/_websearch_opinions.json 顶层 key 数）、"
    "cloud_cron 返回码、合并是否成功、部署是否成功、GitHub 同步是否成功、"
    "线上 7 日净情绪最新观点日期与结论。"
    "（若 IMA 知识库当前不可用，跳过此步，不影响抓取与发布。）\n"
    "7) 完成后自检：确认 collect/_websearch_partial_*.json（至少 5 个）、"
    "collect/_websearch_opinions.json、collect/opinions_RB.json 的修改时间均为今天；"
    "若任一不是今天，说明上述步骤未真正落地，请补齐后再结束。\n"
    "8) 若 WebSearch、抓取或部署失败，保留上一次好数据，不要清空；简要说明失败原因即可。"
)


def today_str():
    return time.strftime("%Y-%m-%d", time.localtime())


def is_fresh(path, today):
    try:
        mtime_day = time.strftime("%Y-%m-%d", time.localtime(os.path.getmtime(path)))
        return mtime_day == today
    except OSError:
        return False


def websearch_done_today(today):
    """真正完成全网抓取才返回 True：分片(≥5/6) + 合并补丁 + 观点库 三者 mtime 均为今天。

    单独跑 cloud_cron.py opinion 只会刷新观点库，不会刷新分片与补丁，故无法再骗过本判据。
    """
    if not is_fresh(PATCH, today):
        return False
    if sum(1 for p in PARTS if is_fresh(p, today)) < MIN_PARTS_FRESH:
        return False
    return any(is_fresh(p, today) for p in SENTINELS)


def injected_recently(today):
    """当天已注入且未超时 -> True（避免长检索期间开新会话重复触发）。"""
    try:
        d = json.load(open(STAMP, encoding="utf-8"))
        if d.get("date") == today and (time.time() - d.get("ts", 0)) < STAMP_TTL_SEC:
            return True
    except Exception:
        pass
    return False


def mark_injected(today):
    try:
        with open(STAMP, "w", encoding="utf-8") as f:
            json.dump({"date": today, "ts": time.time()}, f)
    except Exception:
        pass


def main():
    # 读取钩子 stdin（仅用于识别来源，读不到也容错继续）。
    # 2026-12-02：不再按 cwd 过滤——用户要求「运行 WorkBuddy 即触发」，
    # 任意项目/任意工作目录打开的会话都要判断今天是否已抓观点。
    # 注入的指令内写死工作区绝对路径，代理会自动切到本项目执行，故与会话 cwd 无关。
    try:
        raw = sys.stdin.read()
        if raw.strip():
            json.loads(raw)
    except Exception:
        pass

    today = today_str()
    # 全网分片 + 合并补丁 + 观点库 三者均为今天 -> 真正抓完了，静默
    if websearch_done_today(today):
        print(json.dumps({"continue": True}, ensure_ascii=False))
        return 0
    # 今天已注入且未超时 -> 全流程进行中，静默，避免重复触发
    if injected_recently(today):
        print(json.dumps({"continue": True}, ensure_ascii=False))
        return 0

    # 今天未抓且未在检索中：写入注入锁并注入完整指令
    mark_injected(today)
    print(json.dumps({
        "continue": True,
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": INSTRUCTION,
        },
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
