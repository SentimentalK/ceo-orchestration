#!/usr/bin/env python3
"""Collect read-only audit data for ceo-orchestration runs.

Joins Orca's orchestration.db with each agent's local transcripts by Dispatch ID
and prints one JSON document. Missing data stays null; nothing is written.

Usage: python3 audit/audit.py --since <commit|ISO time> [--until <commit|ISO time>]
"""

import argparse
import json
import re
import sqlite3
import statistics
import subprocess
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

HOME = Path.home()
REPO = Path(__file__).resolve().parent.parent
ORCA_DB = HOME / ".config/orca/orchestration.db"
CLAUDE_DIR = HOME / ".claude/projects"
OMP_DIR = HOME / ".omp/agent/sessions"
CURSOR_DIR = HOME / ".cursor/chats"
ID_RE = re.compile(rb"ctx_[0-9a-f]{12}")
RULES_VER_RE = re.compile(r"\brules=(v\d+\.\d+(?:\.\d+)?)\b")
HEARTBEAT_MIN_GAP = 30  # roles/master.md R12.1
LAUNCH_SLACK_S = 600
REMOTE_TERMINAL_STATUSES = ("completed", "failed", "stopped", "abandoned", "cancelled")
REVIEW_DISPATCH_RE = re.compile(r"review|复核|评审", re.I)
MERGE_MESSAGE_RE = re.compile(r"\bmerg(?:e|ed|ing)\b[^\n]{0,120}\b(?:main|master)\b", re.I)


def is_worker_reported_failure(last_failure):
    if not last_failure:
        return False
    try:
        obj = json.loads(last_failure)
        return obj.get("provenance") == "worker_report" and obj.get("outcome") == "failed"
    except (ValueError, AttributeError):
        return '"provenance":"worker_report"' in last_failure and '"outcome":"failed"' in last_failure


def to_epoch(ref):
    """Commit-ish (in this repo) or ISO time -> epoch seconds (naive time = UTC)."""
    out = subprocess.run(["git", "-C", str(REPO), "show", "-s", "--format=%ct", ref, "--"],
                         capture_output=True, text=True)
    if out.returncode == 0 and out.stdout.strip():
        return float(out.stdout.strip())
    try:
        dt = datetime.fromisoformat(ref.replace("Z", "+00:00"))
    except ValueError:
        raise SystemExit(f"not a commit or ISO time: {ref}")
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()


def db_epoch(value):
    """Orca stores 'YYYY-MM-DD HH:MM:SS' (UTC) or ISO with Z."""
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00").replace(" ", "T")).replace(
        tzinfo=timezone.utc).timestamp()


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds") if epoch else None


def epoch_of(value):
    return db_epoch(value) if isinstance(value, str) and value else None


def dispatch_worktree_path(worktree_id, opts):
    if isinstance(worktree_id, str) and "::" in worktree_id:
        path = worktree_id.split("::", 1)[1]
        return path or None
    value = (opts or {}).get("worktree") if isinstance(opts, dict) else None
    if isinstance(value, str) and value.startswith("path:"):
        return value[len("path:"):] or None
    return None


