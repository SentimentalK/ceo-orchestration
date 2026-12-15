#!/usr/bin/env python3
"""Collect read-only audit data for ceo-orchestration runs.

Joins Orca's orchestration.db with each agent's local transcripts by Dispatch ID
and prints one JSON document. Missing data stays null; nothing is written.

Usage: python3 audit/audit.py --since <commit|ISO time> [--until <commit|ISO time>]
"""

import argparse
import json
import os
import re
import shlex
import sqlite3
import statistics
import subprocess
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

try:
    import yaml
except ImportError:
    yaml = None

HOME = Path.home()
REPO = Path(__file__).resolve().parent.parent
ORCA_DB = HOME / ".config/orca/orchestration.db"
CLAUDE_DIR = HOME / ".claude/projects"
OMP_DIR = HOME / ".omp/agent/sessions"
CURSOR_DIR = HOME / ".cursor/chats"
AGY_DIR = HOME / ".config/orca/agy-sessions"
ID_RE = re.compile(rb"ctx_[0-9a-f]{12}")
RULES_VER_RE = re.compile(r"\brules=(v\d+\.\d+(?:\.\d+)?)\b")
HEARTBEAT_MIN_GAP = 30  # roles/master.md R12.1
LAUNCH_SLACK_S = 600
REMOTE_TERMINAL_STATUSES = ("completed", "failed", "stopped", "abandoned", "cancelled")
REVIEW_DISPATCH_RE = re.compile(r"review|复核|评审", re.I)
MERGE_MESSAGE_RE = re.compile(r"\bmerg(?:e|ed|ing)\b[^\n]{0,120}\b(?:main|master)\b", re.I)
GH_TIMEOUT_S = 5
REL_TIME_RE = re.compile(r"^(\d+)([smhdw])$")
REL_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
FLAG_SEVERITY = {
    "privacy_violation": "P0",
    "bot_privacy_violation": "P0",
    "bot_hands_on_bypass": "P1",
    "policy_load_error": "P1",
    "depth>=3": "P1",
    "merge_before_review": "P1",
    "bot_missing_delivery_sync": "P2",
    "flat_m_task": "P2",
    "leftover_worktree": "P2",
    "heartbeat_too_frequent": "P2",
    "failed": "P2",
    "worker_reported_failed": "P2",
    "terminal_not_released": "P2",
    "terminal_retained_user": "P2",
}


def is_worker_reported_failure(last_failure):
    if not last_failure:
        return False
    try:
        obj = json.loads(last_failure)
        return obj.get("provenance") == "worker_report" and obj.get("outcome") == "failed"
    except (ValueError, AttributeError):
        return '"provenance":"worker_report"' in last_failure and '"outcome":"failed"' in last_failure


def to_epoch(ref, now=None):
    """Commit-ish (in this repo), ISO time, or relative duration -> epoch seconds."""
    rel = REL_TIME_RE.fullmatch(str(ref).strip())
    if rel:
        base = time.time() if now is None else now
        return float(base) - int(rel.group(1)) * REL_UNITS[rel.group(2)]
    out = subprocess.run(["git", "-C", str(REPO), "show", "-s", "--format=%ct", str(ref), "--"],
                         capture_output=True, text=True)
    if out.returncode == 0 and out.stdout.strip():
        return float(out.stdout.strip())
    try:
        dt = datetime.fromisoformat(str(ref).replace("Z", "+00:00"))
    except ValueError:
        raise SystemExit(f"not a commit, ISO time, or relative duration: {ref}")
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


def _load_orca(db, since, until):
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


def load_orca(db_path, since, until):
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return _load_orca(db, since, until)
    finally:
        db.close()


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


def summarize(dispatches, conductors, msg_types, unreleased, privacy_unverified=0,
              flags_out=(), bot_sessions_scanned=0, policy_status=None,
              bot_privacy_unverified=0):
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
    by_severity = {"P0": 0, "P1": 0, "P2": 0}
    for flag in flags_out or ():
        severity = severity_of_flag(flag)
        if severity in by_severity:
            by_severity[severity] += 1
    policy_status = policy_status if isinstance(policy_status, dict) else {}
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
        "privacy_unverified": privacy_unverified + bot_privacy_unverified,
        "bot_privacy_unverified": bot_privacy_unverified,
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
        "flags_by_severity": by_severity,
        "red_flags": by_severity["P0"] + by_severity["P1"],
        "bot_sessions_scanned": bot_sessions_scanned,
        "policy_status": {
            "repos_policy": policy_status.get("repos_policy"),
            "models_policy": policy_status.get("models_policy"),
        },
    }


