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
import glob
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

_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9_.-]+")

# Runtime mapping: public pane_id -> {"backend": "hc"|"rex", "raw_id": str, ...}
_lock = threading.Lock()
_pane_meta: dict[str, dict] = {}
_space_meta: dict[str, dict] = {}
_tab_meta: dict[str, dict] = {}
_hc_last_send_at: dict[str, float] = {}

_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_SESSION_PATH_RE = re.compile(r"\.jsonl$")


def _newest_file(patterns: list[str]) -> str | None:
    best_path, best_mtime = None, -1.0
    for pat in patterns:
        for path in glob.glob(pat):
            if not os.path.isfile(path):
                continue
            try:
                mt = os.path.getmtime(path)
            except OSError:
                continue
            if mt > best_mtime:
                best_mtime = mt
                best_path = path
    return best_path


def _session_from_resume(agent_kind: str, records: list | None) -> dict | None:
    """Extract a transcript session ref from Rex OSC 7577 program_resume_records."""
    if not records:
        return None
    ordered = sorted(
        (r for r in records if isinstance(r, dict)),
        key=lambda r: (0 if r.get("chosen") else 1),
    )
    for rec in ordered:
        cmd = rec.get("command") or []
        if not isinstance(cmd, list) or not cmd:
            continue
        prog = os.path.basename(str(rec.get("program") or cmd[0])).lower()
        harness = KNOWN_AGENTS.get(prog) or agent_kind
        for arg in cmd[1:]:
            s = str(arg)
            if harness in {"pi", "omp"} and _SESSION_PATH_RE.search(s) and os.path.isfile(s):
                return {"agent": harness, "kind": "path", "value": s}
            if harness in {"claude", "codex"}:
                m = _UUID_RE.fullmatch(s)
                if m:
                    return {"agent": harness, "kind": "id", "value": m.group(0)}
    return None


def _resolve_local_session(agent_kind: str, cwd: str, resume_records: list | None = None) -> dict | None:
    """Best-effort local transcript match for Rex / herdr-core agents."""
    from_resume = _session_from_resume(agent_kind, resume_records)
    if from_resume:
        return from_resume
    if not agent_kind or not cwd:
        return None
    norm_cwd = os.path.realpath(cwd) if os.path.exists(cwd) else cwd
    encoded = re.sub(r"[/._]", "-", norm_cwd)
    home = os.path.expanduser("~")
    rel_home = norm_cwd[len(home):] if norm_cwd.startswith(home) else norm_cwd
    encoded_rel = re.sub(r"[/._]", "-", rel_home)

    if agent_kind == "claude":
        root = os.path.expanduser("~/.claude/projects")
        hit = _newest_file([os.path.join(root, encoded, "*.jsonl")])
        if hit:
            stem = os.path.splitext(os.path.basename(hit))[0]
            if _UUID_RE.fullmatch(stem):
                return {"agent": "claude", "kind": "id", "value": stem}
    elif agent_kind == "omp":
        root = os.path.expanduser("~/.omp/agent/sessions")
        hit = _newest_file([
            os.path.join(root, encoded_rel, "*.jsonl"),
            os.path.join(root, encoded, "*.jsonl"),
        ])
        if hit:
            return {"agent": "omp", "kind": "path", "value": hit}
    elif agent_kind == "pi":
        root = os.path.expanduser("~/.pi/agent/sessions")
        hit = _newest_file([
            os.path.join(root, encoded_rel, "*.jsonl"),
            os.path.join(root, encoded, "*.jsonl"),
        ])
        if hit:
            return {"agent": "pi", "kind": "path", "value": hit}
    elif agent_kind == "codex":
        codex_home = os.path.expanduser(os.environ.get("CODEX_HOME") or "~/.codex")
        sess_root = os.path.join(codex_home, "sessions")
        candidates = glob.glob(os.path.join(sess_root, "*", "*", "*", "rollout-*.jsonl"))
        candidates.sort(key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0.0, reverse=True)
        for path in candidates[:12]:
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as fh:
                    head = fh.readline(4096)
                if norm_cwd in head or cwd in head:
                    m = _UUID_RE.search(os.path.basename(path))
                    if m:
                        return {"agent": "codex", "kind": "id", "value": m.group(0)}
            except OSError:
                continue
    return None


