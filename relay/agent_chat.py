#!/usr/bin/env python3
"""Opt-in Claude/Codex lifecycle hook for local Omni Chat; no network or agent output."""
import argparse
import json
import os
from pathlib import Path
import shlex
import stat
import sys
import tempfile
import time

if os.name == "posix":
    import fcntl

import backends

EVENTS = ("SessionStart", "UserPromptSubmit", "SessionEnd")


def config(agent):
    command = shlex.join([sys.executable, str(Path(__file__).resolve()), agent])
    handler = {"type": "command", "command": command, "timeout": 3}
    return {"hooks": {event: [{"hooks": [handler]}] for event in EVENTS}}


def interactive_owner(agent):
    """Find the interactive client, not a nested CLI or a shared Codex server."""
    pid = os.getppid()
    owner = server = None
    for _ in range(12):
        proc = backends._chat_process(pid)
        if not proc:
            break
        kind = proc["agent"]
        if owner and (proc["tty"], proc["pgid"]) != (owner["tty"], owner["pgid"]):
            break  # A separate job or terminal cannot be an enclosing agent in this job.
        if kind:
            if owner or kind != agent or not proc["interactive"]:
                return None
            command = backends._chat_ps(pid, "args").split()
            if not command:
                return None
            argv = {arg.partition("=")[0] for arg in command[1:]}
            if (agent == "claude" and {"-p", "--print"} & argv
                    or agent == "codex" and {"exec", "e", "--managed-daemon", "--remote"} & argv):
                return None
            if agent == "codex" and "app-server" in argv:
                if server:
                    return None
                server = proc
            else:
                if server and (proc["tty"], proc["pgid"]) != (server["tty"], server["pgid"]):
                    return None
                owner = proc
        if proc["ppid"] <= 1 or proc["ppid"] == pid:
            break
        pid = proc["ppid"]
    return owner


def report(agent, payload, observed):
    backend, address = ("rex", os.environ.get("REX_BLOCK")) if os.environ.get("REX_BLOCK") else (
        "hc", os.environ.get("HC_TERMINAL_ID"),
    )
    if not address or os.environ.get("REX_BLOCK") and os.environ.get("HC_TERMINAL_ID"):
        return  # Both IDs may be inherited by a nested multiplexer; do not overwrite either.
    folder, pattern = backends._hook_record_path(backend, address)
    event = payload.get("hook_event_name")
    session = payload.get("session_id")
    if (not pattern.fullmatch(address) or event not in EVENTS or not isinstance(session, str)
            or not backends._UUID_RE.fullmatch(session)):
        return
    owner = interactive_owner(agent)
    if not owner:
        return
    path = payload.get("transcript_path")
    if not isinstance(path, str) or len(path.encode()) > 3000 or "\0" in path or not os.path.isabs(path):
        path = None
    identity = {"agent": agent, "pid": owner["pid"], "started": owner["started"], "tty": owner["tty"]}
    os.makedirs(folder, mode=0o700, exist_ok=True)
    directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            return
        fcntl.flock(directory, fcntl.LOCK_EX)
        previous = backends._private_chat_record(folder, pattern, address)
        same_owner = all(previous.get(key) == value for key, value in identity.items())
        same_session = same_owner and previous.get("session") == session
        if (backends._chat_process(owner["pid"]) != owner
                or same_owner and previous.get("observed", 0) > observed
                or event == "SessionEnd" and not same_session):
            return
        if event == "SessionEnd":
            session = path = None
        elif same_session and path is None:
            path = previous.get("path")
        body = json.dumps({**identity, "session": session, "path": path, "observed": observed}, ensure_ascii=False)
        if len(body.encode()) > 4096:
            return
        fd, temp = tempfile.mkstemp(prefix=".agent-", dir=folder)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                output.write(body)
            os.replace(temp, os.path.join(folder, address + ".json"))
        finally:
            Path(temp).unlink(missing_ok=True)
    finally:
        os.close(directory)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("agent", choices=sorted(backends._HOOK_AGENTS))
    parser.add_argument("--print-config", action="store_true", help="print hook settings; do not edit any files")
    args = parser.parse_args()
    if args.print_config:
        print(json.dumps(config(args.agent), indent=2))
    elif os.name == "posix" and (os.environ.get("REX_BLOCK") or os.environ.get("HC_TERMINAL_ID")):
        observed = time.monotonic_ns()
        try:
            data = sys.stdin.buffer.read(256 * 1024 + 1)
            if len(data) <= 256 * 1024:
                payload = json.loads(data)
                if isinstance(payload, dict):
                    report(args.agent, payload, observed)
        except (OSError, ValueError, TypeError, RecursionError):
            pass  # Chat is optional; a failed report must not stop the customer's agent.


if __name__ == "__main__":
    main()
