#!/usr/bin/env python3
"""Read-only check of available model plans against live Orca CLI & account quotas.

Usage:
  model_pool.py [--config models.json | --standalone] [--json]
  model_pool.py [--profile <name>] (--role <role> | --task-nature <nature>) [--cognitive-tier <brain|hands>] [--repo <public|private>] [--repo-path <path>] [--json]

--cognitive-tier / --task-nature are forwarded to agent-fleet probe only when set.
--repo is forwarded only when given.

--repo-path resolves the target repo's visibility fail-closed: a matching entry
in models.json "repos" exempts it, otherwise the GitHub slug of its origin
remote is checked with `gh repo view`, and anything unverifiable counts as
private. `--repo public` against a repo that does not resolve to public exits 2.
The local path uses that visibility for candidate filtering.

Reads plan purposes/policies from models.json and probes live machine state via
`orca agent installed --json` and `orca account list --json`. Exits 1 when a
filtered query has zero available candidates.

When agent-fleet is present ($AGENT_FLEET_DIR or ~/codes/agent-fleet), this
script delegates to its tools/probe.py and forwards the query flags. Pass
--config or --standalone to force the local models.json path.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = REPO / "models.json"
DEFAULT_THRESHOLD = 95
FLEET_REL = Path("tools") / "probe.py"

GITHUB_SLUG_RE = re.compile(r"github\.com[:/]([^/\s:]+)/([^/\s]+?)(?:\.git)?/?$")
GH_TIMEOUT_S = 10

ACCOUNT_KEY_MAP = {
    "antigravity": "antigravity",
    "claude": "claude",
    "codex": "codex",
    "cursor": "cursor",
    "opencode-go": "opencodeGo",
    "opencodeGo": "opencodeGo",
    "kimi": "kimi",
    "minimax": "minimax",
    "grok": "grok",
    "zcode": "zcode",
    "muse": "muse",
}


def resolve_orca():
    env = os.environ.get("ORCA_CLI_COMMAND")
    if env:
        return env
    if os.environ.get("ORCA_DEV_REPO_ROOT") and shutil.which("orca-dev"):
        return "orca-dev"
    if shutil.which("orca-ide"):
        return "orca-ide"
    # Only use bare `orca` when inside an Orca-managed session (avoid GNOME /usr/bin/orca)
    orca_bin = shutil.which("orca")
    if orca_bin and orca_bin != "/usr/bin/orca":
        return orca_bin
    return None


def find_fleet_probe():
    """Return agent-fleet tools/probe.py if installed, else None."""
    raw = os.environ.get("AGENT_FLEET_DIR")
    base = Path(raw).expanduser() if raw else Path.home() / "codes" / "agent-fleet"
    probe_py = base / FLEET_REL
    return probe_py if probe_py.is_file() else None


def delegate_to_probe(probe_py, args):
    """Run agent-fleet probe with forwarded flags; return its exit code."""
    cmd = [sys.executable, str(probe_py)]
    if args.profile:
        cmd += ["--profile", args.profile]
    if args.role:
        cmd += ["--role", args.role]
    if args.task_nature:
        cmd += ["--task-nature", args.task_nature]
    if args.cognitive_tier:
        cmd += ["--cognitive-tier", args.cognitive_tier]
    if not (args.role or args.profile or args.task_nature or args.cognitive_tier):
        cmd.append("--all")
    if args.repo:
        cmd += ["--repo", args.repo]
    if args.repo_path:
        cmd += ["--repo-path", args.repo_path]
    if args.threshold is not None:
        cmd += ["--threshold", str(args.threshold)]
    if args.as_json:
        cmd.append("--json")
    sys.stdout.flush()
    sys.stderr.flush()
    return subprocess.run(cmd, check=False).returncode


def git_origin_slug(path):
    p = subprocess.run(["git", "-C", str(path), "remote", "get-url", "origin"],
                       capture_output=True, text=True)
    if p.returncode != 0:
        lines = [line for line in (p.stderr or p.stdout).splitlines() if line.strip()]
        return None, lines[0] if lines else f"git remote get-url origin exit {p.returncode}"
    m = GITHUB_SLUG_RE.search(p.stdout.strip())
    if not m:
        return None, f"origin is not a GitHub remote: {p.stdout.strip()}"
    return f"{m.group(1)}/{m.group(2)}", None


def gh_repo_visibility(slug):
    try:
        p = subprocess.run(["gh", "repo", "view", slug, "--json", "isPrivate,visibility"],
                           capture_output=True, text=True, timeout=GH_TIMEOUT_S)
    except FileNotFoundError:
        return None, "gh not found"
    except subprocess.TimeoutExpired:
        return None, f"gh timed out after {GH_TIMEOUT_S}s"
    if p.returncode != 0:
        lines = [line for line in (p.stderr or p.stdout).splitlines() if line.strip()]
        return None, lines[0] if lines else f"gh exit {p.returncode}"
    try:
        data = json.loads(p.stdout)
    except ValueError as e:
        return None, f"gh returned invalid json: {e}"
    if not isinstance(data, dict):
        return None, "gh returned unexpected json"
    visibility = str(data.get("visibility") or "").strip().lower()
    if not isinstance(data.get("isPrivate"), bool) and visibility not in ("public", "private", "internal"):
        return None, "gh returned no visibility"
    private = data.get("isPrivate") is True or visibility in ("private", "internal")
    return private, f"{'private' if private else 'public'} per gh"


def find_repo_entry(repos, path, slug):
    for key, entry in (repos or {}).items():
        key = str(key)
        if key.startswith("name:"):
            if key[len("name:"):] == path.name:
                return key, entry
        else:
            try:
                if Path(key).expanduser().resolve() == path:
                    return key, entry
            except (OSError, RuntimeError):
                pass
            if slug and key.lower() == slug.lower():
                return key, entry
    return None, None


def resolve_repo_visibility(repo_path, cfg):
    path = Path(repo_path).expanduser()
    if not path.is_dir():
        raise ValueError(f"--repo-path is not a directory: {path}")
    path = path.resolve()
    slug, remote_detail = git_origin_slug(path)
    key, entry = find_repo_entry(cfg.get("repos"), path, slug)
    if isinstance(entry, dict) and entry.get("allow_public_models") is True:
        visibility = str(entry.get("visibility") or "").strip().lower()
        if visibility in ("public", "private"):
            return visibility, "local_exemption", f"{key}: {entry.get('reason') or 'local exemption'}"
    if slug is None:
        return "private", "fail_closed_unverified", remote_detail
    private, gh_detail = gh_repo_visibility(slug)
    if private is None:
        return "private", "fail_closed_unverified", gh_detail
    return ("private" if private else "public"), "gh_verified", gh_detail


def run_orca_json(orca_cmd, *args):
    if not orca_cmd:
        return None, "orca CLI not found"
    try:
        p = subprocess.run([orca_cmd, *args, "--json"], capture_output=True, text=True, timeout=15)
    except Exception as e:
        return None, str(e)
    if p.returncode != 0:
        err = (p.stderr or p.stdout or "").strip().splitlines()
        return None, err[-1] if err else f"exit {p.returncode}"
    try:
        return json.loads(p.stdout), None
    except ValueError as e:
        return None, f"invalid json: {e}"


def account_state(plan, accounts_map, threshold):
    acct_key = plan.get("account_key")
    if not acct_key:
        acct_key = ACCOUNT_KEY_MAP.get(plan.get("provider") or plan.get("agent"))
    if not acct_key or not accounts_map:
        return "unknown", None, {}
    entry = accounts_map.get(acct_key)
    if not isinstance(entry, dict):
        return "unknown", None, {}
    status = entry.get("status")
    usage = {}
    for w in ("session", "weekly", "monthly"):
        val = entry.get(w)
        if isinstance(val, dict) and val.get("usedPercent") is not None:
            usage[w] = val["usedPercent"]
    if status != "ok":
        return "unavailable", entry.get("error") or status, usage
    max_pct = max(usage.values()) if usage else None
    if max_pct is not None and max_pct >= threshold:
        return "exhausted", f"usage {max_pct}% >= {threshold}%", usage
    return "ok", None, usage


def evaluate_plans(cfg, installed_agents, accounts_map, threshold):
    out = {}
    for name, plan in (cfg.get("plans") or {}).items():
        agent = plan.get("agent")
        cli_ok = (agent in installed_agents) if installed_agents is not None else True
        acct_status, acct_reason, usage = account_state(plan, accounts_map, threshold)
        reasons = []
        if not cli_ok:
            reasons.append(f"agent '{agent}' not installed")
        if acct_status == "unavailable":
            reasons.append(f"account unavailable: {acct_reason}")
        elif acct_status == "exhausted":
            reasons.append(f"quota exhausted: {acct_reason}")
        if plan.get("enabled") is False:
            reasons.append("disabled in models.json")
        out[name] = {
            "name": name,
            "agent": agent,
            "tier": plan.get("tier", "standard"),
            "purpose": plan.get("purpose", ""),
            "allowed_repos": plan.get("allowed_repos", "all"),
            "available": not reasons,
            "reasons": reasons,
            "usage": usage,
            "models": plan.get("models") or [],
        }
    return out


def format_dispatch_args(agent, model_id, effort, agents_cfg):
    if not effort:
        return f"--agent {agent} --model {model_id}"
    spec = (agents_cfg.get(agent) or {}).get("effort", "")
    if "后缀" in spec and "--effort" in spec and "不传" in spec:
        return f"--agent {agent} --model {model_id}-{effort}"
    if "传不了 effort" in spec:
        return f"--agent {agent} --model {model_id}"
    return f"--agent {agent} --model {model_id} --effort {effort}"


def resolve_role_name(cfg, routing, role_name):
    if role_name in routing:
        return role_name
    aliases = cfg.get("role_aliases") or {}
    canonical = aliases.get(role_name.lower())
    if canonical and canonical in routing:
        return canonical
    raise ValueError(f"unknown role: {role_name} (available: {', '.join(routing)})")


def resolve_candidates(cfg, plan_states, profile_name, role_name, allow_public_models):
    profiles = cfg.get("profiles") or {}
    if profile_name:
        if profile_name not in profiles:
            raise ValueError(f"unknown profile: {profile_name} (available: {', '.join(profiles) or 'none'})")
        prof = profiles[profile_name]
        allowed_tiers = set(prof.get("allowed_tiers") or [])
        routing = prof.get("routing") or cfg.get("routing") or {}
    else:
        allowed_tiers = set()
        routing = cfg.get("routing") or {}

    canonical_role = resolve_role_name(cfg, routing, role_name)

    default_effort = cfg.get("default_effort", "high")
    agents_cfg = cfg.get("agents") or {}
    candidates, skipped = [], []
    for entry in routing[canonical_role]:
        parts = [p.strip() for p in entry.split("/", 1)]
        if len(parts) != 2:
            skipped.append({"entry": entry, "reason": "invalid format (expected 'Plan / model_id')"})
            continue
        pname, model_id = parts
        pstate = plan_states.get(pname)
        if not pstate:
            skipped.append({"entry": entry, "reason": f"plan '{pname}' not defined"})
            continue
        if allowed_tiers and pstate["tier"] not in allowed_tiers:
            skipped.append({"entry": entry, "reason": f"tier '{pstate['tier']}' excluded by profile '{profile_name}'"})
            continue
        if not allow_public_models and pstate["allowed_repos"] != "all":
            skipped.append({"entry": entry,
                            "reason": f"{pstate['allowed_repos']} plan disallowed for this repo"})
            continue
        if not pstate["available"]:
            skipped.append({"entry": entry, "reason": "; ".join(pstate["reasons"])})
            continue
        m_cfg = next((m for m in pstate["models"] if m.get("id") == model_id), {})
        effort = m_cfg.get("effort", default_effort)
        candidates.append({
            "plan": pname,
            "tier": pstate["tier"],
            "agent": pstate["agent"],
            "model": model_id,
            "effort": effort,
            "usage": pstate["usage"],
            "args": format_dispatch_args(pstate["agent"], model_id, effort, agents_cfg),
        })
    return candidates, skipped, canonical_role


def resolve_routing_context(cfg, profile_name, role_name, task_nature, cognitive_tier, repo_vis):
    """Return (profile, profile_source, role, tier, tier_source, warnings). Mirrors agent-fleet probe."""
    warnings = []
    nature_tier = nature_role = None
    if task_nature:
        natures = cfg.get("task_natures") or {}
        if task_nature not in natures:
            raise ValueError(
                f"unknown task nature: {task_nature} (available: {', '.join(natures) or 'none'})"
            )
        nature = natures[task_nature] or {}
        nature_tier = nature.get("cognitive_tier")
        nature_role = nature.get("role")

    role = role_name or nature_role
    if not role:
        raise ValueError("--role or --task-nature is required")

    if cognitive_tier:
        tier, tier_source = cognitive_tier, "explicit"
        if task_nature and nature_tier and nature_tier != cognitive_tier:
            warnings.append(
                f"explicit --cognitive-tier {cognitive_tier} overrides task nature '{task_nature}' ({nature_tier})"
            )
    elif nature_tier:
        tier, tier_source = nature_tier, "task_nature"
    else:
        aliases = cfg.get("role_aliases") or {}
        canonical = aliases.get(role.lower(), role)
        role_tier = (cfg.get("role_cognitive_tier") or {}).get(canonical)
        if role_tier:
            tier, tier_source = role_tier, "role"
        else:
            tier, tier_source = None, None

    matrix = (cfg.get("profile_matrix") or {}).get(repo_vis) or {}
    if profile_name:
        profile, profile_source = profile_name, "explicit"
        m = matrix.get(tier)
        if tier and m and m != profile_name:
            warnings.append(
                f"explicit --profile {profile_name} overrides cognitive tier {tier} (matrix -> {m})"
            )
    elif tier:
        m = matrix.get(tier)
        if not m:
            raise ValueError(
                f"models.json has no profile_matrix entry for repo={repo_vis} tier={tier}; add one or pass --profile"
            )
        profile, profile_source = m, "matrix"
    else:
        profile, profile_source = None, "legacy"

    return profile, profile_source, role, tier, tier_source, warnings


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", help="models.json path (forces standalone; default: repo models.json)")
    ap.add_argument("--standalone", action="store_true", help="use local models.json even if agent-fleet is installed")
    ap.add_argument("--profile", help="profile name from models.json (e.g. pro, lite)")
    ap.add_argument("--role", help="routing role name (e.g. Master, 编码、测试、脚本)")
    ap.add_argument("--cognitive-tier", choices=("brain", "hands"), default=None,
                    help="cognitive tier axis: brain (frontier 0->1) or hands (spec-driven execution)")
    ap.add_argument("--task-nature", default=None,
                    help="task nature (e.g. research, design, implement, gathering); implies tier and default role")
    ap.add_argument("--repo", choices=("public", "private"), default=None)
    ap.add_argument("--repo-path", default=None, help="target repo path; resolves its visibility fail-closed")
    ap.add_argument("--threshold", type=int, default=None)
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args(argv)

    if args.cognitive_tier and not (args.role or args.task_nature):
        print("--cognitive-tier requires --role or --task-nature", file=sys.stderr)
        return 2

    if args.repo_path and not Path(args.repo_path).expanduser().is_dir():
        print(f"--repo-path is not a directory: {args.repo_path}", file=sys.stderr)
        return 2

    if not args.config and not args.standalone:
        probe_py = find_fleet_probe()
        if probe_py:
            return delegate_to_probe(probe_py, args)

    cfg_path = Path(args.config) if args.config else DEFAULT_CONFIG
    if not cfg_path.is_file():
        print(f"config not found: {cfg_path}", file=sys.stderr)
        return 2
    cfg = json.loads(cfg_path.read_text())

    orca = resolve_orca()
    inst_data, inst_err = run_orca_json(orca, "agent", "installed")
    acct_data, acct_err = run_orca_json(orca, "account", "list")
    installed = {a["id"] for a in (inst_data or {}).get("result", {}).get("agents", [])} if inst_data else None
    acct_res = (acct_data or {}).get("result") or {}
    accounts_map = acct_res.get("rateLimits") if isinstance(acct_res.get("rateLimits"), dict) else {}

    threshold = args.threshold if args.threshold is not None else DEFAULT_THRESHOLD
    plan_states = evaluate_plans(cfg, installed, accounts_map, threshold)
    probe_warnings = [e for e in (inst_err, acct_err) if e]

    if args.repo_path:
        try:
            repo_vis, visibility_source, visibility_detail = resolve_repo_visibility(args.repo_path, cfg)
        except ValueError as e:
            print(str(e), file=sys.stderr)
            return 2
    elif args.repo:
        repo_vis, visibility_source, visibility_detail = args.repo, "explicit_flag", "--repo flag"
    else:
        repo_vis, visibility_source, visibility_detail = (
            "public", "default_public_legacy", "no --repo/--repo-path; legacy public default")
    if args.repo == "public" and repo_vis != "public":
        print(f"conflicting repo visibility: --repo public but --repo-path {args.repo_path} resolves to "
              f"{repo_vis} ({visibility_source}: {visibility_detail})", file=sys.stderr)
        return 2
    repo_flag = args.repo or repo_vis
    if args.repo == "private":
        filter_vis, allow_public_models = "private", False
    elif args.repo == "public":
        filter_vis, allow_public_models = "public", True
    else:
        filter_vis = repo_vis
        allow_public_models = repo_vis == "public" or visibility_source == "local_exemption"

    if args.role or args.task_nature:
        try:
            profile, profile_source, role, tier, tier_source, warnings = resolve_routing_context(
                cfg, args.profile, args.role, args.task_nature, args.cognitive_tier, filter_vis
            )
            candidates, skipped, canonical_role = resolve_candidates(
                cfg, plan_states, profile, role, allow_public_models)
        except ValueError as e:
            print(str(e), file=sys.stderr)
            return 2
        payload = {
            "profile": profile,
            "profile_source": profile_source,
            "role": canonical_role,
            "cognitive_tier": tier,
            "cognitive_tier_source": tier_source,
            "task_nature": args.task_nature,
            "repo": repo_flag,
            "repo_visibility": repo_vis,
            "visibility_source": visibility_source,
            "candidates": candidates,
            "skipped": skipped,
            "routing_warnings": warnings,
            "probe_warnings": probe_warnings,
        }
        if args.as_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            header = f"profile={profile or 'default'} role={canonical_role} repo={repo_flag}"
            if tier is not None:
                header += f" cognitive_tier={tier}({tier_source})"
            if args.task_nature:
                header += f" task_nature={args.task_nature}"
            print(header)
            if candidates:
                for i, c in enumerate(candidates, 1):
                    u = f" usage={c['usage']}" if c["usage"] else ""
                    print(f"  {i}. [{c['plan']} ({c['tier']})] {c['args']}{u}")
            else:
                print("  NO AVAILABLE CANDIDATES")
            for s in skipped:
                print(f"  skip: {s['entry']} ({s['reason']})")
            for w in warnings:
                print(f"  note: {w}")
            for w in probe_warnings:
                print(f"  warn: {w}")
        return 0 if candidates else 1

    payload = {
        "installed_agents": sorted(installed) if installed is not None else None,
        "plans": plan_states,
        "profiles": list((cfg.get("profiles") or {}).keys()),
        "probe_warnings": probe_warnings,
    }
    if args.as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"installed agents: {', '.join(payload['installed_agents']) if payload['installed_agents'] is not None else 'unknown'}")
        print(f"profiles: {', '.join(payload['profiles']) or 'none'}")
        for p in plan_states.values():
            state = "OK" if p["available"] else "SKIP (" + "; ".join(p["reasons"]) + ")"
            u = f" usage={p['usage']}" if p["usage"] else ""
            print(f"  - {p['name']} [{p['tier']}, {p['agent']}, {p['allowed_repos']}]: {state}{u}")
            if p["purpose"]:
                print(f"      purpose: {p['purpose']}")
        for w in probe_warnings:
            print(f"  warn: {w}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
