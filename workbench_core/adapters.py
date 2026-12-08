"""Read-only CLI and demo adapters for Workbench desks.

Every CLI adapter runs inside its desk's configured workspace with read-only
flags and reports only states it has actually observed:
  stand-in      no live adapter configured
  ready         provider CLI found locally, no reply confirmed yet
  connected     last turn completed; confirmed_at records when
  disconnected  CLI unavailable or last turn failed
  demo          offline echo adapter with visibly labelled replies
"""

import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from . import stats
from .store import now

PLANNING_PREAMBLE = (
    "You are talking in a local planning chat inside Workbench. "
    "This is discussion only: do not edit files, run Git write commands, push, or start "
    "repository work. Keep replies short and plain.\n\nUser says:\n"
)
MEETING_PREAMBLE = (
    "You are {name} ({role}) in the Workbench Meeting Room for project {project}. "
    "Attendees in this meeting: {attendees}. {agenda_line}"
    "This is a shared planning discussion only: do not edit files, run Git write commands, "
    "or push. Reply as {name} only, concisely and in plain English.\n\n"
    "Recent meeting transcript:\n{transcript}\n\n{instruction}"
)
TURN_TIMEOUT = 600


def child_env():
    """Environment for a provider CLI with inherited Git selectors and parent markers stripped."""
    return {
        k: v for k, v in os.environ.items()
        if not k.upper().startswith(("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_CONFIG",
                                     "CLAUDECODE", "CLAUDE_CODE_"))
    }


class Adapter:
    kind = "stand-in"

    def __init__(self, project, desk_id, identity, workspace, store, context_fn=None):
        self.project, self.desk_id, self.identity = project, desk_id, identity
        self.workspace, self.store = workspace, store
        self.context_fn = context_fn
        self.working = False
        self.lock = threading.Lock()

    def _session(self):
        return self.store.read_json("sessions", {}).get(f"{self.project}--{self.desk_id}", {})

    def _save_session(self, **changes):
        key = f"{self.project}--{self.desk_id}"
        def mutate(sessions):
            sessions[key] = {**sessions.get(key, {}), **changes}
        self.store.update_json("sessions", dict, mutate)

    def status(self):
        return {"connection": "stand-in", "working": False, "confirmed_at": None,
                "detail": f"{self.identity['name']} has no live adapter configured yet."}

    def send(self, text):
        self.store.append(self.project, self.desk_id, "user", text)
        self.store.append(self.project, self.desk_id, "system",
                          f"Not delivered: {self.identity['name']} has no live adapter configured yet.")
        return None

    def reset_thread(self):
        if self.working:
            return f"{self.identity['name']} is still replying."
        self._save_session(thread_id=None, last_error=None)
        stats.reset_thread_usage(self.store, self.project, self.desk_id)
        self.store.append(self.project, self.desk_id, "system",
                          "Started a fresh thread. Earlier messages stay in the log above.")
        return None

    def send_meeting(self, prompt, on_done=None):
        self.store.append(self.project, "meeting", "system",
                          f"Not delivered to {self.identity['name']}: no live adapter configured yet.",
                          speaker=self.desk_id, speaker_name=self.identity["name"])
        if on_done:
            on_done()
        return None

    def recover(self):
        session = self._session()
        if session.get("turn_open"):
            self._save_session(turn_open=False)
            self.store.append(self.project, self.desk_id, "system",
                              "The app closed while a reply was in progress. That reply was not received.")