def load_orca(db_path, since, until):
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    dispatches = []
    for row in db.execute("""
        select c.*, t.task_title, t.display_name, t.status as task_status, t.spec as task_spec,
               t.parent_id as task_parent_id, w.start_options, w.worktree_id
        from dispatch_contexts c
        left join tasks t on t.id = c.task_id
        left join worker_dispatches w on w.dispatch_id = c.id"""):
        start = db_epoch(row["dispatched_at"] or row["created_at"])
        if start is None or start < since or start >= until:
            continue
        opts = json.loads(row["start_options"] or "{}")
        launch = opts.get("launch") or {}
        req, eff = launch.get("requested") or {}, launch.get("effective") or {}
        dispatches.append({
            "dispatch_id": row["id"],
            "run_id": row["run_id"],
            "task_id": row["task_id"],
            "title": row["display_name"] or row["task_title"],
            "depth": row["depth"],
            "role": {1: "master", 2: "worker"}.get(row["depth"], "violation"),
            "creator_dispatch_id": row["creator_dispatch_id"],
            "agent": eff.get("agent") or req.get("agent") or opts.get("agent"),
            "model_requested": req.get("model"),
            "model_effective": eff.get("model"),
            "effort": eff.get("effort") or req.get("effort"),
            "status": row["status"],
            "failure_count": row["failure_count"],
            "last_failure": row["last_failure"],
            "termination_reason": row["termination_reason"],
            "retry_of": row["retry_of_dispatch_id"],
            "dispatched_at": iso(start),
            "completed_at": row["completed_at"],
            "duration_min": round((db_epoch(row["completed_at"]) - start) / 60, 1)
            if row["completed_at"] else None,
            "assignee_handle": row["assignee_handle"],
            "worktree_path": dispatch_worktree_path(row["worktree_id"], opts),
            "task_spec": row["task_spec"],
            "origin_ref": row["origin_ref"],
            "task_parent_id": row["task_parent_id"],
            "start_options": opts,
            "source": "local",
        })
    try:
        remote_rows = db.execute("""
            select r.*, t.task_title, t.display_name, t.spec as task_spec,
                   t.parent_id as task_parent_id
            from remote_dispatches r
            left join tasks t on t.id = r.task_id""").fetchall()
    except sqlite3.OperationalError:
        remote_rows = []
    try:
        remote_depths = {r["dispatch_id"]: r["depth"] for r in db.execute(
            "select dispatch_id, depth from remote_dispatch_attachments")}
    except sqlite3.OperationalError:
        remote_depths = {}
    local_ids = {d["dispatch_id"] for d in dispatches}
    for row in remote_rows:
        dispatch_id = row["dispatch_id"]
        start = db_epoch(row["created_at"])
        if start is None or start < since or start >= until or dispatch_id in local_ids:
            continue
        status = row["status"]
        completed = db_epoch(row["updated_at"]) if status in REMOTE_TERMINAL_STATUSES else None
        depth = remote_depths.get(dispatch_id, 1)
        dispatches.append({
            "dispatch_id": dispatch_id,
            "run_id": row["run_id"],
            "task_id": row["task_id"],
            "title": row["display_name"] or row["task_title"],
            "depth": depth,
            "role": {1: "master", 2: "worker"}.get(depth, "violation"),
            "creator_dispatch_id": None,
            "agent": row["agent"],
            "model_requested": None,
            "model_effective": None,
            "effort": None,
            "status": status,
            "failure_count": 0,
            "last_failure": row["last_failure"],
            "termination_reason": None,
            "retry_of": None,
            "dispatched_at": iso(start),
            "completed_at": row["updated_at"] if completed else None,
            "duration_min": round((completed - start) / 60, 1) if completed else None,
            "assignee_handle": None,
            "worktree_path": dispatch_worktree_path(row["worktree_id"], {}),
            "task_spec": row["task_spec"],
            "origin_ref": None,
            "task_parent_id": row["task_parent_id"],
            "start_options": {},
            "source": "remote",
        })
    by_id = {d["dispatch_id"]: d for d in dispatches}
    run_ids = {d["run_id"] for d in dispatches}

    runs = [dict(r) for r in db.execute(
        "select id, objective, coordinator_handle, created_at from runs") if r["id"] in run_ids]
    run_ver = {}
    for r in runs:
        m = RULES_VER_RE.search(r.get("objective") or "")
        r["rules_version"] = m.group(1) if m else None
        run_ver[r["id"]] = r["rules_version"]
    for d in dispatches:
        d["rules_version"] = run_ver.get(d["run_id"])
        d["worker_reported_failure"] = (
            d["status"] == "failed" and is_worker_reported_failure(d["last_failure"])
        )

    beats, questions = defaultdict(list), Counter()
    msg_types, messages = Counter(), []
    by_handle = {(d["run_id"], d["assignee_handle"]): d for d in dispatches if d["assignee_handle"]}
    by_handle_any = {d["assignee_handle"]: d for d in dispatches if d["assignee_handle"]}
    for m in db.execute("select id, run_id, from_handle, to_handle, type, subject, body, created_at "
                        "from messages"):
        t = db_epoch(m["created_at"])
        if m["run_id"] not in run_ids or t is None or t < since or t >= until:
            continue
        msg_types[m["type"]] += 1
        messages.append({"id": m["id"], "run_id": m["run_id"], "from_handle": m["from_handle"],
                         "type": m["type"], "subject": m["subject"], "body": m["body"],
                         "created_at": t})
        sender = by_handle.get((m["run_id"], m["from_handle"])) or by_handle_any.get(m["from_handle"])
        if sender and m["type"] == "heartbeat":
            beats[sender["dispatch_id"]].append(t)
        if sender and m["type"] == "question":
            questions[sender["dispatch_id"]] += 1
    for d in dispatches:
        ts = sorted(beats[d["dispatch_id"]])
        gaps = [(b - a) / 60 for a, b in zip(ts, ts[1:])]
        d["heartbeats"] = len(ts)
        d["median_heartbeat_gap_min"] = round(statistics.median(gaps), 1) if gaps else None
        d["questions"] = questions[d["dispatch_id"]]

    # A Master that creates its own Run may restart depth at 1 there; place those below their coordinator.
    handle_owner = {d["assignee_handle"]: d for d in dispatches if d["assignee_handle"]}
    coordinators = {r["id"]: r["coordinator_handle"] for r in db.execute(
        "select id, coordinator_handle from runs")}
    for d in dispatches:
        parent = handle_owner.get(coordinators.get(d["run_id"]))
        if parent and parent is not d and d["depth"] <= parent["depth"]:
            d["depth"] = parent["depth"] + 1
            d["creator_dispatch_id"] = d["creator_dispatch_id"] or parent["dispatch_id"]
            d["parent_run_id"] = parent["run_id"]
            d["rules_version"] = d["rules_version"] or parent["rules_version"]
            d["role"] = {1: "master", 2: "worker"}.get(d["depth"], "violation")

    unreleased = [dict(r) for r in db.execute(
        "select owner_dispatch_id, terminal_handle, release_state, ownership_state, retained_reason "
        "from worker_terminal_resources where release_state != 'released'")
        if r["owner_dispatch_id"] in by_id]
    return dispatches, runs, msg_types, unreleased, messages


