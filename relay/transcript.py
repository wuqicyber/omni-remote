#!/usr/bin/env python3
"""Reader for an agent's own conversation transcript.

Why files and not the terminal: an agent TUI runs on the alternate screen, so herdr retains no
scrollback for it (`scroll.max_offset_from_bottom` is 0 on every agent pane), and the one path that
does reach older rows -- a `recent` + text read, which walks the agent's own mouse-scroll interface
-- costs ~31ms per line, only works while the agent is idle, and visibly scrolls the operator's
terminal. The agent writes its own transcript anyway, with real message boundaries and timestamps,
so that is what we read.

Claude, Codex, pi and kimi-code transcripts are all understood. Adding another harness means adding a
locate+parse pair, one line in HARNESSES (plus PATH_HARNESSES if it hands over a file path rather
than an id) and, when its session ids are not bare uuids, one line in ID_VALUE_RES -- nothing else
in here or in the relay is harness-specific.
"""
from contextlib import closing
from dataclasses import dataclass, field
import difflib
from datetime import datetime, timezone
import glob
import hashlib
import json
import os
import re
import shlex
import sqlite3
import subprocess
import threading
import weakref

# The session ref herdr reports is `{kind: "id", value: "<uuid>"}`. Everything downstream of this
# regex participates in a filesystem path or a remote shell word, so nothing that isn't a uuid is
# ever allowed past it.
UUID_RE = re.compile(r"\A[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z")

# kimi-code names its sessions `session_<uuid>`, and the whole value is the session DIRECTORY's
# name under ~/.kimi-code/sessions -- the prefix is as load-bearing as the hex, so it is validated
# as part of the value rather than stripped, exactly as constrained as a bare uuid.
SESSION_ID_RE = re.compile(r"\Asession_[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                           r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z")
OPENCODE_SESSION_ID_RE = re.compile(r"\Ases_[A-Za-z0-9_-]{8,128}\Z")

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][A-Za-z0-9]")

COMMAND_NAME_RE = re.compile(r"<command-name>(.*?)</command-name>", re.S)
COMMAND_ARGS_RE = re.compile(r"<command-args>(.*?)</command-args>", re.S)
SUMMARY_RE = re.compile(r"<summary>(.*?)</summary>", re.S)
SHELL_WRAP_RE = re.compile(
    r"</?(?:local-command-stdout|local-command-stderr|bash-input|bash-stdout|bash-stderr)>"
)

DEFAULT_LIMIT = 200
MAX_LIMIT = 2000
TURN_OVERHEAD = 120
CACHE_SIZE = 24
REMOTE_TIMEOUT = 25


def _int_env(name, default):
    """An int from the environment, falling back rather than refusing to start the relay."""
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


# Characters of turn text one page may carry, plus a rough per-turn JSON overhead.
PAGE_TEXT_BUDGET = _int_env("HERDR_TRANSCRIPT_PAGE_BUDGET", 160 * 1024)
# High enough that real assistant markdown replies are not cut off mid-answer.
TEXT_LIMIT = _int_env("HERDR_TRANSCRIPT_TEXT_LIMIT", 65536)
TOOL_TEXT_LIMIT = 400
TOOL_OUTPUT_LIMIT = 4000


def _roots_env(name, default):
    raw = os.environ.get(name, "")
    items = [item.strip() for item in raw.split(",") if item.strip()]
    return items or default