class CLIAdapter(Adapter):
    """A local provider CLI invoked one process per turn, resuming one thread."""
    binary_name = ""
    label = ""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.binary = shutil.which(self.binary_name)
        self.version = None
        self.probing = bool(self.binary)
        if self.binary:
            threading.Thread(target=self._probe_bg, daemon=True).start()

    def _probe_bg(self):
        try:
            self.probe()
        finally:
            self.probing = False

    def probe(self):
        self.version = None
        if not self.binary:
            return
        try:
            result = subprocess.run([self.binary, "--version"], capture_output=True, text=True,
                                    timeout=20, encoding="utf-8", errors="replace", env=child_env())
            if result.returncode == 0 and result.stdout.strip():
                self.version = f"{self.label} {result.stdout.strip()}"
        except (OSError, subprocess.SubprocessError):
            pass

    def status(self):
        session = self._session()
        base = {"working": self.working, "confirmed_at": session.get("confirmed_at"),
                "thread": bool(session.get("thread_id"))}
        if self.probing:
            return {**base, "connection": "ready", "detail": f"Checking {self.label} CLI…"}
        if not self.binary or not self.version:
            return {**base, "connection": "disconnected",
                    "detail": f"The {self.label} CLI didn't answer on this machine."}
        if session.get("last_error"):
            return {**base, "connection": "disconnected", "detail": session["last_error"]}
        if session.get("confirmed_at"):
            return {**base, "connection": "connected", "detail": self.version}
        return {**base, "connection": "ready",
                "detail": f"{self.version} answered locally. No reply confirmed yet."}

    def send(self, text):
        if not self.lock.acquire(blocking=False):
            return f"{self.identity['name']} is still replying."
        self.store.append(self.project, self.desk_id, "user", text)
        self.working = True
        self._save_session(turn_open=True)
        threading.Thread(target=self._turn, args=(text,), daemon=True).start()
        return None

    def send_meeting(self, prompt, on_done=None):
        if not self.lock.acquire(blocking=False):
            return f"{self.identity['name']} is still replying."
        self.working = True
        threading.Thread(target=self._meeting_turn, args=(prompt, on_done), daemon=True).start()
        return None

    def _meeting_turn(self, prompt, on_done):
        started = time.monotonic()
        self._last_usage = None
        try:
            reply, _, error = self.run_turn(None, prompt)
        except subprocess.TimeoutExpired:
            reply, error = None, f"No reply after {TURN_TIMEOUT // 60} minutes."
        except OSError as problem:
            reply, error = None, f"{self.label} could not start: {problem}"
        seconds = round(time.monotonic() - started)
        usage = stats.record_usage(self.store, self.project, self.desk_id, self._last_usage, seconds=seconds)
        if reply and not error:
            extra = {"usage": usage} if usage else {}
            self.store.append(self.project, "meeting", "agent", reply,
                              speaker=self.desk_id, speaker_name=self.identity["name"], seconds=seconds, **extra)
            self._save_session(confirmed_at=now(), last_error=None)
        else:
            message = error or f"{self.label} finished without a reply."
            self.store.append(self.project, "meeting", "system",
                              f"{self.identity['name']}: {message}",
                              speaker=self.desk_id, speaker_name=self.identity["name"])
            self._save_session(last_error=message)
        self.working = False
        self.lock.release()
        if on_done:
            on_done()

    def run_turn(self, thread_id, prompt):
        raise NotImplementedError

    def _turn(self, text):
        thread_id = self._session().get("thread_id")
        if thread_id:
            prompt = text
        else:
            note = (self.context_fn() or "").strip() if callable(self.context_fn) else ""
            extra = f"[Project context: {note}]\n\n" if note else ""
            prompt = PLANNING_PREAMBLE + extra + text
        started = time.monotonic()
        self._last_usage = None
        try:
            reply, thread_id, error = self.run_turn(thread_id, prompt)
        except subprocess.TimeoutExpired:
            reply, error = None, f"No reply after {TURN_TIMEOUT // 60} minutes."
        except OSError as problem:
            reply, error = None, f"{self.label} could not start: {problem}"
        seconds = round(time.monotonic() - started)
        usage = stats.record_usage(self.store, self.project, self.desk_id, self._last_usage, seconds=seconds)
        if reply and not error:
            extra = {"usage": usage} if usage else {}
            self.store.append(self.project, self.desk_id, "agent", reply, seconds=seconds, **extra)
            self._save_session(thread_id=thread_id, confirmed_at=now(), last_error=None, turn_open=False)
        else:
            message = error or f"{self.label} finished without a reply."
            self.store.append(self.project, self.desk_id, "system", f"Not received: {message}")
            self._save_session(thread_id=thread_id, last_error=message, turn_open=False)
        self.working = False
        self.lock.release()

    @staticmethod
    def _tail(result):
        lines = (result.stderr or result.stdout or "").strip().splitlines()
        return lines[-1][:200] if lines else "no output"


