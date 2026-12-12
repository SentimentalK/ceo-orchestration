# Ticket: Rules v1.6 — Cognitive-Tier Model Selection & Brain→Hands Handoff

- Status: IN REVIEW (feature branch `cognitive-tier-routing`, not merged, `v1.6` tag pending owner merge)
- Design authority: agent-fleet `progress/cognitive-tier-routing.md` (frozen blueprint: two axes,
  profile matrix, task natures, precedence, backward-compat contract, Two-Stage Handoff).

## Scope

| Area | Change |
| --- | --- |
| `VERSION` | `v1.5` → `v1.6` |
| `roles/conductor.md` | C1.11 (bare-goal Conductor is brain), C3.9 (cognitive tier per ticket, orthogonal to visibility; hands Spec one level tighter), C3.10 (Brain→Hands two-stage handoff), C4.3 (`model_pool.py --cognitive-tier/--task-nature`, no default `--profile pro`, brain never downgrades), C7.11 (plain-language delivery & objective/screenshot evidence handoff to owner/Chief Of Staff) |
| `roles/master.md` | 适用范围 2, 额度 2, R3.5 (gathering vs research), R4.4 (tier-aware selection), R4.8 (autonomous 0→1 Worker = brain) |
| `tools/model_pool.py` | Forward `--cognitive-tier` / `--task-nature` to agent-fleet probe only when set; standalone `models.json` path resolves the same matrix; legacy argv unchanged |
| `tests/test_model_pool.py` | Passthrough + standalone matrix + fail-closed tests |
| `models.example.json` | `profile_matrix`, `task_natures`, `role_cognitive_tier`, `brain` profile, new roles |
| `audit/findings.md` | F-025 |
| `AGENTS.md`, `.gitignore` | layout row; `.runtime/` ignored |

## Oracle

- `python3 audit/lint.py` → `ok`, exit 0.
- `python3 -m unittest discover -s tests -v` → all green.
- Independent read-only review `APPROVE`, zero open P0/P1, in `progress/reviews/`.

## Progress

- [x] Rule text, VERSION, findings, AGENTS.md (Conductor, `9157cd8` + C7.11 delivery evidence rule).
- [x] `tools/model_pool.py` passthrough + tests + `models.example.json` (Hands worker, `1ba583d`).
- [x] Independent review recorded (`progress/reviews/2026-12-12-cognitive-tier-v1.6-review.md`, `APPROVE`, 0 P0/P1; P1/P2 fixes in `ddbeb07`).
