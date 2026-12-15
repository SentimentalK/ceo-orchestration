"""Tests for audit/audit.py remote dispatches and mechanical flags."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from collections import defaultdict
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
AUDIT = REPO / "audit" / "audit.py"

spec = importlib.util.spec_from_file_location("audit_under_test", AUDIT)
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)

SCHEMA = """
create table runs (id text primary key, objective text, coordinator_handle text, created_at text);
create table tasks (id text primary key, task_title text, display_name text, spec text,
  status text, parent_id text);
create table dispatch_contexts (
  id text primary key, run_id text, task_id text, assignee_handle text, creator_dispatch_id text,
  status text, failure_count integer default 0, last_failure text, termination_reason text,
  depth integer default 1, dispatched_at text, completed_at text, created_at text,
  retry_of_dispatch_id text, origin_ref text);
create table worker_dispatches (dispatch_id text primary key, worktree_id text, start_options text);
create table messages (id text, run_id text, from_handle text, to_handle text, type text,
  subject text, body text, created_at text);
create table worker_terminal_resources (owner_dispatch_id text, terminal_handle text,
  release_state text, ownership_state text, retained_reason text);
"""

REMOTE_SCHEMA = """
create table remote_dispatches (
  dispatch_id text primary key, conversation_id text, run_id text, environment_id text,
  task_id text, status text, worker_state text, last_failure text, agent text,
  created_at text, updated_at text, worktree_id text);
create table remote_dispatch_attachments (
  home_run_id text, dispatch_id text primary key, task_id text, home_peer_fingerprint text,
  depth integer default 1, state text);
