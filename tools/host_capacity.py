#!/usr/bin/env python3
"""Check host capacity before dispatching heavy remote/local workers. Read-only.

Prefers querying a host-telemetry VictoriaMetrics endpoint (PromQL /api/v1/query)
for Linux PSI, available memory, and active agent workloads. When no endpoint is
configured or the host has no recent series, falls back to a lightweight live
probe (/proc/pressure/*, /proc/meminfo, nproc) over local procfs or SSH.

Exit codes:
  0  safe to dispatch (within thresholds)
  1  host busy / over capacity (wait or reduce concurrency)
  2  probe failed / host unreachable

Usage:
  python3 tools/host_capacity.py --host local
  python3 tools/host_capacity.py --host mtl0 [--vm-url http://...] [--json]
"""
import argparse
import json
import os
import re
import socket
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def load_vm_url(cli_url):
    if cli_url:
        return cli_url.rstrip("/")
    if env_url := os.environ.get("HOST_TELEMETRY_VM_URL"):
        return env_url.rstrip("/")
    models_path = REPO / "models.json"
    if models_path.is_file():
        try:
            data = json.loads(models_path.read_text())
            url = (data.get("telemetry") or {}).get("vm_url")
            if url:
                return str(url).rstrip("/")
        except Exception:
            pass
    return None


def vm_query(vm_url, promql, timeout=5):
    qs = urllib.parse.urlencode({"query": promql})
    req = urllib.request.Request(f"{vm_url}/api/v1/query?{qs}")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    if payload.get("status") != "success":
        return []
    return payload.get("data", {}).get("result", [])


def first_val(results):
    if not results:
        return None
    try:
        return float(results[0]["value"][1])
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def probe_victoriametrics(vm_url, host_name):
    sel = f'"host.name"="{host_name}"'
    avail = first_val(vm_query(vm_url, f'{{__name__="system.memory.usage",{sel},"system.memory.state"="available"}}'))
    limit = first_val(vm_query(vm_url, f'{{__name__="system.memory.limit",{sel}}}'))
    if avail is None and limit is None:
        return None
    cpu_psi = first_val(vm_query(vm_url, f'{{__name__="system.pressure.utilization",{sel},"system.pressure.resource"="cpu","system.pressure.type"="some"}}'))
    mem_psi = first_val(vm_query(vm_url, f'{{__name__="system.pressure.utilization",{sel},"system.pressure.resource"="memory","system.pressure.type"="full"}}'))
    io_psi = first_val(vm_query(vm_url, f'{{__name__="system.pressure.utilization",{sel},"system.pressure.resource"="io","system.pressure.type"="full"}}'))
    cpus = first_val(vm_query(vm_url, f'{{__name__="system.cpu.logical.count",{sel}}}'))
    agents = first_val(vm_query(vm_url, f'sum({{__name__="workload.count",{sel},"workload.kind"="agent","workload.state"="working"}})'))
    return {
        "source": "host-telemetry",
        "vm_url": vm_url,
        "host": host_name,
        "cpus": int(cpus) if cpus else None,
        "mem_avail_gb": round(avail / (1024 ** 3), 2) if avail is not None else None,
        "mem_total_gb": round(limit / (1024 ** 3), 2) if limit is not None else None,
        "psi_cpu_some": round(cpu_psi, 4) if cpu_psi is not None else 0.0,
        "psi_mem_full": round(mem_psi, 4) if mem_psi is not None else 0.0,
        "psi_io_full": round(io_psi, 4) if io_psi is not None else 0.0,
        "active_agents": int(agents) if agents is not None else None,
    }


LIVE_CMD = (
    "echo CPUS=$(nproc 2>/dev/null || echo 0); "
    "awk '/^(MemTotal|MemAvailable):/{print $1 $2}' /proc/meminfo 2>/dev/null; "
    "for r in cpu memory io; do "
    "  if [ -r /proc/pressure/$r ]; then "
    "    awk -v r=$r '{for(i=2;i<=NF;i++) if($i~/^avg10=/){sub(/^avg10=/,\"\",$i); print \"PSI_\"r\"_\"$1\"=\"$i}}' /proc/pressure/$r; "
    "  fi; "
    "done; "
    "echo BUILDS=$(pgrep -c -f '(^|/)(cargo|rustc|cc1|cc1plus|ld|lld)( |$)' 2>/dev/null || true)"
)


