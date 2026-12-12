#!/usr/bin/env python3
"""Check a Ticket file before it is closed. Read-only; exit 1 when something is missing.

Usage: ticket_check.py <ticket.md> [--repo <target repo> --branch <target branch>]

Checks what roles/conductor.md C2.2, C2.8, C5.5 and C6 ask for. With --repo and --branch,
every commit SHA cited in the ticket that exists in the repo must be on the branch.
The ticket format itself belongs to the rules/tasks.md of the repo holding the ticket:
the target repo's progress/ for engineering tickets, or the memory repo for legacy ones.
"""
import re
import subprocess
import sys
from pathlib import Path

PENDING = re.compile(r"待用户审核|待审核|待审|待用户决定|待用户确认")
PENDING_HEADING = re.compile(r"^#+\s+.*(?:待用户审核|待审核|待审|待用户决定|待用户确认)")
PENDING_CLOSED = re.compile(r"已关闭|转记父票|见父票|放弃.*验收|已完成|已审核|打回.*已修")
LIST_ITEM = re.compile(r"^(?:[-*]|\d+\.)\s+")


def requirements(lines):
    start = next((i for i, l in enumerate(lines) if re.match(r"#+ 需求", l)), None)
    if start is None:
        return ["没有需求段"]
    body = []
    for line in lines[start + 1:]:
        if line.startswith("#"):
            break
        body.append(line)
    filled = [l for l in body if l.strip()]
    if not filled:
        return ["需求段是空的"]
    if re.match(r"^(?:[-*]\s+)?无\b", filled[0].strip()):
        return []
    has_list = any(LIST_ITEM.match(l.strip()) for l in body)
    items = []
    for line in body:
        s = line.strip()
        if not s:
            if items and not items[-1].endswith("\n"):
                items[-1] += "\n"
            continue
        if has_list:
            if LIST_ITEM.match(s):
                items.append(s)
            elif items:
                items[-1] += "\n" + s
        else:
            if items and not items[-1].endswith("\n"):
                items[-1] += "\n" + s
            else:
                items.append(s)
    items = [i.strip() for i in items if i.strip()]
    if not items:
        return ["需求段是空的"]
    return [f"需求没有对应的用例：{i.splitlines()[0][:80]}" for i in items
            if not re.search(r"`[^`]+`", i)]


def main():
    args = sys.argv[1:]
    if not args or args[0].startswith("-"):
        sys.exit(__doc__)
    opts = dict(zip(args[1::2], args[2::2]))
    lines = Path(args[0]).read_text().splitlines()
    text, out = "\n".join(lines), []

    if not any(re.match(r"#+ .*(验收|完成定义)", l) for l in lines):
        out.append("没有验收或完成定义段")
    out += requirements(lines)

    in_pending_section = False
    seen_h2 = False
    for n, l in enumerate(lines, 1):
        if l.startswith("## "):
            seen_h2 = True
            in_pending_section = bool(PENDING_HEADING.match(l))
        elif l.startswith("#"):
            if PENDING_HEADING.match(l):
                in_pending_section = True
            elif l.startswith("# ") or l.startswith("## "):
                in_pending_section = False
        if re.match(r"\s*- \[ \]", l):
            if not in_pending_section and not PENDING.search(l):
                out.append(f"未勾选：{l.strip()[:80]}")
        elif seen_h2 and not in_pending_section and PENDING.search(l) and not re.match(r"\s*- \[[ x]\]", l) and not l.startswith("#") and not PENDING_CLOSED.search(l):
            out.append(f"待用户处理的项不是清单（第 {n} 行）：{l.strip()[:60]}")

    shas = sorted(set(re.findall(r"(?<![0-9a-f])[0-9a-f]{7,40}(?![0-9a-f])", text)))
    repo, branch = opts.get("--repo"), opts.get("--branch")
    if repo and branch:
        git = lambda *c: subprocess.run(("git", "-C", repo) + c, capture_output=True).returncode == 0
        known = [s for s in shas if git("cat-file", "-e", f"{s}^{{commit}}")]
        if not known:
            out.append("票里没有目标仓库里存在的 commit SHA")
        out += [f"commit 不在 {branch} 上：{s}" for s in known
                if not git("merge-base", "--is-ancestor", s, branch)]
    elif not shas:
        out.append("票里没有 commit SHA")

    print("\n".join(out) or "ok")
    sys.exit(1 if out else 0)


if __name__ == "__main__":
    main()
