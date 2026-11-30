"""Resume one authorized research phase when included Codex usage returns."""

import argparse
import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path


IDENTIFIER = re.compile(r"[a-zA-Z0-9-]{8,80}")
THREAD_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
POLL_SECONDS = 45


class CodexReadError(RuntimeError):
    pass


class CodexReader:
    """Short-lived read-only JSON-RPC client for the local Codex process."""

    def __init__(self, codex):
        self.codex = codex

    def __enter__(self):
        self.process = subprocess.Popen(
            [self.codex, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.responses = queue.Queue()
        self.request_id = 0
        threading.Thread(target=self.collect, daemon=True).start()
        try:
            self.request("initialize", {
                "clientInfo": {"name": "research_orchestrator", "version": "1.1.0"},
            })
            self.write({"method": "initialized"})
        except Exception:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.process.stdin.close()
        self.process.stdout.close()

    def collect(self):
        for line in self.process.stdout:
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if isinstance(message, dict) and "id" in message:
                self.responses.put(message)
        self.responses.put(None)

    def write(self, message):
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def request(self, method, params=None):
        self.request_id += 1
        message = {"method": method, "id": self.request_id}
        if params is not None:
            message["params"] = params
        self.write(message)
        try:
            response = self.responses.get(timeout=15)
        except queue.Empty as error:
            raise CodexReadError(f"{method}: timeout") from error
        if not response or response.get("id") != self.request_id or "result" not in response:
            raise CodexReadError(f"{method}: response unavailable")
        return response["result"]

    def latest_turn(self, thread_id):
        data = self.request("thread/turns/list", {
            "threadId": thread_id, "limit": 1, "itemsView": "notLoaded",
        }).get("data")
        return data[0] if data else {}


def quota_state(usage):
    bucket = (usage.get("rateLimitsByLimitId") or {}).get("codex")
    if not bucket:
        legacy = usage.get("rateLimits") or {}
        bucket = legacy if legacy.get("limitId") in ("codex", None) else {}
    windows = [window for key in ("primary", "secondary") if (window := bucket.get(key))]
    exhausted = [window for window in windows if isinstance(window.get("usedPercent"), (float, int))
                 and window["usedPercent"] >= 100]
    reset_times = [window["resetsAt"] for window in exhausted if isinstance(window.get("resetsAt"), int)
                   and window["resetsAt"] > 0]
    usable = (usage.get("ordinaryUsageAllowed") is True and not exhausted
              and not bucket.get("rateLimitReachedType") and not bucket.get("spendControlReached"))
    return usable, max(reset_times, default=None)


def account_digest(usage):
    account = usage.get("accountId")
    if not isinstance(account, str) or not account:
        raise CodexReadError("Codex account identity unavailable")
    return hashlib.sha256(account.encode()).hexdigest()


def was_quota_failure(turn):
    error = turn.get("error") or {}
    return turn.get("status") == "failed" and (
        error.get("codexErrorInfo") == "usageLimitExceeded"
        or str(error.get("message", "")).lower().startswith((
            "you've hit your usage limit", "you have hit your usage limit",
        ))
    )


def recovery_state(checkpoint, turn, controller_turn_id):
    current = turn.get("id")
    if not current:
        return "observe"
    if current != controller_turn_id:
        return "superseded"
    if was_quota_failure(turn):
        return "quota"
    if checkpoint.get("stageStatus") == "waiting_quota" and turn.get("status") == "completed":
        return "quota"
    if turn.get("status") in {"completed", "failed"} or (
        turn.get("status") == "interrupted" and turn.get("completedAt") is not None
    ):
        return "stopped"
    # A separate app-server can project the desktop's active turn as
    # interrupted while its completion timestamp is still absent.
    return "observe"


def read_checkpoint(path):
    with path.open(encoding="utf-8-sig") as stream:
        return json.load(stream)


def is_armed(checkpoint, thread_id, stage_id, arm_id):
    settings = checkpoint.get("quotaAutoResume") or {}
    return (checkpoint.get("controllerThreadId") == thread_id
            and checkpoint.get("stageId") == stage_id
            and checkpoint.get("stageStatus") in {"running", "waiting_quota"}
            and settings.get("enabled") is True and settings.get("armId") == arm_id)


def write_status(path, state, **fields):
    record = {"state": state, "updatedAt": int(time.time()), **fields}
    temp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temp.write_text(json.dumps(record), encoding="utf-8")
    temp.replace(path)


def queue_resume(codex, thread_id, stage_id, arm_id):
    prompt = (
        f"$research-orchestrator:research-orchestrator quota-resume {stage_id} {arm_id}. "
        "Continue the authorized research phase from its existing checkpoint only if its stage ID "
        "and recovery ID still match and the phase is eligible. Check the existing worker turn, "
        "published artifacts and approvals before dispatching again. Resume in the same chat."
    )
    try:
        result = subprocess.run(
            [codex, "queue", "--resume", "--thread", thread_id, "--message", prompt],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        return "delivery_unknown"
    ack = re.search(rf"Queued message [\w-]+ for thread {re.escape(thread_id)}\b", result.stdout, re.I)
    if result.returncode or not ack:
        return "delivery_unknown"
    if "could not resume" in result.stderr.lower():
        return "queued_for_desktop"
    return "queued"


def watch(codex, path, thread_id, stage_id, arm_id, controller_turn_id, account):
    status_path = path.with_name(f"{path.stem}.{arm_id}.quota.json")
    claim_path = path.with_name(f"{path.stem}.{arm_id}.quota-claim")
    if claim_path.exists():
        return
    write_status(status_path, "watching")
    next_reset = None
    last_status = None
    while True:
        try:
            checkpoint = read_checkpoint(path)
            if not is_armed(checkpoint, thread_id, stage_id, arm_id):
                write_status(status_path, "disarmed")
                return
            with CodexReader(codex) as reader:
                state = recovery_state(checkpoint, reader.latest_turn(thread_id), controller_turn_id)
                if state in {"superseded", "stopped"}:
                    write_status(status_path, state)
                    return
                if state == "quota" and (next_reset is None or time.time() >= next_reset):
                    usage = reader.request("account/rateLimits/read")
                    if account_digest(usage) != account:
                        write_status(status_path, "account_changed")
                        return
                    available, next_reset = quota_state(usage)
                    if available:
                        fresh_checkpoint = read_checkpoint(path)
                        if not is_armed(fresh_checkpoint, thread_id, stage_id, arm_id):
                            write_status(status_path, "disarmed")
                            return
                        if recovery_state(fresh_checkpoint, reader.latest_turn(thread_id), controller_turn_id) != "quota":
                            continue
                        try:
                            with claim_path.open("x", encoding="utf-8") as claim:
                                claim.write(controller_turn_id)
                        except FileExistsError:
                            return
                        write_status(status_path, "submitting")
                        write_status(status_path, queue_resume(codex, thread_id, stage_id, arm_id))
                        return
                status = ("waiting_quota", next_reset) if state == "quota" else ("watching", None)
        except FileNotFoundError:
            return
        except (CodexReadError, OSError, ValueError):
            status = ("waiting_for_codex", next_reset)
        if status != last_status:
            write_status(status_path, status[0], resetsAt=status[1])
            last_status = status
        wait_seconds = POLL_SECONDS
        if next_reset is not None and next_reset > time.time():
            wait_seconds = min(600, max(1, next_reset - time.time()))
        time.sleep(wait_seconds)


def arm(codex, path):
    thread_id = os.environ.get("CODEX_THREAD_ID", "")
    if not THREAD_ID.fullmatch(thread_id):
        raise CodexReadError("This chat does not have a local Codex thread ID")
    checkpoint = read_checkpoint(path)
    stage_id = checkpoint.get("stageId", "")
    arm_id = (checkpoint.get("quotaAutoResume") or {}).get("armId", "")
    if not all(isinstance(value, str) and IDENTIFIER.fullmatch(value) for value in (stage_id, arm_id)):
        raise CodexReadError("Invalid stage or recovery ID")
    if not is_armed(checkpoint, thread_id, stage_id, arm_id):
        raise CodexReadError("This stage has no matching auto-resume authorization")
    if not path.is_absolute():
        raise CodexReadError("Pass the absolute checkpoint path")

    with CodexReader(codex) as reader:
        turn = reader.latest_turn(thread_id)
        controller_turn_id = turn.get("id")
        account = account_digest(reader.request("account/rateLimits/read"))
    if not controller_turn_id or turn.get("completedAt") is not None or turn.get("status") in {"completed", "failed"}:
        raise CodexReadError("The current turn is not yet visible as an ongoing turn")

    args = [sys.executable, str(Path(__file__).resolve()), "watch", str(path), thread_id,
            stage_id, arm_id, controller_turn_id, account]
    options = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if os.name == "nt":
        detached = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        try:
            child = subprocess.Popen(args, creationflags=detached | subprocess.CREATE_BREAKAWAY_FROM_JOB, **options)
        except PermissionError:
            child = subprocess.Popen(args, creationflags=detached, **options)
    else:
        child = subprocess.Popen(args, start_new_session=True, **options)

    status_path = path.with_name(f"{path.stem}.{arm_id}.quota.json")
    for _ in range(20):
        if status_path.is_file():
            return {"state": "armed", "statusPath": str(status_path)}
        if child.poll() is not None:
            break
        time.sleep(0.1)
    raise CodexReadError("The background watcher did not confirm it started")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("probe")
    commands.add_parser("arm").add_argument("checkpoint", type=Path)
    background = commands.add_parser("watch", help=argparse.SUPPRESS)
    background.add_argument("checkpoint", type=Path)
    for argument in ("thread_id", "stage_id", "arm_id", "turn_id", "account"):
        background.add_argument(argument)
    args = parser.parse_args()
    codex = shutil.which("codex")
    if not codex:
        parser.exit(1, "Codex CLI is unavailable.\n")
    try:
        if args.action == "watch":
            watch(codex, args.checkpoint, args.thread_id, args.stage_id, args.arm_id, args.turn_id, args.account)
        elif args.action == "arm":
            print(json.dumps(arm(codex, args.checkpoint)))
        else:
            with CodexReader(codex) as reader:
                usage = reader.request("account/rateLimits/read")
            account_digest(usage)
            available, resets_at = quota_state(usage)
            print(json.dumps({"ordinaryUsageAllowed": available, "blockingResetAt": resets_at}))
    except (CodexReadError, OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
