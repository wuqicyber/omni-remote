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

from concurrent.futures import ThreadPoolExecutor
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
import threading
import time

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

_HC_ID_RE = re.compile(r"[A-Za-z0-9_.-]{1,115}")
_PUBLIC_ID_RE = re.compile(r"[A-Za-z0-9:_.-]{1,128}")
_CORE_CHAT_DIR = os.path.expanduser("~/.cache/omni-remote/core-chat")
_REX_CHAT_DIR = os.path.expanduser("~/.cache/omni-remote/rex-chat")
_REX_BLOCK_RE = re.compile(r"block:[A-Za-z0-9_.-]{1,108}")
_CORE_AGENT_CHAT_DIR = os.path.expanduser("~/.cache/omni-remote/core-agent-chat")
_REX_AGENT_CHAT_DIR = os.path.expanduser("~/.cache/omni-remote/rex-agent-chat")
_HOOK_AGENTS = frozenset({"claude", "codex"})
_LIVE_PROBE_AGENTS = frozenset({"agy", "omp", "pi", "claude", "codex", "kimi"})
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
_CORE_CHAT_EXTENSION = os.path.join(os.path.dirname(os.path.abspath(__file__)), "omp_core_chat.mjs")
_OMP_CHAT_MAX_AGE = 15

# Runtime mapping: public pane_id -> {"backend": "hc"|"rex", "raw_id": str, ...}
_lock = threading.Lock()
_pane_meta: dict[str, dict] = {}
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
    fields = _chat_ps(pid, "ppid", "pgid", "tpgid", "uid", "tty", "lstart", "comm").split(None, 10)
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
    "codex": {"-m", "--model", "-p", "--profile"},
}


def _has_only_resume_decoration(agent: str, args: list[str]) -> bool:
    allowed = _REX_RESUME_DECORATION.get(agent, ())
    i = 0
    while i < len(args):
        key, equals, value = args[i].partition("=")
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
    option, equals, value = cmd[1].partition("=")
    start = 2 if equals else 3
    if not equals:
        if len(cmd) < start:
            return None, None
        value = cmd[2]
    if not _has_only_resume_decoration(agent, cmd[start:]):
        return None, None
    if ((agent == "claude" and option in {"--resume", "-r"})
            or (agent == "codex" and option == "resume" and not equals)):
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


def _open_files_for_pids(pids: list[int]) -> list[str]:
    """Return absolute open file paths held by local POSIX PIDs (never guesses by cwd)."""
    unique = [p for p in dict.fromkeys(pids) if type(p) is int and p > 0]
    if not unique or os.name != "posix":
        return []
    paths: list[str] = []
    seen: set[str] = set()
    if os.path.isdir("/proc"):
        for pid in unique:
            fd_dir = f"/proc/{pid}/fd"
            try:
                entries = os.listdir(fd_dir)
            except OSError:
                continue
            for entry in entries:
                try:
                    target = os.readlink(os.path.join(fd_dir, entry))
                except OSError:
                    continue
                if target.startswith("/") and target not in seen:
                    seen.add(target)
                    paths.append(target)
        return paths
    proc = _run_cmd(
        ["lsof", "-nP", "-Fn", "-a", "-d", "0-1024", "-p", ",".join(str(p) for p in unique)],
        timeout=1.5,
    )
    if not proc or not proc.stdout:
        return []
    for line in proc.stdout.splitlines():
        if line.startswith("n/"):
            target = line[1:]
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


def _probe_live_session(agent: str, pids: list[int]) -> dict | None:
    """Resolve an unambiguous local session ref from live process state (no hooks required)."""
    if agent not in _LIVE_PROBE_AGENTS or not pids:
        return None

    if agent == "claude":
        for pid in pids:
            session_id = _read_claude_pid_session(pid)
            if session_id:
                return {"agent": "claude", "kind": "id", "value": session_id}
        open_files = _open_files_for_pids(pids)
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

    open_files = _open_files_for_pids(pids)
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
        for tier in (lock_ids, db_ids, brain_ids):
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


