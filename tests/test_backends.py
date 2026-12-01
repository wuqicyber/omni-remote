"""Unit tests for omni-remote multi-backend integration (herdr-core / hc and Rex)."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import time
import types
import unittest
from unittest import mock

from test_herdr_relay import loaded_relay

BACKENDS_PATH = Path(__file__).resolve().parents[1] / "relay" / "backends.py"


def load_backends():
    spec = importlib.util.spec_from_file_location("omni_backends_test", BACKENDS_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _proc(stdout="", returncode=0, stderr=""):
    return types.SimpleNamespace(stdout=stdout, stderr=stderr, returncode=returncode)


class BackendsUnitTests(unittest.TestCase):
    def test_key_normalization_for_hc_and_rex(self):
        mod = load_backends()
        self.assertEqual(mod.normalize_key("Escape", "rex"), "esc")
        self.assertEqual(mod.normalize_key("C-c", "rex"), "ctrl+c")
        self.assertEqual(mod.normalize_key("shift+Tab", "rex"), "shift+tab")
        self.assertEqual(mod.normalize_key("PageUp", "rex"), "pageup")
        self.assertEqual(mod.normalize_key("PageUp", "hc"), "pgup")
        self.assertEqual(mod.normalize_key("PageDown", "hc"), "pgdn")
        self.assertEqual(mod.normalize_key("Enter", "hc"), "enter")

    def test_poll_hc_maps_agent_and_shell_with_distinct_source(self):
        mod = load_backends()
        hc_ls = json.dumps({
            "terminals": [
                {
                    "address": "t1",
                    "state": "live",
                    "name": "reviewer",
                    "cwd": "/Users/dev/app",
                    "argv": ["claude"],
                    "rows": 40,
                    "title": "Reviewing auth.py",
                    "status": {"state": "blocked", "app": "claude", "msg": "Allow Bash?"},
                    "foreground": {"pid": 123, "name": "claude", "argv": ["claude"], "cwd": "/Users/dev/app"},
                },
                {
                    "address": "t2",
                    "state": "live",
                    "name": None,
                    "cwd": "/Users/dev/app",
                    "argv": ["zsh"],
                    "rows": 40,
                    "title": "",
                    "status": None,
                    "foreground": {"pid": 124, "name": "zsh", "argv": ["-zsh"], "cwd": "/Users/dev/app"},
                },
            ]
        })
        with mock.patch.object(mod, "find_hc_bin", return_value="/usr/local/bin/hc"), \
             mock.patch.object(mod, "find_herdr_app_bin", return_value=None), \
             mock.patch.object(mod, "_run_cmd", return_value=_proc(hc_ls)):
            agents, shells, workspaces, tabs = mod.poll_hc()

        self.assertEqual(len(agents), 1)
        self.assertEqual(agents[0]["pane_id"], "hc:t1")
        self.assertEqual(agents[0]["source"], "herdr-core")
        self.assertEqual(agents[0]["agent"], "claude")
        self.assertEqual(agents[0]["status"], "blocked")
        self.assertEqual(agents[0]["title"], "Allow Bash?")

        self.assertEqual(len(shells), 1)
        self.assertEqual(shells[0]["pane_id"], "hc:t2")
        self.assertEqual(shells[0]["source"], "herdr-core")
        self.assertEqual(len(workspaces), 1)
        self.assertEqual(workspaces[0]["source"], "herdr-core")
        self.assertEqual(len(tabs), 1)

    def test_compact_core_list_recognizes_agents_and_joins_only_the_focused_pane(self):
        mod = load_backends()
        live = [{"address": t, "state": "live", "cwd": "/repo/api"} for t in ("t1", "t2", "t3")]
        live[1].update(agent="omp", status="working")
        app = {"spaces": [{"id": "s1", "active": True, "tabs": [
            {"id": "a", "active": False, "terminals": [{"terminal": "t1", "pane": "p1"}]},
            {"id": "b", "active": True, "terminals": [
                {"terminal": "t2", "pane": "p2", "name": "Agent"},
                {"terminal": "t3", "pane": "p3"},
            ]},
        ]}]}
        with mock.patch.object(mod, "find_hc_bin", return_value="hc"), \
             mock.patch.object(mod, "find_herdr_app_bin", return_value="app"), \
             mock.patch.object(mod, "_run_cmd", side_effect=[
                 _proc(json.dumps({"terminals": live})), _proc(json.dumps(app)),
                 _proc(json.dumps({"space": "s1", "tab": "b", "focused_pane": "p2"})),
             ]):
            agents, shells, spaces, tabs = mod.poll_hc()
        self.assertEqual([(a["agent"], a["label"], a["status"], a["focused"], a["has_session"])
                          for a in agents], [("omp", "Agent", "working", True, False)])
        self.assertTrue(all(not pane["focused"] for pane in shells))
        self.assertEqual([t["focused"] for t in tabs], [False, True])
        self.assertEqual(spaces[0]["active_tab_id"], tabs[1]["tab_id"])

    def test_core_fallback_keeps_same_named_folders_and_raw_addresses_separate(self):
        mod = load_backends()
        live = [
            {"address": "box/t1", "cwd": "/remote/api", "state": "live"},
            {"address": "box_t1", "cwd": "/local/api", "state": "live"},
            {"address": "t2", "cwd": "/different/api", "state": "live"},
        ]
        with mock.patch.object(mod, "find_hc_bin", return_value="hc"), \
             mock.patch.object(mod, "find_herdr_app_bin", return_value=None), \
             mock.patch.object(mod, "_run_cmd", return_value=_proc(json.dumps({"terminals": live}))):
            _, shells, spaces, _ = mod.poll_hc()
        self.assertEqual(len({p["pane_id"] for p in shells}), 3)
        self.assertEqual(len({p["workspace_id"] for p in spaces}), 3)
        self.assertEqual([mod.get_pane_meta(p["pane_id"])["raw_id"] for p in shells],
                         ["box/t1", "box_t1", "t2"])

    def test_poll_rex_maps_sessions_windows_agents_and_shells(self):
        mod = load_backends()
        sid = "session:01a1ecac-f941-7db7-a626-1b2c73a5e5be"
        wid = "window:01a1ecac-f942-73f3-bb3b-2afe844576d5"
        bid1 = "block:01a1ecaf-07ab-7a93-bd98-9cea0233f8e9"
        bid2 = "block:01a1ecaf-5fbe-7036-9626-027a19c38813"
        ref = "1b3d9f8a-2c4e-4a6b-8d0f-112233445566"
        resume = {"owner": {"pid": 44}, "program": "codex", "command": ["codex", "resume", ref],
                  "trusted": True, "chosen": True}

        def fake_run(argv, timeout=8.0):
            if "ls" in argv:
                return _proc(json.dumps({"sessions": [{"session_id": sid, "label": "Work"}]}))
            if "whoami" in argv:
                return _proc(json.dumps({"endpoint": "unix:///rex.sock", "host_id": "host:local"}))
            if "inspect" in argv:
                return _proc(json.dumps({
                    "session_id": sid,
                    "label": "Work",
                    "active_window_id": wid,
                    "windows": [{
                        "window_id": wid,
                        "label": "Backend",
                        "focused_block_id": bid1,
                        "layers": [{
                            "kind": "tiled",
                            "layout": {"split": {
                                "before": {"block_id": bid1, "rect": [0, 0, 0.65, 1]},
                                "after": {"block_id": bid2, "rect": [0.65, 0, 0.35, 1]},
                            }},
                            "blocks": [
                                {"block_id": bid1, "label": "codex-main", "host_id": "host:local",
                                 "creator_name": "com.superlogical.terminal"},
                                {"block_id": bid2, "label": "shell", "creator_name": "com.superlogical.terminal"},
                            ]
                        }],
                    }],
                }))
            if argv[-1] == "process":
                if bid1 in argv:
                    return _proc(json.dumps({"foreground": {"name": "codex", "cwd": "/repo/api", "pid": 44}}))
                return _proc(json.dumps({"foreground": {"name": "zsh", "cwd": "/repo/api"}}))
            if argv[-1] == "program_status":
                if bid1 in argv:
                    return _proc(json.dumps({"records": [{"state": "working", "app": "codex", "msg": "Running tests"}]}))
                return _proc(json.dumps({"records": []}))
            if argv[-1] == "program_resume_records":
                return _proc(json.dumps({"records": [resume] if bid1 in argv else []}))
            if argv[-1] == "title":
                return _proc(json.dumps({"title": ""}))
            return _proc("", returncode=1)

        with mock.patch.object(mod, "find_rex_bin", return_value="/usr/local/bin/rex"), \
             mock.patch.object(mod, "_run_cmd", side_effect=fake_run):
            agents, shells, workspaces, tabs = mod.poll_rex()

        self.assertEqual(len(agents), 1)
        self.assertEqual(agents[0]["pane_id"], f"rex:{bid1}")
        self.assertEqual(agents[0]["source"], "rex")
        self.assertEqual(agents[0]["agent"], "codex")
        self.assertEqual(agents[0]["status"], "working")
        self.assertEqual(agents[0]["workspace_label"], "Work")
        self.assertTrue(agents[0]["focused"])
        self.assertTrue(agents[0]["has_session"])
        self.assertNotIn(ref, json.dumps(agents[0]))
        self.assertEqual(mod.get_pane_meta(f"rex:{bid1}")["session_ref"]["value"], ref)

        self.assertEqual(len(shells), 1)
        self.assertEqual(shells[0]["pane_id"], f"rex:{bid2}")
        self.assertEqual(shells[0]["source"], "rex")
        self.assertEqual(workspaces[0]["workspace_id"], f"rex:{sid}")
        self.assertEqual(workspaces[0]["source"], "rex")
        self.assertEqual(tabs[0]["tab_id"], f"rex:{wid}")
        self.assertEqual(tabs[0]["pane_rects"], [
            {"pane_id": f"rex:{bid1}", "rect": [0, 0, 0.65, 1]},
            {"pane_id": f"rex:{bid2}", "rect": [0.65, 0, 0.35, 1]},
        ])

    def test_rex_session_hint_requires_exact_arguments_and_a_live_owner(self):
        mod = load_backends()
        session_path = "/home/me/.omp/agent/sessions/one.jsonl"
        record = {"owner": {"pid": 42}, "program": "omp",
                  "command": ["omp", "--resume=" + session_path], "chosen": True, "trusted": True}
        process = {"name": "omp", "pid": 42}
        ref, token = mod._rex_chat_binding("omp", "s1", "b1", [process], [record])
        self.assertEqual(ref, {"agent": "omp", "kind": "path", "value": session_path})
        self.assertNotEqual(token, mod._rex_chat_binding("omp", "s1", "b2", [process], [record])[1])
        for changed in ({"trusted": False}, {"chosen": False}, {"owner": {"pid": 43}},
                        {"command": ["omp"]}, {"command": ["omp", "--prompt", session_path]},
                        {"command": ["omp", "--resume", "relative.jsonl"]}):
            with self.subTest(changed=changed):
                self.assertEqual(mod._rex_chat_binding("omp", "s1", "b1", [process],
                                                      [{**record, **changed}]), (None, None))

    def test_rex_untrusted_record_never_supplies_a_target_or_private_data(self):
        mod = load_backends()
        record = {"owner": {"pid": 42}, "program": "omp",
                  "command": ["omp", "--resume", "/private/example.jsonl"],
                  "chosen": True, "trusted": False, "untrusted_reason": "no_rule"}
        self.assertEqual(mod._rex_chat_binding("omp", "s1", "b1", [{"name": "omp", "pid": 42}], [record]),
                         (None, None))
        self.assertEqual(mod._rex_chat_reason([record]), "rex-no-rule")

    def test_rex_trusted_claude_with_a_model_flag_still_binds_the_same_session(self):
        mod = load_backends()
        ref = "4394937c-b07a-4bd5-b6d0-034e7091ff1f"
        owner = {"pid": 42, "name": "2.1.332", "invoked_path": "/bin/claude"}
        record = {"owner": {"pid": 42}, "program": "claude", "chosen": True, "trusted": True}
        prefix = ["claude", "--resume", ref]
        record["command"] = prefix + ["--model", "opus", "--permission-mode=default"]
        self.assertEqual(mod._rex_chat_binding("claude", "s1", "b1", [owner], [record])[0],
                         {"agent": "claude", "kind": "id", "value": ref})
        for suffix in (["--fork-session"], ["--resume", ref], ["--model", "--continue"]):
            with self.subTest(suffix=suffix):
                record["command"] = prefix + suffix
                self.assertEqual(mod._rex_chat_binding("claude", "s1", "b1", [owner], [record]), (None, None))

    def test_rex_bridge_rejects_remote_or_changed_owners_and_keeps_pending_identity(self):
        mod = load_backends()
        with tempfile.TemporaryDirectory() as root:
            file = Path(root) / "session.jsonl"
            file.touch()
            record = {"pid": 42, "nonce": "4394937c-b07a-4bd5-b6d0-034e7091ff1f", "path": str(file)}
            fg = {"pid": 42, "invoked_path": "/fixture/omp", "name": "bun"}
            block = {"block_id": "block:a", "host_id": "host:local"}
            view = {"windows": [{"layers": [{"blocks": [block]}]}]}
            meta = {"chat_binding": "omp-bridge", "session_id": "session:1", "raw_id": "block:a",
                    "host_id": "host:local"}
            with mock.patch.object(mod, "_private_chat_record", return_value=record), \
                 mock.patch.object(mod, "_run_json", return_value=view), \
                 mock.patch.object(mod, "_rex_block_call", return_value={"foreground": fg}):
                ref, token, opted_in = mod._rex_omp_binding("session:1", "block:a", fg)
                self.assertTrue(opted_in)
                self.assertEqual(ref, {"agent": "omp", "kind": "path", "value": str(file)})
                self.assertTrue(mod._rex_chat_is_current("rex", meta, token))
                block["host_id"] = "host:remote"
                self.assertFalse(mod._rex_chat_is_current("rex", meta, token))
                block["host_id"] = "host:local"
                fg["pid"] = 43
                self.assertFalse(mod._rex_chat_is_current("rex", meta, token))
                fg["pid"] = 42
                record["path"] = None  # `/new` must not reveal the previous saved session.
                self.assertEqual(mod._rex_omp_binding("session:1", "block:a", fg), (None, None, True))
                self.assertFalse(mod._rex_chat_is_current("rex", meta, token))

    def test_native_tab_receipts_name_the_created_terminal_without_changing_focus(self):
        mod = load_backends()
        self.assertEqual(mod._launch_programs("/repo"), ["shell"])
        self.assertEqual(mod._launch_programs("relative"), [])
        core = {"backend": "hc", "raw_id": "desk-1", "folder": "/repo"}
        rex = {"backend": "rex", "raw_id": "session:1", "active_tab": "rex:window:2",
               "launch_dirs": {"rex:window:1": "/repo/chosen", "rex:window:2": "/other"}}
        with mock.patch.object(mod, "get_space_meta", side_effect=[core, rex, rex, rex]), \
             mock.patch.object(mod, "find_herdr_app_bin", return_value="herdr-app"), \
             mock.patch.object(mod, "find_rex_bin", return_value="rex"), \
             mock.patch.dict(os.environ, {"OMNI_ENABLE_HC": "1", "OMNI_ENABLE_REX": "1"}), \
             mock.patch.object(mod, "_run_json", side_effect=[
                 {"space": "desk-1", "tab": "tb2", "terminal": "t42"},
                 {"window_id": "window:3", "block_ids": ["block:4"]},
             ]) as run:
            self.assertEqual(mod.create_tab("hc:ws:desk-1"),
                             {"tab_id": "hc:tab:tb2", "pane_id": "hc:t42"})
            self.assertEqual(mod.create_tab("rex:session:1", from_tab="rex:window:1"),
                             {"tab_id": "rex:window:3", "pane_id": "rex:block:4"})
            self.assertEqual(mod.create_tab("rex:session:1", program="omp"),
                             {"reason": "program-unavailable"})
            self.assertEqual(mod.create_tab("rex:session:1", from_tab="rex:window:elsewhere"),
                             {"reason": "target-unavailable"})
        self.assertEqual(run.call_args_list[0].args[0][:3], ["herdr-app", "do", "tab.new"])
        self.assertEqual(json.loads(run.call_args_list[0].args[0][3]), {
            "space": "desk-1", "folder": "/repo", "focus": False,
        })
        self.assertEqual(run.call_args_list[1].args[0],
                         ["rex", "--autostart=false", "window", "new", "-s", "session:1",
                          "--focus=false", "--cwd", "/repo/chosen", "--json"])

    @unittest.skipUnless(hasattr(os, "getuid") and shutil.which("node"), "POSIX and Node required")
    def test_omp_bridge_tracks_switches_and_core_rejects_an_old_foreground(self):
        mod = load_backends()
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / ".cache" / "omni-remote" / "core-chat"
            first, next_session = Path(root) / "first.jsonl", Path(root) / "second.jsonl"
            first.touch()
            next_session.touch()
            node = subprocess.run(["node", "--input-type=module", "-", Path(mod._CORE_CHAT_EXTENSION).as_uri(),
                                   str(first), str(next_session)],
                                  input="""
import { existsSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
const [uri, first, second] = process.argv.slice(2);
const bridge = (await import(uri)).default;
const hooks = new Map();
let path = first;
const context = {hasUI: true, sessionManager: {getSessionFile: () => path}};
const f = join(process.env.HOME, '.cache', 'omni-remote', 'core-chat', 't42.json');
bridge({on: (name, handler) => hooks.set(name, handler)});
hooks.get('session_start')({}, context);
const initial = JSON.parse(readFileSync(f, 'utf8'));
hooks.get('session_before_switch')();
const cleared = !existsSync(f);
path = second;
hooks.get('session_switch')({}, context);
const latest = JSON.parse(readFileSync(f, 'utf8'));
hooks.get('session_shutdown')();
console.log(JSON.stringify({initial, latest, cleared, shutdown: !existsSync(f)}));
""", env={**os.environ, "HOME": root, "HC_TERMINAL_ID": "t42", "REX_BLOCK": ""},
                                  capture_output=True, text=True,
                                  check=True, timeout=4)
            result = json.loads(node.stdout)
            self.assertTrue(result["cleared"] and result["shutdown"])
            self.assertEqual(result["initial"]["path"], str(first))
            self.assertEqual(result["latest"]["path"], str(next_session))
            record = directory / "t42.json"
            record.write_text(json.dumps(result["latest"]))
            record.chmod(0o600)
            live = {"address": "t42", "state": "live", "foreground": {
                "pid": result["latest"]["pid"], "argv": ["/tools/omp"], "name": "bun"}}
            with mock.patch.object(mod, "_CORE_CHAT_DIR", str(directory)), \
                 mock.patch.object(mod, "_run_json", return_value=live) as hc:
                ref, token = mod._hc_chat_binding("hc", "t42")
                self.assertEqual(ref, {"agent": "omp", "kind": "path", "value": str(next_session)})
                record.write_text(json.dumps(result["initial"]))
                self.assertNotEqual(mod._hc_chat_binding("hc", "t42")[1], token)
                live["foreground"]["pid"] += 1
                self.assertEqual(mod._hc_chat_binding("hc", "t42"), (None, None))
                self.assertGreater(hc.call_count, 0)
                old = time.time() - 120
                os.utime(record, (old, old))
                hc.reset_mock()
                self.assertEqual(mod._hc_chat_binding("hc", "t42"), (None, None))
                hc.assert_not_called()

    def test_core_snapshot_preserves_color_and_omits_the_hidden_primary_screen(self):
        mod = load_backends()
        start = b"\x18\x1b[!p\x1b[H\x1b[2J\x1b[3g\x1b[9G\x1bH\x1b[H"
        body = b"  \x1b[32mOK\x1b[0m\r\n  second row"
        trailer = b"\x1b[2;1H\x1b]2;private title\x1b\\\x1b[?9001l"
        self.assertEqual(mod._core_paint_rows(start + body + trailer), "  \x1b[32mOK\x1b[0m\n  second row")
        self.assertEqual(mod._core_paint_rows(
            start + b"hidden primary\x1b[?1049h\x1b[!p\x1b[H" + body + trailer),
            "  \x1b[32mOK\x1b[0m\n  second row")
        self.assertIsNone(mod._core_paint_rows(start + b"ABC\x1b[2D!" + trailer))
        self.assertIsNone(mod._core_paint_rows(start + body))

    def test_core_agent_view_never_requests_stitched_history_even_on_color_fallback(self):
        mod = load_backends()
        with mock.patch.object(mod, "get_pane_meta", return_value={
            "backend": "hc", "raw_id": "t1", "pane_kind": "agent",
        }), mock.patch.object(mod, "find_hc_bin", return_value="hc"), \
             mock.patch.object(mod, "_hc_observer_screen", side_effect=["\x1b[32mOK", None]) as observe, \
             mock.patch.object(mod, "_run_cmd", return_value=_proc("screen only\n")) as run:
            self.assertEqual(mod.read_pane_output("hc:t1", 200, "ansi"), "\x1b[32mOK")
            run.assert_not_called()
            self.assertEqual(mod.read_pane_output("hc:t1", 200, "ansi"), "screen only")
            run.assert_called_once_with(["hc", "read", "--lines", "0", "t1"], timeout=8.0)
            self.assertEqual(observe.call_args_list, [mock.call("hc", "t1")] * 2)

    def test_rex_workspace_is_not_a_focus_target_and_capture_obeys_wrap(self):
        mod = load_backends()
        meta = {"backend": "rex", "raw_id": "block:1", "session_id": "session:1"}
        with mock.patch.object(mod, "get_pane_meta", return_value=meta), \
             mock.patch.object(mod, "find_rex_bin", return_value="rex"), \
             mock.patch.object(mod, "_run_cmd", side_effect=[_proc("long\nline\n"), _proc("longline\n")]) as run:
            self.assertFalse(mod.focus_target("workspace", "rex:session:1"))
            run.assert_not_called()
            self.assertEqual(mod.read_pane_output("rex:block:1", 2, "ansi", source="recent"), "long\nline")
            self.assertEqual(mod.read_pane_output("rex:block:1", 2, "ansi", source="recent-unwrapped"), "longline")
        self.assertNotIn("--unwrap", run.call_args_list[0].args[0])
        self.assertIn("--unwrap", run.call_args_list[1].args[0])

    def test_relay_routes_rex_and_hc_ids_and_passes_valid_id(self):
        with loaded_relay() as relay:
            self.assertTrue(relay.valid_id("hc:t1"))
            self.assertTrue(relay.valid_id("rex:block:01a1ecaf-07ab-7a93-bd98-9cea0233f8e9"))
            self.assertTrue(relay.valid_id("rex:session:01a1ecac-f941-7db7-a626-1b2c73a5e5be"))

            with mock.patch.object(relay.backends, "read_pane_output", return_value="hello from rex") as read_mock:
                out = relay.read_pane("rex:block:01a1ecaf-07ab-7a93-bd98-9cea0233f8e9")
            self.assertEqual(out, "hello from rex")
            read_mock.assert_called_once()

    def test_hc_double_enter_guard_suppresses_immediate_duplicate_enter(self):
        mod = load_backends()
        calls = []
        def fake_run(argv, timeout=8.0):
            calls.append(argv)
            return _proc("", returncode=0)

        with mod._lock:
            mod._pane_meta["hc:t9"] = {"backend": "hc", "raw_id": "t9"}
        with mock.patch.object(mod, "find_hc_bin", return_value="/usr/local/bin/hc"), \
             mock.patch.object(mod, "_run_cmd", side_effect=fake_run):
            self.assertTrue(mod.send_text("hc:t9", "hello", submit=False))
            self.assertTrue(mod.send_keys("hc:t9", ["Enter"]))
        # Only `hc send`, no duplicate `hc keys ... enter`.
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1], "send")

    def test_hc_blocked_send_is_not_retried_or_automatically_forced(self):
        mod = load_backends()
        with mock.patch.object(mod, "get_pane_meta", return_value={"backend": "hc", "raw_id": "t9"}), \
             mock.patch.object(mod, "find_hc_bin", return_value="hc"), \
             mock.patch.object(mod, "_run_cmd", side_effect=[
                 _proc(returncode=9), _proc(returncode=0),
             ]) as run:
            self.assertFalse(mod.send_text("hc:t9", "ordinary prompt", submit=True))
            run.assert_called_once_with(["hc", "send", "t9", "ordinary prompt"], timeout=10.0)
            self.assertTrue(mod.send_text("hc:t9", "yes", submit=True, force=True))
        self.assertEqual(run.call_args_list[-1], mock.call(
            ["hc", "send", "--force", "t9", "yes"], timeout=10.0))

    def test_reclassified_backend_pane_refuses_before_input(self):
        mod = load_backends()
        meta = {"backend": "rex", "raw_id": "block:1", "session_id": "session:1", "pane_kind": "shell"}
        with mock.patch.object(mod, "get_pane_meta", return_value=meta), \
             mock.patch.object(mod, "_run_cmd") as run:
            self.assertIs(mod.send_text_result("rex:block:1", "hello", True, pane_kind="agent"),
                          mod.Delivery.UNAVAILABLE)
            self.assertIs(mod.send_keys_result("rex:block:1", ["1"], pane_kind="agent"),
                          mod.Delivery.UNAVAILABLE)
        run.assert_not_called()

    def test_core_chat_write_requires_the_same_current_bridge_binding(self):
        mod = load_backends()
        meta = {"backend": "hc", "raw_id": "t9", "pane_kind": "agent", "chat_target": "old"}
        with mock.patch.object(mod, "get_pane_meta", return_value=meta), \
             mock.patch.object(mod, "find_hc_bin", return_value="hc"), \
             mock.patch.object(mod, "_hc_chat_binding", return_value=({"agent": "omp"}, "new")), \
             mock.patch.object(mod, "_run_cmd") as send:
            self.assertIs(mod.send_text_result("hc:t9", "hi", True, pane_kind="agent", chat_target="old"),
                          mod.Delivery.UNAVAILABLE)
            self.assertIs(mod.send_keys_result("hc:t9", ["Enter"], pane_kind="agent", chat_target="old"),
                          mod.Delivery.UNAVAILABLE)
            send.assert_not_called()

    def test_a_prefilled_custom_command_is_never_submitted_to_a_replaced_shell(self):
        mod = load_backends()
        meta = {"backend": "rex", "raw_id": "block:1", "session_id": "session:1", "pane_kind": "shell"}
        with mock.patch.object(mod, "get_pane_meta", return_value=meta), \
             mock.patch.object(mod, "find_rex_bin", return_value="rex"), \
             mock.patch.object(mod, "_rex_block_call", side_effect=[
                 {"foreground": {"name": "claude"}}, {"foreground": {"name": "-zsh"}},
                 {"foreground": {"name": "codex"}},
             ]), mock.patch.object(mod, "_run_cmd", return_value=_proc()) as send:
            self.assertIs(mod.send_text_result("rex:block:1", "do something", True,
                                              pane_kind="shell", require_shell=True), mod.Delivery.UNAVAILABLE)
            send.assert_not_called()
            self.assertIs(mod.send_text_result("rex:block:1", "do something", True,
                                              pane_kind="shell", require_shell=True), mod.Delivery.UNCONFIRMED)
            send.assert_called_once_with(["rex", "--autostart=false", "send", "-s", "session:1", "-b",
                                          "block:1", "do something"], timeout=8.0)

    def test_rex_submit_enter_failure_keeps_delivery_unconfirmed(self):
        mod = load_backends()
        meta = {"backend": "rex", "raw_id": "block:1", "session_id": "session:1", "pane_kind": "shell"}
        with mock.patch.object(mod, "get_pane_meta", return_value=meta), \
             mock.patch.object(mod, "find_rex_bin", return_value="rex"), \
             mock.patch.object(mod, "_run_cmd", side_effect=[_proc(), _proc(returncode=1)]) as run:
            delivery = mod.send_text_result("rex:block:1", "hello", True, pane_kind="shell")
        self.assertIs(delivery, mod.Delivery.UNCONFIRMED)
        self.assertEqual(run.call_args_list, [
            mock.call(["rex", "--autostart=false", "send", "-s", "session:1", "-b", "block:1",
                       "hello"], timeout=8.0),
            mock.call(["rex", "--autostart=false", "send-key", "-s", "session:1", "-b", "block:1",
                       "enter"], timeout=8.0),
        ])

    def test_rex_does_not_submit_if_session_changes_after_paste(self):
        mod = load_backends()
        meta = {"backend": "rex", "raw_id": "block:1", "session_id": "session:1",
                "pane_kind": "agent", "chat_target": "first"}
        with mock.patch.object(mod, "get_pane_meta", return_value=meta), \
             mock.patch.object(mod, "find_rex_bin", return_value="rex"), \
             mock.patch.object(mod, "_rex_chat_is_current", side_effect=[True, False]), \
             mock.patch.object(mod, "_run_cmd", return_value=_proc()) as run:
            self.assertIs(mod.send_text_result("rex:block:1", "reply", True, pane_kind="agent",
                                              chat_target="stale"), mod.Delivery.UNAVAILABLE)
            run.assert_not_called()
            self.assertIs(mod.send_text_result("rex:block:1", "reply", True, pane_kind="agent",
                                              chat_target="first"), mod.Delivery.UNCONFIRMED)
        run.assert_called_once_with(["rex", "--autostart=false", "send", "-s", "session:1", "-b",
                                     "block:1", "reply"], timeout=8.0)

    def test_live_proc_binds_core_agy_and_omp_without_hooks_and_invalidates_on_change(self):
        mod = load_backends()
        cid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        other_cid = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
        with tempfile.TemporaryDirectory() as root:
            agy_dir = Path(root) / "agy"
            transcript_file = agy_dir / "brain" / cid / ".system_generated" / "logs" / "transcript_full.jsonl"
            transcript_file.parent.mkdir(parents=True)
            transcript_file.write_text('{"step_index":0,"type":"USER_INPUT","content":"hi"}\n')
            lock_file = agy_dir / "presence" / f"{cid}.lock"
            lock_file.parent.mkdir(parents=True)
            lock_file.touch()
            other_lock = agy_dir / "presence" / f"{other_cid}.lock"
            other_lock.touch()

            omp_dir = Path(root) / "omp"
            omp_jsonl = omp_dir / "agent" / "sessions" / "proj" / f"2026-11-29_{cid}.jsonl"
            omp_jsonl.parent.mkdir(parents=True)
            omp_jsonl.write_text('{"type":"message"}\n')

            procs = {
                101: {"pid": 101, "ppid": 100, "pgid": 101, "tty": "ttys001", "interactive": True,
                      "started": "Sun Nov 29 01:00:00 2026", "agent": "agy"},
                102: {"pid": 102, "ppid": 100, "pgid": 102, "tty": "ttys002", "interactive": True,
                      "started": "Sun Nov 29 01:00:00 2026", "agent": "omp"},
            }
            open_map = {101: [str(lock_file)], 102: [str(omp_jsonl)]}

            def fake_hc(argv, timeout=8.0):
                if argv[1] == "ls":
                    # Compact hc ls omits foreground and even omits agent for agy.
                    return _proc(json.dumps({"terminals": [
                        {"address": "t1", "state": "live", "cwd": "/repo/one"},
                        {"address": "t2", "state": "live", "agent": "omp", "cwd": "/repo/one"},
                    ]}))
                if argv[1] == "get" and argv[2] == "t1":
                    return _proc(json.dumps({
                        "address": "t1", "state": "live", "rows": 40, "title": "Antigravity",
                        "foreground": {"pid": 101, "name": "agy", "argv": ["agy"], "cwd": "/repo/one"},
                    }))
                if argv[1] == "get" and argv[2] == "t2":
                    return _proc(json.dumps({
                        "address": "t2", "state": "live", "rows": 40, "title": "π > one",
                        "foreground": {"pid": 102, "name": "omp", "argv": ["omp"], "cwd": "/repo/one"},
                    }))
                return _proc("", returncode=1)

            with mock.patch.object(mod, "find_hc_bin", return_value="hc"), \
                 mock.patch.object(mod, "find_herdr_app_bin", return_value=None), \
                 mock.patch.object(mod, "_AGY_DATA_DIR", str(agy_dir)), \
                 mock.patch.object(mod, "_OMP_DIR", str(omp_dir)), \
                 mock.patch.object(mod, "_CORE_AGENT_CHAT_DIR", str(Path(root) / "no-hooks")), \
                 mock.patch.object(mod, "_CORE_CHAT_DIR", str(Path(root) / "no-omp")), \
                 mock.patch.object(mod, "_run_cmd", side_effect=fake_hc), \
                 mock.patch.object(mod, "_chat_process", side_effect=lambda p: procs.get(p, {})), \
                 mock.patch.object(mod, "_open_files_for_pids", side_effect=lambda ps: [f for p in ps for f in open_map.get(p, [])]):
                agents, shells, _, _ = mod.poll_hc()
                self.assertEqual(shells, [])
                by_id = {a["pane_id"]: a for a in agents}
                self.assertEqual(by_id["hc:t1"]["agent"], "agy")
                self.assertTrue(by_id["hc:t1"]["has_session"])
                self.assertEqual(mod.get_pane_meta("hc:t1")["session_ref"], {"agent": "agy", "kind": "id", "value": cid})
                self.assertNotIn(cid, json.dumps(by_id["hc:t1"]))
                self.assertTrue(mod.core_chat_current(mod.get_pane_meta("hc:t1"), by_id["hc:t1"]["chat_target"]))

                self.assertEqual(by_id["hc:t2"]["agent"], "omp")
                self.assertTrue(by_id["hc:t2"]["has_session"])
                self.assertEqual(mod.get_pane_meta("hc:t2")["session_ref"],
                                 {"agent": "omp", "kind": "path", "value": str(omp_jsonl.resolve())})
                self.assertTrue(mod.core_chat_current(mod.get_pane_meta("hc:t2"), by_id["hc:t2"]["chat_target"]))

                # After /clear in agy (lock points to new UUID with no transcript yet) -> invalidates cleanly.
                open_map[101] = [str(other_lock)]
                self.assertFalse(mod.core_chat_current(mod.get_pane_meta("hc:t1"), by_id["hc:t1"]["chat_target"]))
                # Ambiguous multi-lock -> never guesses.
                open_map[101] = [str(lock_file), str(other_lock)]
                self.assertEqual(mod._probe_live_session("agy", [101]), None)

    def test_live_proc_binds_rex_without_resume_rule_and_verifies_host_and_claude_codex(self):
        mod = load_backends()
        cid = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
        codex_id = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
        with tempfile.TemporaryDirectory() as root:
            claude_sessions = Path(root) / "claude-sessions"
            claude_sessions.mkdir()
            (claude_sessions / "201.json").write_text(json.dumps({"pid": 201, "sessionId": cid}))

            codex_sessions = Path(root) / "codex-sessions" / "2026" / "11" / "29"
            codex_sessions.mkdir(parents=True)
            rollout = codex_sessions / f"rollout-2026-11-29-{codex_id}.jsonl"
            rollout.write_text('{"type":"response_item"}\n')

            procs = {
                201: {"pid": 201, "ppid": 200, "pgid": 201, "tty": "ttys010", "interactive": True,
                      "started": "Sun Nov 29 02:00:00 2026", "agent": "claude"},
                202: {"pid": 202, "ppid": 200, "pgid": 202, "tty": "ttys011", "interactive": True,
                      "started": "Sun Nov 29 02:00:00 2026", "agent": "codex"},
                203: {"pid": 203, "ppid": 1, "pgid": 203, "tty": "??", "interactive": False,
                      "started": "Sun Nov 29 02:00:00 2026", "agent": "codex"},
            }
            block_host = {"host_id": "host:local"}
            sid, wid, bid1, bid2 = "session:1", "window:1", "block:c1", "block:c2"
            view = {"windows": [{"window_id": wid, "layers": [{"kind": "tiled", "blocks": [
                {"block_id": bid1, "host_id": "host:local", "creator_name": "com.superlogical.terminal"},
                {"block_id": bid2, "host_id": "host:local", "creator_name": "com.superlogical.terminal"},
            ]}]}]}
            details = {
                bid1: {"process": {"foreground": {"pid": 201, "name": "claude", "cwd": "/same"}},
                       "status_records": [], "resume_records": [], "title": ""},
                bid2: {"process": {"foreground": {"pid": 202, "name": "codex", "cwd": "/same"}},
                       "status_records": [], "resume_records": [], "title": ""},
            }

            def fake_rex(argv, timeout=8.0):
                if "ls" in argv:
                    return _proc(json.dumps({"sessions": [{"session_id": sid}]}))
                if "inspect" in argv:
                    view["windows"][0]["layers"][0]["blocks"][0]["host_id"] = block_host["host_id"]
                    return _proc(json.dumps(view))
                return _proc("", returncode=1)

            with mock.patch.object(mod, "find_rex_bin", return_value="rex"), \
                 mock.patch.object(mod, "_CLAUDE_SESSIONS_DIR", str(claude_sessions)), \
                 mock.patch.object(mod, "_CODEX_SESSIONS_DIR", str(Path(root) / "codex-sessions")), \
                 mock.patch.object(mod, "_REX_AGENT_CHAT_DIR", str(Path(root) / "no-hooks")), \
                 mock.patch.object(mod, "_REX_CHAT_DIR", str(Path(root) / "no-omp")), \
                 mock.patch.object(mod, "_run_cmd", side_effect=fake_rex), \
                 mock.patch.object(mod, "_rex_local_host", return_value="host:local"), \
                 mock.patch.object(mod, "_rex_block_details", side_effect=lambda _b, _s, bid: details[bid]), \
                 mock.patch.object(mod, "_rex_block_call", side_effect=lambda _b, _s, bid, _m: details[bid]["process"]), \
                 mock.patch.object(mod, "_chat_process", side_effect=lambda p: procs.get(p, {})), \
                 mock.patch.object(mod, "_open_files_for_pids", side_effect=lambda ps: [str(rollout)] if 202 in ps else []):
                agents, _, _, _ = mod.poll_rex()
                by_id = {a["pane_id"]: a for a in agents}
                self.assertTrue(by_id[f"rex:{bid1}"]["has_session"])
                self.assertTrue(by_id[f"rex:{bid2}"]["has_session"])
                meta1 = mod.get_pane_meta(f"rex:{bid1}")
                meta2 = mod.get_pane_meta(f"rex:{bid2}")
                self.assertEqual(meta1["chat_binding"], "live-proc")
                self.assertEqual(meta1["session_ref"], {"agent": "claude", "kind": "id", "value": cid})
                self.assertEqual(meta2["session_ref"]["value"], codex_id)
                self.assertTrue(mod.rex_bridge_chat_current(meta1, by_id[f"rex:{bid1}"]["chat_target"]))
                # Moving block off local host invalidates live-proc immediately.
                block_host["host_id"] = "host:remote"
                self.assertFalse(mod.rex_bridge_chat_current(meta1, by_id[f"rex:{bid1}"]["chat_target"]))
                # Detached daemon PID (tty=??) never binds.
                self.assertEqual(mod._live_proc_chat_binding("rex", bid2, {"pid": 203, "name": "codex"}, "codex"),
                                 (None, None))

    def test_codex_managed_daemon_binds_unambiguously_and_refuses_ambiguity(self):
        mod = load_backends()
        tid1 = "11111111-1111-4111-8111-111111111111"
        tid2 = "22222222-2222-4222-8222-222222222222"
        with tempfile.TemporaryDirectory() as home:
            home_path = Path(home)
            daemon_dir = home_path / "app-server-daemon"
            daemon_dir.mkdir()
            (daemon_dir / "daemon.pid").write_text(json.dumps({"pid": 4242}), encoding="utf-8")
            sessions = home_path / "sessions" / "2026" / "12" / "01"
            locks = home_path / "thread-writer-locks"
            sessions.mkdir(parents=True)
            locks.mkdir(parents=True)
            rollout1 = sessions / f"rollout-2026-12-01T00-00-00-{tid1}.jsonl"
            rollout2 = sessions / f"rollout-2026-12-01T00-00-01-{tid2}.jsonl"
            rollout1.write_text('{"type":"session_meta"}\n', encoding="utf-8")
            rollout2.write_text('{"type":"session_meta"}\n', encoding="utf-8")
            lock1 = locks / f"{tid1}.lock"
            lock2 = locks / f"{tid2}.lock"
            lock1.write_text("", encoding="utf-8")
            lock2.write_text("", encoding="utf-8")

            db = sqlite3.connect(home_path / "state_5.sqlite")
            db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, cwd TEXT, name TEXT, title TEXT, rollout_path TEXT, archived INTEGER)")
            db.execute("INSERT INTO threads VALUES (?, ?, ?, ?, ?, 0)", (tid1, "/repo/alpha", "", "Fix mobile layout", str(rollout1)))
            db.execute("INSERT INTO threads VALUES (?, ?, ?, ?, ?, 0)", (tid2, "/repo/alpha", "", "Audit auth flow", str(rollout2)))
            db.commit()
            db.close()

            with mock.patch.object(mod, "_CODEX_SESSIONS_DIR", str(home_path / "sessions")), \
                 mock.patch.object(mod, "_chat_ps", return_value="/opt/homebrew/bin/codex app-server --managed-daemon"):
                # Single active thread in cwd -> binds cleanly.
                with mock.patch.object(mod, "_open_files_for_pids", return_value=[str(rollout1), str(lock1)]):
                    ref = mod._probe_codex_daemon_session("/repo/alpha")
                    self.assertEqual(ref["value"], tid1)
                    self.assertEqual(ref["transcript_path"], os.path.realpath(rollout1))
                    # Multiple codex panes in same cwd -> refuses to guess.
                    self.assertIsNone(mod._probe_codex_daemon_session("/repo/alpha", same_cwd_count=2))
                    # Wrong cwd -> never binds.
                    self.assertIsNone(mod._probe_codex_daemon_session("/repo/other"))

                # Two active threads in same cwd -> refuses without unique title, binds with unique title match.
                with mock.patch.object(mod, "_open_files_for_pids", return_value=[str(lock1), str(lock2)]):
                    self.assertIsNone(mod._probe_codex_daemon_session("/repo/alpha"))
                    ref2 = mod._probe_codex_daemon_session("/repo/alpha", title="Audit auth flow | alpha")
                    self.assertEqual(ref2["value"], tid2)

            # Non-daemon process on daemon.pid -> never binds.
            with mock.patch.object(mod, "_CODEX_SESSIONS_DIR", str(home_path / "sessions")), \
                 mock.patch.object(mod, "_chat_ps", return_value="zsh"):
                self.assertIsNone(mod._probe_codex_daemon_session("/repo/alpha"))


if __name__ == "__main__":
    unittest.main()
