#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WorkBuddy SessionStart 钩子：运行 WorkBuddy 后自动抓取机构观点（全网 WebSearch + qhkch 直抓，来源不缩水）。

机制：只要运行 WorkBuddy、打开任意会话（不限项目、不限工作目录、含 resume/clear/compact）
即触发一次。脚本检查"今天是否已抓过观点"（以 collect/opinions_RB.json / opinions_CU.json 的 mtime 日期为准）。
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
# 用多个品种的观点文件任一为今天即视为"今天已抓"，主判据 RB，兜底 CU
SENTINELS = [
    os.path.join(PROJECT_DIR, "collect", "opinions_RB.json"),
    os.path.join(PROJECT_DIR, "collect", "opinions_CU.json"),
]
# "当天已注入"锁：放系统临时目录，按项目路径哈希命名，不污染项目 git 工作区
STAMP = os.path.join(
    tempfile.gettempdir(),
    "wb_opinion_hook_" + hashlib.md5(PROJECT_DIR.encode("utf-8")).hexdigest()[:10] + ".json",
)
STAMP_TTL_SEC = 90 * 60  # 90 分钟内不重复注入；超时视为失败允许补跑

INSTRUCTION = (
    "【开机自动任务·机构观点全网抓取】检测到今天尚未抓取机构观点，请自动执行以下完整流程，"
    "完成后简要汇报结果（无需等待用户确认）：\n"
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
    "7) 若 WebSearch、抓取或部署失败，保留上一次好数据，不要清空；简要说明失败原因即可。"
)


def today_str():
    return time.strftime("%Y-%m-%d", time.localtime())


def is_fresh(path, today):
    try:
        mtime_day = time.strftime("%Y-%m-%d", time.localtime(os.path.getmtime(path)))
        return mtime_day == today
    except OSError:
        return False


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
    # 观点 mtime 已是今天 -> 抓完了，静默
    if any(is_fresh(p, today) for p in SENTINELS):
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
