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
import tempfile
import threading
import time
from pathlib import Path


IDENTIFIER = re.compile(r"[a-zA-Z0-9-]{8,80}")
THREAD_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
POLL_SECONDS = 45
CLIENT_VERSION = "1.1.1"


class CodexReadError(RuntimeError):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


def safe_diagnostic(value, limit=400):
    value = re.sub(r"\x1b\[[0-9;]*m", "", str(value))
    value = re.sub(r"(?i)(\bbearer\s+|\b(?:access[_-]?token|api[_-]?key)\s*[:=]\s*)[^\s,;]+",
                   r"\1[redacted]", value)
    value = re.sub(r"\b(?:sk-|gh[pousr]_|eyJ)[a-zA-Z0-9_.-]{16,}", "[redacted]", value)
    return " ".join(value.split())[:limit]


class CodexReader:
    """Prefer a running app-server and fall back to a short-lived reader."""

    def __init__(self, codex):
        self.codex = codex

    def __enter__(self):
        failures = []
        for transport, arguments in (("proxy", ["proxy"]), ("stdio", [])):
            try:
                self.connect(arguments)
            except (CodexReadError, OSError) as error:
                failures.append(f"{transport}: {error}")
                continue
            self.transport = transport
            return self
        raise CodexReadError("Could not connect to Codex app-server. " + " | ".join(failures))

    def connect(self, arguments):
        self.diagnostics = tempfile.TemporaryFile()
        self.process = None
        try:
            self.process = subprocess.Popen(
                [self.codex, "app-server", *arguments], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=self.diagnostics, text=True, encoding="utf-8", errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self.responses = queue.Queue()
            self.request_id = 0
            threading.Thread(target=self.collect, args=(self.process.stdout, self.responses),
                             daemon=True).start()
            self.request("initialize", {
                "clientInfo": {"name": "research_orchestrator", "version": CLIENT_VERSION},
            })
            self.write({"method": "initialized"})
        except (CodexReadError, OSError) as error:
            self.stop_process()
            tail = self.diagnostic_tail()
            self.diagnostics.close()
            detail = f" ({tail})" if tail else ""
            raise CodexReadError(safe_diagnostic(error) + detail) from error

    def __exit__(self, *_):
        self.stop_process()
        self.diagnostics.close()

    def stop_process(self):
        if not self.process:
            return
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.process.stdin.close()
        self.process.stdout.close()

    def diagnostic_tail(self):
        end = self.diagnostics.seek(0, os.SEEK_END)
        self.diagnostics.seek(max(0, end - 4096), os.SEEK_SET)
        lines = self.diagnostics.read().decode("utf-8", "replace").strip().splitlines()
        details = [line for line in lines if re.search(
            r"sqlite|database|migration|locked|denied|access|app-server|connection|sock", line, re.I,
        )]
        return safe_diagnostic(" | ".join(details[-3:] or lines[-2:]))

    @staticmethod
    def collect(stdout, responses):
        for line in stdout:
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if isinstance(message, dict) and "id" in message and ("result" in message or "error" in message):
                responses.put(message)
        responses.put(None)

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
        if not response or response.get("id") != self.request_id:
            raise CodexReadError(f"{method}: response unavailable")
        if "error" in response:
            error = response["error"]
            code = error.get("code")
            raise CodexReadError(f"{method} [{code}]: {safe_diagnostic(error.get('message', ''))}", code)
        if not isinstance(response.get("result"), dict):
            raise CodexReadError(f"{method}: unexpected result")
        return response["result"]

    def latest_turn(self, thread_id):
        try:
            data = self.request("thread/turns/list", {
                "threadId": thread_id, "limit": 1, "itemsView": "notLoaded",
            }).get("data")
            return data[0] if data else {}
        except CodexReadError as error:
            unsupported = error.code in {-32600, -32602} and re.search(
                r"unknown variant|unsupported|not supported", str(error), re.I,
            )
            if error.code != -32601 and not unsupported:
                raise
            thread = self.request("thread/read", {"threadId": thread_id, "includeTurns": True}).get("thread") or {}
            if thread.get("id") != thread_id:
                return {}
            turns = thread.get("turns") or []
            return {key: turns[-1].get(key) for key in ("id", "status", "error", "completedAt")} if turns else {}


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


def supports_queue_resume(codex):
    try:
        result = subprocess.run(
            [codex, "queue", "--help"], capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and all(
        option in result.stdout for option in ("--resume", "--thread", "--message")
    )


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
        except (CodexReadError, OSError, ValueError) as error:
            status = ("waiting_for_codex", next_reset, safe_diagnostic(error, limit=1000))
        if status != last_status:
            fields = {"resetsAt": status[1]}
            if len(status) > 2:
                fields["detail"] = status[2]
            write_status(status_path, status[0], **fields)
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
    if not supports_queue_resume(codex):
        raise CodexReadError("The selected Codex CLI lacks 'codex queue --resume'. "
                             "Update it or use --codex-bin with a compatible executable.")

    with CodexReader(codex) as reader:
        turn = reader.latest_turn(thread_id)
        controller_turn_id = turn.get("id")
        account = account_digest(reader.request("account/rateLimits/read"))
    if not controller_turn_id or turn.get("completedAt") is not None or turn.get("status") in {"completed", "failed"}:
        raise CodexReadError("The current turn is not yet visible as an ongoing turn")

    args = [sys.executable, str(Path(__file__).resolve()), "--codex-bin", codex, "watch", str(path), thread_id,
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
    parser.add_argument("--codex-bin", help="Use the specified Codex CLI executable instead of PATH.")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("probe").add_argument("--current-thread", action="store_true")
    commands.add_parser("arm").add_argument("checkpoint", type=Path)
    background = commands.add_parser("watch", help=argparse.SUPPRESS)
    background.add_argument("checkpoint", type=Path)
    for argument in ("thread_id", "stage_id", "arm_id", "turn_id", "account"):
        background.add_argument(argument)
    args = parser.parse_args()
    codex = shutil.which(args.codex_bin or "codex")
    if not codex:
        parser.exit(1, "Codex CLI is unavailable.\n")
    try:
        if args.action == "watch":
            watch(codex, args.checkpoint, args.thread_id, args.stage_id, args.arm_id, args.turn_id, args.account)
        elif args.action == "arm":
            print(json.dumps(arm(codex, args.checkpoint)))
        else:
            result = {"queueResumeAvailable": supports_queue_resume(codex)}
            try:
                with CodexReader(codex) as reader:
                    result["transport"] = reader.transport
                    usage = reader.request("account/rateLimits/read")
                    account_digest(usage)
                    available, resets_at = quota_state(usage)
                    result.update(ordinaryUsageAllowed=available, blockingResetAt=resets_at)
                    if args.current_thread:
                        thread_id = os.environ.get("CODEX_THREAD_ID", "")
                        if not THREAD_ID.fullmatch(thread_id):
                            raise CodexReadError("CODEX_THREAD_ID is unavailable in this shell")
                        result["currentTurnVisible"] = bool(reader.latest_turn(thread_id).get("id"))
            except (CodexReadError, OSError, ValueError) as error:
                result["readError"] = safe_diagnostic(error, limit=1000)
            print(json.dumps(result))
            if "readError" in result or not result["queueResumeAvailable"]:
                raise SystemExit(1)
    except (CodexReadError, OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