class CodexAdapter(CLIAdapter):
    """Codex CLI in read-only sandbox mode inside the desk's workspace."""
    kind = "codex"
    binary_name = "codex"
    label = "Codex"

    def run_turn(self, thread_id, prompt):
        handle, last_file = tempfile.mkstemp(prefix="workbench-codex-", suffix=".txt")
        os.close(handle)
        command = [self.binary, "exec", "--json", "-o", last_file,
                   "-c", 'sandbox_mode="read-only"', "-C", str(self.workspace)]
        if thread_id:
            command += ["resume", thread_id]
        command.append("-")
        reply = error = None
        try:
            result = subprocess.run(command, input=prompt, capture_output=True, text=True,
                                    timeout=TURN_TIMEOUT, encoding="utf-8", errors="replace",
                                    env=child_env())
            for line in result.stdout.splitlines():
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                kind = event.get("type", "")
                if kind == "thread.started" and event.get("thread_id"):
                    thread_id = event["thread_id"]
                elif kind == "item.completed":
                    item = event.get("item", {})
                    if item.get("type") in ("agent_message", "assistant_message") and item.get("text"):
                        reply = item["text"]
                elif kind == "turn.completed" and isinstance(event.get("usage"), dict):
                    u = event["usage"]
                    inp = int(u.get("input_tokens") or 0)
                    out = int(u.get("output_tokens") or 0)
                    self._last_usage = {
                        "input_tokens": inp,
                        "output_tokens": out,
                        "cache_read_tokens": int(u.get("cached_input_tokens") or u.get("cache_read_input_tokens") or 0),
                        "total_tokens": int(u.get("total_tokens") or (inp + out)),
                    }
                elif kind in ("turn.failed", "error"):
                    detail = event.get("error") or event.get("message") or "Codex reported an error."
                    error = detail.get("message", str(detail)) if isinstance(detail, dict) else str(detail)
            saved = Path(last_file).read_text(encoding="utf-8").strip() if Path(last_file).exists() else ""
            reply = reply or saved or None
            if result.returncode and not reply:
                error = error or f"Codex exited with code {result.returncode}: {self._tail(result)}"
        finally:
            Path(last_file).unlink(missing_ok=True)
        return reply, thread_id, error


