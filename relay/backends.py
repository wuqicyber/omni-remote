"""Multi-backend adapters for omni-remote: herdr-core (Herdr.app / hc) and Rex.

Herdr TUI remains handled directly by relay/herdr_relay.py so existing behaviour
and tests stay untouched. This module adds discovery, polling, workspace/tab
mapping, screen reads, input delivery, key normalization, focus, and rename for:

- `herdr-core` (`hc` + optional `herdr-app` space layout) -> pane_id `hc:<id>`
- `rex` (Superlogical Rex server CLI)                     -> pane_id `rex:<block_id>`

All public pane/workspace/tab IDs conform to `[A-Za-z0-9:_.-]{1,128}` so they
pass the relay's strict ID allowlist without relaxing security invariants.
"""

from __future__ import annotations

import atexit
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from enum import Enum
import hashlib
import json
import os
import re
import selectors
import shutil
import sqlite3
import stat
import struct
import subprocess
import tempfile
import threading
import time
from urllib.parse import unquote

# Backends can be disabled via env vars (e.g. in isolated unit tests).
_FALSEY = {"0", "false", "no", "off"}

KNOWN_AGENTS = {
    "agy": "agy",
    "antigravity": "agy",
    "antigravity-cli": "agy",
    "claude": "claude",
    "claude-code": "claude",
    "claude.exe": "claude",  # Also the filename of Claude Code's native npm binary on macOS.
    "codex": "codex",
    "omp": "omp",
    "pi": "pi",
    "opencode": "opencode",
    "gemini": "gemini",
    "gemini-cli": "gemini",
    "kimi": "kimi",
    "cursor": "cursor",
    "cursor-agent": "cursor",
    "aider": "aider",
    "hermes": "hermes",
    "goose": "goose",
    "amp": "amp",
    "qoder": "qoder",
    "devin": "devin",
    "grok": "grok",
}

_SHELL_NAMES = frozenset({
    "zsh", "bash", "sh", "fish", "nu", "nushell", "pwsh", "powershell",
    "tcsh", "csh", "dash", "ksh", "mksh", "ash",
})
_NON_AGENT_SHELL_HINTS = _SHELL_NAMES | {"login"}
_HC_ID_RE = re.compile(r"[A-Za-z0-9_.-]{1,115}")
_PUBLIC_ID_RE = re.compile(r"[A-Za-z0-9:_.-]{1,128}")
_CORE_CHAT_DIR = os.path.expanduser("~/.cache/omni-remote/core-chat")
_REX_CHAT_DIR = os.path.expanduser("~/.cache/omni-remote/rex-chat")
_REX_BLOCK_RE = re.compile(r"block:[A-Za-z0-9_.-]{1,108}")
_CORE_AGENT_CHAT_DIR = os.path.expanduser("~/.cache/omni-remote/core-agent-chat")
_REX_AGENT_CHAT_DIR = os.path.expanduser("~/.cache/omni-remote/rex-agent-chat")
_HOOK_AGENTS = frozenset({"claude", "codex"})
_LIVE_PROBE_AGENTS = frozenset({"agy", "omp", "pi", "claude", "codex", "kimi", "opencode", "cursor", "gemini"})
_CLAUDE_SESSIONS_DIR = os.path.join(
    os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude"), "sessions",
)
_CLAUDE_PROJECTS_DIR = os.path.join(
    os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude"), "projects",
)
_CODEX_SESSIONS_DIR = os.path.join(
    os.path.expanduser(os.environ.get("CODEX_HOME") or "~/.codex"), "sessions",
)
_AGY_DATA_DIR = os.path.expanduser("~/.gemini/antigravity-cli")
_OMP_DIR = os.path.expanduser("~/.omp")
_PI_SESSIONS_DIR = os.path.expanduser("~/.pi/agent/sessions")
_KIMI_SESSIONS_DIR = os.path.expanduser("~/.kimi-code/sessions")
_OPENCODE_DB_PATH = os.path.expanduser(os.environ.get("HERDR_OPENCODE_DB") or "~/.local/share/opencode/opencode.db")
_CURSOR_PROJECTS_DIR = os.path.expanduser("~/.cursor/projects")
_GEMINI_TMP_DIR = os.path.expanduser("~/.gemini/tmp")
_CORE_CHAT_EXTENSION = os.path.join(os.path.dirname(os.path.abspath(__file__)), "omp_core_chat.mjs")
_OMP_CHAT_MAX_AGE = 15

# Runtime mapping: public pane_id -> {"backend": "hc"|"rex", "raw_id": str, ...}
_lock = threading.Lock()
_pane_meta: dict[str, dict] = {}
_pane_alt_screen: dict[str, bool] = {}
_space_meta: dict[str, dict] = {}
_tab_meta: dict[str, dict] = {}
_hc_last_send_at: dict[str, float] = {}

_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_AGY_LOCK_RE = re.compile(rf"(?:^|/)presence/({_UUID_RE.pattern})\.lock$")
_AGY_DB_RE = re.compile(rf"(?:^|/)conversations/({_UUID_RE.pattern})\.db(?:-wal|-shm)?$")
_AGY_BRAIN_RE = re.compile(rf"(?:^|/)brain/({_UUID_RE.pattern})(?:/|$)")
_OMP_LOCK_RE = re.compile(rf"(?:^|/)session-owners/({_UUID_RE.pattern})\.lock$")
_CODEX_ROLLOUT_RE = re.compile(rf"^rollout-.*-({_UUID_RE.pattern})\.jsonl$")
_CODEX_LOCK_RE = re.compile(rf"(?:^|/)thread-writer-locks/({_UUID_RE.pattern})\.lock$")
_CLAUDE_JSONL_RE = re.compile(rf"^({_UUID_RE.pattern})\.jsonl$")
_KIMI_SESSION_RE = re.compile(rf"(?:^|/)(session_{_UUID_RE.pattern})(?:/|$)")
_CURSOR_JSONL_RE = re.compile(
    rf"(?:^|/)agent-transcripts/(?:({_UUID_RE.pattern})/\1|({_UUID_RE.pattern}))\.jsonl$"
)
_GEMINI_CHAT_FILE_RE = re.compile(
    rf"(?:^|/)chats/(?:session-[^/]+\.jsonl?|(?:[^/]+/)?{_UUID_RE.pattern}\.jsonl)$"
)
_GEMINI_SESSION_FIELD_RE = re.compile(rf'"sessionId"\s*:\s*"({_UUID_RE.pattern})"')
_OPENCODE_SESSION_ID_RE = re.compile(r"\Ases_[A-Za-z0-9_-]{8,128}\Z")
_OPENCODE_TITLE_PREFIX_RE = re.compile(r"^(?:oc|opencode)\s*\|\s*", re.IGNORECASE)
_OPENCODE_GENERIC_TITLE_RE = re.compile(r"^new session(?:\s*[-|].*)?$", re.IGNORECASE)
_OPENCODE_GENERIC_TITLES = frozenset({"opencode", "oc", "new session"})
_CODEX_GENERIC_TITLES = frozenset({"codex", "openai codex", "new chat", "new session", "new thread"})
_CODEX_TITLE_LEAD_RE = re.compile(r"^[\s\u2800-\u28ff•●▸►◦✳✻✶✽✢·]+")
_CODEX_TITLE_ELLIPSIS_RE = re.compile(r"(?:\.{3}|…)+$")
_CODEX_NON_INTERACTIVE_THREAD_SOURCES = frozenset({"subagent", "automation", "voice_chat", "realtime_voice"})


def _is_shell_hint(name) -> bool:
    if not isinstance(name, str) or not name.strip():
        return False
    return os.path.basename(name.strip()).lower().lstrip("-").removesuffix(".exe") in _NON_AGENT_SHELL_HINTS


def _opaque_id(*parts) -> str:
    return hashlib.blake2s(json.dumps(parts).encode(), digest_size=16).hexdigest()


def _agent_program(name) -> str | None:
    return KNOWN_AGENTS.get(os.path.basename(name).lower()) if isinstance(name, str) else None


def _process_matches(process, program: str, pid: int) -> bool:
    if not isinstance(process, dict) or process.get("pid") != pid:
        return False
    argv = process.get("argv")
    names = [process.get(key) for key in ("name", "argv0", "script", "invoked_path", "path")]
    if isinstance(argv, list):
        names.extend(argv[:2])
    return any(_agent_program(name) == program for name in names)


_proc_batch_local = threading.local()
_live_binding_cache: dict[tuple[str, str, str], dict] = {}
_LIVE_BINDING_HIT_TTL = 12.0
_LIVE_BINDING_MISS_TTL = 4.0

_rex_whoami_cache: dict[tuple[str, str], tuple[float, dict]] = {}
_REX_WHOAMI_TTL = 60.0
_rex_area_cache: dict[tuple[str, int], bool] = {}
_rex_claude_screen_cache: dict[str, tuple[float, bool]] = {}
_rex_fallback_working: set[str] = set()
_REX_CLAUDE_SCREEN_TTL = 4.0


def _parse_chat_ps_row(pid: int, fields: list[str]) -> dict:
    if len(fields) != 11:
        return {}
    try:
        ppid, pgid, tpgid, uid = map(int, fields[:4])
    except ValueError:
        return {}
    if uid != os.getuid():
        return {}
    tty = fields[4]
    return {"pid": pid, "ppid": ppid, "pgid": pgid, "tty": tty,
            "interactive": tty not in ("?", "??", "-") and pgid > 0 and pgid == tpgid,
            "started": " ".join(fields[5:10]), "agent": _agent_program(fields[10])}


@contextmanager
def _batch_chat_processes(pids: list[int]):
    unique = [p for p in dict.fromkeys(pids) if type(p) is int and p > 0]
    prev = getattr(_proc_batch_local, "procs", None)
    if not unique or os.name != "posix":
        yield
        return
    batch: dict[int, dict] = {pid: {} for pid in unique}
    try:
        proc = subprocess.run(
            ["/bin/ps", "-ww", "-p", ",".join(str(p) for p in unique),
             "-o", "pid=", "-o", "ppid=", "-o", "pgid=", "-o", "tpgid=",
             "-o", "uid=", "-o", "tty=", "-o", "lstart=", "-o", "comm="],
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"}, capture_output=True,
            text=True, errors="replace", timeout=0.8,
        )
        if proc.returncode == 0 and proc.stdout:
            for raw in proc.stdout.splitlines():
                parts = raw.strip().split(None, 11)
                if len(parts) != 12:
                    continue
                try:
                    row_pid = int(parts[0])
                except ValueError:
                    continue
                if row_pid in batch:
                    batch[row_pid] = _parse_chat_ps_row(row_pid, parts[1:])
    except (OSError, subprocess.SubprocessError):
        batch = None
    _proc_batch_local.procs = batch
    try:
        yield
    finally:
        _proc_batch_local.procs = prev