def probe_live(host):
    if host in ("local", "localhost", socket.gethostname()):
        cmd = ["sh", "-c", LIVE_CMD]
    else:
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", host, LIVE_CMD]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=12)
    except subprocess.TimeoutExpired:
        return None, f"timeout probing {host}"
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip().splitlines()
        return None, f"probe failed ({proc.returncode}): {err[-1] if err else 'unknown error'}"

    kv = {}
    for line in proc.stdout.splitlines():
        if ":" in line and line.startswith("Mem"):
            k, v = line.split(":", 1)
            kv[k] = v.strip()
        elif "=" in line:
            k, v = line.split("=", 1)
            kv[k.strip()] = v.strip()

    mem_avail_kb = float(kv.get("MemAvailable", 0))
    mem_total_kb = float(kv.get("MemTotal", 0))
    # /proc/pressure avg10 is 0..100 percentage; normalize to 0..1 fraction
    psi_cpu = float(kv.get("PSI_cpu_some", 0.0)) / 100.0
    psi_mem = float(kv.get("PSI_memory_full", 0.0)) / 100.0
    psi_io = float(kv.get("PSI_io_full", 0.0)) / 100.0
    cpus = int(kv.get("CPUS", 0)) or None
    builds = int(kv.get("BUILDS", 0))
    return {
        "source": "live-probe",
        "host": host,
        "cpus": cpus,
        "mem_avail_gb": round(mem_avail_kb / (1024 ** 2), 2),
        "mem_total_gb": round(mem_total_kb / (1024 ** 2), 2),
        "psi_cpu_some": round(psi_cpu, 4),
        "psi_mem_full": round(psi_mem, 4),
        "psi_io_full": round(psi_io, 4),
        "active_builds": builds,
    }, None


def recommend_concurrency(info):
    cpus = info.get("cpus") or 2
    avail = info.get("mem_avail_gb") or 0.0
    if cpus <= 4 or avail < 8.0:
        return {"max_build_workers": 1, "cargo_build_jobs": max(1, min(2, cpus // 2))}
    if cpus <= 8 or avail < 16.0:
        return {"max_build_workers": 2, "cargo_build_jobs": max(2, cpus // 2)}
    return {"max_build_workers": 3, "cargo_build_jobs": max(4, cpus // 2)}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--host", required=True, help="Target host ('local' or SSH/telemetry host name)")
    p.add_argument("--vm-url", help="VictoriaMetrics base URL (overrides HOST_TELEMETRY_VM_URL / models.json)")
    p.add_argument("--min-avail-gb", type=float, default=2.5, help="Minimum available memory in GiB")
    p.add_argument("--max-psi-cpu", type=float, default=0.30, help="Max CPU some PSI (0..1)")
    p.add_argument("--max-psi-mem", type=float, default=0.15, help="Max memory full PSI (0..1)")
    p.add_argument("--max-psi-io", type=float, default=0.25, help="Max IO full PSI (0..1)")
    p.add_argument("--max-builds", type=int, default=2, help="Max concurrent compiler/build processes (live-probe)")
    p.add_argument("--json", action="store_true", help="Output JSON")
    args = p.parse_args()

    host_query = socket.gethostname() if args.host == "local" else args.host
    vm_url = load_vm_url(args.vm_url)
    info = None
    vm_note = None
    if vm_url:
        try:
            info = probe_victoriametrics(vm_url, host_query)
            if info is None:
                vm_note = f"no host-telemetry series for {host_query} at {vm_url}; fell back to live-probe"
        except Exception as exc:
            vm_note = f"host-telemetry query failed ({exc}); fell back to live-probe"

    if info is None:
        info, err = probe_live(args.host)
        if err:
            out = {"ok": False, "host": args.host, "error": err}
            print(json.dumps(out, ensure_ascii=False) if args.json else f"ERROR: {err}")
            sys.exit(2)

    reasons = []
    if info.get("mem_avail_gb") is not None and info["mem_avail_gb"] < args.min_avail_gb:
        reasons.append(f"mem_avail={info['mem_avail_gb']}GiB < {args.min_avail_gb}GiB")
    if info["psi_cpu_some"] > args.max_psi_cpu:
        reasons.append(f"psi_cpu_some={info['psi_cpu_some']:.2f} > {args.max_psi_cpu:.2f}")
    if info["psi_mem_full"] > args.max_psi_mem:
        reasons.append(f"psi_mem_full={info['psi_mem_full']:.2f} > {args.max_psi_mem:.2f}")
    if info["psi_io_full"] > args.max_psi_io:
        reasons.append(f"psi_io_full={info['psi_io_full']:.2f} > {args.max_psi_io:.2f}")
    if (info.get("active_builds") or 0) >= args.max_builds:
        reasons.append(f"active_builds={info['active_builds']} >= {args.max_builds}")

    rec = recommend_concurrency(info)
    ok = len(reasons) == 0
    result = {"ok": ok, **info, "recommended": rec, "reasons": reasons}
    if vm_note:
        result["note"] = vm_note

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        status = "OK" if ok else "BUSY"
        print(
            f"{status} host={info['host']} source={info['source']} "
            f"cpus={info.get('cpus')} mem_avail={info.get('mem_avail_gb')}/{info.get('mem_total_gb')}GiB "
            f"psi(cpu/mem/io)={info['psi_cpu_some']:.2f}/{info['psi_mem_full']:.2f}/{info['psi_io_full']:.2f} "
            f"rec(max_workers={rec['max_build_workers']},CARGO_BUILD_JOBS={rec['cargo_build_jobs']})"
        )
        if vm_note:
            print(f"note: {vm_note}")
        elif info["source"] == "live-probe":
            print("note: host-telemetry VM URL not configured (set telemetry.vm_url in models.json or HOST_TELEMETRY_VM_URL)")
        for r in reasons:
            print(f"block: {r}")

    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