def scan(paths, since, wanted):
    """Map each wanted ID to files containing it; note IDs in the first user turn (the owner)."""
    hits, owners = defaultdict(list), {}
    for p in paths:
        try:
            if p.stat().st_mtime < since:
                continue
            data = p.read_bytes()
        except OSError:
            continue
        found = set(ID_RE.findall(data)) & wanted
        for i in found:
            hits[i].append(p)
        if found and p.suffix == ".jsonl":
            first = first_user_turn(data)
            for i in set(ID_RE.findall(first)) & found:
                owners[i] = p
    return hits, owners


def first_user_turn(data):
    for line in data.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("type") == "user" or (row.get("message") or {}).get("role") == "user":
            return line
    return b""


def first_mention(path, needle):
    for line in path.read_text(errors="ignore").splitlines():
        if needle in line:
            try:
                return db_epoch(json.loads(line).get("timestamp"))
            except ValueError:
                return None
    return None


def claude_usage(path):
    usage, models = {}, Counter()
    for line in path.read_text(errors="ignore").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        msg = row.get("message") or {}
        if row.get("type") != "assistant" or "usage" not in msg:
            continue
        u = msg["usage"]
        usage[msg.get("id") or row.get("uuid")] = (
            u.get("input_tokens", 0), u.get("output_tokens", 0),
            u.get("cache_read_input_tokens", 0), u.get("cache_creation_input_tokens", 0))
        if msg.get("model") != "<synthetic>":
            models[msg.get("model")] += 1
    tot = [sum(x) for x in zip(*usage.values())] or [0, 0, 0, 0]
    return {"input": tot[0], "output": tot[1], "cache_read": tot[2], "cache_write": tot[3],
            "cost_usd": None}, [m for m, _ in models.most_common() if m]


def omp_usage(path):
    tot, cost, models = Counter(), 0.0, Counter()
    for line in path.read_text(errors="ignore").splitlines():
        try:
            msg = json.loads(line).get("message") or {}
        except ValueError:
            continue
        u = msg.get("usage")
        if msg.get("role") != "assistant" or not u:
            continue
        tot.update(input=u.get("input", 0), output=u.get("output", 0),
                   cache_read=u.get("cacheRead", 0), cache_write=u.get("cacheWrite", 0))
        cost += (u.get("cost") or {}).get("total", 0)
        models[f'{msg.get("provider")}/{msg.get("model")}'] += 1
    return {**{k: tot[k] for k in ("input", "output", "cache_read", "cache_write")},
            "cost_usd": round(cost, 4)}, [m for m, _ in models.most_common()]


