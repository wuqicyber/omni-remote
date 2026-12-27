"""Read-only Git status/diff and workspace file listing for herdr-remote.

All operations use argv-only subprocesses with `--no-optional-locks` (so they
never contend with an agent running git writes), strict path containment checks,
and tight byte/timeout bounds.
"""

from __future__ import annotations

import os
import posixpath
import shlex
import subprocess
import threading
import time

MAX_STATUS_FILES = 200
MAX_DIFF_BYTES = 80_000
MAX_FILE_LIST_CACHE = 4000
FILE_LIST_TTL = 10.0
GIT_TIMEOUT = 4.0

_SKIP_DIRS = frozenset({
    ".git", "node_modules", ".venv", "venv", "__pycache__", ".mypy_cache",
    ".pytest_cache", "dist", "build", ".next", ".turbo", "target", ".cache",
})

_file_list_lock = threading.Lock()
_file_list_cache: dict[tuple[str, str], tuple[float, list[str]]] = {}


def _run_git_local(cwd: str, args: list[str], timeout: float = GIT_TIMEOUT) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", "-C", cwd, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return proc.returncode, proc.stdout
    except (OSError, subprocess.SubprocessError):
        return 1, ""


def _run_git(cwd: str, args: list[str], *, remote: str | None = None,
             ssh_fn=None, timeout: float = GIT_TIMEOUT) -> tuple[int, str]:
    if not remote:
        return _run_git_local(cwd, args, timeout=timeout)
    if ssh_fn is None:
        return 1, ""
    cmd = " ".join(shlex.quote(tok) for tok in ["git", "--no-optional-locks", "-C", cwd, *args])
    try:
        code, raw = ssh_fn(remote, cmd, timeout=timeout)
    except Exception:
        return 1, ""
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw or "")
    return code, text


def is_safe_relpath(rel_path: str) -> bool:
    """Reject empty, absolute, NUL, leading-dash, or parent-traversing paths."""
    if not isinstance(rel_path, str) or not rel_path or "\x00" in rel_path or "\n" in rel_path or "\r" in rel_path:
        return False
    if rel_path.startswith("-") or rel_path.startswith("/") or rel_path.startswith("\\"):
        return False
    norm = posixpath.normpath(rel_path.replace("\\", "/"))
    if norm in (".", "..") or norm.startswith("../") or "/../" in norm:
        return False
    return True


def _parse_branch_header(line: str) -> tuple[str, int, int]:
    """Parse `## main...origin/main [ahead 2, behind 1]` -> `(branch, ahead, behind)`."""
    body = line[3:].strip() if line.startswith("## ") else line.strip()
    ahead = behind = 0
    if body.startswith("No commits yet on "):
        return body[len("No commits yet on "):].strip(), 0, 0
    if body.startswith("HEAD "):
        return "HEAD (detached)", 0, 0
    bracket_idx = body.rfind(" [")
    if bracket_idx >= 0 and body.endswith("]"):
        meta = body[bracket_idx + 2:-1]
        body = body[:bracket_idx]
        for part in meta.split(","):
            part = part.strip()
            if part.startswith("ahead "):
                try:
                    ahead = int(part[6:])
                except ValueError:
                    pass
            elif part.startswith("behind "):
                try:
                    behind = int(part[7:])
                except ValueError:
                    pass
    branch = body.split("...", 1)[0].strip()
    return branch, ahead, behind


def _parse_numstat(output: str) -> dict[str, tuple[int, int]]:
    stats: dict[str, tuple[int, int]] = {}
    for line in output.splitlines():
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        add_s, del_s, path = parts
        adds = int(add_s) if add_s.isdigit() else 0
        dels = int(del_s) if del_s.isdigit() else 0
        if " => " in path:
            path = path.split(" => ", 1)[1].rstrip("}")
        prev = stats.get(path, (0, 0))
        stats[path] = (prev[0] + adds, prev[1] + dels)
    return stats