def _probe_codex_daemon_session(cwd: str = "", title: str = "", *,
                                same_cwd_count: int = 1) -> dict | None:
    """Resolve an active Codex thread owned by the local managed daemon, only when unambiguous."""
    if not isinstance(cwd, str) or not os.path.isabs(cwd) or os.name != "posix":
        return None
    sessions_real = os.path.realpath(os.path.expanduser(_CODEX_SESSIONS_DIR))
    if os.path.basename(sessions_real) != "sessions":
        return None
    codex_home = os.path.dirname(sessions_real)
    pid_file = os.path.join(codex_home, "app-server-daemon", "daemon.pid")
    state_db = os.path.join(codex_home, "state_5.sqlite")
    if not os.path.isfile(pid_file) or not os.path.isfile(state_db):
        return None
    try:
        with open(pid_file, "rb") as handle:
            raw = handle.read(4097)
        if len(raw) > 4096:
            return None
        daemon_pid = json.loads(raw).get("pid")
    except (OSError, ValueError, AttributeError):
        return None
    if type(daemon_pid) is not int or daemon_pid <= 0:
        return None
    daemon_args = _chat_ps(daemon_pid, "args")
    if "codex" not in daemon_args or "app-server" not in daemon_args:
        return None
    open_files = _open_files_for_pids([daemon_pid])
    if not open_files:
        return None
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
    if not active_ids:
        return None
    target_cwd = os.path.realpath(cwd)
    ordered = sorted(active_ids)
    placeholders = ",".join("?" for _ in ordered)
    try:
        with sqlite3.connect(f"file:{state_db}?mode=ro", uri=True, timeout=0.4) as conn:
            rows = conn.execute(
                f"SELECT id, cwd, name, title, rollout_path FROM threads WHERE id IN ({placeholders})",
                ordered,
            ).fetchall()
    except (sqlite3.Error, OSError):
        return None
    matches = []
    for sid, row_cwd, row_name, row_title, row_rollout in rows:
        if not isinstance(row_cwd, str) or not os.path.isabs(row_cwd):
            continue
        if os.path.realpath(row_cwd) != target_cwd:
            continue
        matches.append((sid, row_name or "", row_title or "", row_rollout or ""))
    if not matches:
        return None
    if len(matches) == 1 and same_cwd_count <= 1:
        chosen = matches[0]
    else:
        clean_title = (title or "").split("|", 1)[0].strip().casefold()
        if not clean_title:
            return None
        narrowed = [
            row for row in matches
            if clean_title in (row[1].strip().casefold(), row[2].strip().casefold())
            or (row[1].strip() and row[1].strip().casefold().startswith(clean_title))
            or (row[2].strip() and row[2].strip().casefold().startswith(clean_title))
        ]
        if len(narrowed) != 1:
            return None
        chosen = narrowed[0]
    sid, _, _, row_rollout = chosen
    ref = {"agent": "codex", "kind": "id", "value": sid}
    rollout = open_rollouts.get(sid) or (
        _path_under(row_rollout, _CODEX_SESSIONS_DIR) if row_rollout and os.path.isfile(row_rollout) else None
    )
    if rollout:
        ref["transcript_path"] = rollout
    return ref


def _live_proc_chat_binding(backend: str, address: str, foreground: dict | None,
                            agent_hint: str = "", *, scope: str = "",
                            ancestors: list | None = None,
                            cwd: str = "", title: str = "",
                            same_cwd_count: int = 1) -> tuple[dict | None, str | None]:
    """Bind a local pane to its live agent's active transcript without hooks."""
    owner, agent = _live_agent_owner(foreground, ancestors, agent_hint)
    if not owner or not agent:
        return None, None
    ref = _probe_live_session(agent, [owner["pid"]])
    if not ref:
        children = _child_pids_in_job(owner)
        if children:
            ref = _probe_live_session(agent, children)
    if not ref and agent == "codex":
        pane_cwd = cwd or (foreground.get("cwd") if isinstance(foreground, dict) else "") or ""
        ref = _probe_codex_daemon_session(pane_cwd, title, same_cwd_count=same_cwd_count)
    if not ref:
        return None, None
    # Re-check the process incarnation hasn't changed while inspecting FDs.
    if _chat_process(owner["pid"]) != owner:
        return None, None
    token = _opaque_id(
        backend, scope, address, "live-proc", owner["pid"], owner["started"], owner["tty"],
        ref["agent"], ref["kind"], ref["value"], ref.get("transcript_path"),
    )
    return ref, token