class ClaudeAdapter(CLIAdapter):
    """Claude Code in restricted print mode with read-only tools."""
    kind = "claude"
    binary_name = "claude"
    label = "Claude Code"

    def run_turn(self, thread_id, prompt):
        command = [self.binary, "-p", "--output-format", "json", "--restricted",
                   "--tools", "Read,Grep,Glob", "--strict-mcp-config"]
        if thread_id:
            command += ["--resume", thread_id]
        result = subprocess.run(command, input=prompt, capture_output=True, text=True,
                                timeout=TURN_TIMEOUT, encoding="utf-8", errors="replace",
                                cwd=str(self.workspace), env=child_env())
        try:
            data = json.loads(result.stdout.strip().splitlines()[-1])
        except (json.JSONDecodeError, IndexError):
            return None, thread_id, f"Claude Code exited with code {result.returncode}: {self._tail(result)}"
        thread_id = data.get("session_id") or thread_id
        if isinstance(data.get("usage"), dict):
            u = data["usage"]
            inp = int(u.get("input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0) + int(u.get("cache_read_input_tokens") or 0)
            out = int(u.get("output_tokens") or 0)
            self._last_usage = {
                "input_tokens": inp,
                "output_tokens": out,
                "cache_read_tokens": int(u.get("cache_read_input_tokens") or 0),
                "total_tokens": inp + out,
            }
        if data.get("is_error") or data.get("subtype") not in (None, "success"):
            detail = data.get("result") or data.get("subtype") or "Claude Code reported an error."
            return None, thread_id, str(detail)[:300]
        return (data.get("result") or "").strip() or None, thread_id, None


class AgyAdapter(CLIAdapter):
    """Antigravity CLI in read-only plan mode with sandbox restrictions."""
    kind = "agy"
    binary_name = "agy"
    label = "Antigravity CLI"

    def run_turn(self, thread_id, prompt):
        command = [self.binary, "--output-format", "json", "--mode", "plan", "--sandbox"]
        if thread_id:
            command += ["--resume", thread_id]
        command.append(f"--print={prompt}")
        result = subprocess.run(command, capture_output=True, text=True,
                                timeout=TURN_TIMEOUT, encoding="utf-8", errors="replace",
                                cwd=str(self.workspace), env=child_env())
        data = None
        for line in reversed(result.stdout.splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                parsed = json.loads(line)
                if isinstance(parsed, dict):
                    data = parsed
                    break
            except json.JSONDecodeError:
                continue
        if data is None:
            return None, thread_id, f"Antigravity CLI exited with code {result.returncode}: {self._tail(result)}"
        thread_id = data.get("conversation_id") or thread_id
        stats_obj = data.get("stats") or data.get("usage")
        if isinstance(stats_obj, dict):
            inp = int(stats_obj.get("input_tokens") or stats_obj.get("prompt_tokens") or 0)
            out = int(stats_obj.get("output_tokens") or stats_obj.get("candidates_tokens") or 0)
            think = int(stats_obj.get("thinking_tokens") or stats_obj.get("thoughts_tokens") or 0)
            self._last_usage = {
                "input_tokens": inp,
                "output_tokens": out,
                "thinking_tokens": think,
                "cache_read_tokens": int(stats_obj.get("cache_read_tokens") or stats_obj.get("cached_tokens") or 0),
                "total_tokens": int(stats_obj.get("total_tokens") or (inp + out + think)),
            }
        if data.get("status") != "SUCCESS" or data.get("error"):
            detail = data.get("error") or data.get("status") or "Antigravity CLI reported an error."
            return None, thread_id, str(detail)[:300]
        return (data.get("response") or "").strip() or None, thread_id, None


class DemoAdapter(Adapter):
    """Offline stand-in for trying the Workbench without a provider CLI."""
    kind = "demo"

    def status(self):
        return {"connection": "demo", "working": self.working, "confirmed_at": None,
                "detail": "Demo adapter: replies are generated locally, not by a provider."}

    def send(self, text):
        if not self.lock.acquire(blocking=False):
            return f"{self.identity['name']} is still replying."
        self.store.append(self.project, self.desk_id, "user", text)
        self.working = True
        self._save_session(turn_open=True)

        def finish():
            time.sleep(float(os.environ.get("WORKBENCH_DEMO_DELAY", "1.2")))
            self.store.append(self.project, self.desk_id, "agent",
                              f"(demo) Echo from {self.identity['name']}: {text}", demo=True)
            self._save_session(turn_open=False)
            self.working = False
            self.lock.release()

        threading.Thread(target=finish, daemon=True).start()
        return None

    def send_meeting(self, prompt, on_done=None):
        if not self.lock.acquire(blocking=False):
            return f"{self.identity['name']} is still replying."
        self.working = True

        def finish():
            time.sleep(float(os.environ.get("WORKBENCH_DEMO_DELAY", "1.2")))
            last = prompt.strip().splitlines()[-1] if prompt.strip() else ""
            self.store.append(self.project, "meeting", "agent",
                              f"(demo) Meeting reply from {self.identity['name']}: {last[:120]}",
                              speaker=self.desk_id, speaker_name=self.identity["name"], demo=True)
            self.working = False
            self.lock.release()
            if on_done:
                on_done()

        threading.Thread(target=finish, daemon=True).start()
        return None


ADAPTERS = {
    "codex": CodexAdapter,
    "claude": ClaudeAdapter,
    "agy": AgyAdapter,
    "demo": DemoAdapter,
    "stand-in": Adapter,
}
