#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把本机 WebSearch 全网观点(_websearch_opinions.json)安全同步到 GitHub，
让 GitHub Pages 离线版与 WorkBuddy 在线版使用同一份观点数据、数量一致。

背景：CI 是干净检出，opinions_*.json 不入库，CI 只能用入库的 _websearch_opinions.json。
若本机开机钩子重新 WebSearch 检索后不推回 GitHub，两边观点条数就会不一致。

工作区通常有大量未提交的数据文件（CI 回写 / 本机采集），直接 commit 会误带它们，
且 push 前需 rebase 远端。本脚本封装：
  fetch -> 内容无变化则跳过 -> stash 工作区 -> rebase -> 提交 websearch -> push -> 恢复工作区

安全保证：
- 只提交 _websearch_opinions.json 这一个文件，绝不带其它数据改动。
- 任何失败都保留 stash 供人工恢复，绝不丢数据；失败不影响观点发布主流程。
- 幂等：内容相对远端无变化时直接跳过，不产生空提交。

用法：python collect/sync_websearch_to_github.py
"""
import os
import subprocess
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REL = "collect/_websearch_opinions.json"
STASH_MSG = "auto-stash-websearch-sync"


def run(args, check=True, capture=True):
    r = subprocess.run(args, cwd=BASE, capture_output=capture, text=True,
                       encoding="utf-8", errors="replace")
    if check and r.returncode != 0:
        raise RuntimeError(f"命令失败 {' '.join(args)}: {(r.stdout or '')+(r.stderr or '')}")
    return r


def blob_hash(text):
    import hashlib
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def main():
    # 1) 取远端最新
    run(["git", "fetch", "origin", "main"], check=False)

    # 2) 本地文件内容
    local = open(os.path.join(BASE, REL), encoding="utf-8").read()
    remote_r = run(["git", "show", f"origin/main:{REL}"], check=False)
    remote = remote_r.stdout if remote_r.returncode == 0 else ""
    if blob_hash(local) == blob_hash(remote):
        print("[跳过] websearch 与远端一致，无需同步")
        return 0

    # 3) 判断工作区是否干净（决定要不要 stash）
    st_r = run(["git", "status", "--porcelain"], check=False)
    dirty = bool((st_r.stdout or "").strip())
    stashed = False
    if dirty:
        run(["git", "stash", "push", "-u", "-m", STASH_MSG])
        stashed = True
        print("[信息] 已暂存工作区本地数据改动")

    try:
        # 4) rebase 到远端最新
        rb = run(["git", "rebase", "origin/main"], check=False)
        if rb.returncode != 0:
            run(["git", "rebase", "--abort"], check=False)
            raise RuntimeError("rebase 失败，已回滚；请人工处理")

        # 5) 从 stash 取回 websearch 579 条版本（若 stash 了；否则工作区本就是新版本）
        if stashed:
            chk = run(["git", "checkout", f"stash@{{0}}", "--", REL], check=False)
            if chk.returncode != 0:
                raise RuntimeError("从 stash 取回 websearch 失败")

        # 6) 只提交 websearch 一个文件
        run(["git", "add", REL])
        cm = run(["git", "commit", "-m",
                  "data: 同步WorkBuddy全网WebSearch观点到GitHub（统一离线版/在线版数量）"],
                 check=False)
        if cm.returncode != 0 and "nothing to commit" not in (cm.stdout or ""):
            raise RuntimeError(f"提交失败: {(cm.stdout or '')+(cm.stderr or '')}")

        # 7) 推送
        ps = run(["git", "push", "origin", "main"], check=False)
        if ps.returncode != 0:
            ps2 = run(["git", "pull", "--rebase", "origin", "main"], check=False)
            if ps2.returncode == 0:
                ps = run(["git", "push", "origin", "main"], check=False)
            if ps.returncode != 0:
                raise RuntimeError("推送失败（含重试）")
        print("[OK] websearch 已同步到 GitHub")
    except Exception as e:
        print(f"[失败] {e}")
        print(f"[重要] 工作区已暂存于 stash（{STASH_MSG}），请用 git stash list 查看并人工恢复；观点发布不受影响。")
        return 2
    finally:
        # 8) 恢复工作区（无论成功失败都要恢复；失败时上面已提示 stash 保留）
        if stashed:
            pop = run(["git", "stash", "pop"], check=False)
            if pop.returncode != 0:
                # 冲突：全部采用本地 stash 版本，还原任务前工作区
                uc = run(["git", "diff", "--name-only", "--diff-filter=U"], check=False)
                for f in (uc.stdout or "").splitlines():
                    f = f.strip()
                    if not f:
                        continue
                    run(["git", "checkout", "--theirs", "--", f], check=False)
                    run(["git", "add", "--", f], check=False)
                run(["git", "reset", "--quiet"], check=False)  # 取消暂存，回到未暂存状态
                print("[信息] stash 恢复有冲突，已按本地版本还原工作区")
            else:
                print("[信息] 工作区本地数据已恢复")

    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print(f"[异常] {e}")
        sys.exit(1)