def _hc_chat_binding(hc_bin: str, raw_addr: str, agent: str = "", *,
                     terminal: dict | None = None, allow_fetch: bool = True) -> tuple[dict | None, str | None]:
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
    return _live_proc_chat_binding("hc", raw_addr, fg, agent, cwd=term_cwd, title=term_title)


def core_chat_current(meta: dict, target: str) -> bool:
    hc_bin = find_hc_bin()
    agent = (meta.get("session_ref") or {}).get("agent", "")
    return bool(target and hc_bin and _hc_chat_binding(hc_bin, meta["raw_id"], agent)[1] == target)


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
    if app_hint and app_hint.strip().lower() not in {"zsh", "bash", "fish", "sh", "nu", "pwsh", "login"}:
        return app_hint.strip().lower()[:32]
    low_title = (title or "").lower()
    for token in ("claude", "codex", "opencode", "omp", "gemini", "kimi", "antigravity"):
        if token in low_title:
            return "agy" if token == "antigravity" else token
    return ""


def _map_osc7501_status(state: str | None) -> str:
    """Map OSC 7501 program status into relay status vocabulary."""
    s = (state or "").strip().lower()
    if s in {"blocked", "error"}:
        return "blocked"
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
                    "folder": space.get("folder") if isinstance(space.get("folder"), str) else "",
                    "workspace_id": ws_id, "workspace_label": space_name, "workspace_number": s_idx,
                    "tab_id": tab_id, "tab_label": tab_name, "tab_number": t_idx,
                    "space_focused": space_focused, "tab_active": tab_active, "tab_focused": tab_focused,
                    "pane_focused": bool(tab_focused and entry.get("pane")
                                         and entry["pane"] == status.get("focused_pane")),
                    "pane_label": entry.get("name") or "",
                }
    return mapping


