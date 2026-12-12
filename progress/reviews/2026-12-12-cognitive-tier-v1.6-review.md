# Independent Read-Only Review — Rules v1.6 Cognitive-Tier Routing & Delivery Contract (`ceo-orchestration`)

- **Date**: 2026-12-12
- **Branch**: feature branch `cognitive-tier-routing`
- **Reviewed range**: `cda5442..ddbeb07` (`main..HEAD`)
- **Reviewer**: Independent read-only Hands worker (`omp / opencode-go/deepseek-v4.1-flash`, effort `high`, dispatches `ctx_bb1cc3f86665` → `ctx_805ad8b74bfa`)
- **Verdict**: **APPROVE** (`P0: 0`, `P1: 0`)

## Review Rounds & Resolution

### Round 1 (`cda5442..4defe8a`) — `REQUEST_CHANGES`
- **P0**: None.
- **P1 #1 (`tools/model_pool.py`)**: Invalid inputs (`--cognitive-tier` without `--role`/`--task-nature`, unknown `--task-nature`, missing `profile_matrix`, unknown `--role`/`--profile`, missing `--config`) exited `1` instead of `2`, conflating CLI/config errors with `rc=1` ("no available candidates / quota exhausted").
  - **Resolved** in `ddbeb07`: all invalid inputs now emit clear errors to `stderr` and exit `2`; unit tests tightened to `assertEqual(..., 2)` with new `test_standalone_invalid_inputs_exit_2`.
- **P2 #1 / #2 / #4 resolved proactively in `ddbeb07`**:
  - Added `role_aliases` normalization in standalone `model_pool.py` + `models.example.json` so `--standalone --role research` resolves to `调研` (`brain` tier), matching `agent-fleet/tools/probe.py`.
  - Aligned private-repo gate in `tools/model_pool.py` from `== "public_only"` to `!= "all"` (fail closed on non-`all` typos) and added regression test.
  - Updated `models.example.json` `_doc` to document `profile_matrix`, `task_natures`, `role_cognitive_tier`, `role_aliases`, `brain` profile, and upgrade notes for existing `models.json` users.

### Round 2 (`4defe8a..ddbeb07`) — `APPROVE`
- **P0**: None.
- **P1**: None. All exit-code, fail-closed privacy gate, alias normalization, and lint invariants independently verified.
- **Non-blocking P2 notes tracked for future follow-up**:
  - Pre-existing (outside this diff): replace concrete example host flag in `tools/host_capacity.py` / `tools/remote_clean_check.py` with a generic `<host>` placeholder and consider adding a privacy hygiene test.
  - Align `role` JSON echo vs canonical field between standalone `model_pool.py` and `agent-fleet/tools/probe.py`, and catch `json.JSONDecodeError` cleanly with exit `2`.
  - Add unit tests for unknown `--profile` → `2` and missing `--config` → `2` (both verified manually in round 2).

## Verification Run by Reviewer
- `git status --short`: clean before and after review.
- `python3 audit/lint.py`: `ok` (exit 0).
- `python3 -m unittest discover -s tests -v`: 16 tests, `OK`.
- Live standalone & delegated smokes verified:
  - `--standalone --config models.example.json --task-nature nonsense` → exit 2 with stderr error.
  - `--standalone --config models.example.json --role research --repo public` → `profile=brain role=调研 cognitive_tier=brain(role) profile_source=matrix` (fails closed with exit 1 when no frontier candidate is logged in; never falls back to `lite`).
  - Delegated `AGENT_FLEET_DIR=<agent-fleet-worktree> python3 tools/model_pool.py --role Master --repo public --cognitive-tier hands` → matches `probe.py` (`profile=lite`, `OpenCode Go`, exit 0).