def attach_transcripts(dispatches, since):
    for d in dispatches:
        if d.get("source") == "remote":
            d["transcript"], d["is_followup"], d["tokens"], d["model_seen"] = None, False, None, []
    dispatches = [d for d in dispatches if d.get("source") != "remote"]
    wanted = {d["dispatch_id"].encode() for d in dispatches}
    claude = list(CLAUDE_DIR.glob("*/*.jsonl"))
    omp = list(OMP_DIR.glob("*/*.jsonl"))
    cursor = list(CURSOR_DIR.glob("*/*/store.db"))
    c_hits, c_own = scan(claude, since, wanted)
    o_hits, o_own = scan(omp, since, wanted)
    k_hits, _ = scan(cursor, since, wanted)

    owned = set()
    for d in dispatches:
        key = d["dispatch_id"].encode()
        path, reader = None, None
        if key in c_own:
            path, reader = c_own[key], claude_usage
        elif key in o_own:
            path, reader = o_own[key], omp_usage
        elif key in k_hits and len(k_hits[key]) == 1:
            path = k_hits[key][0]
        d["transcript"] = str(path) if path else None
        d["is_followup"] = (d["agent"] is None and not path)
        d["tokens"], d["model_seen"] = (reader(path) if reader else (None, []))
        if path:
            owned.add(path)

    # The Conductor is the unowned session that saw a Master's Dispatch ID at launch time
    # (worker-start output), Claude or omp; later mentions, e.g. an audit session, do not count.
    conductors = {}
    for m in (d for d in dispatches if d["role"] == "master"):
        launched = to_epoch(m["dispatched_at"])
        key = m["dispatch_id"].encode()
        for p, reader in [(p, claude_usage) for p in c_hits.get(key, [])] + \
                         [(p, omp_usage) for p in o_hits.get(key, [])]:
            if p in owned or p in conductors:
                continue
            seen = first_mention(p, m["dispatch_id"])
            if seen is None or abs(seen - launched) > LAUNCH_SLACK_S:
                continue
            tokens, models = reader(p)
            conductors[p] = {"run_id": m["run_id"], "transcript": str(p), "tokens": tokens,
                             "model_seen": models,
                             "note": "whole session; may include work outside this window"}
    conductors = list(conductors.values())
    return conductors


def summarize(dispatches, conductors, msg_types, unreleased, privacy_unverified=0):
    def add(acc, tokens):
        for k, v in (tokens or {}).items():
            if v is not None:
                acc[k] = round(acc.get(k, 0) + v, 4)

    by_role, by_model = defaultdict(dict), defaultdict(dict)
    by_version = defaultdict(lambda: Counter())
    for d in dispatches:
        add(by_role[d["role"]], d["tokens"])
        model = (d["model_seen"] or [d["model_effective"] or d["model_requested"]])[0]
        add(by_model[f'{d["agent"]} / {model}'], d["tokens"])
        ver = d.get("rules_version") or "untagged"
        by_version[ver]["dispatches"] += 1
        by_version[ver][d["role"]] += 1
        if d["status"] == "completed":
            by_version[ver]["completed"] += 1
        elif d["worker_reported_failure"]:
            by_version[ver]["worker_reported_failed"] += 1
        elif d["status"] == "failed":
            by_version[ver]["infra_failed"] += 1
    for c in conductors:
        add(by_role["conductor"], c["tokens"])
    worker_rep_fail = sum(1 for d in dispatches if d["worker_reported_failure"])
    infra_fail = sum(1 for d in dispatches if d["status"] == "failed" and not d["worker_reported_failure"])
    unrel_user = sum(1 for u in unreleased if u.get("retained_reason") == "user_requested")
    return {
        "dispatches": len(dispatches),
        "by_role": Counter(d["role"] for d in dispatches),
        "by_status": Counter(d["status"] for d in dispatches),
        "failed_breakdown": {
            "worker_reported_failed": worker_rep_fail,
            "infra_or_stopped_failed": infra_fail,
        },
        "by_rules_version": {k: dict(v) for k, v in by_version.items()},
        "by_agent_model": Counter(
            f'{d["agent"]} / {(d["model_seen"] or [d["model_effective"] or d["model_requested"]])[0]}'
            for d in dispatches),
        "retries": sum(1 for d in dispatches if d["retry_of"]),
        "messages": msg_types,
        "remote_dispatches": sum(1 for d in dispatches if d.get("source") == "remote"),
        "privacy_unverified": privacy_unverified,
        "tokens_by_role": by_role,
        "tokens_by_agent_model": by_model,
        "no_transcript": sum(1 for d in dispatches
                             if not d["transcript"] and d.get("source") != "remote"),
        "no_transcript_breakdown": {
            "primary": sum(1 for d in dispatches if not d["transcript"]
                           and not d.get("is_followup") and d.get("source") != "remote"),
            "followup": sum(1 for d in dispatches if not d["transcript"]
                            and d.get("is_followup") and d.get("source") != "remote"),
            "remote": sum(1 for d in dispatches if d.get("source") == "remote"),
        },
        "unreleased_terminals": len(unreleased),
        "unreleased_breakdown": {
            "user_requested": unrel_user,
            "other": len(unreleased) - unrel_user,
        },
    }