def get_pane_session(pane_id: str) -> dict | None:
    meta = get_pane_meta(pane_id)
    if not meta:
        return None
    ref = meta.get("session_ref")
    return dict(ref) if isinstance(ref, dict) else None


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


def _slug(value: str, fallback: str = "default", max_len: int = 48) -> str:
    cleaned = _SAFE_SLUG_RE.sub("_", (value or "").strip()).strip("._-")
    return (cleaned or fallback)[:max_len]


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
    """Optional space/tab mapping from `herdr-app ls` keyed by terminal address."""
    app_bin = find_herdr_app_bin()
    if not app_bin:
        return {}
    proc = _run_cmd([app_bin, "ls"], timeout=4.0)
    if not proc or proc.returncode != 0:
        return {}
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return {}
    mapping: dict[str, dict] = {}
    for s_idx, space in enumerate(data.get("spaces") or [], start=1):
        if not isinstance(space, dict):
            continue
        space_name = (space.get("name") or os.path.basename(space.get("folder") or "") or f"space-{s_idx}").strip()
        ws_id = f"hc:ws:{_slug(space.get('id') or space_name, f's{s_idx}')}"
        for t_idx, tab in enumerate(space.get("tabs") or [], start=1):
            if not isinstance(tab, dict):
                continue
            tab_name = (tab.get("name") or tab.get("title") or str(t_idx)).strip()
            tab_id = f"hc:tab:{_slug(tab.get('id') or f'{ws_id}_{t_idx}', f't{t_idx}')}"
            terminals = tab.get("terminals") or tab.get("panes") or []
            for entry in terminals:
                addr = entry if isinstance(entry, str) else (
                    entry.get("address") or entry.get("terminal") or entry.get("id")
                    if isinstance(entry, dict) else None
                )
                if addr:
                    mapping[str(addr)] = {
                        "workspace_id": ws_id,
                        "workspace_label": space_name,
                        "workspace_number": s_idx,
                        "tab_id": tab_id,
                        "tab_label": tab_name,
                        "tab_number": t_idx,
                        "focused": bool(tab.get("focused") or space.get("focused")),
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
        pane_id = f"hc:{_slug(raw_addr, f't{order}')}"
        fg = t.get("foreground") if isinstance(t.get("foreground"), dict) else {}
        cwd = (fg.get("cwd") or t.get("cwd") or "").strip()
        project = os.path.basename(cwd.rstrip("/")) if cwd else "herdr-app"
        status_obj = t.get("status") if isinstance(t.get("status"), dict) else None
        status_state = _map_osc7501_status(status_obj.get("state")) if status_obj else "idle"
        app_hint = (status_obj.get("app") or "") if status_obj else ""
        status_msg = (status_obj.get("msg") or status_obj.get("title") or "") if status_obj else ""
        term_title = (t.get("title") or "").strip()
        fg_name = (fg.get("name") or "").strip()
        fg_argv = fg.get("argv") if isinstance(fg.get("argv"), list) else (t.get("argv") or [])
        agent_kind = _detect_agent_kind(app_hint, fg_name, fg_argv, term_title)
        if not agent_kind and status_obj:
            agent_kind = (app_hint or fg_name or "agent").strip().lower()

        loc = layout.get(raw_addr)
        if loc:
            ws_id = loc["workspace_id"]
            ws_label = loc["workspace_label"]
            ws_num = loc["workspace_number"]
            tab_id = loc["tab_id"]
            tab_label = loc["tab_label"]
            tab_num = loc["tab_number"]
            focused = loc["focused"]
        else:
            ws_label = project or "Herdr App"
            ws_id = f"hc:ws:{_slug(ws_label, 'default')}"
            ws_num = len(ws_map) + 1
            tab_id = f"hc:tab:{_slug(ws_label, 'default')}_1"
            tab_label = "1"
            tab_num = 1
            focused = False

        label = (t.get("name") or "").strip()
        if "/" in raw_addr:
            host_label = raw_addr.split("/", 1)[0]
        else:
            host_label = "local"

        ws_entry = ws_map.setdefault(ws_id, {
            "workspace_id": ws_id,
            "label": ws_label,
            "number": ws_num,
            "focused": focused,
            "tab_count": 0,
            "pane_count": 0,
            "active_tab_id": tab_id,
            "repo": ws_label,
            "host": host_label,
            "remote": None,
            "source": "herdr-core",
        })
        ws_entry["pane_count"] += 1
        ws_entry["focused"] = ws_entry["focused"] or focused

        if tab_id not in tab_map:
            ws_entry["tab_count"] += 1
            tab_map[tab_id] = {
                "tab_id": tab_id,
                "workspace_id": ws_id,
                "label": tab_label,
                "number": tab_num,
                "focused": focused,
                "pane_count": 0,
                "host": host_label,
                "remote": None,
                "source": "herdr-core",
            }
        tab_map[tab_id]["pane_count"] += 1

        session_ref = _resolve_local_session(agent_kind, cwd) if (agent_kind and host_label == "local") else None

        new_pane_meta[pane_id] = {
            "backend": "hc",
            "raw_id": raw_addr,
            "cwd": cwd,
            "session_ref": session_ref,
            "process": {
                "name": fg_name[:64],
                "cmdline": " ".join(str(x) for x in fg_argv)[:200],
            } if fg_name else {},
            "status_raw": status_obj.get("state") if status_obj else "",
        }

        if agent_kind:
            agents.append({
                "pane_id": pane_id,
                "agent": agent_kind,
                "label": label or raw_addr,
                "workspace_label": ws_label,
                "status": status_state if status_obj else "idle",
                "cwd": cwd,
                "project": project,
                "host": host_label,
                "remote": None,
                "workspace_id": ws_id,
                "tab_id": tab_id,
                "title": status_msg or term_title,
                "focused": focused,
                "scrollback": 1000,
                "viewport_rows": int(t.get("rows") or 0),
                "order": order,
                "has_session": session_ref is not None,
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
                "focused": focused,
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

def _rex_block_details(rex_bin: str, session_id: str, block_id: str) -> dict:
    """Query process, OSC 7501 program_status, resume records, and title for one Rex terminal block."""
    details = {"process": {}, "status_records": [], "resume_records": [], "title": ""}
    for method in ("process", "program_status", "program_resume_records", "title"):
        proc = _run_cmd([rex_bin, "--autostart=false", "block", "call", "-s", session_id, "-b", block_id, method], timeout=3.0)
        if not proc or proc.returncode != 0:
            continue
        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError:
            continue
        if method == "process" and isinstance(data, dict):
            details["process"] = data
        elif method == "program_status" and isinstance(data, dict):
            details["status_records"] = data.get("records") or []
        elif method == "program_resume_records" and isinstance(data, dict):
            details["resume_records"] = data.get("records") or []
        elif method == "title" and isinstance(data, dict):
            details["title"] = str(data.get("title") or "").strip()
    return details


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

                    session_ref = _resolve_local_session(
                        agent_kind, cwd, info.get("resume_records")
                    ) if agent_kind else None

                    new_pane_meta[pane_id] = {
                        "backend": "rex",
                        "raw_id": bid,
                        "session_id": sid,
                        "window_id": wid,
                        "cwd": cwd,
                        "session_ref": session_ref,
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
            "focused": s_idx == 1,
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


def read_pane_output(pane_id: str, lines: int = 200, read_format: str = "text") -> str:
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
        args = [rex_bin, "--autostart=false", "capture", "-b", raw_id, "--trim", "--unwrap", f"--format={fmt}"]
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


def send_text(pane_id: str, text: str, submit: bool = False, force: bool = False) -> bool:
    """Deliver text (and optional Enter) to an hc or rex pane."""
    meta = get_pane_meta(pane_id)
    if not meta:
        return False
    backend = meta["backend"]
    raw_id = meta["raw_id"]

    if backend == "hc":
        hc_bin = find_hc_bin()
        if not hc_bin:
            return False
        if submit:
            args = [hc_bin, "send"]
            if force:
                args.append("--force")
            args += [raw_id, text]
            proc = _run_cmd(args, timeout=10.0)
            if proc and proc.returncode == 0:
                return True
            # Retry with --force if blocked and caller is submitting an explicit response.
            if not force and proc and proc.returncode == 9:
                proc2 = _run_cmd([hc_bin, "send", "--force", raw_id, text], timeout=10.0)
                return bool(proc2 and proc2.returncode == 0)
            return False
        # Without submit, hc has no raw paste-without-enter CLI; `hc send` submits directly.
        # Record the timestamp so an immediately-following `send_keys(["Enter"])` from legacy
        # web/bot clients does not double-submit.
        args = [hc_bin, "send", "--force", raw_id, text] if force else [hc_bin, "send", raw_id, text]
        proc = _run_cmd(args, timeout=10.0)
        if proc and proc.returncode == 0:
            with _lock:
                _hc_last_send_at[pane_id] = time.monotonic()
            return True
        return False

    if backend == "rex":
        rex_bin = find_rex_bin()
        if not rex_bin:
            return False
        scope = ["-s", meta["session_id"]] if meta.get("session_id") else []
        proc = _run_cmd([rex_bin, "--autostart=false", "send", *scope, "-b", raw_id, text], timeout=8.0)
        if not proc or proc.returncode != 0:
            return False
        if submit:
            proc2 = _run_cmd([rex_bin, "--autostart=false", "send-key", *scope, "-b", raw_id, "enter"], timeout=8.0)
            return bool(proc2 and proc2.returncode == 0)
        return True

    return False


def send_keys(pane_id: str, keys: list[str]) -> bool:
    """Deliver a sequence of logical keys to an hc or rex pane."""
    meta = get_pane_meta(pane_id)
    if not meta or not keys:
        return False
    backend = meta["backend"]
    raw_id = meta["raw_id"]

    if backend == "hc":
        hc_bin = find_hc_bin()
        if not hc_bin:
            return False
        mapped = [normalize_key(k, "hc") for k in keys]
        if mapped == ["enter"]:
            with _lock:
                last_at = _hc_last_send_at.get(pane_id, 0.0)
            if time.monotonic() - last_at < 0.8:
                return True
        proc = _run_cmd([hc_bin, "keys", raw_id, *mapped], timeout=8.0)
        return bool(proc and proc.returncode == 0)

    if backend == "rex":
        rex_bin = find_rex_bin()
        if not rex_bin:
            return False
        scope = ["-s", meta["session_id"]] if meta.get("session_id") else []
        for k in keys:
            mapped = normalize_key(k, "rex")
            proc = _run_cmd([rex_bin, "--autostart=false", "send-key", *scope, "-b", raw_id, mapped], timeout=8.0)
            if not proc or proc.returncode != 0:
                return False
        return True

    return False


def focus_target(kind: str, ident: str) -> bool:
    """Focus a pane/tab/workspace on rex (hc has no focus command)."""
    backend = backend_of(ident)
    if backend != "rex":
        return False
    rex_bin = find_rex_bin()
    if not rex_bin:
        return False
    if kind == "pane":
        meta = get_pane_meta(ident)
    elif kind == "tab":
        meta = get_tab_meta(ident)
    else:
        meta = get_space_meta(ident)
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
