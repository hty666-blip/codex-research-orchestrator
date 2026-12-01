import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


SCRIPT = (
    Path(__file__).resolve().parents[1] / "plugins" / "research-orchestrator"
    / "skills" / "research-orchestrator" / "scripts" / "quota-resume.py"
)
SPEC = importlib.util.spec_from_file_location("quota_resume", SCRIPT)
resume = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(resume)

THREAD = "00000000-0000-4000-8000-000000000017"
STAGE = "literature-01"
ARM = "recovery-01"
TURN = "original-turn"
ACCOUNT = "test-account"
QUOTA_ERROR = {"id": TURN, "status": "failed", "error": {"codexErrorInfo": "usageLimitExceeded"}}


def usage(ordinary=True, short=15, weekly=38, account=ACCOUNT):
    return {
        "accountId": account,
        "ordinaryUsageAllowed": ordinary,
        "rateLimitsByLimitId": {
            "codex": {
                "primary": {"usedPercent": short, "resetsAt": 900},
                "secondary": {"usedPercent": weekly, "resetsAt": 1800},
            },
        },
    }


def checkpoint(stage_status="running", enabled=True):
    return {
        "controllerThreadId": THREAD,
        "stageId": STAGE,
        "stageStatus": stage_status,
        "quotaAutoResume": {"enabled": enabled, "armId": ARM},
    }