def severity_of_flag(flag):
    severity = flag.get("severity") if isinstance(flag, dict) else None
    if severity in ("P0", "P1", "P2"):
        return severity
    return FLAG_SEVERITY.get(flag.get("kind") if isinstance(flag, dict) else None, "P2")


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
        out.append({"kind": "flat_m_task", "severity": "P2", "dispatch_id": ids[0],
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
        out.append({"kind": "leftover_worktree", "severity": "P2",
                    "dispatch_id": d["dispatch_id"], "detail": path})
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
        out.append({"kind": "merge_before_review", "severity": "P1",
                    "dispatch_id": sender["dispatch_id"],
                    "detail": f"message {msg['id']} before {review_ref}"})
    return out


def _expanduser(path):
    path = path if isinstance(path, Path) else Path(path)
    try:
        return path.expanduser()
    except (RuntimeError, OSError):
        return path


def default_agent_fleet_dir():
    raw = os.environ.get("AGENT_FLEET_DIR")
    return _expanduser(raw) if raw else HOME / "codes" / "agent-fleet"


def _default_repos_policy_path():
    raw = os.environ.get("AGENT_FLEET_REPOS_POLICY")
    return _expanduser(raw) if raw else default_agent_fleet_dir() / "policy" / "repos.local.yaml"


def _default_models_policy_path():
    raw = os.environ.get("AGENT_FLEET_MODELS_POLICY")
    return _expanduser(raw) if raw else default_agent_fleet_dir() / "policy" / "models.yaml"


def _default_visibility_cache_path():
    return default_agent_fleet_dir() / ".runtime" / "repo-visibility-cache.json"


def _read_policy_yaml(path, label, statuses):
    p = _expanduser(path)
    if not p.is_file():
        statuses[label] = "missing"
        return {}
    if yaml is None:
        statuses[label] = "pyyaml_unavailable"
        return {}
    try:
        text = p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        statuses[label] = "unreadable"
        return {}
    try:
        data = yaml.safe_load(text)
    except (OSError, yaml.YAMLError):
        statuses[label] = "parse_error"
        return {}
    if data is None:
        statuses[label] = "empty"
        return {}
    if not isinstance(data, dict):
        statuses[label] = "invalid"
        return {}
    statuses[label] = "ok"
    return data


def _extract_plans(cfg, public_models, public_agents, all_repo_models):
    plans = cfg.get("plans") if isinstance(cfg, dict) else None
    iterable = plans.values() if isinstance(plans, dict) else plans if isinstance(plans, list) else ()
    found_public_models, found_public_agents, found_all_models = set(), set(), set()
    for plan in iterable:
        if not isinstance(plan, dict):
            continue
        models = plan.get("models")
        if models is not None and not isinstance(models, list):
            return False
        allowed = str(plan.get("allowed_repos") or "").strip().lower()
        is_all = allowed == "all"
        if not is_all:
            agent = plan.get("agent")
            if isinstance(agent, str) and agent.strip():
                found_public_agents.add(agent.strip())
        for model in models or ():
            model_id = model.get("id") if isinstance(model, dict) else model
            if not isinstance(model_id, str) or not model_id:
                continue
            if is_all:
                found_all_models.add(model_id)
            else:
                found_public_models.add(model_id)
    public_models.update(found_public_models)
    public_agents.update(found_public_agents)
    all_repo_models.update(found_all_models)
    return True


def _merge_repo_entries(dst, entries):
    if not isinstance(entries, dict):
        return
    for key, entry in entries.items():
        key = str(key)
        slug = SLUG_RE.match(key)
        if slug:
            for existing in list(dst):
                if SLUG_RE.match(str(existing)) and str(existing).lower() == key.lower():
                    dst.pop(existing, None)
        dst[key] = entry


def _load_visibility_cache(path, statuses):
    p = _expanduser(path)
    if not p.is_file():
        statuses["visibility_cache"] = "missing"
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        statuses["visibility_cache"] = "parse_error"
        return {}
    if not isinstance(data, dict):
        statuses["visibility_cache"] = "invalid"
        return {}
    entries = data
    if isinstance(data.get("repos"), dict):
        entries = {**{k: v for k, v in data.items() if k != "repos"}, **data["repos"]}
    cache = {}
    for slug, value in entries.items():
        if not isinstance(slug, str) or "/" not in slug:
            continue
        if isinstance(value, bool):
            private = value
        elif isinstance(value, dict) and isinstance(value.get("is_private"), bool):
            private = value["is_private"]
        else:
            continue
        cache[slug.strip().lower()] = private
    statuses["visibility_cache"] = "ok"
    return cache


def load_policy(repos_policy_path=None, models_policy_path=None, legacy_models_cfg=None,
                visibility_cache_path=None, repos_policy_explicit=None,
                models_policy_explicit=None):
    if repos_policy_explicit is None:
        explicit_repos = (repos_policy_path is not None
                          or bool(os.environ.get("AGENT_FLEET_REPOS_POLICY")))
    else:
        explicit_repos = bool(repos_policy_explicit)
    if models_policy_explicit is None:
        explicit_models = (models_policy_path is not None
                           or bool(os.environ.get("AGENT_FLEET_MODELS_POLICY")))
    else:
        explicit_models = bool(models_policy_explicit)
    repos_path = (_default_repos_policy_path() if repos_policy_path is None
                  else _expanduser(repos_policy_path))
    models_path = (_default_models_policy_path() if models_policy_path is None
                   else _expanduser(models_policy_path))
    cache_path = (_default_visibility_cache_path() if visibility_cache_path is None
                  else _expanduser(visibility_cache_path))
    statuses = {}
    repos_data = _read_policy_yaml(repos_path, "repos_policy", statuses)
    models_data = _read_policy_yaml(models_path, "models_policy", statuses)
    visibility_cache = _load_visibility_cache(cache_path, statuses)

    public_models, public_agents, all_repo_models = set(), set(), set()
    repos = {}
    _merge_repo_entries(repos, repos_data.get("repos"))
    if statuses.get("models_policy") == "ok":
        if not _extract_plans(models_data, public_models, public_agents, all_repo_models):
            statuses["models_policy"] = "parse_error"
            public_models.clear()
            public_agents.clear()
            all_repo_models.clear()
    elif (statuses.get("models_policy") == "missing" and not explicit_models
          and isinstance(legacy_models_cfg, dict)):
        if not _extract_plans(legacy_models_cfg, public_models, public_agents, all_repo_models):
            statuses["models_policy"] = "parse_error"
            public_models.clear()
            public_agents.clear()
            all_repo_models.clear()
    return {
        "public_models": public_models,
        "public_agents": public_agents,
        "all_repo_models": all_repo_models,
        "repos": repos,
        "visibility_cache": visibility_cache,
        "policy_status": statuses,
        "policy_explicit": {"repos_policy": explicit_repos, "models_policy": explicit_models},
    }


def _policy_from_legacy(cfg):
    public_models, public_agents, all_repo_models = set(), set(), set()
    repos = {}
    if isinstance(cfg, dict):
        if not _extract_plans(cfg, public_models, public_agents, all_repo_models):
            public_models.clear()
            public_agents.clear()
            all_repo_models.clear()
        _merge_repo_entries(repos, cfg.get("repos"))
    return {
        "public_models": public_models,
        "public_agents": public_agents,
        "all_repo_models": all_repo_models,
        "repos": repos,
        "visibility_cache": {},
        "policy_status": {"repos_policy": "legacy_cfg", "models_policy": "legacy_cfg",
                          "visibility_cache": "not_read"},
        "policy_explicit": {"repos_policy": False, "models_policy": False},
    }


def _policy_load_error_flags(policy):
    if not isinstance(policy, dict):
        return []
    statuses = policy.get("policy_status") or {}
    explicit = policy.get("policy_explicit") or {}
    out = []
    for label in ("repos_policy", "models_policy"):
        status = statuses.get(label)
        if status in (None, "ok", "legacy_cfg", "not_read"):
            continue
        if status == "missing" and not explicit.get(label):
            continue
        detail = f"{label} {status}"
        if status == "missing" and explicit.get(label):
            detail = f"{label} missing (explicit path)"
        out.append({
            "kind": "policy_load_error",
            "severity": "P1",
            "policy": label,
            "detail": sanitize_snippet(detail, max_len=None),
        })
    return out


def _model_pairs_match(left, right):
    left = str(left).strip().lower()
    right = str(right).strip().lower()
    if not left or not right:
        return False
    left_slash, right_slash = "/" in left, "/" in right
    if left_slash and right_slash:
        return left == right
    if not left_slash and not right_slash:
        return left == right
    qualified, bare = (left, right) if left_slash else (right, left)
    return qualified.rsplit("/", 1)[1] == bare


def _model_exact(model, allowed):
    model_str = str(model).strip().lower()
    return any(model_str == str(entry).strip().lower() for entry in (allowed or ()))


def _model_matches(model, allowed):
    return any(_model_pairs_match(model, entry) for entry in (allowed or ()))


def is_public_only_model(model, agent, policy):
    policy = policy if isinstance(policy, dict) else {}
    if model is not None:
        public_models = policy.get("public_models")
        if _model_exact(model, public_models):
            return True
        if _model_matches(model, policy.get("all_repo_models")):
            return False
        if _model_matches(model, public_models):
            return True
        lowered = str(model).lower()
        return lowered.startswith("opencode-go/") or "deepseek" in lowered
    return agent is not None and str(agent) in (policy.get("public_agents") or set())


def _safe_resolve(path):
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        try:
            return path.absolute()
        except OSError:
            return path


def _github_slug_from_text(text):
    match = re.search(r"github\.com[:/]([^/\s]+)/([^/\s#?]+)", str(text), re.I)
    if not match:
        return None
    owner, repo = match.group(1), match.group(2).rstrip("/")
    if repo.endswith(".git"):
        repo = repo[:-4]
    return f"{owner}/{repo}" if owner and repo else None


_GIT_SLUG_MEMO = {}


def _git_origin_slug(repo_dir):
    key = str(_safe_resolve(repo_dir))
    if key in _GIT_SLUG_MEMO:
        return _GIT_SLUG_MEMO[key]
    slug = None
    try:
        out = subprocess.run(["git", "-C", str(repo_dir), "remote", "get-url", "origin"],
                             capture_output=True, text=True, timeout=GH_TIMEOUT_S)
        if out.returncode == 0:
            slug = _github_slug_from_text(out.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    _GIT_SLUG_MEMO[key] = slug
    return slug


def _repo_slug_or_none(token):
    if not isinstance(token, str):
        return None
    token = token.strip()
    if not token or token.startswith(("name:", "~", "/", ".", "..")):
        return None
    if not SLUG_RE.match(token):
        return None
    owner, repo = token.split("/", 1)
    if not owner or not repo or repo.startswith(".") or "." in repo:
        return None
    return token.lower()


def _normalize_path_token(token):
    token = str(token).strip()
    if not token:
        return token
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", token):
        return token
    if token.startswith("~/"):
        tail = os.path.normpath(token[2:])
        if tail == ".":
            return "~"
        return "~/" + tail
    if token.startswith("~"):
        expanded = _expanduser(token)
        expanded_text = str(expanded)
        if expanded_text != token and not expanded_text.startswith("~"):
            return os.path.normpath(expanded_text)
        prefix, sep, tail = token.partition("/")
        if not sep:
            return token
        normalized_tail = os.path.normpath(tail)
        return prefix + "/" + normalized_tail if normalized_tail != "." else prefix
    if token.startswith(("/", ".", "..")) or "/" in token or "\\" in token:
        return os.path.normpath(token)
    return token


def _collect_repo_candidates(targets):
    raw_targets = [targets] if isinstance(targets, str) else list(targets or ())
    raw_values, paths, names, slugs = set(), [], [], set()
    token_slugs, url_slugs = set(), set()

    def add_name(value):
        if value and value not in names:
            names.append(value)

    def process(token):
        token = token.strip()
        if not token:
            return
        if any(ch.isspace() for ch in token):
            try:
                exists = _expanduser(token).exists()
            except OSError:
                exists = False
            if not exists:
                try:
                    tokens = shlex.split(token)
                except ValueError:
                    tokens = token.split()
                if len(tokens) > 1:
                    for part in tokens:
                        process(part)
                    return
        if token.startswith("name:"):
            raw_values.add(token)
            repo = token[len("name:"):].strip()
            add_name(repo)
            return
        token = _normalize_path_token(token)
        raw_values.add(token)
        slug = _github_slug_from_text(token)
        if slug:
            lower = slug.lower()
            slugs.add(lower)
            url_slugs.add(lower)
        path_like = token.startswith(("~", "/", ".", "..")) or "/" in token or "\\" in token
        if not path_like:
            add_name(token)
            return
        token_slug = _repo_slug_or_none(token)
        if token_slug:
            slugs.add(token_slug)
            token_slugs.add(token_slug)
        path = _expanduser(token)
        resolved = _safe_resolve(path)
        paths.append(resolved)
        add_name(path.name)
        add_name(path.parent.name)
        for parts in (path.parts, resolved.parts):
            for index, part in enumerate(parts[:-1]):
                if part in ("codes", "workspaces"):
                    add_name(parts[index + 1])

    for raw in raw_targets:
        if isinstance(raw, str):
            process(raw)
    return raw_values, paths, names, slugs, token_slugs, url_slugs


def _match_registry(repos, raw_values, paths, names, slugs):
    if not isinstance(repos, dict) or not repos:
        return None
    entries = list(repos.items())
    slug_tails = {slug.split("/", 1)[1] for slug in slugs if "/" in slug}
    tail_groups = defaultdict(list)
    for key, entry in entries:
        key = str(key)
        if SLUG_RE.match(key) and not key.startswith(("~", "/", ".", "..")):
            tail_groups[key.split("/", 1)[1].lower()].append((key, entry))
    for key, entry in entries:
        key = str(key)
        if key.startswith("name:") or SLUG_RE.match(key):
            continue
        key_path = _safe_resolve(_expanduser(key))
        for path in paths:
            if path == key_path or key_path in path.parents:
                return key, entry
    for key, entry in entries:
        key = str(key)
        if key.startswith("name:"):
            repo = key[len("name:"):]
            if repo in names or repo in raw_values or key in raw_values:
                return key, entry
    for key, entry in entries:
        key = str(key)
        if SLUG_RE.match(key) and key.lower() in slugs:
            return key, entry
    for key, entry in entries:
        key = str(key)
        if not key.startswith("name:") and not SLUG_RE.match(key) and key in raw_values:
            return key, entry
    for name in names:
        lowered = name.lower()
        if not lowered or lowered in slug_tails:
            continue
        matches = tail_groups.get(lowered, [])
        if len(matches) == 1:
            return matches[0]
    return None


def _match_visibility_cache(cache, names, slugs):
    if not isinstance(cache, dict) or not cache:
        return None
    normalized = {}
    for slug, value in cache.items():
        if not isinstance(slug, str) or "/" not in slug:
            continue
        if isinstance(value, bool):
            private = value
        elif isinstance(value, dict) and isinstance(value.get("is_private"), bool):
            private = value["is_private"]
        else:
            continue
        normalized[slug.strip().lower()] = private
    for slug in sorted(slugs):
        if slug in normalized:
            return slug, normalized[slug]
    slug_tails = {slug.split("/", 1)[1] for slug in slugs if "/" in slug}
    tails = defaultdict(list)
    for slug in normalized:
        tails[slug.rsplit("/", 1)[1]].append(slug)
    for name in names:
        lowered = name.lower()
        if not lowered or lowered in slug_tails:
            continue
        matches = tails.get(lowered, [])
        if len(matches) == 1:
            slug = matches[0]
            return slug, normalized[slug]
    return None


def _gh_repo_classification(slug):
    try:
        out = subprocess.run(["gh", "repo", "view", slug, "--json", "isPrivate,visibility"],
                             capture_output=True, text=True, timeout=GH_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    try:
        data = json.loads(out.stdout)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    private = data.get("isPrivate")
    visibility = str(data.get("visibility") or "").strip().lower()
    if private is False and visibility == "public":
        return "public", slug
    if private is True or visibility in ("private", "internal"):
        return "confidential_private", slug
    return None


def _classify_alias_set(targets, policy, codes_dir=None, allow_gh=False, gh_memo=None,
                        explicit_repos=None):
    policy = policy if isinstance(policy, dict) else {}
    raw_values, paths, names, slugs, token_slugs, url_slugs = _collect_repo_candidates(targets)
    trusted_gh_slugs = set(url_slugs)
    if explicit_repos is None:
        trusted_gh_slugs |= token_slugs
    else:
        for repo in explicit_repos:
            if not isinstance(repo, str):
                continue
            url_slug = _github_slug_from_text(repo)
            if url_slug:
                lower = url_slug.lower()
                slugs.add(lower)
                trusted_gh_slugs.add(lower)
            slug = _repo_slug_or_none(repo)
            if slug:
                slugs.add(slug)
                trusted_gh_slugs.add(slug)
    if codes_dir is not None:
        codes_path = _expanduser(codes_dir)
        for name in names:
            if not name or name in (".", "..") or "/" in name or "\\" in name:
                continue
            repo_dir = codes_path / name
            if not (repo_dir / ".git").exists():
                continue
            slug = _git_origin_slug(repo_dir)
            if slug:
                lower = slug.lower()
                slugs.add(lower)
                trusted_gh_slugs.add(lower)

    matched = _match_registry(policy.get("repos"), raw_values, paths, names, slugs)
    if matched is not None:
        key, entry = matched
        if isinstance(entry, dict):
            visibility = str(entry.get("visibility") or "").strip().lower()
            if visibility == "public":
                return "public", key
            if visibility == "private" and entry.get("allow_public_models") is True:
                return "exempt_private", key
        return "confidential_private", key

    matched_cache = _match_visibility_cache(policy.get("visibility_cache"), names, slugs)
    if matched_cache is not None:
        slug, is_private = matched_cache
        return ("confidential_private" if is_private else "public"), slug

    if allow_gh and trusted_gh_slugs:
        memo = gh_memo if isinstance(gh_memo, dict) else {}
        for slug in sorted(trusted_gh_slugs):
            if slug in memo:
                result = memo[slug]
            else:
                result = _gh_repo_classification(slug)
                memo[slug] = result
            if result is not None:
                return result
    return "unknown", None


def _repo_target_signature(target):
    raw = str(target).strip()
    slug = _repo_slug_or_none(raw)
    if slug:
        return {slug, slug.rsplit("/", 1)[1]}
    _, _, names, slugs, token_slugs, url_slugs = _collect_repo_candidates([raw])
    signature = set()
    for name in names:
        lowered = str(name).strip().lower()
        if lowered and lowered not in ("codes", "workspaces", "orca"):
            signature.add(lowered)
    for item in slugs | token_slugs | url_slugs:
        lowered = str(item).strip().lower()
        if lowered:
            signature.add(lowered)
            signature.add(lowered.rsplit("/", 1)[1])
    return signature


def classify_repo(targets, policy, codes_dir=None, allow_gh=False, gh_memo=None,
                  explicit_repos=None):
    raw_targets = [targets] if isinstance(targets, str) else [
        target for target in (targets or ()) if isinstance(target, str)]
    if not raw_targets:
        return _classify_alias_set([], policy, codes_dir=codes_dir, allow_gh=allow_gh,
                                   gh_memo=gh_memo, explicit_repos=explicit_repos)
    if len(raw_targets) == 1:
        return _classify_alias_set(raw_targets, policy, codes_dir=codes_dir,
                                   allow_gh=allow_gh, gh_memo=gh_memo,
                                   explicit_repos=explicit_repos)
    parent = list(range(len(raw_targets)))

    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(left, right):
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            parent[right_root] = left_root

    slugs = [_repo_slug_or_none(target) for target in raw_targets]
    signatures = [_repo_target_signature(target) for target in raw_targets]
    for left in range(len(raw_targets)):
        for right in range(left + 1, len(raw_targets)):
            if slugs[left] and slugs[right]:
                if slugs[left].lower() == slugs[right].lower():
                    union(left, right)
                continue
            if signatures[left] & signatures[right]:
                union(left, right)
    groups = defaultdict(list)
    for index, target in enumerate(raw_targets):
        groups[find(index)].append(target)
    rank = {"confidential_private": 3, "unknown": 2, "exempt_private": 1, "public": 0}
    results = [
        _classify_alias_set(group, policy, codes_dir=codes_dir, allow_gh=allow_gh,
                            gh_memo=gh_memo, explicit_repos=explicit_repos)
        for group in groups.values()
    ]
    return max(results, key=lambda result: rank.get(result[0], -1))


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


def flag_privacy_violation(dispatches, cfg, policy=None, codes_dir=None, allow_gh=False,
                           gh_memo=None):
    if policy is None:
        if cfg is None:
            return [], 0
        policy = _policy_from_legacy(cfg)
    elif not isinstance(policy, dict):
        policy = _policy_from_legacy(cfg)
    out, unverified = [], 0
    memo = gh_memo if isinstance(gh_memo, dict) else {}
    for d in dispatches:
        model = d.get("model_effective") or d.get("model_requested")
        agent = d.get("agent")
        launch = model if model is not None else agent
        if not is_public_only_model(model, agent, policy):
            continue
        targets = privacy_targets(d)
        repo_opt = (d.get("start_options") or {}).get("repo")
        explicit_repos = {repo_opt} if isinstance(repo_opt, str) and repo_opt else set()
        result, key = _classify_alias_set(targets, policy, codes_dir=codes_dir,
                                          allow_gh=allow_gh, gh_memo=memo,
                                          explicit_repos=explicit_repos)
        if result == "unknown":
            unverified += 1
            continue
        if result == "confidential_private":
            detail = sanitize_snippet(f"{launch} on {key}", max_len=None)
            out.append({"kind": "privacy_violation", "severity": "P0",
                        "dispatch_id": d["dispatch_id"], "detail": detail})
    return out, unverified


def flags(dispatches, unreleased, messages=(), privacy_flags=(), bot_flags=(),
          policy_flags=()):
    out = []
    for d in dispatches:
        if d["role"] == "violation":
            out.append({"kind": "depth>=3", "severity": "P1", "dispatch_id": d["dispatch_id"],
                        "detail": f'depth {d["depth"]}, created by {d["creator_dispatch_id"]}'})
        gap = d["median_heartbeat_gap_min"]
        if d["role"] == "master" and gap is not None and gap < HEARTBEAT_MIN_GAP and d["heartbeats"] > 3:
            out.append({"kind": "heartbeat_too_frequent", "severity": "P2",
                        "dispatch_id": d["dispatch_id"],
                        "detail": f'{d["heartbeats"]} heartbeats, median gap {gap} min'})
        if d["status"] == "failed":
            kind = "worker_reported_failed" if d["worker_reported_failure"] else "failed"
            out.append({"kind": kind, "severity": "P2", "dispatch_id": d["dispatch_id"],
                        "detail": d["termination_reason"] or d["last_failure"]})
    for u in unreleased:
        kind = "terminal_retained_user" if u.get("retained_reason") == "user_requested" else "terminal_not_released"
        out.append({"kind": kind, "severity": "P2", "dispatch_id": u["owner_dispatch_id"],
                    "detail": f'{u["release_state"]}/{u["ownership_state"]} {u["retained_reason"] or ""}'.strip()})
    out += flag_flat_m_task(dispatches)
    out += flag_leftover_worktree(dispatches, unreleased)
    out += flag_merge_before_review(dispatches, messages)
    out += list(privacy_flags)
    out += list(bot_flags)
    out += list(policy_flags)
    for flag in out:
        if isinstance(flag, dict):
            if flag.get("severity") not in ("P0", "P1", "P2"):
                flag["severity"] = FLAG_SEVERITY.get(flag.get("kind"), "P2")
            if "detail" in flag:
                flag["detail"] = sanitize_snippet(flag.get("detail"), max_len=None)
    return out


URL_CRED_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)([^/\s@]+)@")
HOME_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:/home/[^/\s\"'`]+|/Users/[^/\s\"'`]+|/root(?![A-Za-z0-9_.-]))")
GH_TOKEN_RE = re.compile(r"\bgh[pousr]_[A-Za-z0-9]+\b")
SK_TOKEN_RE = re.compile(r"\bsk-[A-Za-z0-9_-]+")
JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*")
CRED_KEY_BODY = (
    r"[A-Za-z0-9_-]*?"
    r"(?:TOKEN|SECRET|PASSWORD|PASSWD|API[_-]?KEY|ACCESS[_-]?KEY|SECRET[_-]?KEY|"
    r"PRIVATE[_-]?KEY|AUTHORIZATION|BEARER|COOKIE)"
    r"[A-Za-z0-9_-]*"
)
CRED_KEY_RE = re.compile(
    r"""(?P<keyquote>["']?)"""
    r"""(?<![A-Za-z0-9_])"""
    r"""(?P<key>""" + CRED_KEY_BODY + r""")"""
    r"""(?![A-Za-z0-9_])(?P=keyquote)"""
    r"""(?P<sep>\s*[:=]\s*)"""
    r"""(?:(?:Bearer|Basic)\s+)?"""
    r"""(?:"(?P<dqval>(?:\\.|[^"\\\n])*)"|'(?P<sqval>(?:\\.|[^'\\\n])*)'|(?P<uval>[^\s"'&;,}\]]+))""",
    re.I,
)
BASIC_AUTH_FLAG_RE = re.compile(
    r"""(?<!\S)(?:(?P<long>--user)(?P<long_sep>\s+|=)|(?P<short>-u)(?P<short_sep>\s+|=)?)"""
    r"""(?P<quote>["']?)(?P<cred>[^\s"'`;&|]+:[^\s"'`;&|]+)(?P=quote)""",
)
EVAL_MUTATION_RE = re.compile(
    r"\bcommit\s*(?:\.|\()|\bwriteFile\b|\bwrite\s*\(|\bsave\s*\(", re.I)
BOT_ITEM_DONE_RE = re.compile(r"\bbot\s+item\s+done\b", re.I)
OMP_READ_TOOLS = {"read", "grep", "find"}
OMP_WRITE_TOOLS = {"write", "edit"}
OMP_BASH_TOOLS = {"bash"}
AGY_READ_TOOLS = {"read_file", "view_file", "grep_search", "find_by_name", "list_dir"}
AGY_WRITE_TOOLS = {"edit_file", "write_file", "write_to_file", "replace_file_content",
                   "multi_replace_file_content"}
AGY_BASH_TOOLS = {"run_command"}
PATH_ARG_KEYS = ("path", "file_path", "file", "Path", "TargetFile", "SearchPath",
                 "DirectoryPath", "SearchDirectory", "AbsolutePath", "filepath",
                 "filename", "directory", "dir_path", "filePath", "targetFile",
                 "searchPath", "directoryPath", "searchDirectory")
COMMAND_ARG_KEYS = ("command", "CommandLine", "commandLine", "command_line", "cmd", "Command")
EVAL_REPO_ASSIGN_RE = re.compile(
    r"""\brepo\s*[:=]\s*(?:"([^"]*)"|'([^']*)'|`([^`]*)`|([^\s,;)}\]]+))""")
EVAL_QUOTED_RE = re.compile(
    r'"((?:\\.|[^"\\])*)"|\'((?:\\.|[^\'\\])*)\'|`((?:\\.|[^`\\])*)`')
EVAL_PATH_TOKEN_RE = re.compile(r"""(~[^\s"'`,;)}\]]+|/[^\s"'`,;)}\]]+)""")
ORCA_VALUE_FLAGS = {
    "--environment", "--on", "--on-client", "--from", "--to", "--run", "--for", "--chat",
    "--item", "--file", "--subject", "--body", "--body-file", "--type", "--priority",
    "--thread-id", "--payload", "--task-id", "--dispatch-id", "--outcome",
    "--files-modified", "--report-path", "--phase", "--delivery", "--pairing-code",
    "--worktree", "--agent", "--spec",
}
SHELL_WRAPPERS = {"env", "sudo", "command", "exec", "nohup", "timeout", "time"}
ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
PATCH_OPEN_RE = re.compile(r"(?m)^\s*@@:open\s+(.+?)\s*$")
PATCH_FILE_RE = re.compile(r"(?m)^\s*\*\*\*\s+(?:Update|Add|Delete)\s+File:\s*(.+?)\s*$")
DOCKER_INFRA_RE = re.compile(
    r"\bdocker\b[^;&|\n]*?\b(?:compose\s+(?:up|down|restart)|build|push|run)\b", re.I)
KUBECTL_INFRA_RE = re.compile(
    r"\bkubectl\b[^;&|\n]*?\b(?:apply|rollout|delete|patch|scale|create|replace|set|exec|cp)\b",
    re.I,
)
HELM_INFRA_RE = re.compile(
    r"\bhelm\b[^;&|\n]*?\b(?:install|upgrade|uninstall|rollback)\b", re.I)
SSH_INFRA_RE = re.compile(r"\bssh\b[^;&|\n]*?\b(?:k3s|kubectl|docker|systemctl|helm)\b", re.I)
RCLONE_INFRA_RE = re.compile(
    r"\brclone\b[^;&|\n]*?\b(?:copy|sync|move|delete|purge)\b", re.I)


def sanitize_snippet(text, max_len=160):
    if text is None:
        return ""
    value = str(text)
    value = URL_CRED_RE.sub(r"\1<REDACTED>@", value)
    value = GH_TOKEN_RE.sub("<REDACTED>", value)
    value = SK_TOKEN_RE.sub("<REDACTED>", value)
    value = JWT_RE.sub("<REDACTED>", value)

    def redact_credential(match):
        if match.group("dqval") is not None:
            redacted = '"<REDACTED>"'
        elif match.group("sqval") is not None:
            redacted = "'<REDACTED>'"
        else:
            redacted = "<REDACTED>"
        keyquote = match.group("keyquote") or ""
        return (f"{keyquote}{match.group('key')}{keyquote}"
                f"{match.group('sep')}{redacted}")

    def redact_basic_auth(match):
        prefix = (match.group("long") or match.group("short"))
        prefix += match.group("long_sep") or match.group("short_sep") or ""
        quote = match.group("quote") or ""
        return f"{prefix}{quote}<REDACTED>{quote}"

    value = BASIC_AUTH_FLAG_RE.sub(redact_basic_auth, value)
    value = CRED_KEY_RE.sub(redact_credential, value)
    value = value.replace(str(HOME), "~")
    value = HOME_PATH_RE.sub("~", value)
    value = " ".join(value.split())
    if max_len is None:
        return value
    return value[:max_len]


def _parse_event_epoch(value):
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _unquote_arg(value):
    if isinstance(value, str):
        stripped = value.strip()
        if len(stripped) >= 2 and stripped[0] == '"' and stripped[-1] == '"':
            try:
                parsed = json.loads(stripped)
            except ValueError:
                return value
            if isinstance(parsed, str):
                return parsed
    return value


def _load_tool_args(raw, unquote=False):
    if isinstance(raw, dict):
        args = raw
    elif isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            args = {"_raw": raw}
        else:
            args = parsed if isinstance(parsed, dict) else {"_raw": raw}
    else:
        args = {}
    if unquote:
        return {key: _unquote_arg(value) for key, value in args.items()}
    return args


def _flatten_text(value):
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        out = []
        for key, item in value.items():
            out.append(str(key))
            out.extend(_flatten_text(item))
        return out
    if isinstance(value, (list, tuple)):
        out = []
        for item in value:
            out.extend(_flatten_text(item))
        return out
    return [str(value)] if value is not None else []


def _string_arg(args, keys):
    for key in keys:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, (list, tuple)) and all(isinstance(v, str) for v in value):
            return " ".join(value)
    return None


def _arg_paths(args):
    paths = []
    for key in PATH_ARG_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            value = value.strip()
            if value not in paths:
                paths.append(value)
    return paths


def _eval_paths(args):
    texts = []
    for key in ("code", "input"):
        value = args.get(key)
        if isinstance(value, str) and value:
            texts.append(value)
    paths = []

    def add(value):
        value = value.strip() if isinstance(value, str) else ""
        if value and value not in paths:
            paths.append(value)

    for text in texts:
        for match in EVAL_REPO_ASSIGN_RE.finditer(text):
            raw = next((group for group in match.groups() if group), "")
            if raw:
                add(raw)
        for match in EVAL_QUOTED_RE.finditer(text):
            raw = next((group for group in match.groups() if group is not None), "")
            if raw and ("/" in raw or raw.startswith("~")):
                add(raw)
        for match in EVAL_PATH_TOKEN_RE.finditer(text):
            raw = match.group(1)
            if raw.startswith(("~", "/")) and ("/" in raw or raw.startswith("~")):
                add(raw)
    return paths


def _patch_paths(value):
    if not isinstance(value, str):
        return []
    paths = []
    for pattern in (PATCH_OPEN_RE, PATCH_FILE_RE):
        for match in pattern.finditer(value):
            path = match.group(1).strip().strip("\"'")
            if path and path not in paths:
                paths.append(path)
    return paths


def _event(session_id, ts, model, agent, tool_name, kind, args, paths=(), command=None):
    paths = list(dict.fromkeys(paths))
    return {
        "session_id": session_id,
        "ts": ts,
        "model": model,
        "agent": agent,
        "tool": str(tool_name or ""),
        "kind": kind,
        "paths": paths,
        "command": command,
        "search_text": " ".join([str(tool_name or "")] + _flatten_text(args)),
    }


def _omp_tool_event(tool_name, raw_args, session_id, ts, model, agent):
    args = _load_tool_args(raw_args, unquote=False)
    lowered = str(tool_name or "").lower()
    if lowered in OMP_BASH_TOOLS:
        return _event(session_id, ts, model, agent, tool_name, "bash", args,
                      command=_string_arg(args, COMMAND_ARG_KEYS) or args.get("_raw"))
    if lowered in OMP_READ_TOOLS:
        return _event(session_id, ts, model, agent, tool_name, "read", args, paths=_arg_paths(args))
    if lowered in OMP_WRITE_TOOLS:
        paths = _arg_paths(args)
        if lowered == "edit":
            patch_value = args.get("input") or args.get("patch")
            paths.extend(_patch_paths(patch_value))
        return _event(session_id, ts, model, agent, tool_name, "write", args, paths=paths)
    if lowered == "eval":
        return _event(session_id, ts, model, agent, tool_name, "eval", args,
                      paths=_eval_paths(args))
    return _event(session_id, ts, model, agent, tool_name, "other", args, paths=_arg_paths(args))


def _agy_tool_event(tool_name, raw_args, session_id, ts, model, agent):
    args = _load_tool_args(raw_args, unquote=True)
    lowered = str(tool_name or "").lower()
    if lowered in AGY_BASH_TOOLS:
        return _event(session_id, ts, model, agent, tool_name, "bash", args,
                      command=_string_arg(args, COMMAND_ARG_KEYS) or args.get("_raw"))
    if lowered in AGY_READ_TOOLS:
        return _event(session_id, ts, model, agent, tool_name, "read", args, paths=_arg_paths(args))
    if lowered in AGY_WRITE_TOOLS:
        return _event(session_id, ts, model, agent, tool_name, "write", args, paths=_arg_paths(args))
    if lowered == "eval":
        return _event(session_id, ts, model, agent, tool_name, "eval", args,
                      paths=_eval_paths(args))
    return _event(session_id, ts, model, agent, tool_name, "other", args, paths=_arg_paths(args))


def _session_id_for_path(path):
    if path.name == "transcript.jsonl":
        parts = path.parts
        if "brain" in parts:
            index = parts.index("brain")
            if index > 0:
                return parts[index - 1]
        return path.parent.name or path.stem
    return path.stem


def _read_session_events(path, session_id, since, until):
    events = []
    models_seen = []
    fmt = "antigravity" if path.name == "transcript.jsonl" or "brain" in path.parts else "omp"
    try:
        lines = path.read_text(errors="ignore").splitlines()
    except OSError:
        return events, fmt, models_seen
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        message = row.get("message")
        if isinstance(message, dict) or row.get("type") == "message":
            fmt = "omp"
        elif row.get("type") == "PLANNER_RESPONSE":
            fmt = "antigravity"
        if isinstance(message, dict) and message.get("role") == "assistant":
            ts = _parse_event_epoch(row.get("timestamp") or message.get("timestamp"))
            if ts is None or not (since <= ts < until):
                continue
            provider = message.get("provider") or row.get("provider")
            raw_model = message.get("model") or row.get("model")
            model = f"{provider}/{raw_model}" if provider and raw_model else raw_model
            if model is not None and str(model) not in models_seen:
                models_seen.append(str(model))
            agent = row.get("agent") or "omp"
            content = message.get("content")
            if not isinstance(content, list):
                continue
            for item in content:
                if not isinstance(item, dict):
                    continue
                if item.get("type") not in ("toolCall", "tool_use"):
                    continue
                raw_args = item.get("arguments", item.get("input", item.get("args")))
                event = _omp_tool_event(item.get("name"), raw_args, session_id, ts, model, agent)
                if event is not None:
                    events.append(event)
            continue
        if row.get("type") == "PLANNER_RESPONSE":
            ts = _parse_event_epoch(row.get("created_at"))
            if ts is None or not (since <= ts < until):
                continue
            model = row.get("model")
            if model is not None and str(model) not in models_seen:
                models_seen.append(str(model))
            agent = row.get("agent") or "antigravity"
            calls = row.get("tool_calls")
            if not isinstance(calls, list):
                continue
            for call in calls:
                if not isinstance(call, dict):
                    continue
                raw_args = call.get("args", call.get("arguments"))
                event = _agy_tool_event(call.get("name"), raw_args, session_id, ts, model, agent)
                if event is not None:
                    events.append(event)
    events.sort(key=lambda event: event["ts"])
    return events, fmt, models_seen


def _is_bot_agy_file(path):
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as handle:
            lines = []
            for _ in range(15):
                line = handle.readline()
                if not line:
                    break
                lines.append(line)
    except OSError:
        return False
    text = "".join(lines)
    if "You are a dispatched worker" in text:
        return False
    return any(marker in text for marker in (".orca/bots/", "chief-of-staff", "SOUL.md", "bot item"))


def discover_bot_session_files(session_dirs=None, since=0.0):
    if session_dirs is not None:
        files = []
        for raw in session_dirs:
            path = _expanduser(raw)
            if path.is_dir():
                files.extend(path.rglob("*.jsonl"))
            elif path.is_file() and path.suffix == ".jsonl":
                files.append(path)
        return sorted(set(files), key=str)
    files = []
    if OMP_DIR.is_dir():
        for directory in sorted(OMP_DIR.iterdir(), key=str):
            if not directory.is_dir():
                continue
            name = directory.name.lower()
            if "bot" not in name and "chief-of-staff" not in name:
                continue
            for path in sorted(directory.glob("*.jsonl"), key=str):
                try:
                    if path.stat().st_mtime >= since:
                        files.append(path)
                except OSError:
                    pass
    if AGY_DIR.is_dir():
        for path in sorted(AGY_DIR.glob("*/brain/*/.system_generated/logs/transcript.jsonl"), key=str):
            try:
                if path.stat().st_mtime < since:
                    continue
            except OSError:
                continue
            if _is_bot_agy_file(path):
                files.append(path)
    return sorted(set(files), key=str)


def _command_targets(command):
    if not isinstance(command, str) or not command.strip():
        return []
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        tokens = command.split()
    targets = []
    for token in tokens:
        token = token.strip()
        if not token or all(ch in ";|&<>()" for ch in token):
            continue
        token = token.lstrip("<>")
        if not token:
            continue
        targets.append(token)
        if "=" in token and not token.startswith(("/", "~")):
            value = token.split("=", 1)[1]
            if value:
                targets.append(value)
    return targets


def _is_repo_like_target(target):
    if not isinstance(target, str):
        return False
    raw = target.strip()
    if not raw:
        return False
    if raw.startswith(("name:", "~", "/", "./", "../")):
        return True
    parts = [part for part in raw.replace("\\", "/").split("/") if part]
    return any(part in ("codes", "workspaces") for part in parts[:-1])


def _path_segments(path):
    try:
        parts = _expanduser(path).parts
    except (OSError, RuntimeError):
        return []
    return [part for part in parts if part not in ("/", "\\", "")]


def _is_excluded_bot_path(path):
    segments = _path_segments(path)
    for index in range(len(segments) - 1):
        if segments[index] == ".orca" and segments[index + 1] == "bots":
            return True
    return ".runtime" in segments


def _is_bot_home_relative(path):
    raw = str(path).strip()
    if not raw or raw.startswith("~"):
        return False
    try:
        p = Path(raw)
    except (OSError, ValueError):
        return False
    if p.is_absolute():
        return False
    parts = [part for part in p.parts if part not in ("", ".")]
    if not parts or ".." in parts:
        return False
    if len(parts) == 1 and parts[0] in ("MEMORY.md", "SOUL.md", "AGENTS.md"):
        return True
    return parts[0] in ("memory", "skills")


def _is_product_repo_path(path, codes_dir=None):
    segments = _path_segments(path)
    for index, segment in enumerate(segments):
        if segment in ("codes", "workspaces") and index + 1 < len(segments):
            return True
    if codes_dir is not None:
        try:
            base = _safe_resolve(_expanduser(codes_dir))
            target = _safe_resolve(_expanduser(path))
        except (OSError, RuntimeError, ValueError):
            return False
        if base in target.parents:
            try:
                return len(target.relative_to(base).parts) >= 2
            except ValueError:
                return False
    return False


def _is_hands_on_edit_target(path, codes_dir=None):
    if not path or _is_excluded_bot_path(path) or _is_bot_home_relative(path):
        return False
    return _is_product_repo_path(path, codes_dir=codes_dir)


def _shell_tokens(segment):
    try:
        return shlex.split(segment)
    except ValueError:
        return segment.split()


def _unquote_word(raw):
    try:
        parts = shlex.split(raw)
        if len(parts) == 1:
            return parts[0]
    except ValueError:
        pass
    return raw.strip("\"'`")


def _command_segments(command):
    segments, buf, quote = [], [], None
    index = 0
    while index < len(command):
        char = command[index]
        if quote:
            buf.append(char)
            if char == "\\" and quote == '"' and index + 1 < len(command):
                buf.append(command[index + 1])
                index += 2
                continue
            if char == quote:
                quote = None
            index += 1
            continue
        if char in "'\"`":
            quote = char
            buf.append(char)
            index += 1
            continue
        if char == "\\" and index + 1 < len(command):
            buf.extend((char, command[index + 1]))
            index += 2
            continue
        if char in ";\n":
            segments.append("".join(buf))
            buf = []
            index += 1
            continue
        if char == "|":
            segments.append("".join(buf))
            buf = []
            if index + 1 < len(command) and command[index + 1] in ("|", "&"):
                index += 2
            else:
                index += 1
            continue
        if char == "&":
            next_char = command[index + 1] if index + 1 < len(command) else ""
            prev_char = command[index - 1] if index > 0 else ""
            if next_char == "&":
                segments.append("".join(buf))
                buf = []
                index += 2
                continue
            if prev_char in (">", "<") or next_char == ">":
                buf.append(char)
                index += 1
                continue
            segments.append("".join(buf))
            buf = []
            index += 1
            continue
        buf.append(char)
        index += 1
    segments.append("".join(buf))
    return [segment.strip() for segment in segments if segment.strip()]


def _split_segment_redirections(segment):
    cleaned, targets = [], []
    index = 0
    quote = None
    while index < len(segment):
        char = segment[index]
        if quote:
            cleaned.append(char)
            if char == "\\" and quote == '"' and index + 1 < len(segment):
                cleaned.append(segment[index + 1])
                index += 2
                continue
            if char == quote:
                quote = None
            index += 1
            continue
        if char in "'\"`":
            quote = char
            cleaned.append(char)
            index += 1
            continue
        if char == "\\" and index + 1 < len(segment):
            cleaned.append(segment[index:index + 2])
            index += 2
            continue
        if char == ">":
            cursor = index + 1
            if cursor < len(segment) and segment[cursor] in ">|":
                cursor += 1
            if cursor < len(segment) and segment[cursor] == "&":
                fd_pos = cursor + 1
                if fd_pos < len(segment) and (segment[fd_pos].isdigit() or segment[fd_pos] == "-"):
                    index = fd_pos + 1
                    while index < len(segment) and not segment[index].isspace():
                        index += 1
                    continue
                cursor = fd_pos
            while cursor < len(segment) and segment[cursor].isspace():
                cursor += 1
            word, word_quote = [], None
            while cursor < len(segment):
                current = segment[cursor]
                if word_quote:
                    word.append(current)
                    if current == "\\" and word_quote == '"' and cursor + 1 < len(segment):
                        word.append(segment[cursor + 1])
                        cursor += 2
                        continue
                    if current == word_quote:
                        word_quote = None
                    cursor += 1
                    continue
                if current in "'\"`":
                    word_quote = current
                    word.append(current)
                    cursor += 1
                    continue
                if current == "\\" and cursor + 1 < len(segment):
                    word.append(current)
                    word.append(segment[cursor + 1])
                    cursor += 2
                    continue
                if current.isspace():
                    break
                word.append(current)
                cursor += 1
            raw = "".join(word)
            if raw:
                targets.append(_unquote_word(raw))
            cleaned.append(" ")
            index = cursor
            continue
        cleaned.append(char)
        index += 1
    return "".join(cleaned), targets


def _leading_command_index(tokens):
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if ASSIGNMENT_RE.match(token):
            index += 1
            continue
        base = Path(token).name.lower()
        if base in SHELL_WRAPPERS:
            if base in ("env", "sudo", "command", "exec", "nohup"):
                index += 1
                while index < len(tokens) and tokens[index].startswith("-"):
                    option = tokens[index]
                    index += 1
                    if base == "env" and option in ("-u", "--unset") and index < len(tokens):
                        index += 1
                    elif (base == "sudo" and option in ("-u", "-g", "-h", "-p", "-r", "-t", "-C", "-U")
                          and index < len(tokens)):
                        index += 1
                continue
            if base == "timeout":
                index += 1
                while index < len(tokens) and tokens[index].startswith("-"):
                    option = tokens[index]
                    index += 1
                    if option in ("-s", "--signal", "-k", "--kill-after") and index < len(tokens):
                        index += 1
                if index < len(tokens):
                    index += 1
                continue
            if base == "time":
                index += 1
                while index < len(tokens) and tokens[index].startswith("-"):
                    index += 1
                continue
        break
    return index if index < len(tokens) else None


def _is_orca_dispatch_tokens(tokens, index):
    if Path(tokens[index]).name.lower() not in ("orca", "orca-ide"):
        return False
    cursor = index + 1
    while cursor < len(tokens):
        token = tokens[cursor]
        if token.startswith("-"):
            if "=" in token:
                cursor += 1
            elif token in ORCA_VALUE_FLAGS:
                cursor += 2
            else:
                cursor += 1
            continue
        return token.lower() == "orchestration"
    return False



INFRA_PATTERNS = {
    "docker": DOCKER_INFRA_RE,
    "kubectl": KUBECTL_INFRA_RE,
    "helm": HELM_INFRA_RE,
    "ssh": SSH_INFRA_RE,
    "rclone": RCLONE_INFRA_RE,
}


def _infra_command_match(command):
    if not isinstance(command, str):
        return False
    for segment in _command_segments(command):
        clean, _ = _split_segment_redirections(segment)
        tokens = _shell_tokens(clean)
        index = _leading_command_index(tokens)
        if index is None:
            continue
        if _is_orca_dispatch_tokens(tokens, index):
            continue
        command_name = Path(tokens[index]).name.lower()
        pattern = INFRA_PATTERNS.get(command_name)
        if pattern is None:
            continue
        if pattern.search(" ".join(tokens[index:])):
            return True
    return False


def _sed_inplace_targets(args):
    in_place = False
    expressions = False
    positional = []
    skip_next = False
    for token in args:
        if skip_next:
            skip_next = False
            continue
        if token.startswith("--"):
            name = token.split("=", 1)[0]
            if name == "--in-place":
                in_place = True
            elif name in ("--expression", "--file"):
                expressions = True
                if "=" not in token:
                    skip_next = True
            elif name == "--line-length" and "=" not in token:
                skip_next = True
            continue
        if token.startswith("-") and token != "-":
            if "i" in token[1:]:
                in_place = True
            if token in ("-e", "-f"):
                expressions = True
                skip_next = True
            elif token.startswith(("-e", "-f")):
                expressions = True
            elif token == "-l":
                skip_next = True
            continue
        positional.append(token)
    if not in_place:
        return []
    if positional and positional[0] == "":
        positional = positional[1:]
    if not expressions and positional:
        positional = positional[1:]
    return positional


def _bash_edit_targets(command, codes_dir=None):
    if not isinstance(command, str):
        return []
    found = []

    def add(path):
        if path and path not in found and _is_hands_on_edit_target(path, codes_dir=codes_dir):
            found.append(path)

    for segment in _command_segments(command):
        clean, redirections = _split_segment_redirections(segment)
        for target in redirections:
            add(target)
        tokens = _shell_tokens(clean)
        index = _leading_command_index(tokens)
        if index is None:
            continue
        command_name = Path(tokens[index]).name.lower()
        args = tokens[index + 1:]
        if command_name == "tee":
            for token in args:
                if token.startswith("-") and token != "-":
                    continue
                add(token)
        elif command_name == "sed":
            for token in _sed_inplace_targets(args):
                add(token)
    return found


def _group_key_for_privacy(session_id, repo_key):
    return ("bot_privacy_violation", session_id, repo_key)


def _scan_bot_sessions(session_dirs=None, since=0.0, until=float("inf"), policy=None,
                       codes_dir=None, allow_gh=False, gh_memo=None):
    policy = policy if isinstance(policy, dict) else {}
    files = discover_bot_session_files(session_dirs, since=since)
    memo = gh_memo if isinstance(gh_memo, dict) else {}
    groups = {}
    session_records = []
    for path in files:
        session_id = _session_id_for_path(path)
        events, fmt, models_seen = _read_session_events(path, session_id, since, until)
        session_record = {
            "_raw_session_id": session_id,
            "session_id": sanitize_snippet(session_id, max_len=None),
            "format": fmt,
            "path": sanitize_snippet(str(path), max_len=None),
            "models_seen": [sanitize_snippet(model_id, max_len=None) for model_id in models_seen],
            "tool_calls_in_window": len(events),
            "unverified_targets": 0,
        }
        session_records.append(session_record)
        last_sync_ts = None
        done_events = []

        def add(kind, severity, key, event, sample, extra=None, heuristic=False):
            group = groups.get(key)
            if group is None:
                group = {
                    "kind": kind,
                    "severity": severity,
                    "session_id": event["session_id"],
                    "ts": event["ts"],
                    "model": event["model"],
                    "count": 0,
                    "snippet": "",
                    "samples": [],
                    "_extra": dict(extra or {}),
                    "heuristic": heuristic,
                }
                groups[key] = group
            group["count"] += 1
            if event["ts"] < group["ts"]:
                group["ts"] = event["ts"]
            snippet = sanitize_snippet(sample)
            if snippet and not group["snippet"]:
                group["snippet"] = snippet
            if snippet and len(group["samples"]) < 3 and snippet not in group["samples"]:
                group["samples"].append(snippet)

        for event in events:
            model, agent = event.get("model"), event.get("agent")
            if is_public_only_model(model, agent, policy):
                if event["kind"] == "bash":
                    targets = _command_targets(event.get("command"))
                else:
                    targets = event.get("paths") or []
                if targets:
                    sample = (event.get("command") if event["kind"] == "bash"
                              else " ".join(event.get("paths") or []))
                    for target in dict.fromkeys(targets):
                        if not isinstance(target, str) or not target.strip():
                            continue
                        result, repo_key = classify_repo(
                            [target], policy, codes_dir=codes_dir, allow_gh=allow_gh,
                            gh_memo=memo, explicit_repos=())
                        if result == "confidential_private":
                            add("bot_privacy_violation", "P0",
                                _group_key_for_privacy(session_id, repo_key), event,
                                sample or repo_key, extra={"repo": repo_key})
                        elif result == "unknown" and _is_repo_like_target(target):
                            session_record["unverified_targets"] += 1

            edit_targets = []
            if event["kind"] == "write":
                edit_targets.extend(event.get("paths") or [])
            if event["kind"] == "bash" and event.get("command"):
                edit_targets.extend(_bash_edit_targets(event["command"], codes_dir=codes_dir))
            if event["kind"] == "eval" and EVAL_MUTATION_RE.search(event.get("search_text") or ""):
                edit_targets.extend(event.get("paths") or [])
            for target in dict.fromkeys(edit_targets):
                if _is_hands_on_edit_target(target, codes_dir=codes_dir):
                    add("bot_hands_on_bypass", "P1",
                        ("bot_hands_on_bypass", session_id, f"edit:{target}"), event,
                        target, extra={"sub": "edit", "target": target})

            if event["kind"] == "bash" and event.get("command"):
                command = event["command"]
                if _infra_command_match(command):
                    add("bot_hands_on_bypass", "P1",
                        ("bot_hands_on_bypass", session_id, "direct_infra_cmd"), event,
                        command, extra={"sub": "infra"})
                if BOT_ITEM_DONE_RE.search(command):
                    done_events.append(event)
                lowered = command.lower()
                if "sync-board" in lowered or "sync_board" in lowered:
                    if last_sync_ts is None or event["ts"] > last_sync_ts:
                        last_sync_ts = event["ts"]
            elif event["kind"] != "write":
                hay = event.get("search_text") or ""
                if "sync-board" in hay.lower() or "sync_board" in hay.lower():
                    if last_sync_ts is None or event["ts"] > last_sync_ts:
                        last_sync_ts = event["ts"]

        if done_events:
            unsynced = [event for event in done_events
                        if last_sync_ts is None or event["ts"] > last_sync_ts]
            for event in unsynced:
                add("bot_missing_delivery_sync", "P2",
                    ("bot_missing_delivery_sync", session_id, "delivery_sync"), event,
                    event.get("command") or event.get("search_text") or "",
                    heuristic=True)

    out = []
    for group in groups.values():
        kind = group["kind"]
        count = group["count"]
        sample = group["snippet"]
        extra = group["_extra"]
        if kind == "bot_privacy_violation":
            detail = (f"public-only model {group['model']} accessed confidential repo "
                      f"{extra.get('repo')} ({count} call(s))")
        elif kind == "bot_hands_on_bypass" and extra.get("sub") == "edit":
            detail = f"direct edit of product repo file {extra.get('target')} ({count} call(s))"
        elif kind == "bot_hands_on_bypass":
            detail = f"direct infrastructure command ({count} call(s)): {sample}"
        else:
            detail = f"called bot item done without sync-board ({count} call(s))"
        item = {
            "kind": kind,
            "severity": group["severity"],
            "session_id": sanitize_snippet(group["session_id"], max_len=None),
            "timestamp": iso(group["ts"]),
            "model": sanitize_snippet(group["model"], max_len=None),
            "count": count,
            "snippet": sample,
            "samples": list(group["samples"]),
            "detail": sanitize_snippet(detail, max_len=None),
        }
        if group["heuristic"]:
            item["heuristic"] = True
        out.append(item)
    rank = {"P0": 0, "P1": 1, "P2": 2}
    out.sort(key=lambda item: (rank.get(item["severity"], 9), item["timestamp"] or "",
                               item["session_id"], item["kind"], item["detail"]))
    violation_counts = Counter(group["session_id"] for group in groups.values())
    sessions = []
    for record in session_records:
        sessions.append({
            "session_id": record["session_id"],
            "format": record["format"],
            "path": record["path"],
            "models_seen": record["models_seen"],
            "tool_calls_in_window": record["tool_calls_in_window"],
            "violations_count": violation_counts.get(record["_raw_session_id"], 0),
            "unverified_targets": record["unverified_targets"],
        })
    return out, sessions


def scan_bot_sessions(session_dirs=None, since=0.0, until=float("inf"), policy=None,
                      codes_dir=None, allow_gh=False, gh_memo=None):
    out, sessions = _scan_bot_sessions(
        session_dirs, since=since, until=until, policy=policy, codes_dir=codes_dir,
        allow_gh=allow_gh, gh_memo=gh_memo)
    return out, len(sessions)


def _red_flags(flags_out):
    return [flag for flag in flags_out if severity_of_flag(flag) in ("P0", "P1")]


def render_summary_markdown(summary, flags_out, window):
    by_severity = summary.get("flags_by_severity") or {"P0": 0, "P1": 0, "P2": 0}
    p0, p1, p2 = by_severity.get("P0", 0), by_severity.get("P1", 0), by_severity.get("P2", 0)
    status = "GREEN (0 P0, 0 P1)" if summary.get("red_flags", p0 + p1) == 0 else f"RED ({p0} P0, {p1} P1)"
    lines = [
        "# Audit summary",
        f"- Window: {window.get('since')} -> {window.get('until')}",
        f"- Dispatches: {summary.get('dispatches', 0)}",
        f"- Bot sessions scanned: {summary.get('bot_sessions_scanned', 0)}",
        f"- Flags: {p0} P0, {p1} P1, {p2} P2",
        f"- Status: {status}",
    ]
    reds = _red_flags(flags_out)
    if reds:
        lines.append("")
        for flag in reds:
            ref = flag.get("dispatch_id") or flag.get("session_id") or "-"
            ref = sanitize_snippet(ref, max_len=None)
            detail = sanitize_snippet(flag.get("detail", ""), max_len=None)
            lines.append(f"- **{severity_of_flag(flag)} {flag.get('kind')}** ({ref}): "
                         f"{detail}")
    return "\n".join(lines)


def render_alert_markdown(summary, flags_out, window):
    by_severity = summary.get("flags_by_severity") or {"P0": 0, "P1": 0, "P2": 0}
    reds = _red_flags(flags_out)
    lines = [
        "# Audit alert",
        f"- Window: {window.get('since')} -> {window.get('until')}",
        f"- Red flags: {summary.get('red_flags', len(reds))} "
        f"({by_severity.get('P0', 0)} P0, {by_severity.get('P1', 0)} P1)",
    ]
    for flag in reds:
        ref = flag.get("dispatch_id") or flag.get("session_id") or "-"
        ref = sanitize_snippet(ref, max_len=None)
        detail = sanitize_snippet(flag.get("detail", ""), max_len=None)
        lines.append(f"- **{severity_of_flag(flag)} {flag.get('kind')}** ({ref}): "
                     f"{detail}")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--since", required=True, help="commit in this repo, or ISO time")
    ap.add_argument("--until", help="commit in this repo, or ISO time (default: now)")
    ap.add_argument("--db", default=str(ORCA_DB))
    ap.add_argument("--repos-policy", default=None)
    ap.add_argument("--models-policy", default=None)
    ap.add_argument("--visibility-cache", default=None)
    ap.add_argument("--codes-dir", default=str(HOME / "codes"))
    ap.add_argument("--no-gh", action="store_true")
    ap.add_argument("--bot-sessions-dir", action="append")
    ap.add_argument("--alert-only", action="store_true")
    ap.add_argument("--summary-markdown", action="store_true")
    ap.add_argument("--fail-on-red", action="store_true")
    args = ap.parse_args(argv)
    now = time.time()
    since = to_epoch(args.since, now=now)
    until = to_epoch(args.until, now=now) if args.until else now

    dispatches, runs, msg_types, unreleased, messages = load_orca(args.db, since, until)
    conductors = attach_transcripts(dispatches, since)
    models_cfg = json.loads((REPO / "models.json").read_text()) if (REPO / "models.json").is_file() else None
    policy = load_policy(
        args.repos_policy, args.models_policy, legacy_models_cfg=models_cfg,
        visibility_cache_path=args.visibility_cache,
        repos_policy_explicit=(args.repos_policy is not None
                               or bool(os.environ.get("AGENT_FLEET_REPOS_POLICY"))),
        models_policy_explicit=(args.models_policy is not None
                                or bool(os.environ.get("AGENT_FLEET_MODELS_POLICY"))))
    allow_gh = not args.no_gh
    gh_memo = {}
    privacy_flags, privacy_unverified = flag_privacy_violation(
        dispatches, models_cfg, policy=policy, codes_dir=args.codes_dir, allow_gh=allow_gh,
        gh_memo=gh_memo)
    bot_flags, bot_sessions = _scan_bot_sessions(
        args.bot_sessions_dir, since=since, until=until, policy=policy,
        codes_dir=args.codes_dir, allow_gh=allow_gh, gh_memo=gh_memo)
    bot_privacy_unverified = sum(int(session.get("unverified_targets") or 0)
                                 for session in bot_sessions)
    policy_flags = _policy_load_error_flags(policy)
    flags_out = flags(dispatches, unreleased, messages, privacy_flags, bot_flags=bot_flags,
                      policy_flags=policy_flags)
    for d in dispatches:
        for key in ("assignee_handle", "task_spec", "start_options", "origin_ref", "task_parent_id"):
            d.pop(key, None)
    window = {"since": args.since, "until": args.until or "now",
              "since_utc": iso(since), "until_utc": iso(until)}
    summary = summarize(dispatches, conductors, msg_types, unreleased, privacy_unverified,
                        flags_out=flags_out, bot_sessions_scanned=len(bot_sessions),
                        policy_status=policy.get("policy_status"),
                        bot_privacy_unverified=bot_privacy_unverified)
    red_flags = summary["red_flags"]
    if args.alert_only:
        if red_flags == 0:
            return 0
        print(render_alert_markdown(summary, flags_out, window))
        return 2
    if args.summary_markdown:
        print(render_summary_markdown(summary, flags_out, window))
        return 2 if args.fail_on_red and red_flags > 0 else 0
    print(json.dumps({
        "window": window,
        "summary": summary,
        "flags": flags_out,
        "runs": runs,
        "conductor_sessions": conductors,
        "dispatches": dispatches,
        "bot_sessions": bot_sessions,
    }, ensure_ascii=False, indent=1, default=str))
    return 2 if args.fail_on_red and red_flags > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