def _unquote_git_path(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        s = s[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    if " -> " in s:
        s = s.split(" -> ", 1)[1]
    return s


def git_status(cwd: str, *, remote: str | None = None, ssh_fn=None) -> dict:
    """Return read-only Git branch and changed-file summary for `cwd`."""
    if not isinstance(cwd, str) or not cwd or (not remote and not os.path.isdir(cwd)):
        return {"is_repo": False, "branch": "", "ahead": 0, "behind": 0, "files": [], "error": ""}

    code, root_out = _run_git(cwd, ["rev-parse", "--show-toplevel"], remote=remote, ssh_fn=ssh_fn)
    root = root_out.strip()
    if code != 0 or not root:
        return {"is_repo": False, "branch": "", "ahead": 0, "behind": 0, "files": [], "error": ""}

    code, status_out = _run_git(
        root, ["-c", "core.quotepath=false", "status", "--porcelain=v1", "-b", "-uall"],
        remote=remote, ssh_fn=ssh_fn,
    )
    if code != 0:
        return {"is_repo": True, "branch": "", "ahead": 0, "behind": 0, "files": [], "error": "git status failed"}

    _, unstaged_num = _run_git(root, ["-c", "core.quotepath=false", "diff", "--numstat"], remote=remote, ssh_fn=ssh_fn)
    _, staged_num = _run_git(root, ["-c", "core.quotepath=false", "diff", "--cached", "--numstat"], remote=remote, ssh_fn=ssh_fn)
    unstaged_stats = _parse_numstat(unstaged_num)
    staged_stats = _parse_numstat(staged_num)

    branch = ""
    ahead = behind = 0
    files: list[dict] = []
    truncated = False
    for line in status_out.splitlines():
        if line.startswith("## "):
            branch, ahead, behind = _parse_branch_header(line)
            continue
        if len(line) < 4:
            continue
        x, y = line[0], line[1]
        rel = _unquote_git_path(line[3:])
        if not is_safe_relpath(rel):
            continue
        if x == "?" and y == "?":
            status_code = "?"
            staged = False
        elif x != " " and y != " ":
            status_code = y if y != " " else x
            staged = True
        elif x != " ":
            status_code = x
            staged = True
        else:
            status_code = y
            staged = False
        u_add, u_del = unstaged_stats.get(rel, (0, 0))
        s_add, s_del = staged_stats.get(rel, (0, 0))
        if len(files) >= MAX_STATUS_FILES:
            truncated = True
            break
        files.append({
            "path": rel,
            "status": status_code,
            "staged": staged,
            "unstaged": y != " " or status_code == "?",
            "additions": u_add + s_add,
            "deletions": u_del + s_del,
        })

    return {
        "is_repo": True,
        "branch": branch,
        "ahead": ahead,
        "behind": behind,
        "files": files,
        "truncated": truncated,
        "error": "",
    }


def _preview_untracked_file(root: str, rel_path: str, max_bytes: int) -> tuple[str, bool]:
    real_root = os.path.realpath(root)
    candidate = os.path.realpath(os.path.join(real_root, rel_path))
    try:
        if os.path.commonpath([real_root, candidate]) != real_root:
            return "", False
    except ValueError:
        return "", False
    if not os.path.isfile(candidate):
        return "", False
    try:
        with open(candidate, "rb") as fh:
            blob = fh.read(max_bytes + 1)
    except OSError:
        return "", False
    if b"\x00" in blob[:4096]:
        return f"--- /dev/null\n+++ b/{rel_path}\nBinary file (not shown)\n", False
    truncated = len(blob) > max_bytes
    text = blob[:max_bytes].decode("utf-8", errors="replace")
    lines = text.splitlines()
    body = "\n".join(f"+{ln}" for ln in lines)
    header = f"--- /dev/null\n+++ b/{rel_path}\n@@ -0,0 +1,{len(lines)} @@\n"
    return header + body + ("\n" if body else ""), truncated


def git_diff(cwd: str, rel_path: str, *, staged: bool = False, max_bytes: int = MAX_DIFF_BYTES,
             remote: str | None = None, ssh_fn=None) -> dict:
    """Return a capped read-only unified diff for one path inside `cwd`'s repo."""
    if not is_safe_relpath(rel_path):
        return {"diff": "", "truncated": False, "error": "invalid path"}
    if not isinstance(cwd, str) or not cwd or (not remote and not os.path.isdir(cwd)):
        return {"diff": "", "truncated": False, "error": "unavailable workspace"}

    code, root_out = _run_git(cwd, ["rev-parse", "--show-toplevel"], remote=remote, ssh_fn=ssh_fn)
    root = root_out.strip()
    if code != 0 or not root:
        return {"diff": "", "truncated": False, "error": "not a git repository"}

    if not remote:
        real_root = os.path.realpath(root)
        real_target = os.path.realpath(os.path.join(real_root, rel_path))
        try:
            if os.path.commonpath([real_root, real_target]) != real_root:
                return {"diff": "", "truncated": False, "error": "path outside repository"}
        except ValueError:
            return {"diff": "", "truncated": False, "error": "path outside repository"}

    args = ["-c", "core.quotepath=false", "diff", "--no-color"]
    if staged:
        args.append("--cached")
    args.extend(["--", rel_path])
    code, diff_out = _run_git(root, args, remote=remote, ssh_fn=ssh_fn)
    if code == 0 and not diff_out.strip() and staged:
        # Fall back to unstaged diff if caller asked for staged on a working-tree change.
        _, diff_out = _run_git(
            root, ["-c", "core.quotepath=false", "diff", "--no-color", "--", rel_path],
            remote=remote, ssh_fn=ssh_fn,
        )
    if not diff_out.strip() and not remote:
        preview, truncated = _preview_untracked_file(root, rel_path, max_bytes)
        if preview:
            return {"diff": preview, "truncated": truncated, "error": ""}

    truncated = False
    raw_bytes = diff_out.encode("utf-8", errors="replace")
    if len(raw_bytes) > max_bytes:
        diff_out = raw_bytes[:max_bytes].decode("utf-8", errors="ignore")
        truncated = True
    return {"diff": diff_out, "truncated": truncated, "error": ""}


def _walk_files_shallow(cwd: str, max_depth: int = 3) -> list[str]:
    found: list[str] = []
    base = cwd.rstrip(os.sep)
    base_depth = base.count(os.sep)
    try:
        for root, dirs, filenames in os.walk(base):
            depth = root.count(os.sep) - base_depth
            dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS and not d.startswith("."))
            if depth >= max_depth:
                dirs[:] = []
            rel_dir = os.path.relpath(root, base)
            for fn in sorted(filenames):
                if fn.startswith("."):
                    continue
                rel = fn if rel_dir == "." else os.path.join(rel_dir, fn).replace("\\", "/")
                found.append(rel)
                if len(found) >= MAX_FILE_LIST_CACHE:
                    return found
    except OSError:
        pass
    return found


def list_workspace_files(cwd: str, query: str = "", *, limit: int = 25,
                         remote: str | None = None, ssh_fn=None) -> list[str]:
    """List workspace files for `@file` autocomplete (10s cached per host+cwd)."""
    if not isinstance(cwd, str) or not cwd or (not remote and not os.path.isdir(cwd)):
        return []
    key = (remote or "local", cwd)
    now = time.monotonic()
    files: list[str] | None = None
    with _file_list_lock:
        entry = _file_list_cache.get(key)
        if entry and now - entry[0] < FILE_LIST_TTL:
            files = entry[1]

    if files is None:
        code, out = _run_git(
            cwd,
            ["-c", "core.quotepath=false", "ls-files", "--cached", "--others", "--exclude-standard"],
            remote=remote, ssh_fn=ssh_fn,
        )
        if code == 0 and out:
            files = [ln.strip() for ln in out.splitlines() if ln.strip() and is_safe_relpath(ln.strip())][:MAX_FILE_LIST_CACHE]
        elif not remote:
            files = _walk_files_shallow(cwd)
        else:
            files = []
        with _file_list_lock:
            _file_list_cache[key] = (now, files)
            if len(_file_list_cache) > 64:
                oldest = min(_file_list_cache.items(), key=lambda kv: kv[1][0])[0]
                _file_list_cache.pop(oldest, None)

    q = (query or "").strip().lower()
    cap = max(1, min(int(limit or 25), 50))
    if not q:
        return files[:cap]
    tokens = [tok for tok in q.split() if tok]
    matched: list[tuple[int, int, str]] = []
    for path in files:
        low = path.lower()
        if not all(tok in low for tok in tokens):
            continue
        base = posixpath.basename(low)
        rank = 0 if base.startswith(tokens[0]) else (1 if tokens[0] in base else 2)
        matched.append((rank, len(path), path))
    matched.sort()
    return [item[2] for item in matched[:cap]]