class QuotaResumeTests(unittest.TestCase):
    def run_watcher(self, path):
        resume.watch("codex", path, THREAD, STAGE, ARM, TURN, resume.account_digest(usage()))
        return json.loads(path.with_name(f"{path.stem}.{ARM}.quota.json").read_text())

    def test_waits_for_the_latest_exhausted_window_and_included_usage(self):
        self.assertEqual(resume.quota_state(usage(False, 100, 100)), (False, 1800))
        self.assertEqual(resume.quota_state(usage(False, 25, 100)), (False, 1800))
        self.assertEqual(resume.quota_state(usage(False)), (False, None))
        self.assertEqual(resume.quota_state(usage()), (True, None))

    def test_only_the_matching_quota_stopped_turn_can_trigger_recovery(self):
        self.assertEqual(resume.recovery_state(checkpoint(), QUOTA_ERROR, TURN), "quota")
        self.assertEqual(resume.recovery_state(checkpoint(), QUOTA_ERROR, "old-turn"), "superseded")
        cancelled = {"id": TURN, "status": "interrupted", "completedAt": 120}
        self.assertEqual(resume.recovery_state(checkpoint(), cancelled, TURN), "stopped")
        active_projection = {"id": TURN, "status": "interrupted", "completedAt": None}
        self.assertEqual(resume.recovery_state(checkpoint(), active_projection, TURN), "observe")
        completed = {"id": TURN, "status": "completed"}
        self.assertEqual(resume.recovery_state(checkpoint("waiting_quota"), completed, TURN), "quota")
        self.assertEqual(resume.recovery_state(checkpoint(), completed, TURN), "stopped")

    def test_waits_until_reset_rechecks_and_queues_once_even_after_an_uncertain_delivery(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "active.json"
            path.write_text(json.dumps(checkpoint()))
            with (
                patch.object(resume, "CodexReader") as reader,
                patch.object(resume, "queue_resume", return_value="delivery_unknown") as submit,
                patch.object(resume.time, "time", side_effect=lambda: clock[0]),
                patch.object(resume.time, "sleep", side_effect=lambda _: clock.__setitem__(0, 1800)),
            ):
                clock = [600]
                rpc = reader.return_value.__enter__.return_value
                rpc.latest_turn.return_value = QUOTA_ERROR
                rpc.request.side_effect = [usage(False, 100, 100), usage()]
                self.assertEqual(self.run_watcher(path)["state"], "delivery_unknown")
                self.assertEqual(rpc.request.call_count, 2)
                self.assertEqual(self.run_watcher(path)["state"], "delivery_unknown")
                submit.assert_called_once_with("codex", THREAD, STAGE, ARM)

    def test_checks_for_shutdown_or_user_activity_after_the_quota_read(self):
        for change in ("paused", "different-turn", "account"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "active.json"
                path.write_text(json.dumps(checkpoint()))

                def read_quota(_):
                    if change == "paused":
                        path.write_text(json.dumps(checkpoint("paused")))
                    return usage(account="another-account" if change == "account" else ACCOUNT)

                with patch.object(resume, "CodexReader") as reader, patch.object(resume, "queue_resume") as submit:
                    rpc = reader.return_value.__enter__.return_value
                    rpc.request.side_effect = read_quota
                    rpc.latest_turn.side_effect = [
                        QUOTA_ERROR,
                        {"id": "different-turn", "status": "inProgress"},
                        {"id": "different-turn", "status": "inProgress"},
                    ]
                    outcome = {"paused": "disarmed", "different-turn": "superseded", "account": "account_changed"}
                    self.assertEqual(self.run_watcher(path)["state"], outcome[change])
                    submit.assert_not_called()

    def test_distinguishes_acknowledged_queue_from_an_unconfirmed_wake(self):
        stdout = f"Queued message recovery-item for thread {THREAD}.\n"
        with patch.object(resume.subprocess, "run") as launch:
            launch.return_value = subprocess.CompletedProcess([], 0, stdout, "")
            self.assertEqual(resume.queue_resume("codex", THREAD, STAGE, ARM), "queued")
            command = launch.call_args.args[0]
            self.assertEqual(command[:5], ["codex", "queue", "--resume", "--thread", THREAD])
            self.assertIn(f"quota-resume {STAGE} {ARM}", command[-1])
            launch.return_value.stderr = "Warning: message was queued, but could not resume thread"
            self.assertEqual(resume.queue_resume("codex", THREAD, STAGE, ARM), "queued_for_desktop")
            launch.return_value.stdout = "No acknowledgement"
            self.assertEqual(resume.queue_resume("codex", THREAD, STAGE, ARM), "delivery_unknown")

    def test_prefers_a_running_server_and_falls_back_to_stdio_if_unavailable(self):
        reader = resume.CodexReader("codex")
        with patch.object(reader, "connect") as connect, patch.object(reader, "stop_process"):
            connect.side_effect = [resume.CodexReadError("no socket"), None]
            self.assertIs(reader.__enter__(), reader)
            self.assertEqual(reader.transport, "stdio")
            self.assertEqual([call.args[0] for call in connect.call_args_list], [["proxy"], []])

        with patch.object(reader, "connect") as connect:
            self.assertIs(reader.__enter__(), reader)
            self.assertEqual(reader.transport, "proxy")
            connect.assert_called_once_with(["proxy"])

    def test_reports_sqlite_startup_error_and_suppresses_credentials(self):
        popen = subprocess.Popen

        def fail_to_start(args, **kwargs):
            line = ("Error: cannot connect to app-server socket" if args[-1] == "proxy" else
                    "Error: SQLite (code: 14) unable to open database file; access_token=private-value")
            script = f"import sys; sys.stderr.write({line!r}); sys.exit(1)"
            return popen([sys.executable, "-c", script], **kwargs)

        with patch.object(resume.subprocess, "Popen", side_effect=fail_to_start):
            with self.assertRaises(resume.CodexReadError) as caught:
                with resume.CodexReader("codex"):
                    self.fail("an inaccessible database cannot initialize")
        detail = str(caught.exception)
        self.assertIn("proxy:", detail)
        self.assertIn("SQLite (code: 14) unable to open database file", detail)
        self.assertIn("access_token=[redacted]", detail)
        self.assertNotIn("private-value", detail)

    def test_only_unsupported_history_calls_try_legacy_thread_read(self):
        reader = resume.CodexReader("codex")
        legacy = {"thread": {"id": THREAD, "turns": [
            {"id": TURN, "status": "completed", "items": ["unrelated transcript"]},
        ]}}
        with patch.object(reader, "request", side_effect=[
            resume.CodexReadError("Unknown method", -32601), legacy,
        ]) as rpc:
            turn = reader.latest_turn(THREAD)
            self.assertEqual(turn["id"], TURN)
            self.assertNotIn("items", turn)
            self.assertEqual(rpc.call_args.args, ("thread/read", {"threadId": THREAD, "includeTurns": True}))

        with patch.object(reader, "request", side_effect=resume.CodexReadError("denied", -32000)) as rpc:
            with self.assertRaises(resume.CodexReadError):
                reader.latest_turn(THREAD)
            self.assertEqual(rpc.call_count, 1)

    def test_old_cli_cannot_arm_the_watcher(self):
        with patch.object(resume.subprocess, "run") as process:
            process.return_value = subprocess.CompletedProcess([], 2, "", "unrecognized subcommand 'queue'")
            self.assertFalse(resume.supports_queue_resume("codex"))
            process.return_value = subprocess.CompletedProcess([], 0, "--resume --thread --message", "")
            self.assertTrue(resume.supports_queue_resume("codex"))


if __name__ == "__main__":
    unittest.main()