def _chat_ps(pid: int, *columns: str) -> str:
    if type(pid) is not int or pid <= 0 or os.name != "posix":
        return ""
    try:
        proc = subprocess.run(
            ["/bin/ps", "-ww", "-p", str(pid), *[arg for col in columns for arg in ("-o", col + "=")]],
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"}, capture_output=True,
            text=True, errors="replace", timeout=0.5,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _chat_process(pid: int) -> dict:
    """Corroborate local PID, process incarnation and controlling foreground job."""
    batch = getattr(_proc_batch_local, "procs", None)
    if batch is not None and pid in batch:
        return batch[pid]
    fields = _chat_ps(pid, "ppid", "pgid", "tpgid", "uid", "tty", "lstart", "comm").split(None, 10)
    return _parse_chat_ps_row(pid, fields)


def _hook_record_path(backend: str, address: str) -> tuple[str, re.Pattern]:
    if backend == "hc":
        return _CORE_AGENT_CHAT_DIR, _HC_ID_RE
    return _REX_AGENT_CHAT_DIR, _REX_BLOCK_RE


def _agent_hook_record(backend: str, address: str) -> dict:
    folder, pattern = _hook_record_path(backend, address)
    return _private_chat_record(folder, pattern, address)


def _agent_hook_binding(backend: str, address: str, foreground: dict, record: dict,
                        scope: str = "") -> tuple[dict | None, str | None, str | None]:
    """An inherited terminal variable alone cannot bind a conversation."""
    agent, pid = record.get("agent"), record.get("pid")
    foreground_pid = foreground.get("pid") if isinstance(foreground, dict) else None
    if (not isinstance(agent, str) or agent not in _HOOK_AGENTS
            or type(pid) is not int or type(foreground_pid) is not int):
        return None, None, None
    owner = _chat_process(pid)
    if (not owner.get("interactive") or owner.get("agent") != agent
            or foreground_pid not in (pid, owner["pgid"])
            or owner["started"] != record.get("started") or owner["tty"] != record.get("tty")
            or record != _agent_hook_record(backend, address)):
        return None, None, None
    session = record.get("session")
    if session is None:
        # A live owner's SessionEnd must not fall back to an older Rex restore record.
        return None, None, agent
    if not isinstance(session, str) or not _UUID_RE.fullmatch(session):
        return None, None, None
    ref = {"agent": agent, "kind": "id", "value": session}
    path = record.get("path")
    if isinstance(path, str):
        ref["transcript_path"] = path
    return ref, _opaque_id(backend, scope, address, pid, owner["started"], owner["tty"], agent, session, path), agent


# These options do not select or fork a conversation. The restore command is
# evidence of identity here, never a command that Omni runs.
_REX_RESUME_DECORATION = {
    "claude": {"--model", "--permission-mode", "--effort"},
    "codex": {
        "-m", "--model", "-p", "--profile", "-a", "--ask-for-approval",
        "-s", "--sandbox", "-c", "--config", "-C", "--cd", "--add-dir",
        "--local-provider", "--enable", "--disable",
    },
}
_REX_RESUME_BOOL_FLAGS = {
    "codex": {
        "--full-auto", "--dangerously-bypass-approvals-and-sandbox",
        "--yolo", "--search", "--oss", "--no-alt-screen", "--skip-git-repo-check",
    },
}


def _has_only_resume_decoration(agent: str, args: list[str]) -> bool:
    allowed = _REX_RESUME_DECORATION.get(agent, ())
    bool_flags = _REX_RESUME_BOOL_FLAGS.get(agent, ())
    i = 0
    while i < len(args):
        key, equals, value = args[i].partition("=")
        if key in bool_flags and not equals:
            i += 1
            continue
        if key not in allowed:
            return False
        i += 1
        if not equals:
            if i == len(args):
                return False
            value = args[i]
            i += 1
        if not value or value.startswith("-"):
            return False
    return True


def _extract_codex_resume_id(args: list[str]) -> str | None:
    allowed = _REX_RESUME_DECORATION["codex"]
    bool_flags = _REX_RESUME_BOOL_FLAGS["codex"]
    session_id = None
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "resume" and session_id is None:
            if i + 1 >= len(args) or not _UUID_RE.fullmatch(args[i + 1]):
                return None
            session_id = args[i + 1]
            i += 2
            continue
        key, equals, value = arg.partition("=")
        if key in bool_flags and not equals:
            i += 1
            continue
        if key not in allowed:
            return None
        i += 1
        if not equals:
            if i == len(args):
                return None
            value = args[i]
            i += 1
        if not value or value.startswith("-"):
            return None
    return session_id


def _rex_chat_binding(agent: str, session_id: str, block_id: str,
                      processes: list, records: list) -> tuple[dict | None, str | None]:
    """Accept only a chosen, explicit session reported by a matching live program, never cwd."""
    chosen = [r for r in records if isinstance(r, dict) and r.get("chosen") is True]
    if len(chosen) != 1 or chosen[0].get("trusted") is not True:
        return None, None
    record = chosen[0]
    owner = record.get("owner")
    pid = owner.get("pid") if isinstance(owner, dict) else None
    cmd = record.get("command")
    if (type(pid) is not int or pid <= 0 or not isinstance(cmd, list) or len(cmd) < 2
            or not all(isinstance(x, str) for x in cmd)
            or not agent or _agent_program(record.get("program")) != agent
            or _agent_program(cmd[0]) != agent
            or not any(_process_matches(p, agent, pid) for p in processes)):
        return None, None
    if agent == "codex":
        value = _extract_codex_resume_id(cmd[1:])
        if not value:
            return None, None
        kind = "id"
    else:
        option, equals, value = cmd[1].partition("=")
        start = 2 if equals else 3
        if not equals:
            if len(cmd) < start:
                return None, None
            value = cmd[2]
        if not _has_only_resume_decoration(agent, cmd[start:]):
            return None, None
        if agent == "claude" and option in {"--resume", "-r"}:
            kind = "id"
            if not _UUID_RE.fullmatch(value):
                return None, None
        elif (agent == "omp" and option in {"--resume", "-r"}) or (agent == "pi" and option == "--session"):
            kind = "path"
            if not os.path.isabs(value) or not value.endswith(".jsonl"):
                return None, None
        else:
            return None, None
    ref = {"agent": agent, "kind": kind, "value": value}
    return ref, _opaque_id(session_id, block_id, pid, agent, kind, value)

def _rex_chat_reason(records) -> str:
    if not isinstance(records, list):
        return "rex-resume-unavailable"
    if not records:
        return "rex-resume-missing"
    chosen = [r for r in records if isinstance(r, dict) and r.get("chosen") is True]
    if len(chosen) == 1 and chosen[0].get("trusted") is not True:
        return ("rex-no-rule" if chosen[0].get("untrusted_reason") == "no_rule"
                else "rex-resume-untrusted")
    return "rex-resume-invalid"


def _launch_programs(cwd: str) -> list[str]:
    return ["shell"] if os.path.isabs(cwd) else []


def _private_chat_record(folder_path: str, id_pattern: re.Pattern, address: str,
                         *, max_age: int | None = None) -> dict:
    """Read only bounded, owner-only local records; do not follow symlinks."""
    if not id_pattern.fullmatch(address) or not hasattr(os, "getuid"):
        return {}
    fd = None
    try:
        folder = os.stat(folder_path, follow_symlinks=False)
        if not stat.S_ISDIR(folder.st_mode) or folder.st_uid != os.getuid() or folder.st_mode & 0o077:
            return {}
        fd = os.open(os.path.join(folder_path, address + ".json"),
                     os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
                or (max_age is not None and not 0 <= time.time() - info.st_mtime <= max_age)
                or not 0 < info.st_size <= 4096):
            return {}
        record = json.loads(os.read(fd, 4097))
        return record if isinstance(record, dict) else {}
    except (OSError, ValueError):
        return {}
    finally:
        if fd is not None:
            os.close(fd)


def _core_chat_record(raw_addr: str) -> dict:
    return _private_chat_record(_CORE_CHAT_DIR, _HC_ID_RE, raw_addr, max_age=_OMP_CHAT_MAX_AGE)


def _rex_omp_binding(sid: str, bid: str, foreground: dict) -> tuple[dict | None, str | None, bool]:
    """Return (ref, token, opted in). A pending opt-in must not expose an older conversation."""
    record = _private_chat_record(_REX_CHAT_DIR, _REX_BLOCK_RE, bid, max_age=_OMP_CHAT_MAX_AGE)
    pid, nonce, path = record.get("pid"), record.get("nonce"), record.get("path")
    if (type(pid) is not int or pid <= 0 or not isinstance(nonce, str) or not _UUID_RE.fullmatch(nonce)
            or not _process_matches(foreground, "omp", pid)):
        return None, None, False
    if (not isinstance(path, str) or not os.path.isabs(path) or not path.endswith(".jsonl")
            or "\0" in path or not os.path.isfile(path)):
        return None, None, True
    return {"agent": "omp", "kind": "path", "value": path}, _opaque_id(sid, bid, pid, nonce, path), True


def _path_under(path: str, root: str) -> str | None:
    if not isinstance(path, str) or not path or "\0" in path or not os.path.isabs(path):
        return None
    try:
        root_real = os.path.realpath(os.path.expanduser(root))
        real = os.path.realpath(path)
        if os.path.commonpath([root_real, real]) == root_real:
            return real
    except ValueError:
        return None
    return None


def _open_files_by_pid(pids: list[int]) -> dict[int, list[str]]:
    unique = [p for p in dict.fromkeys(pids) if type(p) is int and p > 0]
    if not unique or os.name != "posix":
        return {}
    result: dict[int, list[str]] = {pid: [] for pid in unique}
    if os.path.isdir("/proc"):
        for pid in unique:
            fd_dir = f"/proc/{pid}/fd"
            try:
                entries = os.listdir(fd_dir)
            except OSError:
                continue
            seen: set[str] = set()
            paths = result[pid]
            for entry in entries:
                try:
                    target = os.readlink(os.path.join(fd_dir, entry))
                except OSError:
                    continue
                if target.startswith("/") and target not in seen:
                    seen.add(target)
                    paths.append(target)
        return result
    proc = _run_cmd(
        ["lsof", "-nP", "-Fn", "-a", "-d", "0-1024", "-p", ",".join(str(p) for p in unique)],
        timeout=1.5,
    )
    if not proc or not proc.stdout:
        return result
    current_pid: int | None = None
    seen_by_pid: dict[int, set[str]] = {pid: set() for pid in unique}
    for line in proc.stdout.splitlines():
        if not line:
            continue
        tag = line[0]
        if tag == "p":
            try:
                pid = int(line[1:])
            except ValueError:
                current_pid = None
                continue
            current_pid = pid if pid in result else None
        elif tag == "n" and current_pid is not None and line.startswith("n/"):
            target = line[1:]
            seen = seen_by_pid[current_pid]
            if target not in seen:
                seen.add(target)
                result[current_pid].append(target)
    return result


def _lookup_open_files(pids: list[int], open_files_map: dict[int, list[str]] | None = None) -> list[str]:
    unique = [p for p in dict.fromkeys(pids) if type(p) is int and p > 0]
    if not unique:
        return []
    source = (
        open_files_map
        if open_files_map is not None and all(pid in open_files_map for pid in unique)
        else _open_files_by_pid(unique)
    )
    paths: list[str] = []
    seen: set[str] = set()
    for pid in unique:
        for target in source.get(pid, ()):
            if target not in seen:
                seen.add(target)
                paths.append(target)
    return paths


def _child_pids_in_job(owner: dict) -> list[int]:
    """Direct child PIDs sharing the owner's controlling TTY and process group."""
    pid = owner.get("pid")
    if type(pid) is not int or pid <= 0 or os.name != "posix":
        return []
    proc = _run_cmd(["pgrep", "-P", str(pid)], timeout=0.5)
    if not proc or proc.returncode != 0 or not proc.stdout:
        return []
    children: list[int] = []
    for token in proc.stdout.split():
        try:
            child_pid = int(token)
        except ValueError:
            continue
        child = _chat_process(child_pid)
        if child and child["tty"] == owner["tty"] and child["pgid"] == owner["pgid"]:
            children.append(child_pid)
    return children


def _read_claude_pid_session(pid: int) -> str | None:
    """Read Claude Code's ~/.claude/sessions/<pid>.json for a verified live PID."""
    if type(pid) is not int or pid <= 0 or not hasattr(os, "getuid"):
        return None
    folder = os.path.expanduser(_CLAUDE_SESSIONS_DIR)
    fd = None
    try:
        dir_info = os.stat(folder, follow_symlinks=False)
        if not stat.S_ISDIR(dir_info.st_mode) or dir_info.st_uid != os.getuid():
            return None
        fd = os.open(os.path.join(folder, f"{pid}.json"),
                     os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or not 0 < info.st_size <= 16384:
            return None
        data = json.loads(os.read(fd, 16385))
    except (OSError, ValueError):
        return None
    finally:
        if fd is not None:
            os.close(fd)
    if not isinstance(data, dict):
        return None
    if "pid" in data and data["pid"] != pid:
        return None
    session_id = data.get("sessionId")
    if isinstance(session_id, str) and _UUID_RE.fullmatch(session_id):
        return session_id
    return None


def _agy_transcript_exists(cid: str, data_dir: str) -> bool:
    root = os.path.realpath(os.path.expanduser(data_dir))
    for filename in ("transcript_full.jsonl", "transcript.jsonl"):
        candidate = os.path.join(root, "brain", cid, ".system_generated", "logs", filename)
        real = _path_under(candidate, os.path.join(root, "brain"))
        if real and os.path.isfile(real):
            return True
    return False


def _read_gemini_session_id(path: str) -> str | None:
    try:
        with open(path, "rb") as handle:
            head = handle.read(4096).decode("utf-8", "replace")
    except OSError:
        return None
    first_line = next((line.strip() for line in head.splitlines() if line.strip()), "")
    if first_line:
        try:
            obj = json.loads(first_line)
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            sid = obj.get("sessionId")
            return sid if isinstance(sid, str) and _UUID_RE.fullmatch(sid) else None
    match = _GEMINI_SESSION_FIELD_RE.search(head)
    return match.group(1) if match else None


def _probe_live_session(agent: str, pids: list[int], *,
                        open_files_map: dict[int, list[str]] | None = None) -> dict | None:
    """Resolve an unambiguous local session ref from live process state (no hooks required)."""
    if agent not in _LIVE_PROBE_AGENTS or not pids:
        return None

    if agent == "claude":
        for pid in pids:
            session_id = _read_claude_pid_session(pid)
            if session_id:
                return {"agent": "claude", "kind": "id", "value": session_id}
        open_files = _lookup_open_files(pids, open_files_map)
        found: set[str] = set()
        for path in open_files:
            real = _path_under(path, _CLAUDE_PROJECTS_DIR)
            if not real or not os.path.isfile(real):
                continue
            match = _CLAUDE_JSONL_RE.match(os.path.basename(real))
            if match:
                found.add(match.group(1))
        if len(found) == 1:
            return {"agent": "claude", "kind": "id", "value": next(iter(found))}
        return None

    open_files = _lookup_open_files(pids, open_files_map)
    if not open_files:
        return None

    if agent == "agy":
        lock_ids: set[str] = set()
        db_ids: set[str] = set()
        brain_ids: set[str] = set()
        for path in open_files:
            real = _path_under(path, _AGY_DATA_DIR)
            if not real:
                continue
            rel = real.replace(os.sep, "/")
            if m := _AGY_LOCK_RE.search(rel):
                lock_ids.add(m.group(1).lower())
            elif m := _AGY_DB_RE.search(rel):
                db_ids.add(m.group(1).lower())
            elif m := _AGY_BRAIN_RE.search(rel):
                brain_ids.add(m.group(1).lower())
        if lock_ids:
            # A unique presence lock proves the active session even before the first turn writes a log.
            if len(lock_ids) != 1:
                return None
            return {"agent": "agy", "kind": "id", "value": next(iter(lock_ids))}
        for tier in (db_ids, brain_ids):
            if tier:
                if len(tier) != 1:
                    return None
                cid = next(iter(tier))
                if _agy_transcript_exists(cid, _AGY_DATA_DIR):
                    return {"agent": "agy", "kind": "id", "value": cid}
                return None
        return None

    if agent == "omp":
        sessions_root = os.path.join(_OMP_DIR, "agent", "sessions")
        owners_root = os.path.join(_OMP_DIR, "run", "session-owners")
        jsonl_paths: set[str] = set()
        lock_ids: set[str] = set()
        for path in open_files:
            if path.endswith(".jsonl"):
                real = _path_under(path, sessions_root)
                if real and os.path.isfile(real):
                    jsonl_paths.add(real)
            elif path.endswith(".lock"):
                real = _path_under(path, owners_root)
                if real:
                    m = _OMP_LOCK_RE.search(real.replace(os.sep, "/"))
                    if m:
                        lock_ids.add(m.group(1).lower())
        if len(lock_ids) == 1 and len(jsonl_paths) > 1:
            lock_id = next(iter(lock_ids))
            narrowed = {p for p in jsonl_paths if lock_id in os.path.basename(p).lower()}
            if len(narrowed) == 1:
                jsonl_paths = narrowed
        if len(jsonl_paths) == 1:
            return {"agent": "omp", "kind": "path", "value": next(iter(jsonl_paths))}
        if not jsonl_paths and len(lock_ids) == 1:
            lock_id = next(iter(lock_ids))
            root_real = os.path.realpath(os.path.expanduser(sessions_root))
            if os.path.isdir(root_real):
                matches = []
                for dirpath, _, filenames in os.walk(root_real):
                    for fn in filenames:
                        if fn.lower().endswith(f"_{lock_id}.jsonl"):
                            real = _path_under(os.path.join(dirpath, fn), root_real)
                            if real and os.path.isfile(real):
                                matches.append(real)
                if len(matches) == 1:
                    return {"agent": "omp", "kind": "path", "value": matches[0]}
        return None

    if agent == "pi":
        jsonl_paths: set[str] = set()
        for path in open_files:
            if not path.endswith(".jsonl"):
                continue
            real = _path_under(path, _PI_SESSIONS_DIR)
            if real and os.path.isfile(real):
                jsonl_paths.add(real)
        if len(jsonl_paths) == 1:
            return {"agent": "pi", "kind": "path", "value": next(iter(jsonl_paths))}
        return None

    if agent == "codex":
        found_codex: dict[str, str] = {}
        for path in open_files:
            if not path.endswith(".jsonl"):
                continue
            real = _path_under(path, _CODEX_SESSIONS_DIR)
            if not real or not os.path.isfile(real):
                continue
            match = _CODEX_ROLLOUT_RE.match(os.path.basename(real))
            if match:
                found_codex[match.group(1)] = real
        if len(found_codex) == 1:
            sid, real = next(iter(found_codex.items()))
            return {"agent": "codex", "kind": "id", "value": sid, "transcript_path": real}
        return None

    if agent == "kimi":
        found_kimi: set[str] = set()
        for path in open_files:
            real = _path_under(path, _KIMI_SESSIONS_DIR)
            if not real:
                continue
            m = _KIMI_SESSION_RE.search(real.replace(os.sep, "/"))
            if m:
                found_kimi.add(m.group(1))
        if len(found_kimi) == 1:
            return {"agent": "kimi", "kind": "id", "value": next(iter(found_kimi))}
        return None

    if agent == "cursor":
        found_cursor: set[str] = set()
        for path in open_files:
            if not path.endswith(".jsonl"):
                continue
            real = _path_under(path, _CURSOR_PROJECTS_DIR)
            if not real or not os.path.isfile(real):
                continue
            m = _CURSOR_JSONL_RE.search(real.replace(os.sep, "/"))
            if m:
                found_cursor.add(m.group(1) or m.group(2))
        if len(found_cursor) == 1:
            return {"agent": "cursor", "kind": "id", "value": next(iter(found_cursor))}
        return None

    if agent == "gemini":
        found_gemini: set[str] = set()
        for path in open_files:
            real = _path_under(path, _GEMINI_TMP_DIR)
            if not real or not os.path.isfile(real):
                continue
            if not _GEMINI_CHAT_FILE_RE.search(real.replace(os.sep, "/")):
                continue
            sid = _read_gemini_session_id(real)
            if sid:
                found_gemini.add(sid)
        if len(found_gemini) == 1:
            return {"agent": "gemini", "kind": "id", "value": next(iter(found_gemini))}
        return None

    return None


def _process_agent_hint(process: dict | None, fallback: str = "") -> str:
    if isinstance(process, dict):
        argv = process.get("argv")
        names = [process.get(k) for k in ("name", "argv0", "script", "invoked_path", "path")]
        if isinstance(argv, list):
            names.extend(argv[:2])
        for name in names:
            prog = _agent_program(name)
            if prog in _LIVE_PROBE_AGENTS:
                return prog
    return fallback if fallback in _LIVE_PROBE_AGENTS else ""


def _live_agent_owner(foreground: dict | None, ancestors: list | None = None,
                      agent_hint: str = "") -> tuple[dict | None, str]:
    """Verify the live interactive local process owning this pane's agent."""
    if not isinstance(foreground, dict):
        return None, ""
    fg_pid = foreground.get("pid")
    if type(fg_pid) is not int or fg_pid <= 0:
        return None, ""
    fg_owner = _chat_process(fg_pid)
    if not fg_owner or fg_owner["tty"] in ("", "?", "??", "-"):
        return None, ""
    fg_agent = fg_owner.get("agent")
    if fg_agent in _LIVE_PROBE_AGENTS and fg_owner.get("interactive"):
        return fg_owner, fg_agent
    hint = _process_agent_hint(foreground, agent_hint)
    if hint and fg_owner.get("interactive") and _process_matches(foreground, hint, fg_pid):
        return fg_owner, hint
    # Foreground may be a short-lived tool spawned by an enclosing agent on the same TTY.
    for anc in ancestors or []:
        if not isinstance(anc, dict):
            continue
        anc_pid = anc.get("pid")
        if type(anc_pid) is not int or anc_pid <= 0 or anc_pid == fg_pid:
            continue
        anc_owner = _chat_process(anc_pid)
        if not anc_owner or anc_owner["tty"] != fg_owner["tty"]:
            continue
        anc_agent = anc_owner.get("agent") or _process_agent_hint(anc)
        if anc_agent in _LIVE_PROBE_AGENTS:
            return anc_owner, anc_agent
    pid = fg_owner["ppid"]
    for _ in range(4):
        if pid <= 1:
            break
        parent = _chat_process(pid)
        if not parent or parent["tty"] != fg_owner["tty"]:
            break
        if parent.get("agent") in _LIVE_PROBE_AGENTS:
            return parent, parent["agent"]
        if parent["ppid"] == pid:
            break
        pid = parent["ppid"]
    return None, ""


def _parse_lstart_epoch(started: str) -> float | None:
    if not isinstance(started, str) or not started.strip():
        return None
    try:
        normalized = re.sub(r"\s+", " ", started.strip())
        return datetime.strptime(normalized, "%a %b %d %H:%M:%S %Y").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def _norm_epoch_s(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    v = float(value)
    return v / 1000.0 if v > 10**11 else v


def _clean_codex_title(title: str) -> str:
    part = (title or "").split("|", 1)[0].strip()
    part = _CODEX_TITLE_LEAD_RE.sub("", part)
    part = _CODEX_TITLE_ELLIPSIS_RE.sub("", part).strip()
    return part.casefold()


def _codex_candidate_title(term_title: str, status_msg: str) -> str:
    cleaned = _clean_codex_title(term_title)
    if len(cleaned) >= 2 and cleaned not in _CODEX_GENERIC_TITLES:
        return term_title
    return status_msg or term_title


def _codex_thread_is_interactive(source, thread_source) -> bool:
    if isinstance(thread_source, str) and thread_source.strip().lower() in _CODEX_NON_INTERACTIVE_THREAD_SOURCES:
        return False
    if isinstance(source, str):
        src = source.strip()
        if src == "exec" or src.startswith('{"subagent"'):
            return False
    return True


def _match_codex_title(matches: list, title: str):
    clean_title = _clean_codex_title(title)
    if len(clean_title) < 2 or clean_title in _CODEX_GENERIC_TITLES:
        return None
    exact = [
        row for row in matches
        if clean_title in (row[1].strip().casefold(), row[2].strip().casefold())
    ]
    if exact:
        return exact[0] if len(exact) == 1 else None
    prefixed = [
        row for row in matches
        if (row[1].strip() and row[1].strip().casefold().startswith(clean_title))
        or (row[2].strip() and row[2].strip().casefold().startswith(clean_title))
    ]
    return prefixed[0] if len(prefixed) == 1 else None


def _codex_daemon_pid() -> int | None:
    sessions_real = os.path.realpath(os.path.expanduser(_CODEX_SESSIONS_DIR))
    if os.path.basename(sessions_real) != "sessions":
        return None
    pid_file = os.path.join(os.path.dirname(sessions_real), "app-server-daemon", "daemon.pid")
    if not os.path.isfile(pid_file):
        return None
    try:
        with open(pid_file, "rb") as handle:
            raw = handle.read(4097)
        if len(raw) > 4096:
            return None
        daemon_pid = json.loads(raw).get("pid")
    except (OSError, ValueError, AttributeError):
        return None
    return daemon_pid if type(daemon_pid) is int and daemon_pid > 0 else None


def _probe_codex_daemon_session(cwd: str = "", title: str = "", *,
                                same_cwd_count: int = 1,
                                open_files_map: dict[int, list[str]] | None = None,
                                started_epoch: float | None = None) -> dict | None:
    if not isinstance(cwd, str) or not os.path.isabs(cwd) or os.name != "posix":
        return None
    sessions_real = os.path.realpath(os.path.expanduser(_CODEX_SESSIONS_DIR))
    if os.path.basename(sessions_real) != "sessions":
        return None
    codex_home = os.path.dirname(sessions_real)
    state_db = os.path.join(codex_home, "state_5.sqlite")
    if not os.path.isfile(state_db):
        return None
    daemon_pid = _codex_daemon_pid()
    if daemon_pid is None:
        return None
    daemon_args = _chat_ps(daemon_pid, "args")
    if "codex" not in daemon_args or "app-server" not in daemon_args:
        return None
    open_files = _lookup_open_files([daemon_pid], open_files_map)
    locks_root = os.path.join(codex_home, "thread-writer-locks")
    active_ids: set[str] = set()
    open_rollouts: dict[str, str] = {}
    for path in open_files:
        if path.endswith(".jsonl"):
            real = _path_under(path, _CODEX_SESSIONS_DIR)
            if real and os.path.isfile(real):
                m = _CODEX_ROLLOUT_RE.match(os.path.basename(real))
                if m:
                    sid = m.group(1)
                    active_ids.add(sid)
                    open_rollouts[sid] = real
        elif path.endswith(".lock"):
            real = _path_under(path, locks_root)
            if real:
                m = _CODEX_LOCK_RE.search(real.replace(os.sep, "/"))
                if m:
                    active_ids.add(m.group(1))
    target_cwd = os.path.realpath(cwd)
    chosen = None
    try:
        with closing(sqlite3.connect(f"file:{state_db}?mode=ro", uri=True, timeout=0.4)) as conn:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(threads)").fetchall()}
            has_archived = "archived" in cols
            has_updated = "updated_at" in cols
            has_source = "source" in cols
            has_thread_source = "thread_source" in cols
            src_expr = "source" if has_source else "NULL"
            tsrc_expr = "thread_source" if has_thread_source else "NULL"
            if active_ids:
                ordered = sorted(active_ids)
                placeholders = ",".join("?" for _ in ordered)
                rows = conn.execute(
                    f"SELECT id, cwd, name, title, rollout_path, {src_expr}, {tsrc_expr} "
                    f"FROM threads WHERE id IN ({placeholders})",
                    ordered,
                ).fetchall()
                matches = []
                for sid, row_cwd, row_name, row_title, row_rollout, row_src, row_tsrc in rows:
                    if not isinstance(sid, str) or not _UUID_RE.fullmatch(sid):
                        continue
                    if not _codex_thread_is_interactive(row_src, row_tsrc):
                        continue
                    if not isinstance(row_cwd, str) or not os.path.isabs(row_cwd):
                        continue
                    if os.path.realpath(row_cwd) != target_cwd:
                        continue
                    matches.append((sid, row_name or "", row_title or "", row_rollout or ""))
                if matches:
                    if len(matches) == 1 and same_cwd_count <= 1:
                        chosen = matches[0]
                    else:
                        chosen = _match_codex_title(matches, title)
                    if chosen is None and (same_cwd_count <= 1 or not title):
                        return None
            if chosen is None:
                # Idle managed-daemon closes writer locks between turns.
                upd_expr = "updated_at" if has_updated else "NULL"
                where = " WHERE COALESCE(archived, 0) = 0" if has_archived else ""
                rows = conn.execute(
                    f"SELECT id, cwd, name, title, rollout_path, {upd_expr}, {src_expr}, {tsrc_expr} "
                    f"FROM threads{where}"
                ).fetchall()
                idle_matches = []
                for sid, row_cwd, row_name, row_title, row_rollout, row_updated, row_src, row_tsrc in rows:
                    if not isinstance(sid, str) or not _UUID_RE.fullmatch(sid):
                        continue
                    if not _codex_thread_is_interactive(row_src, row_tsrc):
                        continue
                    if not isinstance(row_cwd, str) or not os.path.isabs(row_cwd):
                        continue
                    if os.path.realpath(row_cwd) != target_cwd:
                        continue
                    idle_matches.append((sid, row_name or "", row_title or "", row_rollout or "", row_updated))
                if not idle_matches:
                    return None
                chosen = _match_codex_title(idle_matches, title)
                if chosen is None and same_cwd_count <= 1 and started_epoch is not None and has_updated:
                    cutoff = int(started_epoch) - 2
                    recent = []
                    for item in idle_matches:
                        ts = _norm_epoch_s(item[4])
                        if ts is not None and ts >= cutoff:
                            recent.append((ts, item))
                    if recent:
                        recent.sort(key=lambda pair: pair[0], reverse=True)
                        chosen = recent[0][1]
    except (sqlite3.Error, OSError):
        return None
    if chosen is None:
        return None
    sid, _, _, row_rollout = chosen[:4]
    ref = {"agent": "codex", "kind": "id", "value": sid}
    rollout = open_rollouts.get(sid) or (
        _path_under(row_rollout, _CODEX_SESSIONS_DIR) if row_rollout and os.path.isfile(row_rollout) else None
    )
    if rollout:
        ref["transcript_path"] = rollout
    return ref


def _opencode_db_candidates() -> list[str]:
    paths: list[str] = []
    for raw in str(_OPENCODE_DB_PATH or "").split(","):
        item = raw.strip()
        if not item:
            continue
        expanded = os.path.expanduser(item)
        candidate = os.path.join(expanded, "opencode.db") if os.path.isdir(expanded) else expanded
        if os.path.isfile(candidate):
            real = os.path.realpath(candidate)
            if real not in paths:
                paths.append(real)
    return paths


def _probe_opencode_session(cwd: str = "", title: str = "", *,
                            same_cwd_count: int = 1,
                            started_epoch: float | None = None) -> dict | None:
    if not isinstance(cwd, str) or not os.path.isabs(cwd):
        return None
    db_paths = _opencode_db_candidates()
    if not db_paths:
        return None
    target_cwd = os.path.realpath(cwd)
    matches = []
    seen_ids: set[str] = set()
    for db_path in db_paths:
        try:
            with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.4)) as conn:
                rows = conn.execute(
                    "SELECT id, directory, title, time_updated FROM session "
                    "WHERE parent_id IS NULL ORDER BY time_updated DESC"
                ).fetchall()
        except (sqlite3.Error, OSError):
            continue
        for sid, directory, row_title, updated in rows:
            if not isinstance(sid, str) or not _OPENCODE_SESSION_ID_RE.fullmatch(sid) or sid in seen_ids:
                continue
            if not isinstance(directory, str) or not os.path.isabs(directory):
                continue
            if os.path.realpath(directory) != target_cwd:
                continue
            seen_ids.add(sid)
            matches.append((sid, row_title if isinstance(row_title, str) else "", updated))
    if not matches:
        return None
    stripped = _OPENCODE_TITLE_PREFIX_RE.sub("", (title or "").strip())
    clean_title = stripped.split("|", 1)[0].strip().casefold()
    if (len(clean_title) >= 2 and clean_title not in _OPENCODE_GENERIC_TITLES
            and not _OPENCODE_GENERIC_TITLE_RE.match(clean_title)):
        exact = [row for row in matches if row[1].strip().casefold() == clean_title]
        if exact:
            return {"agent": "opencode", "kind": "id", "value": exact[0][0]} if len(exact) == 1 else None
        prefixed = [
            row for row in matches
            if row[1].strip()
            and row[1].strip().casefold() not in _OPENCODE_GENERIC_TITLES
            and not _OPENCODE_GENERIC_TITLE_RE.match(row[1].strip())
            and row[1].strip().casefold().startswith(clean_title)
        ]
        if len(prefixed) == 1:
            return {"agent": "opencode", "kind": "id", "value": prefixed[0][0]}
    if same_cwd_count <= 1 and started_epoch is not None:
        cutoff = started_epoch - 2.0
        recent = []
        for row in matches:
            ts = _norm_epoch_s(row[2])
            if ts is not None and ts >= cutoff:
                recent.append((ts, row[0]))
        if recent:
            recent.sort(key=lambda pair: pair[0], reverse=True)
            return {"agent": "opencode", "kind": "id", "value": recent[0][1]}
    return None


def _cached_live_binding_lookup(backend: str, scope: str, address: str,
                                owner: dict, agent: str, cwd: str, title: str,
                                same_cwd_count: int) -> tuple[bool, dict | None, str | None]:
    key = (backend, scope, address)
    with _lock:
        entry = _live_binding_cache.get(key)
    if not entry or time.monotonic() >= entry["expires_at"]:
        return False, None, None
    if (entry["pid"] != owner["pid"] or entry["started"] != owner["started"]
            or entry["tty"] != owner["tty"] or entry["agent"] != agent
            or entry["cwd"] != cwd or entry["title"] != title
            or entry["same_cwd_count"] != same_cwd_count):
        return False, None, None
    ref = entry["ref"]
    if agent == "claude":
        live_sid = _read_claude_pid_session(owner["pid"])
        cached_sid = ref.get("value") if isinstance(ref, dict) else None
        if live_sid and live_sid != cached_sid:
            return False, None, None
    if isinstance(ref, dict):
        check_path = ref.get("transcript_path") or (ref.get("value") if ref.get("kind") == "path" else None)
        if isinstance(check_path, str) and not os.path.isfile(check_path):
            return False, None, None
    return True, dict(ref) if isinstance(ref, dict) else None, entry["token"]


def _store_live_binding_cache(backend: str, scope: str, address: str,
                              owner: dict, agent: str, cwd: str, title: str,
                              same_cwd_count: int, ref: dict | None, token: str | None) -> None:
    ttl = _LIVE_BINDING_HIT_TTL if ref is not None else _LIVE_BINDING_MISS_TTL
    with _lock:
        _live_binding_cache[(backend, scope, address)] = {
            "pid": owner["pid"],
            "started": owner["started"],
            "tty": owner["tty"],
            "agent": agent,
            "cwd": cwd,
            "title": title,
            "same_cwd_count": same_cwd_count,
            "ref": dict(ref) if isinstance(ref, dict) else None,
            "token": token,
            "expires_at": time.monotonic() + ttl,
        }


def _prune_live_binding_cache(backend: str, live_keys: set[tuple[str, str, str]]) -> None:
    with _lock:
        for key in [k for k in _live_binding_cache if k[0] == backend and k not in live_keys]:
            _live_binding_cache.pop(key, None)


def _live_proc_chat_binding(backend: str, address: str, foreground: dict | None,
                            agent_hint: str = "", *, scope: str = "",
                            ancestors: list | None = None,
                            cwd: str = "", title: str = "",
                            same_cwd_count: int = 1,
                            open_files_map: dict[int, list[str]] | None = None,
                            use_cache: bool = False) -> tuple[dict | None, str | None]:
    """Bind a local pane to its live agent's active transcript without hooks."""
    owner, agent = _live_agent_owner(foreground, ancestors, agent_hint)
    if not owner or not agent:
        return None, None
    started_epoch = _parse_lstart_epoch(owner.get("started", ""))
    pane_cwd = cwd or (foreground.get("cwd") if isinstance(foreground, dict) else "") or ""
    if use_cache:
        hit, cached_ref, cached_token = _cached_live_binding_lookup(
            backend, scope, address, owner, agent, pane_cwd, title, same_cwd_count,
        )
        if hit:
            return cached_ref, cached_token
    if agent == "opencode":
        ref = _probe_opencode_session(
            pane_cwd, title, same_cwd_count=same_cwd_count, started_epoch=started_epoch,
        )
    else:
        ref = _probe_live_session(agent, [owner["pid"]], open_files_map=open_files_map)
        if not ref:
            children = _child_pids_in_job(owner)
            if children:
                ref = _probe_live_session(agent, children, open_files_map=open_files_map)
        if not ref and agent == "codex":
            ref = _probe_codex_daemon_session(
                pane_cwd, title, same_cwd_count=same_cwd_count,
                open_files_map=open_files_map, started_epoch=started_epoch,
            )
    if not ref:
        _store_live_binding_cache(backend, scope, address, owner, agent, pane_cwd, title,
                                  same_cwd_count, None, None)
        return None, None
    # Re-check the process incarnation outside any batch cache after probing FDs.
    prev_batch = getattr(_proc_batch_local, "procs", None)
    _proc_batch_local.procs = None
    try:
        live_now = _chat_process(owner["pid"])
    finally:
        _proc_batch_local.procs = prev_batch
    if live_now != owner:
        return None, None
    token_path = ref.get("transcript_path") if ref["kind"] == "path" else None
    token = _opaque_id(
        backend, scope, address, "live-proc", owner["pid"], owner["started"], owner["tty"],
        ref["agent"], ref["kind"], ref["value"], token_path,
    )
    _store_live_binding_cache(backend, scope, address, owner, agent, pane_cwd, title,
                              same_cwd_count, ref, token)
    return ref, token


def _hc_chat_binding(hc_bin: str, raw_addr: str, agent: str = "", *,
                     terminal: dict | None = None, allow_fetch: bool = True,
                     same_cwd_count: int = 1,
                     open_files_map: dict[int, list[str]] | None = None,
                     use_cache: bool = False) -> tuple[dict | None, str | None]:
    hook = _agent_hook_record("hc", raw_addr)
    omp = _core_chat_record(raw_addr) if agent in ("", "omp") else {}
    can_probe = agent in _LIVE_PROBE_AGENTS or (terminal is not None)
    if not hook and not omp and not can_probe:
        return None, None
    if terminal is None:
        if not allow_fetch:
            return None, None
        terminal = _run_json([hc_bin, "get", raw_addr, "--json"], timeout=3.0)
    if terminal.get("address") != raw_addr or terminal.get("state") != "live":
        return None, None
    fg = terminal.get("foreground")
    ref, token, reported = _agent_hook_binding("hc", raw_addr, fg, hook)
    if reported:
        return ref, token
    if omp:
        pid, nonce, path = omp.get("pid"), omp.get("nonce"), omp.get("path")
        if (type(pid) is int and pid > 0 and isinstance(nonce, str) and _UUID_RE.fullmatch(nonce)
                and isinstance(path, str) and os.path.isabs(path) and path.endswith(".jsonl")
                and "\0" not in path and os.path.isfile(path) and _process_matches(fg, "omp", pid)
                and _core_chat_record(raw_addr) == omp):
            return {"agent": "omp", "kind": "path", "value": path}, _opaque_id(raw_addr, pid, nonce, path)
        if type(pid) is int and pid > 0 and _process_matches(fg, "omp", pid):
            return None, None  # Opted-in OMP bridge is active (e.g. awaiting first save after /new).
    term_cwd = (fg.get("cwd") if isinstance(fg, dict) else "") or terminal.get("cwd") or ""
    term_title = (terminal.get("title") or "").strip()
    if agent == "codex":
        _, status_msg = _classify_hc_status_msg(terminal)
        term_title = _codex_candidate_title(term_title, status_msg)
    return _live_proc_chat_binding(
        "hc", raw_addr, fg, agent, cwd=term_cwd, title=term_title,
        same_cwd_count=same_cwd_count, open_files_map=open_files_map, use_cache=use_cache,
    )


def _classify_hc_status_msg(terminal: dict) -> tuple[str, str]:
    raw_status = terminal.get("program_status")
    if isinstance(raw_status, dict):
        return str(raw_status.get("state") or ""), str(raw_status.get("message") or "").strip()
    return "", ""


def core_chat_current(meta: dict, target: str) -> bool:
    hc_bin = find_hc_bin()
    if not target or not hc_bin:
        return False
    agent = (meta.get("session_ref") or {}).get("agent", "")
    raw_addr = meta["raw_id"]
    terminal = _run_json([hc_bin, "get", raw_addr, "--json"], timeout=3.0)
    if terminal.get("address") != raw_addr or terminal.get("state") != "live":
        return False
    _, current = _hc_chat_binding(
        hc_bin, raw_addr, agent, terminal=terminal, allow_fetch=False,
        same_cwd_count=meta.get("same_cwd_count", 1),
    )
    if current == target:
        return True
    if current is None and agent == "codex":
        live_owner = meta.get("live_owner")
        if isinstance(live_owner, dict):
            fg = terminal.get("foreground")
            _, _, hook_agent = _agent_hook_binding("hc", raw_addr, fg, _agent_hook_record("hc", raw_addr))
            if not hook_agent:
                owner, owner_agent = _live_agent_owner(fg, None, "codex")
                if owner_agent == "codex" and owner == live_owner:
                    return True
    return False


def _env_enabled(name: str, default: bool = True) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in _FALSEY


def hc_enabled() -> bool:
    return _env_enabled("OMNI_ENABLE_HC", True) and bool(find_hc_bin())


def rex_enabled() -> bool:
    return _env_enabled("OMNI_ENABLE_REX", True) and bool(find_rex_bin())


def find_hc_bin() -> str | None:
    explicit = os.environ.get("OMNI_HC_BIN") or os.environ.get("HERDR_CORE_BIN")
    if explicit:
        return explicit if os.path.exists(explicit) or shutil.which(explicit) else None
    for candidate in (
        shutil.which("hc"),
        shutil.which("herdr-core"),
        os.path.expanduser("~/.local/bin/hc"),
        os.path.expanduser("~/.local/bin/herdr-core"),
    ):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def find_herdr_app_bin() -> str | None:
    explicit = os.environ.get("OMNI_HERDR_APP_BIN")
    if explicit:
        return explicit if os.path.exists(explicit) or shutil.which(explicit) else None
    for candidate in (
        shutil.which("herdr-app"),
        os.path.expanduser("~/.local/bin/herdr-app"),
    ):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def find_rex_bin() -> str | None:
    explicit = os.environ.get("OMNI_REX_BIN") or os.environ.get("REX_BIN")
    if explicit:
        return explicit if os.path.exists(explicit) or shutil.which(explicit) else None
    for candidate in (
        shutil.which("rex"),
        os.path.expanduser("~/.local/bin/rex"),
        "/Applications/Rex.app/Contents/Helpers/Rex Server.rex/Contents/MacOS/rex",
        os.path.expanduser("~/Applications/Rex.app/Contents/Helpers/Rex Server.rex/Contents/MacOS/rex"),
    ):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _hc_id(prefix: str, raw: str) -> str:
    return prefix + raw if _HC_ID_RE.fullmatch(raw) else prefix + ":" + _opaque_id(raw)


def _run_cmd(argv: list[str], timeout: float = 8.0) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _run_json(argv: list[str], timeout: float) -> dict:
    proc = _run_cmd(argv, timeout=timeout)
    if proc and not proc.returncode:
        try:
            data = json.loads(proc.stdout)
        except ValueError:
            return {}
        if isinstance(data, dict):
            return data
    return {}


_ORIG_RUN_CMD = _run_cmd
_ORIG_RUN_JSON = _run_json


class _HcRpcClient:
    """Persistent `hc connect` JSON-RPC 2.0 pipe that eliminates per-tick `hc` forks."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._bin: str = ""
        self._buf = bytearray()
        self._next_id = 0

    def close(self) -> None:
        with self._lock:
            self._reset_locked()

    def _reset_locked(self) -> None:
        proc = self._proc
        self._proc = None
        self._bin = ""
        self._buf.clear()
        if proc is not None:
            for stream in (proc.stdin, proc.stdout):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            try:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def _ensure_locked(self, hc_bin: str) -> bool:
        if self._proc is not None and self._proc.poll() is None and self._bin == hc_bin:
            return True
        self._reset_locked()
        try:
            self._proc = subprocess.Popen(
                [hc_bin, "connect"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            )
            self._bin = hc_bin
            return True
        except OSError:
            self._proc = None
            self._bin = ""
            return False

    def _readline_locked(self, deadline: float) -> bytes | None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return None
        fd = proc.stdout.fileno()
        while True:
            nl = self._buf.find(b"\n")
            if nl >= 0:
                line = bytes(self._buf[:nl])
                del self._buf[:nl + 1]
                return line
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            with selectors.DefaultSelector() as sel:
                sel.register(fd, selectors.EVENT_READ)
                if not sel.select(timeout=remaining):
                    return None
            chunk = os.read(fd, 65536)
            if not chunk:
                return None
            self._buf.extend(chunk)

    def call(self, hc_bin: str, method: str, params: dict | None = None,
             timeout: float = 4.0) -> tuple[bool, dict | None]:
        with self._lock:
            for attempt in range(2):
                if not self._ensure_locked(hc_bin):
                    return False, None
                proc = self._proc
                if proc is None or proc.stdin is None:
                    return False, None
                self._next_id += 1
                req_id = self._next_id
                payload = (json.dumps({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": method,
                    "params": params or {},
                }) + "\n").encode("utf-8")
                try:
                    proc.stdin.write(payload)
                    proc.stdin.flush()
                except OSError:
                    self._reset_locked()
                    if attempt == 0:
                        continue
                    return False, None
                deadline = time.monotonic() + timeout
                while True:
                    raw = self._readline_locked(deadline)
                    if raw is None:
                        self._reset_locked()
                        if attempt == 0:
                            break
                        return False, None
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        msg = json.loads(line.decode("utf-8", errors="replace"))
                    except ValueError:
                        continue
                    if not isinstance(msg, dict) or msg.get("id") != req_id:
                        continue
                    if "error" in msg:
                        return False, None
                    res = msg.get("result")
                    return True, res if isinstance(res, dict) else {}
            return False, None


_hc_rpc = _HcRpcClient()
atexit.register(_hc_rpc.close)


def _hc_use_rpc(hc_bin: str) -> bool:
    return (
        _env_enabled("OMNI_HC_RPC", True)
        and _run_cmd is _ORIG_RUN_CMD
        and _run_json is _ORIG_RUN_JSON
        and os.path.isfile(hc_bin)
        and os.access(hc_bin, os.X_OK)
    )


def _hc_fetch_json(hc_bin: str, method: str, params: dict, cli_argv: list[str],
                   timeout: float = 4.0) -> dict | None:
    if _hc_use_rpc(hc_bin):
        ok, res = _hc_rpc.call(hc_bin, method, params, timeout=timeout)
        if ok and isinstance(res, dict):
            return res
    proc = _run_cmd(cli_argv, timeout=timeout)
    if not proc or proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def is_federated_hc_pane(pane_id: str) -> bool:
    """True when `pane_id` targets a terminal on a federated `hc` peer (`machine/t7`)."""
    meta = get_pane_meta(pane_id)
    return bool(meta and meta.get("backend") == "hc" and "/" in str(meta.get("raw_id") or ""))


def put_file_via_hc(spool_path: str, pane_id: str, clean_filename: str, *, timeout: float = 120.0) -> str:
    """Deliver an uploaded file to a federated `hc` terminal via `hc put --json`."""
    meta = get_pane_meta(pane_id)
    if not meta or meta.get("backend") != "hc" or not meta.get("raw_id"):
        raise OSError(f"unknown hc pane {pane_id}")
    hc_bin = find_hc_bin()
    if not hc_bin:
        raise OSError("hc binary not found")
    with tempfile.TemporaryDirectory() as staging:
        staged = os.path.join(staging, clean_filename)
        shutil.copyfile(spool_path, staged)
        proc = _run_cmd([hc_bin, "put", "--json", meta["raw_id"], staged], timeout=timeout)
    if not proc or proc.returncode != 0:
        detail = ((proc.stderr or proc.stdout) if proc else "hc put failed").strip()[:200]
        raise OSError(detail or "hc put failed")
    try:
        data = json.loads(proc.stdout)
    except ValueError as exc:
        raise OSError("hc put returned invalid JSON") from exc
    dest = str(data.get("path") or "").strip() if isinstance(data, dict) else ""
    if not dest:
        raise OSError("hc put returned no destination path")
    os.remove(spool_path)
    return dest


def _detect_agent_kind(app_hint: str = "", process_name: str = "", argv: list[str] | None = None,
                       title: str = "") -> str:
    """Return a normalized coding-agent name if recognized, else ''."""
    candidates = []
    if app_hint:
        candidates.append(app_hint)
    if process_name:
        candidates.append(os.path.basename(process_name))
    for arg in (argv or [])[:3]:
        if isinstance(arg, str) and arg:
            candidates.append(os.path.basename(arg))
    for raw in candidates:
        low = raw.strip().lower().lstrip("-")
        if low in KNOWN_AGENTS:
            return KNOWN_AGENTS[low]
        for token, canonical in KNOWN_AGENTS.items():
            if low.startswith(token + "-") or low.endswith("/" + token):
                return canonical
    # Some OSC 7501 reporters identify an agent by app name even if unfamiliar.
    if app_hint and not _is_shell_hint(app_hint):
        return app_hint.strip().lower()[:32]
    low_title = (title or "").lower()
    for token in ("claude", "codex", "opencode", "omp", "gemini", "kimi", "antigravity"):
        if token in low_title:
            return "agy" if token == "antigravity" else token
    return ""


def _map_osc7501_status(state: str | None, kind: str | None = None) -> str:
    s = (state or "").strip().lower()
    if s == "blocked":
        return "blocked"
    if s == "error":
        return "blocked" if (kind or "").strip() else "idle"
    if s == "working":
        return "working"
    if s == "done":
        return "done"
    if s == "idle":
        return "idle"
    return "unknown"


def backend_of(pane_id: str) -> str | None:
    if not isinstance(pane_id, str):
        return None
    if pane_id.startswith("hc:"):
        return "hc"
    if pane_id.startswith("rex:"):
        return "rex"
    return None


def space_backend_of(ident: str) -> str | None:
    return backend_of(ident)


def get_pane_meta(pane_id: str) -> dict | None:
    with _lock:
        meta = _pane_meta.get(pane_id)
        return dict(meta) if meta else None


def get_space_meta(workspace_id: str) -> dict | None:
    with _lock:
        meta = _space_meta.get(workspace_id)
        return dict(meta) if meta else None


def get_tab_meta(tab_id: str) -> dict | None:
    with _lock:
        meta = _tab_meta.get(tab_id)
        return dict(meta) if meta else None


# ---------------------------------------------------------------------------
# Herdr Core (hc / Herdr.app)
# ---------------------------------------------------------------------------

def _hc_app_layout() -> dict[str, dict]:
    """Join App's active Space/Tab and focused pane with Core's terminal address."""
    app_bin = find_herdr_app_bin()
    if not app_bin:
        return {}
    spaces = _run_json([app_bin, "ls"], timeout=4.0).get("spaces") or []
    if not spaces:
        return {}
    status = _run_json([app_bin, "status"], timeout=4.0)
    mapping: dict[str, dict] = {}
    for s_idx, space in enumerate(spaces, start=1):
        if not isinstance(space, dict) or not isinstance(space.get("id"), str) or not space["id"]:
            continue
        space_name = (space.get("name") or os.path.basename(space.get("folder") or "") or f"space-{s_idx}").strip()
        ws_id = _hc_id("hc:ws:", space["id"])
        space_focused = status.get("space", space["id"] if space.get("active") else None) == space["id"]
        for t_idx, tab in enumerate(space.get("tabs") or [], start=1):
            if not isinstance(tab, dict) or not isinstance(tab.get("id"), str) or not tab["id"]:
                continue
            tab_name = (tab.get("name") or str(t_idx)).strip()
            tab_id = _hc_id("hc:tab:", tab["id"])
            tab_active = (status["tab"] == tab["id"] if space_focused and "tab" in status
                          else tab.get("active") is True)
            tab_focused = space_focused and tab_active
            for entry in tab.get("terminals") or tab.get("panes") or []:
                if isinstance(entry, str):
                    entry = {"terminal": entry}
                if not isinstance(entry, dict):
                    continue
                addr = entry.get("terminal") or entry.get("address")
                if not isinstance(addr, str) or not addr:
                    continue
                mapping[addr] = {
                    "raw_space": space["id"],
                    "raw_tab": tab["id"],
                    "folder": space.get("folder") if isinstance(space.get("folder"), str) else "",
                    "workspace_id": ws_id, "workspace_label": space_name, "workspace_number": s_idx,
                    "tab_id": tab_id, "tab_label": tab_name, "tab_number": t_idx,
                    "space_focused": space_focused, "tab_active": tab_active, "tab_focused": tab_focused,
                    "pane_focused": bool(tab_focused and entry.get("pane")
                                         and entry["pane"] == status.get("focused_pane")),
                    "pane_label": entry.get("name") or "",
                }
    return mapping


def _classify_hc_terminal(merged: dict) -> dict:
    fg = merged.get("foreground") if isinstance(merged.get("foreground"), dict) else {}
    cwd = (fg.get("cwd") or merged.get("cwd") or "").strip()
    # Installed hc ls emits compact `agent` / string `status`; older payloads
    # and the full Core API carry the OSC object instead.
    status = merged.get("status")
    status_obj = status if isinstance(status, dict) else {}
    raw_status = status if isinstance(status, str) else status_obj.get("state")
    status_kind = (status_obj.get("kind") or "").strip().lower()
    status_state = _map_osc7501_status(raw_status, status_kind) if raw_status else "idle"
    status_app = status_obj.get("app") or ""
    merged_agent = merged.get("agent") or ""
    app_hint = ("" if _is_shell_hint(status_app) else status_app) or (
        "" if _is_shell_hint(merged_agent) else merged_agent
    )
    status_msg = status_obj.get("msg") or status_obj.get("title") or ""
    term_title = (merged.get("title") or "").strip()
    fg_name = (fg.get("name") or "").strip()
    fg_argv = fg.get("argv") if isinstance(fg.get("argv"), list) else (merged.get("argv") or [])
    agent_kind = _detect_agent_kind(app_hint, fg_name, fg_argv, term_title)
    if (not agent_kind and status_obj and not _is_shell_hint(status_app)
            and not _is_shell_hint(merged_agent) and not _is_shell_hint(fg_name)):
        agent_kind = (fg_name or "agent").strip().lower()
    return {
        "fg": fg, "cwd": cwd, "raw_status": raw_status or "",
        "status_state": status_state, "status_kind": status_kind, "status_msg": status_msg,
        "term_title": term_title, "fg_name": fg_name, "fg_argv": fg_argv,
        "agent_kind": agent_kind,
    }


def poll_hc() -> tuple[list[dict], list[dict], list[dict], list[dict]]:
    """Poll `hc` via persistent `hc connect` JSON-RPC (fallback `hc ls --json`)."""
    hc_bin = find_hc_bin()
    if not hc_bin or not _env_enabled("OMNI_ENABLE_HC", True):
        return [], [], [], []
    payload = _hc_fetch_json(hc_bin, "terminal.list", {}, [hc_bin, "ls", "--json"], timeout=6.0)
    if not payload:
        return [], [], [], []
    terminals = payload.get("terminals")
    if not isinstance(terminals, list):
        return [], [], [], []

    layout = _hc_app_layout() if terminals else {}
    # Compact `hc ls --json` omits foreground PID/argv, title, and rows; fetch per-terminal
    # details for local live terminals missing foreground so agents like agy/omp/claude are
    # recognized and bound without hooks.
    compact_local = [
        str(t.get("address") or "").strip()
        for t in terminals
        if isinstance(t, dict) and t.get("state") == "live"
        and str(t.get("address") or "").strip()
        and "/" not in str(t.get("address") or "")
        and not isinstance(t.get("foreground"), dict)
    ]
    hc_details: dict[str, dict] = {}
    if compact_local:
        def _fetch_hc_detail(addr: str) -> dict:
            data = _hc_fetch_json(
                hc_bin, "terminal.get", {"terminal": addr}, [hc_bin, "get", addr, "--json"], timeout=3.0,
            ) or {}
            term = data.get("terminal") if isinstance(data.get("terminal"), dict) else data
            return term if term.get("address") == addr and term.get("state") == "live" else {}

        if len(compact_local) == 1 or _hc_use_rpc(hc_bin):
            for addr in compact_local:
                hc_details[addr] = _fetch_hc_detail(addr)
        else:
            with ThreadPoolExecutor(max_workers=min(6, len(compact_local))) as pool:
                futs = {pool.submit(_fetch_hc_detail, addr): addr for addr in compact_local}
                for fut, addr in futs.items():
                    try:
                        hc_details[addr] = fut.result(timeout=4.0)
                    except Exception:
                        hc_details[addr] = {}

    hc_classified: dict[str, tuple[dict, dict]] = {}
    local_agent_cwds: dict[tuple[str, str], int] = {}
    batch_pids: list[int] = []
    for t in terminals:
        if not isinstance(t, dict) or t.get("state") != "live":
            continue
        raw_addr = str(t.get("address") or "").strip()
        if not raw_addr:
            continue
        detail = hc_details.get(raw_addr) or {}
        merged = {**t, **detail} if detail else t
        parsed = _classify_hc_terminal(merged)
        hc_classified[raw_addr] = (merged, parsed)
        if "/" in raw_addr:
            continue
        agent_kind = parsed["agent_kind"]
        cwd = parsed["cwd"]
        if agent_kind in ("codex", "opencode") and os.path.isabs(cwd):
            key = (agent_kind, os.path.realpath(cwd))
            local_agent_cwds[key] = local_agent_cwds.get(key, 0) + 1
        fg_pid = parsed["fg"].get("pid")
        if type(fg_pid) is int and fg_pid > 0:
            batch_pids.append(fg_pid)

    agents: list[dict] = []
    shells: list[dict] = []
    ws_map: dict[str, dict] = {}
    tab_map: dict[str, dict] = {}
    launch_spaces: dict[str, dict] = {}
    with _lock:
        prev_pane_meta = dict(_pane_meta)
    new_pane_meta: dict[str, dict] = {}
    live_hc_keys: set[tuple[str, str, str]] = set()

    with _batch_chat_processes(batch_pids):
        prefetch_pids: list[int] = []
        has_local_codex = False
        for raw_addr, (merged, parsed) in hc_classified.items():
            if "/" in raw_addr:
                continue
            live_hc_keys.add(("hc", "", raw_addr))
            agent_kind = parsed["agent_kind"]
            if agent_kind not in _LIVE_PROBE_AGENTS or agent_kind == "opencode":
                continue
            fg = parsed["fg"]
            cwd = parsed["cwd"]
            same_cwd = (local_agent_cwds.get((agent_kind, os.path.realpath(cwd)), 1)
                        if os.path.isabs(cwd) and agent_kind in ("codex", "opencode") else 1)
            owner, owner_agent = _live_agent_owner(fg, None, agent_kind)
            if not owner or not owner_agent:
                continue
            pane_cwd = cwd or (fg.get("cwd") if isinstance(fg, dict) else "") or ""
            lookup_title = (
                _codex_candidate_title(parsed["term_title"], parsed["status_msg"])
                if agent_kind == "codex" else parsed["term_title"]
            )
            hit, _, _ = _cached_live_binding_lookup(
                "hc", "", raw_addr, owner, owner_agent, pane_cwd, lookup_title, same_cwd,
            )
            if hit:
                continue
            if agent_kind == "codex":
                has_local_codex = True
            fg_pid = fg.get("pid")
            if type(fg_pid) is int and fg_pid > 0:
                prefetch_pids.append(fg_pid)
        if has_local_codex:
            daemon_pid = _codex_daemon_pid()
            if daemon_pid is not None:
                prefetch_pids.append(daemon_pid)
        open_files_map = _open_files_by_pid(prefetch_pids) if prefetch_pids else None

        for order, t in enumerate(terminals):
            if not isinstance(t, dict) or t.get("state") != "live":
                continue
            raw_addr = str(t.get("address") or "").strip()
            if not raw_addr:
                continue
            detail = hc_details.get(raw_addr) or {}
            merged, parsed = hc_classified[raw_addr]
            pane_id = _hc_id("hc:", raw_addr)
            host_label = raw_addr.split("/", 1)[0] if "/" in raw_addr else "local"
            fg = parsed["fg"]
            cwd = parsed["cwd"]
            project = os.path.basename(cwd.rstrip("/")) if cwd else "herdr-app"
            raw_status = parsed["raw_status"]
            status_state = parsed["status_state"]
            status_kind = parsed.get("status_kind", "")
            status_msg = parsed["status_msg"]
            term_title = parsed["term_title"]
            fg_name = parsed["fg_name"]
            fg_argv = parsed["fg_argv"]
            agent_kind = parsed["agent_kind"]

            loc = layout.get(raw_addr)
            if loc:
                ws_id = loc["workspace_id"]
                ws_label = loc["workspace_label"]
                ws_num = loc["workspace_number"]
                tab_id = loc["tab_id"]
                tab_label = loc["tab_label"]
                tab_num = loc["tab_number"]
                space_focused = loc["space_focused"]
                tab_active, tab_focused = loc["tab_active"], loc["tab_focused"]
                pane_focused = loc["pane_focused"]
            else:
                ws_label = project
                group = _opaque_id(host_label, cwd)
                ws_id, tab_id = f"hc:ws:dir:{group}", f"hc:tab:dir:{group}"
                ws_num = len(ws_map) + 1
                tab_label, tab_num = "1", 1
                space_focused = tab_active = tab_focused = pane_focused = False

            label = (merged.get("name") or (loc or {}).get("pane_label") or "").strip()

            ws_entry = ws_map.setdefault(ws_id, {
                "workspace_id": ws_id,
                "label": ws_label,
                "number": ws_num,
                "focused": space_focused,
                "tab_count": 0,
                "pane_count": 0,
                "active_tab_id": "",
                "repo": ws_label,
                "host": host_label,
                "remote": None,
                "source": "herdr-core",
            })
            ws_entry["pane_count"] += 1
            if tab_active:
                ws_entry["active_tab_id"] = tab_id
            if loc and host_label == "local":
                folder = loc["folder"]
                programs = _launch_programs(folder)
                if programs:
                    ws_entry["launch_programs"] = programs
                    launch_spaces[ws_id] = {
                        "backend": "hc", "raw_id": loc["raw_space"], "folder": folder,
                    }

            if tab_id not in tab_map:
                ws_entry["tab_count"] += 1
                tab_map[tab_id] = {
                    "tab_id": tab_id,
                    "workspace_id": ws_id,
                    "label": tab_label,
                    "number": tab_num,
                    "focused": tab_focused,
                    "pane_count": 0,
                    "host": host_label,
                    "remote": None,
                    "source": "herdr-core",
                }
            tab_map[tab_id]["pane_count"] += 1

            session_ref = chat_target = None
            live_owner = None
            same_cwd_count = 1
            if host_label == "local":
                bound_terminal = detail or (t if isinstance(t.get("foreground"), dict) else None)
                if os.path.isabs(cwd) and agent_kind in ("codex", "opencode"):
                    same_cwd_count = local_agent_cwds.get((agent_kind, os.path.realpath(cwd)), 1)
                session_ref, chat_target = _hc_chat_binding(
                    hc_bin, raw_addr, agent_kind,
                    terminal=bound_terminal, allow_fetch=False,
                    same_cwd_count=same_cwd_count,
                    open_files_map=open_files_map,
                    use_cache=True,
                )
                if session_ref:
                    agent_kind = session_ref["agent"]
                    if agent_kind == "codex":
                        owner, owner_agent = _live_agent_owner(fg, None, "codex")
                        if owner_agent == "codex" and owner:
                            live_owner = dict(owner)
                elif agent_kind == "codex":
                    prev = prev_pane_meta.get(pane_id)
                    if (prev and (prev.get("session_ref") or {}).get("agent") == "codex"
                            and prev.get("chat_target") and isinstance(prev.get("live_owner"), dict)):
                        _, _, hook_agent = _agent_hook_binding(
                            "hc", raw_addr, fg, _agent_hook_record("hc", raw_addr),
                        )
                        if not hook_agent:
                            owner, owner_agent = _live_agent_owner(fg, None, "codex")
                            if owner_agent == "codex" and owner == prev["live_owner"]:
                                session_ref = dict(prev["session_ref"])
                                chat_target = prev["chat_target"]
                                live_owner = dict(owner)
            new_pane_meta[pane_id] = {
                "backend": "hc",
                "raw_id": raw_addr,
                "pane_kind": "agent" if agent_kind else "shell",
                "status": status_state,
                "status_kind": status_kind,
                "cwd": cwd,
                "same_cwd_count": same_cwd_count,
                "session_ref": session_ref,
                "chat_target": chat_target,
                "live_owner": live_owner,
                "process": {
                    "name": fg_name[:64],
                    "cmdline": " ".join(str(x) for x in fg_argv)[:200],
                } if fg_name else {},
                "status_raw": raw_status or "",
            }

            if agent_kind:
                agents.append({
                    "pane_id": pane_id,
                    "agent": agent_kind,
                    "label": label or raw_addr,
                    "workspace_label": ws_label,
                    "status": status_state,
                    **({"blocked_kind": status_kind} if status_kind else {}),
                    "cwd": cwd,
                    "project": project,
                    "host": host_label,
                    "remote": None,
                    "workspace_id": ws_id,
                    "tab_id": tab_id,
                    "title": status_msg or term_title,
                    "focused": pane_focused,
                    "scrollback": 0,  # Live Core agent views never ask Core to scroll the app.
                    "viewport_rows": int(merged.get("rows") or 0),
                    "order": order,
                    "has_session": session_ref is not None,
                    **({"chat_target": chat_target} if chat_target else {
                        "chat_unavailable": (
                            "chat-other-host" if host_label != "local" else
                            "multi-pane-ambiguous" if agent_kind in ("codex", "opencode") and same_cwd_count > 1 else
                            "agent-hook-needed" if agent_kind in _HOOK_AGENTS else
                            "core-omp-binding" if agent_kind == "omp" else "core-no-binding"
                        ),
                    }),
                    "source": "herdr-core",
                    "source_label": "Herdr App",
                })
            else:
                shells.append({
                    "pane_id": pane_id,
                    "label": label or fg_name or raw_addr,
                    "workspace_label": ws_label,
                    "cwd": cwd,
                    "project": project,
                    "host": host_label,
                    "remote": None,
                    "workspace_id": ws_id,
                    "tab_id": tab_id,
                    "focused": pane_focused,
                    "scrollback": 1000,
                    "viewport_rows": int(merged.get("rows") or 0),
                    "order": order,
                    "source": "herdr-core",
                    "source_label": "Herdr App",
                })

    _prune_live_binding_cache("hc", live_hc_keys)

    with _lock:
        for k in [k for k, v in _pane_meta.items() if v.get("backend") == "hc"]:
            _pane_meta.pop(k, None)
        _pane_meta.update(new_pane_meta)
        for k in [k for k, v in _space_meta.items() if v.get("backend") == "hc"]:
            _space_meta.pop(k, None)
        _space_meta.update(launch_spaces)
        for k in [k for k, v in _tab_meta.items() if v.get("backend") == "hc"]:
            _tab_meta.pop(k, None)
        raw_tabs_by_id = {loc["tab_id"]: loc["raw_tab"] for loc in layout.values() if loc.get("raw_tab")}
        for tab_id in tab_map:
            entry = {"backend": "hc", "raw_id": raw_tabs_by_id.get(tab_id, tab_id)}
            if tab_id in raw_tabs_by_id:
                entry["app_tab"] = True
            _tab_meta[tab_id] = entry

    return agents, shells, list(ws_map.values()), list(tab_map.values())


# ---------------------------------------------------------------------------
# Superlogical Rex (`rex`)
# ---------------------------------------------------------------------------

def _rex_block_call(rex_bin: str, session_id: str, block_id: str, method: str) -> dict:
    return _run_json([rex_bin, "--autostart=false", "block", "call", "-s", session_id,
                      "-b", block_id, method], timeout=3.0)


def _rex_block_details(rex_bin: str, session_id: str, block_id: str) -> dict:
    """Query process, OSC 7501 status, OSC 7577 resume records and title."""
    def call(method):
        return _rex_block_call(rex_bin, session_id, block_id, method)

    return {
        "process": call("process"),
        "status_records": call("program_status").get("records") or [],
        "resume_records": call("program_resume_records").get("records"),
        "title": str(call("title").get("title") or "").strip(),
    }


def _rex_whoami_cached(rex_bin: str, *, force: bool = False) -> dict:
    key = (rex_bin, os.environ.get("REX_SERVER", ""))
    now = time.monotonic()
    if not force:
        with _lock:
            cached = _rex_whoami_cache.get(key)
        if cached and now < cached[0]:
            return dict(cached[1])
    identity = _run_json([rex_bin, "--autostart=false", "whoami", "--json"], timeout=3.0)
    if identity:
        with _lock:
            _rex_whoami_cache[key] = (now + _REX_WHOAMI_TTL, dict(identity))
    return identity


def _rex_invalidate_whoami(rex_bin: str) -> None:
    key = (rex_bin, os.environ.get("REX_SERVER", ""))
    with _lock:
        _rex_whoami_cache.pop(key, None)


def _rex_unix_socket_path(identity: dict) -> str | None:
    endpoint = identity.get("endpoint")
    if not isinstance(endpoint, str) or not endpoint.startswith("unix://"):
        return None
    sock_path = unquote(endpoint[len("unix://"):])
    if not sock_path:
        return None
    try:
        st = os.stat(sock_path)
    except OSError:
        return None
    return sock_path if stat.S_ISSOCK(st.st_mode) else None


def _rex_cached_unix_socket(rex_bin: str) -> str | None:
    if not _env_enabled("OMNI_REX_UNIX_WS", True):
        return None
    key = (rex_bin, os.environ.get("REX_SERVER", ""))
    with _lock:
        cached = _rex_whoami_cache.get(key)
    if not cached or time.monotonic() >= cached[0]:
        return None
    return _rex_unix_socket_path(cached[1])


class _RexUnixRPC:
    """Rex control WebSocket (`rex.control.v1`) over a local Unix socket."""

    def __init__(self, sock_path: str, *, timeout: float = 3.0):
        self.sock_path = sock_path
        self.timeout = timeout
        self._cm = None
        self._ws = None
        self._req_id = 0
        self.api_revision = 0
        self._attached_sessions: set[str] = set()

    def is_open(self) -> bool:
        return self._ws is not None

    def connect(self) -> _RexUnixRPC:
        if self._ws is not None:
            return self
        from websockets.sync.client import unix_connect
        self._cm = unix_connect(
            self.sock_path,
            uri="ws://localhost/api/control",
            subprotocols=["rex.control.v1"],
            open_timeout=min(1.5, self.timeout),
            close_timeout=1.0,
            max_queue=256,
        )
        try:
            self._ws = self._cm.__enter__()
            self._ws.send(json.dumps({
                "type": "hello",
                "api_revision": 69,
                "api_min_revision": 0,
                "client": {"kind": "other", "name": "omni-remote"},
            }))
            welcome = json.loads(self._ws.recv(timeout=min(2.0, self.timeout)))
            if not isinstance(welcome, dict) or welcome.get("type") != "welcome":
                raise RuntimeError("rex control handshake failed")
            self.api_revision = int(welcome.get("api_revision") or 0)
            self._attached_sessions.clear()
            return self
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        self._attached_sessions.clear()
        if self._cm is not None:
            try:
                self._cm.__exit__(None, None, None)
            except Exception:
                pass
        self._cm = None
        self._ws = None

    def __enter__(self) -> _RexUnixRPC:
        return self.connect()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def drain_events(self) -> None:
        if self._ws is None:
            return
        for _ in range(512):
            try:
                self._ws.recv(timeout=0)
            except TimeoutError:
                break

    def prune_attached(self, live_sids: set[str]) -> None:
        self._attached_sessions &= live_sids

    def ensure_attached(self, session_id: str) -> dict | None:
        if session_id in self._attached_sessions:
            return {}
        attached = self.call("session.attach", {"session_id": session_id})
        if not isinstance(attached, dict):
            return None
        self._attached_sessions.add(session_id)
        return attached

    def session_view(self, session_id: str) -> dict | None:
        if session_id in self._attached_sessions:
            res = self.call("session.view", {"session_id": session_id})
            if isinstance(res, dict):
                view = res.get("view") if isinstance(res.get("view"), dict) else res
                if isinstance(view.get("windows"), list):
                    return view
            self._attached_sessions.discard(session_id)
        attached = self.call("session.attach", {"session_id": session_id})
        if not isinstance(attached, dict):
            return None
        self._attached_sessions.add(session_id)
        view = attached.get("view")
        return view if isinstance(view, dict) else attached

    def call(self, method: str, payload: dict | None = None, *, timeout: float | None = None) -> dict | None:
        if self._ws is None:
            return None
        self._req_id += 1
        rid = str(self._req_id)
        req: dict = {"type": "request", "id": rid, "method": method}
        if payload is not None:
            req["payload"] = payload
        self._ws.send(json.dumps(req))
        deadline = time.monotonic() + (timeout if timeout is not None else self.timeout)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"rex rpc timeout: {method}")
            raw = self._ws.recv(timeout=remaining)
            msg = json.loads(raw)
            if not isinstance(msg, dict):
                continue
            if msg.get("type") == "response" and str(msg.get("id")) == rid:
                if "error" in msg:
                    return None
                res = msg.get("payload")
                return res if isinstance(res, dict) else {}

    def block_call(self, session_id: str, block_id: str, method: str,
                   args: dict | None = None, *, timeout: float | None = None) -> dict:
        res = self.call(
            f"com.superlogical.terminal.{method}",
            {"session_id": session_id, "block_id": block_id, "args": args or {}},
            timeout=timeout,
        )
        return res if isinstance(res, dict) else {}

    def format_supports_area(self) -> bool:
        key = (self.sock_path, self.api_revision)
        with _lock:
            cached = _rex_area_cache.get(key)
        if cached is not None:
            return cached
        supported = False
        help_data = self.call("help.all", timeout=4.0) or {}
        for bt in help_data.get("block_types") or []:
            if not isinstance(bt, dict):
                continue
            for m in bt.get("methods") or []:
                if not isinstance(m, dict):
                    continue
                if (m.get("invoke") or {}).get("method") == "com.superlogical.terminal.format":
                    props = ((m.get("args_schema") or {}).get("properties") or {})
                    supported = isinstance(props, dict) and "area" in props
                    break
        with _lock:
            _rex_area_cache[key] = supported
        return supported

    def format_screen(self, session_id: str, block_id: str, fmt: str = "text", *,
                      unwrap: bool = False, active_only: bool = True) -> str:
        if active_only and not self.format_supports_area():
            return ""
        args: dict = {"format": fmt, "trim": True, "unwrap": unwrap}
        if active_only:
            args["area"] = {"from": {"tag": "active", "x": 0, "y": 0}}
        res = self.block_call(session_id, block_id, "format", args, timeout=6.0)
        content = res.get("content")
        return content if isinstance(content, str) else ""

    def terminal_input(self, session_id: str, block_id: str, parts: list[dict], *,
                       timeout: float = 6.0) -> bool | None:
        res = self.call(
            "com.superlogical.terminal.input",
            {"session_id": session_id, "block_id": block_id, "args": {"parts": parts}},
            timeout=timeout,
        )
        if res is None:
            return None
        return isinstance(res.get("bytes_written"), int)


class _RexUnixRPCPool:
    """Thread-safe persistent local Rex WebSocket pool.

    Keeping one connection open and using `session.view` after initial attach avoids
    broadcasting `client_connected`/`client_disconnected` to Rex.app on every poll tick.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rpc: _RexUnixRPC | None = None
        self._sock_path: str = ""
        self._cls: type | None = None

    def close(self) -> None:
        with self._lock:
            self._reset_locked()

    def _reset_locked(self) -> None:
        rpc = self._rpc
        self._rpc = None
        self._sock_path = ""
        self._cls = None
        if rpc is not None:
            try:
                rpc.__exit__(None, None, None)
            except Exception:
                pass

    def _ensure_locked(self, sock_path: str, timeout: float):
        cls = _RexUnixRPC
        if (
            self._rpc is not None
            and self._sock_path == sock_path
            and self._cls is cls
            and (not hasattr(self._rpc, "is_open") or self._rpc.is_open())
        ):
            if hasattr(self._rpc, "timeout"):
                self._rpc.timeout = timeout
            return self._rpc
        self._reset_locked()
        rpc = cls(sock_path, timeout=timeout)
        rpc.__enter__()
        self._rpc = rpc
        self._sock_path = sock_path
        self._cls = cls
        return rpc

    def run(self, sock_path: str, fn, *, timeout: float = 4.0):
        with self._lock:
            for attempt in range(2):
                rpc = self._ensure_locked(sock_path, timeout)
                try:
                    if hasattr(rpc, "drain_events"):
                        rpc.drain_events()
                    return fn(rpc)
                except Exception:
                    self._reset_locked()
                    if attempt == 1:
                        raise


_rex_rpc_pool = _RexUnixRPCPool()
atexit.register(_rex_rpc_pool.close)


def _rex_rpc_ensure_attached(rpc, session_id: str) -> bool:
    if hasattr(rpc, "ensure_attached"):
        return rpc.ensure_attached(session_id) is not None
    return rpc.call("session.attach", {"session_id": session_id}) is not None


def _rex_rpc_session_view(rpc, session_id: str) -> dict | None:
    if hasattr(rpc, "session_view"):
        return rpc.session_view(session_id)
    attached = rpc.call("session.attach", {"session_id": session_id})
    if not isinstance(attached, dict):
        return None
    view = attached.get("view")
    return view if isinstance(view, dict) else attached


def _rex_local_host(rex_bin: str) -> str:
    identity = _rex_whoami_cached(rex_bin)
    endpoint = identity.get("endpoint")
    return (identity.get("host_id") or "") if isinstance(endpoint, str) and endpoint.startswith("unix:") else ""


def _rex_chat_is_current(rex_bin: str, meta: dict, token: str) -> bool:
    sid, bid = meta["session_id"], meta["raw_id"]
    binding = meta.get("chat_binding")
    sock_path = _rex_cached_unix_socket(rex_bin) if sid else None
    if binding in {"omp-bridge", "agent-hook", "live-proc"}:
        # A moved block's PID is only meaningful on the host that wrote the record.
        host = meta.get("host_id")
        if not host:
            return False
        agent = (meta.get("session_ref") or {}).get("agent", "")
        need_live_title = binding == "live-proc" and agent in ("codex", "opencode")
        view = process = title_resp = None
        if sock_path:
            try:
                def _fetch(rpc):
                    v = _rex_rpc_session_view(rpc, sid)
                    p = rpc.block_call(sid, bid, "process")
                    t = rpc.block_call(sid, bid, "title") if need_live_title else {}
                    return v, p, t
                view, process, title_resp = _rex_rpc_pool.run(sock_path, _fetch, timeout=3.0)
            except Exception:
                _rex_invalidate_whoami(rex_bin)
                view = process = title_resp = None
        if not isinstance(view, dict) or not isinstance(process, dict):
            with ThreadPoolExecutor(max_workers=3 if need_live_title else 2) as pool:
                view_fut = pool.submit(
                    _run_json,
                    [rex_bin, "--autostart=false", "session", "inspect", sid, "--json"],
                    timeout=3.0,
                )
                proc_fut = pool.submit(_rex_block_call, rex_bin, sid, bid, "process")
                title_fut = pool.submit(_rex_block_call, rex_bin, sid, bid, "title") if need_live_title else None
                view = view_fut.result()
                process = proc_fut.result()
                title_resp = title_fut.result() if title_fut else {}
        if not any(
            b.get("block_id") == bid and b.get("host_id") == host
            for w in view.get("windows") or [] for layer in w.get("layers") or []
            for b in layer.get("blocks") or []
        ):
            return False
        fg = process.get("foreground")
        ancestors = process.get("ancestors") or []
        if binding == "omp-bridge":
            _, current, _ = _rex_omp_binding(sid, bid, fg)
        elif binding == "agent-hook":
            _, current, _ = _agent_hook_binding("rex", bid, fg, _agent_hook_record("rex", bid), sid)
        else:
            if _agent_hook_binding("rex", bid, fg, _agent_hook_record("rex", bid), sid)[2]:
                return False
            if _rex_omp_binding(sid, bid, fg)[2]:
                return False
            raw_live_title = (
                str(title_resp.get("title") or "").strip()
                if isinstance(title_resp, dict) and "title" in title_resp
                else ""
            )
            live_title = (
                _codex_candidate_title(raw_live_title, meta.get("title") or "")
                if agent == "codex"
                else (raw_live_title if isinstance(title_resp, dict) and "title" in title_resp else (meta.get("title") or ""))
            )
            _, current = _live_proc_chat_binding(
                "rex", bid, fg, agent, scope=sid, ancestors=ancestors,
                cwd=meta.get("cwd") or "", title=live_title,
                same_cwd_count=meta.get("same_cwd_count", 1),
            )
            if current is None and agent == "codex":
                live_owner = meta.get("live_owner")
                if isinstance(live_owner, dict):
                    owner, owner_agent = _live_agent_owner(fg, ancestors, "codex")
                    if owner_agent == "codex" and owner == live_owner:
                        return True
        return current == token
    process = None
    records = None
    if sock_path:
        try:
            def _fetch_resume(rpc):
                if not _rex_rpc_ensure_attached(rpc, sid):
                    return None, None
                p = rpc.block_call(sid, bid, "process")
                r = rpc.block_call(sid, bid, "program_resume_records").get("records") or []
                return p, r
            process, records = _rex_rpc_pool.run(sock_path, _fetch_resume, timeout=3.0)
        except Exception:
            _rex_invalidate_whoami(rex_bin)
            process = records = None
    if not isinstance(process, dict):
        process = _rex_block_call(rex_bin, sid, bid, "process")
    _, _, hook_agent = _agent_hook_binding(
        "rex", bid, process.get("foreground"), _agent_hook_record("rex", bid), sid,
    )
    if hook_agent:
        return False
    if records is None:
        records = _rex_block_call(rex_bin, sid, bid, "program_resume_records").get("records") or []
    _, current = _rex_chat_binding(meta["session_ref"]["agent"], sid, bid,
                                   [process.get("foreground"), *(process.get("ancestors") or [])],
                                   records)
    return current == token


def rex_bridge_chat_current(meta: dict, target: str) -> bool:
    rex_bin = find_rex_bin()
    return bool(target and rex_bin and _rex_chat_is_current(rex_bin, meta, target))


def _rex_live_pids(fg: dict, ancestors: list) -> set[int]:
    pids: set[int] = set()
    for proc in (fg, *(ancestors or [])):
        if isinstance(proc, dict):
            pid = proc.get("pid")
            if type(pid) is int and pid > 0:
                pids.add(pid)
    return pids


def _rex_pick_status(records: list[dict], live_pids: set[int] | None = None) -> dict | None:
    if not records:
        return None
    # Drop stale records left by an exited agent whose owner PID is no longer in this pane.
    candidates = []
    for r in records:
        if not isinstance(r, dict):
            continue
        if live_pids:
            owner = r.get("owner")
            owner_pid = owner.get("pid") if isinstance(owner, dict) else None
            if type(owner_pid) is int and owner_pid > 0 and owner_pid not in live_pids:
                continue
        candidates.append(r)
    if not candidates:
        return None

    def _rank(r: dict) -> tuple[int, int]:
        st = (r.get("state") or "").strip().lower()
        has_kind = bool((r.get("kind") or "").strip())
        order = (
            0 if st == "blocked" else
            1 if (st == "error" and has_kind) else
            2 if st == "working" else
            3 if st == "done" else
            4 if st == "error" else
            5 if st == "idle" else 6
        )
        return (order, 0 if not r.get("id") else 1)

    return min(candidates, key=_rank)

def _rex_tiled_rects(window):
    """Use the tiled tree Rex already returned, never floating or inferred positions."""
    tiled = [layer for layer in window.get("layers") or [] if layer.get("kind") == "tiled"]
    if len(tiled) != 1:
        return []
    blocks = {b.get("block_id") for b in tiled[0].get("blocks") or []
              if b.get("creator_name") == "com.superlogical.terminal"}
    stack = [tiled[0].get("layout")]
    result = []
    while stack:
        node = stack.pop()
        if not isinstance(node, dict):
            continue
        split = node.get("split")
        if isinstance(split, dict):
            stack.extend((split.get("after"), split.get("before")))
            continue
        block = node.get("block_id")
        rect = node.get("rect")
        if isinstance(block, str) and block in blocks and isinstance(rect, list) and len(rect) == 4 \
                and all(type(n) in (int, float) and 0 <= n <= 1 for n in rect):
            x, y, width, height = rect
            if width and height and x + width <= 1.000001 and y + height <= 1.000001:
                result.append({"pane_id": f"rex:{block}", "rect": rect})
                blocks.remove(block)
    return result if len(result) >= 2 else []



_AGY_RULE_RE = re.compile(r"^\s*[─━═\-=_]{4,}\s*$")
_AGY_PROMPT_LINE_RE = re.compile(r"^\s*>\s*")
_AGY_ARTIFACT_BANNER_RE = re.compile(r"\b\d+\s+artifacts?\s*[·•]\s*/artifact\b", re.IGNORECASE)
_AGY_VERSION_BAR_RE = re.compile(r"[│|]\s*v\d+\.\d+\.\d+\s*[│|]")
_AGY_NUMBERED_ITEM_RE = re.compile(r"^\s*(?:[❯▸›→>]\s*)?(\d+)\.\s+\S")
_AGY_CHECKBOX_RE = re.compile(r"\[[ xX✓✔]\]|\([ o●]\)")
_AGY_MODAL_HINTS = (
    "esc to cancel",
    "enter to select",
    "enter to confirm",
    "to navigate",
    "space to toggle",
    "tab to edit",
    "ctrl+g to edit",
    "[y/n]",
    "(y/n)",
    "yes, single permission",
    "approve all pending",
)


_CLAUDE_WORKING_ACTIVE_RE = re.compile(
    r"(?:…|\.{3})\s*\([^)]*(?:\d+[smh]|tokens?|thinking)|^[●⏺✳✶✻✽✢⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]\s*\S+(?:…|\.{3})",
    re.IGNORECASE,
)


def _claude_screen_is_working(screen: str) -> bool:
    """Detect an actively working Claude Code pane when OSC 7501 status is suppressed."""
    lines = [line.strip() for line in (screen or "").splitlines() if line.strip()]
    if len(lines) < 2:
        return False
    tail = lines[-10:]
    footer_norm = " ".join(tail[-4:]).lower()
    if "esc to interrupt" not in footer_norm:
        return False
    if any(hint in footer_norm for hint in ("esc to cancel", "enter to select", "enter to confirm", "[y/n]", "(y/n)")):
        return False
    return any(_CLAUDE_WORKING_ACTIVE_RE.search(line) for line in tail[:-1]) or "esc to interrupt" in tail[-1].lower()


def _rex_format_visible(rex_bin: str, session_id: str | None, raw_id: str,
                        fmt: str = "text", *, unwrap: bool = False) -> str:
    sock_path = _rex_cached_unix_socket(rex_bin)
    if sock_path and session_id:
        try:
            def _fetch(rpc):
                if not _rex_rpc_ensure_attached(rpc, session_id):
                    return ""
                return rpc.format_screen(session_id, raw_id, fmt, unwrap=unwrap, active_only=True)
            return _rex_rpc_pool.run(sock_path, _fetch, timeout=4.0)
        except Exception:
            _rex_invalidate_whoami(rex_bin)
    cli = [rex_bin, "--autostart=false"]
    target = ["-b", raw_id]
    if session_id:
        target[:0] = ["-s", session_id]
    # Older Rex servers silently ignore area and format compressed scrollback.
    schema = _run_json([*cli, "api", "describe", "com.superlogical.terminal.format", "--json"],
                       timeout=3.0).get("args_schema")
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(properties, dict) or "area" not in properties:
        return ""
    request = {
        "format": fmt, "trim": True, "unwrap": unwrap,
        "area": {"from": {"tag": "active", "x": 0, "y": 0}},
    }
    content = _run_json([*cli, "block", "call", *target, "format", json.dumps(request)],
                        timeout=8.0).get("content")
    return content if isinstance(content, str) else ""


def _agy_free_text_composer_open(screen: str, status_msg: str = "") -> bool:
    """True when agy emits blocked for artifact/plan feedback while leaving its `>` composer open.

    Antigravity CLI has no desktop Proceed button, so RequestFeedback artifacts report OSC 7501
    `blocked` (`Approve plan`) while expecting a normal free-text reply at the `>` prompt.
    """
    lines = [line.rstrip() for line in (screen or "").splitlines() if line.strip()]
    if len(lines) < 4:
        return False
    tail = lines[-16:]
    rules = [i for i, line in enumerate(tail) if _AGY_RULE_RE.match(line)]
    if len(rules) < 2:
        return False
    bot_rule = rules[-1]
    top_rule = rules[-2]
    box = tail[top_rule + 1:bot_rule]
    footer = tail[bot_rule + 1:]
    if not box or not footer or len(footer) > 6:
        return False
    footer_raw = "\n".join(footer)
    footer_norm = " ".join(footer_raw.split()).lower()
    has_agy_footer = (
        ("in:" in footer_norm and "out:" in footer_norm)
        or bool(_AGY_VERSION_BAR_RE.search(footer_raw))
        or ("current" in footer_norm and "weekly" in footer_norm and ("│" in footer_raw or "|" in footer_raw))
    )
    if not has_agy_footer or not _AGY_PROMPT_LINE_RE.match(box[0]):
        return False
    above = tail[max(0, top_rule - 3):top_rule]
    artifact_banner = any(_AGY_ARTIFACT_BANNER_RE.search(line) for line in above)
    plan_msg = (status_msg or "").strip().lower() == "approve plan"
    if not (plan_msg or artifact_banner):
        return False
    guard_lines = [*box, *footer] if artifact_banner else [*(above[-1:] if above else []), *box, *footer]
    guard_norm = " ".join("\n".join(guard_lines).split()).lower()
    if any(hint in guard_norm for hint in _AGY_MODAL_HINTS):
        return False
    box_text = "\n".join(box)
    if _AGY_CHECKBOX_RE.search(box_text):
        return False
    box_numbers = [int(m.group(1)) for line in box if (m := _AGY_NUMBERED_ITEM_RE.match(line))]
    if len(box_numbers) >= 2 and box_numbers[:2] == [1, 2]:
        return False
    return True


def _classify_rex_block(info: dict) -> dict:
    proc_data = info.get("process") if isinstance(info.get("process"), dict) else {}
    fg = proc_data.get("foreground") if isinstance(proc_data.get("foreground"), dict) else {}
    ancestors = proc_data.get("ancestors") if isinstance(proc_data.get("ancestors"), list) else []
    cwd = (fg.get("cwd") or "").strip()
    status_rec = _rex_pick_status(info.get("status_records") or [], _rex_live_pids(fg, ancestors))
    status_kind = ((status_rec.get("kind") or "").strip().lower()) if status_rec else ""
    status_state = _map_osc7501_status(status_rec.get("state"), status_kind) if status_rec else "idle"
    status_app = (
        (status_rec.get("effective_app") or status_rec.get("app") or "")
        if status_rec else ""
    )
    app_hint = "" if _is_shell_hint(status_app) else status_app
    status_msg = (
        (status_rec.get("msg") or status_rec.get("title") or "")
        if status_rec else ""
    )
    fg_name = (fg.get("name") or "").strip()
    fg_argv = [x for x in (fg.get("script"), fg.get("argv0"), fg.get("invoked_path"), fg.get("path")) if x]
    # Also check ancestors in case foreground is a short-lived tool spawned by an agent.
    for anc in ancestors:
        if isinstance(anc, dict) and anc.get("name"):
            fg_argv.append(str(anc["name"]))
    term_title = info.get("title") or ""
    agent_kind = _detect_agent_kind(app_hint, fg_name, fg_argv, term_title)
    if not agent_kind and status_rec and not _is_shell_hint(status_app) and not _is_shell_hint(fg_name):
        agent_kind = (fg_name or "agent").strip().lower()
    return {
        "fg": fg, "ancestors": ancestors, "cwd": cwd, "status_rec": status_rec,
        "status_state": status_state, "status_kind": status_kind, "status_msg": status_msg,
        "term_title": term_title, "fg_name": fg_name, "agent_kind": agent_kind,
    }


def _rex_collect_via_unix_ws(rex_bin: str) -> tuple[list[tuple[int, dict, dict]], list[tuple[str, str]], dict[str, dict], str, set[str], set[str]] | None:
    """Fast-path Rex poll over a persistent local Unix WebSocket (`rex.control.v1`)."""
    if not _env_enabled("OMNI_REX_UNIX_WS", True) or not os.path.isfile(rex_bin):
        return None
    identity = _rex_whoami_cached(rex_bin)
    sock_path = _rex_unix_socket_path(identity)
    if not sock_path:
        return None
    local_host = str(identity.get("host_id") or "")
    try:
        def _collect(rpc):
            listed = rpc.call("session.list")
            if listed is None:
                return None
            sessions = listed.get("sessions") or []
            if not isinstance(sessions, list):
                return None
            live_sids = {
                str(s.get("session_id") or "").strip()
                for s in sessions
                if isinstance(s, dict) and str(s.get("session_id") or "").strip()
            }
            if hasattr(rpc, "prune_attached"):
                rpc.prune_attached(live_sids)
            inspected: list[tuple[int, dict, dict]] = []
            block_tasks: list[tuple[str, str]] = []
            for s_idx, sess in enumerate(sessions, start=1):
                sid = str(sess.get("session_id") or "").strip()
                if not sid:
                    continue
                sdata = _rex_rpc_session_view(rpc, sid)
                if not isinstance(sdata, dict):
                    continue
                inspected.append((s_idx, sess, sdata))
                for win in sdata.get("windows") or []:
                    for layer in win.get("layers") or []:
                        for blk in layer.get("blocks") or []:
                            if blk.get("creator_name") == "com.superlogical.terminal" and blk.get("block_id"):
                                block_tasks.append((sid, str(blk["block_id"])))
            block_info: dict[str, dict] = {}
            for sid, bid in block_tasks:
                block_info[bid] = {
                    "process": rpc.block_call(sid, bid, "process"),
                    "status_records": rpc.block_call(sid, bid, "program_status").get("records") or [],
                    "resume_records": rpc.block_call(sid, bid, "program_resume_records").get("records"),
                    "title": str(rpc.block_call(sid, bid, "title").get("title") or "").strip(),
                }
            demoted_agy: set[str] = set()
            fallback_working_claude: set[str] = set()
            now = time.monotonic()
            for sid, bid in block_tasks:
                parsed = _classify_rex_block(block_info[bid])
                if parsed["agent_kind"] == "agy" and parsed["status_state"] == "blocked":
                    screen = rpc.format_screen(sid, bid, "text", unwrap=True, active_only=True)
                    if _agy_free_text_composer_open(screen, parsed.get("status_msg", "")):
                        demoted_agy.add(bid)
                elif parsed["agent_kind"] == "claude" and not parsed["status_rec"]:
                    cached = _rex_claude_screen_cache.get(bid)
                    if cached and now < cached[0]:
                        is_working = cached[1]
                    else:
                        use_area = rpc.format_supports_area()
                        screen = rpc.format_screen(sid, bid, "text", unwrap=False, active_only=use_area)
                        is_working = _claude_screen_is_working(screen)
                        _rex_claude_screen_cache[bid] = (now + _REX_CLAUDE_SCREEN_TTL, is_working)
                    if is_working:
                        fallback_working_claude.add(bid)
            return inspected, block_tasks, block_info, local_host, demoted_agy, fallback_working_claude
        return _rex_rpc_pool.run(sock_path, _collect, timeout=4.0)
    except Exception:
        _rex_invalidate_whoami(rex_bin)
        return None


def poll_rex() -> tuple[list[dict], list[dict], list[dict], list[dict]]:
    """Poll running Rex server. Never auto-starts a stopped Rex server."""
    rex_bin = find_rex_bin()
    if not rex_bin or not _env_enabled("OMNI_ENABLE_REX", True):
        return [], [], [], []

    ws_data = _rex_collect_via_unix_ws(rex_bin)
    used_ws = ws_data is not None
    if ws_data is not None:
        inspected, block_tasks, block_info, local_host, demoted_agy, fallback_working_claude = ws_data
        if not inspected:
            return [], [], [], []
    else:
        proc = _run_cmd([rex_bin, "--autostart=false", "ls", "--json"], timeout=4.0)
        if not proc or proc.returncode != 0:
            return [], [], [], []
        try:
            sessions = json.loads(proc.stdout).get("sessions") or []
        except (json.JSONDecodeError, AttributeError):
            return [], [], [], []
        if not isinstance(sessions, list) or not sessions:
            return [], [], [], []

        inspected = []
        block_tasks = []
        for s_idx, sess in enumerate(sessions, start=1):
            sid = str(sess.get("session_id") or "").strip()
            if not sid:
                continue
            iproc = _run_cmd([rex_bin, "--autostart=false", "session", "inspect", sid, "--json"], timeout=4.0)
            if not iproc or iproc.returncode != 0:
                continue
            try:
                sdata = json.loads(iproc.stdout)
            except json.JSONDecodeError:
                continue
            inspected.append((s_idx, sess, sdata))
            for win in sdata.get("windows") or []:
                for layer in win.get("layers") or []:
                    for blk in layer.get("blocks") or []:
                        if blk.get("creator_name") == "com.superlogical.terminal" and blk.get("block_id"):
                            block_tasks.append((sid, str(blk["block_id"])))

        block_info = {}
        if block_tasks:
            with ThreadPoolExecutor(max_workers=min(6, len(block_tasks))) as pool:
                futures = {
                    pool.submit(_rex_block_details, rex_bin, sid, bid): bid
                    for sid, bid in block_tasks
                }
                for fut, bid in futures.items():
                    try:
                        block_info[bid] = fut.result(timeout=5.0)
                    except Exception:
                        block_info[bid] = {"process": {}, "status_records": [], "title": ""}
        local_host = _rex_local_host(rex_bin) if block_tasks else ""
        demoted_agy = set()
        fallback_working_claude = set()

    agents: list[dict] = []
    shells: list[dict] = []
    workspaces: list[dict] = []
    tabs: list[dict] = []
    new_pane_meta: dict[str, dict] = {}
    new_space_meta: dict[str, dict] = {}
    new_tab_meta: dict[str, dict] = {}

    global_order = 0
    rex_classified: dict[str, dict] = {bid: _classify_rex_block(info) for bid, info in block_info.items()}
    if used_ws:
        for bid in demoted_agy:
            if bid in rex_classified:
                rex_classified[bid]["status_state"] = "done"
        live_bids = set(block_info)
        for bid in list(_rex_claude_screen_cache):
            if bid not in live_bids:
                _rex_claude_screen_cache.pop(bid, None)
        for bid in list(_rex_fallback_working):
            if bid not in live_bids:
                _rex_fallback_working.discard(bid)
        for bid, parsed in rex_classified.items():
            if parsed["status_rec"]:
                _rex_fallback_working.discard(bid)
            elif bid in fallback_working_claude:
                parsed["status_state"] = "working"
                parsed["fallback_status"] = True
                _rex_fallback_working.add(bid)
            elif bid in _rex_fallback_working:
                parsed["status_state"] = "done"
                parsed["fallback_status"] = True
                _rex_fallback_working.discard(bid)
    else:
        blocked_agy = [
            (sid, bid) for sid, bid in block_tasks
            if (rex_classified.get(bid) or {}).get("agent_kind") == "agy"
            and (rex_classified.get(bid) or {}).get("status_state") == "blocked"
        ]
        if blocked_agy:
            def _check_agy_composer(sid: str, bid: str) -> bool:
                screen = _rex_format_visible(rex_bin, sid, bid, "text", unwrap=True)
                return _agy_free_text_composer_open(screen, rex_classified[bid].get("status_msg", ""))

            if len(blocked_agy) == 1:
                sid, bid = blocked_agy[0]
                if _check_agy_composer(sid, bid):
                    rex_classified[bid]["status_state"] = "done"
            else:
                with ThreadPoolExecutor(max_workers=min(6, len(blocked_agy))) as pool:
                    futs = {pool.submit(_check_agy_composer, sid, bid): bid for sid, bid in blocked_agy}
                    for fut, bid in futs.items():
                        try:
                            if fut.result(timeout=5.0):
                                rex_classified[bid]["status_state"] = "done"
                        except Exception:
                            pass

    local_agent_cwds: dict[tuple[str, str], int] = {}
    batch_pids: list[int] = []
    local_blocks: list[tuple[str, str, dict]] = []
    if local_host:
        for _, sess, sdata in inspected:
            sid = str(sess.get("session_id") or "").strip()
            for win in sdata.get("windows") or []:
                for layer in win.get("layers") or []:
                    for blk in layer.get("blocks") or []:
                        if (blk.get("creator_name") != "com.superlogical.terminal"
                                or blk.get("host_id") != local_host):
                            continue
                        bid = str(blk.get("block_id") or "").strip()
                        if not bid:
                            continue
                        parsed = rex_classified.get(bid) or _classify_rex_block({})
                        local_blocks.append((sid, bid, parsed))
                        agent_kind = parsed["agent_kind"]
                        cwd = parsed["cwd"]
                        if agent_kind in ("codex", "opencode") and os.path.isabs(cwd):
                            key = (agent_kind, os.path.realpath(cwd))
                            local_agent_cwds[key] = local_agent_cwds.get(key, 0) + 1
                        fg_pid = parsed["fg"].get("pid")
                        if type(fg_pid) is int and fg_pid > 0:
                            batch_pids.append(fg_pid)
                        for anc in parsed["ancestors"]:
                            if isinstance(anc, dict):
                                anc_pid = anc.get("pid")
                                if type(anc_pid) is int and anc_pid > 0:
                                    batch_pids.append(anc_pid)

    with _lock:
        prev_pane_meta = dict(_pane_meta)
    live_rex_keys: set[tuple[str, str, str]] = set()
    with _batch_chat_processes(batch_pids):
        prefetch_pids: list[int] = []
        has_local_codex = False
        for sid, bid, parsed in local_blocks:
            live_rex_keys.add(("rex", sid, bid))
            agent_kind = parsed["agent_kind"]
            if agent_kind not in _LIVE_PROBE_AGENTS or agent_kind == "opencode":
                continue
            fg = parsed["fg"]
            ancestors = parsed["ancestors"]
            cwd = parsed["cwd"]
            same_cwd = (local_agent_cwds.get((agent_kind, os.path.realpath(cwd)), 1)
                        if os.path.isabs(cwd) and agent_kind in ("codex", "opencode") else 1)
            owner, owner_agent = _live_agent_owner(fg, ancestors, agent_kind)
            if not owner or not owner_agent:
                continue
            pane_cwd = cwd or (fg.get("cwd") if isinstance(fg, dict) else "") or ""
            lookup_title = (
                _codex_candidate_title(parsed["term_title"], parsed["status_msg"])
                if agent_kind == "codex" else parsed["term_title"]
            )
            hit, _, _ = _cached_live_binding_lookup(
                "rex", sid, bid, owner, owner_agent, pane_cwd, lookup_title, same_cwd,
            )
            if hit:
                continue
            if agent_kind == "codex":
                has_local_codex = True
            fg_pid = fg.get("pid")
            if type(fg_pid) is int and fg_pid > 0:
                prefetch_pids.append(fg_pid)
            for anc in ancestors:
                if isinstance(anc, dict):
                    anc_pid = anc.get("pid")
                    if type(anc_pid) is int and anc_pid > 0:
                        prefetch_pids.append(anc_pid)
        if has_local_codex:
            daemon_pid = _codex_daemon_pid()
            if daemon_pid is not None:
                prefetch_pids.append(daemon_pid)
        open_files_map = _open_files_by_pid(prefetch_pids) if prefetch_pids else None

        for s_idx, sess, sdata in inspected:
            sid = str(sess.get("session_id") or "").strip()
            ws_id = f"rex:{sid}"
            ws_label = (sdata.get("label") or sess.get("label") or f"Rex {s_idx}").strip()
            active_win = str(sdata.get("active_window_id") or "")
            win_list = sdata.get("windows") or []
            ws_pane_count = 0

            launch_dirs: dict[str, str] = {}
            new_space_meta[ws_id] = {
                "backend": "rex", "raw_id": sid, "active_tab": f"rex:{active_win}", "launch_dirs": launch_dirs,
            }

            for w_idx, win in enumerate(win_list, start=1):
                wid = str(win.get("window_id") or "").strip()
                if not wid:
                    continue
                tab_id = f"rex:{wid}"
                raw_wlabel = (win.get("label") or "").strip()
                tab_label = str(w_idx) if raw_wlabel.startswith("Window ") else (raw_wlabel or str(w_idx))
                focused_bid = str(win.get("focused_block_id") or "")
                win_focused = wid == active_win
                tab_pane_count = 0

                new_tab_meta[tab_id] = {"backend": "rex", "raw_id": wid, "session_id": sid}

                for layer in win.get("layers") or []:
                    for blk in layer.get("blocks") or []:
                        if blk.get("creator_name") != "com.superlogical.terminal":
                            continue
                        bid = str(blk.get("block_id") or "").strip()
                        if not bid:
                            continue
                        pane_id = f"rex:{bid}"
                        tab_pane_count += 1
                        ws_pane_count += 1
                        is_focused = win_focused and (bid == focused_bid)

                        info = block_info.get(bid, {})
                        parsed = rex_classified.get(bid) or _classify_rex_block(info)
                        fg = parsed["fg"]
                        ancestors = parsed["ancestors"]
                        cwd = parsed["cwd"]
                        if bid == focused_bid and local_host and blk.get("host_id") == local_host and os.path.isabs(cwd):
                            launch_dirs[tab_id] = cwd
                        project = os.path.basename(cwd.rstrip("/")) if cwd else ws_label
                        status_rec = parsed["status_rec"]
                        status_state = parsed["status_state"]
                        status_kind = parsed.get("status_kind", "")
                        has_effective_status = bool(status_rec or parsed.get("fallback_status"))
                        status_msg = parsed["status_msg"]
                        fg_name = parsed["fg_name"]
                        term_title = parsed["term_title"]
                        agent_kind = parsed["agent_kind"]

                        raw_label = (blk.get("label") or "").strip()
                        short_id = bid.split("-")[-1][:6]
                        display_label = "" if raw_label.lower() == "shell" else raw_label

                        resume_records = info.get("resume_records")
                        is_local = bool(local_host and blk.get("host_id") == local_host)
                        session_ref = chat_target = None
                        live_owner = None
                        binding = "rex-resume"
                        reason = "chat-other-host"
                        same_cwd_count = 1
                        if is_local:
                            if os.path.isabs(cwd) and agent_kind in ("codex", "opencode"):
                                same_cwd_count = local_agent_cwds.get((agent_kind, os.path.realpath(cwd)), 1)
                            session_ref, chat_target, reported = _agent_hook_binding(
                                "rex", bid, fg, _agent_hook_record("rex", bid), sid,
                            )
                            if reported:
                                agent_kind, binding, reason = reported, "agent-hook", "agent-hook-needed"
                            else:
                                opted_in = False
                                if agent_kind in ("", "omp"):
                                    session_ref, chat_target, opted_in = _rex_omp_binding(sid, bid, fg)
                                if opted_in:
                                    agent_kind, binding, reason = "omp", "omp-bridge", "rex-omp-waiting"
                                else:
                                    session_ref, chat_target = _rex_chat_binding(
                                        agent_kind, sid, bid, [fg, *ancestors],
                                        resume_records if isinstance(resume_records, list) else [],
                                    )
                                    effective_title = (
                                        _codex_candidate_title(term_title, status_msg)
                                        if agent_kind == "codex" else term_title
                                    )
                                    if not session_ref:
                                        session_ref, chat_target = _live_proc_chat_binding(
                                            "rex", bid, fg, agent_kind, scope=sid, ancestors=ancestors,
                                            cwd=cwd, title=effective_title, same_cwd_count=same_cwd_count,
                                            open_files_map=open_files_map, use_cache=True,
                                        )
                                        if session_ref:
                                            agent_kind = session_ref["agent"]
                                            binding = "live-proc"
                                            owner, _ = _live_agent_owner(fg, ancestors, agent_kind)
                                            if owner:
                                                live_owner = dict(owner)
                                        elif agent_kind == "codex":
                                            prev = prev_pane_meta.get(pane_id)
                                            if (prev and prev.get("chat_binding") == "live-proc"
                                                    and prev.get("host_id") == local_host
                                                    and (prev.get("session_ref") or {}).get("agent") == "codex"
                                                    and prev.get("chat_target")
                                                    and isinstance(prev.get("live_owner"), dict)):
                                                owner, owner_agent = _live_agent_owner(fg, ancestors, "codex")
                                                if owner_agent == "codex" and owner == prev["live_owner"]:
                                                    session_ref = dict(prev["session_ref"])
                                                    chat_target = prev["chat_target"]
                                                    binding = "live-proc"
                                                    live_owner = dict(owner)
                                    reason = (
                                        "multi-pane-ambiguous"
                                        if agent_kind in ("codex", "opencode") and same_cwd_count > 1 else
                                        "agent-hook-needed" if agent_kind in _HOOK_AGENTS else
                                        _rex_chat_reason(resume_records)
                                    )

                        new_pane_meta[pane_id] = {
                            "backend": "rex",
                            "raw_id": bid,
                            "session_id": sid,
                            "pane_kind": "agent" if agent_kind else "shell",
                            "status": status_state,
                            "status_kind": status_kind,
                            "window_id": wid,
                            "cwd": cwd,
                            "same_cwd_count": same_cwd_count,
                            "title": _codex_candidate_title(term_title, status_msg) if agent_kind == "codex" else term_title,
                            "session_ref": session_ref,
                            "chat_target": chat_target,
                            "chat_binding": binding,
                            "live_owner": live_owner,
                            "host_id": local_host if is_local else None,
                            "process": {
                                "name": fg_name[:64],
                                "cmdline": (fg.get("script") or fg.get("argv0") or fg_name)[:200],
                            } if fg_name else {},
                        }

                        if agent_kind:
                            agents.append({
                                "pane_id": pane_id,
                                "agent": agent_kind,
                                "label": display_label or f"{agent_kind}-{short_id}",
                                "workspace_label": ws_label,
                                "status": status_state if has_effective_status else "idle",
                                **({"blocked_kind": status_kind} if status_kind else {}),
                                "cwd": cwd,
                                "project": project,
                                "host": "local",
                                "remote": None,
                                "workspace_id": ws_id,
                                "tab_id": tab_id,
                                "title": status_msg or term_title,
                                "focused": is_focused,
                                "scrollback": 1000,
                                "viewport_rows": 0,
                                "order": global_order,
                                "has_session": session_ref is not None,
                                **({"chat_target": chat_target} if chat_target else {"chat_unavailable": reason}),
                                "source": "rex",
                                "source_label": "Rex",
                            })
                        else:
                            shells.append({
                                "pane_id": pane_id,
                                "label": display_label or fg_name or f"shell-{short_id}",
                                "workspace_label": ws_label,
                                "cwd": cwd,
                                "project": project,
                                "host": "local",
                                "remote": None,
                                "workspace_id": ws_id,
                                "tab_id": tab_id,
                                "focused": is_focused,
                                "scrollback": 1000,
                                "viewport_rows": 0,
                                "order": global_order,
                                "source": "rex",
                                "source_label": "Rex",
                            })
                        global_order += 1

                tabs.append({
                    "tab_id": tab_id,
                    "workspace_id": ws_id,
                    "label": tab_label,
                    "number": w_idx,
                    "focused": win_focused,
                    "pane_count": tab_pane_count,
                    "host": "local",
                    "remote": None,
                    "source": "rex",
                    "launch_programs": _launch_programs(launch_dirs.get(tab_id, "")),
                    "pane_rects": _rex_tiled_rects(win),
                })

            workspaces.append({
                "workspace_id": ws_id,
                "label": ws_label,
                "number": s_idx,
                "focused": False,  # Sessions have no single desktop client focus.
                "tab_count": len(win_list),
                "pane_count": ws_pane_count,
                "active_tab_id": f"rex:{active_win}" if active_win else "",
                "repo": ws_label,
                "host": "local",
                "remote": None,
                "source": "rex",
                "launch_programs": _launch_programs(launch_dirs.get(f"rex:{active_win}", "")),
            })

    _prune_live_binding_cache("rex", live_rex_keys)

    with _lock:
        for k in [k for k, v in _pane_meta.items() if v.get("backend") == "rex"]:
            _pane_meta.pop(k, None)
        _pane_meta.update(new_pane_meta)
        for k in [k for k in _pane_alt_screen if k.startswith("rex:") and k not in new_pane_meta]:
            _pane_alt_screen.pop(k, None)
        for k in [k for k, v in _space_meta.items() if v.get("backend") == "rex"]:
            _space_meta.pop(k, None)
        _space_meta.update(new_space_meta)
        for k in [k for k, v in _tab_meta.items() if v.get("backend") == "rex"]:
            _tab_meta.pop(k, None)
        _tab_meta.update(new_tab_meta)

    return agents, shells, workspaces, tabs


def poll_all_extra() -> tuple[list[dict], list[dict], list[dict], list[dict]]:
    """Poll herdr-core (hc) and Rex in parallel. Returns (agents, shells, workspaces, tabs)."""
    agents: list[dict] = []
    shells: list[dict] = []
    workspaces: list[dict] = []
    tabs: list[dict] = []

    runners = []
    if hc_enabled():
        runners.append(poll_hc)
    if rex_enabled():
        runners.append(poll_rex)
    if not runners:
        return agents, shells, workspaces, tabs

    if len(runners) == 1:
        a, s, w, t = runners[0]()
        return a, s, w, t

    with ThreadPoolExecutor(max_workers=len(runners)) as pool:
        futs = [pool.submit(fn) for fn in runners]
        for fut in futs:
            try:
                a, s, w, t = fut.result(timeout=8.0)
            except Exception:
                continue
            agents.extend(a)
            shells.extend(s)
            workspaces.extend(w)
            tabs.extend(t)
    return agents, shells, workspaces, tabs


# ---------------------------------------------------------------------------
# Key normalization & command dispatch for extra backends
# ---------------------------------------------------------------------------

_REX_KEY_MAP = {
    "escape": "esc",
    "esc": "esc",
    "enter": "enter",
    "return": "enter",
    "tab": "tab",
    "space": "space",
    "backspace": "backspace",
    "bs": "backspace",
    "delete": "delete",
    "del": "delete",
    "up": "up",
    "down": "down",
    "left": "left",
    "right": "right",
    "pageup": "pageup",
    "pagedown": "pagedown",
    "home": "home",
    "end": "end",
    "c-c": "ctrl+c",
}

_HC_KEY_MAP = {
    **_REX_KEY_MAP,
    "pageup": "pgup",
    "pagedown": "pgdn",
}


def _rex_key_is_text(key: str) -> bool:
    return len(key) == 1 and not key.isalnum() and key != " "


def normalize_key(key: str, backend: str) -> str:
    """Translate relay key grammar (`Escape`, `C-c`, `shift+Tab`, `PageUp`) to hc/rex syntax."""
    table = _HC_KEY_MAP if backend == "hc" else _REX_KEY_MAP
    low = key.strip().lower()
    if low in table:
        return table[low]
    if "+" in key:
        *mods, base = key.split("+")
        mapped_mods = [m.strip().lower() for m in mods]
        mapped_base = table.get(base.strip().lower(), base.strip().lower() if len(base.strip()) > 1 else base.strip())
        return "+".join([*mapped_mods, mapped_base])
    return key


# Core 0.1.x sends a Ghostty first paint before live bytes. Only decode its
# row/SGR snapshot, not an arbitrary VT stream; unsupported paints stay plain.
_CORE_FRAME = struct.Struct("<IBI")
_CORE_PAINT_LIMIT = 256 * 1024
_CORE_END = re.compile(rb"\x1b\[\?9001[hl]")
_CORE_CURSOR = re.compile(rb"\x1b\[(?:[0-9]+;[0-9]+)?H")
_CORE_OSC = re.compile(rb"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_CORE_SGR = re.compile(rb"\x1b\[[0-9:;]*m")
_CORE_CONTROL = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")


def _core_paint_rows(paint: bytes) -> str | None:
    end = _CORE_END.search(paint)
    if not end or not paint.startswith(b"\x18\x1b[!p"):
        return None
    _, clear, screen = paint[:end.start()].partition(b"\x1b[H\x1b[2J")
    if not clear:
        return None
    # Alternate-screen paints include the hidden primary buffer first.
    _, alt, active = screen.rpartition(b"\x1b[?1049h\x1b[!p")
    screen = active if alt else screen
    # Ghostty emits mode and tab-stop setup before Home, then formatted rows,
    # then the restored cursor and terminal metadata.
    _, home, rows = screen.partition(b"\x1b[H")
    cursor = _CORE_CURSOR.search(rows) if home else None
    if not cursor or _CORE_CONTROL.sub(b"", rows[cursor.end():]):
        return None
    rows = _CORE_OSC.sub(b"", rows[:cursor.start()]).replace(b"\r\n", b"\n")
    if re.search(rb"[\x00-\x09\x0b-\x1f\x7f]", _CORE_SGR.sub(b"", rows)):
        return None
    return rows.decode("utf-8").removesuffix("\n")


def _hc_observer_screen(hc_bin: str, raw_id: str) -> str | None:
    """One bounded, read-only Core snapshot. No keyboard, focus, or resize frames."""
    if os.name != "posix" or not _HC_ID_RE.fullmatch(raw_id):
        return None

    def request(id_: int, method: str, params: dict) -> bytes:
        return json.dumps({"jsonrpc": "2.0", "id": id_, "method": method, "params": params}).encode()

    try:
        with subprocess.Popen([hc_bin, "connect"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, bufsize=0) as proc, selectors.DefaultSelector() as sel:
            sel.register(proc.stdout, selectors.EVENT_READ)
            deadline = time.monotonic() + 1.5

            def read(size: int) -> bytes:
                data = bytearray()
                while len(data) < size:
                    left = deadline - time.monotonic()
                    if left <= 0 or not sel.select(left):
                        raise TimeoutError
                    part = os.read(proc.stdout.fileno(), size - len(data))
                    if not part:
                        raise EOFError
                    data.extend(part)
                return bytes(data)

            def frame(limit: int):
                channel, kind, size = _CORE_FRAME.unpack(read(_CORE_FRAME.size))
                if size > limit:
                    raise ValueError("oversized Core observation")
                return channel, kind, read(size)

            try:
                proc.stdin.write(request(1, "hello", {"framed": True}) + b"\n")
                hello = bytearray()
                while len(hello) < 8192:
                    ch = read(1)
                    if ch == b"\n":
                        break
                    hello.extend(ch)
                if "result" not in json.loads(hello):
                    return None
                attach = request(2, "terminal.attach", {"terminal": raw_id, "observe": True,
                                                        "history": 0, "cols": 80, "rows": 24})
                proc.stdin.write(_CORE_FRAME.pack(0, 0, len(attach)) + attach)
                ch, kind, payload = frame(64 * 1024)
                if ch != 0 or kind != 0:
                    return None
                response = json.loads(payload)
                result = response.get("result") or {}
                channel = result.get("channel")
                if (response.get("id") != 2 or type(channel) is not int or channel <= 0
                        or (result.get("terminal") or {}).get("address") != raw_id):
                    return None
                paint = bytearray()
                for _ in range(32):
                    ch, kind, payload = frame(_CORE_PAINT_LIMIT - len(paint))
                    if ch != channel or kind != 0 or not payload:
                        return None
                    paint.extend(payload)
                    if _CORE_END.search(paint):
                        return _core_paint_rows(bytes(paint))
                return None
            finally:
                # Close the short-lived local hc proxy; Core drops the observe stream.
                if proc.poll() is None:
                    proc.kill()
    except (OSError, EOFError, ValueError, AttributeError, TypeError):
        return None


def read_pane_output(pane_id: str, lines: int = 200, read_format: str = "text",
                     *, source: str = "recent-unwrapped") -> str:
    """Read terminal output from hc or rex, tailed to `lines`."""
    meta = get_pane_meta(pane_id)
    if not meta:
        return ""
    backend = meta["backend"]
    raw_id = meta["raw_id"]

    if backend == "hc":
        hc_bin = find_hc_bin()
        if not hc_bin:
            return ""
        live_screen = meta.get("pane_kind") == "agent" or source in ("visible", "detection")
        if live_screen and read_format == "ansi":
            screen = _hc_observer_screen(hc_bin, raw_id)
            if screen is not None:
                return screen
        # Text history can make Core scroll a full-screen program to stitch
        # together output. A live view or prompt probe must never request that.
        extra = 0 if live_screen else max(0, min(int(lines), 1000))
        proc = _run_cmd([hc_bin, "read", "--lines", str(extra), raw_id], timeout=8.0)
        if not proc or proc.returncode != 0:
            return ""
        out_lines = proc.stdout.splitlines()
        return "\n".join(out_lines[-max(1, int(lines)):])

    if backend == "rex":
        rex_bin = find_rex_bin()
        if not rex_bin:
            return ""
        fmt = "vt" if read_format == "ansi" else "text"
        cli = [rex_bin, "--autostart=false"]
        target = ["-b", raw_id]
        if meta.get("session_id"):
            target[:0] = ["-s", meta["session_id"]]
        if source in ("visible", "detection"):
            content = _rex_format_visible(
                rex_bin, meta.get("session_id"), raw_id, fmt, unwrap=source == "detection",
            )
            if not content:
                return ""
        else:
            content = ""
            sock_path = _rex_cached_unix_socket(rex_bin)
            if sock_path and meta.get("session_id"):
                sid = meta["session_id"]
                try:
                    def _cap(rpc):
                        if not _rex_rpc_ensure_attached(rpc, sid):
                            return "", None
                        text = rpc.format_screen(
                            sid, raw_id, fmt,
                            unwrap=source == "recent-unwrapped", active_only=False,
                        )
                        modes = rpc.block_call(sid, raw_id, "modes")
                        screen = modes.get("screen") if isinstance(modes, dict) else None
                        alt = (screen == "alternate") if isinstance(screen, str) else None
                        return text, alt
                    content, alt = _rex_rpc_pool.run(sock_path, _cap, timeout=6.0)
                    if alt is not None:
                        with _lock:
                            _pane_alt_screen[pane_id] = alt
                except Exception:
                    _rex_invalidate_whoami(rex_bin)
            if not content:
                args = [*cli, "capture", *target, "--trim", f"--format={fmt}"]
                if source == "recent-unwrapped":
                    args.append("--unwrap")
                proc = _run_cmd(args, timeout=8.0)
                if not proc or proc.returncode != 0:
                    return ""
                content = proc.stdout
        out_lines = content.splitlines()
        return "\n".join(out_lines[-max(1, int(lines)):])

    return ""


def pane_is_alt_screen(pane_id: str) -> bool | None:
    with _lock:
        val = _pane_alt_screen.get(pane_id)
    return val if isinstance(val, bool) else None


def _rex_scroll_parts(
    direction: str,
    steps: int,
    modes_resp: dict | None,
    size_resp: dict | None,
    *,
    col_ratio: float = 0.5,
    row_ratio: float = 0.4,
) -> list[dict] | None:
    if not isinstance(modes_resp, dict) or modes_resp.get("screen") != "alternate":
        return None
    if direction == "bottom":
        return [{"key": "ctrl+end"}]
    if direction not in ("up", "down"):
        return None
    count = max(1, min(int(steps), 20))
    cols = size_resp.get("columns") if isinstance(size_resp, dict) else None
    rows = size_resp.get("rows") if isinstance(size_resp, dict) else None
    cols = cols if isinstance(cols, int) and cols > 0 else 80
    rows = rows if isinstance(rows, int) and rows > 0 else 24
    cr = max(0.0, min(1.0, float(col_ratio)))
    rr = max(0.0, min(1.0, float(row_ratio)))
    col = max(1, min(cols, int(round(cr * max(0, cols - 1))) + 1))
    row = max(1, min(rows, int(round(rr * max(0, rows - 1))) + 1))
    active = {
        m.get("number")
        for m in (modes_resp.get("modes") or [])
        if isinstance(m, dict) and m.get("set") is True and not m.get("ansi")
    }
    has_mouse = bool(active & {1000, 1002, 1003})
    if has_mouse and 1006 in active:
        btn = 64 if direction == "up" else 65
        return [{"text": f"\x1b[<{btn};{col};{row}M" * count}]
    if has_mouse:
        btn = 64 if direction == "up" else 65
        c = min(col, 223)
        r = min(row, 223)
        return [{"text": f"\x1b[M{chr(btn + 32)}{chr(c + 32)}{chr(r + 32)}" * count}]
    if 1007 in active:
        key = "up" if direction == "up" else "down"
        return [{"key": key} for _ in range(count)]
    return [{"key": "pageup" if direction == "up" else "pagedown"}]


def scroll_pane(
    pane_id: str,
    direction: str,
    steps: int = 3,
    *,
    col_ratio: float = 0.5,
    row_ratio: float = 0.4,
) -> dict:
    """Scroll an alternate-screen pane by live terminal mode. Never injects mouse bytes into primary screens."""
    meta = get_pane_meta(pane_id)
    if not meta or meta.get("backend") != "rex" or direction not in ("up", "down", "bottom"):
        return {"ok": False, "alt_screen": False}
    rex_bin = find_rex_bin()
    sid = meta.get("session_id")
    raw_id = meta.get("raw_id")
    if not rex_bin or not sid or not raw_id:
        return {"ok": False, "alt_screen": False}

    sock_path = _rex_cached_unix_socket(rex_bin)
    if sock_path:
        try:
            def _scroll_rpc(rpc):
                if not _rex_rpc_ensure_attached(rpc, sid):
                    return None
                modes = rpc.block_call(sid, raw_id, "modes")
                screen = modes.get("screen") if isinstance(modes, dict) else None
                if not isinstance(screen, str):
                    return {"ok": False, "alt_screen": False}
                if screen != "alternate":
                    return {"ok": False, "alt_screen": False}
                size = rpc.block_call(sid, raw_id, "size")
                parts = _rex_scroll_parts(
                    direction, steps, modes, size, col_ratio=col_ratio, row_ratio=row_ratio,
                )
                if not parts:
                    return {"ok": False, "alt_screen": True}
                ok = rpc.terminal_input(sid, raw_id, parts, timeout=6.0) is True
                return {"ok": ok, "alt_screen": True}

            res = _rex_rpc_pool.run(sock_path, _scroll_rpc, timeout=6.0)
            if isinstance(res, dict):
                with _lock:
                    _pane_alt_screen[pane_id] = bool(res.get("alt_screen"))
                return res
        except Exception:
            _rex_invalidate_whoami(rex_bin)

    modes = _rex_block_call(rex_bin, sid, raw_id, "modes")
    screen = modes.get("screen") if isinstance(modes, dict) else None
    alt = screen == "alternate"
    with _lock:
        if isinstance(screen, str):
            _pane_alt_screen[pane_id] = alt
    if not alt:
        return {"ok": False, "alt_screen": False}
    size = _rex_block_call(rex_bin, sid, raw_id, "size")
    parts = _rex_scroll_parts(direction, steps, modes, size, col_ratio=col_ratio, row_ratio=row_ratio)
    if not parts:
        return {"ok": False, "alt_screen": True}
    for part in parts:
        if "text" in part:
            proc = _run_cmd(
                [rex_bin, "--autostart=false", "block", "call", "-s", sid, "-b", raw_id,
                 "write", json.dumps({"data": part["text"]})],
                timeout=6.0,
            )
            if not proc or proc.returncode != 0:
                return {"ok": False, "alt_screen": True}
        elif "key" in part:
            proc = _run_cmd(
                [rex_bin, "--autostart=false", "send-key", "-s", sid, "-b", raw_id, part["key"]],
                timeout=6.0,
            )
            if not proc or proc.returncode != 0:
                return {"ok": False, "alt_screen": True}
    return {"ok": True, "alt_screen": True}


def get_pane_process(pane_id: str) -> dict:
    meta = get_pane_meta(pane_id)
    if not meta:
        return {}
    return dict(meta.get("process") or {})


class Delivery(Enum):
    DELIVERED = "delivered"
    BLOCKED = "blocked"
    UNAVAILABLE = "unavailable"
    UNCONFIRMED = "unconfirmed"


def _is_live_shell(process) -> bool:
    if not isinstance(process, dict):
        return False
    name = process.get("name") or process.get("argv0") or ""
    return isinstance(name, str) and os.path.basename(name).lower().lstrip("-").removesuffix(".exe") in _SHELL_NAMES


def send_text(pane_id: str, text: str, submit: bool = False, force: bool = False) -> bool:
    """Deliver text (and optional Enter) to an hc or rex pane."""
    return send_text_result(pane_id, text, submit, force) is Delivery.DELIVERED


def send_text_result(pane_id: str, text: str, submit: bool = False, force: bool = False,
                     *, pane_kind: str | None = None, chat_target: str | None = None,
                     require_shell: bool = False) -> Delivery:
    """Keep explicit refusals separate from uncertain terminal writes."""
    meta = get_pane_meta(pane_id)
    if not meta or (pane_kind is not None and (
        meta.get("pane_kind") != pane_kind or meta.get("chat_target") != chat_target
    )):
        return Delivery.UNAVAILABLE
    if require_shell and (pane_kind != "shell" or chat_target):
        return Delivery.UNAVAILABLE
    if pane_kind == "agent" and not force and meta.get("status") == "blocked":
        return Delivery.BLOCKED
    backend = meta["backend"]
    raw_id = meta["raw_id"]

    if backend == "hc":
        hc_bin = find_hc_bin()
        agent = (meta.get("session_ref") or {}).get("agent", "")
        if not hc_bin or (
            chat_target and _hc_chat_binding(
                hc_bin, raw_id, agent, same_cwd_count=meta.get("same_cwd_count", 1),
            )[1] != chat_target
        ):
            return Delivery.UNAVAILABLE
        if require_shell:
            terminal = _run_json([hc_bin, "get", raw_id, "--json"], timeout=3.0)
            if (terminal.get("address") != raw_id or terminal.get("state") != "live"
                    or not _is_live_shell(terminal.get("foreground"))):
                return Delivery.UNAVAILABLE
        # `hc send` always submits. Only a caller that already guarded an explicit response
        # may pass force; exit 9 is a refusal, not a reason to resend with fewer safeguards.
        args = [hc_bin, "send", *(["--force"] if force else []), raw_id, text]
        proc = _run_cmd(args, timeout=10.0)
        if proc and proc.returncode == 9:
            return Delivery.BLOCKED
        if not proc or proc.returncode != 0:
            return Delivery.UNCONFIRMED
        # Suppress the following Enter from legacy clients that expect paste without submit.
        if not submit:
            with _lock:
                _hc_last_send_at[pane_id] = time.monotonic()
        return Delivery.DELIVERED

    if backend == "rex":
        rex_bin = find_rex_bin()
        if not rex_bin:
            return Delivery.UNAVAILABLE
        if chat_target and not _rex_chat_is_current(rex_bin, meta, chat_target):
            return Delivery.UNAVAILABLE
        if require_shell and not _is_live_shell(
            _rex_block_call(rex_bin, meta["session_id"], raw_id, "process").get("foreground")
        ):
            return Delivery.UNAVAILABLE
        sid = meta.get("session_id")
        sock_path = _rex_cached_unix_socket(rex_bin) if sid else None
        if sock_path and sid:
            parts = [{"paste": text}, {"key": "enter"}] if submit else [{"text": text}]
            try:
                def _send_rpc(rpc):
                    if not _rex_rpc_ensure_attached(rpc, sid):
                        return None
                    return rpc.terminal_input(sid, raw_id, parts, timeout=6.0)
                rpc_ok = _rex_rpc_pool.run(sock_path, _send_rpc, timeout=6.0)
            except TimeoutError:
                return Delivery.UNCONFIRMED
            except Exception:
                _rex_invalidate_whoami(rex_bin)
                rpc_ok = None
            if rpc_ok is True:
                return Delivery.DELIVERED
        scope = ["-s", sid] if sid else []
        args = [rex_bin, "--autostart=false", "send", *scope, "-b", raw_id]
        if submit:
            # Bracketed paste keeps Codex from treating Enter as part of a pasted text burst.
            proc = _run_cmd([*args, "--submit", "--", text], timeout=8.0)
            if proc and proc.returncode == 0:
                return Delivery.DELIVERED
            if not proc or proc.returncode != 2 or "Error: unknown flag: --submit" not in proc.stderr.splitlines():
                return Delivery.UNCONFIRMED
        proc = _run_cmd([*args, "--", text], timeout=8.0)
        if not proc or proc.returncode != 0:
            return Delivery.UNCONFIRMED
        if submit:
            if chat_target and not _rex_chat_is_current(rex_bin, meta, chat_target):
                return Delivery.UNCONFIRMED  # Paste succeeded; Enter was not sent.
            if require_shell and not _is_live_shell(
                _rex_block_call(rex_bin, meta["session_id"], raw_id, "process").get("foreground")
            ):
                return Delivery.UNCONFIRMED
            proc = _run_cmd([rex_bin, "--autostart=false", "send-key", *scope, "-b", raw_id, "enter"], timeout=8.0)
            if not proc or proc.returncode != 0:
                return Delivery.UNCONFIRMED
        return Delivery.DELIVERED

    return Delivery.UNAVAILABLE


def send_keys(pane_id: str, keys: list[str]) -> bool:
    """Deliver a sequence of logical keys to an hc or rex pane."""
    return send_keys_result(pane_id, keys) is Delivery.DELIVERED


def send_keys_result(pane_id: str, keys: list[str], *, pane_kind: str | None = None,
                     chat_target: str | None = None) -> Delivery:
    meta = get_pane_meta(pane_id)
    if not meta or not keys or (pane_kind is not None and (
        meta.get("pane_kind") != pane_kind or meta.get("chat_target") != chat_target
    )):
        return Delivery.UNAVAILABLE
    backend = meta["backend"]
    raw_id = meta["raw_id"]

    if backend == "hc":
        hc_bin = find_hc_bin()
        agent = (meta.get("session_ref") or {}).get("agent", "")
        if not hc_bin or (
            chat_target and _hc_chat_binding(
                hc_bin, raw_id, agent, same_cwd_count=meta.get("same_cwd_count", 1),
            )[1] != chat_target
        ):
            return Delivery.UNAVAILABLE
        mapped = [normalize_key(k, "hc") for k in keys]
        if mapped == ["enter"]:
            with _lock:
                last_at = _hc_last_send_at.get(pane_id, 0.0)
            if time.monotonic() - last_at < 0.8:
                return Delivery.DELIVERED
        proc = _run_cmd([hc_bin, "keys", raw_id, *mapped], timeout=8.0)
        return Delivery.DELIVERED if proc and proc.returncode == 0 else Delivery.UNCONFIRMED

    if backend == "rex":
        rex_bin = find_rex_bin()
        if not rex_bin:
            return Delivery.UNAVAILABLE
        if chat_target and not _rex_chat_is_current(rex_bin, meta, chat_target):
            return Delivery.UNAVAILABLE
        sid = meta.get("session_id")
        sock_path = _rex_cached_unix_socket(rex_bin) if sid else None
        if sock_path and sid:
            parts = [
                {"text": k} if _rex_key_is_text(k) else {"key": normalize_key(k, "rex")}
                for k in keys
            ]
            try:
                def _send_keys_rpc(rpc):
                    if not _rex_rpc_ensure_attached(rpc, sid):
                        return None
                    return rpc.terminal_input(sid, raw_id, parts, timeout=6.0)
                rpc_ok = _rex_rpc_pool.run(sock_path, _send_keys_rpc, timeout=6.0)
            except TimeoutError:
                return Delivery.UNCONFIRMED
            except Exception:
                _rex_invalidate_whoami(rex_bin)
                rpc_ok = None
            if rpc_ok is True:
                return Delivery.DELIVERED
        scope = ["-s", sid] if sid else []
        runs: list[tuple[str, list[str]]] = []
        for k in keys:
            kind = "send" if _rex_key_is_text(k) else "send-key"
            token = k if kind == "send" else normalize_key(k, "rex")
            if runs and runs[-1][0] == kind:
                runs[-1][1].append(token)
            else:
                runs.append((kind, [token]))
        for kind, tokens in runs:
            argv = (
                [rex_bin, "--autostart=false", "send", *scope, "-b", raw_id, "--", "".join(tokens)]
                if kind == "send"
                else [rex_bin, "--autostart=false", "send-key", *scope, "-b", raw_id, *tokens]
            )
            proc = _run_cmd(argv, timeout=8.0)
            if not proc or proc.returncode != 0:
                return Delivery.UNCONFIRMED
        return Delivery.DELIVERED

    return Delivery.UNAVAILABLE


def focus_target(kind: str, ident: str) -> bool:
    """Focus a block/window in Rex or a terminal in Herdr Desktop."""
    backend = backend_of(ident)
    if backend == "hc":
        if kind != "pane":
            return False
        app = find_herdr_app_bin()
        meta = get_pane_meta(ident)
        if not app or not meta or meta.get("backend") != "hc":
            return False
        proc = _run_cmd([app, "do", "agent.focus", json.dumps({"terminal": meta["raw_id"]})], timeout=6.0)
        return bool(proc and proc.returncode == 0)
    if backend != "rex" or kind not in {"pane", "tab"}:
        return False
    rex_bin = find_rex_bin()
    if not rex_bin:
        return False
    meta = get_pane_meta(ident) if kind == "pane" else get_tab_meta(ident)
    if not meta:
        return False
    scope = ["-s", meta["session_id"]] if meta.get("session_id") else []
    proc = _run_cmd([rex_bin, "--autostart=false", "focus", *scope, meta["raw_id"]], timeout=6.0)
    return bool(proc and proc.returncode == 0)


def rename_pane(pane_id: str, label: str) -> bool:
    meta = get_pane_meta(pane_id)
    if not meta or not label:
        return False
    if meta["backend"] == "rex":
        rex_bin = find_rex_bin()
        if not rex_bin:
            return False
        scope = ["-s", meta["session_id"]] if meta.get("session_id") else []
        proc = _run_cmd([rex_bin, "--autostart=false", "block", "rename", *scope, meta["raw_id"], label], timeout=6.0)
        return bool(proc and proc.returncode == 0)
    if meta["backend"] == "hc":
        hc_bin = find_hc_bin()
        if not hc_bin:
            return False
        proc = _run_cmd([hc_bin, "label", meta["raw_id"], f"name={label}"], timeout=6.0)
        return bool(proc and proc.returncode == 0)
    return False


def create_tab(workspace_id: str, label: str = "", *, program: str = "shell", from_tab: str = "") -> dict:
    """Launch a local shell in a published native target and return only IDs from this creation receipt."""
    meta = get_space_meta(workspace_id)
    if not meta:
        return {"reason": "target-unavailable"}
    if program != "shell":
        return {"reason": "program-unavailable"}

    if meta["backend"] == "hc":
        app = find_herdr_app_bin()
        if not app or not _env_enabled("OMNI_ENABLE_HC"):
            return {"reason": "target-unavailable"}
        args = {"space": meta["raw_id"], "folder": meta["folder"], "focus": False}
        if label:
            args["name"] = label
        data = _run_json([app, "do", "tab.new", json.dumps(args)], timeout=36.0)
        tab, pane = data.get("tab"), data.get("terminal")
        if data.get("space") == meta["raw_id"] and isinstance(tab, str) and tab \
                and isinstance(pane, str) and _HC_ID_RE.fullmatch(pane):
            return {"tab_id": _hc_id("hc:tab:", tab), "pane_id": _hc_id("hc:", pane)}
        return {"reason": "unconfirmed"}

    rex = find_rex_bin()
    cwd = meta["launch_dirs"].get(from_tab or meta["active_tab"], "")
    if not rex or not _env_enabled("OMNI_ENABLE_REX") or not os.path.isabs(cwd):
        return {"reason": "target-unavailable"}
    args = [rex, "--autostart=false", "window", "new", "-s", meta["raw_id"],
            "--focus=false", "--cwd", cwd, "--json"]
    if label:
        args.append(label)
    data = _run_json(args, timeout=12.0)
    tab, blocks = data.get("window_id"), data.get("block_ids")
    pane = blocks[0] if isinstance(blocks, list) and len(blocks) == 1 else None
    if (isinstance(tab, str) and tab.startswith("window:") and _PUBLIC_ID_RE.fullmatch("rex:" + tab)
            and isinstance(pane, str) and pane.startswith("block:") and _PUBLIC_ID_RE.fullmatch("rex:" + pane)):
        return {"tab_id": f"rex:{tab}", "pane_id": f"rex:{pane}"}
    return {"reason": "unconfirmed"}


def rename_tab(tab_id: str, label: str) -> bool:
    meta = get_tab_meta(tab_id)
    if not meta or not label:
        return False
    if meta["backend"] == "hc":
        app = find_herdr_app_bin()
        if not app or not meta.get("app_tab"):
            return False
        proc = _run_cmd([app, "do", "tab.rename", json.dumps({"tab": meta["raw_id"], "name": label})], timeout=6.0)
        return bool(proc and proc.returncode == 0)
    if meta["backend"] != "rex":
        return False
    rex_bin = find_rex_bin()
    if not rex_bin:
        return False
    scope = ["-s", meta["session_id"]] if meta.get("session_id") else []
    proc = _run_cmd([rex_bin, "--autostart=false", "window", "rename", *scope, meta["raw_id"], label], timeout=6.0)
    return bool(proc and proc.returncode == 0)


def close_tab(tab_id: str) -> bool:
    meta = get_tab_meta(tab_id)
    if not meta:
        return False
    if meta["backend"] == "hc":
        app = find_herdr_app_bin()
        if not app or not meta.get("app_tab"):
            return False
        proc = _run_cmd([app, "do", "tab.close", json.dumps({"tab": meta["raw_id"]})], timeout=6.0)
        return bool(proc and proc.returncode == 0)
    if meta["backend"] != "rex":
        return False
    rex_bin = find_rex_bin()
    if not rex_bin:
        return False
    scope = ["-s", meta["session_id"]] if meta.get("session_id") else []
    proc = _run_cmd([rex_bin, "--autostart=false", "window", "close", *scope, meta["raw_id"]], timeout=6.0)
    return bool(proc and proc.returncode == 0)
