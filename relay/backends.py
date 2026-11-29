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
import shutil
import subprocess
import threading
import time

# Backends can be disabled via env vars (e.g. in isolated unit tests).
_FALSEY = {"0", "false", "no", "off"}

KNOWN_AGENTS = {
    "claude": "claude",
    "claude-code": "claude",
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

# Runtime mapping: public pane_id -> {"backend": "hc"|"rex", "raw_id": str, ...}
_lock = threading.Lock()
_pane_meta: dict[str, dict] = {}
_space_meta: dict[str, dict] = {}
_tab_meta: dict[str, dict] = {}
_hc_last_send_at: dict[str, float] = {}

_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def _opaque_id(*parts) -> str:
    return hashlib.blake2s(json.dumps(parts).encode(), digest_size=16).hexdigest()


def _agent_program(name) -> str | None:
    return KNOWN_AGENTS.get(os.path.basename(name).lower()) if isinstance(name, str) else None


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
    if (type(pid) is not int or pid <= 0 or not isinstance(cmd, list) or not cmd
            or not agent or _agent_program(record.get("program")) != agent
            or _agent_program(cmd[0]) != agent
            or not any(isinstance(p, dict) and p.get("pid") == pid
                       and agent in (_agent_program(p.get("name")), _agent_program(p.get("argv0")))
                       for p in processes)):
        return None, None
    args = cmd[1:]
    option, value = "", ""
    if len(args) == 2 and all(isinstance(a, str) for a in args):
        option, value = args
    elif len(args) == 1 and isinstance(args[0], str):
        option, _, value = args[0].partition("=")
    if ((agent == "claude" and option in {"--resume", "-r"})
            or (agent == "codex" and option == "resume" and len(args) == 2)):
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
    for token in ("claude", "codex", "opencode", "omp", "gemini", "kimi"):
        if token in low_title:
            return token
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
    agents: list[dict] = []
    shells: list[dict] = []
    ws_map: dict[str, dict] = {}
    tab_map: dict[str, dict] = {}
    new_pane_meta: dict[str, dict] = {}

    for order, t in enumerate(terminals):
        if not isinstance(t, dict) or t.get("state") != "live":
            continue
        raw_addr = str(t.get("address") or "").strip()
        if not raw_addr:
            continue
        pane_id = _hc_id("hc:", raw_addr)
        host_label = raw_addr.split("/", 1)[0] if "/" in raw_addr else "local"
        fg = t.get("foreground") if isinstance(t.get("foreground"), dict) else {}
        cwd = (fg.get("cwd") or t.get("cwd") or "").strip()
        project = os.path.basename(cwd.rstrip("/")) if cwd else "herdr-app"
        # Installed hc ls emits compact `agent` / string `status`; older payloads
        # and the full Core API carry the OSC object instead.
        status = t.get("status")
        status_obj = status if isinstance(status, dict) else {}
        raw_status = status if isinstance(status, str) else status_obj.get("state")
        status_state = _map_osc7501_status(raw_status) if raw_status else "idle"
        app_hint = status_obj.get("app") or t.get("agent") or ""
        status_msg = status_obj.get("msg") or status_obj.get("title") or ""
        term_title = (t.get("title") or "").strip()
        fg_name = (fg.get("name") or "").strip()
        fg_argv = fg.get("argv") if isinstance(fg.get("argv"), list) else (t.get("argv") or [])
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

        label = (t.get("name") or (loc or {}).get("pane_label") or "").strip()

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

        # Core has no current agent-session ref in this API. A terminal address identifies
        # where input goes, not which of this directory's transcripts the agent is using.
        new_pane_meta[pane_id] = {
            "backend": "hc",
            "raw_id": raw_addr,
            "pane_kind": "agent" if agent_kind else "shell",
            "status": status_state,
            "cwd": cwd,
            "session_ref": None,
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
                "scrollback": 1000,
                "viewport_rows": int(t.get("rows") or 0),
                "order": order,
                "has_session": False,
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
                "viewport_rows": int(t.get("rows") or 0),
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
        for ws_id in ws_map:
            _space_meta[ws_id] = {"backend": "hc", "raw_id": ws_id}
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
        "resume_records": call("program_resume_records").get("records") or [],
        "title": str(call("title").get("title") or "").strip(),
    }


def _rex_local_host(rex_bin: str) -> str:
    identity = _run_json([rex_bin, "--autostart=false", "whoami", "--json"], timeout=3.0)
    endpoint = identity.get("endpoint")
    return (identity.get("host_id") or "") if isinstance(endpoint, str) and endpoint.startswith("unix:") else ""


def _rex_chat_is_current(rex_bin: str, meta: dict, token: str) -> bool:
    sid, bid = meta["session_id"], meta["raw_id"]
    process = _rex_block_call(rex_bin, sid, bid, "process")
    records = _rex_block_call(rex_bin, sid, bid, "program_resume_records").get("records") or []
    _, current = _rex_chat_binding(meta["session_ref"]["agent"], sid, bid,
                                   [process.get("foreground"), *(process.get("ancestors") or [])],
                                   records)
    return current == token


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
    local_host = None
    for s_idx, sess, sdata in inspected:
        sid = str(sess.get("session_id") or "").strip()
        ws_id = f"rex:{sid}"
        ws_label = (sdata.get("label") or sess.get("label") or f"Rex {s_idx}").strip()
        active_win = str(sdata.get("active_window_id") or "")
        win_list = sdata.get("windows") or []
        ws_pane_count = 0

        new_space_meta[ws_id] = {"backend": "rex", "raw_id": sid}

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

                    session_ref, chat_target = _rex_chat_binding(
                        agent_kind, sid, bid, [fg, *ancestors], info.get("resume_records") or []
                    )
                    if session_ref:
                        if local_host is None:
                            local_host = _rex_local_host(rex_bin)
                        if not local_host or blk.get("host_id") != local_host:
                            session_ref = chat_target = None

                    new_pane_meta[pane_id] = {
                        "backend": "rex",
                        "raw_id": bid,
                        "session_id": sid,
                        "pane_kind": "agent" if agent_kind else "shell",
                        "status": status_state,
                        "window_id": wid,
                        "cwd": cwd,
                        "session_ref": session_ref,
                        "chat_target": chat_target,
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
                            **({"chat_target": chat_target} if chat_target else {}),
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
        extra = max(0, min(int(lines), 1000))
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


def send_text(pane_id: str, text: str, submit: bool = False, force: bool = False) -> bool:
    """Deliver text (and optional Enter) to an hc or rex pane."""
    return send_text_result(pane_id, text, submit, force) is Delivery.DELIVERED


def send_text_result(pane_id: str, text: str, submit: bool = False, force: bool = False,
                     *, pane_kind: str | None = None, chat_target: str | None = None) -> Delivery:
    """Keep explicit refusals separate from uncertain terminal writes."""
    meta = get_pane_meta(pane_id)
    if not meta or (pane_kind is not None and (
        meta.get("pane_kind") != pane_kind or meta.get("chat_target") != chat_target
    )):
        return Delivery.UNAVAILABLE
    if pane_kind == "agent" and not force and meta.get("status") == "blocked":
        return Delivery.BLOCKED
    backend = meta["backend"]
    raw_id = meta["raw_id"]

    if backend == "hc":
        hc_bin = find_hc_bin()
        if not hc_bin:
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
        scope = ["-s", meta["session_id"]] if meta.get("session_id") else []
        proc = _run_cmd([rex_bin, "--autostart=false", "send", *scope, "-b", raw_id, text], timeout=8.0)
        if not proc or proc.returncode != 0:
            return Delivery.UNCONFIRMED
        if submit:
            if chat_target and not _rex_chat_is_current(rex_bin, meta, chat_target):
                return Delivery.UNCONFIRMED  # Paste succeeded; Enter was not sent.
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
        if not hc_bin:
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


def create_tab(workspace_id: str, label: str = "") -> bool:
    meta = get_space_meta(workspace_id)
    if not meta or meta["backend"] != "rex":
        return False
    rex_bin = find_rex_bin()
    if not rex_bin:
        return False
    args = [rex_bin, "--autostart=false", "window", "new", "-s", meta["raw_id"]]
    if label:
        args.append(label)
    proc = _run_cmd(args, timeout=6.0)
    return bool(proc and proc.returncode == 0)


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