def dispatch_item_key(d):
    return d.get("origin_ref") or d.get("task_parent_id") or d.get("task_id")


def flag_flat_m_task(dispatches):
    children = {d["creator_dispatch_id"] for d in dispatches if d["creator_dispatch_id"]}
    groups = defaultdict(list)
    for d in dispatches:
        if not d.get("retry_of"):
            groups[(d["run_id"], dispatch_item_key(d))].append(d)
    out = []
    for members in groups.values():
        depth_one = [d for d in members if d["depth"] == 1]
        if len(depth_one) < 3 or any(d["dispatch_id"] in children for d in members):
            continue
        ids = [d["dispatch_id"] for d in depth_one]
        out.append({"kind": "flat_m_task", "dispatch_id": ids[0],
                    "detail": f"{len(depth_one)} depth=1 dispatches: {', '.join(ids)}"})
    return out


def flag_leftover_worktree(dispatches, unreleased):
    held = {u["owner_dispatch_id"] for u in unreleased}
    out = []
    for d in dispatches:
        worktree = (d.get("start_options") or {}).get("worktree")
        path = d.get("worktree_path")
        if worktree not in ("new-child", "new-top-level") or not path:
            continue
        if d["status"] not in ("completed", "failed", "circuit_broken"):
            continue
        if d["dispatch_id"] in held or not Path(path).is_dir():
            continue
        out.append({"kind": "leftover_worktree", "dispatch_id": d["dispatch_id"], "detail": path})
    return out


def flag_merge_before_review(dispatches, messages):
    by_handle = {(d["run_id"], d["assignee_handle"]): d for d in dispatches if d["assignee_handle"]}
    by_handle_any = {d["assignee_handle"]: d for d in dispatches if d["assignee_handle"]}
    reviews = defaultdict(list)
    for d in dispatches:
        if REVIEW_DISPATCH_RE.search(d.get("title") or ""):
            reviews[(d["run_id"], dispatch_item_key(d))].append(d)
    out = []
    for msg in sorted(messages, key=lambda m: m["created_at"]):
        if msg["type"] not in ("worker_done", "status"):
            continue
        body = msg["body"] or ""
        if not MERGE_MESSAGE_RE.search(body) and "origin/main" not in body.lower():
            continue
        sender = by_handle.get((msg["run_id"], msg["from_handle"])) or by_handle_any.get(msg["from_handle"])
        if sender is None:
            continue
        completed = [d for d in reviews.get((msg["run_id"], dispatch_item_key(sender)), [])
                     if epoch_of(d["completed_at"]) is not None]
        last_review = max(completed, key=lambda d: epoch_of(d["completed_at"])) if completed else None
        if last_review is not None and msg["created_at"] >= epoch_of(last_review["completed_at"]):
            continue
        review_ref = last_review["dispatch_id"] if last_review else "no review dispatch"
        out.append({"kind": "merge_before_review", "dispatch_id": sender["dispatch_id"],
                    "detail": f"message {msg['id']} before {review_ref}"})
    return out


def repo_allows_public(entry):
    if not isinstance(entry, dict):
        return False
    if str(entry.get("visibility") or "").strip().lower() == "public":
        return True
    return entry.get("allow_public_models") is True


def repo_key_matches(key, targets):
    key = str(key)
    if key.startswith("name:"):
        return bool({key, key[len("name:"):]} & targets)
    return key in targets


