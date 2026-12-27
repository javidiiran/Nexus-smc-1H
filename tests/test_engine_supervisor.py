import base64
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

from nexus.engine_supervisor import ensure_engine_workflow


def response(payload=None, status=200, text=""):
    value = Mock()
    value.status_code = status
    value.text = text
    value.json.return_value = payload or {}
    value.raise_for_status.return_value = None
    return value


def snapshot_response(generated_at, timestamp_key="generated_at", **extra):
    document = {timestamp_key: generated_at, **extra}
    raw = json.dumps(document).encode("utf-8")
    return response({"content": base64.b64encode(raw).decode("ascii")})


LISTENER_STATUSES = ("in_progress", "pending", "queued", "requested", "waiting")


def listener_run_responses(*runs):
    grouped = {status: [] for status in LISTENER_STATUSES}
    for run in runs:
        grouped[str(run.get("status") or "")].append(run)
    return [response({"workflow_runs": grouped[status]}) for status in LISTENER_STATUSES]


class EngineSupervisorTests(unittest.TestCase):
    @patch("nexus.engine_supervisor.requests.post")
    @patch("nexus.engine_supervisor.requests.get")
    def test_cancels_stale_runner_and_keeps_current_main_runner(self, get, post):
        get.side_effect = [
            response({"workflow_runs": [
                {
                    "id": 10, "run_number": 10, "head_branch": "main",
                    "head_sha": "old-sha", "status": "in_progress",
                    "created_at": "2026-12-15T10:00:00Z",
                },
                {
                    "id": 11, "run_number": 11, "head_branch": "main",
                    "head_sha": "current-sha", "status": "pending",
                    "created_at": "2026-12-15T10:01:00Z",
                },
            ]}),
            response({"status": "ahead", "files": [{"filename": "nexus/engine1.py"}]}),
            snapshot_response(datetime.now(timezone.utc).isoformat()),
        ]
        post.return_value = response(status=202)
        result = ensure_engine_workflow("owner/repo", "token", "nexus-engine1.yml", "current-sha")
        self.assertIn("current main pending run #11", result)
        self.assertIn("cancelled stale runs [10]", result)
        self.assertEqual(post.call_count, 1)
        self.assertIn("/actions/runs/10/cancel", post.call_args.args[0])

    @patch("nexus.engine_supervisor.requests.post")
    @patch("nexus.engine_supervisor.requests.get")
    def test_guardian_reads_large_engine1_snapshot_through_git_blob(self, get, post):
        stamp = datetime.now(timezone.utc).isoformat()
        raw = json.dumps({"generated_at": stamp}).encode("utf-8")
        encoded = base64.b64encode(raw).decode("ascii")
        get.side_effect = [
            response({"workflow_runs": [{
                "id": 123, "run_number": 1, "head_branch": "main",
                "status": "in_progress", "head_sha": "current-sha", "created_at": stamp,
            }]}),
            response({"sha": "large-blob-sha", "content": ""}),
            response({"encoding": "base64", "content": encoded}),
        ]
        result = ensure_engine_workflow("owner/repo", "token", "nexus-engine1.yml", "current-sha")
        self.assertIn("current main in_progress", result.lower())
        self.assertEqual(get.call_count, 3)
        self.assertIn("/git/blobs/large-blob-sha", get.call_args_list[2].args[0])
        post.assert_not_called()

    @patch("nexus.engine_supervisor.requests.post")
    @patch("nexus.engine_supervisor.requests.get")
    def test_engine2_dispatches_for_a_fresh_unconsumed_engine1_package(self, get, post):
        source_stamp = datetime.now(timezone.utc).isoformat()
        old_source_stamp = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
        get.side_effect = [
            response({"workflow_runs": []}),
            snapshot_response(source_stamp),
            snapshot_response(
                datetime.now(timezone.utc).isoformat(),
                source_engine1_generated_at=old_source_stamp,
                source_engine1_fresh=True,
            ),
        ]
        post.return_value = response(status=204)
        result = ensure_engine_workflow("owner/repo", "token", "nexus-engine2.yml", "current-sha")
        self.assertIn("dispatched current main current-", result)
        self.assertIn("/actions/workflows/nexus-engine2.yml/dispatches", post.call_args.args[0])

    @patch("nexus.engine_supervisor.requests.post")
    @patch("nexus.engine_supervisor.requests.get")
    def test_engine2_starts_even_while_continuous_engine1_runner_is_active(self, get, post):
        source_stamp = datetime.now(timezone.utc).isoformat()
        old_source_stamp = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
        get.side_effect = [
            response({"workflow_runs": []}),
            snapshot_response(source_stamp),
            snapshot_response(
                old_source_stamp,
                source_engine1_generated_at=old_source_stamp,
                source_engine1_fresh=True,
            ),
        ]
        post.return_value = response(status=204)
        result = ensure_engine_workflow("owner/repo", "token", "nexus-engine2.yml", "current-sha")
        self.assertIn("dispatched current main current-", result)
        self.assertIn("/actions/workflows/nexus-engine2.yml/dispatches", post.call_args.args[0])

    @patch("nexus.engine_supervisor.requests.post")
    @patch("nexus.engine_supervisor.requests.get")
    def test_engine2_does_not_repeat_a_package_already_consumed(self, get, post):
        source_stamp = datetime.now(timezone.utc).isoformat()
        get.side_effect = [
            response({"workflow_runs": []}),
            snapshot_response(source_stamp),
            snapshot_response(
                datetime.now(timezone.utc).isoformat(),
                source_engine1_generated_at=source_stamp,
                source_engine1_fresh=True,
            ),
        ]
        result = ensure_engine_workflow("owner/repo", "token", "nexus-engine2.yml", "current-sha")
        self.assertIn("latest Engine 1 package is already consumed", result)
        post.assert_not_called()

    @patch("nexus.engine_supervisor.requests.post")
    @patch("nexus.engine_supervisor.requests.get")
    def test_data_only_commit_does_not_cancel_current_runner(self, get, post):
        get.side_effect = [
            response({"workflow_runs": [{
                "id": 21, "run_number": 21, "head_branch": "main",
                "head_sha": "runner-sha", "status": "in_progress",
                "created_at": "2026-12-15T10:00:00Z",
            }]}),
            response({"status": "ahead", "files": [{"filename": "data/engine1_latest.json"}]}),
            snapshot_response(datetime.now(timezone.utc).isoformat(), "checked_at"),
        ]
        result = ensure_engine_workflow("owner/repo", "token", "nexus-engine3.yml", "new-data-sha")
        self.assertIn("current main in_progress run #21", result)
        post.assert_not_called()

    @patch("nexus.engine_supervisor.requests.post")
    @patch("nexus.engine_supervisor.requests.get")
    def test_guardian_only_code_change_does_not_restart_market_engine(self, get, post):
        get.side_effect = [
            response({"workflow_runs": [{
                "id": 25, "run_number": 25, "head_branch": "main",
                "head_sha": "runner-sha", "status": "in_progress",
                "created_at": datetime.now(timezone.utc).isoformat(),
            }]}),
            response({"status": "ahead", "files": [
                {"filename": "nexus/engine_supervisor.py"},
            ]}),
            snapshot_response(datetime.now(timezone.utc).isoformat(), "checked_at"),
        ]
        result = ensure_engine_workflow("owner/repo", "token", "nexus-engine3.yml", "current-sha")
        self.assertIn("current main in_progress run #25", result)
        post.assert_not_called()

    @patch("nexus.engine_supervisor.requests.post")
    @patch("nexus.engine_supervisor.requests.get")
    def test_large_data_commit_history_uses_runtime_tree_comparison(self, get, post):
        get.side_effect = [
            response({"workflow_runs": [{
                "id": 26, "run_number": 26, "head_branch": "main",
                "head_sha": "runner-sha", "status": "in_progress",
                "created_at": "2026-12-15T10:00:00Z",
            }]}),
            response({
                "status": "ahead", "total_commits": 420,
                "files": [{"filename": "data/engine1_state.json"}],
            }),
            response({"truncated": False, "tree": [
                {"path": "main.py", "type": "blob", "sha": "runtime-same"},
                {"path": "data/engine1_state.json", "type": "blob", "sha": "data-old"},
            ]}),
            response({"truncated": False, "tree": [
                {"path": "main.py", "type": "blob", "sha": "runtime-same"},
                {"path": "data/engine1_state.json", "type": "blob", "sha": "data-new"},
            ]}),
            snapshot_response(datetime.now(timezone.utc).isoformat(), "checked_at"),
        ]
        result = ensure_engine_workflow("owner/repo", "token", "nexus-engine3.yml", "new-data-sha")
        self.assertIn("current main in_progress run #26", result)
        post.assert_not_called()

    @patch("nexus.engine_supervisor.requests.post")
    @patch("nexus.engine_supervisor.requests.get")
    def test_active_engine3_is_restarted_when_its_published_report_is_stale(self, get, post):
        old = (datetime.now(timezone.utc) - timedelta(minutes=12)).isoformat()
        stale = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
        get.side_effect = [
            response({"workflow_runs": [{
                "id": 27, "run_number": 27, "head_branch": "main",
                "head_sha": "current-sha", "status": "in_progress",
                "created_at": old,
            }]}),
            snapshot_response(stale, "checked_at"),
        ]
        post.side_effect = [response(status=202), response(status=204)]
        result = ensure_engine_workflow("owner/repo", "token", "nexus-engine3.yml", "current-sha")
        self.assertIn("dispatched current main", result)
        self.assertIn("cancelled stale runs [27]", result)
        self.assertIn("/actions/runs/27/cancel", post.call_args_list[0].args[0])
        self.assertIn("/actions/workflows/nexus-engine3.yml/dispatches", post.call_args_list[1].args[0])

    @patch("nexus.engine_supervisor.requests.post")
    @patch("nexus.engine_supervisor.requests.get")
    def test_active_engine3_with_fresh_report_is_kept_running(self, get, post):
        get.side_effect = [
            response({"workflow_runs": [{
                "id": 28, "run_number": 28, "head_branch": "main",
                "head_sha": "current-sha", "status": "in_progress",
                "created_at": datetime.now(timezone.utc).isoformat(),
            }]}),
            snapshot_response(datetime.now(timezone.utc).isoformat(), "checked_at"),
        ]
        result = ensure_engine_workflow("owner/repo", "token", "nexus-engine3.yml", "current-sha")
        self.assertIn("current main in_progress run #28", result)
        post.assert_not_called()

    @patch("nexus.engine_supervisor.requests.post")
    @patch("nexus.engine_supervisor.requests.get")
    def test_supervisor_runtime_change_restarts_engine3_runner(self, get, post):
        get.side_effect = [
            response({"workflow_runs": [{
                "id": 24, "run_number": 24, "head_branch": "main",
                "head_sha": "runner-sha", "status": "in_progress",
                "created_at": "2026-12-15T10:00:00Z",
            }]}),
            response({"status": "ahead", "total_commits": 300, "files": []}),
            response({"truncated": False, "tree": [
                {"path": "nexus/independent_runner.py", "type": "blob", "sha": "runtime-old"},
            ]}),
            response({"truncated": False, "tree": [
                {"path": "nexus/independent_runner.py", "type": "blob", "sha": "runtime-new"},
            ]}),
        ]
        post.side_effect = [response(status=202), response(status=204)]
        result = ensure_engine_workflow("owner/repo", "token", "nexus-engine3.yml", "latest-main-sha")
        self.assertIn("dispatched current main", result)
        self.assertEqual(post.call_count, 2)
        self.assertIn("/actions/runs/24/cancel", post.call_args_list[0].args[0])
        self.assertIn("/actions/workflows/nexus-engine3.yml/dispatches", post.call_args_list[1].args[0])

    @patch("nexus.engine_supervisor.requests.post")
    @patch("nexus.engine_supervisor.requests.get")
    def test_verifier_only_change_does_not_restart_engine3(self, get, post):
        get.side_effect = [
            response({"workflow_runs": [{
                "id": 25, "run_number": 25, "head_branch": "main",
                "head_sha": "runner-sha", "status": "in_progress",
                "created_at": "2026-12-15T10:00:00Z",
            }]}),
            response({"status": "ahead", "files": [
                {"filename": "scripts/verify_master_ready.py"},
            ]}),
            snapshot_response(datetime.now(timezone.utc).isoformat(), "checked_at"),
        ]
        result = ensure_engine_workflow("owner/repo", "token", "nexus-engine3.yml", "latest-main-sha")
        self.assertIn("current main in_progress run #25", result)
        post.assert_not_called()

    @patch("nexus.engine_supervisor.requests.post")
    @patch("nexus.engine_supervisor.requests.get")
    def test_telegram_listener_workflow_change_does_not_restart_engine3(self, get, post):
        get.side_effect = [
            response({"workflow_runs": [{
                "id": 25, "run_number": 25, "head_branch": "main",
                "head_sha": "runner-sha", "status": "in_progress",
                "created_at": "2026-12-15T10:00:00Z",
            }]}),
            response({"status": "ahead", "files": [
                {"filename": ".github/workflows/nexus-futures.yml"},
            ]}),
            snapshot_response(datetime.now(timezone.utc).isoformat(), "checked_at"),
        ]
        result = ensure_engine_workflow("owner/repo", "token", "nexus-engine3.yml", "latest-main-sha")
        self.assertIn("current main in_progress run #25", result)
        post.assert_not_called()

    @patch("nexus.engine_supervisor.requests.post")
    @patch("nexus.engine_supervisor.requests.get")
    def test_runner_ahead_of_supervisor_snapshot_by_data_commit_is_still_current(self, get, post):
        get.side_effect = [
            response({"workflow_runs": [{
                "id": 23, "run_number": 23, "head_branch": "main",
                "head_sha": "runner-data-sha", "status": "in_progress",
                "created_at": "2026-12-15T10:00:00Z",
            }]}),
            response(status=404),
            response({"status": "ahead", "files": [{"filename": "data/engine2_candidates.json"}]}),
            snapshot_response(datetime.now(timezone.utc).isoformat()),
        ]
        result = ensure_engine_workflow("owner/repo", "token", "nexus-engine2.yml", "older-code-sha")
        self.assertIn("current main in_progress run #23", result)
        post.assert_not_called()

    @patch("nexus.engine_supervisor.requests.post")
    @patch("nexus.engine_supervisor.requests.get")
    def test_engine1_restarts_after_recent_success_even_if_snapshot_is_fresh(self, get, post):
        completed = datetime.now(timezone.utc).isoformat()
        get.side_effect = [
            response({"workflow_runs": [{
                "id": 22, "run_number": 22, "head_branch": "main",
                "head_sha": "current-sha", "status": "completed",
                "conclusion": "success", "updated_at": completed,
            }]}),
            snapshot_response(completed),
        ]
        post.return_value = response(status=204)
        result = ensure_engine_workflow("owner/repo", "token", "nexus-engine1.yml", "current-sha")
        self.assertIn("dispatched current main", result)
        self.assertIn("/actions/workflows/nexus-engine1.yml/dispatches", post.call_args.args[0])

    @patch("nexus.engine_supervisor.requests.post")
    @patch("nexus.engine_supervisor.requests.get")
    def test_cancels_old_runner_and_dispatches_when_current_version_is_not_queued(self, get, post):
        get.return_value = response({"workflow_runs": [{
            "id": 12, "run_number": 12, "head_branch": "main",
            "head_sha": "old-sha", "status": "in_progress",
            "created_at": "2026-12-15T10:00:00Z",
        }]})
        post.side_effect = [response(status=202), response(status=204)]
        result = ensure_engine_workflow("owner/repo", "token", "nexus-engine3.yml", "current-sha")
        self.assertIn("dispatched current main", result)
        self.assertEqual(post.call_count, 2)
        self.assertIn("/actions/runs/12/cancel", post.call_args_list[0].args[0])
        self.assertIn("/dispatches", post.call_args_list[1].args[0])

    @patch("nexus.engine_supervisor.requests.post")
    @patch("nexus.engine_supervisor.requests.get")
    def test_recent_failed_engine_cycle_is_retried_even_with_fresh_old_snapshot(self, get, post):
        recent = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        get.side_effect = [
            response({"workflow_runs": [{
                "id": 42, "run_number": 42, "head_branch": "main",
                "head_sha": "current-sha", "status": "completed",
                "conclusion": "failure", "updated_at": recent,
            }]}),
            snapshot_response(datetime.now(timezone.utc).isoformat()),
        ]
        post.return_value = response(status=204)
        result = ensure_engine_workflow("owner/repo", "token", "nexus-engine1.yml", "current-sha")
        self.assertIn("dispatched current main", result)
        self.assertIn("/actions/workflows/nexus-engine1.yml/dispatches", post.call_args.args[0])

    @patch("nexus.engine_supervisor.requests.post")
    @patch("nexus.engine_supervisor.requests.get")
    def test_engine1_restarts_immediately_after_a_recently_completed_session(self, get, post):
        recent = datetime.now(timezone.utc).isoformat()
        get.side_effect = [
            response({"workflow_runs": [{
                "id": 41, "run_number": 41, "head_branch": "main",
                "head_sha": "current-sha", "status": "completed",
                "conclusion": "success", "updated_at": recent,
            }]}),
            snapshot_response(recent),
        ]
        post.return_value = response(status=204)
        result = ensure_engine_workflow("owner/repo", "token", "nexus-engine1.yml", "current-sha")
        self.assertIn("dispatched current main", result)
        self.assertIn("/actions/workflows/nexus-engine1.yml/dispatches", post.call_args.args[0])

    @patch("nexus.engine_supervisor.requests.post")
    @patch("nexus.engine_supervisor.requests.get")
    def test_engine1_is_dispatched_after_the_15_minute_refresh_interval(self, get, post):
        completed = (datetime.now(timezone.utc) - timedelta(minutes=16)).isoformat()
        get.side_effect = [
            response({"workflow_runs": [{
                "id": 40, "run_number": 40, "head_branch": "main",
                "head_sha": "current-sha", "status": "completed",
                "conclusion": "success", "updated_at": completed,
            }]}),
            snapshot_response(datetime.now(timezone.utc).isoformat()),
        ]
        post.return_value = response(status=204)
        result = ensure_engine_workflow("owner/repo", "token", "nexus-engine1.yml", "current-sha")
        self.assertIn("dispatched current main", result)
        self.assertIn("/actions/workflows/nexus-engine1.yml/dispatches", post.call_args.args[0])

    @patch("nexus.engine_supervisor.requests.post")
    @patch("nexus.engine_supervisor.requests.get")
    def test_stale_engine1_snapshot_forces_recovery_even_after_recent_success(self, get, post):
        completed = datetime.now(timezone.utc).isoformat()
        get.side_effect = [
            response({"workflow_runs": [{
                "id": 41, "run_number": 41, "head_branch": "main",
                "head_sha": "runner-sha", "status": "completed",
                "updated_at": completed,
            }]}),
            response({"status": "ahead", "files": [{"filename": "data/engine1_latest.json"}]}),
            snapshot_response("2026-12-15T00:00:00+00:00"),
        ]
        post.return_value = response(status=204)
        result = ensure_engine_workflow("owner/repo", "token", "nexus-engine1.yml", "new-data-sha")
        self.assertIn("dispatched current main", result)
        self.assertIn("/actions/workflows/nexus-engine1.yml/dispatches", post.call_args.args[0])

    @patch("nexus.engine_supervisor.requests.post")
    @patch("nexus.engine_supervisor.requests.get")
    def test_engine2_waits_for_fresh_engine1_snapshot(self, get, post):
        get.side_effect = [
            response({"workflow_runs": []}),
            response({"content": ""}),
        ]
        result = ensure_engine_workflow("owner/repo", "token", "nexus-engine2.yml", "current-sha")
        self.assertIn("waiting for an Engine 1 package no older than 15 minutes", result)
        post.assert_not_called()


    @patch("nexus.engine_supervisor.requests.post")
    @patch("nexus.engine_supervisor.requests.get")
    def test_guardian_recovers_missing_telegram_listener_without_touching_engines(self, get, post):
        get.return_value = response({"workflow_runs": []})
        post.return_value = response(status=204)
        from nexus.engine_supervisor import ensure_telegram_listener
        result = ensure_telegram_listener("owner/repo", "token", "current-sha")
        self.assertIn("dispatched recovery run", result)
        self.assertIn("/actions/workflows/nexus-futures.yml/dispatches", post.call_args.args[0])
        self.assertEqual(post.call_args.kwargs["json"], {"ref": "main"})

    @patch("nexus.engine_supervisor.requests.post")
    @patch("nexus.engine_supervisor.requests.get")
    def test_guardian_checks_listener_job_not_parent_workflow_status(self, get, post):
        get.side_effect = listener_run_responses({
            "id": 88, "run_number": 88, "head_branch": "main",
            "head_sha": "current-sha", "status": "pending",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }) + [response({"jobs": [{
            "id": 881, "name": "telegram-listener", "status": "in_progress",
        }]})]
        from nexus.engine_supervisor import ensure_telegram_listener
        result = ensure_telegram_listener("owner/repo", "token", "current-sha")
        self.assertIn("one current-main poller is active", result)
        post.assert_not_called()

    @patch("nexus.engine_supervisor.requests.post")
    @patch("nexus.engine_supervisor.requests.get")
    def test_guardian_cancels_stale_pending_listener_job_then_recovers(self, get, post):
        get.side_effect = listener_run_responses({
            "id": 89, "run_number": 89, "head_branch": "main",
            "head_sha": "current-sha", "status": "pending",
            "created_at": (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat(),
        }) + [response({"jobs": [{
            "id": 891, "name": "telegram-listener", "status": "pending",
        }]})]
        post.side_effect = [response(status=202), response(status=202), response(status=204)]
        from nexus.engine_supervisor import ensure_telegram_listener
        result = ensure_telegram_listener("owner/repo", "token", "current-sha")
        self.assertIn("dispatched recovery run", result)
        self.assertIn("cancelled duplicate/stale listener runs [89]", result)
        self.assertIn("/actions/runs/89/cancel", post.call_args_list[0].args[0])
        self.assertIn("/actions/runs/89/force-cancel", post.call_args_list[1].args[0])
        self.assertIn("/actions/workflows/nexus-futures.yml/dispatches", post.call_args_list[2].args[0])


    @patch("nexus.engine_supervisor.requests.post")
    @patch("nexus.engine_supervisor.requests.get")
    def test_guardian_cancels_stale_and_duplicate_telegram_pollers(self, get, post):
        now = datetime.now(timezone.utc)
        get.side_effect = listener_run_responses(
            {"id": 100, "run_number": 100, "head_branch": "main",
             "head_sha": "old-sha", "status": "in_progress",
             "created_at": (now - timedelta(minutes=5)).isoformat()},
            {"id": 101, "run_number": 101, "head_branch": "main",
             "head_sha": "current-sha", "status": "in_progress",
             "created_at": (now - timedelta(minutes=2)).isoformat()},
            {"id": 102, "run_number": 102, "head_branch": "main",
             "head_sha": "current-sha", "status": "pending",
             "created_at": (now - timedelta(minutes=1)).isoformat()},
        ) + [
            response({"jobs": [{"id": 1001, "name": "telegram-listener", "status": "in_progress"}]}),
            response({"jobs": [{"id": 1011, "name": "telegram-listener", "status": "in_progress"}]}),
            response({"jobs": [{"id": 1021, "name": "telegram-listener", "status": "pending"}]}),
            response({"status": "ahead", "files": [{"filename": "telegram_controller.py"}]}),
        ]
        post.side_effect = [response(status=202), response(status=202),
                            response(status=202), response(status=202)]
        from nexus.engine_supervisor import ensure_telegram_listener
        result = ensure_telegram_listener("owner/repo", "token", "current-sha")
        self.assertIn("one current-main poller is active in run #101", result)
        self.assertIn("cancelled duplicate/stale listener runs [100, 102]", result)
        self.assertEqual(post.call_count, 4)
        self.assertIn("/actions/runs/100/cancel", post.call_args_list[0].args[0])
        self.assertIn("/actions/runs/100/force-cancel", post.call_args_list[1].args[0])
        self.assertIn("/actions/runs/102/cancel", post.call_args_list[2].args[0])
        self.assertIn("/actions/runs/102/force-cancel", post.call_args_list[3].args[0])

    @patch("nexus.engine_supervisor.requests.post")
    @patch("nexus.engine_supervisor.requests.get")
    def test_guardian_waits_for_recent_pending_listener_job_instead_of_churning(self, get, post):
        get.side_effect = listener_run_responses({
            "id": 90, "run_number": 90, "head_branch": "main",
            "head_sha": "current-sha", "status": "pending",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }) + [response({"jobs": [{
            "id": 901, "name": "telegram-listener", "status": "pending",
        }]})]
        from nexus.engine_supervisor import ensure_telegram_listener
        result = ensure_telegram_listener("owner/repo", "token", "current-sha")
        self.assertIn("waiting for GitHub concurrency slot", result)
        post.assert_not_called()


    @patch("nexus.engine_supervisor.requests.post")
    @patch("nexus.engine_supervisor.requests.get")
    def test_guardian_skips_job_lookup_for_completed_workflow_runs(self, get, post):
        get.side_effect = listener_run_responses({
            "id": 81, "run_number": 81, "head_branch": "main",
            "head_sha": "current-sha", "status": "in_progress",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }) + [response({"jobs": [{
            "id": 811, "name": "telegram-listener", "status": "in_progress",
        }]})]
        from nexus.engine_supervisor import ensure_telegram_listener
        result = ensure_telegram_listener("owner/repo", "token", "current-sha")
        self.assertIn("one current-main poller is active", result)
        self.assertEqual(get.call_count, len(LISTENER_STATUSES) + 1)
        post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