def poll_hc() -> tuple[list[dict], list[dict], list[dict], list[dict]]:
    """Poll `hc ls --json`. Returns (agents, shells, workspaces, tabs)."""
    hc_bin = find_hc_bin()
    if not hc_bin or not _env_enabled("OMNI_ENABLE_HC", True):
        return [], [], [], []
    proc = _run_cmd([hc_bin, "ls", "--json"], timeout=6.0)
    if not proc or proc.returncode != 0:
        return [], [], [], []
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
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
            data = _run_json([hc_bin, "get", addr, "--json"], timeout=3.0)
            return data if data.get("address") == addr and data.get("state") == "live" else {}

        if len(compact_local) == 1:
            hc_details[compact_local[0]] = _fetch_hc_detail(compact_local[0])
        else:
            with ThreadPoolExecutor(max_workers=min(6, len(compact_local))) as pool:
                futs = {pool.submit(_fetch_hc_detail, addr): addr for addr in compact_local}
                for fut, addr in futs.items():
                    try:
                        hc_details[addr] = fut.result(timeout=4.0)
                    except Exception:
                        hc_details[addr] = {}

    agents: list[dict] = []
    shells: list[dict] = []
    ws_map: dict[str, dict] = {}
    tab_map: dict[str, dict] = {}
    launch_spaces: dict[str, dict] = {}
    new_pane_meta: dict[str, dict] = {}

    for order, t in enumerate(terminals):
        if not isinstance(t, dict) or t.get("state") != "live":
            continue
        raw_addr = str(t.get("address") or "").strip()
        if not raw_addr:
            continue
        detail = hc_details.get(raw_addr) or {}
        merged = {**t, **detail} if detail else t
        pane_id = _hc_id("hc:", raw_addr)
        host_label = raw_addr.split("/", 1)[0] if "/" in raw_addr else "local"
        fg = merged.get("foreground") if isinstance(merged.get("foreground"), dict) else {}
        cwd = (fg.get("cwd") or merged.get("cwd") or "").strip()
        project = os.path.basename(cwd.rstrip("/")) if cwd else "herdr-app"
        # Installed hc ls emits compact `agent` / string `status`; older payloads
        # and the full Core API carry the OSC object instead.
        status = merged.get("status")
        status_obj = status if isinstance(status, dict) else {}
        raw_status = status if isinstance(status, str) else status_obj.get("state")
        status_state = _map_osc7501_status(raw_status) if raw_status else "idle"
        app_hint = status_obj.get("app") or merged.get("agent") or ""
        status_msg = status_obj.get("msg") or status_obj.get("title") or ""
        term_title = (merged.get("title") or "").strip()
        fg_name = (fg.get("name") or "").strip()
        fg_argv = fg.get("argv") if isinstance(fg.get("argv"), list) else (merged.get("argv") or [])
        agent_kind = _detect_agent_kind(app_hint, fg_name, fg_argv, term_title)
        if not agent_kind and (app_hint or status_obj):
            agent_kind = (app_hint or fg_name or "agent").strip().lower()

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
        if host_label == "local":
            bound_terminal = detail or (t if isinstance(t.get("foreground"), dict) else None)
            session_ref, chat_target = _hc_chat_binding(
                hc_bin, raw_addr, agent_kind,
                terminal=bound_terminal, allow_fetch=False,
            )
            if session_ref:
                agent_kind = session_ref["agent"]
        new_pane_meta[pane_id] = {
            "backend": "hc",
            "raw_id": raw_addr,
            "pane_kind": "agent" if agent_kind else "shell",
            "status": status_state,
            "cwd": cwd,
            "session_ref": session_ref,
            "chat_target": chat_target,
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
                    "chat_unavailable": ("chat-other-host" if host_label != "local" else
                                         "agent-hook-needed" if agent_kind in _HOOK_AGENTS else
                                         "core-omp-binding" if agent_kind == "omp" else "core-no-binding"),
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

    with _lock:
        for k in [k for k, v in _pane_meta.items() if v.get("backend") == "hc"]:
            _pane_meta.pop(k, None)
        _pane_meta.update(new_pane_meta)
        for k in [k for k, v in _space_meta.items() if v.get("backend") == "hc"]:
            _space_meta.pop(k, None)
        _space_meta.update(launch_spaces)
        for k in [k for k, v in _tab_meta.items() if v.get("backend") == "hc"]:
            _tab_meta.pop(k, None)
        for tab_id in tab_map:
            _tab_meta[tab_id] = {"backend": "hc", "raw_id": tab_id}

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


def _rex_local_host(rex_bin: str) -> str:
    identity = _run_json([rex_bin, "--autostart=false", "whoami", "--json"], timeout=3.0)
    endpoint = identity.get("endpoint")
    return (identity.get("host_id") or "") if isinstance(endpoint, str) and endpoint.startswith("unix:") else ""


def _rex_chat_is_current(rex_bin: str, meta: dict, token: str) -> bool:
    sid, bid = meta["session_id"], meta["raw_id"]
    binding = meta.get("chat_binding")
    if binding in {"omp-bridge", "agent-hook", "live-proc"}:
        # A moved block's PID is only meaningful on the host that wrote the record.
        view = _run_json([rex_bin, "--autostart=false", "session", "inspect", sid, "--json"], timeout=3.0)
        host = meta.get("host_id")
        if not host or not any(
            b.get("block_id") == bid and b.get("host_id") == host
            for w in view.get("windows") or [] for layer in w.get("layers") or []
            for b in layer.get("blocks") or []
        ):
            return False
        process = _rex_block_call(rex_bin, sid, bid, "process")
        fg = process.get("foreground")
        if binding == "omp-bridge":
            _, current, _ = _rex_omp_binding(sid, bid, fg)
        elif binding == "agent-hook":
            _, current, _ = _agent_hook_binding("rex", bid, fg, _agent_hook_record("rex", bid), sid)
        else:
            if _agent_hook_binding("rex", bid, fg, _agent_hook_record("rex", bid), sid)[2]:
                return False
            if _rex_omp_binding(sid, bid, fg)[2]:
                return False
            agent = (meta.get("session_ref") or {}).get("agent", "")
            _, current = _live_proc_chat_binding(
                "rex", bid, fg, agent, scope=sid, ancestors=process.get("ancestors") or [],
                cwd=meta.get("cwd") or "", title=meta.get("title") or "",
            )
        return current == token
    process = _rex_block_call(rex_bin, sid, bid, "process")
    if _agent_hook_binding("rex", bid, process.get("foreground"),
                           _agent_hook_record("rex", bid), sid)[2]:
        return False  # An observed hook supersedes even a previously valid resume record.
    records = _rex_block_call(rex_bin, sid, bid, "program_resume_records").get("records") or []
    _, current = _rex_chat_binding(meta["session_ref"]["agent"], sid, bid,
                                   [process.get("foreground"), *(process.get("ancestors") or [])],
                                   records)
    return current == token


def rex_bridge_chat_current(meta: dict, target: str) -> bool:
    rex_bin = find_rex_bin()
    return bool(target and rex_bin and _rex_chat_is_current(rex_bin, meta, target))


def _rex_pick_status(records: list[dict]) -> dict | None:
    if not records:
        return None
    # Prefer blocked/error, then working, then root record (no id), else first.
    priority = {"blocked": 0, "error": 1, "working": 2, "done": 3, "idle": 4}
    ranked = sorted(
        (r for r in records if isinstance(r, dict)),
        key=lambda r: (priority.get((r.get("state") or "").lower(), 5), 0 if not r.get("id") else 1),
    )
    return ranked[0] if ranked else None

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



def poll_rex() -> tuple[list[dict], list[dict], list[dict], list[dict]]:
    """Poll running Rex server. Never auto-starts a stopped Rex server."""
    rex_bin = find_rex_bin()
    if not rex_bin or not _env_enabled("OMNI_ENABLE_REX", True):
        return [], [], [], []
    proc = _run_cmd([rex_bin, "--autostart=false", "ls", "--json"], timeout=4.0)
    if not proc or proc.returncode != 0:
        return [], [], [], []
    try:
        sessions = json.loads(proc.stdout).get("sessions") or []
    except (json.JSONDecodeError, AttributeError):
        return [], [], [], []
    if not isinstance(sessions, list) or not sessions:
        return [], [], [], []

    agents: list[dict] = []
    shells: list[dict] = []
    workspaces: list[dict] = []
    tabs: list[dict] = []
    new_pane_meta: dict[str, dict] = {}
    new_space_meta: dict[str, dict] = {}
    new_tab_meta: dict[str, dict] = {}

    # Inspect sessions and gather terminal blocks first.
    inspected: list[tuple[int, dict, dict]] = []
    block_tasks: list[tuple[str, str]] = []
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

    # Fetch per-block process + program_status + title in parallel so polling stays fast.
    block_info: dict[str, dict] = {}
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

    global_order = 0
    local_host = _rex_local_host(rex_bin) if block_tasks else ""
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
                    proc_data = info.get("process") if isinstance(info.get("process"), dict) else {}
                    fg = proc_data.get("foreground") if isinstance(proc_data.get("foreground"), dict) else {}
                    ancestors = proc_data.get("ancestors") if isinstance(proc_data.get("ancestors"), list) else []
                    cwd = (fg.get("cwd") or "").strip()
                    if bid == focused_bid and local_host and blk.get("host_id") == local_host and os.path.isabs(cwd):
                        launch_dirs[tab_id] = cwd
                    project = os.path.basename(cwd.rstrip("/")) if cwd else ws_label

                    status_rec = _rex_pick_status(info.get("status_records") or [])
                    status_state = _map_osc7501_status(status_rec.get("state")) if status_rec else "idle"
                    app_hint = (
                        (status_rec.get("effective_app") or status_rec.get("app") or "")
                        if status_rec else ""
                    )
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
                    if not agent_kind and status_rec:
                        agent_kind = (app_hint or fg_name or "agent").strip().lower()

                    raw_label = (blk.get("label") or "").strip()
                    short_id = bid.split("-")[-1][:6]
                    display_label = "" if raw_label.lower() == "shell" else raw_label

                    resume_records = info.get("resume_records")
                    is_local = bool(local_host and blk.get("host_id") == local_host)
                    session_ref = chat_target = None
                    binding = "rex-resume"
                    reason = "chat-other-host"
                    if is_local:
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
                                if not session_ref:
                                    session_ref, chat_target = _live_proc_chat_binding(
                                        "rex", bid, fg, agent_kind, scope=sid, ancestors=ancestors,
                                        cwd=cwd, title=term_title,
                                    )
                                    if session_ref:
                                        agent_kind = session_ref["agent"]
                                        binding = "live-proc"
                                reason = ("agent-hook-needed" if agent_kind in _HOOK_AGENTS
                                          else _rex_chat_reason(resume_records))

                    new_pane_meta[pane_id] = {
                        "backend": "rex",
                        "raw_id": bid,
                        "session_id": sid,
                        "pane_kind": "agent" if agent_kind else "shell",
                        "status": status_state,
                        "window_id": wid,
                        "cwd": cwd,
                        "title": term_title,
                        "session_ref": session_ref,
                        "chat_target": chat_target,
                        "chat_binding": binding,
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
                            "status": status_state if status_rec else "idle",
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

    with _lock:
        for k in [k for k, v in _pane_meta.items() if v.get("backend") == "rex"]:
            _pane_meta.pop(k, None)
        _pane_meta.update(new_pane_meta)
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
        args = [rex_bin, "--autostart=false", "capture", "-b", raw_id, "--trim", f"--format={fmt}"]
        if source == "recent-unwrapped":
            args.append("--unwrap")
        if meta.get("session_id"):
            args[3:3] = ["-s", meta["session_id"]]
        proc = _run_cmd(args, timeout=8.0)
        if not proc or proc.returncode != 0:
            return ""
        out_lines = proc.stdout.splitlines()
        return "\n".join(out_lines[-max(1, int(lines)):])

    return ""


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
    return isinstance(name, str) and os.path.basename(name).lower().lstrip("-").removesuffix(".exe") in {
        "bash", "zsh", "sh", "dash", "ash", "fish", "ksh", "mksh", "csh", "tcsh", "nu", "pwsh", "powershell",
    }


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
        if not hc_bin or (chat_target and _hc_chat_binding(hc_bin, raw_id, agent)[1] != chat_target):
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
        scope = ["-s", meta["session_id"]] if meta.get("session_id") else []
        proc = _run_cmd([rex_bin, "--autostart=false", "send", *scope, "-b", raw_id, text], timeout=8.0)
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
        if not hc_bin or (chat_target and _hc_chat_binding(hc_bin, raw_id, agent)[1] != chat_target):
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
        scope = ["-s", meta["session_id"]] if meta.get("session_id") else []
        for k in keys:
            mapped = normalize_key(k, "rex")
            proc = _run_cmd([rex_bin, "--autostart=false", "send-key", *scope, "-b", raw_id, mapped], timeout=8.0)
            if not proc or proc.returncode != 0:
                return Delivery.UNCONFIRMED
        return Delivery.DELIVERED

    return Delivery.UNAVAILABLE


def focus_target(kind: str, ident: str) -> bool:
    """Focus a block/window; selecting a Rex session requires an explicit client."""
    if backend_of(ident) != "rex" or kind not in {"pane", "tab"}:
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
    if not meta or meta["backend"] != "rex" or not label:
        return False
    rex_bin = find_rex_bin()
    if not rex_bin:
        return False
    scope = ["-s", meta["session_id"]] if meta.get("session_id") else []
    proc = _run_cmd([rex_bin, "--autostart=false", "window", "rename", *scope, meta["raw_id"], label], timeout=6.0)
    return bool(proc and proc.returncode == 0)


def close_tab(tab_id: str) -> bool:
    meta = get_tab_meta(tab_id)
    if not meta or meta["backend"] != "rex":
        return False
    rex_bin = find_rex_bin()
    if not rex_bin:
        return False
    scope = ["-s", meta["session_id"]] if meta.get("session_id") else []
    proc = _run_cmd([rex_bin, "--autostart=false", "window", "close", *scope, meta["raw_id"]], timeout=6.0)
    return bool(proc and proc.returncode == 0)