def privacy_targets(d):
    targets = set()
    repo = (d.get("start_options") or {}).get("repo")
    if isinstance(repo, str) and repo:
        targets.add(repo)
        if repo.startswith("name:"):
            targets.add(repo[len("name:"):])
    path = d.get("worktree_path")
    if path:
        targets.add(path)
        targets.add(Path(path).name)
        targets.add(Path(path).parent.name)
    return targets


def flag_privacy_violation(dispatches, cfg):
    raw_repos = (cfg or {}).get("repos")
    repos = raw_repos if isinstance(raw_repos, dict) else {}
    public_models, public_agents = set(), set()
    for plan in ((cfg or {}).get("plans") or {}).values():
        if not isinstance(plan, dict) or plan.get("allowed_repos") != "public_only":
            continue
        public_models.update(m["id"] for m in plan.get("models") or [] if m.get("id"))
        if plan.get("agent"):
            public_agents.add(plan["agent"])
    out, unverified = [], 0
    for d in dispatches:
        model = d.get("model_effective") or d.get("model_requested")
        launch = model if model is not None else d.get("agent")
        if model is not None:
            if model not in public_models:
                continue
        elif launch not in public_agents:
            continue
        targets = privacy_targets(d)
        matched = next((key for key in repos if repo_key_matches(key, targets)), None)
        if matched is None:
            unverified += 1
            continue
        if not repo_allows_public(repos[matched]):
            out.append({"kind": "privacy_violation", "dispatch_id": d["dispatch_id"],
                        "detail": f"{launch} on {matched}"})
    return out, unverified


def flags(dispatches, unreleased, messages=(), privacy_flags=()):
    out = []
    for d in dispatches:
        if d["role"] == "violation":
            out.append({"kind": "depth>=3", "dispatch_id": d["dispatch_id"],
                        "detail": f'depth {d["depth"]}, created by {d["creator_dispatch_id"]}'})
        gap = d["median_heartbeat_gap_min"]
        if d["role"] == "master" and gap is not None and gap < HEARTBEAT_MIN_GAP and d["heartbeats"] > 3:
            out.append({"kind": "heartbeat_too_frequent", "dispatch_id": d["dispatch_id"],
                        "detail": f'{d["heartbeats"]} heartbeats, median gap {gap} min'})
        if d["status"] == "failed":
            kind = "worker_reported_failed" if d["worker_reported_failure"] else "failed"
            out.append({"kind": kind, "dispatch_id": d["dispatch_id"],
                        "detail": d["termination_reason"] or d["last_failure"]})
    for u in unreleased:
        kind = "terminal_retained_user" if u.get("retained_reason") == "user_requested" else "terminal_not_released"
        out.append({"kind": kind, "dispatch_id": u["owner_dispatch_id"],
                    "detail": f'{u["release_state"]}/{u["ownership_state"]} {u["retained_reason"] or ""}'.strip()})
    out += flag_flat_m_task(dispatches)
    out += flag_leftover_worktree(dispatches, unreleased)
    out += flag_merge_before_review(dispatches, messages)
    out += list(privacy_flags)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--since", required=True, help="commit in this repo, or ISO time")
    ap.add_argument("--until", help="commit in this repo, or ISO time (default: now)")
    ap.add_argument("--db", default=str(ORCA_DB))
    args = ap.parse_args()
    since = to_epoch(args.since)
    until = to_epoch(args.until) if args.until else datetime.now(timezone.utc).timestamp()

    dispatches, runs, msg_types, unreleased, messages = load_orca(args.db, since, until)
    conductors = attach_transcripts(dispatches, since)
    models_cfg = json.loads((REPO / "models.json").read_text()) if (REPO / "models.json").is_file() else None
    privacy_flags, privacy_unverified = flag_privacy_violation(dispatches, models_cfg)
    flags_out = flags(dispatches, unreleased, messages, privacy_flags)
    for d in dispatches:
        for key in ("assignee_handle", "task_spec", "start_options", "origin_ref", "task_parent_id"):
            d.pop(key, None)
    print(json.dumps({
        "window": {"since": args.since, "until": args.until or "now",
                   "since_utc": iso(since), "until_utc": iso(until)},
        "summary": summarize(dispatches, conductors, msg_types, unreleased, privacy_unverified),
        "flags": flags_out,
        "runs": runs,
        "conductor_sessions": conductors,
        "dispatches": dispatches,
    }, ensure_ascii=False, indent=1, default=str))


if __name__ == "__main__":
    main()
