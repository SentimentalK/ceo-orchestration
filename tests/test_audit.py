"""Tests for audit/audit.py remote dispatches and mechanical flags."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import sqlite3
import sys
import tempfile
import unittest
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


if __name__ == "__main__":
    unittest.main()