ENABLED = os.environ.get("HERDR_TRANSCRIPT", "1").strip().lower() not in {"0", "false", "no", "off"}
LOCAL_ROOTS = _roots_env("HERDR_CLAUDE_ROOTS", [os.path.join(
    os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude"), "projects")])
CODEX_ROOTS = _roots_env("HERDR_CODEX_ROOTS", [os.path.join(
    os.path.expanduser(os.environ.get("CODEX_HOME") or "~/.codex"), "sessions")])
# pi writes one JSONL per session under here; its session ref hands over the absolute path
# (kind "path"), so these roots are a containment check rather than a search space.
PI_ROOTS = _roots_env("HERDR_PI_ROOTS", [os.path.expanduser("~/.pi/agent/sessions")])
# omp shares pi's JSONL event format and stores session files under ~/.omp/agent/sessions.
OMP_ROOTS = _roots_env("HERDR_OMP_ROOTS", [os.path.expanduser("~/.omp/agent/sessions")])
# kimi-code writes one directory per session (`<root>/<workspace>/session_<uuid>/agents/main/`);
# its session ref hands over the `session_<uuid>` leaf (kind "id"), which locate globs for.
KIMI_ROOTS = _roots_env("HERDR_KIMI_ROOTS", [os.path.expanduser("~/.kimi-code/sessions")])
# Antigravity CLI writes append-only JSONL logs under `<root>/<uuid>/.system_generated/logs/`.
AGY_ROOTS = _roots_env("HERDR_AGY_ROOTS", [os.path.expanduser("~/.gemini/antigravity-cli/brain")])
OPENCODE_DB_PATHS = _roots_env("HERDR_OPENCODE_DB", [os.path.expanduser("~/.local/share/opencode/opencode.db")])
CURSOR_ROOTS = _roots_env("HERDR_CURSOR_ROOTS", [os.path.expanduser("~/.cursor/projects")])
GEMINI_ROOTS = _roots_env("HERDR_GEMINI_ROOTS", [os.path.expanduser("~/.gemini/tmp")])
# Remote roots stay unexpanded: they are shell words for the remote host, whose $HOME is not ours.
REMOTE_ROOTS = _roots_env("HERDR_REMOTE_CLAUDE_ROOTS", ["$HOME/.claude/projects"])
REMOTE_CODEX_ROOTS = _roots_env("HERDR_REMOTE_CODEX_ROOTS", ["$HOME/.codex/sessions"])
REMOTE_AGY_ROOTS = _roots_env("HERDR_REMOTE_AGY_ROOTS", ["$HOME/.gemini/antigravity-cli/brain"])
REMOTE_CURSOR_ROOTS = _roots_env("HERDR_REMOTE_CURSOR_ROOTS", ["$HOME/.cursor/projects"])
REMOTE_KIMI_ROOTS = _roots_env("HERDR_REMOTE_KIMI_ROOTS", ["$HOME/.kimi-code/sessions"])
REMOTE_GEMINI_ROOTS = _roots_env("HERDR_REMOTE_GEMINI_ROOTS", ["$HOME/.gemini/tmp"])
REMOTE_OMP_ROOTS = _roots_env("HERDR_REMOTE_OMP_ROOTS", ["$HOME/.omp/agent/sessions"])
REMOTE_PI_ROOTS = _roots_env("HERDR_REMOTE_PI_ROOTS", ["$HOME/.pi/agent/sessions"])
MAX_BYTES = _int_env("HERDR_TRANSCRIPT_MAX_BYTES", 64 * 1024 * 1024)
TAIL_BYTES = _int_env("HERDR_TRANSCRIPT_TAIL_BYTES", 8 * 1024 * 1024)
# Remote is stingier than local: the bytes cross a network, and the biggest transcript on this
# machine is 33MB. A tail means remote history is recency-bounded, which the payload says out loud
# through `file_truncated` so the UI can too.
REMOTE_TAIL_BYTES = _int_env("HERDR_TRANSCRIPT_REMOTE_TAIL_BYTES", 4 * 1024 * 1024)


# ---------------------------------------------------------------------------- text helpers


def clip(text, limit):
    """Strip ANSI, normalise newlines, and cap length. Returns (text, truncated)."""
    clean = ANSI_RE.sub("", text).replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(clean) <= limit:
        return clean, False
    return clean[:limit], True


def _first_line(text):
    return next((line.strip() for line in text.splitlines() if line.strip()), "")


# ---------------------------------------------------------------------------- diffs
#
# A file-editing tool call carries both sides of the change in its own input, so the diff is
# already in the transcript -- it just never survived parsing. Measured over the 9,826 tool_use
# blocks in the 25 largest transcripts on this machine: Bash 6109, Edit 1840, Read 943, Write 350,
# everything else under 200. Edit is the file-modifying tool that matters, and the only one whose
# input holds the before and the after verbatim.
#
# Ceilings: across those 1,840 Edit calls the diff runs 10 lines / 494 chars at the median, 40
# lines / 1.9KB at p90, and 321 lines / 14KB at the top. 40 lines shows nine edits in ten whole
# and keeps the tail from crowding out the rest of the page -- a diff spends from the same
# PAGE_TEXT_BUDGET the prose does. A Write is the other shape: one side only, median 90 lines and
# up to 1,529, so it is always the head of the file rather than all of it.
DIFF_MAX_LINES = 120
DIFF_MAX_CHARS = 8000
DIFF_CONTEXT = 3
# The gap between two hunks. Not "@@ -1,4 +1,6 @@": see _diff_lines.
DIFF_GAP = "..."
DIFF_FILE_PREFIX = "=== "

_OMP_FILE_HEADER_RE = re.compile(r"^\[([^\[\]#\r\n]+?)#[0-9A-Za-z_-]+\]\s*$")
_OMP_ANCHOR_RE = re.compile(
    r"^(?:(?:after|before|at|replace|from|to)\s+)?"
    r"(?:[><=]*\d+(?:#[0-9A-Za-z_-]+)?(?:\s*(?:\.=|\.\.|-|,|=)\s*\d+(?:#[0-9A-Za-z_-]+)?)?|bof|eof|start|end):?\s*$",
    re.IGNORECASE,
)
_OMP_INLINE_LOC_RE = re.compile(r"^(?:\d+(?:#[0-9A-Za-z_-]+)?\s*[:|]\s*)(.*)$")
_OMP_NUMBERED_DIFF_RE = re.compile(r"^([ +-]?)\s*\d+\s*\|(.*)$")


def _diff_lines(old, new):
    """`-`/`+`/context lines for one before/after pair.

    No `@@` header and no line numbers. Edit's old_string and new_string are FRAGMENTS of a file,
    not the file, so every number difflib prints is relative to the fragment and would not match
    the editor the reader is about to open. A jump between hunks becomes a bare `...` row instead,
    which is the only thing in that header a reader actually needs.

    The two header lines are skipped by position, not by prefix: a removed line whose own text
    starts with `--` renders as `---...` and a prefix test would silently eat it.
    """
    out = []
    for index, line in enumerate(difflib.unified_diff(
            old.splitlines(), new.splitlines(), n=DIFF_CONTEXT, lineterm="")):
        if index < 2:
            continue  # the `--- ` / `+++ ` pair difflib always emits first
        if line.startswith("@@"):
            if out:
                out.append(DIFF_GAP)
            continue
        out.append(line)
    return out


def _join_file_sections(sections):
    populated = [(path, sec_lines) for path, sec_lines in sections if sec_lines]
    if not populated:
        return []
    if len(sections) < 2:
        return list(populated[0][1])
    out = []
    for path, sec_lines in populated:
        if path:
            out.append(f"{DIFF_FILE_PREFIX}{path}")
        elif out and out[-1] != DIFF_GAP:
            out.append(DIFF_GAP)
        out.extend(sec_lines)
    return out


def _codex_patch_parse(patch_text):
    """Parse Codex `apply_patch` (`*** Begin Patch` ... `*** End Patch`) into (files, diff_lines)."""
    if not isinstance(patch_text, str):
        return [], []
    begin = patch_text.find("*** Begin Patch")
    if begin == -1:
        return [], []
    body = patch_text[begin:]
    end = body.find("*** End Patch")
    if end != -1:
        body = body[:end]
    sections = []
    mode = None
    for raw in body.splitlines()[1:]:
        if raw.startswith("*** Update File: "):
            path = raw[len("*** Update File: "):].strip().rstrip("*").strip()
            sections.append([path, []])
            mode = "update"
        elif raw.startswith("*** Add File: "):
            path = raw[len("*** Add File: "):].strip().rstrip("*").strip()
            sections.append([path, []])
            mode = "add"
        elif raw.startswith("*** Delete File: "):
            path = raw[len("*** Delete File: "):].strip().rstrip("*").strip()
            sections.append([path, []])
            mode = "delete"
        elif raw.startswith("*** Move to: "):
            dest = raw[len("*** Move to: "):].strip().rstrip("*").strip()
            if dest and sections and sections[-1][0]:
                sections[-1][0] = f"{sections[-1][0]} → {dest}"
        elif raw.startswith("*** End of File"):
            continue
        elif raw.startswith("@@"):
            if sections and sections[-1][1] and sections[-1][1][-1] != DIFF_GAP:
                sections[-1][1].append(DIFF_GAP)
        elif mode in ("update", "add", "delete") and sections:
            sec_lines = sections[-1][1]
            if raw.startswith(("+", "-", " ")):
                sec_lines.append(raw)
            elif mode == "add" and raw:
                sec_lines.append("+" + raw)
    files = [path for path, _ in sections if path]
    return files, _join_file_sections(sections)


def _omp_patch_parse(patch_text):
    if not isinstance(patch_text, str):
        return [], []
    begin = patch_text.find("*** Begin Patch")
    if begin == -1:
        return [], []
    body = patch_text[begin:]
    end = body.find("*** End Patch")
    if end != -1:
        body = body[:end]
    sections = []
    submode = None
    pending_blanks = 0
    block_has_lines = False

    def _reset_submode(new_mode):
        nonlocal submode, pending_blanks, block_has_lines
        submode = new_mode
        pending_blanks = 0
        block_has_lines = False

    def _emit_submode_line(sec_lines, prefix, content):
        nonlocal pending_blanks, block_has_lines
        if block_has_lines and pending_blanks:
            sec_lines.extend([prefix] * pending_blanks)
        pending_blanks = 0
        sec_lines.append(content if content.startswith(prefix) else prefix + content)
        block_has_lines = True

    for raw in body.splitlines()[1:]:
        hdr = _OMP_FILE_HEADER_RE.match(raw)
        if hdr:
            path = hdr.group(1).strip()
            if path:
                sections.append([path, []])
                _reset_submode(None)
            continue
        if not sections:
            continue
        sec_lines = sections[-1][1]
        if raw.startswith("@@"):
            _reset_submode(None)
            if sec_lines and sec_lines[-1] != DIFF_GAP:
                sec_lines.append(DIFF_GAP)
            continue
        stripped = raw.strip()
        if stripped in ("END", "END PUT", "END DEL"):
            _reset_submode(None)
            continue
        if raw == "PUT" or raw.startswith("PUT "):
            rest = raw[4:] if raw.startswith("PUT ") else ""
            _reset_submode("put")
            if rest.strip() and not _OMP_ANCHOR_RE.match(rest.strip()):
                loc_match = _OMP_INLINE_LOC_RE.match(rest)
                _emit_submode_line(sec_lines, "+", loc_match.group(1) if loc_match else rest)
            continue
        if raw in ("DEL", "DELETE") or raw.startswith(("DEL ", "DELETE ")):
            rest = raw.split(" ", 1)[1] if " " in raw else ""
            _reset_submode("del")
            if rest.strip() and not _OMP_ANCHOR_RE.match(rest.strip()):
                loc_match = _OMP_INLINE_LOC_RE.match(rest)
                _emit_submode_line(sec_lines, "-", loc_match.group(1) if loc_match else rest)
            continue
        if submode == "put":
            if raw == "":
                pending_blanks += 1
            else:
                _emit_submode_line(sec_lines, "+", raw)
        elif submode == "del":
            if raw == "":
                pending_blanks += 1
            else:
                _emit_submode_line(sec_lines, "-", raw)
        elif raw.startswith(("+", "-", " ")):
            sec_lines.append(raw)
    files = [path for path, _ in sections if path]
    return files, _join_file_sections(sections)


def _omp_diff_text_lines(diff_text):
    if not isinstance(diff_text, str) or not diff_text.strip():
        return []
    raw_lines = diff_text.splitlines()
    if any(_OMP_NUMBERED_DIFF_RE.match(line) for line in raw_lines):
        out = []
        for raw in raw_lines:
            match = _OMP_NUMBERED_DIFF_RE.match(raw)
            if match:
                out.append((match.group(1) or " ") + match.group(2))
            elif not raw.strip() or raw.strip() == DIFF_GAP:
                if out and out[-1] != DIFF_GAP:
                    out.append(DIFF_GAP)
        if out and out[-1] == DIFF_GAP:
            out.pop()
        return out
    return _unified_diff_lines(diff_text)


def _omp_details_diff_lines(details):
    if not isinstance(details, dict):
        return []
    per_file = details.get("perFileResults")
    if isinstance(per_file, list) and per_file:
        sections = []
        for item in per_file:
            if not isinstance(item, dict):
                continue
            raw_path = item.get("path") or item.get("file_path") or item.get("file") or ""
            path = raw_path.strip() if isinstance(raw_path, str) else ""
            if isinstance(item.get("oldText"), str) and isinstance(item.get("newText"), str):
                sec_lines = _diff_lines(item["oldText"], item["newText"])
            elif isinstance(item.get("diff"), str):
                sec_lines = _omp_diff_text_lines(item["diff"])
            else:
                sec_lines = []
            if sec_lines:
                sections.append((path, sec_lines))
        return _join_file_sections(sections)
    if isinstance(details.get("oldText"), str) and isinstance(details.get("newText"), str):
        return _diff_lines(details["oldText"], details["newText"])
    if isinstance(details.get("diff"), str):
        return _omp_diff_text_lines(details["diff"])
    return []


def _clip_diff_lines(lines):
    if not lines:
        return None
    # Counted before clipping, so the header stays true when the body is cut.
    added = sum(1 for line in lines if line.startswith("+"))
    removed = sum(1 for line in lines if line.startswith("-"))
    clipped = False
    if len(lines) > DIFF_MAX_LINES:
        lines = lines[:DIFF_MAX_LINES]
        clipped = True
    text = "\n".join(lines)
    if len(text) > DIFF_MAX_CHARS:
        text = text[:DIFF_MAX_CHARS]
        clipped = True
    return text, added, removed, clipped


def _unified_diff_lines(diff_text):
    """Extract `-`/`+`/context/`...` lines from a standard unified diff string."""
    if not isinstance(diff_text, str) or not diff_text.strip():
        return []
    out = []
    for raw in diff_text.splitlines():
        if raw.startswith(("diff --git ", "index ", "--- ", "+++ ", "new file mode", "deleted file mode")):
            continue
        if raw.startswith("@@"):
            if out and out[-1] != DIFF_GAP:
                out.append(DIFF_GAP)
            continue
        if raw.startswith(("+", "-", " ")):
            out.append(raw)
    return out


def _tool_diff(name, args):
    """(text, added, removed, clipped) for a tool call that describes a file change, or None."""
    if not isinstance(args, dict):
        return None
    if name in ("Edit", "StrReplace", "replace") and isinstance(args.get("old_string"), str):
        lines = _diff_lines(args["old_string"], args.get("new_string") or "")
    elif name == "MultiEdit" and isinstance(args.get("edits"), list):
        lines = []
        for edit in args["edits"]:
            if not isinstance(edit, dict) or not isinstance(edit.get("old_string"), str):
                continue
            if lines:
                lines.append(DIFF_GAP)
            lines.extend(_diff_lines(edit["old_string"], edit.get("new_string") or ""))
    elif name in ("Write", "write", "write_file") and isinstance(args.get("content"), str):
        # A whole new file (or a whole replaced one -- the input does not say which, and claiming
        # either would be a guess). Every line is an addition.
        lines = ["+" + line for line in args["content"].splitlines()]
    elif name == "edit_file" and isinstance(args.get("Target"), str):
        lines = _diff_lines(args["Target"], args.get("Replacement") or "")
    elif name == "edit_file" and isinstance(args.get("Edits"), list):
        lines = []
        for edit in args["Edits"]:
            if not isinstance(edit, dict) or not isinstance(edit.get("Target"), str):
                continue
            chunk = _diff_lines(edit["Target"], edit.get("Replacement") or "")
            if not chunk:
                continue
            if lines:
                lines.append(DIFF_GAP)
            lines.extend(chunk)
    elif name == "replace_file_content" and isinstance(args.get("TargetContent"), str):
        lines = _diff_lines(args["TargetContent"], args.get("ReplacementContent") or "")
    elif name == "multi_replace_file_content" and isinstance(args.get("ReplacementChunks"), list):
        lines = []
        for chunk in args["ReplacementChunks"]:
            if not isinstance(chunk, dict) or not isinstance(chunk.get("TargetContent"), str):
                continue
            if lines:
                lines.append(DIFF_GAP)
            lines.extend(_diff_lines(chunk["TargetContent"], chunk.get("ReplacementContent") or ""))
    elif name == "write_file" and isinstance(args.get("Content"), str):
        lines = ["+" + line for line in args["Content"].splitlines()]
    elif name == "write_to_file" and isinstance(args.get("CodeContent"), str):
        lines = ["+" + line for line in args["CodeContent"].splitlines()]
    elif name == "edit" and isinstance(args.get("oldString"), str):
        lines = _diff_lines(args["oldString"], args.get("newString") or "")
    elif name == "edit" and isinstance(args.get("oldText"), str):
        lines = _diff_lines(args["oldText"], args.get("newText") or "")
    elif name == "edit" and isinstance(args.get("old_text"), str):
        lines = _diff_lines(args["old_text"], args.get("new_text") or "")
    elif name in ("apply_patch", "edit") or (
        isinstance(args.get("command"), str) and "*** Begin Patch" in args["command"]
    ):
        patch_src = next(
            (args[k] for k in ("patch", "input", "command", "diff")
             if isinstance(args.get(k), str) and "*** Begin Patch" in args[k]),
            "",
        )
        files, lines = _codex_patch_parse(patch_src)
        if not files and not lines:
            _, lines = _omp_patch_parse(patch_src)
    else:
        return None
    return _clip_diff_lines(lines)


# ---------------------------------------------------------------------------- claude parser
#
# Row-type disposition, from the actual distribution in a 2747-row session on this machine
# (1036 assistant, 724 user, 190 each of mode/permission-mode/ai-title/last-prompt, 128 attachment,
# 74 file-history-*, 17 system, 8 misc):
#
#   assistant  -> text blocks become `assistant`, tool_use blocks become a one-line `tool` turn,
#                 thinking blocks are dropped. An isApiErrorMessage row is a `note`, not the agent
#                 talking.
#   user       -> see _parse_user: 683 of those 724 rows are tool_result traffic that folds into
#                 the tool turn it answers; the interesting minority is a few dozen real messages.
#   system     -> only compact_boundary and away_summary carry content a reader wants; the rest is
#                 timing metadata (turn_duration) or hook noise.
#   ai-title   -> not a turn; the last one wins as the session title.
#   everything else -> dropped. An unknown `type` is dropped rather than raised, so a format drift
#                 in claude costs a few turns instead of the whole panel.


def _turn(row, role, text, index, limit=TEXT_LIMIT):
    uuid = row.get("uuid")
    uuid = uuid if isinstance(uuid, str) else ""
    body, truncated = clip(text, limit)
    return {
        "uuid": uuid if index == 0 else f"{uuid}#{index}",
        "role": role,
        "text": body,
        "ts": row.get("timestamp") or "",
        "truncated": truncated,
    }


# The argument that says what a call was about, in the order we would rather have it. Read off the
# real input shapes: Bash carries `command`, Codex exec_command carries `cmd`, Edit/Read/Write
# `file_path`, Grep `pattern`, and the rest fall back to their own JSON.
TOOL_TARGET_KEYS = ("command", "cmd", "file_path", "filePath", "filepath", "path", "pattern", "query",
                    "url", "description", "prompt", "notebook_path", "skill")


def _command_arg_text(value):
    if isinstance(value, str) and value.strip():
        return " ".join(value.split())
    if isinstance(value, list) and value and all(isinstance(part, str) for part in value):
        if len(value) >= 3 and os.path.basename(value[0]) in {"bash", "sh", "zsh"} and value[1] in {"-c", "-lc"}:
            inner = " ".join(value[2].split())
            if inner:
                return inner
        return " ".join(" ".join(value).split())
    return ""


def _tool_target(args):
    """The one argument worth showing next to the tool's name, flattened to a single line."""
    if not isinstance(args, dict):
        return ""
    for patch_key in ("patch", "input", "command", "diff"):
        raw_patch = args.get(patch_key)
        if isinstance(raw_patch, str) and "*** Begin Patch" in raw_patch:
            files, _ = _codex_patch_parse(raw_patch)
            if not files:
                files, _ = _omp_patch_parse(raw_patch)
            if files:
                return ", ".join(files[:3]) + (f" (+{len(files) - 3})" if len(files) > 3 else "")
    if isinstance(args.get("questions"), list):
        for item in args["questions"]:
            if isinstance(item, dict) and isinstance(item.get("question"), str) and item["question"].strip():
                return " ".join(item["question"].split())
    for key in TOOL_TARGET_KEYS:
        value = args.get(key)
        if key in ("command", "cmd"):
            cmd = _command_arg_text(value)
            if cmd:
                return cmd
        elif isinstance(value, str) and value.strip():
            return " ".join(value.split())
    try:
        return " ".join(json.dumps(args, ensure_ascii=False).split())
    except (TypeError, ValueError):
        return ""


def _tool_summary(block):
    name = block.get("name")
    name = name if isinstance(name, str) and name else "tool"
    detail = _tool_target(block.get("input"))
    return f"{name}({detail})" if detail else name


def _annotate_tool(turn, block):
    """Structured fields beside the one-line summary, so a client can render the call instead of
    re-parsing the sentence -- and so a file edit can be shown as a diff at all.

    `text` is left exactly as it was: the macOS, iOS, Windows and TUI clients render that string,
    and none of them knows about these fields.
    """
    name = block.get("name")
    turn["tool"] = name if isinstance(name, str) and name else "tool"
    args = block.get("input")
    target = _tool_target(args)
    if target:
        turn["target"] = target[:TOOL_TEXT_LIMIT]
    diff = _tool_diff(turn["tool"], args)
    if diff:
        turn["diff"], turn["added"], turn["removed"], clipped = diff
        if clipped:
            turn["diff_clipped"] = True


_OUTPUT_DETAIL_TOOLS = frozenset({
    "bash", "exec", "exec_command", "shell", "run_command", "run_shell_command", "local_shell_call",
    "commandexecution", "command_status", "write_stdin",
})


def _attach_tool_output(turn, body, is_error=False):
    """Keep multi-line command/error output expandable instead of discarding lines 2..N."""
    if not isinstance(body, str) or not body.strip() or turn.get("diff"):
        return
    tool = (turn.get("tool") or "").strip().lower()
    if not is_error and tool not in _OUTPUT_DETAIL_TOOLS:
        return
    cleaned, _ = clip(body, TOOL_OUTPUT_LIMIT)
    if not cleaned:
        return
    if "\n" in cleaned or len(cleaned) > 120:
        turn["output"] = cleaned


def _fold_tool_result(block, tool_turns, raw_output=None):
    """Attach a tool_result to the tool_use turn it answers instead of making it its own turn."""
    turn = tool_turns.get(block.get("tool_use_id"))
    if turn is None:
        return
    body = block.get("content")
    if isinstance(body, list):
        body = "\n".join(
            piece.get("text", "") for piece in body
            if isinstance(piece, dict) and piece.get("type") == "text"
        )
    if not isinstance(body, str):
        body = ""
    is_error = bool(block.get("is_error"))
    marker = "!" if is_error else "→"
    head = _first_line(body)
    if is_error:
        turn["error"] = True
        # Duplicated from `text` on purpose, and only on the failures: a client showing the reason
        # a call failed should not have to split the summary sentence back apart to find it.
        turn["result"] = head[:TOOL_TEXT_LIMIT]
    _attach_tool_output(turn, raw_output if isinstance(raw_output, str) else body, is_error=is_error)
    if not head and not is_error:
        return
    turn["text"], turn["truncated"] = clip(f"{turn['text']} {marker} {head or 'error'}", TOOL_TEXT_LIMIT)


def _parse_assistant(row, turns, tool_turns):
    message = row.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    if not isinstance(content, list):
        return
    role = "note" if row.get("isApiErrorMessage") else "assistant"
    for index, block in enumerate(content):
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text":
            text = block.get("text")
            if isinstance(text, str) and text.strip():
                turns.append(_turn(row, role, text, index))
        elif kind == "tool_use":
            turn = _turn(row, "tool", _tool_summary(block), index, limit=TOOL_TEXT_LIMIT)
            _annotate_tool(turn, block)
            turns.append(turn)
            tool_id = block.get("id")
            if isinstance(tool_id, str) and tool_id:
                tool_turns[tool_id] = turn
        # thinking / redacted_thinking: deliberately dropped -- it is not part of the conversation
        # a person is scrolling back through, and it is the bulk of the bytes.


def classify_user_text(text):
    """(role, text) for a string-content user row, or (None, "") when the row is not a turn.

    Claude wraps a lot of machinery in the user channel. Rows flagged isMeta are handled by the
    caller; these are the tagged envelopes that carry no flag.
    """
    stripped = text.strip()
    # A slash command. The tags come in either order (<command-message> can precede
    # <command-name>), so search rather than test the prefix.
    match = COMMAND_NAME_RE.search(stripped)
    if match:
        name = match.group(1).strip()
        args_match = COMMAND_ARGS_RE.search(stripped)
        args = args_match.group(1).strip() if args_match else ""
        rendered = f"{name} {args}".strip()
        return ("user", rendered) if rendered else (None, "")
    if stripped.startswith(("<local-command-stdout>", "<local-command-stderr>",
                            "<bash-stdout>", "<bash-stderr>")):
        body = SHELL_WRAP_RE.sub("", stripped).strip()
        return ("note", body) if body else (None, "")
    if stripped.startswith("<bash-input>"):
        body = SHELL_WRAP_RE.sub("", stripped).strip()
        return ("user", f"! {body}") if body else (None, "")
    if stripped.startswith("<task-notification>"):
        match = SUMMARY_RE.search(stripped)
        return "note", (match.group(1).strip() if match else "task notification")
    # Written for the model, never shown in the agent's own transcript view.
    if stripped.startswith(("<system-reminder>", "<local-command-caveat>")):
        return None, ""
    return "user", stripped


def _parse_user(row, turns, tool_turns):
    # isMeta marks an injected envelope -- a caveat block, an image placeholder, a skill body --
    # rather than something a person typed. Verified across 60 transcripts on this machine: every
    # isMeta user row was injected, and no real message carried the flag.
    if row.get("isMeta"):
        return
    message = row.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if row.get("isCompactSummary"):
        if isinstance(content, str) and content.strip():
            turns.append(_turn(row, "note", content, 0))
        return
    if isinstance(content, list):
        spoken = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_result":
                _fold_tool_result(block, tool_turns)
            elif block.get("type") == "text":
                piece = block.get("text")
                if isinstance(piece, str) and piece.strip():
                    spoken.append(piece)
        if spoken:
            # "[Request interrupted by user]" and friends arrive on this shape; the flag is what
            # tells them apart from a person typing.
            role = "note" if row.get("interruptedMessageId") else "user"
            turns.append(_turn(row, role, "\n".join(spoken), 0))
        return
    if not isinstance(content, str) or not content.strip():
        return
    role, text = classify_user_text(content)
    if role:
        turns.append(_turn(row, role, text, 0))


def _parse_system(row, turns):
    if row.get("subtype") not in {"compact_boundary", "away_summary"}:
        return
    content = row.get("content")
    if isinstance(content, str) and content.strip():
        turns.append(_turn(row, "note", content, 0))


def _norm_prompt(text):
    return " ".join(str(text or "").split())


def _claude_queue_content(raw_content):
    if isinstance(raw_content, str):
        return raw_content
    if isinstance(raw_content, list):
        pieces = [
            block.get("text") for block in raw_content
            if isinstance(block, dict) and block.get("type") == "text"
            and isinstance(block.get("text"), str) and block["text"].strip()
        ]
        return "\n".join(pieces)
    return ""


@dataclass
class _LocalParseState:
    harness: str
    inode: int = 0
    offset: int = 0
    committed_offset: int = 0
    mtime_ns: int = 0
    file_truncated: bool = False
    carry: bytes = b""
    turns: list = field(default_factory=list)
    tool_turns: dict = field(default_factory=dict)
    seen_rows: set = field(default_factory=set)
    queued: list = field(default_factory=list)
    title: str = ""
    pending_tools: list = field(default_factory=list)
    snapshot: tuple | None = None


def _assign_fallback_uuids(turns, start):
    for index in range(start, len(turns)):
        turn = turns[index]
        if not turn["uuid"] or turn["uuid"].startswith("#"):
            turn["uuid"] = f"turn-{index}"


def _feed_claude(lines, state):
    turns = state.turns
    tool_turns = state.tool_turns
    seen_rows = state.seen_rows
    queued = state.queued
    start = len(turns)
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            row = json.loads(raw)
        except ValueError:
            # A transcript being appended to has a torn last line. That is a normal state.
            continue
        if not isinstance(row, dict):
            continue
        if row.get("isSidechain"):
            continue  # subagent traffic, not this conversation
        # Real transcripts replay rows: one session here has 591 of 2602 rows written twice, same
        # uuid, same timestamp, same content (a resumed session re-appending what it loaded). The
        # uuid is the row's identity, so the second copy is a duplicate, not a second turn -- and
        # deduping here is also what keeps a turn id usable as a pagination cursor.
        row_uuid = row.get("uuid")
        if isinstance(row_uuid, str) and row_uuid:
            if row_uuid in seen_rows:
                continue
            seen_rows.add(row_uuid)
        row_type = row.get("type")
        if row_type == "assistant":
            _parse_assistant(row, turns, tool_turns)
        elif row_type == "user":
            before = len(turns)
            _parse_user(row, turns, tool_turns)
            if queued and len(turns) > before:
                for added in turns[before:]:
                    if added["role"] == "user" and queued and _norm_prompt(added["text"]) == queued[0]["norm"]:
                        queued.pop(0)
        elif row_type == "system":
            _parse_system(row, turns)
        elif row_type == "queue-operation":
            op = row.get("operation")
            if op == "enqueue":
                text = _claude_queue_content(row.get("content"))
                role, cleaned = classify_user_text(text) if text.strip() else (None, "")
                if role == "user" and cleaned:
                    queued.append({
                        "delivery_id": row.get("deliveryId") or "",
                        "command_uuid": row.get("commandUuid") or "",
                        "text": cleaned,
                        "norm": _norm_prompt(cleaned),
                        "ts": row.get("timestamp") or "",
                    })
            elif op == "dequeue":
                if queued:
                    queued.pop(0)
            elif op == "remove" and queued:
                delivery_id = row.get("deliveryId") or ""
                command_uuid = row.get("commandUuid") or ""
                text = _claude_queue_content(row.get("content"))
                role, cleaned = classify_user_text(text) if text.strip() else (None, "")
                norm = _norm_prompt(cleaned) if role == "user" and cleaned else ""
                match = next((
                    i for i, item in enumerate(queued)
                    if (delivery_id and item["delivery_id"] == delivery_id)
                    or (command_uuid and item["command_uuid"] == command_uuid)
                    or (norm and item["norm"] == norm)
                ), None)
                if match is not None:
                    queued.pop(match)
                elif not delivery_id and not command_uuid and not text.strip():
                    queued.pop(0)
        elif row_type == "ai-title":
            candidate = row.get("aiTitle")
            if isinstance(candidate, str) and candidate.strip():
                state.title = candidate.strip()
    _assign_fallback_uuids(turns, start)
    state.snapshot = None


def _finalize_claude(state):
    turns = [dict(turn) for turn in state.turns]
    for q_idx, item in enumerate(state.queued):
        digest = hashlib.sha256(f"{q_idx}:{item['ts']}:{item['text']}".encode()).hexdigest()[:12]
        turn = _turn({"uuid": f"queued-{digest}", "timestamp": item["ts"]}, "user", item["text"], 0)
        turn["queued"] = True
        turns.append(turn)
    return turns, state.title


def parse_claude(lines):
    """(turns, title) from an iterable of JSONL lines. Oldest first."""
    state = _LocalParseState(harness="claude")
    _feed_claude(lines, state)
    return _finalize_claude(state)


# ---------------------------------------------------------------------------- codex parser
#
# Codex rollouts carry both response_item and event_msg rows for the same conversation. Read
# only the canonical response items: message text, function/custom tool calls and their results.
# Session metadata, developer/system messages, reasoning and streaming events are not turns.

CODEX_EXIT_CODE_RE = re.compile(r"(?:Process exited with code|Exit code:)\s*(-?\d+)")
CODEX_META_LINE_RE = re.compile(
    r"^(?:Chunk ID:|Wall time:|Process exited with code\s+-?\d+|Exit code:\s*-?\d+|Original token count:|Output:)\s*$"
    r"|^(?:Chunk ID:|Wall time:|Original token count:)\s+"
)
CODEX_INJECTED_PREFIXES = (
    "# AGENTS.md instructions",
    "<environment_context>",
    "<permissions instructions>",
    "<collaboration_mode>",
    "<user_instructions>",
    "<skill>",
    "<external_codex_apps_open_page>",
)
CODEX_IMAGE_TAG_RE = re.compile(r"</?image(?:\s+[^>]*)?>", re.IGNORECASE)
CODEX_QUESTION_REPLY_RE = re.compile(
    r"^<send_user_message_question_reply[^>]*>\s*(.*?)\s*</send_user_message_question_reply>$",
    re.S,
)


def _codex_text(content):
    if not isinstance(content, list):
        return ""
    return "\n".join(block["text"] for block in content
                     if isinstance(block, dict) and block.get("type") in ("input_text", "output_text")
                     and isinstance(block.get("text"), str) and block["text"].strip())


def _classify_codex_user_text(text):
    """Filter Codex harness-injected user envelopes so only real human turns become user bubbles."""
    stripped = text.strip()
    if not stripped:
        return None, ""
    if stripped.startswith(CODEX_INJECTED_PREFIXES):
        return None, ""
    if stripped.startswith("<turn_aborted>"):
        return "note", "Turn interrupted"
    reply_match = CODEX_QUESTION_REPLY_RE.match(stripped)
    if reply_match:
        inner = reply_match.group(1).strip()
        return ("user", inner) if inner else (None, "")
    # Bare <image ...> / </image> tags wrap attached images in Codex input blocks; strip them.
    if stripped.startswith(("<image", "</image>")):
        cleaned = CODEX_IMAGE_TAG_RE.sub("", stripped).strip()
        return ("user", cleaned) if cleaned else (None, "")
    return "user", stripped


def _codex_output_head(text):
    if not isinstance(text, str):
        return ""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or CODEX_META_LINE_RE.match(stripped):
            continue
        return stripped
    return ""


def _codex_output_body(text):
    if not isinstance(text, str):
        return ""
    lines = text.splitlines()
    start = 0
    while start < len(lines):
        stripped = lines[start].strip()
        if not stripped or CODEX_META_LINE_RE.match(stripped):
            start += 1
            continue
        break
    return "\n".join(lines[start:]).strip()


def _codex_tool_result(payload, tool_turns):
    call_id = payload.get("call_id")
    if not isinstance(call_id, str) or call_id not in tool_turns:
        return
    output = payload.get("output")
    if isinstance(output, str):
        try:
            decoded = json.loads(output)
        except ValueError:
            decoded = None
        # Older shell tools wrap the output and exit code in a JSON string.
        if isinstance(decoded, dict) and isinstance(decoded.get("output"), str):
            output = decoded
    failed = False
    exit_code = None
    if isinstance(output, dict):
        metadata = output.get("metadata")
        exit_code = metadata.get("exit_code") if isinstance(metadata, dict) else None
        failed = isinstance(exit_code, int) and exit_code != 0
        output = output.get("output")
    if isinstance(output, list):
        output = _codex_text(output)
    clean_body = ""
    if isinstance(output, str):
        if not failed:
            match = CODEX_EXIT_CODE_RE.search(output[:400])
            if match:
                exit_code = int(match.group(1))
                failed = exit_code != 0
        clean_body = _codex_output_body(output)
        head = _codex_output_head(output)
        output = head if head else (f"exit code {exit_code}" if failed and exit_code is not None else "")
    _fold_tool_result({"tool_use_id": call_id, "content": output, "is_error": failed},
                      tool_turns, raw_output=clean_body)


def _codex_timestamp_ms(ms):
    try:
        ms = int(ms)
    except (TypeError, ValueError):
        return ""
    at = datetime.fromtimestamp(ms / 1000, timezone.utc)
    return at.strftime("%Y-%m-%dT%H:%M:%S") + f".{ms % 1000:03d}Z"


def _feed_codex(lines, state):
    turns = state.turns
    tool_turns = state.tool_turns
    seen_rows = state.seen_rows
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            row = json.loads(raw)
        except ValueError:
            continue  # a live rollout can end with a partially written row
        if not isinstance(row, dict):
            continue
        row_type = row.get("type")
        if row_type == "compacted":
            key = hashlib.sha256(raw.encode()).hexdigest()
            if key not in seen_rows:
                seen_rows.add(key)
                turns.append(_turn({"uuid": key, "timestamp": row.get("timestamp")},
                                   "note", "Compacted conversation", 0))
            continue
        if row_type != "response_item":
            continue
        payload = row.get("payload")
        if not isinstance(payload, dict):
            continue
        item_id = payload.get("id")
        # Older rollouts have no item ids. Hash the row, not its index: a tail read or an append
        # must not renumber existing pagination cursors. Replayed response items are deduped too.
        key = item_id if isinstance(item_id, str) and item_id else hashlib.sha256(raw.encode()).hexdigest()
        if key in seen_rows:
            continue
        seen_rows.add(key)
        turn_row = {"uuid": key, "timestamp": row.get("timestamp")}
        kind = payload.get("type")
        if kind == "message":
            role = payload.get("role")
            if role not in ("user", "assistant") or payload.get("channel") == "analysis":
                continue
            text = _codex_text(payload.get("content"))
            if not text:
                continue
            if role == "user":
                role, text = _classify_codex_user_text(text)
                if not role or not text:
                    continue
            turns.append(_turn(turn_row, role, text, 0))
        elif kind in ("function_call", "custom_tool_call"):
            name = payload.get("name")
            name = name if isinstance(name, str) and name else "tool"
            if kind == "function_call":
                args = _pi_tool_args(payload)
            else:
                raw_input = payload.get("input") if isinstance(payload.get("input"), str) else ""
                args = {"patch": raw_input} if name == "apply_patch" else {"command": raw_input}
            block = {"name": name, "input": args}
            turn = _turn(turn_row, "tool", _tool_summary(block), 0, limit=TOOL_TEXT_LIMIT)
            _annotate_tool(turn, block)
            turns.append(turn)
            call_id = payload.get("call_id")
            if isinstance(call_id, str) and call_id:
                tool_turns[call_id] = turn
        elif kind == "local_shell_call":
            action = payload.get("action") if isinstance(payload.get("action"), dict) else {}
            cmd = action.get("command") or payload.get("command") or ""
            block = {"name": "shell", "input": {"command": cmd}}
            turn = _turn(turn_row, "tool", _tool_summary(block), 0, limit=TOOL_TEXT_LIMIT)
            _annotate_tool(turn, block)
            turns.append(turn)
            call_id = payload.get("call_id")
            if isinstance(call_id, str) and call_id:
                tool_turns[call_id] = turn
        elif kind == "web_search_call":
            action = payload.get("action") if isinstance(payload.get("action"), dict) else {}
            query = action.get("query") or payload.get("query") or ""
            block = {"name": "web_search", "input": {"query": query}}
            turn = _turn(turn_row, "tool", _tool_summary(block), 0, limit=TOOL_TEXT_LIMIT)
            _annotate_tool(turn, block)
            turns.append(turn)
        elif kind in ("function_call_output", "custom_tool_call_output"):
            _codex_tool_result(payload, tool_turns)
    state.snapshot = None


def _finalize_codex(state):
    return [dict(turn) for turn in state.turns], state.title


def parse_codex(lines):
    """(turns, title) from a Codex rollout JSONL, without duplicating its event stream."""
    state = _LocalParseState(harness="codex")
    _feed_codex(lines, state)
    return _finalize_codex(state)


def _codex_home_for_roots(roots=None):
    """Derive CODEX_HOME only when a configured root is `<home>/sessions`, keeping test roots isolated."""
    for root in (roots if roots is not None else CODEX_ROOTS):
        real = os.path.realpath(os.path.expanduser(root))
        if os.path.basename(real) == "sessions":
            home = os.path.dirname(real)
            if os.path.isdir(home):
                return home
    return None


def _sqlite_ro(path):
    return closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=0.4))


def _codex_local_title(session_value, codex_home):
    if not codex_home:
        return ""
    index_path = os.path.join(codex_home, "session_index.jsonl")
    if os.path.isfile(index_path):
        try:
            with open(index_path, encoding="utf-8", errors="replace") as handle:
                title = ""
                for raw in handle:
                    if session_value not in raw:
                        continue
                    try:
                        row = json.loads(raw)
                    except ValueError:
                        continue
                    if isinstance(row, dict) and row.get("id") == session_value:
                        candidate = row.get("thread_name") or row.get("title") or ""
                        if isinstance(candidate, str) and candidate.strip():
                            title = candidate.strip()
                if title:
                    return title
        except OSError:
            pass
    state_db = os.path.join(codex_home, "state_5.sqlite")
    if os.path.isfile(state_db):
        try:
            with _sqlite_ro(state_db) as conn:
                row = conn.execute(
                    "SELECT name, title FROM threads WHERE id = ? LIMIT 1", (session_value,)
                ).fetchone()
            if row:
                for candidate in row:
                    if isinstance(candidate, str) and candidate.strip():
                        return _first_line(candidate)[:120]
        except (sqlite3.Error, OSError):
            pass
    return ""


def _codex_queue_text(payload):
    if isinstance(payload, str):
        return payload.strip()
    if not isinstance(payload, dict):
        return ""
    for key in ("text", "prompt", "message"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for key in ("input", "content", "items"):
        val = payload.get(key)
        if isinstance(val, list):
            parts = []
            for item in val:
                if isinstance(item, str) and item.strip():
                    parts.append(item.strip())
                elif isinstance(item, dict):
                    t = item.get("text")
                    if isinstance(t, str) and t.strip():
                        parts.append(t.strip())
            if parts:
                return "\n".join(parts)
    return ""


def _codex_queued_turns(session_value, codex_home):
    if not codex_home:
        return []
    queue_db = os.path.join(codex_home, "queue_1.sqlite")
    if not os.path.isfile(queue_db):
        return []
    try:
        with _sqlite_ro(queue_db) as conn:
            rows = conn.execute(
                "SELECT id, payload_json, created_at_ms FROM queued_items "
                "WHERE thread_id = ? ORDER BY queue_order ASC, created_at_ms ASC",
                (session_value,),
            ).fetchall()
    except (sqlite3.Error, OSError):
        return []
    turns = []
    for row_id, payload_json, created_ms in rows:
        try:
            payload = json.loads(payload_json) if isinstance(payload_json, str) else payload_json
        except ValueError:
            payload = payload_json
        raw_text = _codex_queue_text(payload)
        role, cleaned = _classify_codex_user_text(raw_text)
        if role != "user" or not cleaned:
            continue
        turn = _turn(
            {"uuid": f"codex-queued-{row_id}", "timestamp": _codex_timestamp_ms(created_ms)},
            "user", cleaned, 0,
        )
        turn["queued"] = True
        turns.append(turn)
    return turns


def _filter_materialized_codex_queue(turns, queued):
    """Drop stale queue_1.sqlite entries already materialized in the rollout at >= created_at."""
    if not queued:
        return []
    materialized = [
        (idx, re.sub(r"\s+", " ", (t.get("text") or "").strip()), (t.get("ts") or "")[:19])
        for idx, t in enumerate(turns)
        if t.get("role") == "user" and not t.get("queued")
    ]
    used = set()
    remaining = []
    for item in queued:
        norm = re.sub(r"\s+", " ", (item.get("text") or "").strip())
        q_ts = (item.get("ts") or "")[:19]
        matched = None
        for idx, u_norm, u_ts in materialized:
            if idx in used or u_norm != norm:
                continue
            if q_ts and u_ts and u_ts < q_ts:
                continue
            matched = idx
            break
        if matched is not None:
            used.add(matched)
            continue
        remaining.append(item)
    return remaining


def _codex_sqlite_turns(session_value, codex_home):
    """Read projected Codex turns from `thread_history_1.sqlite` when rollout JSONL is absent."""
    if not codex_home:
        return None
    hist_db = os.path.join(codex_home, "thread_history_1.sqlite")
    if not os.path.isfile(hist_db):
        return None
    try:
        with _sqlite_ro(hist_db) as conn:
            rows = conn.execute(
                "SELECT item_id, item_type, created_at_ms, item_json FROM thread_items "
                "WHERE thread_id = ? ORDER BY rollout_ordinal ASC",
                (session_value,),
            ).fetchall()
    except (sqlite3.Error, OSError):
        return None
    if not rows:
        return None
    turns = []
    for item_id, item_type, created_ms, item_json in rows:
        try:
            item = json.loads(item_json)
        except (ValueError, TypeError):
            continue
        if not isinstance(item, dict):
            continue
        turn_row = {"uuid": str(item_id), "timestamp": _codex_timestamp_ms(created_ms)}
        if item_type == "userMessage":
            raw = _codex_queue_text({"content": item.get("content")})
            role, cleaned = _classify_codex_user_text(raw)
            if role and cleaned:
                turns.append(_turn(turn_row, role, cleaned, 0))
        elif item_type == "agentMessage":
            text = item.get("text")
            if isinstance(text, str) and text.strip():
                turns.append(_turn(turn_row, "assistant", text, 0))
        elif item_type == "plan":
            text = item.get("text")
            if isinstance(text, str) and text.strip():
                turns.append(_turn(turn_row, "assistant", text, 0))
        elif item_type == "commandExecution":
            cmd = _command_arg_text(item.get("command"))
            block = {"name": "exec", "input": {"command": cmd}}
            turn = _turn(turn_row, "tool", _tool_summary(block), 0, limit=TOOL_TEXT_LIMIT)
            _annotate_tool(turn, block)
            exit_code = item.get("exitCode")
            failed = isinstance(exit_code, int) and exit_code != 0
            raw_out = item.get("aggregatedOutput") or ""
            out = _codex_output_head(raw_out)
            if failed:
                reason = out or f"exit code {exit_code}"
                turn["error"] = True
                turn["result"] = reason[:TOOL_TEXT_LIMIT]
                turn["text"], turn["truncated"] = clip(f"{turn['text']} ! {reason}", TOOL_TEXT_LIMIT)
            elif out:
                turn["text"], turn["truncated"] = clip(f"{turn['text']} \u2192 {out}", TOOL_TEXT_LIMIT)
            _attach_tool_output(turn, _codex_output_body(raw_out), is_error=failed)
            turns.append(turn)
        elif item_type == "fileChange":
            changes = item.get("changes") if isinstance(item.get("changes"), list) else []
            for idx, change in enumerate(changes):
                if not isinstance(change, dict):
                    continue
                path = change.get("path") if isinstance(change.get("path"), str) else ""
                diff_lines = _unified_diff_lines(change.get("diff") or "")
                summary = f"apply_patch({path})" if path else "apply_patch"
                turn = _turn(turn_row, "tool", summary, idx, limit=TOOL_TEXT_LIMIT)
                turn["tool"] = "apply_patch"
                if path:
                    turn["target"] = path[:TOOL_TEXT_LIMIT]
                diff = _clip_diff_lines(diff_lines)
                if diff:
                    turn["diff"], turn["added"], turn["removed"], clipped = diff
                    if clipped:
                        turn["diff_clipped"] = True
                if item.get("status") == "failed":
                    turn["error"] = True
                turns.append(turn)
        elif item_type == "mcpToolCall":
            server = item.get("server") or ""
            tool_name = item.get("tool") or "mcp"
            name = f"{server}:{tool_name}" if server else tool_name
            args = item.get("arguments") if isinstance(item.get("arguments"), dict) else {}
            block = {"name": name, "input": args}
            turn = _turn(turn_row, "tool", _tool_summary(block), 0, limit=TOOL_TEXT_LIMIT)
            _annotate_tool(turn, block)
            if item.get("error") or item.get("status") == "failed":
                turn["error"] = True
                err = item.get("error")
                turn["result"] = (str(err) if err else "error")[:TOOL_TEXT_LIMIT]
            turns.append(turn)
        elif item_type == "webSearch":
            query = item.get("query") or ""
            block = {"name": "web_search", "input": {"query": query}}
            turn = _turn(turn_row, "tool", _tool_summary(block), 0, limit=TOOL_TEXT_LIMIT)
            _annotate_tool(turn, block)
            turns.append(turn)
        elif item_type == "contextCompaction":
            turns.append(_turn(turn_row, "note", "Compacted conversation", 0))
    return turns, _codex_local_title(session_value, codex_home), False


def locate_codex(session_value, roots=None):
    """Find a dated (or older flat/archived) rollout by validated session UUID, never by pane cwd."""
    active_roots = roots if roots is not None else CODEX_ROOTS
    search_roots = []
    for root in active_roots:
        real_root = os.path.realpath(os.path.expanduser(root))
        search_roots.append(real_root)
        if os.path.basename(real_root) == "sessions":
            archived = os.path.join(os.path.dirname(real_root), "archived_sessions")
            if os.path.isdir(archived):
                search_roots.append(os.path.realpath(archived))
    for root in search_roots:
        for prefix in (os.path.join("*", "*", "*"), ""):
            pattern = os.path.join(glob.escape(root), prefix, f"rollout-*-{session_value}.jsonl")
            for path in sorted(glob.glob(pattern)):
                real = os.path.realpath(path)
                if os.path.commonpath([root, real]) == root and os.path.isfile(real):
                    return real
    return None


# ---------------------------------------------------------------------------- pi parser
#
# pi's JSONL is an event stream: one row per `type`, and a conversation turn is a
# `type:"message"` row carrying a nested `message` with `role` and a content block list.
# Block kinds differ from claude's: `text`, `thinking`, `toolCall` (name+arguments, arguments a
# JSON string), and `toolResult` arrives as its own `role:"toolResult"` message rather than
# folded into a user row. Everything else (session, model_change, custom) is not a turn.

def _pi_content_blocks(row):
    message = row.get("message")
    if not isinstance(message, dict):
        return None, []
    content = message.get("content")
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    if not isinstance(content, list):
        return message.get("role"), []
    return message.get("role"), content


def _pi_tool_args(block):
    """pi stores toolCall arguments as a JSON string; hand back a dict for _tool_target."""
    args = block.get("arguments")
    if isinstance(args, dict):
        return args
    if isinstance(args, str):
        try:
            parsed = json.loads(args)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return {}


def _feed_pi(lines, state):
    turns = state.turns
    tool_turns = state.tool_turns
    seen_rows = state.seen_rows
    start = len(turns)
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            row = json.loads(raw)
        except ValueError:
            continue  # torn last line while the file is being appended to
        if not isinstance(row, dict):
            continue
        if row.get("type") in {"title", "session"} and isinstance(row.get("title"), str) and row["title"].strip():
            state.title = row["title"].strip()
            continue
        if row.get("type") != "message":
            continue
        row_id = row.get("id")
        if isinstance(row_id, str) and row_id:
            if row_id in seen_rows:
                continue
            seen_rows.add(row_id)
        # pi rows key their id under "id"; _turn reads "uuid". Alias it so turn ids stay usable
        # as pagination cursors, exactly like claude's uuid.
        if "uuid" not in row and isinstance(row_id, str):
            row["uuid"] = row_id
        role, content = _pi_content_blocks(row)
        if role == "user":
            spoken = [b.get("text") for b in content
                      if isinstance(b, dict) and b.get("type") == "text"
                      and isinstance(b.get("text"), str) and b.get("text").strip()]
            if spoken:
                turns.append(_turn(row, "user", "\n".join(spoken), 0))
        elif role == "assistant":
            for index, block in enumerate(content):
                if not isinstance(block, dict):
                    continue
                kind = block.get("type")
                if kind == "text":
                    text = block.get("text")
                    if isinstance(text, str) and text.strip():
                        turns.append(_turn(row, "assistant", text, index))
                elif kind == "toolCall":
                    args = _pi_tool_args(block)
                    name = block.get("name")
                    name = name if isinstance(name, str) and name else "tool"
                    detail = _tool_target(args)
                    summary = f"{name}({detail})" if detail else name
                    turn = _turn(row, "tool", summary, index, limit=TOOL_TEXT_LIMIT)
                    turn["tool"] = name
                    if detail:
                        turn["target"] = detail[:TOOL_TEXT_LIMIT]
                    diff = _tool_diff(name, args)
                    if diff:
                        turn["diff"], turn["added"], turn["removed"], clipped = diff
                        if clipped:
                            turn["diff_clipped"] = True
                    turns.append(turn)
                    tool_id = block.get("id")
                    if isinstance(tool_id, str) and tool_id:
                        tool_turns[tool_id] = turn
                # thinking: dropped, same as claude -- bulk of the bytes, not the conversation.
        elif role == "toolResult":
            message = row["message"]
            tool_call_id = message.get("toolCallId") or row.get("toolCallId")
            turn = tool_turns.get(tool_call_id)
            details = message.get("details")
            # OMP's toolResult.details holds the resolved diff after applying the patch, which is
            # more accurate than any fallback extracted from the patch input alone.
            if turn is not None and isinstance(details, dict):
                diff = _clip_diff_lines(_omp_details_diff_lines(details))
                if diff:
                    turn["diff"], turn["added"], turn["removed"], clipped = diff
                    if clipped:
                        turn["diff_clipped"] = True
                    else:
                        turn.pop("diff_clipped", None)
            _fold_tool_result({
                "tool_use_id": tool_call_id,
                "content": content,
                "is_error": message.get("isError") is True,
            }, tool_turns)
    _assign_fallback_uuids(turns, start)
    state.snapshot = None


def _finalize_pi(state):
    return [dict(turn) for turn in state.turns], state.title


def parse_pi(lines):
    """(turns, title) from pi's JSONL. Oldest first, same turn shape as parse_claude."""
    state = _LocalParseState(harness="pi")
    _feed_pi(lines, state)
    return _finalize_pi(state)


def locate_pi(path_value, roots=None):
    """pi hands over an absolute path; return it only if it sits inside a configured root.

    The value comes from herdr, not a client, but a containment check is cheap insurance against
    a path ref ever pointing outside the sessions tree.
    """
    if not isinstance(path_value, str) or not path_value:
        return None
    real = os.path.realpath(path_value)
    for root in (roots if roots is not None else PI_ROOTS):
        root_real = os.path.realpath(os.path.expanduser(root))
        if real == root_real or real.startswith(root_real + os.sep):
            return real if os.path.isfile(real) else None
    return None


def locate_omp(path_value, roots=None):
    """omp hands over an absolute path under ~/.omp/agent/sessions; containment-checked like pi."""
    return locate_pi(path_value, roots=roots if roots is not None else OMP_ROOTS)


# ---------------------------------------------------------------------------- kimi parser
#
# kimi-code's wire.jsonl is an event stream, and the same conversation arrives on three of its
# channels: `agent.message.appended` carries each finished message (role user/assistant/tool),
# `context.append_message` repeats the typed prompts and adds the machinery's injections, and
# `context.append_loop_event` is the streaming trace the finished message supersedes. Only the
# first is read, so nothing is counted twice. Message shapes measured across the 105 sessions on
# this machine:
#
#   user       -> content is text blocks; meta.source "input" is a person typing, "notify" is the
#                 background-task channel (a cron fire, a finished watcher) and reads as a note.
#   assistant  -> content is `think` + `text` blocks (think dropped, same policy as the others);
#                 toolCalls carry {id, name, arguments} with arguments a JSON string like pi's.
#   tool       -> a tool RESULT, one message per call, linked by toolCallId; content is text and
#                 image_url blocks, and the images are base64 in the row -- text only, ever.


def _kimi_timestamp(row):
    """kimi stamps rows in epoch milliseconds; every other harness and every client speaks ISO."""
    try:
        ms = int(row.get("time"))
    except (TypeError, ValueError):
        return ""
    at = datetime.fromtimestamp(ms / 1000, timezone.utc)
    return at.strftime("%Y-%m-%dT%H:%M:%S") + f".{ms % 1000:03d}Z"


def _kimi_blocks(message):
    blocks = message.get("content")
    if isinstance(blocks, str):
        return [{"type": "text", "text": blocks}]
    return blocks if isinstance(blocks, list) else []


def _kimi_spoken(blocks):
    """The text blocks' texts joined, or "" -- think and image_url never contribute."""
    pieces = [block.get("text") for block in blocks
              if isinstance(block, dict) and block.get("type") == "text"
              and isinstance(block.get("text"), str) and block.get("text").strip()]
    return "\n".join(pieces)


def _feed_kimi(lines, state):
    turns = state.turns
    tool_turns = state.tool_turns
    start = len(turns)
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            row = json.loads(raw)
        except ValueError:
            continue  # torn last line while the file is being appended to
        if not isinstance(row, dict) or row.get("type") != "agent.message.appended":
            continue
        outer = row.get("message")
        message = outer.get("message") if isinstance(outer, dict) else None
        if not isinstance(message, dict):
            continue
        # _turn reads uuid and timestamp off the row; kimi rows carry neither, but they do carry
        # epoch-ms `time`, which becomes the timestamp every client already renders.
        row = {"timestamp": _kimi_timestamp(row)}
        role = message.get("role")
        blocks = _kimi_blocks(message)
        if role == "user":
            spoken = _kimi_spoken(blocks)
            if not spoken:
                continue
            source = (outer.get("meta") or {}).get("source") if isinstance(outer, dict) else None
            turns.append(_turn(row, "note" if source == "notify" else "user", spoken, 0))
        elif role == "assistant":
            for index, block in enumerate(blocks):
                if not isinstance(block, dict) or block.get("type") != "text":
                    continue
                text = block.get("text")
                if isinstance(text, str) and text.strip():
                    turns.append(_turn(row, "assistant", text, index))
            for call in message.get("toolCalls") or []:
                if not isinstance(call, dict):
                    continue
                name = call.get("name")
                name = name if isinstance(name, str) and name else "tool"
                args = _pi_tool_args(call)  # kimi stores arguments as a JSON string too
                detail = _tool_target(args)
                summary = f"{name}({detail})" if detail else name
                turn = _turn(row, "tool", summary, 0, limit=TOOL_TEXT_LIMIT)
                _annotate_tool(turn, {"name": name, "input": args})
                turns.append(turn)
                call_id = call.get("id")
                if isinstance(call_id, str) and call_id:
                    tool_turns[call_id] = turn
        elif role == "tool":
            turn = tool_turns.get(message.get("toolCallId"))
            head = _first_line(_kimi_spoken(blocks))
            if turn is not None and head:
                turn["text"], turn["truncated"] = clip(
                    f"{turn['text']} \u2192 {head}", TOOL_TEXT_LIMIT)
    _assign_fallback_uuids(turns, start)
    state.snapshot = None


def _finalize_kimi(state):
    return [dict(turn) for turn in state.turns], ""


def parse_kimi(lines):
    """(turns, title) from kimi-code's wire.jsonl. Oldest first, same turn shape as parse_claude."""
    state = _LocalParseState(harness="kimi")
    _feed_kimi(lines, state)
    return _finalize_kimi(state)


def locate_kimi(session_value, roots=None):
    """The wire.jsonl for a `session_<uuid>` ref, or None.

    A glob on the leaf name rather than a derived path: the workspace directory in the middle
    (`wd_<slug>_<hash>`) is keyed to the cwd kimi started in, which the pane's shell may have
    left, exactly like claude's project directory. The value is SESSION_ID_RE-validated before it
    gets here, so the pattern cannot be steered out of a root.
    """
    for root in (roots if roots is not None else KIMI_ROOTS):
        matches = sorted(glob.glob(
            os.path.join(os.path.expanduser(root), "*", session_value, "agents", "main", "wire.jsonl")))
        if matches:
            return matches[0]
    return None


# ---------------------------------------------------------------------------- antigravity (agy) parser
#
# Antigravity CLI writes append-only step JSONL under
# `~/.gemini/antigravity-cli/brain/<uuid>/.system_generated/logs/transcript_full.jsonl`
# (with a truncated sibling `transcript.jsonl`). Tool calls carry no call_id; results arrive as
# the immediately following `MODEL`/`GENERIC` rows in positional order. Subagents write their own
# folder starting with a `SYSTEM_MESSAGE` naming `sender=<parent-uuid>`, so `locate_agy` walks
# back to the top-level conversation when a hook temporarily reports a subagent id.

AGY_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)
AGY_USER_META_RE = re.compile(
    r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>.*?</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>",
    re.S,
)
AGY_SENDER_RE = re.compile(
    r"\bsender=([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\b"
)
AGY_TARGET_KEYS = (
    "CommandLine", "Path", "TargetFile", "AbsolutePath", "DirectoryPath",
    "Query", "Url", "Prompt", "toolSummary", "Description", "Pattern",
    *TOOL_TARGET_KEYS,
)


def _agy_decode_compact_args(args):
    """Compact `transcript.jsonl` JSON-encodes every arg value as a string; unwrap those safely."""
    if not isinstance(args, dict) or not args:
        return {}
    if not all(isinstance(v, str) for v in args.values()):
        return args
    if not any(len(v) >= 2 and v[0] == '"' and v[-1] == '"' for v in args.values()):
        return args
    decoded = {}
    for key, value in args.items():
        try:
            decoded[key] = json.loads(value)
        except ValueError:
            decoded[key] = value
    return decoded


def _agy_tool_target(name, args):
    if not isinstance(args, dict):
        return ""
    if name == "ask_question" and isinstance(args.get("questions"), list):
        for item in args["questions"]:
            if isinstance(item, dict) and isinstance(item.get("question"), str) and item["question"].strip():
                return " ".join(item["question"].split())
    for key in AGY_TARGET_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return " ".join(value.split())
    return _tool_target(args)


def _agy_user_text(content):
    if not isinstance(content, str):
        return ""
    match = AGY_USER_REQUEST_RE.search(content)
    if match:
        return match.group(1).strip()
    return AGY_USER_META_RE.sub("", content).strip()


def _agy_generic_head(content):
    if not isinstance(content, str):
        return ""
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(("Created At:", "Completed At:")):
            continue
        return stripped
    return ""


def _feed_agy(lines, state):
    turns = state.turns
    pending_tools = state.pending_tools
    seen_steps = state.seen_rows
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            row = json.loads(raw)
        except ValueError:
            continue  # torn tail line while appending
        if not isinstance(row, dict):
            continue
        step = row.get("step_index")
        if type(step) is int:
            if step in seen_steps:
                continue
            seen_steps.add(step)
            row_id = f"step-{step}"
        else:
            row_id = hashlib.sha256(raw.encode()).hexdigest()[:16]
        turn_row = {"uuid": row_id, "timestamp": row.get("created_at") or ""}
        row_type = row.get("type")
        source = row.get("source")
        if row_type == "USER_INPUT":
            pending_tools.clear()
            text = _agy_user_text(row.get("content"))
            if text:
                turns.append(_turn(turn_row, "user", text, 0))
        elif row_type == "PLANNER_RESPONSE":
            pending_tools.clear()
            content = row.get("content")
            if isinstance(content, str) and content.strip():
                turns.append(_turn(turn_row, "assistant", content, 0))
            for index, call in enumerate(row.get("tool_calls") or [], start=1):
                if not isinstance(call, dict):
                    continue
                name = call.get("name")
                name = name if isinstance(name, str) and name else "tool"
                args = _agy_decode_compact_args(call.get("args"))
                detail = _agy_tool_target(name, args)
                summary = f"{name}({detail})" if detail else name
                turn = _turn(turn_row, "tool", summary, index, limit=TOOL_TEXT_LIMIT)
                turn["tool"] = name
                if detail:
                    turn["target"] = detail[:TOOL_TEXT_LIMIT]
                diff = _tool_diff(name, args)
                if diff:
                    turn["diff"], turn["added"], turn["removed"], clipped = diff
                    if clipped:
                        turn["diff_clipped"] = True
                turns.append(turn)
                pending_tools.append(turn)
        elif row_type == "GENERIC" and source == "MODEL":
            if not pending_tools:
                continue
            turn = pending_tools.pop(0)
            err_field = row.get("error") if isinstance(row.get("error"), str) else ""
            is_error = row.get("status") == "ERROR" or bool(err_field)
            raw_content = row.get("content") if isinstance(row.get("content"), str) else ""
            head = _agy_generic_head(raw_content)
            if is_error:
                reason = _first_line(err_field) or head or "error"
                turn["error"] = True
                turn["result"] = reason[:TOOL_TEXT_LIMIT]
                turn["text"], turn["truncated"] = clip(f"{turn['text']} ! {reason}", TOOL_TEXT_LIMIT)
            elif head:
                turn["text"], turn["truncated"] = clip(f"{turn['text']} \u2192 {head}", TOOL_TEXT_LIMIT)
            _attach_tool_output(turn, err_field or raw_content, is_error=is_error)
        elif row_type == "ERROR_MESSAGE":
            err = row.get("error") or row.get("content") or ""
            if isinstance(err, str) and err.strip():
                turns.append(_turn(turn_row, "note", err, 0))
        elif row_type == "CHECKPOINT":
            turns.append(_turn(turn_row, "note", "Compacted conversation", 0))
    state.snapshot = None


def _finalize_agy(state):
    return [dict(turn) for turn in state.turns], ""


def parse_agy(lines):
    """(turns, title) from Antigravity CLI's transcript_full.jsonl (or transcript.jsonl)."""
    state = _LocalParseState(harness="agy")
    _feed_agy(lines, state)
    return _finalize_agy(state)


def _agy_transcript_file(session_value, roots):
    cid = session_value.lower()
    for root in roots:
        root_real = os.path.realpath(os.path.expanduser(root))
        for filename in ("transcript_full.jsonl", "transcript.jsonl"):
            candidate = os.path.join(root_real, cid, ".system_generated", "logs", filename)
            real = os.path.realpath(candidate)
            if os.path.commonpath([root_real, real]) == root_real and os.path.isfile(real):
                return real
    return None


def _agy_subagent_parent(path):
    """Return parent conversation UUID if `path` starts as a subagent transcript, else None."""
    try:
        with open(path, "rb") as handle:
            head = handle.read(32 * 1024)
    except OSError:
        return None
    parent = None
    for raw in head.decode("utf-8", "replace").splitlines()[:4]:
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        if row.get("type") == "USER_INPUT":
            return None
        if row.get("type") == "SYSTEM_MESSAGE" and parent is None:
            match = AGY_SENDER_RE.search(row.get("content") or "")
            if match:
                parent = match.group(1).lower()
    return parent


def _agy_presence_lock_exists(session_value, roots=None):
    cid = session_value.lower()
    for root in (roots if roots is not None else AGY_ROOTS):
        root_real = os.path.realpath(os.path.expanduser(root))
        if os.path.basename(root_real) != "brain":
            continue
        presence_dir = os.path.join(os.path.dirname(root_real), "presence")
        candidate = os.path.join(presence_dir, f"{cid}.lock")
        real = os.path.realpath(candidate)
        if os.path.commonpath([presence_dir, real]) == presence_dir and os.path.isfile(real):
            return True
    return False


def locate_agy(session_value, roots=None):
    """Locate an Antigravity CLI transcript, walking subagent sender chains to the parent."""
    active_roots = roots if roots is not None else AGY_ROOTS
    current = session_value.lower()
    visited = set()
    resolved = None
    for _ in range(8):
        if current in visited:
            break
        visited.add(current)
        path = _agy_transcript_file(current, active_roots)
        if not path:
            break
        resolved = path
        parent = _agy_subagent_parent(path)
        if not parent:
            break
        current = parent
    return resolved


def _apply_tool_outcome(turn, *, diff_text=None, output_text="", is_error=False, error_fallback="error"):
    if not turn.get("diff") and isinstance(diff_text, str):
        diff = _clip_diff_lines(_unified_diff_lines(diff_text))
        if diff:
            turn["diff"], turn["added"], turn["removed"], clipped = diff
            if clipped:
                turn["diff_clipped"] = True
    cleaned = ANSI_RE.sub("", output_text) if isinstance(output_text, str) else ""
    if is_error:
        turn["error"] = True
        head = _first_line(cleaned) or error_fallback
        turn["result"] = head[:TOOL_TEXT_LIMIT]
        turn["text"], turn["truncated"] = clip(f"{turn['text']} ! {head}", TOOL_TEXT_LIMIT)
        _attach_tool_output(turn, output_text, is_error=True)
    elif cleaned.strip():
        head = _first_line(cleaned)
        if head:
            turn["text"], turn["truncated"] = clip(f"{turn['text']} \u2192 {head}", TOOL_TEXT_LIMIT)
        _attach_tool_output(turn, output_text, is_error=False)


def locate_opencode(session_value, roots=None):
    candidates = []
    for root in (roots if roots is not None else OPENCODE_DB_PATHS):
        expanded = os.path.expanduser(root)
        candidate = os.path.join(expanded, "opencode.db") if os.path.isdir(expanded) else expanded
        if os.path.isfile(candidate):
            real = os.path.realpath(candidate)
            if real not in candidates:
                candidates.append(real)
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    for db_path in candidates:
        try:
            with _sqlite_ro(db_path) as conn:
                if conn.execute("SELECT 1 FROM session WHERE id = ? LIMIT 1", (session_value,)).fetchone():
                    return db_path
        except (sqlite3.Error, OSError):
            continue
    return candidates[0]


def _opencode_file_label(part):
    for key in ("filename", "name"):
        val = part.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    url = part.get("url")
    if isinstance(url, str) and url.strip() and not url.strip().lower().startswith("data:"):
        base = os.path.basename(url.split("?", 1)[0].rstrip("/"))
        if base:
            return base
    return "file"


def _opencode_sqlite_turns(session_value, db_path):
    try:
        with _sqlite_ro(db_path) as conn:
            sess = conn.execute(
                "SELECT id, parent_id, title FROM session WHERE id = ? LIMIT 1",
                (session_value,),
            ).fetchone()
            if not sess:
                return None
            msg_rows = conn.execute(
                "SELECT id, time_created, data FROM message "
                "WHERE session_id = ? ORDER BY time_created ASC, id ASC",
                (session_value,),
            ).fetchall()
            part_rows = conn.execute(
                "SELECT id, message_id, time_created, data FROM part "
                "WHERE session_id = ? ORDER BY time_created ASC, id ASC",
                (session_value,),
            ).fetchall()
    except (sqlite3.Error, OSError):
        return None

    title = sess[2].strip() if isinstance(sess[2], str) and sess[2].strip() else ""
    parts_by_msg = {}
    for part_id, msg_id, part_tc, part_raw in part_rows:
        parts_by_msg.setdefault(msg_id, []).append((part_id, part_tc, part_raw))

    turns = []
    for msg_id, msg_tc, msg_raw in msg_rows:
        try:
            msg_data = json.loads(msg_raw) if isinstance(msg_raw, str) else {}
        except ValueError:
            msg_data = {}
        if not isinstance(msg_data, dict):
            continue
        role = msg_data.get("role")
        msg_ts = _codex_timestamp_ms(msg_tc)
        msg_parts = parts_by_msg.get(msg_id, ())

        if role == "user":
            text_pieces = []
            file_pieces = []
            for _, _, part_raw in msg_parts:
                try:
                    part = json.loads(part_raw) if isinstance(part_raw, str) else {}
                except ValueError:
                    continue
                if not isinstance(part, dict) or part.get("ignored") is True:
                    continue
                ptype = part.get("type")
                if ptype == "text":
                    text = part.get("text")
                    if isinstance(text, str) and text.strip():
                        text_pieces.append(text.strip())
                elif ptype == "file":
                    file_pieces.append(f"[file: {_opencode_file_label(part)}]")
            body = "\n".join([*text_pieces, *file_pieces])
            if body:
                turns.append(_turn({"uuid": str(msg_id), "timestamp": msg_ts}, "user", body, 0))
        elif role == "assistant":
            emitted_text = False
            for part_id, part_tc, part_raw in msg_parts:
                try:
                    part = json.loads(part_raw) if isinstance(part_raw, str) else {}
                except ValueError:
                    continue
                if not isinstance(part, dict):
                    continue
                ptype = part.get("type")
                part_row = {"uuid": str(part_id), "timestamp": _codex_timestamp_ms(part_tc or msg_tc)}
                if ptype == "text":
                    text = part.get("text")
                    if isinstance(text, str) and text.strip():
                        turns.append(_turn(part_row, "assistant", text, 0))
                        emitted_text = True
                elif ptype == "tool":
                    tool = part.get("tool")
                    tool = tool if isinstance(tool, str) and tool else "tool"
                    state = part.get("state") if isinstance(part.get("state"), dict) else {}
                    inp = state.get("input") if isinstance(state.get("input"), dict) else {}
                    status = state.get("status")
                    meta = state.get("metadata") if isinstance(state.get("metadata"), dict) else {}
                    block = {"name": tool, "input": inp}
                    turn = _turn(part_row, "tool", _tool_summary(block), 0, limit=TOOL_TEXT_LIMIT)
                    _annotate_tool(turn, block)
                    if status == "error":
                        err = state.get("error") or state.get("output") or "error"
                        _apply_tool_outcome(turn, diff_text=meta.get("diff"), output_text=str(err), is_error=True)
                    elif status == "completed":
                        output = state.get("output")
                        _apply_tool_outcome(
                            turn,
                            diff_text=meta.get("diff"),
                            output_text=output if isinstance(output, str) else "",
                        )
                    else:
                        _apply_tool_outcome(turn, diff_text=meta.get("diff"))
                    turns.append(turn)
            err_obj = msg_data.get("error")
            if isinstance(err_obj, dict) and not emitted_text:
                err_data = err_obj.get("data") if isinstance(err_obj.get("data"), dict) else {}
                err_msg = err_data.get("message") or err_obj.get("message") or err_obj.get("name") or ""
                if isinstance(err_msg, str) and err_msg.strip():
                    turns.append(_turn({"uuid": f"{msg_id}#error", "timestamp": msg_ts}, "note", err_msg, 0))
    return turns, title, False


CURSOR_USER_QUERY_RE = re.compile(
    r"(?:^|\n)\s*<user_query>\s*(.*?)\s*</user_query>\s*(?=\n|\Z)", re.S
)


def locate_cursor(session_value, roots=None):
    for root in (roots if roots is not None else CURSOR_ROOTS):
        real_root = os.path.realpath(os.path.expanduser(root))
        escaped = glob.escape(real_root)
        for pattern in (
            os.path.join(escaped, "*", "agent-transcripts", session_value, f"{session_value}.jsonl"),
            os.path.join(escaped, "*", "agent-transcripts", f"{session_value}.jsonl"),
        ):
            for path in sorted(glob.glob(pattern)):
                real = os.path.realpath(path)
                if os.path.commonpath([real_root, real]) == real_root and os.path.isfile(real):
                    return real
    return None


def _feed_cursor(lines, state):
    turns = state.turns
    tool_turns = state.tool_turns
    seen_rows = state.seen_rows
    start = len(turns)
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        row_id = row.get("uuid") or row.get("id")
        if isinstance(row_id, str) and row_id:
            if row_id in seen_rows:
                continue
            seen_rows.add(row_id)
        else:
            row_id = ""
        message = row.get("message") if isinstance(row.get("message"), dict) else {}
        role = row.get("role") or message.get("role")
        content = message.get("content") if "content" in message else row.get("content")
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        if not isinstance(content, list):
            continue
        turn_row = {"uuid": row_id, "timestamp": row.get("timestamp") or ""}
        if role == "user":
            spoken = []
            for block in content:
                if not isinstance(block, dict):
                    continue
                kind = block.get("type")
                if kind == "tool_result":
                    _fold_tool_result(block, tool_turns)
                elif kind == "text":
                    piece = block.get("text")
                    if isinstance(piece, str):
                        matches = list(CURSOR_USER_QUERY_RE.finditer(piece))
                        if matches:
                            piece = matches[-1].group(1)
                        if piece.strip():
                            spoken.append(piece.strip())
            if spoken:
                turns.append(_turn(turn_row, "user", "\n".join(spoken), 0))
        elif role == "assistant":
            for index, block in enumerate(content):
                if not isinstance(block, dict):
                    continue
                kind = block.get("type")
                if kind == "text":
                    text = block.get("text")
                    if isinstance(text, str) and text.strip():
                        turns.append(_turn(turn_row, "assistant", text, index))
                elif kind == "tool_use":
                    turn = _turn(turn_row, "tool", _tool_summary(block), index, limit=TOOL_TEXT_LIMIT)
                    _annotate_tool(turn, block)
                    turns.append(turn)
                    tool_id = block.get("id")
                    if isinstance(tool_id, str) and tool_id:
                        tool_turns[tool_id] = turn
    _assign_fallback_uuids(turns, start)
    state.snapshot = None


def _finalize_cursor(state):
    return [dict(turn) for turn in state.turns], state.title


def parse_cursor(lines):
    state = _LocalParseState(harness="cursor")
    _feed_cursor(lines, state)
    return _finalize_cursor(state)


GEMINI_SESSION_FIELD_RE = re.compile(
    r'"sessionId"\s*:\s*"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"'
)


def _gemini_header_session_id(path):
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
            return sid if isinstance(sid, str) and UUID_RE.match(sid) else None
    match = GEMINI_SESSION_FIELD_RE.search(head)
    return match.group(1) if match else None


def locate_gemini(session_value, roots=None):
    short8 = session_value[:8]
    patterns_rel = (
        os.path.join("*", "chats", f"session-*-{short8}.jsonl"),
        os.path.join("*", "chats", f"session-*-{short8}.json"),
        os.path.join("*", "chats", f"{session_value}.jsonl"),
        os.path.join("*", "chats", "*", f"{session_value}.jsonl"),
    )
    for root in (roots if roots is not None else GEMINI_ROOTS):
        real_root = os.path.realpath(os.path.expanduser(root))
        escaped = glob.escape(real_root)
        for rel in patterns_rel:
            for path in sorted(glob.glob(os.path.join(escaped, rel))):
                real = os.path.realpath(path)
                if os.path.commonpath([real_root, real]) != real_root or not os.path.isfile(real):
                    continue
                if _gemini_header_session_id(real) == session_value:
                    return real
    return None


def _gemini_content_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        pieces = []
        for part in content:
            if isinstance(part, str) and part.strip():
                pieces.append(part)
            elif isinstance(part, dict):
                text = part.get("text")
                if isinstance(text, str) and text.strip():
                    pieces.append(text)
        return "\n".join(pieces)
    return ""


def _gemini_extract_response_text(obj):
    if isinstance(obj, str):
        return obj
    if isinstance(obj, dict):
        if isinstance(obj.get("functionResponse"), dict):
            return _gemini_extract_response_text(obj["functionResponse"].get("response"))
        for key in ("error", "output", "text", "result", "content", "message"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                return val
            if isinstance(val, (dict, list)):
                nested = _gemini_extract_response_text(val)
                if nested:
                    return nested
        return ""
    if isinstance(obj, list):
        pieces = []
        for item in obj:
            text = _gemini_extract_response_text(item)
            if text:
                pieces.append(text)
        return "\n".join(pieces)
    return ""


def parse_gemini(lines):
    raw_lines = list(lines)
    messages = []
    index_by_id = {}
    title = ""

    def _apply_row(row):
        nonlocal title
        if "$rewindTo" in row:
            rewind = row.get("$rewindTo")
            target = (
                rewind if isinstance(rewind, str)
                else (rewind.get("id") or rewind.get("messageId") if isinstance(rewind, dict) else None)
            )
            if isinstance(target, str) and target in index_by_id:
                del messages[index_by_id[target]:]
                index_by_id.clear()
                for idx, msg in enumerate(messages):
                    mid = msg.get("id")
                    if isinstance(mid, str) and mid:
                        index_by_id[mid] = idx
            return
        if isinstance(row.get("$set"), dict):
            summary = row["$set"].get("summary")
            if isinstance(summary, str) and summary.strip():
                title = summary.strip()
            return
        if isinstance(row.get("messages"), list):
            summary = row.get("summary")
            if isinstance(summary, str) and summary.strip():
                title = summary.strip()
            for msg in row["messages"]:
                if isinstance(msg, dict):
                    _apply_row(msg)
            return
        if "type" in row:
            mid = row.get("id")
            if isinstance(mid, str) and mid and mid in index_by_id:
                messages[index_by_id[mid]] = row
            else:
                if isinstance(mid, str) and mid:
                    index_by_id[mid] = len(messages)
                messages.append(row)
            return
        summary = row.get("summary")
        if isinstance(summary, str) and summary.strip():
            title = summary.strip()

    # Legacy Gemini CLI `.json` transcripts are pretty-printed single JSON objects across lines.
    first_non_empty = next((raw.strip() for raw in raw_lines if raw.strip()), "")
    loaded_whole = False
    if first_non_empty:
        try:
            json.loads(first_non_empty)
        except ValueError:
            try:
                whole = json.loads("\n".join(raw_lines))
            except ValueError:
                whole = None
            if isinstance(whole, dict):
                _apply_row(whole)
                loaded_whole = True

    if not loaded_whole:
        for raw in raw_lines:
            stripped = raw.strip()
            if not stripped:
                continue
            try:
                row = json.loads(stripped)
            except ValueError:
                continue
            if isinstance(row, dict):
                _apply_row(row)

    turns = []
    for msg_idx, msg in enumerate(messages):
        msg_type = msg.get("type")
        ts = msg.get("timestamp") or ""
        mid = msg.get("id")
        if not isinstance(mid, str) or not mid:
            mid = f"turn-{msg_idx}"
        turn_row = {"uuid": mid, "timestamp": ts}
        if msg_type == "user":
            text = _gemini_content_text(msg.get("content"))
            if text.strip():
                turns.append(_turn(turn_row, "user", text, 0))
        elif msg_type == "gemini":
            text = _gemini_content_text(msg.get("content"))
            if text.strip():
                turns.append(_turn(turn_row, "assistant", text, 0))
            tool_calls = msg.get("toolCalls")
            if isinstance(tool_calls, list):
                for idx, call in enumerate(tool_calls, start=1):
                    if not isinstance(call, dict):
                        continue
                    name = call.get("name")
                    name = name if isinstance(name, str) and name else "tool"
                    args = call.get("args") if isinstance(call.get("args"), dict) else {}
                    block = {"name": name, "input": args}
                    call_id = call.get("id")
                    call_row = {
                        "uuid": call_id if isinstance(call_id, str) and call_id else f"{mid}#{idx}",
                        "timestamp": call.get("timestamp") or ts,
                    }
                    turn = _turn(call_row, "tool", _tool_summary(block), 0, limit=TOOL_TEXT_LIMIT)
                    _annotate_tool(turn, block)
                    result_display = call.get("resultDisplay")
                    res_text = _gemini_extract_response_text(call.get("result"))
                    if not res_text and isinstance(result_display, str):
                        res_text = result_display
                    status = str(call.get("status") or "").lower()
                    is_error = status in ("error", "failed", "cancelled")
                    _apply_tool_outcome(
                        turn,
                        diff_text=result_display.get("fileDiff") if isinstance(result_display, dict) else None,
                        output_text=res_text,
                        is_error=is_error,
                        error_fallback=status or "error",
                    )
                    turns.append(turn)
        elif msg_type in ("info", "error"):
            text = _gemini_content_text(msg.get("content"))
            if text.strip():
                turns.append(_turn(turn_row, "note", text, 0))
    return turns, title


# ---------------------------------------------------------------------------- locating


def locate_claude(session_value, roots=None):
    """The transcript path for a session uuid, or None.

    A glob on the uuid rather than deriving the project directory from the pane's cwd: the rule is
    real (every `/`, `.` and `_` becomes `-`) but the pane's cwd is the shell's, while claude's
    project directory is fixed at ITS startup cwd, and the two drift. The uuid is globally unique
    and the glob measured 0.7ms.
    """
    for root in (roots if roots is not None else LOCAL_ROOTS):
        matches = sorted(glob.glob(os.path.join(os.path.expanduser(root), "*", f"{session_value}.jsonl")))
        if matches:
            return matches[0]
    return None

def _locate_reported_transcript(session, path, agent):
    """A live hook's path is explicit, not permission to read outside agent state."""
    if not isinstance(path, str) or "\0" in path or not os.path.isabs(path):
        return None
    real = os.path.realpath(path)
    name = os.path.basename(real)
    if agent == "claude":
        if name != f"{session}.jsonl":
            return None
        roots = LOCAL_ROOTS
    else:
        if not name.startswith("rollout-") or not name.endswith(f"-{session}.jsonl"):
            return None
        roots = CODEX_ROOTS
    for root in roots:
        root = os.path.realpath(os.path.expanduser(root))
        if os.path.commonpath([root, real]) == root and os.path.isfile(real):
            return real
    return None



# A remote root has to reach the far shell unquoted -- `$HOME/.claude/projects` is the default and
# our $HOME is not theirs -- so it is constrained instead of quoted. It comes from the relay's own
# environment, never from a client, and a root that does not fit is dropped rather than sent.
REMOTE_ROOT_RE = re.compile(r"\A[A-Za-z0-9_./~$-]+\Z")
REMOTE_HARNESSES = {"claude", "codex", "agy", "cursor", "kimi", "gemini", "omp", "pi"}
_REMOTE_PATH_MARKERS = {
    "omp": "/.omp/agent/sessions/",
    "pi": "/.pi/agent/sessions/",
}


def _validate_remote_path(harness, value):
    marker = _REMOTE_PATH_MARKERS.get(harness)
    if not marker or not isinstance(value, str) or not value:
        return False
    if not value.startswith("/") or not value.endswith(".jsonl"):
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        return False
    if ".." in value.split("/"):
        return False
    return marker in value


def _remote_roots_for(harness):
    return {
        "claude": REMOTE_ROOTS,
        "codex": REMOTE_CODEX_ROOTS,
        "agy": REMOTE_AGY_ROOTS,
        "cursor": REMOTE_CURSOR_ROOTS,
        "kimi": REMOTE_KIMI_ROOTS,
        "gemini": REMOTE_GEMINI_ROOTS,
        "omp": REMOTE_OMP_ROOTS,
        "pi": REMOTE_PI_ROOTS,
    }[harness]


def remote_probe_script(session_value, roots, expected_size, tail_bytes, harness="claude"):
    """A POSIX script that answers NOFILE / CACHED / SIZE+tail in one round trip.

    Only standard POSIX shell tools -- no python on the far side. `wc -c < file` is read through
    `set --` because BSD wc pads its output with spaces and GNU wc does not.

    `expected_size` is what our cache last saw. When the file has not grown, the answer is CACHED
    and the bytes never move; when it has, we pay one transfer. Pagination is therefore cheap even
    for a remote pane, which matters because "load older" is a per-click round trip.
    """
    safe_roots = [root for root in roots if REMOTE_ROOT_RE.match(root)]
    if not safe_roots:
        raise ValueError("no usable remote transcript root")
    if harness not in REMOTE_HARNESSES:
        raise ValueError("no usable remote transcript ref")

    if harness in _REMOTE_PATH_MARKERS:
        if not _validate_remote_path(harness, session_value):
            raise ValueError("no usable remote transcript ref")
        quoted = shlex.quote(session_value)
        roots_str = " ".join(safe_roots)
        select = (
            f'p={quoted}; f=""; '
            f'for r in {roots_str}; do r="${{r%/}}"; '
            'case "$p" in "$r"/*) [ -f "$p" ] && [ ! -L "$p" ] && { f="$p"; break; } ;; esac; done; '
        )
    elif harness == "kimi":
        if not isinstance(session_value, str) or not SESSION_ID_RE.match(session_value):
            raise ValueError("no usable remote transcript ref")
        main_cands = " ".join(f"{root}/*/{session_value}/agents/main/wire.jsonl" for root in safe_roots)
        flat_cands = " ".join(f"{root}/*/{session_value}/wire.jsonl" for root in safe_roots)
        select = (
            f'f=$(ls -1 {main_cands} 2>/dev/null | head -1); '
            f'[ -n "$f" ] || f=$(ls -1 {flat_cands} 2>/dev/null | head -1); '
        )
    else:
        if not isinstance(session_value, str) or not UUID_RE.match(session_value):
            raise ValueError("no usable remote transcript ref")
        if harness == "claude":
            candidates = " ".join(f"{root}/*/{session_value}.jsonl" for root in safe_roots)
            select = f'f=$(ls -1 {candidates} 2>/dev/null | head -1); '
        elif harness == "codex":
            suffixes = (f"*/*/*/rollout-*-{session_value}.jsonl", f"rollout-*-{session_value}.jsonl")
            candidates = " ".join(f"{root}/{suffix}" for root in safe_roots for suffix in suffixes)
            select = f'f=$(ls -1 {candidates} 2>/dev/null | head -1); '
        elif harness == "agy":
            cid = session_value.lower()
            full_cands = " ".join(f"{root}/{cid}/.system_generated/logs/transcript_full.jsonl" for root in safe_roots)
            compact_cands = " ".join(f"{root}/{cid}/.system_generated/logs/transcript.jsonl" for root in safe_roots)
            # Check full log first so `ls` sorting does not pick truncated `transcript.jsonl`.
            select = (
                f'f=$(ls -1 {full_cands} 2>/dev/null | head -1); '
                f'[ -n "$f" ] || f=$(ls -1 {compact_cands} 2>/dev/null | head -1); '
            )
        elif harness == "cursor":
            nested = " ".join(f"{root}/*/agent-transcripts/{session_value}/{session_value}.jsonl" for root in safe_roots)
            flat = " ".join(f"{root}/*/agent-transcripts/{session_value}.jsonl" for root in safe_roots)
            select = (
                f'f=$(ls -1 {nested} 2>/dev/null | head -1); '
                f'[ -n "$f" ] || f=$(ls -1 {flat} 2>/dev/null | head -1); '
            )
        elif harness == "gemini":
            short8 = session_value[:8]
            suffixes = (
                f"*/chats/session-*-{short8}.jsonl",
                f"*/chats/{session_value}.jsonl",
                f"*/chats/*/{session_value}.jsonl",
                f"*/chats/session-*-{short8}.json",
            )
            cands = " ".join(f"{root}/{suffix}" for root in safe_roots for suffix in suffixes)
            # Verify the full UUID inside the header so 8-char prefix collisions never cross-bind.
            select = (
                f'f=""; for p in {cands}; do [ -f "$p" ] || continue; '
                'h=$(dd if="$p" bs=4096 count=1 2>/dev/null); '
                f'case "$h" in *\'"sessionId"\'*\'"' + session_value + '"\'*) f="$p"; break ;; esac; done; '
            )

    shortcut = (
        f'[ "$s" = "{int(expected_size)}" ] && {{ echo CACHED; exit 0; }}; '
        if expected_size > 0 else ""
    )
    return (
        select +
        '[ -n "$f" ] || { echo NOFILE; exit 0; }; '
        'set -- $(wc -c < "$f"); s=$1; '
        + shortcut +
        'echo "SIZE $s"; '
        f'tail -c {int(tail_bytes)} "$f"'
    )


def _default_remote_runner(remote, script, ssh_args=()):
    cmd = ["ssh", *ssh_args, remote, "sh -c " + shlex.quote(script)]
    proc = subprocess.run(cmd, capture_output=True, timeout=REMOTE_TIMEOUT)
    return proc.returncode, proc.stdout


# ---------------------------------------------------------------------------- reading


def drop_partial_line(blob):
    """A tail starts mid-line. Drop that fragment rather than hand the parser a torn JSON row."""
    cut = blob.find(b"\n")
    return blob[cut + 1:] if cut != -1 else b""


def _decode(blob):
    return blob.decode("utf-8", "replace").splitlines()


def read_local(path):
    """(lines, truncated) for a local transcript, reading only the tail of a huge one."""
    size = os.path.getsize(path)
    if size <= MAX_BYTES:
        with open(path, "rb") as handle:
            return _decode(handle.read()), False
    with open(path, "rb") as handle:
        handle.seek(-min(TAIL_BYTES, size), os.SEEK_END)
        blob = handle.read()
    return _decode(drop_partial_line(blob)), True


# ---------------------------------------------------------------------------- cache
#
# Parsed turns, not raw bytes: the largest session on this machine is 33MB of JSONL but only 0.25MB
# of turns, and the raw text is dropped as soon as it is parsed, so peak memory is one file.
# Invalidated on size (plus mtime locally). A transcript is append-only, so a size that has not
# moved means nothing was added -- which is also what lets the remote probe answer CACHED.

class _KeyLock:
    """Weak-referenceable per-path lock so concurrent readers of distinct transcripts do not block."""
    __slots__ = ("lock", "__weakref__")

    def __init__(self):
        self.lock = threading.Lock()


_cache = {}
_cache_order = []
_local_cache = {}
_local_cache_order = []
_local_key_locks = weakref.WeakValueDictionary()
_cache_epoch = 0
_cache_lock = threading.Lock()


def cache_get(key, fingerprint):
    with _cache_lock:
        entry = _cache.get(key)
        if entry is None or entry[0] != fingerprint:
            return None
        _cache_order.remove(key)
        _cache_order.append(key)
        return entry[1]


def cache_put(key, fingerprint, value):
    with _cache_lock:
        if key in _cache:
            _cache_order.remove(key)
        _cache[key] = (fingerprint, value)
        _cache_order.append(key)
        while len(_cache_order) > CACHE_SIZE:
            _cache.pop(_cache_order.pop(0), None)


def cache_peek_size(key):
    """The size our cached parse was made from, for the remote CACHED shortcut. 0 when unknown."""
    with _cache_lock:
        entry = _cache.get(key)
        if entry is None:
            return 0
        fingerprint = entry[0]
        return fingerprint[0] if isinstance(fingerprint, tuple) and fingerprint else 0


def cache_clear():
    global _cache_epoch
    with _cache_lock:
        _cache_epoch += 1
        _cache.clear()
        _cache_order.clear()
        _local_cache.clear()
        _local_cache_order.clear()


def _local_key_lock(key):
    with _cache_lock:
        holder = _local_key_locks.get(key)
        if holder is None:
            holder = _KeyLock()
            _local_key_locks[key] = holder
        return holder, _cache_epoch


def _local_state_get(key):
    with _cache_lock:
        state = _local_cache.get(key)
        if state is not None:
            _local_cache_order.remove(key)
            _local_cache_order.append(key)
        return state


def _local_state_put(key, state, epoch):
    with _cache_lock:
        if epoch != _cache_epoch:
            return
        if key in _local_cache:
            _local_cache_order.remove(key)
        _local_cache[key] = state
        _local_cache_order.append(key)
        while len(_local_cache_order) > CACHE_SIZE:
            _local_cache.pop(_local_cache_order.pop(0), None)


def _clone_parse_state(state):
    turns_copy = [dict(turn) for turn in state.turns]
    id_map = {id(orig): copy for orig, copy in zip(state.turns, turns_copy)}
    return _LocalParseState(
        harness=state.harness,
        inode=state.inode,
        offset=state.offset,
        committed_offset=state.committed_offset,
        mtime_ns=state.mtime_ns,
        file_truncated=state.file_truncated,
        carry=b"",
        turns=turns_copy,
        tool_turns={k: id_map.get(id(v), dict(v)) for k, v in state.tool_turns.items()},
        seen_rows=set(state.seen_rows),
        queued=[dict(q) for q in state.queued],
        title=state.title,
        pending_tools=[id_map.get(id(t), dict(t)) for t in state.pending_tools],
    )


def _tail_carry(path):
    with open(path, "rb") as handle:
        st = os.fstat(handle.fileno())
        size = st.st_size
        if size == 0:
            return 0, b"", st
        handle.seek(size - 1)
        if handle.read(1) == b"\n":
            return size, b"", st
        chunk_size = 8192
        pos = size
        tail = b""
        while pos > 0:
            step = min(chunk_size, pos)
            pos -= step
            handle.seek(pos)
            chunk = handle.read(step)
            idx = chunk.rfind(b"\n")
            if idx != -1:
                return pos + idx + 1, chunk[idx + 1:] + tail, st
            tail = chunk + tail
        return 0, tail, st


def _finalize_state(state, feeder, finalize):
    if state.snapshot is None:
        if state.carry:
            raw = state.carry.decode("utf-8", "replace").strip()
            valid_tail = False
            if raw:
                try:
                    json.loads(raw)
                    valid_tail = True
                except ValueError:
                    pass
            if valid_tail:
                temp = _clone_parse_state(state)
                feeder([raw], temp)
                state.snapshot = finalize(temp)
            else:
                state.snapshot = finalize(state)
        else:
            state.snapshot = finalize(state)
    turns, title = state.snapshot
    return [dict(turn) for turn in turns], title


_HARNESS_FEEDERS = {
    "claude": (_feed_claude, _finalize_claude),
    "codex": (_feed_codex, _finalize_codex),
    "pi": (_feed_pi, _finalize_pi),
    "omp": (_feed_pi, _finalize_pi),
    "kimi": (_feed_kimi, _finalize_kimi),
    "agy": (_feed_agy, _finalize_agy),
    "cursor": (_feed_cursor, _finalize_cursor),
}


# ---------------------------------------------------------------------------- pagination


def paginate(turns, limit, before, include_tools):
    """(page, total, has_more) anchored on the newest turn, walking backwards from `before`.

    Two ceilings, whichever bites first: `limit` turns and PAGE_TEXT_BUDGET characters. The budget
    exists because turn counts and payload sizes are only loosely related -- 200 turns measured
    97KB of JSON on one session here and 324KB on another -- and a phone opening a panel should not
    wait on a third of a megabyte. Whatever the budget cuts is still reachable through `has_more`.
    """
    visible = turns if include_tools else [turn for turn in turns if turn["role"] != "tool"]
    total = len(visible)
    end = total
    if before:
        index = next((i for i, turn in enumerate(visible) if turn["uuid"] == before), None)
        if index is not None:
            end = index
        # Unknown cursor (file rewritten, stale client): fall back to the newest page. The user
        # asked for "older" and we owe them something, not a blank panel.
    floor = max(0, end - max(1, limit))
    start, used = end, 0
    while start > floor:
        turn = visible[start - 1]
        # A diff or expanded tool output is payload like any other. Left out of the count, a page
        # of edits or command outputs would quietly ship several times the budget it advertises.
        cost = (len(turn["text"]) + len(turn.get("diff") or "")
                + len(turn.get("output") or "") + TURN_OVERHEAD)
        if used + cost > PAGE_TEXT_BUDGET and start < end:
            break  # always yield at least the newest turn, however long it is
        used += cost
        start -= 1
    return visible[start:end], total, start > 0


# ---------------------------------------------------------------------------- entry point


def _unavailable(reason, agent=""):
    return {
        "messages": [], "total": 0, "has_more": False, "title": "",
        "agent": agent, "file_truncated": False, "unavailable": reason,
    }


# Each entry is (locate, parse); PATH_HARNESSES accept kind "path" instead of "id".
HARNESSES = {"claude": (locate_claude, parse_claude), "codex": (locate_codex, parse_codex),
             "pi": (locate_pi, parse_pi), "omp": (locate_omp, parse_pi),
             "kimi": (locate_kimi, parse_kimi), "agy": (locate_agy, parse_agy),
             "opencode": (locate_opencode, None),
             "cursor": (locate_cursor, parse_cursor), "gemini": (locate_gemini, parse_gemini)}
PATH_HARNESSES = {"pi", "omp"}
# The shape an "id" value must take, per harness. Anything absent defaults to a bare uuid, so an
# unlisted harness keeps the tightest rule until somebody writes its reader.
ID_VALUE_RES = {"kimi": SESSION_ID_RE, "opencode": OPENCODE_SESSION_ID_RE}


def history(session, remote=None, limit=DEFAULT_LIMIT, before=None, include_tools=False,
            agent="", ssh_args=(), remote_runner=None, log=None, user_turns_out=None):
    """The history payload body for one pane's session ref.

    `session` is the raw `agent_session` record herdr reports, straight out of the relay's
    pane_session_map -- clients never see or send a session uuid, they send a pane_id.
    """
    if not ENABLED:
        return _unavailable("disabled", agent)
    if not isinstance(session, dict):
        return _unavailable("no-session", agent)
    harness = session.get("agent") or agent
    kind = session.get("kind")
    value = session.get("value")
    # A path harness (pi) hands over an absolute file; an id harness (claude, kimi) hands over a
    # value we glob for. Validate the ref shape against what this harness actually uses -- a ref
    # we cannot make sense of is "no session", whatever the harness.
    if harness in PATH_HARNESSES:
        if kind != "path" or not isinstance(value, str) or not value:
            if log and session:
                log.info("transcript: %r session ref kind %r not usable", harness, kind)
            return _unavailable("no-session", agent)
    else:
        if kind != "id":
            if log and session:
                log.info("transcript: session ref kind %r not supported", kind)
            return _unavailable("no-session", agent)
        # Every id ref is validated against its harness pattern before reaching any path or shell.
        if not isinstance(value, str) or not ID_VALUE_RES.get(harness, UUID_RE).match(value):
            return _unavailable("no-session", agent)
    entry = HARNESSES.get(harness)
    if entry is None:
        # A pane running a harness this relay cannot parse is a different sentence from a pane
        # with no session at all, and the UI should be able to say which.
        if log:
            log.info("transcript: no reader for harness %r", harness)
        return _unavailable("unsupported", harness)
    locate, parse = entry
    explicit_path = False
    if not remote and harness in {"claude", "codex"} and "transcript_path" in session:
        reported_path = session["transcript_path"]
        explicit_path = True
        locate = lambda sid: _locate_reported_transcript(sid, reported_path, harness)
    # Remote lookup needs a harness-specific probe; SQLite stores (opencode) are local-only.
    if remote and harness not in REMOTE_HARNESSES:
        return _unavailable("unsupported", harness)
    if remote and harness in PATH_HARNESSES and not _validate_remote_path(harness, value):
        return _unavailable("no-session", agent)

    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = DEFAULT_LIMIT
    limit = max(1, min(limit or DEFAULT_LIMIT, MAX_LIMIT))
    try:
        if remote:
            parsed = _load_remote(value, parse, remote, ssh_args, remote_runner, harness=harness)
        else:
            parsed = _load_local(value, locate, parse, harness=harness, explicit_path=explicit_path)
    except Exception:
        if log:
            log.exception("transcript read failed for session %s (remote=%s)", value, remote)
        return _unavailable("error", agent)
    if parsed is None:
        return _unavailable("no-log", agent)

    turns, title, file_truncated = parsed
    if user_turns_out is not None:
        user_turns_out.extend(t for t in turns if isinstance(t, dict) and t.get("role") == "user")
    page, total, has_more = paginate(turns, limit, before, include_tools)
    return {
        "messages": page,
        "total": total,
        "has_more": has_more,
        "title": title,
        "agent": harness,
        "file_truncated": file_truncated,
        "unavailable": None,
    }


def _file_stamp(path):
    try:
        info = os.stat(path)
        return (info.st_size, info.st_mtime_ns)
    except OSError:
        return None


def _load_local(value, locate, parse, harness="", explicit_path=False):
    path = locate(value)
    if harness == "opencode":
        if not path:
            return None
        key = (None, "opencode-sqlite", value)
        fingerprint = (_file_stamp(path), _file_stamp(path + "-wal"))
        cached = cache_get(key, fingerprint)
        if cached is not None:
            return cached
        parsed = _opencode_sqlite_turns(value, path)
        if parsed is None:
            return None
        cache_put(key, fingerprint, parsed)
        return parsed
    codex_home = _codex_home_for_roots() if harness == "codex" else None
    if not path:
        if harness == "agy" and _agy_presence_lock_exists(value):
            return [], "", False
        if harness == "codex" and not explicit_path and codex_home:
            hist_db = os.path.join(codex_home, "thread_history_1.sqlite")
            queue_db = os.path.join(codex_home, "queue_1.sqlite")
            db_stamp = _file_stamp(hist_db)
            if db_stamp is not None:
                key = (None, "codex-sqlite", value)
                fingerprint = (db_stamp, _file_stamp(hist_db + "-wal"), _file_stamp(queue_db), _file_stamp(queue_db + "-wal"))
                cached = cache_get(key, fingerprint)
                if cached is not None:
                    return cached
                parsed = _codex_sqlite_turns(value, codex_home)
                if parsed is None:
                    return None
                turns, title, file_truncated = parsed
                queued = _filter_materialized_codex_queue(turns, _codex_queued_turns(value, codex_home))
                if queued:
                    turns = [*turns, *queued]
                parsed = (turns, title, file_truncated)
                cache_put(key, fingerprint, parsed)
                return parsed
        return None
    feeder_pair = _HARNESS_FEEDERS.get(harness)
    if feeder_pair is not None:
        feeder, finalize = feeder_pair
        key = (harness, path)
        holder, epoch = _local_key_lock(key)
        with holder.lock:
            st = os.stat(path)
            state = _local_state_get(key)
            if (state is not None
                    and st.st_ino == state.inode
                    and st.st_size == state.offset
                    and st.st_mtime_ns == state.mtime_ns):
                turns, title = _finalize_state(state, feeder, finalize)
                file_truncated = state.file_truncated
            elif (state is not None
                    and st.st_ino == state.inode
                    and st.st_size > state.offset
                    and not state.file_truncated
                    and st.st_size <= MAX_BYTES):
                reloaded = False
                with open(path, "rb") as handle:
                    st_open = os.fstat(handle.fileno())
                    if st_open.st_ino == state.inode and st_open.st_size >= state.committed_offset:
                        handle.seek(state.committed_offset)
                        delta = handle.read()
                        new_end = state.committed_offset + len(delta)
                        last_nl = delta.rfind(b"\n")
                        if last_nl != -1:
                            feeder(_decode(delta[:last_nl + 1]), state)
                            state.committed_offset += last_nl + 1
                            state.carry = delta[last_nl + 1:]
                        else:
                            state.carry = delta
                        state.offset = new_end
                        state.mtime_ns = st_open.st_mtime_ns
                        state.snapshot = None
                        if harness == "codex" and not state.title and codex_home:
                            state.title = _codex_local_title(value, codex_home)
                        reloaded = True
                if not reloaded:
                    state = _cold_load_state(path, harness, feeder, value, codex_home)
                _local_state_put(key, state, epoch)
                turns, title = _finalize_state(state, feeder, finalize)
                file_truncated = state.file_truncated
            else:
                state = _cold_load_state(path, harness, feeder, value, codex_home)
                _local_state_put(key, state, epoch)
                turns, title = _finalize_state(state, feeder, finalize)
                file_truncated = state.file_truncated
        if harness == "codex" and codex_home:
            queued = _filter_materialized_codex_queue(turns, _codex_queued_turns(value, codex_home))
            if queued:
                turns = [*turns, *queued]
        return turns, title, file_truncated

    stat = os.stat(path)
    key = (None, path)
    fingerprint = (stat.st_size, stat.st_mtime_ns)
    cached = cache_get(key, fingerprint)
    if cached is not None:
        turns, title, file_truncated = cached
    else:
        lines, file_truncated = read_local(path)
        turns, title = parse(lines)
        if harness == "codex" and not title and codex_home:
            title = _codex_local_title(value, codex_home)
        cached = (turns, title, file_truncated)
        cache_put(key, fingerprint, cached)
    if harness == "codex" and codex_home:
        queued = _filter_materialized_codex_queue(turns, _codex_queued_turns(value, codex_home))
        if queued:
            turns = [*turns, *queued]
    return turns, title, file_truncated


def _cold_load_state(path, harness, feeder, value, codex_home):
    st_before = os.stat(path)
    lines, file_truncated = read_local(path)
    if file_truncated:
        st_after = os.stat(path)
        state = _LocalParseState(
            harness=harness,
            inode=st_after.st_ino,
            offset=st_after.st_size,
            committed_offset=st_after.st_size,
            mtime_ns=st_after.st_mtime_ns,
            file_truncated=True,
        )
        feeder(lines, state)
    else:
        committed, carry, st_after = _tail_carry(path)
        if (st_after.st_ino == st_before.st_ino
                and st_after.st_size == st_before.st_size
                and st_after.st_mtime_ns == st_before.st_mtime_ns):
            committed_lines = (lines[:-1] if committed > 0 else []) if carry else lines
            state = _LocalParseState(
                harness=harness,
                inode=st_after.st_ino,
                offset=st_after.st_size,
                committed_offset=committed,
                mtime_ns=st_after.st_mtime_ns,
                file_truncated=False,
                carry=carry,
            )
            feeder(committed_lines, state)
        else:
            with open(path, "rb") as handle:
                st_sync = os.fstat(handle.fileno())
                if st_sync.st_size <= MAX_BYTES:
                    blob = handle.read()
                    last_nl = blob.rfind(b"\n")
                    committed = last_nl + 1 if last_nl != -1 else 0
                    state = _LocalParseState(
                        harness=harness,
                        inode=st_sync.st_ino,
                        offset=len(blob),
                        committed_offset=committed,
                        mtime_ns=st_sync.st_mtime_ns,
                        file_truncated=False,
                        carry=blob[committed:],
                    )
                    if committed:
                        feeder(_decode(blob[:committed]), state)
                else:
                    handle.seek(-min(TAIL_BYTES, st_sync.st_size), os.SEEK_END)
                    blob = drop_partial_line(handle.read())
                    state = _LocalParseState(
                        harness=harness,
                        inode=st_sync.st_ino,
                        offset=st_sync.st_size,
                        committed_offset=st_sync.st_size,
                        mtime_ns=st_sync.st_mtime_ns,
                        file_truncated=True,
                    )
                    feeder(_decode(blob), state)
    if harness == "codex" and not state.title and codex_home:
        state.title = _codex_local_title(value, codex_home)
    return state


def _load_remote(value, parse, remote, ssh_args, remote_runner, harness="claude"):
    """Read the harness's own path shape, keeping its remote parse cache separate too."""
    key = (remote, harness, value)
    roots = _remote_roots_for(harness)
    runner = remote_runner or _default_remote_runner
    script = remote_probe_script(value, roots, cache_peek_size(key), REMOTE_TAIL_BYTES, harness=harness)
    returncode, blob = runner(remote, script, ssh_args)
    if returncode != 0:
        raise OSError(f"ssh transcript read failed on {remote} with exit {returncode}")
    header, _, body = blob.partition(b"\n")
    header = header.strip()
    if header == b"NOFILE":
        return None
    if header == b"CACHED":
        cached = cache_get(key, (cache_peek_size(key),))
        if cached is not None:
            return cached
        # The cache was evicted between the probe and now. Ask again without the shortcut.
        script = remote_probe_script(value, roots, 0, REMOTE_TAIL_BYTES, harness=harness)
        returncode, blob = runner(remote, script, ssh_args)
        if returncode != 0:
            raise OSError(f"ssh transcript read failed on {remote} with exit {returncode}")
        header, _, body = blob.partition(b"\n")
        header = header.strip()
        if header == b"NOFILE":
            return None
    if not header.startswith(b"SIZE "):
        raise ValueError(f"unexpected transcript frame from {remote}: {header[:40]!r}")
    size = int(header.split()[1])
    file_truncated = len(body) < size
    if file_truncated:
        body = drop_partial_line(body)
    turns, title = parse(_decode(body))
    parsed = (turns, title, file_truncated)
    cache_put(key, (size,), parsed)
    return parsed


# ---------------------------------------------------------------------------- model extraction

_MODEL_TEXT_PATTERNS = (
    re.compile(r"((?:Sonnet|Opus|Haiku)\s+[\d\.]+(?:\s*\([^\)]+\))?)", re.IGNORECASE),
    re.compile(r"(GPT-[\w\.\-]+(?:\s+(?!low\b|medium\b|high\b|xhigh\b|max\b|minimal\b|auto\b)[\w\.\-]+)?)", re.IGNORECASE),
    re.compile(r"(Claude\s+[\w\.\-]+)", re.IGNORECASE),
    re.compile(r"(Gemini\s+[\d\.]+(?:\s+(?:Neon|Hydrogen|Carbon|Argon|Pro|Flash(?:\s+Lite)?|Ultra))?)", re.IGNORECASE),
    re.compile(r"(DeepSeek-[\w\.\-]+)", re.IGNORECASE),
)
_AGY_MODEL_SETTING_RE = re.compile(
    r"Model Selection`?\s+from\s+.+?\s+to\s+`?([^\n`]+?)(?=`|\.\s|\.$|$)",
    re.IGNORECASE,
)
_MODEL_CACHE_MAX = 256
_model_cache_lock = threading.Lock()
_model_cache: dict[tuple[str, int, int, int], str] = {}


def extract_model_from_text(text: str) -> str:
    """Extract a recognizable model name from terminal/footer text, bottom-up."""
    fallback = ""
    for line in reversed((text or "").splitlines()):
        for pat in _MODEL_TEXT_PATTERNS:
            m = pat.search(line)
            if not m:
                continue
            raw = m.group(1).strip()
            is_trunc = raw.endswith("-")
            cleaned = raw.rstrip("-.,:; ")
            if not cleaned:
                continue
            if is_trunc:
                if not fallback:
                    fallback = cleaned
                continue
            return format_model_name(cleaned)
    return format_model_name(fallback) if fallback else ""


def format_model_name(raw: str) -> str:
    """Normalize raw API/CLI model IDs into concise UI display labels."""
    s = str(raw or "").strip().rstrip("-.,:; ")
    if not s or s.lower() in {"unknown", "none", "default", "-"}:
        return ""
    # Strip provider prefixes like `anthropic/claude-opus-4-6` or `openai/gpt-5.4`.
    if "/" in s and " " not in s:
        s = s.rsplit("/", 1)[-1]
    low = s.lower()
    m = re.match(r"^(?:claude-)?(opus|sonnet|haiku)-(\d+)(?:[-.](\d+))?", low)
    if m:
        fam, maj, mn = m.group(1).capitalize(), m.group(2), m.group(3)
        return f"{fam} {maj}.{mn}" if mn else f"{fam} {maj}"
    m = re.match(r"^(opus|sonnet|haiku)\s+(\d+(?:\.\d+)?)", low)
    if m:
        return f"{m.group(1).capitalize()} {m.group(2)}"
    m = re.match(r"^gemini-(\d+(?:\.\d+)?)(?:-([a-z0-9]+))?", low)
    if m:
        ver, fam = m.group(1), m.group(2)
        if fam and fam not in {"low", "medium", "high", "xhigh", "max", "preview", "exp"}:
            return f"Gemini {ver} {fam.capitalize()}"
        return f"Gemini {ver}"
    if low.startswith("gpt-"):
        parts = [p for p in s.split("-") if p]
        return "GPT-" + "-".join(p.capitalize() if p.isalpha() else p for p in parts[1:])
    if low.startswith("o") and len(low) >= 2 and low[1].isdigit():
        return s.lower()
    if low.startswith("deepseek-"):
        parts = [p for p in s.split("-") if p]
        return "DeepSeek-" + "-".join(p.upper() if len(p) <= 2 else p.capitalize() for p in parts[1:])
    return s[:36]


def _extract_model_from_jsonl_lines(lines: list[str], harness: str) -> str:
    for line in reversed(lines):
        if not line or ("model" not in line.lower() and "Model Selection" not in line):
            continue
        if harness == "agy" and "Model Selection" in line:
            m = _AGY_MODEL_SETTING_RE.search(line)
            if m:
                fmt = format_model_name(m.group(1))
                if fmt:
                    return fmt
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        candidates = []
        if harness == "claude":
            msg = obj.get("message")
            if isinstance(msg, dict) and msg.get("model"):
                candidates.append(msg["model"])
            if obj.get("model"):
                candidates.append(obj["model"])
        elif harness == "codex":
            payload = obj.get("payload")
            if isinstance(payload, dict) and payload.get("model"):
                candidates.append(payload["model"])
            if obj.get("model"):
                candidates.append(obj["model"])
        elif harness in {"omp", "pi"}:
            if obj.get("type") == "model_change":
                candidates.append(obj.get("modelId") or obj.get("model"))
            msg = obj.get("message")
            if isinstance(msg, dict) and msg.get("model"):
                candidates.append(msg["model"])
            if obj.get("model"):
                candidates.append(obj["model"])
        else:
            if obj.get("model"):
                candidates.append(obj["model"])
            msg = obj.get("message")
            if isinstance(msg, dict) and msg.get("model"):
                candidates.append(msg["model"])
        for raw in candidates:
            if isinstance(raw, str):
                fmt = format_model_name(raw)
                if fmt:
                    return fmt
    return ""


def detect_model(session, agent: str = "") -> str:
    """Fast, stat-cached model lookup from a local transcript ref. Returns '' if unavailable."""
    if not ENABLED or not isinstance(session, dict):
        return ""
    harness = session.get("agent") or agent
    kind = session.get("kind")
    value = session.get("value")
    if not harness or not isinstance(value, str) or not value:
        return ""
    if harness in PATH_HARNESSES:
        if kind != "path":
            return ""
    else:
        if kind != "id" or not ID_VALUE_RES.get(harness, UUID_RE).match(value):
            return ""
    entry = HARNESSES.get(harness)
    if entry is None:
        return ""
    locate, _ = entry
    if harness == "opencode":
        return ""
    try:
        path = locate(value)
    except Exception:
        return ""
    if not path or not os.path.isfile(path):
        return ""
    try:
        st = os.stat(path)
    except OSError:
        return ""
    cache_key = (path, st.st_ino, st.st_size, st.st_mtime_ns)
    with _model_cache_lock:
        cached = _model_cache.get(cache_key)
        if cached is not None:
            return cached

    model = ""
    try:
        with open(path, "rb") as fh:
            tail_size = min(st.st_size, 32768)
            fh.seek(max(0, st.st_size - tail_size))
            tail_text = fh.read(tail_size).decode("utf-8", errors="replace")
            if harness == "gemini" and path.endswith(".json"):
                try:
                    data = json.loads(tail_text if st.st_size <= 32768 else open(path, encoding="utf-8", errors="replace").read(131072))
                    msgs = data.get("messages") if isinstance(data, dict) else None
                    if isinstance(msgs, list):
                        for item in reversed(msgs):
                            if isinstance(item, dict) and item.get("model"):
                                model = format_model_name(item["model"])
                                if model:
                                    break
                except Exception:
                    pass
            else:
                model = _extract_model_from_jsonl_lines(tail_text.splitlines(), harness)
                if not model and st.st_size > 32768:
                    fh.seek(0)
                    head_text = fh.read(16384).decode("utf-8", errors="replace")
                    model = _extract_model_from_jsonl_lines(head_text.splitlines(), harness)
    except OSError:
        model = ""

    with _model_cache_lock:
        if len(_model_cache) >= _MODEL_CACHE_MAX:
            _model_cache.clear()
        _model_cache[cache_key] = model
    return model