"""

WINDOW = (0.0, 2e9)


class AuditFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "orion.db"

    def connect(self):
        db = sqlite3.connect(self.db_path)
        db.executescript(SCHEMA)
        db.execute("insert into runs (id, objective, coordinator_handle, created_at) values "
                   "('r1', 'rules=v1.6', 'conductor', '2026-01-01 00:00:00')")
        return db

    def add_task(self, db, task_id, parent_id=None, spec="spec one", title="Task one", display="Display one"):
        db.execute("insert into tasks (id, task_title, display_name, spec, status, parent_id) "
                   "values (?, ?, ?, ?, 'completed', ?)",
                   (task_id, title, display, spec, parent_id))

    def add_dispatch(self, db, dispatch_id, task_id="t1", handle=None, creator=None,
                     status="completed", depth=1, origin_ref=None, start_options='{"worktree": "new-child"}',
                     worktree_id="repo-1::/tmp/local-wt",
                     dispatched_at="2026-01-01 00:10:00", completed_at="2026-01-01 00:40:00"):
        db.execute("insert into dispatch_contexts (id, run_id, task_id, assignee_handle, "
                   "creator_dispatch_id, status, failure_count, depth, dispatched_at, completed_at, "
                   "created_at, origin_ref) values (?, 'r1', ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)",
                   (dispatch_id, task_id, handle, creator, status, depth, dispatched_at,
                    completed_at, dispatched_at, origin_ref))
        db.execute("insert into worker_dispatches (dispatch_id, worktree_id, start_options) "
                   "values (?, ?, ?)", (dispatch_id, worktree_id, start_options))

    def seed(self, db):
        self.add_task(db, "t1")
        self.add_dispatch(db, "ctx_local")
        self.add_dispatch(db, "ctx_local2", worktree_id=None, start_options='{"worktree": "path:/tmp/from-opts"}',
                          dispatched_at="2026-01-01 00:50:00", completed_at="2026-01-01 01:30:00")

    def load(self):
        return audit.load_orca(self.db_path, *WINDOW)


class RemoteDispatchTests(AuditFixture):
    def test_missing_remote_table_is_tolerated(self):
        db = self.connect()
        self.seed(db)
        db.commit()
        db.close()

        dispatches, runs, msg_types, unreleased, messages = self.load()
        self.assertEqual(len(dispatches), 2)
        self.assertEqual({d["source"] for d in dispatches}, {"local"})
        self.assertEqual(messages, [])
        self.assertEqual(len(runs), 1)

    def remote_db(self):
        db = self.connect()
        db.executescript(REMOTE_SCHEMA)
        self.seed(db)
        return db

    def test_remote_rows_join_and_deduplicate(self):
        db = self.remote_db()
        db.execute("""insert into remote_dispatches values
            ('ctx_remote', 'conv', 'r1', 'env', 't1', 'completed', 'done', null, 'omp',
             '2026-01-01 02:00:00', '2026-01-01 02:30:00', 'repo-2::/tmp/remote-wt')""")
        db.execute("""insert into remote_dispatches values
            ('ctx_local', 'conv', 'r1', 'env', 't1', 'completed', 'done', null, 'omp',
             '2026-01-01 02:00:00', '2026-01-01 02:30:00', null)""")
        db.execute("""insert into remote_dispatch_attachments values
            ('r0', 'ctx_remote', 't1', 'peer', 2, 'succeeded')""")
        db.commit()
        db.close()

        dispatches, *_ = self.load()
        by_id = {d["dispatch_id"]: d for d in dispatches}
        self.assertEqual(len(dispatches), 3)
        self.assertEqual(by_id["ctx_local"]["source"], "local")
        remote = by_id["ctx_remote"]
        self.assertEqual(remote["source"], "remote")
        self.assertEqual(remote["title"], "Display one")
        self.assertEqual(remote["role"], "worker")
        self.assertEqual(remote["agent"], "omp")
        self.assertEqual(remote["worktree_path"], "/tmp/remote-wt")
        self.assertEqual(remote["task_spec"], "spec one")
        self.assertEqual(remote["duration_min"], 30.0)
        self.assertEqual(remote["completed_at"], "2026-01-01 02:30:00")
        self.assertEqual(by_id["ctx_local"]["worktree_path"], "/tmp/local-wt")
        self.assertEqual(by_id["ctx_local2"]["worktree_path"], "/tmp/from-opts")

    def test_remote_summary_and_transcripts(self):
        db = self.remote_db()
        db.execute("""insert into remote_dispatches values
            ('ctx_remote', 'conv', 'r1', 'env', 't1', 'completed', 'done', null, 'omp',
             '2026-01-01 02:00:00', '2026-01-01 02:30:00', null)""")
        db.commit()
        db.close()

        dispatches, runs, msg_types, unreleased, messages = self.load()
        audit.attach_transcripts(dispatches, 0)
        summary = audit.summarize(dispatches, [], msg_types, unreleased)
        self.assertEqual(summary["remote_dispatches"], 1)
        self.assertEqual(summary["no_transcript_breakdown"]["remote"], 1)
        self.assertEqual(summary["no_transcript"], 2)
        self.assertEqual(summary["no_transcript_breakdown"]["followup"], 2)
        remote = next(d for d in dispatches if d["source"] == "remote")
        self.assertIsNone(remote["transcript"])
        self.assertFalse(remote["is_followup"])
        self.assertIsNone(remote["tokens"])
        self.assertEqual(remote["model_seen"], [])

    def test_cli_output_drops_internal_fields(self):
        db = self.connect()
        self.seed(db)
        db.execute("update tasks set spec = 'spec text' where id = 't1'")
        db.commit()
        db.close()

        empty = Path(self.tmp.name) / "empty"
        empty.mkdir()
        argv = ["audit.py", "--db", str(self.db_path), "--since", "1970-01-01T00:00:00Z"]
        out = io.StringIO()
        with mock.patch.object(audit, "REPO", empty), \
                mock.patch.object(audit, "CLAUDE_DIR", empty), \
                mock.patch.object(audit, "OMP_DIR", empty), \
                mock.patch.object(audit, "CURSOR_DIR", empty), \
                mock.patch.object(audit, "AGY_DIR", empty), \
                mock.patch.object(audit, "HOME", empty), \
                mock.patch.dict(os.environ, {"AGENT_FLEET_DIR": str(empty)}), \
                mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(out):
            audit.main()
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["summary"]["dispatches"], 2)
        self.assertEqual(len(payload["dispatches"]), 2)
        for item in payload["dispatches"]:
            for key in ("assignee_handle", "task_spec", "start_options", "origin_ref", "task_parent_id"):
                self.assertNotIn(key, item)
            self.assertIn("worktree_path", item)


def dispatch(dispatch_id, depth=1, run_id="r1", task_id="t1", creator=None, retry=None,
             origin_ref=None, task_parent_id=None, **extra):
    item = {"dispatch_id": dispatch_id, "run_id": run_id, "task_id": task_id, "depth": depth,
            "creator_dispatch_id": creator, "retry_of": retry,
            "origin_ref": origin_ref, "task_parent_id": task_parent_id}
    item.update(extra)
    return item


class FlatMTaskTests(unittest.TestCase):
    def test_three_depth_one_sharing_origin_ref_reports(self):
        flags = audit.flag_flat_m_task([
            dispatch("ctx_a", task_id="t1", origin_ref="item-1"),
            dispatch("ctx_b", task_id="t2", origin_ref="item-1"),
            dispatch("ctx_c", task_id="t3", origin_ref="item-1"),
        ])
        self.assertEqual(len(flags), 1)
        self.assertEqual(flags[0]["kind"], "flat_m_task")
        self.assertEqual(flags[0]["dispatch_id"], "ctx_a")
        self.assertIn("ctx_b", flags[0]["detail"])
        self.assertIn("ctx_c", flags[0]["detail"])

    def test_three_depth_one_sharing_parent_task_reports(self):
        flags = audit.flag_flat_m_task([
            dispatch("ctx_a", task_id="t1", task_parent_id="p1"),
            dispatch("ctx_b", task_id="t2", task_parent_id="p1"),
            dispatch("ctx_c", task_id="t3", task_parent_id="p1"),
        ])
        self.assertEqual(len(flags), 1)

    def test_distinct_tasks_do_not_report(self):
        flags = audit.flag_flat_m_task([
            dispatch("ctx_a", task_id="t1"),
            dispatch("ctx_b", task_id="t2"),
            dispatch("ctx_c", task_id="t3"),
        ])
        self.assertEqual(flags, [])

    def test_child_dispatch_suppresses_flag(self):
        flags = audit.flag_flat_m_task([
            dispatch("ctx_a", task_id="t1", origin_ref="item-1"),
            dispatch("ctx_b", task_id="t2", origin_ref="item-1"),
            dispatch("ctx_c", task_id="t3", origin_ref="item-1"),
            dispatch("ctx_child", task_id="t2", depth=2, creator="ctx_a"),
        ])
        self.assertEqual(flags, [])


class MergeBeforeReviewTests(unittest.TestCase):
    def review(self, dispatch_id="ctx_review", handle="reviewer", task_id="t1", origin_ref=None,
               completed_at="2026-01-01 12:00:00", title="独立 Review", task_spec=""):
        item = dispatch(dispatch_id, task_id=task_id, origin_ref=origin_ref)
        item.update({"title": title, "task_spec": task_spec, "assignee_handle": handle,
                     "completed_at": completed_at, "status": "completed"})
        return item

    def sender(self, dispatch_id, handle, task_id="t1", origin_ref=None):
        item = dispatch(dispatch_id, task_id=task_id, origin_ref=origin_ref)
        item.update({"assignee_handle": handle, "status": "completed"})
        return item

    def message(self, message_id, body, at, from_handle="impl", msg_type="worker_done"):
        return {"id": message_id, "run_id": "r1", "type": msg_type, "body": body,
                "from_handle": from_handle, "created_at": audit.db_epoch(at)}

    def test_merge_after_same_item_review_does_not_report(self):
        flags = audit.flag_merge_before_review(
            [self.sender("ctx_impl", "impl", origin_ref="item-a"),
             self.review(task_id="t1", origin_ref="item-a")],
            [self.message("msg1", "merged into main", "2026-01-01 13:00:00")],
        )
        self.assertEqual(flags, [])

    def test_merge_before_same_item_review_reports(self):
        flags = audit.flag_merge_before_review(
            [self.sender("ctx_impl", "impl", origin_ref="item-a"),
             self.review(origin_ref="item-a")],
            [self.message("msg1", "merged into main", "2026-01-01 11:00:00")],
        )
        self.assertEqual(len(flags), 1)
        self.assertEqual(flags[0]["kind"], "merge_before_review")
        self.assertEqual(flags[0]["dispatch_id"], "ctx_impl")
        self.assertIn("msg1", flags[0]["detail"])
        self.assertIn("ctx_review", flags[0]["detail"])

    def test_second_unreviewed_item_in_same_run_reports(self):
        dispatches = [
            self.sender("ctx_impl_a", "impl-a", origin_ref="item-a"),
            self.review("ctx_review_a", handle="reviewer-a", origin_ref="item-a"),
            self.sender("ctx_impl_b", "impl-b", origin_ref="item-b"),
        ]
        messages = [
            self.message("msg_a", "merged into main", "2026-01-01 13:00:00", from_handle="impl-a"),
            self.message("msg_b", "merged into main", "2026-01-01 14:00:00", from_handle="impl-b"),
        ]
        flags = audit.flag_merge_before_review(dispatches, messages)
        self.assertEqual(len(flags), 1)
        self.assertEqual(flags[0]["dispatch_id"], "ctx_impl_b")
        self.assertIn("msg_b", flags[0]["detail"])
        self.assertIn("no review dispatch", flags[0]["detail"])

    def test_message_without_sender_dispatch_is_skipped(self):
        flags = audit.flag_merge_before_review(
            [self.review()],
            [self.message("msg1", "merged into main", "2026-01-01 13:00:00", from_handle="ghost")],
        )
        self.assertEqual(flags, [])

    def test_review_match_ignores_task_spec(self):
        review = self.review(title="Task", task_spec="please review this code")
        flags = audit.flag_merge_before_review(
            [self.sender("ctx_impl", "impl"), review],
            [self.message("msg1", "merged into main", "2026-01-01 13:00:00")],
        )
        self.assertEqual(len(flags), 1)

    def test_origin_main_mention_counts_as_merge(self):
        flags = audit.flag_merge_before_review(
            [self.sender("ctx_impl", "impl"), self.review()],
            [self.message("msg1", "pushed to origin/main", "2026-01-01 11:00:00")],
        )
        self.assertEqual(len(flags), 1)


class LeftoverWorktreeTests(unittest.TestCase):
    def test_completed_dispatch_with_existing_path_reports(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "wt"
            path.mkdir()
            item = dispatch("ctx_w", status="completed", worktree_path=str(path),
                            start_options={"worktree": "new-child"})
            flags = audit.flag_leftover_worktree([item], [])
            self.assertEqual(len(flags), 1)
            self.assertEqual(flags[0]["kind"], "leftover_worktree")
            self.assertEqual(flags[0]["detail"], str(path))

    def test_missing_path_does_not_report(self):
        item = dispatch("ctx_w", status="completed", worktree_path="/nonexistent/worktree",
                        start_options={"worktree": "new-top-level"})
        self.assertEqual(audit.flag_leftover_worktree([item], []), [])

    def test_held_terminal_does_not_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "wt"
            path.mkdir()
            item = dispatch("ctx_w", status="completed", worktree_path=str(path),
                            start_options={"worktree": "new-child"})
            held = [{"owner_dispatch_id": "ctx_w", "release_state": "not_requested",
                     "ownership_state": "owned", "retained_reason": None}]
            self.assertEqual(audit.flag_leftover_worktree([item], held), [])

    def test_reused_worktree_does_not_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "wt"
            path.mkdir()
            item = dispatch("ctx_w", status="completed", worktree_path=str(path),
                            start_options={"worktree": "current"})
            self.assertEqual(audit.flag_leftover_worktree([item], []), [])


class PrivacyViolationTests(unittest.TestCase):
    CFG = {
        "plans": {"Cheap": {"agent": "cheap", "allowed_repos": "public_only",
                            "models": [{"id": "cheap-1"}]}},
        "repos": {
            "name:exempt": {"visibility": "private", "allow_public_models": True},
            "name:plain": {"visibility": "private"},
            "public/demo": {"visibility": "public"},
            "name:missing": {},
        },
    }

    def item(self, dispatch_id, model="cheap-1", agent="cheap", repo=None, path=None):
        return {"dispatch_id": dispatch_id, "model_effective": model, "model_requested": None,
                "agent": agent, "start_options": {"repo": repo} if repo else {},
                "worktree_path": path}

    def test_unexempted_private_repo_reports(self):
        flags, unverified = audit.flag_privacy_violation(
            [self.item("ctx_1", repo="name:plain")], self.CFG)
        self.assertEqual(len(flags), 1)
        self.assertEqual(flags[0]["kind"], "privacy_violation")
        self.assertIn("cheap-1", flags[0]["detail"])
        self.assertIn("name:plain", flags[0]["detail"])
        self.assertEqual(unverified, 0)

    def test_exempted_private_repo_does_not_report(self):
        flags, _ = audit.flag_privacy_violation([self.item("ctx_1", repo="name:exempt")], self.CFG)
        self.assertEqual(flags, [])

    def test_exemption_requires_valid_private_visibility(self):
        cfg = {
            "plans": self.CFG["plans"],
            "repos": {
                "name:noviz": {"allow_public_models": True},
                "name:bad": {"visibility": "unknown", "allow_public_models": True},
            },
        }
        for repo in ("name:noviz", "name:bad"):
            flags, unverified = audit.flag_privacy_violation(
                [self.item("ctx_1", repo=repo)], cfg)
            self.assertEqual(len(flags), 1, repo)
            self.assertEqual(unverified, 0)

    def test_public_repo_without_exemption_does_not_report(self):
        flags, _ = audit.flag_privacy_violation([self.item("ctx_1", repo="public/demo")], self.CFG)
        self.assertEqual(flags, [])

    def test_entry_without_visibility_fields_is_private(self):
        flags, _ = audit.flag_privacy_violation([self.item("ctx_1", repo="name:missing")], self.CFG)
        self.assertEqual(len(flags), 1)

    def test_unknown_repo_counts_as_unverified(self):
        flags, unverified = audit.flag_privacy_violation(
            [self.item("ctx_1", repo="unknown/repo")], self.CFG)
        self.assertEqual(flags, [])
        self.assertEqual(unverified, 1)

    def test_agent_used_when_model_is_none(self):
        flags, _ = audit.flag_privacy_violation(
            [self.item("ctx_1", model=None, repo="name:plain")], self.CFG)
        self.assertEqual(len(flags), 1)
        self.assertIn("cheap", flags[0]["detail"])

    def test_other_model_is_ignored(self):
        flags, unverified = audit.flag_privacy_violation(
            [self.item("ctx_1", model="other-1", repo="unknown/repo")], self.CFG)
        self.assertEqual(flags, [])
        self.assertEqual(unverified, 0)

    def test_child_worktree_path_matches_parent_repo_name(self):
        flags, _ = audit.flag_privacy_violation(
            [self.item("ctx_1", repo=None, path="/work/plain/child")], self.CFG)
        self.assertEqual(len(flags), 1)
        self.assertIn("name:plain", flags[0]["detail"])

    def test_missing_models_config_is_skipped(self):
        flags, unverified = audit.flag_privacy_violation(
            [self.item("ctx_1", repo="name:plain")], None)
        self.assertEqual(flags, [])
        self.assertEqual(unverified, 0)


def write_fixture(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class PolicySSOTTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def make_policy(self, repos_yaml, models_yaml, cache=None, legacy=None):
        repos = write_fixture(self.root / "repos.local.yaml", repos_yaml)
        models = write_fixture(self.root / "models.yaml", models_yaml)
        cache_path = self.root / "visibility-cache.json"
        if cache is not None:
            write_fixture(cache_path, json.dumps(cache))
        return audit.load_policy(
            repos_policy_path=repos,
            models_policy_path=models,
            legacy_models_cfg=legacy,
            visibility_cache_path=cache_path,
        )

    def test_load_policy_uses_yaml_ssot_and_visibility_cache(self):
        policy = self.make_policy(
            "\n".join([
                "repos:",
                "  acme/PublicRepo:",
                "    visibility: public",
                "  acme/ExemptPrivate:",
                "    visibility: private",
                "    allow_public_models: true",
                "  acme/PrivateRepo:",
                "    visibility: private",
                "",
            ]),
            "\n".join([
                "plans:",
                "  Cheap:",
                "    agent: cheap",
                "    allowed_repos: public_only",
                "    models:",
                "      - id: cheap-yaml",
                "  All:",
                "    agent: pro",
                "    allowed_repos: all",
                "    models:",
                "      - id: all-yaml",
                "",
            ]),
            cache={
                "acme/CachePrivate": {"is_private": True},
                "acme/CachePublic": False,
            },
            legacy={
                "plans": {
                    "Legacy": {"agent": "legacy", "allowed_repos": "public_only",
                               "models": [{"id": "cheap-legacy"}]},
                    "LegacyAll": {"allowed_repos": "all",
                                  "models": [{"id": "all-legacy"}]},
                },
                "repos": {
                    "acme/LegacyPrivate": {"visibility": "private", "allow_public_models": True},
                    "acme/PrivateRepo": {"visibility": "public"},
                },
            },
        )
        self.assertEqual(policy["public_models"], {"cheap-yaml"})
        self.assertEqual(policy["all_repo_models"], {"all-yaml"})
        self.assertEqual(policy["public_agents"], {"cheap"})
        self.assertEqual(policy["repos"]["acme/PrivateRepo"]["visibility"], "private")
        self.assertNotIn("acme/LegacyPrivate", policy["repos"])
        self.assertEqual(policy["visibility_cache"],
                         {"acme/cacheprivate": True, "acme/cachepublic": False})
        self.assertEqual(policy["policy_status"]["repos_policy"], "ok")
        self.assertEqual(policy["policy_status"]["models_policy"], "ok")
        self.assertEqual(policy["policy_status"]["visibility_cache"], "ok")

    def test_legacy_plans_fallback_only_for_missing_default_models_policy(self):
        fleet_missing = self.root / "fleet-missing"
        fleet_yaml = self.root / "fleet-yaml"
        legacy = {
            "plans": {
                "Legacy": {"agent": "legacy", "allowed_repos": "typo",
                           "models": [{"id": "cheap-legacy"}]},
                "LegacyAll": {"allowed_repos": "all", "models": ["all-legacy"]},
            },
            "repos": {
                "name:legacy_exempt": {"visibility": "private", "allow_public_models": True},
            },
        }
        with mock.patch.dict(os.environ, {"AGENT_FLEET_DIR": str(fleet_missing)}):
            policy = audit.load_policy(legacy_models_cfg=legacy)
        self.assertEqual(policy["public_models"], {"cheap-legacy"})
        self.assertEqual(policy["all_repo_models"], {"all-legacy"})
        self.assertEqual(policy["public_agents"], {"legacy"})
        self.assertEqual(policy["repos"], {})
        self.assertEqual(policy["policy_status"]["repos_policy"], "missing")
        self.assertEqual(policy["policy_status"]["models_policy"], "missing")
        self.assertEqual(policy["policy_explicit"],
                         {"repos_policy": False, "models_policy": False})

        write_fixture(fleet_yaml / "policy" / "repos.local.yaml", "repos: {}\n")
        write_fixture(
            fleet_yaml / "policy" / "models.yaml",
            "\n".join([
                "plans:",
                "  Yaml:",
                "    agent: yaml-agent",
                "    allowed_repos: public_only",
                "    models:",
                "      - id: cheap-yaml",
                "",
            ]),
        )
        with mock.patch.dict(os.environ, {"AGENT_FLEET_DIR": str(fleet_yaml)}):
            policy = audit.load_policy(legacy_models_cfg=legacy)
        self.assertEqual(policy["public_models"], {"cheap-yaml"})
        self.assertEqual(policy["public_agents"], {"yaml-agent"})
        self.assertEqual(policy["repos"], {})
        self.assertEqual(policy["policy_status"]["models_policy"], "ok")

        missing_repos = self.root / "missing-repos.yaml"
        missing_models = self.root / "missing-models.yaml"
        policy = audit.load_policy(
            repos_policy_path=missing_repos, models_policy_path=missing_models,
            legacy_models_cfg=legacy, visibility_cache_path=self.root / "missing-cache.json")
        self.assertEqual(policy["public_models"], set())
        self.assertEqual(policy["all_repo_models"], set())
        self.assertEqual(policy["repos"], {})
        self.assertEqual(policy["policy_status"]["models_policy"], "missing")
        self.assertEqual(policy["policy_explicit"],
                         {"repos_policy": True, "models_policy": True})

    def test_plan_parsing_fail_closed_and_yaml_unavailable(self):
        repos = write_fixture(self.root / "repos.local.yaml", "repos: {}\n")
        models = write_fixture(
            self.root / "models.yaml",
            "\n".join([
                "plans:",
                "  Missing:",
                "    agent: agent-missing",
                "    models:",
                "      - id: model-missing",
                "  Empty:",
                "    agent: agent-empty",
                "    allowed_repos: \"\"",
                "    models:",
                "      - id: model-empty",
                "  Typo:",
                "    agent: agent-typo",
                "    allowed_repos: private",
                "    models:",
                "      - id: model-typo",
                "  Public:",
                "    agent: agent-public",
                "    allowed_repos: public_only",
                "    models:",
                "      - id: model-public",
                "  All:",
                "    agent: agent-all",
                "    allowed_repos: all",
                "    models:",
                "      - id: model-all",
                "",
            ]),
        )
        cache = self.root / "missing-cache.json"
        policy = audit.load_policy(repos, models, visibility_cache_path=cache)
        self.assertEqual(policy["public_models"],
                         {"model-missing", "model-empty", "model-typo", "model-public"})
        self.assertEqual(policy["all_repo_models"], {"model-all"})
        self.assertEqual(policy["public_agents"],
                         {"agent-missing", "agent-empty", "agent-typo", "agent-public"})
        self.assertNotIn("agent-all", policy["public_agents"])

        with mock.patch.object(audit, "yaml", None):
            policy = audit.load_policy(repos, models, visibility_cache_path=cache)
        self.assertEqual(policy["public_models"], set())
        self.assertEqual(policy["all_repo_models"], set())
        self.assertEqual(policy["repos"], {})
        self.assertEqual(policy["policy_status"]["repos_policy"], "pyyaml_unavailable")
        self.assertEqual(policy["policy_status"]["models_policy"], "pyyaml_unavailable")
        errors = audit._policy_load_error_flags(policy)
        self.assertEqual(len(errors), 2)
        self.assertTrue(all(flag["severity"] == "P1" for flag in errors))

    def test_allow_public_models_requires_valid_private_visibility(self):
        policy = {
            "public_models": {"cheap-1"},
            "public_agents": set(),
            "all_repo_models": set(),
            "repos": {
                "name:valid": {"visibility": "private", "allow_public_models": True},
                "name:noviz": {"allow_public_models": True},
                "name:bad": {"visibility": "internal", "allow_public_models": True},
                "name:public": {"visibility": "public", "allow_public_models": True},
            },
            "visibility_cache": {},
        }
        self.assertEqual(audit.classify_repo(["name:valid"], policy),
                         ("exempt_private", "name:valid"))
        self.assertEqual(audit.classify_repo(["name:public"], policy),
                         ("public", "name:public"))
        for key in ("name:noviz", "name:bad"):
            self.assertEqual(audit.classify_repo([key], policy),
                             ("confidential_private", key))

    def test_relative_file_path_does_not_call_gh(self):
        policy = {
            "public_models": set(),
            "all_repo_models": set(),
            "public_agents": set(),
            "repos": {},
            "visibility_cache": {},
        }
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            raise AssertionError(cmd)

        with mock.patch.object(audit.subprocess, "run", side_effect=fake_run):
            self.assertEqual(
                audit.classify_repo(["src/app.py"], policy, codes_dir=self.root / "empty",
                                    allow_gh=True),
                ("unknown", None),
            )
        self.assertEqual(calls, [])

    def test_missing_or_corrupt_repos_policy_fails_closed(self):
        models_yaml = "\n".join([
            "plans:",
            "  Cheap:",
            "    allowed_repos: public_only",
            "    models:",
            "      - id: cheap-1",
            "",
        ])
        missing = self.root / "missing-repos.yaml"
        models = write_fixture(self.root / "models.yaml", models_yaml)
        missing_cache = self.root / "missing-cache.json"
        policy = audit.load_policy(
            repos_policy_path=missing,
            models_policy_path=models,
            legacy_models_cfg=None,
            visibility_cache_path=missing_cache,
        )
        self.assertEqual(policy["repos"], {})
        self.assertEqual(policy["policy_status"]["repos_policy"], "missing")
        self.assertEqual(audit.classify_repo(["name:PrivateNotes"], policy), ("unknown", None))

        corrupt = write_fixture(self.root / "repos.local.yaml", "repos: [broken\n")
        policy = audit.load_policy(
            repos_policy_path=corrupt,
            models_policy_path=models,
            legacy_models_cfg=None,
            visibility_cache_path=missing_cache,
        )
        self.assertEqual(policy["repos"], {})
        self.assertEqual(policy["policy_status"]["repos_policy"], "parse_error")
        self.assertEqual(audit.classify_repo(["name:PrivateNotes"], policy), ("unknown", None))

        flags, unverified = audit.flag_privacy_violation(
            [{"dispatch_id": "ctx_1", "model_effective": "cheap-1", "model_requested": None,
              "agent": "cheap", "start_options": {"repo": "name:PrivateNotes"},
              "worktree_path": None}],
            None, policy=policy)
        self.assertEqual(flags, [])
        self.assertEqual(unverified, 1)

    def test_flag_privacy_violation_uses_policy_classification(self):
        policy = self.make_policy(
            "\n".join([
                "repos:",
                "  acme/PublicRepo:",
                "    visibility: public",
                "  acme/ExemptPrivate:",
                "    visibility: private",
                "    allow_public_models: true",
                "  acme/PrivateRepo:",
                "    visibility: private",
                "",
            ]),
            "\n".join([
                "plans:",
                "  Cheap:",
                "    agent: cheap",
                "    allowed_repos: public_only",
                "    models:",
                "      - id: cheap-1",
                "  All:",
                "    agent: pro",
                "    allowed_repos: all",
                "    models:",
                "      - id: all-1",
                "",
            ]),
            cache={"acme/CachePrivate": {"is_private": True}},
        )

        def item(dispatch_id, model, repo):
            return {"dispatch_id": dispatch_id, "model_effective": model, "model_requested": None,
                    "agent": "cheap" if model == "cheap-1" else "pro",
                    "start_options": {"repo": repo}, "worktree_path": None}

        for repo, expected_flags, expected_unverified, expected_key in (
            ("acme/PublicRepo", 0, 0, None),
            ("acme/ExemptPrivate", 0, 0, None),
            ("acme/PrivateRepo", 1, 0, "acme/PrivateRepo"),
            ("acme/Unknown", 0, 1, None),
            ("name:CachePrivate", 1, 0, "acme/cacheprivate"),
        ):
            flags, unverified = audit.flag_privacy_violation(
                [item("ctx_1", "cheap-1", repo)], None, policy=policy)
            self.assertEqual(len(flags), expected_flags, repo)
            self.assertEqual(unverified, expected_unverified, repo)
            if flags:
                self.assertEqual(flags[0]["kind"], "privacy_violation")
                self.assertEqual(flags[0]["severity"], "P0")
                self.assertIn("cheap-1", flags[0]["detail"])
                self.assertIn(expected_key, flags[0]["detail"])

        flags, unverified = audit.flag_privacy_violation(
            [item("ctx_2", "all-1", "acme/PrivateRepo"),
             item("ctx_3", "opencode-go/deepseek-v4", "acme/PrivateRepo")],
            None, policy=policy)
        self.assertEqual(unverified, 0)
        self.assertEqual([flag["dispatch_id"] for flag in flags], ["ctx_3"])
        self.assertTrue(audit.is_public_only_model("opencode-go/deepseek-v4", None, policy))
        self.assertTrue(audit.is_public_only_model(None, "cheap", policy))

    def test_classify_repo_git_origin_and_gh_fallback_memoized(self):
        codes_dir = self.root / "codes"
        (codes_dir / "PrivateNotes" / ".git").mkdir(parents=True)

        def fake_run(cmd, **kwargs):
            if cmd[0] == "git":
                return mock.Mock(returncode=0, stdout="git@github.com:Acme/PrivateNotes.git\n", stderr="")
            if cmd[0] == "gh":
                return mock.Mock(returncode=0,
                                 stdout=json.dumps({"isPrivate": False, "visibility": "public"}),
                                 stderr="")
            raise AssertionError(cmd)

        policy = {
            "public_models": {"cheap-1"},
            "all_repo_models": set(),
            "public_agents": {"cheap"},
            "repos": {"acme/privatenotes": {"visibility": "private"}},
            "visibility_cache": {},
        }
        with mock.patch.object(audit.subprocess, "run", side_effect=fake_run) as run:
            self.assertEqual(
                audit.classify_repo(["name:PrivateNotes"], policy, codes_dir=codes_dir),
                ("confidential_private", "acme/privatenotes"),
            )
            self.assertNotIn("gh", [call.args[0][0] for call in run.call_args_list])
            self.assertTrue(any(call.kwargs.get("timeout") == 5
                                for call in run.call_args_list if call.args[0][0] == "git"))

        public_policy = {
            "public_models": {"cheap-1"},
            "all_repo_models": set(),
            "public_agents": {"cheap"},
            "repos": {},
            "visibility_cache": {},
        }
        memo = {}
        with mock.patch.object(audit.subprocess, "run", side_effect=fake_run) as run:
            first = audit.classify_repo(["acme/GhostRepo"], public_policy,
                                        allow_gh=True, gh_memo=memo)
            second = audit.classify_repo(["acme/ghostrepo"], public_policy,
                                         allow_gh=True, gh_memo=memo)
            self.assertEqual(first, ("public", "acme/ghostrepo"))
            self.assertEqual(second, ("public", "acme/ghostrepo"))
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[0][0], "gh")
            self.assertEqual(audit.classify_repo(["acme/GhostRepo"], public_policy,
                                                 allow_gh=False), ("unknown", None))

    def test_model_matching_respects_provider_boundaries(self):
        policy = {
            "all_repo_models": {"providerA/gpt-x"},
            "public_models": {"providerB/gpt-x"},
            "public_agents": set(),
        }
        self.assertTrue(audit.is_public_only_model("providerB/gpt-x", None, policy))
        self.assertFalse(audit.is_public_only_model("providerA/gpt-x", None, policy))
        bare_policy = {
            "all_repo_models": set(),
            "public_models": {"providerB/gpt-x"},
            "public_agents": set(),
        }
        self.assertTrue(audit.is_public_only_model("gpt-x", None, bare_policy))

    def test_classify_repo_multiple_targets_returns_highest_risk(self):
        repos = write_fixture(
            self.root / "multi-repos.local.yaml",
            "\n".join([
                "repos:",
                "  \"name:PublicRepo\":",
                "    visibility: public",
                "  \"name:PrivateRepo\":",
                "    visibility: private",
                "",
            ]),
        )
        models = write_fixture(self.root / "multi-models.yaml", "plans: {}\n")
        policy = audit.load_policy(repos, models,
                                   visibility_cache_path=self.root / "multi-cache.json")
        public_path = str(self.root / "codes" / "PublicRepo" / "a.txt")
        private_path = str(self.root / "codes" / "PrivateRepo" / "b.txt")
        unknown_path = str(self.root / "codes" / "UnknownRepo" / "c.txt")
        self.assertEqual(
            audit.classify_repo([public_path, private_path], policy),
            ("confidential_private", "name:PrivateRepo"),
        )
        self.assertEqual(
            audit.classify_repo([public_path, unknown_path], policy),
            ("unknown", None),
        )
        self.assertEqual(
            audit.classify_repo(["name:PublicRepo", "/work/PublicRepo/child"], policy),
            ("public", "name:PublicRepo"),
        )

    def test_classify_repo_does_not_union_distinct_targets_by_leaf(self):
        repos = write_fixture(
            self.root / "leaf-repos.local.yaml",
            "\n".join([
                "repos:",
                "  \"name:PublicRepo\":",
                "    visibility: public",
                "  \"name:PrivateRepo\":",
                "    visibility: private",
                "",
            ]),
        )
        models = write_fixture(self.root / "leaf-models.yaml", "plans: {}\n")
        policy = audit.load_policy(repos, models,
                                   visibility_cache_path=self.root / "leaf-cache.json")
        public_leaf = "/x/codes/PublicRepo/a.txt"
        private_leaf = "/x/codes/PrivateRepo/a.txt"
        result = audit.classify_repo([public_leaf, private_leaf], policy)
        self.assertEqual(result[0], "confidential_private")
        self.assertIn("PrivateRepo", result[1])
        reversed_result = audit.classify_repo([private_leaf, public_leaf], policy)
        self.assertEqual(reversed_result[0], "confidential_private")
        self.assertIn("PrivateRepo", reversed_result[1])
        src_result = audit.classify_repo(
            ["/x/codes/PublicRepo/src/app.py", "/x/codes/PrivateRepo/src/app.py"], policy)
        self.assertEqual(src_result[0], "confidential_private")
        self.assertIn("PrivateRepo", src_result[1])

    def test_malformed_plan_containers_fail_closed(self):
        repos = write_fixture(self.root / "bad-container-repos.local.yaml", "repos: {}\n")
        for filename, content in (
            ("bad-plans-scalar.yaml", "plans: 5\n"),
            ("bad-plans-entry.yaml", "plans:\n  Bad: 5\n"),
        ):
            models = write_fixture(self.root / filename, content)
            policy = audit.load_policy(
                repos, models, visibility_cache_path=self.root / "bad-container-cache.json")
            self.assertEqual(policy["public_models"], set(), filename)
            self.assertEqual(policy["public_agents"], set(), filename)
            self.assertEqual(policy["all_repo_models"], set(), filename)
            self.assertEqual(policy["policy_status"]["models_policy"], "parse_error", filename)
            errors = audit._policy_load_error_flags(policy)
            self.assertEqual(len(errors), 1, filename)
            self.assertEqual(errors[0]["kind"], "policy_load_error")
            self.assertEqual(errors[0]["severity"], "P1")
            self.assertEqual(errors[0]["policy"], "models_policy")

    def test_malformed_plan_models_scalar_fails_closed(self):
        repos = write_fixture(self.root / "bad-plan-repos.local.yaml", "repos: {}\n")
        models = write_fixture(
            self.root / "bad-plan-models.yaml",
            "\n".join([
                "plans:",
                "  Good:",
                "    agent: cheap",
                "    allowed_repos: public_only",
                "    models:",
                "      - id: cheap-1",
                "  Bad:",
                "    agent: bad",
                "    models: 5",
                "",
            ]),
        )
        policy = audit.load_policy(
            repos, models, visibility_cache_path=self.root / "bad-plan-cache.json")
        self.assertEqual(policy["public_models"], set())
        self.assertEqual(policy["public_agents"], set())
        self.assertEqual(policy["all_repo_models"], set())
        self.assertEqual(policy["policy_status"]["models_policy"], "parse_error")
        errors = audit._policy_load_error_flags(policy)
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["kind"], "policy_load_error")
        self.assertEqual(errors[0]["severity"], "P1")
        self.assertEqual(errors[0]["policy"], "models_policy")


class BotAuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.sessions = self.root / "sessions"
        self.sessions.mkdir()
        self.empty = self.root / "empty"
        self.empty.mkdir()
        self.repos_path = write_fixture(
            self.root / "repos.local.yaml",
            "\n".join([
                "repos:",
                "  \"name:PrivateNotes\":",
                "    visibility: private",
                "  \"name:LifeOS\":",
                "    visibility: private",
                "  \"name:PublicRepo\":",
                "    visibility: public",
                "  \"name:ExemptPrivate\":",
                "    visibility: private",
                "    allow_public_models: true",
                "  acme/CachePrivate:",
                "    visibility: private",
                "",
            ]),
        )
        self.models_path = write_fixture(
            self.root / "models.yaml",
            "\n".join([
                "plans:",
                "  Cheap:",
                "    agent: cheap",
                "    allowed_repos: public_only",
                "    models:",
                "      - id: cheap-1",
                "  All:",
                "    agent: pro",
                "    allowed_repos: all",
                "    models:",
                "      - id: all-1",
                "",
            ]),
        )
        self.cache_path = self.root / "cache.json"
        self.policy = audit.load_policy(
            self.repos_path, self.models_path, legacy_models_cfg=None,
            visibility_cache_path=self.cache_path)
        self.private_file = self.root / "codes" / "PrivateNotes" / "notes.txt"
        self.private_file2 = self.root / "codes" / "PrivateNotes" / "more.txt"
        self.public_file = self.root / "codes" / "PublicRepo" / "public.txt"
        self.exempt_file = self.root / "codes" / "ExemptPrivate" / "secret.txt"
        self.product_file = self.root / "codes" / "Product" / "src" / "app.py"
        self.product_file2 = self.root / "orca" / "workspaces" / "Product" / "src" / "b.py"

    def omp_file(self, name, records):
        rows = []
        for ts, model, content in records:
            rows.append({
                "type": "message",
                "timestamp": ts,
                "message": {"role": "assistant", "model": model, "content": content},
            })
        return write_fixture(self.sessions / name,
                             "\n".join(json.dumps(row) for row in rows) + "\n")

    def agy_file(self, name, responses):
        rows = []
        for ts, model, tool_calls in responses:
            rows.append({"type": "PLANNER_RESPONSE", "created_at": ts, "model": model,
                         "tool_calls": tool_calls})
        return write_fixture(self.sessions / name,
                             "\n".join(json.dumps(row) for row in rows) + "\n")

    def scan(self):
        return audit.scan_bot_sessions(
            [str(self.sessions)], since=0, until=4e9, policy=self.policy,
            codes_dir=self.empty, allow_gh=False)

    def test_bot_privacy_omp_and_antigravity_with_safe_cases(self):
        self.omp_file("omp-private.jsonl", [
            ("2026-01-01T00:00:01Z", "cheap-1", [
                {"type": "toolCall", "name": "bash",
                 "arguments": {"command": f"TOKEN=topsecret cat {self.private_file}"}}]),
            ("2026-01-01T00:00:02Z", "cheap-1", [
                {"type": "toolCall", "name": "read", "arguments": {"path": str(self.private_file)}}]),
            ("2026-01-01T00:00:03Z", "cheap-1", [
                {"type": "toolCall", "name": "write",
                 "arguments": {"path": str(self.private_file2), "content": "x"}}]),
            ("2026-01-01T00:00:04Z", "cheap-1", [
                {"type": "toolCall", "name": "edit",
                 "arguments": {"input": f"@@:open {self.private_file}\n@@:end"}}]),
        ])
        self.agy_file("agy-private.jsonl", [
            ("2026-01-01T00:00:05Z", "cheap-1", [
                {"name": "read_file", "args": {"Path": json.dumps(str(self.private_file))}},
                {"name": "run_command", "args": {"command": f"cat {self.private_file}"}},
            ]),
        ])
        self.omp_file("omp-safe.jsonl", [
            ("2026-01-01T00:00:06Z", "all-1", [
                {"type": "toolCall", "name": "read", "arguments": {"path": str(self.private_file)}}]),
            ("2026-01-01T00:00:07Z", "cheap-1", [
                {"type": "toolCall", "name": "read", "arguments": {"path": str(self.public_file)}}]),
            ("2026-01-01T00:00:08Z", "cheap-1", [
                {"type": "toolCall", "name": "read", "arguments": {"path": str(self.exempt_file)}}]),
        ])
        findings, scanned = self.scan()
        self.assertEqual(scanned, 3)
        privacy = [item for item in findings if item["kind"] == "bot_privacy_violation"]
        self.assertEqual(len(privacy), 2)
        by_session = {item["session_id"]: item for item in privacy}
        self.assertEqual(by_session["omp-private"]["severity"], "P0")
        self.assertEqual(by_session["omp-private"]["count"], 4)
        self.assertEqual(by_session["omp-private"]["model"], "cheap-1")
        self.assertIn("PrivateNotes", by_session["omp-private"]["detail"])
        self.assertNotIn("topsecret", json.dumps(by_session["omp-private"]))
        self.assertIn("<REDACTED>", by_session["omp-private"]["snippet"])
        self.assertNotIn("omp-safe", by_session)
        self.assertEqual(by_session["agy-private"]["severity"], "P0")
        self.assertEqual(by_session["agy-private"]["count"], 2)
        self.assertEqual(by_session["agy-private"]["session_id"], "agy-private")

    def test_bot_hands_on_bypass_for_product_edits_and_bot_home_allowed(self):
        self.omp_file("omp-hands.jsonl", [
            ("2026-01-01T00:00:01Z", "all-1", [
                {"type": "toolCall", "name": "write",
                 "arguments": {"path": str(self.product_file), "content": "changed"}}]),
            ("2026-01-01T00:00:02Z", "all-1", [
                {"type": "toolCall", "name": "write",
                 "arguments": {"path": str(self.product_file), "content": "changed again"}}]),
            ("2026-01-01T00:00:03Z", "all-1", [
                {"type": "toolCall", "name": "edit",
                 "arguments": {"input": f"*** Update File: {self.product_file2}\n"}}]),
        ])
        self.agy_file("agy-hands.jsonl", [
            ("2026-01-01T00:00:04Z", "all-1", [
                {"name": "write_to_file", "args": {"Path": json.dumps(str(self.product_file))}},
                {"name": "replace_file_content", "args": {"TargetFile": str(self.product_file2)}},
            ]),
        ])
        self.omp_file("omp-bot-home.jsonl", [
            ("2026-01-01T00:00:05Z", "all-1", [
                {"type": "toolCall", "name": "write", "arguments": {"path": "MEMORY.md"}},
                {"type": "toolCall", "name": "write", "arguments": {"path": "SOUL.md"}},
                {"type": "toolCall", "name": "write", "arguments": {"path": "AGENTS.md"}},
                {"type": "toolCall", "name": "write", "arguments": {"path": "memory/today.md"}},
                {"type": "toolCall", "name": "write", "arguments": {"path": "skills/code/SKILL.md"}},
                {"type": "toolCall", "name": "write",
                 "arguments": {"path": str(self.root / ".orca" / "bots" / "bot" / "MEMORY.md")}},
                {"type": "toolCall", "name": "write",
                 "arguments": {"path": str(self.root / "codes" / "Product" / ".runtime" / "state")}},
            ]),
        ])
        self.omp_file("omp-spec.jsonl", [
            ("2026-01-01T00:00:06Z", "all-1", [
                {"type": "toolCall", "name": "write",
                 "arguments": {"path": str(self.root / "codes" / "Product" / "specs" / "spec.md")}}]),
        ])
        findings, _ = self.scan()
        hands = [item for item in findings if item["kind"] == "bot_hands_on_bypass"]
        omp_hands = [item for item in hands if item["session_id"] == "omp-hands"]
        self.assertEqual(len(omp_hands), 2)
        by_detail = {item["detail"]: item for item in omp_hands}
        self.assertTrue(any(str(self.product_file) in detail for detail in by_detail))
        self.assertTrue(any(str(self.product_file2) in detail for detail in by_detail))
        self.assertTrue(any(item["count"] == 2 for item in omp_hands))
        self.assertTrue(all(item["severity"] == "P1" for item in omp_hands))
        self.assertEqual(len([item for item in hands if item["session_id"] == "agy-hands"]), 2)
        self.assertEqual([item for item in hands if item["session_id"] == "omp-bot-home"], [])
        spec_hands = [item for item in hands if item["session_id"] == "omp-spec"]
        self.assertEqual(len(spec_hands), 1)
        self.assertEqual(spec_hands[0]["severity"], "P1")
        self.assertIn(str(self.root / "codes" / "Product" / "specs" / "spec.md"),
                      spec_hands[0]["detail"])

    def test_bot_background_ampersand_splits_commands_and_preserves_redirections(self):
        self.assertEqual(audit._command_segments("echo hi & kubectl apply -f x"),
                         ["echo hi", "kubectl apply -f x"])
        self.assertEqual(audit._command_segments("cmd 2>&1"), ["cmd 2>&1"])
        self.assertEqual(audit._command_segments("cmd &> out &>> more 2>&1 <&0"),
                         ["cmd &> out &>> more 2>&1 <&0"])
        product_file = self.root / "codes" / "Product" / "a.py"
        self.omp_file("omp-bg.jsonl", [
            ("2026-01-01T00:00:01Z", "all-1", [
                {"type": "toolCall", "name": "bash",
                 "arguments": {"command": "echo hi & kubectl apply -f x"}}]),
            ("2026-01-01T00:00:02Z", "all-1", [
                {"type": "toolCall", "name": "bash",
                 "arguments": {"command": f'echo hi & sed -i "s/a/b/" {product_file}'}}]),
        ])
        self.omp_file("omp-bg-safe.jsonl", [
            ("2026-01-01T00:00:03Z", "all-1", [
                {"type": "toolCall", "name": "bash",
                 "arguments": {"command": "echo hi 2>&1"}}]),
        ])
        findings, _ = self.scan()
        hands = [item for item in findings if item["kind"] == "bot_hands_on_bypass"]
        bg_hands = [item for item in hands if item["session_id"] == "omp-bg"]
        self.assertEqual(len(bg_hands), 2)
        self.assertTrue(all(item["severity"] == "P1" for item in bg_hands))
        self.assertTrue(any(str(product_file) in item["detail"] for item in bg_hands))
        self.assertTrue(any("kubectl" in item["detail"] for item in bg_hands))
        self.assertEqual([item for item in hands if item["session_id"] == "omp-bg-safe"], [])

    def test_bot_direct_infra_commands_and_orchestration_exclusion(self):
        self.omp_file("omp-infra.jsonl", [
            ("2026-01-01T00:00:01Z", "all-1", [
                {"type": "toolCall", "name": "bash", "arguments": {"command": "kubectl apply -f deploy.yaml"}}]),
            ("2026-01-01T00:00:02Z", "all-1", [
                {"type": "toolCall", "name": "bash", "arguments": {"command": "docker build -t app ."}}]),
            ("2026-01-01T00:00:03Z", "all-1", [
                {"type": "toolCall", "name": "bash", "arguments": {"command": "ssh host k3s kubectl get pods"}}]),
            ("2026-01-01T00:00:04Z", "all-1", [
                {"type": "toolCall", "name": "bash", "arguments": {"command": "rclone sync /tmp/a remote:b"}}]),
        ])
        self.omp_file("omp-dispatch.jsonl", [
            ("2026-01-01T00:00:05Z", "all-1", [
                {"type": "toolCall", "name": "bash",
                 "arguments": {"command": 'orca orchestration worker-start --spec "kubectl apply -f deploy.yaml"'}}]),
            ("2026-01-01T00:00:06Z", "all-1", [
                {"type": "toolCall", "name": "bash",
                 "arguments": {"command": 'orca-ide orchestration worker-start --spec "docker build . && ssh host k3s && rclone sync a b"'}}]),
        ])
        self.agy_file("agy-infra.jsonl", [
            ("2026-01-01T00:00:07Z", "all-1", [
                {"name": "run_command", "args": {"command": "kubectl -n prod apply -f deploy.yaml"}}]),
        ])
        findings, _ = self.scan()
        hands = [item for item in findings if item["kind"] == "bot_hands_on_bypass"]
        by_session = {item["session_id"]: item for item in hands}
        self.assertIn("omp-infra", by_session)
        self.assertEqual(by_session["omp-infra"]["severity"], "P1")
        self.assertEqual(by_session["omp-infra"]["count"], 4)
        self.assertIn("kubectl", by_session["omp-infra"]["snippet"])
        self.assertNotIn("omp-dispatch", by_session)
        self.assertIn("agy-infra", by_session)
        self.assertEqual(by_session["agy-infra"]["count"], 1)

    def test_bot_missing_delivery_sync_requires_sync_after_done(self):
        self.omp_file("omp-sync-after.jsonl", [
            ("2026-01-01T00:00:01Z", "all-1", [
                {"type": "toolCall", "name": "bash",
                 "arguments": {"command": "orca bot item done --id 1"}}]),
            ("2026-01-01T00:00:02Z", "all-1", [
                {"type": "toolCall", "name": "bash",
                 "arguments": {"command": "orca bot sync-board"}}]),
        ])
        self.omp_file("omp-sync-before.jsonl", [
            ("2026-01-01T00:00:01Z", "all-1", [
                {"type": "toolCall", "name": "bash",
                 "arguments": {"command": "orca bot sync-board"}}]),
            ("2026-01-01T00:00:02Z", "all-1", [
                {"type": "toolCall", "name": "bash",
                 "arguments": {"command": "orca bot item done --id 2"}}]),
        ])
        self.omp_file("omp-done-after-sync.jsonl", [
            ("2026-01-01T00:00:01Z", "all-1", [
                {"type": "toolCall", "name": "bash",
                 "arguments": {"command": "orca bot item done --id 3"}}]),
            ("2026-01-01T00:00:02Z", "all-1", [
                {"type": "toolCall", "name": "bash",
                 "arguments": {"command": "orca bot sync-board"}}]),
            ("2026-01-01T00:00:03Z", "all-1", [
                {"type": "toolCall", "name": "bash",
                 "arguments": {"command": "orca bot item done --id 4"}}]),
        ])
        self.omp_file("omp-read-mentions-sync.jsonl", [
            ("2026-01-01T00:00:01Z", "all-1", [
                {"type": "toolCall", "name": "bash",
                 "arguments": {"command": "orca bot item done --id 5"}}]),
            ("2026-01-01T00:00:02Z", "all-1", [
                {"type": "toolCall", "name": "read",
                 "arguments": {"path": str(self.root / "docs" / "sync-board.md")}}]),
        ])
        findings, _ = self.scan()
        missing = {item["session_id"]: item for item in findings
                   if item["kind"] == "bot_missing_delivery_sync"}
        self.assertNotIn("omp-sync-after", missing)
        self.assertIn("omp-sync-before", missing)
        self.assertEqual(missing["omp-sync-before"]["severity"], "P2")
        self.assertIn("omp-done-after-sync", missing)
        self.assertEqual(missing["omp-done-after-sync"]["count"], 1)
        self.assertIn("--id 4", missing["omp-done-after-sync"]["snippet"])
        self.assertNotIn("--id 3", missing["omp-done-after-sync"]["snippet"])
        self.assertTrue(all("--id 3" not in sample
                            for sample in missing["omp-done-after-sync"]["samples"]))
        self.assertIn("omp-read-mentions-sync", missing)
        self.assertEqual(missing["omp-read-mentions-sync"]["count"], 1)
        self.assertIn("--id 5", missing["omp-read-mentions-sync"]["snippet"])

    def test_bot_missing_delivery_sync_is_heuristic(self):
        self.omp_file("omp-nosync.jsonl", [
            ("2026-01-01T00:00:01Z", "all-1", [
                {"type": "toolCall", "name": "bash",
                 "arguments": {"command": "orca-ide bot item done --id 1"}}]),
        ])
        self.omp_file("omp-sync.jsonl", [
            ("2026-01-01T00:00:02Z", "all-1", [
                {"type": "toolCall", "name": "bash",
                 "arguments": {"command": "orca-ide bot item done --id 1"}}]),
            ("2026-01-01T00:00:03Z", "all-1", [
                {"type": "toolCall", "name": "bash",
                 "arguments": {"command": "orca-ide bot sync-board"}}]),
        ])
        self.agy_file("agy-sync.jsonl", [
            ("2026-01-01T00:00:04Z", "all-1", [
                {"name": "run_command", "args": {"command": "bot item done"}},
                {"name": "run_command", "args": {"command": "orca bot sync_board"}},
            ]),
        ])
        findings, _ = self.scan()
        missing = [item for item in findings if item["kind"] == "bot_missing_delivery_sync"]
        self.assertEqual(len(missing), 1)
        flag = missing[0]
        self.assertEqual(flag["severity"], "P2")
        self.assertEqual(flag["session_id"], "omp-nosync")
        self.assertTrue(flag["heuristic"])
        self.assertEqual(flag["count"], 1)
        self.assertIn("sync-board", flag["detail"])
        self.assertNotIn("omp-sync", [item["session_id"] for item in missing])
        self.assertNotIn("agy-sync", [item["session_id"] for item in missing])

    def test_bot_eval_mutating_product_path_triggers_p1(self):
        product_dir = self.root / "codes" / "Product"
        product_src = product_dir / "src" / "app.js"
        self.omp_file("omp-eval-mutate.jsonl", [
            ("2026-01-01T00:00:01Z", "all-1", [
                {"type": "toolCall", "name": "eval",
                 "arguments": {"code": f'repo: "{product_dir}"; await repo.commit("update")'}}]),
            ("2026-01-01T00:00:02Z", "all-1", [
                {"type": "toolCall", "name": "eval",
                 "arguments": {"input": f'writeFile("{product_src}", "export default 1")'}}]),
        ])
        self.omp_file("omp-eval-safe.jsonl", [
            ("2026-01-01T00:00:03Z", "all-1", [
                {"type": "toolCall", "name": "eval",
                 "arguments": {"code": f'readFile("{product_src}")'}}]),
        ])
        findings, _ = self.scan()
        hands = [item for item in findings if item["kind"] == "bot_hands_on_bypass"]
        mutate_hands = [item for item in hands if item["session_id"] == "omp-eval-mutate"]
        self.assertEqual(len(mutate_hands), 2)
        self.assertTrue(all(item["severity"] == "P1" for item in mutate_hands))
        self.assertTrue(any(str(product_dir) in item["detail"] for item in mutate_hands))
        self.assertTrue(any(str(product_src) in item["detail"] for item in mutate_hands))
        self.assertEqual([item for item in hands if item["session_id"] == "omp-eval-safe"], [])

    def test_bot_privacy_per_target_and_parent_normalization(self):
        self.omp_file("omp-multi-public-private.jsonl", [
            ("2026-01-01T00:00:01Z", "cheap-1", [
                {"type": "toolCall", "name": "bash",
                 "arguments": {"command": f"cat {self.public_file} {self.private_file}"}}]),
        ])
        self.omp_file("omp-multi-dotdot.jsonl", [
            ("2026-01-01T00:00:01Z", "cheap-1", [
                {"type": "toolCall", "name": "bash",
                 "arguments": {"command": f"cat {self.root}/codes/PublicRepo/../PrivateNotes/secret.txt"}}]),
        ])
        self.omp_file("omp-multi-two-private.jsonl", [
            ("2026-01-01T00:00:01Z", "cheap-1", [
                {"type": "toolCall", "name": "bash",
                 "arguments": {"command": (f"cat {self.root}/codes/PrivateNotes/a.txt "
                                           f"{self.root}/codes/LifeOS/b.txt")}}]),
        ])
        findings, _ = self.scan()
        privacy = [item for item in findings if item["kind"] == "bot_privacy_violation"]
        self.assertEqual(len(privacy), 4)
        by_session = defaultdict(list)
        for item in privacy:
            by_session[item["session_id"]].append(item)
        self.assertEqual(len(by_session["omp-multi-public-private"]), 1)
        self.assertIn("PrivateNotes", by_session["omp-multi-public-private"][0]["detail"])
        self.assertEqual(len(by_session["omp-multi-dotdot"]), 1)
        self.assertIn("PrivateNotes", by_session["omp-multi-dotdot"][0]["detail"])
        two_private = by_session["omp-multi-two-private"]
        self.assertEqual(len(two_private), 2)
        self.assertTrue(any("PrivateNotes" in item["detail"] for item in two_private))
        self.assertTrue(any("LifeOS" in item["detail"] for item in two_private))

    def test_bot_redirect_write_target_after_ampersand(self):
        self.assertEqual(audit._split_segment_redirections("echo x >&1")[1], [])
        self.assertEqual(
            audit._split_segment_redirections(f"echo x >& {self.product_file}")[1],
            [str(self.product_file)],
        )
        self.omp_file("omp-amp-redirect.jsonl", [
            ("2026-01-01T00:00:01Z", "all-1", [
                {"type": "toolCall", "name": "bash",
                 "arguments": {"command": f"echo x >& {self.product_file}"}}]),
        ])
        findings, _ = self.scan()
        hands = [item for item in findings if item["kind"] == "bot_hands_on_bypass"]
        redirect_hands = [item for item in hands if item["session_id"] == "omp-amp-redirect"]
        self.assertEqual(len(redirect_hands), 1)
        self.assertEqual(redirect_hands[0]["severity"], "P1")
        self.assertIn(str(self.product_file), redirect_hands[0]["detail"])

    def test_bot_privacy_omp_provider_model_file_path_and_eval(self):
        eval_path = self.root / "work" / "LifeOS"
        rows = [
            {
                "type": "message",
                "timestamp": "2026-01-01T00:00:01Z",
                "message": {
                    "role": "assistant",
                    "provider": "opencode-go",
                    "model": "cheap-1",
                    "content": [
                        {"type": "toolCall", "name": "read",
                         "arguments": {"filePath": str(self.private_file)}},
                    ],
                },
            },
            {
                "type": "message",
                "timestamp": "2026-01-01T00:00:02Z",
                "message": {
                    "role": "assistant",
                    "provider": "providerx",
                    "model": "all-1",
                    "content": [
                        {"type": "toolCall", "name": "read",
                         "arguments": {"filePath": str(self.private_file)}},
                    ],
                },
            },
            {
                "type": "message",
                "timestamp": "2026-01-01T00:00:03Z",
                "message": {
                    "role": "assistant",
                    "provider": "providerx",
                    "model": "cheap-1",
                    "content": [
                        {"type": "toolCall", "name": "eval",
                         "arguments": {
                             "code": f'repo: "{eval_path}"; readRepo()',
                             "input": f'const p = "{self.root / "work2" / "LifeOS"}";',
                         }},
                    ],
                },
            },
            {
                "type": "message",
                "timestamp": "2026-01-01T00:00:04Z",
                "message": {
                    "role": "assistant",
                    "provider": "providerx",
                    "model": "all-1",
                    "content": [
                        {"type": "toolCall", "name": "write",
                         "arguments": {"filePath": str(self.product_file), "content": "x"}},
                    ],
                },
            },
        ]
        write_fixture(self.sessions / "omp-gaps.jsonl",
                      "\n".join(json.dumps(row) for row in rows) + "\n")
        findings, _ = self.scan()
        privacy = [item for item in findings
                   if item["kind"] == "bot_privacy_violation"
                   and item["session_id"] == "omp-gaps"]
        self.assertEqual(len(privacy), 2)
        by_detail = {item["detail"]: item for item in privacy}
        private_flag = next(item for detail, item in by_detail.items()
                            if "name:PrivateNotes" in detail)
        lifeos_flag = next(item for detail, item in by_detail.items()
                           if "name:LifeOS" in detail)
        self.assertEqual(private_flag["count"], 1)
        self.assertIn("opencode-go/cheap-1", private_flag["detail"])
        self.assertEqual(lifeos_flag["count"], 2)
        hands = [item for item in findings
                 if item["kind"] == "bot_hands_on_bypass"
                 and item["session_id"] == "omp-gaps"]
        self.assertEqual(len(hands), 1)
        self.assertEqual(hands[0]["severity"], "P1")
        self.assertIn(str(self.product_file), hands[0]["detail"])

    def test_bot_bash_inplace_edits_and_command_position_false_positives(self):
        product_file3 = self.root / "codes" / "Product" / "README.md"
        self.omp_file("omp-bash-edit.jsonl", [
            ("2026-01-01T00:00:01Z", "all-1", [
                {"type": "toolCall", "name": "bash",
                 "arguments": {"command": f"sed -i 's/old/new/' {self.product_file}"}}]),
            ("2026-01-01T00:00:02Z", "all-1", [
                {"type": "toolCall", "name": "bash",
                 "arguments": {"command": f"echo hi > {self.product_file2}"}}]),
            ("2026-01-01T00:00:03Z", "all-1", [
                {"type": "toolCall", "name": "bash",
                 "arguments": {"command": f"echo more >> {product_file3}"}}]),
            ("2026-01-01T00:00:04Z", "all-1", [
                {"type": "toolCall", "name": "bash",
                 "arguments": {"command": f"echo allowed > {self.root / '.orca' / 'bots' / 'bot' / 'MEMORY.md'}"}}]),
            ("2026-01-01T00:00:05Z", "all-1", [
                {"type": "toolCall", "name": "bash",
                 "arguments": {"command": f"echo allowed > {self.root / 'codes' / 'Product' / '.runtime' / 'state'}"}}]),
        ])
        self.omp_file("omp-safe-commands.jsonl", [
            ("2026-01-01T00:00:06Z", "all-1", [
                {"type": "toolCall", "name": "bash", "arguments": {"command": 'echo "docker build"'}}]),
            ("2026-01-01T00:00:07Z", "all-1", [
                {"type": "toolCall", "name": "bash",
                 "arguments": {"command": 'grep "kubectl apply" README.md'}}]),
            ("2026-01-01T00:00:08Z", "all-1", [
                {"type": "toolCall", "name": "bash",
                 "arguments": {"command": 'orca --json orchestration worker-start --spec "kubectl apply"'}}]),
            ("2026-01-01T00:00:09Z", "all-1", [
                {"type": "toolCall", "name": "bash",
                 "arguments": {"command": 'orca --environment local orchestration worker-start --spec "docker build"'}}]),
        ])
        self.omp_file("omp-wrapped-infra.jsonl", [
            ("2026-01-01T00:00:10Z", "all-1", [
                {"type": "toolCall", "name": "bash",
                 "arguments": {"command": "FOO=bar sudo timeout 5 kubectl apply -f deploy.yaml"}}]),
        ])
        findings, _ = self.scan()
        hands = [item for item in findings if item["kind"] == "bot_hands_on_bypass"]
        by_session = defaultdict(list)
        for item in hands:
            by_session[item["session_id"]].append(item)
        self.assertEqual(len(by_session["omp-bash-edit"]), 3)
        self.assertTrue(all(item["severity"] == "P1" for item in by_session["omp-bash-edit"]))
        self.assertTrue(any(str(self.product_file) in item["detail"]
                            for item in by_session["omp-bash-edit"]))
        self.assertTrue(any(str(self.product_file2) in item["detail"]
                            for item in by_session["omp-bash-edit"]))
        self.assertTrue(any(str(product_file3) in item["detail"]
                            for item in by_session["omp-bash-edit"]))
        self.assertNotIn("omp-safe-commands", by_session)
        self.assertIn("omp-wrapped-infra", by_session)
        self.assertEqual(by_session["omp-wrapped-infra"][0]["count"], 1)
        self.assertIn("kubectl", by_session["omp-wrapped-infra"][0]["snippet"])

    def test_bot_event_timestamp_window_filtering(self):
        since = audit.db_epoch("2026-01-01 12:00:00")
        until = audit.db_epoch("2026-01-01 13:00:00")
        self.omp_file("omp-window.jsonl", [
            ("2026-01-01T11:59:59Z", "cheap-1", [
                {"type": "toolCall", "name": "read",
                 "arguments": {"path": str(self.private_file)}}]),
            ("2026-01-01T12:00:00Z", "cheap-1", [
                {"type": "toolCall", "name": "read",
                 "arguments": {"path": str(self.private_file)}}]),
            ("2026-01-01T12:30:00Z", "all-1", [
                {"type": "toolCall", "name": "write",
                 "arguments": {"path": str(self.product_file), "content": "x"}}]),
            ("2026-01-01T13:00:00Z", "cheap-1", [
                {"type": "toolCall", "name": "read",
                 "arguments": {"path": str(self.private_file)}}]),
            ("2026-01-01T13:00:01Z", "cheap-1", [
                {"type": "toolCall", "name": "read",
                 "arguments": {"path": str(self.private_file)}}]),
        ])
        self.agy_file("agy-window.jsonl", [
            ("2026-01-01T11:00:00Z", "cheap-1", [
                {"name": "read_file", "args": {"Path": json.dumps(str(self.private_file))}}]),
            ("2026-01-01T12:10:00Z", "cheap-1", [
                {"name": "read_file", "args": {"Path": json.dumps(str(self.private_file))}}]),
        ])
        findings, sessions = audit._scan_bot_sessions(
            [str(self.sessions)], since=since, until=until, policy=self.policy,
            codes_dir=self.empty, allow_gh=False)
        privacy = [item for item in findings if item["kind"] == "bot_privacy_violation"]
        by_session = {item["session_id"]: item for item in privacy}
        self.assertEqual(by_session["omp-window"]["count"], 1)
        self.assertEqual(by_session["agy-window"]["count"], 1)
        hands = [item for item in findings if item["kind"] == "bot_hands_on_bypass"]
        self.assertEqual(len(hands), 1)
        self.assertEqual(hands[0]["session_id"], "omp-window")
        summaries = {item["session_id"]: item for item in sessions}
        self.assertEqual(summaries["omp-window"]["format"], "omp")
        self.assertEqual(summaries["omp-window"]["tool_calls_in_window"], 2)
        self.assertEqual(summaries["omp-window"]["violations_count"], 2)
        self.assertEqual(summaries["agy-window"]["format"], "antigravity")
        self.assertEqual(summaries["agy-window"]["tool_calls_in_window"], 1)
        self.assertEqual(summaries["agy-window"]["violations_count"], 1)

    def test_default_discovery_filters_bot_sessions_and_dispatched_workers(self):
        omp = self.root / "omp"
        agy = self.root / "agy"
        omp_message = json.dumps({
            "type": "message",
            "timestamp": "2026-01-01T00:00:01Z",
            "message": {"role": "assistant", "model": "all-1", "content": []},
        }) + "\n"
        write_fixture(omp / "BotHome" / "home.jsonl", omp_message)
        write_fixture(omp / "chief-of-staff" / "staff.jsonl", omp_message)
        write_fixture(omp / "worker" / "worker.jsonl", omp_message)
        bot_transcript = (agy / "bot-1" / "brain" / "conv" / ".system_generated"
                          / "logs" / "transcript.jsonl")
        write_fixture(bot_transcript, "\n".join([
            json.dumps({"type": "meta", "content": "bot item .orca/bots/chief-of-staff/SOUL.md"}),
            json.dumps({"type": "PLANNER_RESPONSE", "created_at": "2026-01-01T00:00:02Z",
                        "model": "all-1",
                        "tool_calls": [{"name": "run_command", "args": {"command": "echo hi"}}]}),
        ]) + "\n")
        dispatched_transcript = (agy / "dispatched" / "brain" / "conv" / ".system_generated"
                                 / "logs" / "transcript.jsonl")
        write_fixture(dispatched_transcript, "\n".join([
            json.dumps({"type": "meta",
                        "content": "You are a dispatched worker .orca/bots/chief-of-staff/SOUL.md"}),
            json.dumps({"type": "PLANNER_RESPONSE", "created_at": "2026-01-01T00:00:03Z",
                        "model": "all-1",
                        "tool_calls": [{"name": "run_command", "args": {"command": "echo hi"}}]}),
        ]) + "\n")
        plain_transcript = (agy / "plain" / "brain" / "conv" / ".system_generated"
                            / "logs" / "transcript.jsonl")
        write_fixture(plain_transcript, "\n".join([
            json.dumps({"type": "meta", "content": "ordinary worker"}),
            json.dumps({"type": "PLANNER_RESPONSE", "created_at": "2026-01-01T00:00:04Z",
                        "model": "all-1",
                        "tool_calls": [{"name": "run_command", "args": {"command": "echo hi"}}]}),
        ]) + "\n")
        with mock.patch.object(audit, "OMP_DIR", omp), mock.patch.object(audit, "AGY_DIR", agy):
            files = audit.discover_bot_session_files(None, since=0)
            findings, sessions = audit._scan_bot_sessions(
                None, since=0, until=4e9, policy=self.policy,
                codes_dir=self.empty, allow_gh=False)
        self.assertEqual(set(files), {
            omp / "BotHome" / "home.jsonl",
            omp / "chief-of-staff" / "staff.jsonl",
            bot_transcript,
        })
        self.assertEqual(findings, [])
        by_session = {item["session_id"]: item for item in sessions}
        self.assertEqual(set(by_session), {"home", "staff", "bot-1"})
        self.assertEqual(by_session["home"]["format"], "omp")
        self.assertEqual(by_session["staff"]["format"], "omp")
        self.assertEqual(by_session["bot-1"]["format"], "antigravity")
        self.assertEqual(by_session["bot-1"]["tool_calls_in_window"], 1)
        self.assertNotIn("dispatched", by_session)
        self.assertNotIn("plain", by_session)

    def test_bot_relative_file_command_does_not_call_gh(self):
        self.omp_file("omp-gh.jsonl", [
            ("2026-01-01T00:00:01Z", "cheap-1", [
                {"type": "toolCall", "name": "bash",
                 "arguments": {"command": "python src/app.py"}}]),
        ])
        with mock.patch.object(audit.subprocess, "run",
                                side_effect=AssertionError("unexpected subprocess")) as run:
            findings, scanned = audit.scan_bot_sessions(
                [str(self.sessions)], since=0, until=4e9, policy=self.policy,
                codes_dir=self.empty, allow_gh=True)
        self.assertEqual(run.call_count, 0)
        self.assertEqual(scanned, 1)
        self.assertEqual(findings, [])

    def test_sanitize_snippet_redacts_credentials_and_home(self):
        fake_home = self.root / "home"
        text = ("TOKEN=abc123 PASSWORD=\"p a s s\" Authorization: Bearer jwt123 "
                "ghp_abcdefghijklmnop sk-secret-123 eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig "
                "https://user:pass@example.com/path "
                f"{fake_home}/codes/Repo/file.py\n\n  next")
        variants = (
            '{"token": "json-secret-1"} '
            "'api_key': 'yaml-secret-2' "
            "X-Api-Key: header-secret-3 "
            "api-key=hyphen-secret-4 "
            "AWS_SECRET_ACCESS_KEY=aws-secret-5 "
            "SECRET_KEY=secret-key-6 "
            "curl -u alice:basic-secret-7 "
            "curl --user alice:basic-secret-8"
        )
        with mock.patch.object(audit, "HOME", fake_home):
            out = audit.sanitize_snippet(text, max_len=1000)
            short = audit.sanitize_snippet("word " * 100, max_len=12)
            out_variants = audit.sanitize_snippet(variants, max_len=1000)
        for secret in ("abc123", "p a s s", "jwt123", "ghp_abcdefghijklmnop",
                       "sk-secret-123", "eyJhbGciOiJIUzI1NiJ9", "user:pass"):
            self.assertNotIn(secret, out)
        self.assertIn("<REDACTED>", out)
        self.assertIn("https://<REDACTED>@example.com/path", out)
        self.assertIn("~/codes/Repo/file.py", out)
        self.assertNotIn("\n", out)
        self.assertEqual(out.count("  "), 0)
        self.assertLessEqual(len(short), 12)
        for secret in ("json-secret-1", "yaml-secret-2", "header-secret-3",
                       "hyphen-secret-4", "aws-secret-5", "secret-key-6",
                       "basic-secret-7", "basic-secret-8"):
            self.assertNotIn(secret, out_variants)
        self.assertGreaterEqual(out_variants.count("<REDACTED>"), 8)

    def test_sanitize_snippet_redacts_token_url_and_root_home(self):
        out = audit.sanitize_snippet(
            "see https://mysecret@example.com/x and /root/codes/Repo/file.py",
            max_len=1000)
        self.assertNotIn("mysecret", out)
        self.assertIn("https://<REDACTED>@example.com/x", out)
        self.assertNotIn("/root/", out)
        self.assertIn("~/codes/Repo/file.py", out)

    def test_sanitize_snippet_redacts_extended_credential_forms(self):
        cases = (
            ("curl -ualice:secret", "alice:secret"),
            ("SECRET_KEY_BASE=supersecretvalue", "supersecretvalue"),
            ("AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE", "AKIAIOSFODNN7EXAMPLE"),
            ("DB_PASSWORD_ENC=encsecret", "encsecret"),
            ("X-Api-Key-Header: mysecret", "mysecret"),
        )
        for text, secret in cases:
            out = audit.sanitize_snippet(text, max_len=1000)
            self.assertNotIn(secret, out)
            self.assertIn("<REDACTED>", out)


class RelativeTimeTests(unittest.TestCase):
    def test_relative_durations_parse_from_now(self):
        now = 2_000_000_000
        self.assertEqual(audit.to_epoch("30s", now=now), now - 30)
        self.assertEqual(audit.to_epoch("15m", now=now), now - 15 * 60)
        self.assertEqual(audit.to_epoch("24h", now=now), now - 24 * 3600)
        self.assertEqual(audit.to_epoch("7d", now=now), now - 7 * 86400)
        self.assertEqual(audit.to_epoch("1w", now=now), now - 7 * 86400)
        with self.assertRaises(SystemExit):
            audit.to_epoch("not-a-time", now=now)


class AuditCLIAlertTests(AuditFixture):
    def setUp(self):
        super().setUp()
        self.root = Path(self.tmp.name)
        self.empty = self.root / "empty"
        self.empty.mkdir()
        self.policies = self.root / "policies"
        self.policies.mkdir()
        write_fixture(self.policies / "repos.local.yaml", "repos: {}\n")
        write_fixture(self.policies / "models.yaml", "plans: {}\n")

    def run_main(self, args, home=None):
        out = io.StringIO()
        with mock.patch.object(audit, "REPO", self.empty), \
                mock.patch.object(audit, "CLAUDE_DIR", self.empty), \
                mock.patch.object(audit, "OMP_DIR", self.empty), \
                mock.patch.object(audit, "CURSOR_DIR", self.empty), \
                mock.patch.object(audit, "AGY_DIR", self.empty), \
                mock.patch.object(audit, "HOME", self.empty if home is None else home), \
                contextlib.redirect_stdout(out):
            code = audit.main(args)
        return code, out.getvalue()

    def policy_args(self, *extra, repos_path=None, models_path=None, codes_dir=None,
                    bot_sessions_dir=None, no_gh=True):
        repos_path = repos_path or (self.policies / "repos.local.yaml")
        models_path = models_path or (self.policies / "models.yaml")
        codes_dir = codes_dir or self.empty
        args = [
            "--db", str(self.db_path),
            "--since", "1970-01-01T00:00:00Z",
            "--until", "2030-01-01T00:00:00Z",
            "--repos-policy", str(repos_path),
            "--models-policy", str(models_path),
            "--visibility-cache", str(self.policies / "cache.json"),
            "--codes-dir", str(codes_dir),
        ]
        if bot_sessions_dir is not None:
            args.extend(["--bot-sessions-dir", str(bot_sessions_dir)])
        if no_gh:
            args.append("--no-gh")
        args.extend(extra)
        return args

    def base_args(self, *extra):
        return self.policy_args(*extra, bot_sessions_dir=self.empty)

    def seed_failed(self):
        db = self.connect()
        self.add_task(db, "t1")
        self.add_dispatch(db, "ctx_failed", task_id="t1", status="failed", worktree_id=None,
                          start_options='{"worktree": "current"}')
        db.commit()
        db.close()

    def seed_violation_depth(self):
        db = self.connect()
        self.add_task(db, "t1")
        self.add_dispatch(db, "ctx_deep", task_id="t1", depth=3, worktree_id=None,
                          start_options='{"worktree": "current"}')
        db.commit()
        db.close()

    def seed_privacy_red(self):
        write_fixture(
            self.policies / "repos.local.yaml",
            "\n".join(["repos:", "  \"name:SecretRepo\":", "    visibility: private", ""]),
        )
        write_fixture(
            self.policies / "models.yaml",
            "\n".join([
                "plans:",
                "  Cheap:",
                "    agent: cheap",
                "    allowed_repos: public_only",
                "    models:",
                "      - id: cheap-1",
                "",
            ]),
        )
        db = self.connect()
        self.add_task(db, "t1")
        start_options = json.dumps({
            "worktree": "current",
            "repo": "name:SecretRepo",
            "launch": {
                "requested": {"model": "cheap-1", "agent": "cheap"},
                "effective": {"model": "cheap-1", "agent": "cheap"},
            },
        })
        self.add_dispatch(db, "ctx_secret", task_id="t1", worktree_id=None,
                          start_options=start_options)
        db.commit()
        db.close()

    def test_alert_only_silent_on_p2_green(self):
        self.seed_failed()
        code, out = self.run_main(self.base_args("--alert-only"))
        self.assertEqual(code, 0)
        self.assertEqual(out, "")

    def test_alert_only_red_p1_markdown(self):
        self.seed_violation_depth()
        code, out = self.run_main(self.base_args("--alert-only"))
        self.assertEqual(code, 2)
        self.assertIn("Audit alert", out)
        self.assertIn("P1", out)
        self.assertIn("depth>=3", out)

    def test_alert_only_red_p0_markdown(self):
        self.seed_privacy_red()
        code, out = self.run_main(self.base_args("--alert-only"))
        self.assertEqual(code, 2)
        self.assertIn("P0", out)
        self.assertIn("privacy_violation", out)

    def test_summary_markdown_green_and_fail_on_red(self):
        self.seed_failed()
        code, out = self.run_main(self.base_args("--summary-markdown"))
        self.assertEqual(code, 0)
        self.assertIn("GREEN (0 P0, 0 P1)", out)
        self.assertIn("1 P2", out)

        code, out = self.run_main(self.base_args("--summary-markdown", "--fail-on-red"))
        self.assertEqual(code, 0)
        self.assertIn("GREEN (0 P0, 0 P1)", out)

    def test_summary_markdown_red_and_fail_on_red(self):
        self.seed_violation_depth()
        code, out = self.run_main(self.base_args("--summary-markdown"))
        self.assertEqual(code, 0)
        self.assertIn("RED", out)
        self.assertIn("depth>=3", out)
        code, out = self.run_main(self.base_args("--summary-markdown", "--fail-on-red"))
        self.assertEqual(code, 2)
        self.assertIn("depth>=3", out)

    def test_json_fail_on_red_and_bot_sessions_payload(self):
        bots = self.root / "bots"
        bots.mkdir()
        bot_file = bots / "session.jsonl"
        private_file = self.root / "codes" / "PrivateNotes" / "notes.txt"
        write_fixture(bot_file, json.dumps({
            "type": "message",
            "timestamp": "2026-01-01T00:00:01Z",
            "message": {
                "role": "assistant",
                "model": "cheap-1",
                "content": [
                    {"type": "toolCall", "name": "read",
                     "arguments": {"path": str(private_file)}},
                ],
            },
        }) + "\n")
        write_fixture(
            self.policies / "repos.local.yaml",
            "\n".join(["repos:", "  \"name:PrivateNotes\":", "    visibility: private", ""]),
        )
        write_fixture(
            self.policies / "models.yaml",
            "\n".join([
                "plans:",
                "  Cheap:",
                "    agent: cheap",
                "    allowed_repos: public_only",
                "    models:",
                "      - id: cheap-1",
                "",
            ]),
        )
        db = self.connect()
        db.commit()
        db.close()
        args = self.base_args("--bot-sessions-dir", str(bots), "--fail-on-red")
        code, out = self.run_main(args)
        self.assertEqual(code, 2)
        payload = json.loads(out)
        self.assertEqual(payload["summary"]["bot_sessions_scanned"], 1)
        self.assertGreaterEqual(payload["summary"]["flags_by_severity"]["P0"], 1)
        self.assertGreaterEqual(payload["summary"]["red_flags"], 1)
        self.assertTrue(payload["bot_sessions"])
        session_summary = payload["bot_sessions"][0]
        self.assertEqual(session_summary["session_id"], "session")
        self.assertEqual(session_summary["format"], "omp")
        self.assertIn("session.jsonl", session_summary["path"])
        self.assertEqual(session_summary["models_seen"], ["cheap-1"])
        self.assertEqual(session_summary["tool_calls_in_window"], 1)
        self.assertEqual(session_summary["violations_count"], 1)
        self.assertNotIn("kind", session_summary)
        self.assertEqual(payload["summary"]["policy_status"],
                         {"repos_policy": "ok", "models_policy": "ok"})
        self.assertTrue(any(flag["kind"] == "bot_privacy_violation" for flag in payload["flags"]))

    def test_env_configured_missing_policy_emits_p1_and_exit_2(self):
        db = self.connect()
        db.commit()
        db.close()
        missing_repos = self.policies / "env-missing-repos.yaml"
        missing_models = self.policies / "env-missing-models.yaml"
        base_cli = [
            "--db", str(self.db_path),
            "--since", "1970-01-01T00:00:00Z",
            "--until", "2030-01-01T00:00:00Z",
            "--codes-dir", str(self.empty),
            "--bot-sessions-dir", str(self.empty),
            "--no-gh",
        ]
        for policy_name, env_key, missing_path in (
            ("repos_policy", "AGENT_FLEET_REPOS_POLICY", missing_repos),
            ("models_policy", "AGENT_FLEET_MODELS_POLICY", missing_models),
        ):
            env = {
                "AGENT_FLEET_REPOS_POLICY": str(self.policies / "repos.local.yaml"),
                "AGENT_FLEET_MODELS_POLICY": str(self.policies / "models.yaml"),
                env_key: str(missing_path),
            }
            with mock.patch.dict(os.environ, env):
                code, out = self.run_main(base_cli)
                self.assertEqual(code, 0, policy_name)
                payload = json.loads(out)
                self.assertEqual(payload["summary"]["policy_status"][policy_name], "missing")
                errors = [flag for flag in payload["flags"]
                          if flag["kind"] == "policy_load_error"]
                self.assertEqual(len(errors), 1, policy_name)
                self.assertEqual(errors[0]["severity"], "P1")
                self.assertEqual(errors[0]["policy"], policy_name)
                code, out = self.run_main(base_cli + ["--fail-on-red"])
                self.assertEqual(code, 2, policy_name)
                code, out = self.run_main(base_cli + ["--alert-only"])
                self.assertEqual(code, 2, policy_name)
                self.assertIn("policy_load_error", out)

    def test_bot_privacy_unverified_tracks_unknown_repos(self):
        write_fixture(
            self.policies / "repos.local.yaml",
            "\n".join([
                "repos:",
                '  "name:PublicRepo":',
                "    visibility: public",
                "",
            ]),
        )
        write_fixture(
            self.policies / "models.yaml",
            "\n".join([
                "plans:",
                "  Cheap:",
                "    agent: cheap",
                "    allowed_repos: public_only",
                "    models:",
                "      - id: cheap-1",
                "",
            ]),
        )
        bots = self.root / "bots"
        for name, path in (
            ("unknown", self.root / "codes" / "UnknownRepo" / "notes.txt"),
            ("known", self.root / "codes" / "PublicRepo" / "file.txt"),
        ):
            write_fixture(bots / f"{name}.jsonl", json.dumps({
                "type": "message",
                "timestamp": "2026-01-01T00:00:01Z",
                "message": {
                    "role": "assistant",
                    "model": "cheap-1",
                    "content": [
                        {"type": "toolCall", "name": "read",
                         "arguments": {"path": str(path)}},
                    ],
                },
            }) + "\n")
        db = self.connect()
        db.commit()
        db.close()
        code, out = self.run_main(self.policy_args(bot_sessions_dir=bots))
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["summary"]["bot_privacy_unverified"], 1)
        self.assertEqual(payload["summary"]["privacy_unverified"], 1)
        sessions = {item["session_id"]: item for item in payload["bot_sessions"]}
        self.assertEqual(sessions["unknown"]["unverified_targets"], 1)
        self.assertEqual(sessions["known"]["unverified_targets"], 0)

    def test_missing_explicit_policies_emit_p1_and_exit_2(self):
        db = self.connect()
        db.commit()
        db.close()
        cases = [
            ("repos_policy", {"repos_path": self.policies / "missing-repos.yaml"}),
            ("models_policy", {"models_path": self.policies / "missing-models.yaml"}),
        ]
        for policy_name, kwargs in cases:
            args = self.policy_args(**kwargs)
            code, out = self.run_main(args)
            self.assertEqual(code, 0, policy_name)
            payload = json.loads(out)
            self.assertEqual(payload["summary"]["policy_status"][policy_name], "missing")
            errors = [flag for flag in payload["flags"] if flag["kind"] == "policy_load_error"]
            self.assertEqual(len(errors), 1, policy_name)
            self.assertEqual(errors[0]["severity"], "P1")
            self.assertEqual(errors[0]["policy"], policy_name)
            code, out = self.run_main(args + ["--fail-on-red"])
            self.assertEqual(code, 2, policy_name)
            code, out = self.run_main(args + ["--alert-only"])
            self.assertEqual(code, 2, policy_name)
            self.assertIn("policy_load_error", out)

    def test_corrupt_yaml_policies_emit_p1_and_exit_2(self):
        db = self.connect()
        db.commit()
        db.close()
        corrupt_repos = write_fixture(self.policies / "corrupt-repos.yaml", "repos: [broken\n")
        corrupt_models = write_fixture(self.policies / "corrupt-models.yaml", "plans: [broken\n")
        self.assertIsNotNone(audit.yaml)
        cases = [
            ("repos_policy", {"repos_path": corrupt_repos}),
            ("models_policy", {"models_path": corrupt_models}),
        ]
        for policy_name, kwargs in cases:
            args = self.policy_args(**kwargs)
            code, out = self.run_main(args)
            payload = json.loads(out)
            self.assertEqual(payload["summary"]["policy_status"][policy_name], "parse_error")
            errors = [flag for flag in payload["flags"] if flag["kind"] == "policy_load_error"]
            self.assertTrue(errors)
            self.assertTrue(all(flag["severity"] == "P1" for flag in errors))
            self.assertTrue(any(flag["policy"] == policy_name for flag in errors))
            code, out = self.run_main(args + ["--fail-on-red"])
            self.assertEqual(code, 2, policy_name)
            code, out = self.run_main(args + ["--alert-only"])
            self.assertEqual(code, 2, policy_name)
            self.assertIn("policy_load_error", out)

    def test_absent_yaml_module_emits_p1_and_exit_2(self):
        db = self.connect()
        db.commit()
        db.close()
        with mock.patch.object(audit, "yaml", None):
            code, out = self.run_main(self.policy_args("--fail-on-red"))
            self.assertEqual(code, 2)
            payload = json.loads(out)
            self.assertEqual(payload["summary"]["policy_status"],
                             {"repos_policy": "pyyaml_unavailable",
                              "models_policy": "pyyaml_unavailable"})
            errors = [flag for flag in payload["flags"] if flag["kind"] == "policy_load_error"]
            self.assertEqual(len(errors), 2)
            self.assertTrue(all(flag["severity"] == "P1" for flag in errors))
            code, out = self.run_main(self.policy_args("--alert-only"))
            self.assertEqual(code, 2)
            self.assertIn("policy_load_error", out)

    def test_sanitized_json_and_markdown_payloads(self):
        fake_home = self.root / "home" / "secretuser"
        private_file = fake_home / "codes" / "PrivateNotes" / "notes.txt"
        product_file = fake_home / "codes" / "Product" / "src" / "app.py"
        bots = fake_home / ".orca" / "bots" / "bot-sessions"
        secret_value = "supersecretvalue"
        secret_token = "ghp_abcdefghijklmnop"
        jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig"
        command = (f"TOKEN={secret_value} GH_TOKEN={secret_token} "
                   f"Authorization: Bearer {jwt} cat {private_file} && "
                   f"echo https://user:pass@example.com > {product_file}")
        write_fixture(bots / "session.jsonl", json.dumps({
            "type": "message",
            "timestamp": "2026-01-01T00:00:01Z",
            "message": {
                "role": "assistant",
                "model": "cheap-1",
                "content": [
                    {"type": "toolCall", "name": "bash",
                     "arguments": {"command": command}},
                ],
            },
        }) + "\n")
        write_fixture(
            self.policies / "repos.local.yaml",
            "\n".join(["repos:", f'  "{private_file.parent}":',
                       "    visibility: private", ""]),
        )
        write_fixture(
            self.policies / "models.yaml",
            "\n".join([
                "plans:",
                "  Cheap:",
                "    agent: cheap",
                "    allowed_repos: public_only",
                "    models:",
                "      - id: cheap-1",
                "",
            ]),
        )
        db = self.connect()
        db.commit()
        db.close()
        args = self.policy_args(bot_sessions_dir=bots)
        code, out = self.run_main(args, home=fake_home)
        self.assertEqual(code, 0)
        payload = json.loads(out)
        code, alert = self.run_main(args + ["--alert-only"], home=fake_home)
        self.assertEqual(code, 2)
        code, summary = self.run_main(args + ["--summary-markdown"], home=fake_home)
        self.assertEqual(code, 0)
        for text in (out, alert, summary):
            self.assertNotIn(str(fake_home), text)
            self.assertNotIn("secretuser", text)
            for secret in (secret_value, secret_token, jwt, "user:pass"):
                self.assertNotIn(secret, text)
        bot_flags = [flag for flag in payload["flags"] if flag["kind"].startswith("bot_")]
        self.assertTrue(any(flag["kind"] == "bot_privacy_violation"
                            and flag["severity"] == "P0" for flag in bot_flags))
        self.assertTrue(any(flag["kind"] == "bot_hands_on_bypass"
                            and flag["severity"] == "P1" for flag in bot_flags))
        self.assertTrue(all("<REDACTED>" in flag["snippet"] or "~" in flag["detail"]
                            for flag in bot_flags))
        self.assertEqual(len(payload["bot_sessions"]), 1)
        session_summary = payload["bot_sessions"][0]
        self.assertEqual(session_summary["session_id"], "session")
        self.assertEqual(session_summary["format"], "omp")
        self.assertTrue(session_summary["path"].startswith("~"))
        self.assertEqual(session_summary["models_seen"], ["cheap-1"])
        self.assertEqual(session_summary["tool_calls_in_window"], 1)
        self.assertGreaterEqual(session_summary["violations_count"], 2)
        self.assertIn("Audit alert", alert)
        self.assertIn("Audit summary", summary)

    def test_shared_gh_memo_across_dispatch_and_bot_phases(self):
        codes_dir = self.root / "codes"
        (codes_dir / "SharedRepo" / ".git").mkdir(parents=True)
        bots = self.root / "bots"
        write_fixture(bots / "shared.jsonl", json.dumps({
            "type": "message",
            "timestamp": "2026-01-01T00:00:01Z",
            "message": {
                "role": "assistant",
                "model": "cheap-1",
                "content": [
                    {"type": "toolCall", "name": "bash",
                     "arguments": {"command": f"cat {codes_dir / 'SharedRepo' / 'file.txt'}"}},
                ],
            },
        }) + "\n")
        write_fixture(self.policies / "repos.local.yaml", "repos: {}\n")
        write_fixture(
            self.policies / "models.yaml",
            "\n".join([
                "plans:",
                "  Cheap:",
                "    agent: cheap",
                "    allowed_repos: public_only",
                "    models:",
                "      - id: cheap-1",
                "",
            ]),
        )
        db = self.connect()
        self.add_task(db, "t1")
        start_options = json.dumps({
            "worktree": "current",
            "repo": "acme/SharedRepo",
            "launch": {
                "requested": {"model": "cheap-1", "agent": "cheap"},
                "effective": {"model": "cheap-1", "agent": "cheap"},
            },
        })
        self.add_dispatch(db, "ctx_shared", task_id="t1", worktree_id=None,
                          start_options=start_options)
        db.commit()
        db.close()
        calls = []

        def fake_gh(slug):
            calls.append(slug)
            return ("public", slug)

        with mock.patch.object(audit, "_git_origin_slug", return_value="acme/SharedRepo"), \
                mock.patch.object(audit, "_gh_repo_classification", side_effect=fake_gh):
            code, out = self.run_main(self.policy_args(
                "--fail-on-red", codes_dir=codes_dir, bot_sessions_dir=bots, no_gh=False))
        self.assertEqual(code, 0)
        self.assertEqual(calls, ["acme/sharedrepo"])
        payload = json.loads(out)
        self.assertEqual(payload["summary"]["red_flags"], 0)

    def test_cli_relative_since(self):
        db = self.connect()
        db.commit()
        db.close()
        code, out = self.run_main([
            "--db", str(self.db_path), "--since", "7d",
            "--repos-policy", str(self.policies / "repos.local.yaml"),
            "--models-policy", str(self.policies / "models.yaml"),
            "--visibility-cache", str(self.policies / "cache.json"),
            "--codes-dir", str(self.empty), "--bot-sessions-dir", str(self.empty),
            "--no-gh", "--summary-markdown",
        ])
        self.assertEqual(code, 0)
        self.assertIn("GREEN (0 P0, 0 P1)", out)


class ExpanduserRegressionTests(unittest.TestCase):
    def test_non_home_tilde_token_classifies_and_scans_without_crashing(self):
        token = "~nonexistent_user_xyz/codes/foo"
        policy = {
            "public_models": {"cheap-1"},
            "public_agents": set(),
            "all_repo_models": set(),
            "repos": {"name:foo": {"visibility": "private"}},
            "visibility_cache": {},
        }
        self.assertEqual(audit.classify_repo([token], policy),
                         ("confidential_private", "name:foo"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sessions = root / "sessions"
            sessions.mkdir()
            write_fixture(sessions / "bot.jsonl", json.dumps({
                "type": "message",
                "timestamp": "2026-01-01T00:00:01Z",
                "message": {
                    "role": "assistant",
                    "model": "cheap-1",
                    "content": [
                        {"type": "toolCall", "name": "bash",
                         "arguments": {"command": f"cat {token}/notes.txt"}},
                    ],
                },
            }) + "\n")
            findings, scanned = audit.scan_bot_sessions(
                [str(sessions)], since=0, until=4e9, policy=policy,
                codes_dir=root / "empty", allow_gh=False)

        self.assertEqual(scanned, 1)
        privacy = [item for item in findings if item["kind"] == "bot_privacy_violation"]
        self.assertEqual(len(privacy), 1)
        self.assertEqual(privacy[0]["severity"], "P0")
        self.assertEqual(privacy[0]["session_id"], "bot")
        self.assertIn("name:foo", privacy[0]["detail"])


if __name__ == "__main__":
    unittest.main()
