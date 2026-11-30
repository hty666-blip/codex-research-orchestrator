import importlib.util
import json
import subprocess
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


if __name__ == "__main__":
    unittest.main()
