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
import threading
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

    def test_rex_screen_reads_request_only_the_active_area(self):
        mod = load_backends()
        meta = {"backend": "rex", "raw_id": "block:1", "session_id": "session:1"}
        schema = _proc(json.dumps({"args_schema": {"properties": {"area": {}}}}))
        for source, read_format, fmt, unwrap in (
            ("visible", "ansi", "vt", False), ("detection", "text", "text", True),
        ):
            with self.subTest(source=source), \
                 mock.patch.object(mod, "get_pane_meta", return_value=meta), \
                 mock.patch.object(mod, "find_rex_bin", return_value="rex"), \
                 mock.patch.object(mod, "_run_cmd", side_effect=[
                     schema, _proc(json.dumps({"content": "first\r\nsecond\r\n"})),
                 ]) as run:
                self.assertEqual(mod.read_pane_output("rex:block:1", 1, read_format, source=source),
                                 "second")
                _, call = run.call_args_list
                argv = call.args[0]
                self.assertEqual(argv[:-1], ["rex", "--autostart=false", "block", "call", "-s",
                                            "session:1", "-b", "block:1", "format"])
                self.assertEqual(json.loads(argv[-1]), {
                    "area": {"from": {"tag": "active", "x": 0, "y": 0}},
                    "format": fmt, "trim": True, "unwrap": unwrap,
                })

    def test_rex_screen_reads_do_not_capture_when_area_is_unavailable(self):
        mod = load_backends()
        meta = {"backend": "rex", "raw_id": "block:1"}
        with mock.patch.object(mod, "get_pane_meta", return_value=meta), \
             mock.patch.object(mod, "find_rex_bin", return_value="rex"), \
             mock.patch.object(mod, "_run_cmd", return_value=_proc('{"args_schema":{"properties":{}}}')) as run:
            self.assertEqual(mod.read_pane_output("rex:block:1", source="visible"), "")
            run.assert_called_once_with(["rex", "--autostart=false", "api", "describe",
                                         "com.superlogical.terminal.format", "--json"], timeout=3.0)

    def test_relay_routes_rex_and_hc_ids_and_passes_valid_id(self):
        with loaded_relay() as relay:
            self.assertTrue(relay.valid_id("hc:t1"))
            self.assertTrue(relay.valid_id("rex:block:01a1ecaf-07ab-7a93-bd98-9cea0233f8e9"))
            self.assertTrue(relay.valid_id("rex:session:01a1ecac-f941-7db7-a626-1b2c73a5e5be"))

            with mock.patch.object(relay.backends, "read_pane_output", return_value="hello from rex") as read_mock:
                out = relay.read_pane("rex:block:01a1ecaf-07ab-7a93-bd98-9cea0233f8e9")
            self.assertEqual(out, "hello from rex")
            read_mock.assert_called_once_with("rex:block:01a1ecaf-07ab-7a93-bd98-9cea0233f8e9",
                                              lines=100, read_format="text", source="detection")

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
             ]), mock.patch.object(mod, "_run_cmd", side_effect=[
                 _proc(returncode=2, stderr="Error: unknown flag: --submit\n"), _proc(),
             ]) as send:
            self.assertIs(mod.send_text_result("rex:block:1", "do something", True,
                                              pane_kind="shell", require_shell=True), mod.Delivery.UNAVAILABLE)
            send.assert_not_called()
            self.assertIs(mod.send_text_result("rex:block:1", "do something", True,
                                              pane_kind="shell", require_shell=True), mod.Delivery.UNCONFIRMED)
            self.assertEqual(send.call_args_list, [
                mock.call(["rex", "--autostart=false", "send", "-s", "session:1", "-b", "block:1",
                           "--submit", "--", "do something"], timeout=8.0),
                mock.call(["rex", "--autostart=false", "send", "-s", "session:1", "-b", "block:1",
                           "--", "do something"], timeout=8.0),
            ])

    def test_rex_submit_enter_failure_keeps_delivery_unconfirmed(self):
        mod = load_backends()
        meta = {"backend": "rex", "raw_id": "block:1", "session_id": "session:1", "pane_kind": "shell"}
        with mock.patch.object(mod, "get_pane_meta", return_value=meta), \
             mock.patch.object(mod, "find_rex_bin", return_value="rex"), \
             mock.patch.object(mod, "_run_cmd", side_effect=[
                 _proc(returncode=2, stderr="Error: unknown flag: --submit\n"), _proc(), _proc(returncode=1),
             ]) as run:
            delivery = mod.send_text_result("rex:block:1", "hello", True, pane_kind="shell")
        self.assertIs(delivery, mod.Delivery.UNCONFIRMED)
        self.assertEqual(run.call_args_list, [
            mock.call(["rex", "--autostart=false", "send", "-s", "session:1", "-b", "block:1",
                       "--submit", "--", "hello"], timeout=8.0),
            mock.call(["rex", "--autostart=false", "send", "-s", "session:1", "-b", "block:1",
                       "--", "hello"], timeout=8.0),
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
             mock.patch.object(mod, "_run_cmd", side_effect=[
                 _proc(returncode=2, stderr="Error: unknown flag: --submit\n"), _proc(),
             ]) as run:
            self.assertIs(mod.send_text_result("rex:block:1", "reply", True, pane_kind="agent",
                                              chat_target="stale"), mod.Delivery.UNAVAILABLE)
            run.assert_not_called()
            self.assertIs(mod.send_text_result("rex:block:1", "reply", True, pane_kind="agent",
                                              chat_target="first"), mod.Delivery.UNCONFIRMED)
        self.assertEqual(run.call_args_list, [
            mock.call(["rex", "--autostart=false", "send", "-s", "session:1", "-b", "block:1",
                       "--submit", "--", "reply"], timeout=8.0),
            mock.call(["rex", "--autostart=false", "send", "-s", "session:1", "-b", "block:1",
                       "--", "reply"], timeout=8.0),
        ])

    def test_rex_submits_with_bracketed_paste_and_does_not_retry_an_uncertain_write(self):
        mod = load_backends()
        meta = {"backend": "rex", "raw_id": "block:1", "session_id": "session:1", "pane_kind": "agent"}
        with mock.patch.object(mod, "get_pane_meta", return_value=meta), \
             mock.patch.object(mod, "find_rex_bin", return_value="rex"), \
             mock.patch.object(mod, "_run_cmd", side_effect=[_proc(), None]) as run:
            self.assertIs(mod.send_text_result("rex:block:1", "-中文", True, pane_kind="agent"),
                          mod.Delivery.DELIVERED)
            self.assertIs(mod.send_text_result("rex:block:1", "-中文", True, pane_kind="agent"),
                          mod.Delivery.UNCONFIRMED)
        self.assertEqual(run.call_args_list, [mock.call(
            ["rex", "--autostart=false", "send", "-s", "session:1", "-b", "block:1",
             "--submit", "--", "-中文"], timeout=8.0),
        ] * 2)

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
                 mock.patch.object(mod, "_open_files_by_pid", side_effect=lambda ps: {p: list(open_map.get(p, ())) for p in ps}):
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
                 mock.patch.object(mod, "_open_files_by_pid", side_effect=lambda ps: {p: ([str(rollout)] if p == 202 else []) for p in ps}):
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
                with mock.patch.object(mod, "_open_files_by_pid", return_value={4242: [str(rollout1), str(lock1)]}):
                    ref = mod._probe_codex_daemon_session("/repo/alpha")
                    self.assertEqual(ref["value"], tid1)
                    self.assertEqual(ref["transcript_path"], os.path.realpath(rollout1))
                    # Multiple codex panes in same cwd -> refuses to guess.
                    self.assertIsNone(mod._probe_codex_daemon_session("/repo/alpha", same_cwd_count=2))
                    # Wrong cwd -> never binds.
                    self.assertIsNone(mod._probe_codex_daemon_session("/repo/other"))

                # Two active threads in same cwd -> refuses without unique title, binds with unique title match.
                with mock.patch.object(mod, "_open_files_by_pid", return_value={4242: [str(lock1), str(lock2)]}):
                    self.assertIsNone(mod._probe_codex_daemon_session("/repo/alpha"))
                    ref2 = mod._probe_codex_daemon_session("/repo/alpha", title="Audit auth flow | alpha")
                    self.assertEqual(ref2["value"], tid2)

            # Non-daemon process on daemon.pid -> never binds.
            with mock.patch.object(mod, "_CODEX_SESSIONS_DIR", str(home_path / "sessions")), \
                 mock.patch.object(mod, "_chat_ps", return_value="zsh"):
                self.assertIsNone(mod._probe_codex_daemon_session("/repo/alpha"))

    def test_poll_hc_and_poll_rex_refuse_ambiguous_codex_daemon_for_same_cwd(self):
        mod = load_backends()
        tid_alpha = "11111111-1111-4111-8111-111111111111"
        tid_beta = "22222222-2222-4222-8222-222222222222"
        with tempfile.TemporaryDirectory() as home:
            home_path = Path(home)
            daemon_dir = home_path / "app-server-daemon"
            daemon_dir.mkdir()
            (daemon_dir / "daemon.pid").write_text(json.dumps({"pid": 4242}), encoding="utf-8")
            sessions = home_path / "sessions" / "2026" / "12" / "01"
            locks = home_path / "thread-writer-locks"
            sessions.mkdir(parents=True)
            locks.mkdir(parents=True)
            r_alpha = sessions / f"rollout-2026-12-01T00-00-00-{tid_alpha}.jsonl"
            r_beta = sessions / f"rollout-2026-12-01T00-00-01-{tid_beta}.jsonl"
            r_alpha.write_text('{"type":"session_meta"}\n', encoding="utf-8")
            r_beta.write_text('{"type":"session_meta"}\n', encoding="utf-8")
            l_alpha = locks / f"{tid_alpha}.lock"
            l_beta = locks / f"{tid_beta}.lock"
            l_alpha.touch()
            l_beta.touch()

            db = sqlite3.connect(home_path / "state_5.sqlite")
            db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, cwd TEXT, name TEXT, title TEXT, rollout_path TEXT)")
            db.execute("INSERT INTO threads VALUES (?, ?, ?, ?, ?)", (tid_alpha, "/repo/alpha", "", "Alpha task", str(r_alpha)))
            db.execute("INSERT INTO threads VALUES (?, ?, ?, ?, ?)", (tid_beta, "/repo/beta", "", "Beta task", str(r_beta)))
            db.commit()
            db.close()

            procs = {
                101: {"pid": 101, "ppid": 100, "pgid": 101, "tty": "ttys001", "interactive": True,
                      "started": "Sun Dec 01 01:00:00 2026", "agent": "codex"},
                102: {"pid": 102, "ppid": 100, "pgid": 102, "tty": "ttys002", "interactive": True,
                      "started": "Sun Dec 01 01:00:00 2026", "agent": "codex"},
                103: {"pid": 103, "ppid": 100, "pgid": 103, "tty": "ttys003", "interactive": True,
                      "started": "Sun Dec 01 01:00:00 2026", "agent": "codex"},
            }
            open_map = {4242: [str(r_alpha), str(l_alpha), str(r_beta), str(l_beta)]}

            hc_terminals = [
                {"address": "t1", "state": "live", "cwd": "/repo/alpha", "title": "",
                 "foreground": {"pid": 101, "name": "codex", "argv": ["codex"], "cwd": "/repo/alpha"}},
                {"address": "t2", "state": "live", "cwd": "/repo/alpha", "title": "",
                 "foreground": {"pid": 102, "name": "codex", "argv": ["codex"], "cwd": "/repo/alpha"}},
                {"address": "t3", "state": "live", "cwd": "/repo/beta", "title": "",
                 "foreground": {"pid": 103, "name": "codex", "argv": ["codex"], "cwd": "/repo/beta"}},
            ]
            with mock.patch.object(mod, "find_hc_bin", return_value="hc"), \
                 mock.patch.object(mod, "find_herdr_app_bin", return_value=None), \
                 mock.patch.object(mod, "_CODEX_SESSIONS_DIR", str(home_path / "sessions")), \
                 mock.patch.object(mod, "_CORE_AGENT_CHAT_DIR", str(home_path / "no-hooks")), \
                 mock.patch.object(mod, "_run_cmd", return_value=_proc(json.dumps({"terminals": hc_terminals}))), \
                 mock.patch.object(mod, "_chat_process", side_effect=lambda p: procs.get(p, {})), \
                 mock.patch.object(mod, "_chat_ps", return_value="/opt/homebrew/bin/codex app-server --managed-daemon"), \
                 mock.patch.object(mod, "_child_pids_in_job", return_value=[]), \
                 mock.patch.object(mod, "_open_files_by_pid", side_effect=lambda ps: {p: list(open_map.get(p, ())) for p in ps}):
                hc_agents, _, _, _ = mod.poll_hc()
            hc_by_id = {a["pane_id"]: a for a in hc_agents}
            self.assertFalse(hc_by_id["hc:t1"]["has_session"])
            self.assertFalse(hc_by_id["hc:t2"]["has_session"])
            self.assertTrue(hc_by_id["hc:t3"]["has_session"])
            self.assertEqual(mod.get_pane_meta("hc:t3")["session_ref"]["value"], tid_beta)

            sid, wid = "session:1", "window:1"
            rex_view = {"windows": [{"window_id": wid, "layers": [{"kind": "tiled", "blocks": [
                {"block_id": "block:a1", "host_id": "host:local", "creator_name": "com.superlogical.terminal"},
                {"block_id": "block:a2", "host_id": "host:local", "creator_name": "com.superlogical.terminal"},
                {"block_id": "block:b1", "host_id": "host:local", "creator_name": "com.superlogical.terminal"},
            ]}]}]}
            rex_details = {
                "block:a1": {"process": {"foreground": {"pid": 101, "name": "codex", "cwd": "/repo/alpha"}},
                             "status_records": [], "resume_records": [], "title": ""},
                "block:a2": {"process": {"foreground": {"pid": 102, "name": "codex", "cwd": "/repo/alpha"}},
                             "status_records": [], "resume_records": [], "title": ""},
                "block:b1": {"process": {"foreground": {"pid": 103, "name": "codex", "cwd": "/repo/beta"}},
                             "status_records": [], "resume_records": [], "title": ""},
            }
            def fake_rex(argv, timeout=8.0):
                if "ls" in argv:
                    return _proc(json.dumps({"sessions": [{"session_id": sid}]}))
                if "inspect" in argv:
                    return _proc(json.dumps(rex_view))
                return _proc("", returncode=1)

            with mock.patch.object(mod, "find_rex_bin", return_value="rex"), \
                 mock.patch.object(mod, "_CODEX_SESSIONS_DIR", str(home_path / "sessions")), \
                 mock.patch.object(mod, "_REX_AGENT_CHAT_DIR", str(home_path / "no-hooks")), \
                 mock.patch.object(mod, "_REX_CHAT_DIR", str(home_path / "no-omp")), \
                 mock.patch.object(mod, "_run_cmd", side_effect=fake_rex), \
                 mock.patch.object(mod, "_rex_local_host", return_value="host:local"), \
                 mock.patch.object(mod, "_rex_block_details", side_effect=lambda _b, _s, bid: rex_details[bid]), \
                 mock.patch.object(mod, "_chat_process", side_effect=lambda p: procs.get(p, {})), \
                 mock.patch.object(mod, "_chat_ps", return_value="/opt/homebrew/bin/codex app-server --managed-daemon"), \
                 mock.patch.object(mod, "_child_pids_in_job", return_value=[]), \
                 mock.patch.object(mod, "_open_files_by_pid", side_effect=lambda ps: {p: list(open_map.get(p, ())) for p in ps}):
                rex_agents, _, _, _ = mod.poll_rex()
            rex_by_id = {a["pane_id"]: a for a in rex_agents}
            self.assertFalse(rex_by_id["rex:block:a1"]["has_session"])
            self.assertFalse(rex_by_id["rex:block:a2"]["has_session"])
            self.assertTrue(rex_by_id["rex:block:b1"]["has_session"])
            self.assertEqual(mod.get_pane_meta("rex:block:b1")["session_ref"]["value"], tid_beta)

    def test_open_files_by_pid_parses_multi_pid_lsof_and_batches_in_poll_hc(self):
        mod = load_backends()
        lsof_out = "\n".join([
            "p101",
            "f0",
            "n/dev/ttys001",
            "f3",
            "n/tmp/a.lock",
            "f4",
            "npipe:1234",
            "f5",
            "n/tmp/a.lock",
            "p202",
            "f7",
            "n/tmp/b.jsonl",
            "p999",
            "f1",
            "n/tmp/ignored",
        ]) + "\n"
        real_isdir = os.path.isdir
        with mock.patch.object(os.path, "isdir", side_effect=lambda p: False if p == "/proc" else real_isdir(p)), \
             mock.patch.object(mod, "_run_cmd", return_value=_proc(lsof_out)) as run:
            parsed = mod._open_files_by_pid([101, 202, 303])
        self.assertEqual(parsed, {
            101: ["/dev/ttys001", "/tmp/a.lock"],
            202: ["/tmp/b.jsonl"],
            303: [],
        })
        run.assert_called_once_with(["lsof", "-nP", "-Fn", "-a", "-d", "0-1024", "-p", "101,202,303"], timeout=1.5)

        # Verify poll_hc batches both local agent PIDs into a single lsof call.
        cid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        with tempfile.TemporaryDirectory() as root:
            agy_dir = Path(root) / "agy"
            tfile = agy_dir / "brain" / cid / ".system_generated" / "logs" / "transcript_full.jsonl"
            tfile.parent.mkdir(parents=True)
            tfile.write_text('{"step_index":0,"type":"USER_INPUT","content":"hi"}\n')
            lock_file = agy_dir / "presence" / f"{cid}.lock"
            lock_file.parent.mkdir(parents=True)
            lock_file.touch()

            omp_dir = Path(root) / "omp"
            omp_jsonl = omp_dir / "agent" / "sessions" / "proj" / f"2026-12-01_{cid}.jsonl"
            omp_jsonl.parent.mkdir(parents=True)
            omp_jsonl.write_text('{"type":"message"}\n')

            procs = {
                101: {"pid": 101, "ppid": 100, "pgid": 101, "tty": "ttys001", "interactive": True,
                      "started": "Sun Dec 01 01:00:00 2026", "agent": "agy"},
                102: {"pid": 102, "ppid": 100, "pgid": 102, "tty": "ttys002", "interactive": True,
                      "started": "Sun Dec 01 01:00:00 2026", "agent": "omp"},
            }
            hc_terminals = [
                {"address": "t1", "state": "live", "cwd": "/repo",
                 "foreground": {"pid": 101, "name": "agy", "argv": ["agy"], "cwd": "/repo"}},
                {"address": "t2", "state": "live", "cwd": "/repo",
                 "foreground": {"pid": 102, "name": "omp", "argv": ["omp"], "cwd": "/repo"}},
            ]
            lsof_calls = []
            batched_lsof = f"p101\nf3\nn{lock_file}\np102\nf4\nn{omp_jsonl}\n"

            def fake_run(argv, timeout=8.0):
                if argv[0] == "lsof":
                    lsof_calls.append(argv)
                    return _proc(batched_lsof)
                return _proc(json.dumps({"terminals": hc_terminals}))

            with mock.patch.object(os.path, "isdir", side_effect=lambda p: False if p == "/proc" else real_isdir(p)), \
                 mock.patch.object(mod, "find_hc_bin", return_value="hc"), \
                 mock.patch.object(mod, "find_herdr_app_bin", return_value=None), \
                 mock.patch.object(mod, "_AGY_DATA_DIR", str(agy_dir)), \
                 mock.patch.object(mod, "_OMP_DIR", str(omp_dir)), \
                 mock.patch.object(mod, "_CORE_AGENT_CHAT_DIR", str(Path(root) / "no-hooks")), \
                 mock.patch.object(mod, "_CORE_CHAT_DIR", str(Path(root) / "no-omp")), \
                 mock.patch.object(mod, "_run_cmd", side_effect=fake_run), \
                 mock.patch.object(mod, "_chat_process", side_effect=lambda p: procs.get(p, {})):
                agents, _, _, _ = mod.poll_hc()
            self.assertEqual(len(lsof_calls), 1)
            self.assertEqual(lsof_calls[0][-1], "101,102")
            self.assertEqual({a["pane_id"]: a["has_session"] for a in agents}, {"hc:t1": True, "hc:t2": True})

    def test_rex_chat_is_current_runs_inspect_and_process_concurrently(self):
        mod = load_backends()
        barrier = threading.Barrier(2, timeout=2.0)
        with tempfile.TemporaryDirectory() as root:
            file = Path(root) / "session.jsonl"
            file.touch()
            record = {"pid": 42, "nonce": "4394937c-b07a-4bd5-b6d0-034e7091ff1f", "path": str(file)}
            fg = {"pid": 42, "invoked_path": "/fixture/omp", "name": "bun"}
            view = {"windows": [{"layers": [{"blocks": [{"block_id": "block:a", "host_id": "host:local"}]}]}]}
            meta = {"chat_binding": "omp-bridge", "session_id": "session:1", "raw_id": "block:a",
                    "host_id": "host:local"}

            def inspect_call(*_args, **_kwargs):
                barrier.wait()
                return view

            def proc_call(*_args, **_kwargs):
                barrier.wait()
                return {"foreground": fg}

            with mock.patch.object(mod, "_private_chat_record", return_value=record), \
                 mock.patch.object(mod, "_run_json", side_effect=inspect_call), \
                 mock.patch.object(mod, "_rex_block_call", side_effect=proc_call):
                _, token, _ = mod._rex_omp_binding("session:1", "block:a", fg)
                self.assertTrue(mod._rex_chat_is_current("rex", meta, token))

    def test_core_chat_current_returns_false_without_hc_bin(self):
        mod = load_backends()
        meta = {"raw_id": "t1", "session_ref": {"agent": "codex"}, "same_cwd_count": 2}
        with mock.patch.object(mod, "find_hc_bin", return_value=None), \
             mock.patch.object(mod, "_hc_chat_binding") as bind:
            self.assertFalse(mod.core_chat_current(meta, "target-token"))
        bind.assert_not_called()

    def test_poll_hc_and_poll_rex_classify_plain_shells_as_shells_never_agents(self):
        mod = load_backends()
        hc_terminals = [
            {"address": "t16", "state": "live", "agent": "zsh", "cwd": "/repo/app",
             "foreground": {"pid": 16, "name": "zsh", "argv": ["-zsh"], "cwd": "/repo/app"}},
            {"address": "t17", "state": "live", "cwd": "/repo/app",
             "status": {"state": "idle", "app": "bash"},
             "foreground": {"pid": 17, "name": "bash", "argv": ["bash"], "cwd": "/repo/app"}},
            {"address": "t18", "state": "live", "cwd": "/repo/app",
             "status": {"state": "idle"},
             "foreground": {"pid": 18, "name": "/bin/zsh", "argv": ["-zsh"], "cwd": "/repo/app"}},
        ]
        with mock.patch.object(mod, "find_hc_bin", return_value="hc"), \
             mock.patch.object(mod, "find_herdr_app_bin", return_value=None), \
             mock.patch.object(mod, "_CORE_AGENT_CHAT_DIR", "/nonexistent-hooks"), \
             mock.patch.object(mod, "_CORE_CHAT_DIR", "/nonexistent-omp"), \
             mock.patch.object(mod, "_run_cmd", return_value=_proc(json.dumps({"terminals": hc_terminals}))):
            agents, shells, _, _ = mod.poll_hc()
        self.assertEqual(agents, [])
        self.assertEqual([s["pane_id"] for s in shells], ["hc:t16", "hc:t17", "hc:t18"])

        sid, wid = "session:1", "window:1"
        rex_view = {"windows": [{"window_id": wid, "layers": [{"kind": "tiled", "blocks": [
            {"block_id": "block:s1", "host_id": "host:local", "creator_name": "com.superlogical.terminal"},
            {"block_id": "block:s2", "host_id": "host:local", "creator_name": "com.superlogical.terminal"},
            {"block_id": "block:s3", "host_id": "host:local", "creator_name": "com.superlogical.terminal"},
            {"block_id": "block:s4", "host_id": "host:local", "creator_name": "com.superlogical.terminal"},
        ]}]}]}
        rex_details = {
            "block:s1": {"process": {"foreground": {"pid": 21, "name": "zsh", "cwd": "/repo/app"}},
                         "status_records": [{"state": "idle", "app": "zsh"}], "resume_records": [], "title": ""},
            "block:s2": {"process": {"foreground": {"pid": 22, "name": "fish", "cwd": "/repo/app"}},
                         "status_records": [{"state": "idle"}], "resume_records": [], "title": ""},
            # Exited agy (pid 908) leaves stale status_records on a pane that returned to zsh.
            "block:s3": {"process": {"foreground": {"pid": 72279, "name": "zsh", "cwd": "/repo/app"},
                                     "ancestors": [{"pid": 72278, "name": "login"}]},
                         "status_records": [{"state": "idle", "app": "antigravity", "effective_app": "antigravity",
                                             "owner": {"pid": 908, "name": "agy"}}],
                         "resume_records": [], "title": ""},
            # Exited agy replaced by codex: stale agy record must not override codex identity.
            "block:s4": {"process": {"foreground": {"pid": 80000, "name": "codex", "cwd": "/repo/app"},
                                     "ancestors": [{"pid": 72279, "name": "zsh"}, {"pid": 72278, "name": "login"}]},
                         "status_records": [{"state": "done", "app": "antigravity", "effective_app": "antigravity",
                                             "owner": {"pid": 908, "name": "agy"}}],
                         "resume_records": [], "title": ""},
        }

        def fake_rex(argv, timeout=8.0):
            if "ls" in argv:
                return _proc(json.dumps({"sessions": [{"session_id": sid}]}))
            if "inspect" in argv:
                return _proc(json.dumps(rex_view))
            return _proc("", returncode=1)

        with mock.patch.object(mod, "find_rex_bin", return_value="rex"), \
             mock.patch.object(mod, "_REX_AGENT_CHAT_DIR", "/nonexistent-hooks"), \
             mock.patch.object(mod, "_REX_CHAT_DIR", "/nonexistent-omp"), \
             mock.patch.object(mod, "_run_cmd", side_effect=fake_rex), \
             mock.patch.object(mod, "_rex_local_host", return_value="host:local"), \
             mock.patch.object(mod, "_rex_block_details", side_effect=lambda _b, _s, bid: rex_details[bid]), \
             mock.patch.object(mod, "_chat_process", return_value={}):
            rex_agents, rex_shells, _, _ = mod.poll_rex()
        self.assertEqual([(a["pane_id"], a["agent"], a["status"]) for a in rex_agents],
                         [("rex:block:s4", "codex", "idle")])
        self.assertEqual([s["pane_id"] for s in rex_shells], ["rex:block:s1", "rex:block:s2", "rex:block:s3"])

    def test_pre_first_turn_agy_binds_via_unique_presence_lock_and_invalidates_on_clear(self):
        mod = load_backends()
        cid1 = "aaaaaaaa-1111-4111-8111-111111111111"
        cid2 = "bbbbbbbb-2222-4222-8222-222222222222"
        with tempfile.TemporaryDirectory() as root:
            agy_dir = Path(root) / "agy"
            lock1 = agy_dir / "presence" / f"{cid1}.lock"
            lock2 = agy_dir / "presence" / f"{cid2}.lock"
            db_only = agy_dir / "conversations" / f"{cid1}.db"
            lock1.parent.mkdir(parents=True)
            db_only.parent.mkdir(parents=True)
            lock1.touch()
            lock2.touch()
            db_only.touch()

            procs = {
                101: {"pid": 101, "ppid": 100, "pgid": 101, "tty": "ttys001", "interactive": True,
                      "started": "Sun Dec  6 12:53:43 2026", "agent": "agy"},
            }
            open_map = {101: [str(lock1)]}
            term = {
                "address": "t1", "state": "live", "rows": 40, "cwd": "/repo/app", "title": "Antigravity",
                "foreground": {"pid": 101, "name": "agy", "argv": ["agy"], "cwd": "/repo/app"},
            }

            def fake_hc(argv, timeout=8.0):
                if argv[1] == "ls":
                    return _proc(json.dumps({"terminals": [term]}))
                if argv[1] == "get":
                    return _proc(json.dumps(term))
                return _proc("", returncode=1)

            with mock.patch.object(mod, "find_hc_bin", return_value="hc"), \
                 mock.patch.object(mod, "find_herdr_app_bin", return_value=None), \
                 mock.patch.object(mod, "_AGY_DATA_DIR", str(agy_dir)), \
                 mock.patch.object(mod, "_CORE_AGENT_CHAT_DIR", str(Path(root) / "no-hooks")), \
                 mock.patch.object(mod, "_CORE_CHAT_DIR", str(Path(root) / "no-omp")), \
                 mock.patch.object(mod, "_run_cmd", side_effect=fake_hc), \
                 mock.patch.object(mod, "_chat_process", side_effect=lambda p: procs.get(p, {})), \
                 mock.patch.object(mod, "_open_files_by_pid", side_effect=lambda ps: {p: list(open_map.get(p, ())) for p in ps}):
                # No transcript_full.jsonl exists yet, yet unique presence lock binds immediately.
                agents, _, _, _ = mod.poll_hc()
                self.assertEqual(len(agents), 1)
                self.assertTrue(agents[0]["has_session"])
                meta1 = mod.get_pane_meta("hc:t1")
                self.assertEqual(meta1["session_ref"], {"agent": "agy", "kind": "id", "value": cid1})
                target1 = agents[0]["chat_target"]
                self.assertTrue(mod.core_chat_current(meta1, target1))

                # After /clear, lock changes to cid2 -> old chat_target invalidates cleanly and new poll binds cid2.
                open_map[101] = [str(lock2)]
                self.assertFalse(mod.core_chat_current(meta1, target1))
                agents2, _, _, _ = mod.poll_hc()
                self.assertTrue(agents2[0]["has_session"])
                self.assertEqual(mod.get_pane_meta("hc:t1")["session_ref"]["value"], cid2)
                self.assertNotEqual(agents2[0]["chat_target"], target1)

                # DB-only handle without a presence lock still requires a transcript on disk.
                open_map[101] = [str(db_only)]
                self.assertIsNone(mod._probe_live_session("agy", [101]))

    def test_idle_codex_managed_daemon_binds_via_title_or_started_epoch_and_reports_ambiguity(self):
        mod = load_backends()
        tid_old = "11111111-1111-4111-8111-111111111111"
        tid_new = "22222222-2222-4222-8222-222222222222"
        tid_arch = "33333333-3333-4333-8333-333333333333"
        started_str = "Sun Dec  6 12:53:43 2026"
        started_epoch = mod._parse_lstart_epoch(started_str)
        self.assertIsNotNone(started_epoch)
        self.assertEqual(started_epoch, mod._parse_lstart_epoch("Sun Dec 6 12:53:43 2026"))

        with tempfile.TemporaryDirectory() as home:
            home_path = Path(home)
            daemon_dir = home_path / "app-server-daemon"
            daemon_dir.mkdir()
            (daemon_dir / "daemon.pid").write_text(json.dumps({"pid": 4242}), encoding="utf-8")
            sessions = home_path / "sessions" / "2026" / "12" / "06"
            sessions.mkdir(parents=True)
            r_old = sessions / f"rollout-2026-12-06T00-00-00-{tid_old}.jsonl"
            r_new = sessions / f"rollout-2026-12-06T12-54-00-{tid_new}.jsonl"
            r_arch = sessions / f"rollout-2026-12-06T12-55-00-{tid_arch}.jsonl"
            for r in (r_old, r_new, r_arch):
                r.write_text('{"type":"session_meta"}\n', encoding="utf-8")

            db = sqlite3.connect(home_path / "state_5.sqlite")
            db.execute(
                "CREATE TABLE threads (id TEXT PRIMARY KEY, cwd TEXT, name TEXT, title TEXT, "
                "rollout_path TEXT, archived INTEGER, updated_at INTEGER)"
            )
            db.execute(
                "INSERT INTO threads VALUES (?, ?, ?, ?, ?, 0, ?)",
                (tid_old, "/repo/alpha", "", "Old task", str(r_old), int(started_epoch) - 3600),
            )
            db.execute(
                "INSERT INTO threads VALUES (?, ?, ?, ?, ?, 0, ?)",
                (tid_new, "/repo/alpha", "", "Active idle task", str(r_new), int(started_epoch) + 10),
            )
            db.execute(
                "INSERT INTO threads VALUES (?, ?, ?, ?, ?, 1, ?)",
                (tid_arch, "/repo/alpha", "", "Archived task", str(r_arch), int(started_epoch) + 99),
            )
            db.commit()
            db.close()

            with mock.patch.object(mod, "_CODEX_SESSIONS_DIR", str(home_path / "sessions")), \
                 mock.patch.object(mod, "_chat_ps", return_value="/opt/homebrew/bin/codex app-server --managed-daemon"), \
                 mock.patch.object(mod, "_open_files_by_pid", return_value={4242: []}):
                # 1. Idle daemon with zero open locks/rollouts binds via started_epoch when same_cwd_count == 1.
                ref = mod._probe_codex_daemon_session("/repo/alpha", started_epoch=started_epoch)
                self.assertEqual(ref["value"], tid_new)
                self.assertEqual(ref["transcript_path"], os.path.realpath(r_new))

                # 2. Refuses stale threads updated before process started.
                self.assertIsNone(mod._probe_codex_daemon_session("/repo/alpha", started_epoch=started_epoch + 500))

                # 3. Unique title match binds even when same_cwd_count == 2, and skips archived threads.
                ref_title = mod._probe_codex_daemon_session("/repo/alpha", title="Old task | alpha", same_cwd_count=2)
                self.assertEqual(ref_title["value"], tid_old)
                self.assertIsNone(mod._probe_codex_daemon_session("/repo/alpha", title="Archived task", same_cwd_count=1))

                # 4. Two panes sharing cwd without unique title -> refuses to guess.
                self.assertIsNone(mod._probe_codex_daemon_session("/repo/alpha", same_cwd_count=2, started_epoch=started_epoch))
                # 5. Generic banner titles never cross-bind.
                for generic in ("codex", "OpenAI Codex", "New chat"):
                    self.assertIsNone(mod._probe_codex_daemon_session("/repo/alpha", title=generic, same_cwd_count=2))

            # 6. While sibling A holds an active lock, named idle sibling B still binds uniquely by title.
            lock_new = home_path / "thread-writer-locks" / f"{tid_new}.lock"
            lock_new.parent.mkdir(parents=True, exist_ok=True)
            lock_new.touch()
            with mock.patch.object(mod, "_CODEX_SESSIONS_DIR", str(home_path / "sessions")), \
                 mock.patch.object(mod, "_chat_ps", return_value="/opt/homebrew/bin/codex app-server --managed-daemon"), \
                 mock.patch.object(mod, "_open_files_by_pid", return_value={4242: [str(lock_new)]}):
                ref_sibling = mod._probe_codex_daemon_session("/repo/alpha", title="Old task | alpha", same_cwd_count=2)
                self.assertEqual(ref_sibling["value"], tid_old)

            # Millisecond updated_at normalization and minimal threads schema compatibility.
            db = sqlite3.connect(home_path / "state_5.sqlite")
            db.execute("UPDATE threads SET updated_at = ? WHERE id = ?", (int((started_epoch + 5) * 1000), tid_new))
            db.commit()
            db.close()
            with mock.patch.object(mod, "_CODEX_SESSIONS_DIR", str(home_path / "sessions")), \
                 mock.patch.object(mod, "_chat_ps", return_value="/opt/homebrew/bin/codex app-server --managed-daemon"), \
                 mock.patch.object(mod, "_open_files_by_pid", return_value={4242: []}):
                ref_ms = mod._probe_codex_daemon_session("/repo/alpha", started_epoch=started_epoch)
                self.assertEqual(ref_ms["value"], tid_new)

            db = sqlite3.connect(home_path / "state_5.sqlite")
            db.execute("DROP TABLE threads")
            db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, cwd TEXT, name TEXT, title TEXT, rollout_path TEXT)")
            db.execute("INSERT INTO threads VALUES (?, ?, ?, ?, ?)", (tid_new, "/repo/alpha", "", "Minimal schema", str(r_new)))
            db.commit()
            db.close()
            with mock.patch.object(mod, "_CODEX_SESSIONS_DIR", str(home_path / "sessions")), \
                 mock.patch.object(mod, "_chat_ps", return_value="/opt/homebrew/bin/codex app-server --managed-daemon"), \
                 mock.patch.object(mod, "_open_files_by_pid", return_value={4242: []}):
                self.assertEqual(
                    mod._probe_codex_daemon_session("/repo/alpha", title="Minimal schema")["value"],
                    tid_new,
                )
                self.assertIsNone(mod._probe_codex_daemon_session("/repo/alpha", started_epoch=started_epoch))

            # Verify poll_hc and poll_rex emit chat_unavailable="multi-pane-ambiguous" for 2 ambiguous Codex panes.
            procs = {
                101: {"pid": 101, "ppid": 100, "pgid": 101, "tty": "ttys001", "interactive": True,
                      "started": started_str, "agent": "codex"},
                102: {"pid": 102, "ppid": 100, "pgid": 102, "tty": "ttys002", "interactive": True,
                      "started": started_str, "agent": "codex"},
            }
            hc_terminals = [
                {"address": "t1", "state": "live", "cwd": "/repo/alpha", "title": "",
                 "foreground": {"pid": 101, "name": "codex", "argv": ["codex"], "cwd": "/repo/alpha"}},
                {"address": "t2", "state": "live", "cwd": "/repo/alpha", "title": "",
                 "foreground": {"pid": 102, "name": "codex", "argv": ["codex"], "cwd": "/repo/alpha"}},
            ]
            with mock.patch.object(mod, "find_hc_bin", return_value="hc"), \
                 mock.patch.object(mod, "find_herdr_app_bin", return_value=None), \
                 mock.patch.object(mod, "_CODEX_SESSIONS_DIR", str(home_path / "sessions")), \
                 mock.patch.object(mod, "_CORE_AGENT_CHAT_DIR", str(home_path / "no-hooks")), \
                 mock.patch.object(mod, "_run_cmd", return_value=_proc(json.dumps({"terminals": hc_terminals}))), \
                 mock.patch.object(mod, "_chat_process", side_effect=lambda p: procs.get(p, {})), \
                 mock.patch.object(mod, "_chat_ps", return_value="/opt/homebrew/bin/codex app-server --managed-daemon"), \
                 mock.patch.object(mod, "_child_pids_in_job", return_value=[]), \
                 mock.patch.object(mod, "_open_files_by_pid", side_effect=lambda ps: {p: [] for p in ps}):
                hc_agents, _, _, _ = mod.poll_hc()
            self.assertEqual([a["chat_unavailable"] for a in hc_agents],
                             ["multi-pane-ambiguous", "multi-pane-ambiguous"])

            sid, wid = "session:1", "window:1"
            rex_view = {"windows": [{"window_id": wid, "layers": [{"kind": "tiled", "blocks": [
                {"block_id": "block:c1", "host_id": "host:local", "creator_name": "com.superlogical.terminal"},
                {"block_id": "block:c2", "host_id": "host:local", "creator_name": "com.superlogical.terminal"},
            ]}]}]}
            rex_details = {
                "block:c1": {"process": {"foreground": {"pid": 101, "name": "codex", "cwd": "/repo/alpha"}},
                             "status_records": [], "resume_records": [], "title": ""},
                "block:c2": {"process": {"foreground": {"pid": 102, "name": "codex", "cwd": "/repo/alpha"}},
                             "status_records": [], "resume_records": [], "title": ""},
            }

            def fake_rex(argv, timeout=8.0):
                if "ls" in argv:
                    return _proc(json.dumps({"sessions": [{"session_id": sid}]}))
                if "inspect" in argv:
                    return _proc(json.dumps(rex_view))
                return _proc("", returncode=1)

            with mock.patch.object(mod, "find_rex_bin", return_value="rex"), \
                 mock.patch.object(mod, "_CODEX_SESSIONS_DIR", str(home_path / "sessions")), \
                 mock.patch.object(mod, "_REX_AGENT_CHAT_DIR", str(home_path / "no-hooks")), \
                 mock.patch.object(mod, "_REX_CHAT_DIR", str(home_path / "no-omp")), \
                 mock.patch.object(mod, "_run_cmd", side_effect=fake_rex), \
                 mock.patch.object(mod, "_rex_local_host", return_value="host:local"), \
                 mock.patch.object(mod, "_rex_block_details", side_effect=lambda _b, _s, bid: rex_details[bid]), \
                 mock.patch.object(mod, "_chat_process", side_effect=lambda p: procs.get(p, {})), \
                 mock.patch.object(mod, "_chat_ps", return_value="/opt/homebrew/bin/codex app-server --managed-daemon"), \
                 mock.patch.object(mod, "_child_pids_in_job", return_value=[]), \
                 mock.patch.object(mod, "_open_files_by_pid", side_effect=lambda ps: {p: [] for p in ps}):
                rex_agents, _, _, _ = mod.poll_rex()
            self.assertEqual([a["chat_unavailable"] for a in rex_agents],
                             ["multi-pane-ambiguous", "multi-pane-ambiguous"])

    def test_live_binding_for_opencode_cursor_and_gemini(self):
        mod = load_backends()
        started_str = "Sun Dec  6 12:53:43 2026"
        started_epoch = mod._parse_lstart_epoch(started_str)
        oc_old = "ses_old123456789"
        oc_new = "ses_new123456789"
        cursor_sid = "11111111-aaaa-4aaa-8aaa-111111111111"
        gemini_sid = "22222222-bbbb-4bbb-8bbb-222222222222"

        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            # 1. OpenCode DB
            oc_db = root_path / "opencode.db"
            conn = sqlite3.connect(oc_db)
            conn.execute(
                "CREATE TABLE session (id TEXT PRIMARY KEY, parent_id TEXT, directory TEXT, "
                "title TEXT, time_created INTEGER, time_updated INTEGER)"
            )
            conn.execute(
                "INSERT INTO session VALUES (?, NULL, ?, ?, ?, ?)",
                (oc_old, "/repo/app", "Fix login flow", int((started_epoch - 600) * 1000), int((started_epoch - 600) * 1000)),
            )
            conn.execute(
                "INSERT INTO session VALUES (?, NULL, ?, ?, ?, ?)",
                (oc_new, "/repo/app", "New session - 2026-12-06T12:54:00", int((started_epoch + 5) * 1000), int((started_epoch + 5) * 1000)),
            )
            conn.commit()
            conn.close()

            # 2. Cursor transcript
            cursor_dir = root_path / "cursor-projects"
            cursor_file = cursor_dir / "repo-app" / "agent-transcripts" / cursor_sid / f"{cursor_sid}.jsonl"
            cursor_file.parent.mkdir(parents=True)
            cursor_file.write_text('{"role":"user","message":{"content":[{"type":"text","text":"hi"}]}}\n', encoding="utf-8")

            # 3. Gemini transcript
            gemini_dir = root_path / "gemini-tmp"
            gemini_file = gemini_dir / "proj" / "chats" / f"session-2026-12-06-{gemini_sid[:8]}.jsonl"
            gemini_file.parent.mkdir(parents=True)
            gemini_file.write_text(json.dumps({"sessionId": gemini_sid}) + "\n", encoding="utf-8")

            with mock.patch.object(mod, "_OPENCODE_DB_PATH", str(oc_db)):
                # Unique title strips "OC | " prefix and binds even across multi-pane.
                self.assertEqual(
                    mod._probe_opencode_session("/repo/app", title="OC | Fix login flow | repo", same_cwd_count=2),
                    {"agent": "opencode", "kind": "id", "value": oc_old},
                )
                # Generic titles ("New session", "OpenCode", "OC") never match.
                for generic in ("OpenCode | New session", "OC | New session - 2026-12-06T12:54:00", "opencode", "OC"):
                    self.assertIsNone(mod._probe_opencode_session("/repo/app", title=generic, same_cwd_count=2))
                # Directory and comma-separated DB path overrides work identically to transcript.py.
                with mock.patch.object(mod, "_OPENCODE_DB_PATH", f"/nonexistent/a.db,{root_path}"):
                    self.assertEqual(
                        mod._probe_opencode_session("/repo/app", title="OC | Fix login flow", same_cwd_count=2),
                        {"agent": "opencode", "kind": "id", "value": oc_old},
                    )
                # Single pane binds recent session >= started_epoch - 2, refuses stale/multi-pane.
                self.assertEqual(
                    mod._probe_opencode_session("/repo/app", started_epoch=started_epoch),
                    {"agent": "opencode", "kind": "id", "value": oc_new},
                )
                self.assertIsNone(mod._probe_opencode_session("/repo/app", started_epoch=started_epoch + 100))
                self.assertIsNone(mod._probe_opencode_session("/repo/app", same_cwd_count=2, started_epoch=started_epoch))

            procs = {
                301: {"pid": 301, "ppid": 100, "pgid": 301, "tty": "ttys001", "interactive": True,
                      "started": started_str, "agent": "opencode"},
                302: {"pid": 302, "ppid": 100, "pgid": 302, "tty": "ttys002", "interactive": True,
                      "started": started_str, "agent": "cursor"},
                303: {"pid": 303, "ppid": 100, "pgid": 303, "tty": "ttys003", "interactive": True,
                      "started": started_str, "agent": None},
            }
            open_map = {302: [str(cursor_file)], 303: [str(gemini_file)]}
            hc_terminals = [
                {"address": "t1", "state": "live", "cwd": "/repo/app", "title": "",
                 "foreground": {"pid": 301, "name": "opencode", "argv": ["opencode"], "cwd": "/repo/app"}},
                {"address": "t2", "state": "live", "cwd": "/repo/app", "title": "",
                 "foreground": {"pid": 302, "name": "cursor-agent", "argv": ["cursor-agent"], "cwd": "/repo/app"}},
                {"address": "t3", "state": "live", "cwd": "/repo/app", "title": "",
                 "foreground": {"pid": 303, "name": "node", "argv": ["node", "/opt/homebrew/bin/gemini"], "cwd": "/repo/app"}},
            ]
            with mock.patch.object(mod, "find_hc_bin", return_value="hc"), \
                 mock.patch.object(mod, "find_herdr_app_bin", return_value=None), \
                 mock.patch.object(mod, "_OPENCODE_DB_PATH", str(oc_db)), \
                 mock.patch.object(mod, "_CURSOR_PROJECTS_DIR", str(cursor_dir)), \
                 mock.patch.object(mod, "_GEMINI_TMP_DIR", str(gemini_dir)), \
                 mock.patch.object(mod, "_CORE_AGENT_CHAT_DIR", str(root_path / "no-hooks")), \
                 mock.patch.object(mod, "_CORE_CHAT_DIR", str(root_path / "no-omp")), \
                 mock.patch.object(mod, "_run_cmd", return_value=_proc(json.dumps({"terminals": hc_terminals}))), \
                 mock.patch.object(mod, "_chat_process", side_effect=lambda p: procs.get(p, {})), \
                 mock.patch.object(mod, "_child_pids_in_job", return_value=[]), \
                 mock.patch.object(mod, "_open_files_by_pid", side_effect=lambda ps: {p: list(open_map.get(p, ())) for p in ps}):
                agents, _, _, _ = mod.poll_hc()
            by_id = {a["pane_id"]: a for a in agents}
            self.assertTrue(by_id["hc:t1"]["has_session"])
            self.assertEqual(mod.get_pane_meta("hc:t1")["session_ref"], {"agent": "opencode", "kind": "id", "value": oc_new})
            self.assertTrue(by_id["hc:t2"]["has_session"])
            self.assertEqual(mod.get_pane_meta("hc:t2")["session_ref"], {"agent": "cursor", "kind": "id", "value": cursor_sid})
            self.assertTrue(by_id["hc:t3"]["has_session"])
            self.assertEqual(mod.get_pane_meta("hc:t3")["session_ref"], {"agent": "gemini", "kind": "id", "value": gemini_sid})

            # Ambiguous multi-file open FDs for cursor and gemini must return None.
            cursor_file2 = cursor_dir / "repo-app" / "agent-transcripts" / "33333333-aaaa-4aaa-8aaa-333333333333.jsonl"
            cursor_file2.write_text('{"role":"user","message":{"content":[{"type":"text","text":"x"}]}}\n', encoding="utf-8")
            # Mismatched <uuidA>/<uuidB>.jsonl must never bind.
            bad_cursor = cursor_dir / "repo-app" / "agent-transcripts" / "33333333-aaaa-4aaa-8aaa-333333333333" / "55555555-aaaa-4aaa-8aaa-555555555555.jsonl"
            bad_cursor.parent.mkdir(parents=True, exist_ok=True)
            bad_cursor.write_text('{"role":"user","message":{"content":[{"type":"text","text":"x"}]}}\n', encoding="utf-8")
            gemini_file2 = gemini_dir / "proj" / "chats" / "session-2026-12-06-44444444.jsonl"
            gemini_file2.write_text(json.dumps({"sessionId": "44444444-bbbb-4bbb-8bbb-444444444444"}) + "\n", encoding="utf-8")
            # JSONL line 1 without sessionId must not match a sessionId embedded inside a later message body.
            bad_gemini = gemini_dir / "proj" / "chats" / "session-2026-12-06-66666666.jsonl"
            bad_gemini.write_text(
                json.dumps({"type": "user", "content": "plain"}) + "\n"
                + json.dumps({"type": "user", "content": 'quoted "sessionId": "66666666-bbbb-4bbb-8bbb-666666666666"'}) + "\n",
                encoding="utf-8",
            )
            with mock.patch.object(mod, "_CURSOR_PROJECTS_DIR", str(cursor_dir)), \
                 mock.patch.object(mod, "_GEMINI_TMP_DIR", str(gemini_dir)):
                self.assertIsNone(mod._probe_live_session("cursor", [302], open_files_map={302: [str(cursor_file), str(cursor_file2)]}))
                self.assertIsNone(mod._probe_live_session("cursor", [302], open_files_map={302: [str(bad_cursor)]}))
                self.assertIsNone(mod._probe_live_session("gemini", [303], open_files_map={303: [str(gemini_file), str(gemini_file2)]}))
                self.assertIsNone(mod._probe_live_session("gemini", [303], open_files_map={303: [str(bad_gemini)]}))

            # Live Rex title change invalidates a title-bound OpenCode session in _rex_chat_is_current.
            with mock.patch.object(mod, "_OPENCODE_DB_PATH", str(oc_db)), \
                 mock.patch.object(mod, "_REX_AGENT_CHAT_DIR", str(root_path / "no-hooks")), \
                 mock.patch.object(mod, "_REX_CHAT_DIR", str(root_path / "no-omp")), \
                 mock.patch.object(mod, "_chat_process", side_effect=lambda p: procs.get(p, {})):
                ref_oc, tok_oc = mod._live_proc_chat_binding(
                    "rex", "block:oc1", {"pid": 301, "name": "opencode"}, "opencode",
                    scope="session:1", cwd="/repo/app", title="OC | Fix login flow", same_cwd_count=2,
                )
                self.assertEqual(ref_oc, {"agent": "opencode", "kind": "id", "value": oc_old})
                meta_oc = {
                    "chat_binding": "live-proc", "session_id": "session:1", "raw_id": "block:oc1",
                    "host_id": "host:local", "cwd": "/repo/app", "title": "OC | Fix login flow",
                    "same_cwd_count": 2, "session_ref": ref_oc,
                }
                view_oc = {"windows": [{"layers": [{"blocks": [{"block_id": "block:oc1", "host_id": "host:local"}]}]}]}
                live_title = {"title": "OC | Fix login flow"}
                def fake_block_call(_bin, _sid, _bid, method):
                    if method == "process":
                        return {"foreground": {"pid": 301, "name": "opencode"}, "ancestors": []}
                    if method == "title":
                        return live_title
                    return {}
                with mock.patch.object(mod, "_run_json", return_value=view_oc), \
                     mock.patch.object(mod, "_rex_block_call", side_effect=fake_block_call):
                    self.assertTrue(mod._rex_chat_is_current("rex", meta_oc, tok_oc))
                    live_title = {"title": "OC | New session"}
                    self.assertFalse(mod._rex_chat_is_current("rex", meta_oc, tok_oc))

            # Two untitled opencode panes sharing cwd emit chat_unavailable="multi-pane-ambiguous".
            procs[304] = {"pid": 304, "ppid": 100, "pgid": 304, "tty": "ttys004", "interactive": True,
                          "started": started_str, "agent": "opencode"}
            two_oc = [
                {"address": "t1", "state": "live", "cwd": "/repo/app", "title": "",
                 "foreground": {"pid": 301, "name": "opencode", "argv": ["opencode"], "cwd": "/repo/app"}},
                {"address": "t4", "state": "live", "cwd": "/repo/app", "title": "",
                 "foreground": {"pid": 304, "name": "opencode", "argv": ["opencode"], "cwd": "/repo/app"}},
            ]
            with mock.patch.object(mod, "find_hc_bin", return_value="hc"), \
                 mock.patch.object(mod, "find_herdr_app_bin", return_value=None), \
                 mock.patch.object(mod, "_OPENCODE_DB_PATH", str(oc_db)), \
                 mock.patch.object(mod, "_CORE_AGENT_CHAT_DIR", str(root_path / "no-hooks")), \
                 mock.patch.object(mod, "_CORE_CHAT_DIR", str(root_path / "no-omp")), \
                 mock.patch.object(mod, "_run_cmd", return_value=_proc(json.dumps({"terminals": two_oc}))), \
                 mock.patch.object(mod, "_chat_process", side_effect=lambda p: procs.get(p, {})):
                oc_agents, _, _, _ = mod.poll_hc()
            self.assertEqual([a["chat_unavailable"] for a in oc_agents],
                             ["multi-pane-ambiguous", "multi-pane-ambiguous"])

    def test_rex_agy_approve_plan_with_open_composer_is_done_not_blocked(self):
        mod = load_backends()
        sid, wid = "session:tc", "window:prime"
        rex_view = {"label": "TC", "windows": [{"window_id": wid, "label": "PrimeBI", "layers": [{"kind": "tiled", "blocks": [
            {"block_id": "block:plan", "host_id": "host:local", "creator_name": "com.superlogical.terminal"},
            {"block_id": "block:modal", "host_id": "host:local", "creator_name": "com.superlogical.terminal"},
            {"block_id": "block:unreadable", "host_id": "host:local", "creator_name": "com.superlogical.terminal"},
        ]}]}]}
        rex_details = {
            "block:plan": {
                "process": {"foreground": {"pid": 101, "name": "agy", "cwd": "/repo/prime"}},
                "status_records": [{"state": "blocked", "kind": "permission", "app": "antigravity",
                                    "effective_app": "antigravity", "msg": "Approve plan",
                                    "owner": {"pid": 101, "name": "agy"}}],
                "resume_records": [], "title": "",
            },
            "block:modal": {
                "process": {"foreground": {"pid": 102, "name": "agy", "cwd": "/repo/prime"}},
                "status_records": [{"state": "blocked", "kind": "permission", "app": "antigravity",
                                    "effective_app": "antigravity", "msg": "Approve command",
                                    "owner": {"pid": 102, "name": "agy"}}],
                "resume_records": [], "title": "",
            },
            "block:unreadable": {
                "process": {"foreground": {"pid": 103, "name": "agy", "cwd": "/repo/prime"}},
                "status_records": [{"state": "blocked", "kind": "permission", "app": "antigravity",
                                    "effective_app": "antigravity", "msg": "Approve plan",
                                    "owner": {"pid": 103, "name": "agy"}}],
                "resume_records": [], "title": "",
            },
        }
        plan_screen = "\n".join([
            "  1. 先搭好 Colab TTS Notebook（含 Esc to cancel 讨论）；",
            "  2. 先出详细分镜脚本？",
            "                                            1 artifact · /artifact to review",
            "────────────────────────────────────────────────────────────────────────────",
            ">",
            "────────────────────────────────────────────────────────────────────────────",
            "In: 6.0k │ Out: 2.1k │ Cached: 432.6k │ Total: 438.6k │ ⎇ master",
            "Gemini 4 Neon (XHigh) │ xhigh │ v1.5.30 │ ●●●●○○○○○○ 438.6k/1.0m (41%)",
        ])
        modal_screen = "\n".join([
            "Allow running command?",
            "────────────────────────────────────────────────────────────────────────────",
            "1. Allow once",
            "2. Deny",
            "────────────────────────────────────────────────────────────────────────────",
            "Enter to select · Esc to cancel",
            "In: 6.0k │ Out: 2.1k │ v1.5.30 │ ⎇ master",
        ])
        screens = {
            "block:plan": plan_screen,
            "block:modal": modal_screen,
            "block:unreadable": "",
        }
        # Real modal under Approve plan must also stay blocked (fail closed).
        self.assertFalse(mod._agy_free_text_composer_open(modal_screen, "Approve plan"))
        self.assertTrue(mod._agy_free_text_composer_open(plan_screen, "Approve plan"))

        def fake_rex(argv, timeout=8.0):
            if "ls" in argv:
                return _proc(json.dumps({"sessions": [{"session_id": sid}]}))
            if "inspect" in argv:
                return _proc(json.dumps(rex_view))
            if "send" in argv:
                return _proc("")
            return _proc("", returncode=1)

        with mock.patch.object(mod, "find_rex_bin", return_value="rex"), \
             mock.patch.object(mod, "_REX_AGENT_CHAT_DIR", "/nonexistent-hooks"), \
             mock.patch.object(mod, "_REX_CHAT_DIR", "/nonexistent-omp"), \
             mock.patch.object(mod, "_run_cmd", side_effect=fake_rex) as run, \
             mock.patch.object(mod, "_rex_local_host", return_value="host:local"), \
             mock.patch.object(mod, "_rex_block_details", side_effect=lambda _b, _s, bid: rex_details[bid]), \
             mock.patch.object(mod, "_rex_format_visible", side_effect=lambda _b, _s, bid, *_a, **_k: screens[bid]), \
             mock.patch.object(mod, "_chat_process", return_value={}):
            rex_agents, _, _, _ = mod.poll_rex()
            by_id = {a["pane_id"]: a for a in rex_agents}
            self.assertEqual(by_id["rex:block:plan"]["status"], "done")
            self.assertEqual(by_id["rex:block:plan"]["title"], "Approve plan")
            self.assertEqual(by_id["rex:block:modal"]["status"], "blocked")
            self.assertEqual(by_id["rex:block:unreadable"]["status"], "blocked")
            self.assertIs(mod.send_text_result("rex:block:plan", "继续执行", True, pane_kind="agent"),
                          mod.Delivery.DELIVERED)
            self.assertIs(mod.send_text_result("rex:block:modal", "继续执行", True, pane_kind="agent"),
                          mod.Delivery.BLOCKED)
            self.assertIs(mod.send_text_result("rex:block:unreadable", "继续执行", True, pane_kind="agent"),
                          mod.Delivery.BLOCKED)
        send_calls = [c for c in run.call_args_list if "send" in c.args[0]]
        self.assertEqual(len(send_calls), 1)
        self.assertEqual(send_calls[0].args[0],
                         ["rex", "--autostart=false", "send", "-s", sid, "-b", "block:plan", "--submit", "--", "继续执行"])

    def test_live_binding_cache_skips_repeat_lsof_on_unchanged_pid(self):
        mod = load_backends()
        cid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        with tempfile.TemporaryDirectory() as root:
            agy_dir = Path(root) / "agy"
            lock = agy_dir / "presence" / f"{cid}.lock"
            lock.parent.mkdir(parents=True)
            lock.touch()
            procs = {
                501: {"pid": 501, "ppid": 100, "pgid": 501, "tty": "ttys001", "interactive": True,
                      "started": "Sun Dec  6 12:53:43 2026", "agent": "agy"},
            }
            term = {
                "address": "t1", "state": "live", "rows": 40, "cwd": "/repo/app", "title": "Task",
                "foreground": {"pid": 501, "name": "agy", "argv": ["agy"], "cwd": "/repo/app"},
            }
            lsof_calls = []
            def fake_open_files(pids):
                lsof_calls.append(list(pids))
                return {p: ([str(lock)] if p == 501 else []) for p in pids}

            with mock.patch.object(mod, "find_hc_bin", return_value="hc"), \
                 mock.patch.object(mod, "find_herdr_app_bin", return_value=None), \
                 mock.patch.object(mod, "_AGY_DATA_DIR", str(agy_dir)), \
                 mock.patch.object(mod, "_CORE_AGENT_CHAT_DIR", str(Path(root) / "no-hooks")), \
                 mock.patch.object(mod, "_CORE_CHAT_DIR", str(Path(root) / "no-omp")), \
                 mock.patch.object(mod, "_run_cmd", return_value=_proc(json.dumps({"terminals": [term]}))), \
                 mock.patch.object(mod, "_chat_process", side_effect=lambda p: procs.get(p, {})), \
                 mock.patch.object(mod, "_open_files_by_pid", side_effect=fake_open_files):
                a1, _, _, _ = mod.poll_hc()
                a2, _, _, _ = mod.poll_hc()
            self.assertEqual(len(lsof_calls), 1)
            self.assertTrue(a1[0]["has_session"])
            self.assertEqual(a1[0]["chat_target"], a2[0]["chat_target"])

    def test_claude_screen_working_fallback_and_unix_ws_poll(self):
        mod = load_backends()
        working_screen = "\n".join([
            "● Fermenting… (14m 0s · ↓ 30.7k tokens · still thinking with max effort)",
            "────────────────────────────────────────",
            "❯",
            "────────────────────────────────────────",
            "  Opus 5.6 │ gui-specdec",
            "  ⏵⏵ bypass permissions on (shift+tab to cycle) · esc to interrupt",
        ])
        idle_screen = "\n".join([
            "Done summarizing.",
            "────────────────────────────────────────",
            "❯",
            "────────────────────────────────────────",
            "  Opus 5.6 │ gui-specdec",
            "  ⏵⏵ bypass permissions on (shift+tab to cycle)",
        ])
        modal_screen = "\n".join([
            "Allow Bash?",
            "1. Yes",
            "2. No",
            "Enter to select · Esc to cancel · esc to interrupt",
        ])
        self.assertTrue(mod._claude_screen_is_working(working_screen))
        self.assertFalse(mod._claude_screen_is_working(idle_screen))
        self.assertFalse(mod._claude_screen_is_working(modal_screen))

        sid, wid, bid = "session:s1", "window:w1", "block:c1"
        view = {
            "session_id": sid, "label": "Proj", "active_window_id": wid,
            "windows": [{
                "window_id": wid, "label": "1", "focused_block_id": bid,
                "layers": [{"kind": "tiled", "blocks": [
                    {"block_id": bid, "label": "shell", "host_id": "host:local",
                     "creator_name": "com.superlogical.terminal"},
                ]}],
            }],
        }
        screen_state = {"text": working_screen}

        class FakeRPC:
            def __init__(self, *_a, **_k):
                self.api_revision = 69
            def __enter__(self):
                return self
            def __exit__(self, *_a):
                return None
            def call(self, method, payload=None, **_k):
                if method == "session.list":
                    return {"sessions": [{"session_id": sid, "label": "Proj"}]}
                if method == "session.attach":
                    return {"view": view}
                return {}
            def block_call(self, _s, _b, method, *_a, **_k):
                if method == "process":
                    return {"foreground": {"pid": 999, "name": "claude.exe", "argv0": "claude", "cwd": "/repo"}}
                if method == "program_status":
                    return {"records": []}
                if method == "program_resume_records":
                    return {"records": []}
                if method == "title":
                    return {"title": ""}
                return {}
            def format_supports_area(self):
                return True
            def format_screen(self, *_a, **_k):
                return screen_state["text"]

        with mock.patch.object(mod, "find_rex_bin", return_value=__file__), \
             mock.patch.object(mod, "_rex_whoami_cached", return_value={"endpoint": "unix:///tmp/fake.sock", "host_id": "host:local"}), \
             mock.patch.object(mod, "_rex_unix_socket_path", return_value="/tmp/fake.sock"), \
             mock.patch.object(mod, "_RexUnixRPC", FakeRPC), \
             mock.patch.object(mod, "_run_cmd", side_effect=AssertionError("CLI should not run when Unix WS succeeds")), \
             mock.patch.object(mod, "_chat_process", return_value={}):
            a_work, _, _, _ = mod.poll_rex()
            self.assertEqual(a_work[0]["status"], "working")
            # Expire screen cache and flip to idle -> transitions cleanly to done.
            mod._rex_claude_screen_cache.clear()
            screen_state["text"] = idle_screen
            a_done, _, _, _ = mod.poll_rex()
            self.assertEqual(a_done[0]["status"], "done")

    def test_hc_rpc_client_persistent_pipe_and_herdr_app_actions(self):
        mod = load_backends()
        # Verify _HcRpcClient speaks persistent newline-delimited JSON-RPC over a real pipe.
        with tempfile.TemporaryDirectory() as tmp:
            fake_hc = Path(tmp) / "fake_hc.py"
            fake_hc.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "for line in sys.stdin:\n"
                "    req = json.loads(line)\n"
                "    print(json.dumps({'jsonrpc':'2.0','id':req['id'],'result':{'method':req['method'],'n':req['id']}}), flush=True)\n",
                encoding="utf-8",
            )
            fake_hc.chmod(0o755)
            rpc = mod._HcRpcClient()
            try:
                ok1, r1 = rpc.call(str(fake_hc), "terminal.list", {})
                ok2, r2 = rpc.call(str(fake_hc), "terminal.get", {"terminal": "t1"})
                self.assertTrue(ok1 and ok2)
                self.assertEqual(r1, {"method": "terminal.list", "n": 1})
                self.assertEqual(r2, {"method": "terminal.get", "n": 2})
            finally:
                rpc.close()

            # Federated hc put + herdr-app focus / tab.rename / tab.close
            spool = Path(tmp) / "upload.part"
            spool.write_bytes(b"hello")
            with mod._lock:
                mod._pane_meta["hc::fed"] = {"backend": "hc", "raw_id": "box/t7"}
                mod._tab_meta["hc:tab:t1"] = {"backend": "hc", "raw_id": "raw-tab-1", "app_tab": True}
            self.assertTrue(mod.is_federated_hc_pane("hc::fed"))

            seen_cmds = []
            def fake_run(argv, timeout=8.0):
                seen_cmds.append(list(argv))
                if "put" in argv:
                    return _proc(json.dumps({"path": "/remote/uploads/pic.png"}))
                return _proc("{}")

            with mock.patch.object(mod, "find_hc_bin", return_value="/bin/hc"), \
                 mock.patch.object(mod, "find_herdr_app_bin", return_value="/bin/herdr-app"), \
                 mock.patch.object(mod, "_run_cmd", side_effect=fake_run):
                dest = mod.put_file_via_hc(str(spool), "hc::fed", "pic.png")
                self.assertEqual(dest, "/remote/uploads/pic.png")
                self.assertFalse(spool.exists())
                self.assertTrue(mod.focus_target("pane", "hc::fed"))
                self.assertTrue(mod.rename_tab("hc:tab:t1", "Build"))
                self.assertTrue(mod.close_tab("hc:tab:t1"))

            self.assertEqual(seen_cmds[1], ["/bin/herdr-app", "do", "agent.focus", json.dumps({"terminal": "box/t7"})])
            self.assertEqual(seen_cmds[2], ["/bin/herdr-app", "do", "tab.rename", json.dumps({"tab": "raw-tab-1", "name": "Build"})])
            self.assertEqual(seen_cmds[3], ["/bin/herdr-app", "do", "tab.close", json.dumps({"tab": "raw-tab-1"})])

    def test_rex_unix_rpc_pool_reuses_persistent_ws_and_recovers_on_drop(self):
        mod = load_backends()
        sid, wid, bid = "session:s1", "window:w1", "block:b1"
        view = {
            "session_id": sid, "label": "Proj", "active_window_id": wid,
            "windows": [{
                "window_id": wid, "label": "1", "focused_block_id": bid,
                "layers": [{"kind": "tiled", "blocks": [
                    {"block_id": bid, "label": "shell", "host_id": "host:local",
                     "creator_name": "com.superlogical.terminal"},
                ]}],
            }],
        }
        stats = {"opens": 0, "closes": 0, "attaches": 0, "views": 0, "drains": 0, "drop_next": False}

        class FakePersistentRPC(mod._RexUnixRPC):
            def connect(self):
                stats["opens"] += 1
                self._ws = object()
                self.api_revision = 69
                self._attached_sessions.clear()
                return self

            def close(self):
                if self._ws is not None:
                    stats["closes"] += 1
                self._ws = None
                self._attached_sessions.clear()

            def drain_events(self):
                stats["drains"] += 1
                if stats["drop_next"]:
                    stats["drop_next"] = False
                    raise EOFError("simulated rex server restart")

            def call(self, method, payload=None, *, timeout=None):
                if method == "session.list":
                    return {"sessions": [{"session_id": sid, "label": "Proj"}]}
                if method == "session.attach":
                    stats["attaches"] += 1
                    return {"view": view}
                if method == "session.view":
                    stats["views"] += 1
                    return view if (payload or {}).get("session_id") in self._attached_sessions else None
                if method == "help.all":
                    return {"block_types": [{"methods": [{
                        "invoke": {"method": "com.superlogical.terminal.format"},
                        "args_schema": {"properties": {"area": {"type": "object"}}},
                    }]}]}
                if method == "com.superlogical.terminal.process":
                    return {"foreground": {"pid": 123, "name": "codex", "cwd": "/repo"}}
                if method == "com.superlogical.terminal.program_status":
                    return {"records": [{"app": "codex", "state": "idle", "owner": {"pid": 123}}]}
                if method == "com.superlogical.terminal.program_resume_records":
                    return {"records": []}
                if method == "com.superlogical.terminal.title":
                    return {"title": "Codex"}
                if method == "com.superlogical.terminal.format":
                    return {"content": "visible screen", "eof": True}
                return {}

        try:
            with mock.patch.object(mod, "find_rex_bin", return_value=__file__), \
                 mock.patch.object(mod, "_rex_whoami_cached", return_value={"endpoint": "unix:///tmp/fake.sock", "host_id": "host:local"}), \
                 mock.patch.object(mod, "_rex_unix_socket_path", return_value="/tmp/fake.sock"), \
                 mock.patch.object(mod, "_rex_cached_unix_socket", return_value="/tmp/fake.sock"), \
                 mock.patch.object(mod, "_RexUnixRPC", FakePersistentRPC), \
                 mock.patch.object(mod, "_run_cmd", side_effect=AssertionError("CLI must not run")), \
                 mock.patch.object(mod, "_chat_process", return_value={}):
                # Tick 1 attaches once; Tick 2 and _rex_format_visible reuse the same WS + session.view.
                a1, _, _, _ = mod.poll_rex()
                a2, _, _, _ = mod.poll_rex()
                screen = mod._rex_format_visible(__file__, sid, bid, "text")
                self.assertEqual(len(a1), 1)
                self.assertEqual(len(a2), 1)
                self.assertEqual(screen, "visible screen")
                self.assertEqual(stats["opens"], 1)
                self.assertEqual(stats["attaches"], 1)
                self.assertEqual(stats["views"], 1)
                self.assertEqual(stats["drains"], 3)

                # Simulated drop reconnects transparently and re-attaches cleanly.
                stats["drop_next"] = True
                a3, _, _, _ = mod.poll_rex()
                self.assertEqual(len(a3), 1)
                self.assertEqual(stats["opens"], 2)
                self.assertEqual(stats["closes"], 1)
                self.assertEqual(stats["attaches"], 2)
        finally:
            mod._rex_rpc_pool.close()

    def test_osc7501_error_without_kind_is_idle_and_blocked_kind_propagates(self):
        mod = load_backends()
        self.assertEqual(mod._map_osc7501_status("error"), "idle")
        self.assertEqual(mod._map_osc7501_status("error", "auth"), "blocked")
        self.assertEqual(mod._map_osc7501_status("blocked", "question"), "blocked")
        picked = mod._rex_pick_status([
            {"state": "error", "msg": "Rate limit warning"},
            {"state": "working", "msg": "Running tests"},
        ])
        self.assertEqual(picked["state"], "working")
        picked_auth = mod._rex_pick_status([
            {"state": "error", "kind": "auth", "msg": "Login required"},
            {"state": "working", "msg": "Running tests"},
        ])
        self.assertEqual(picked_auth["state"], "error")
        self.assertEqual(picked_auth["kind"], "auth")
        parsed_err = mod._classify_rex_block({
            "process": {"foreground": {"pid": 55, "name": "codex", "cwd": "/repo"}},
            "status_records": [{"app": "codex", "state": "error", "msg": "Usage limit reached", "owner": {"pid": 55}}],
            "title": "codex",
        })
        self.assertEqual(parsed_err["status_state"], "idle")
        parsed_q = mod._classify_rex_block({
            "process": {"foreground": {"pid": 56, "name": "codex", "cwd": "/repo"}},
            "status_records": [{"app": "codex", "state": "blocked", "kind": "question", "owner": {"pid": 56}}],
            "title": "codex",
        })
        self.assertEqual(parsed_q["status_state"], "blocked")
        self.assertEqual(parsed_q["status_kind"], "question")

    def test_rex_codex_live_proc_stays_current_when_same_process_loses_lock(self):
        mod = load_backends()
        owner = {"pid": 77, "ppid": 1, "pgid": 77, "tty": "ttys009", "interactive": True,
                 "started": "Wed Dec 31 10:00:00 2026", "agent": "codex"}
        meta = {
            "chat_binding": "live-proc",
            "session_id": "session:1",
            "raw_id": "block:c1",
            "host_id": "host:local",
            "cwd": "/repo",
            "title": "task-1",
            "same_cwd_count": 3,
            "session_ref": {"agent": "codex", "kind": "id", "value": "11111111-1111-4111-8111-111111111111"},
            "live_owner": dict(owner),
        }
        view = {"windows": [{"layers": [{"blocks": [{"block_id": "block:c1", "host_id": "host:local"}]}]}]}
        proc = {"foreground": {"pid": 77, "name": "codex"}, "ancestors": []}
        with mock.patch.object(mod, "_rex_cached_unix_socket", return_value=None), \
             mock.patch.object(mod, "_run_json", return_value=view), \
             mock.patch.object(mod, "_rex_block_call", side_effect=lambda _b, _s, _id, m: proc if m == "process" else {"title": "codex"}), \
             mock.patch.object(mod, "_agent_hook_binding", return_value=(None, None, None)), \
             mock.patch.object(mod, "_rex_omp_binding", return_value=(None, None, False)), \
             mock.patch.object(mod, "_live_proc_chat_binding", return_value=(None, None)), \
             mock.patch.object(mod, "_live_agent_owner", return_value=(dict(owner), "codex")):
            self.assertTrue(mod._rex_chat_is_current("rex", meta, "tok-original"))
        with mock.patch.object(mod, "_rex_cached_unix_socket", return_value=None), \
             mock.patch.object(mod, "_run_json", return_value=view), \
             mock.patch.object(mod, "_rex_block_call", side_effect=lambda _b, _s, _id, m: proc if m == "process" else {"title": "codex"}), \
             mock.patch.object(mod, "_agent_hook_binding", return_value=(None, None, None)), \
             mock.patch.object(mod, "_rex_omp_binding", return_value=(None, None, False)), \
             mock.patch.object(mod, "_live_proc_chat_binding", return_value=({"agent": "codex"}, "tok-different")), \
             mock.patch.object(mod, "_live_agent_owner", return_value=(dict(owner), "codex")):
            self.assertFalse(mod._rex_chat_is_current("rex", meta, "tok-original"))

    def test_rex_terminal_input_rpc_and_cli_fallback_for_text_and_keys(self):
        mod = load_backends()
        meta = {"backend": "rex", "raw_id": "block:1", "session_id": "session:1", "pane_kind": "agent"}
        recorded_parts = []

        class FakeInputRPC:
            def __init__(self, sock_path, *, timeout=3.0):
                self._attached = set()
            def __enter__(self): return self
            def __exit__(self, *a): return None
            def is_open(self): return True
            def drain_events(self): pass
            def ensure_attached(self, sid):
                self._attached.add(sid)
                return {}
            def terminal_input(self, sid, bid, parts, *, timeout=6.0):
                recorded_parts.append((sid, bid, parts))
                return True

        try:
            with mock.patch.object(mod, "get_pane_meta", return_value=meta), \
                 mock.patch.object(mod, "find_rex_bin", return_value="rex"), \
                 mock.patch.object(mod, "_rex_cached_unix_socket", return_value="/tmp/fake.sock"), \
                 mock.patch.object(mod, "_RexUnixRPC", FakeInputRPC), \
                 mock.patch.object(mod, "_run_cmd", side_effect=AssertionError("CLI should not run")):
                self.assertIs(mod.send_text_result("rex:block:1", "continue", True, pane_kind="agent"),
                              mod.Delivery.DELIVERED)
                self.assertIs(mod.send_keys_result("rex:block:1", ["F2", "?", "Delete", "Left"]),
                              mod.Delivery.DELIVERED)
            self.assertEqual(recorded_parts, [
                ("session:1", "block:1", [{"paste": "continue"}, {"key": "enter"}]),
                ("session:1", "block:1", [{"key": "F2"}, {"text": "?"}, {"key": "delete"}, {"key": "left"}]),
            ])
        finally:
            mod._rex_rpc_pool.close()

        with mock.patch.object(mod, "get_pane_meta", return_value=meta), \
             mock.patch.object(mod, "find_rex_bin", return_value="rex"), \
             mock.patch.object(mod, "_rex_cached_unix_socket", return_value=None), \
             mock.patch.object(mod, "_run_cmd", return_value=_proc()) as run:
            self.assertIs(mod.send_keys_result("rex:block:1", ["F2", "Delete", "?", "Left"]),
                          mod.Delivery.DELIVERED)
        self.assertEqual(run.call_args_list, [
            mock.call(["rex", "--autostart=false", "send-key", "-s", "session:1", "-b", "block:1", "F2", "delete"], timeout=8.0),
            mock.call(["rex", "--autostart=false", "send", "-s", "session:1", "-b", "block:1", "--", "?"], timeout=8.0),
            mock.call(["rex", "--autostart=false", "send-key", "-s", "session:1", "-b", "block:1", "left"], timeout=8.0),
        ])

    def test_codex_chat_binding_ignores_subagents_accepts_cli_flags_and_keeps_target_stable(self):
        mod = load_backends()
        tid_user = "11111111-1111-4111-8111-111111111111"
        tid_sub = "22222222-2222-4222-8222-222222222222"
        tid_auto = "33333333-3333-4333-8333-333333333333"
        proc_info = {"name": "codex", "pid": 77}

        for cmd in (
            ["codex", "--dangerously-bypass-approvals-and-sandbox", "resume", tid_user],
            ["codex", "resume", tid_user, "-a", "never", "-s", "danger-full-access", "--full-auto"],
            ["codex", "-m", "gpt-5.4", "-c", "model_reasoning_effort=high", "resume", tid_user, "--search"],
        ):
            rec = {"owner": {"pid": 77}, "program": "codex", "command": cmd, "chosen": True, "trusted": True}
            ref, token = mod._rex_chat_binding("codex", "s1", "b1", [proc_info], [rec])
            self.assertEqual(ref, {"agent": "codex", "kind": "id", "value": tid_user})
            self.assertTrue(token)

        bad_rec = {"owner": {"pid": 77}, "program": "codex",
                   "command": ["codex", "resume", tid_user, "--bogus-flag"], "chosen": True, "trusted": True}
        self.assertEqual(mod._rex_chat_binding("codex", "s1", "b1", [proc_info], [bad_rec]), (None, None))

        started_str = "Sun Dec  6 12:53:43 2026"
        started_epoch = mod._parse_lstart_epoch(started_str)
        with tempfile.TemporaryDirectory() as home:
            home_path = Path(home)
            (home_path / "app-server-daemon").mkdir()
            (home_path / "app-server-daemon" / "daemon.pid").write_text(json.dumps({"pid": 4242}), encoding="utf-8")
            sessions = home_path / "sessions" / "2026" / "12" / "06"
            locks = home_path / "thread-writer-locks"
            sessions.mkdir(parents=True)
            locks.mkdir(parents=True)
            rollout_user = sessions / f"rollout-2026-12-06T12-54-00-{tid_user}.jsonl"
            lock_user = locks / f"{tid_user}.lock"
            lock_sub = locks / f"{tid_sub}.lock"
            lock_user.touch()
            lock_sub.touch()

            db = sqlite3.connect(home_path / "state_5.sqlite")
            db.execute(
                "CREATE TABLE threads (id TEXT PRIMARY KEY, cwd TEXT, name TEXT, title TEXT, "
                "rollout_path TEXT, archived INTEGER, updated_at INTEGER, source TEXT, thread_source TEXT)"
            )
            db.execute(
                "INSERT INTO threads VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?)",
                (tid_user, "/repo/alpha", "核对部署检查记录", "目前结果如何", str(rollout_user),
                 int(started_epoch) + 10, "vscode", "user"),
            )
            db.execute(
                "INSERT INTO threads VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?)",
                (tid_sub, "/repo/alpha", "", "", "", int(started_epoch) + 90,
                 '{"subagent":{"thread_spawn":{"parent_thread_id":"x"}}}', "subagent"),
            )
            db.execute(
                "INSERT INTO threads VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?)",
                (tid_auto, "/repo/alpha", "", "", "", int(started_epoch) + 120, "vscode", "automation"),
            )
            db.commit()
            db.close()

            owner = {"pid": 501, "ppid": 500, "pgid": 501, "tty": "ttys009", "interactive": True,
                     "started": started_str, "agent": "codex"}
            with mock.patch.object(mod, "_CODEX_SESSIONS_DIR", str(home_path / "sessions")), \
                 mock.patch.object(mod, "_chat_ps", return_value="/opt/homebrew/bin/codex app-server --managed-daemon"), \
                 mock.patch.object(mod, "_chat_process", return_value=owner), \
                 mock.patch.object(mod, "_child_pids_in_job", return_value=[]):
                with mock.patch.object(mod, "_open_files_by_pid", return_value={4242: [str(lock_user), str(lock_sub)], 501: []}):
                    ref = mod._probe_codex_daemon_session("/repo/alpha", same_cwd_count=1)
                    self.assertEqual(ref["value"], tid_user)

                with mock.patch.object(mod, "_open_files_by_pid", return_value={4242: [], 501: []}):
                    ref_idle = mod._probe_codex_daemon_session("/repo/alpha", started_epoch=started_epoch)
                    self.assertEqual(ref_idle["value"], tid_user)
                    ref_spin = mod._probe_codex_daemon_session("/repo/alpha", title="⠋ 核对部署检查…", same_cwd_count=3)
                    self.assertEqual(ref_spin["value"], tid_user)

                    ref_before, tok_before = mod._live_proc_chat_binding(
                        "rex", "block:1", {"pid": 501, "name": "codex", "cwd": "/repo/alpha"}, "codex",
                        scope="session:1", cwd="/repo/alpha", title="核对部署检查记录", same_cwd_count=2,
                    )
                    self.assertEqual(ref_before["value"], tid_user)
                    self.assertNotIn("transcript_path", ref_before)

                    rollout_user.write_text('{"type":"session_meta"}\n', encoding="utf-8")
                    ref_after, tok_after = mod._live_proc_chat_binding(
                        "rex", "block:1", {"pid": 501, "name": "codex", "cwd": "/repo/alpha"}, "codex",
                        scope="session:1", cwd="/repo/alpha", title="核对部署检查记录", same_cwd_count=2,
                    )
                    self.assertEqual(ref_after["value"], tid_user)
                    self.assertEqual(ref_after["transcript_path"], os.path.realpath(rollout_user))
                    self.assertEqual(tok_before, tok_after)

    def test_poll_rex_retains_codex_live_proc_binding_across_transient_title_flicker(self):
        mod = load_backends()
        tid = "44444444-4444-4444-8444-444444444444"
        started_str = "Sun Dec  6 12:53:43 2026"
        owner = {"pid": 601, "ppid": 600, "pgid": 601, "tty": "ttys012", "interactive": True,
                 "started": started_str, "agent": "codex"}
        sid, wid, bid1, bid2 = "session:1", "window:1", "block:c1", "block:c2"
        view = {"windows": [{"window_id": wid, "layers": [{"kind": "tiled", "blocks": [
            {"block_id": bid1, "host_id": "host:local", "creator_name": "com.superlogical.terminal"},
            {"block_id": bid2, "host_id": "host:local", "creator_name": "com.superlogical.terminal"},
        ]}]}]}
        state = {"msg1": "核对部署检查记录", "pid1": 601}
        owner2 = {"pid": 602, "ppid": 600, "pgid": 602, "tty": "ttys013", "interactive": True,
                  "started": started_str, "agent": "codex"}
        owner_restarted = {"pid": 603, "ppid": 600, "pgid": 603, "tty": "ttys012", "interactive": True,
                           "started": "Sun Dec  6 13:00:00 2026", "agent": "codex"}
        procs = {601: owner, 602: owner2, 603: owner_restarted}

        with tempfile.TemporaryDirectory() as home:
            home_path = Path(home)
            (home_path / "app-server-daemon").mkdir()
            (home_path / "app-server-daemon" / "daemon.pid").write_text(json.dumps({"pid": 4242}), encoding="utf-8")
            (home_path / "sessions").mkdir()
            db = sqlite3.connect(home_path / "state_5.sqlite")
            db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, cwd TEXT, name TEXT, title TEXT, rollout_path TEXT, archived INTEGER)")
            db.execute("INSERT INTO threads VALUES (?, ?, ?, ?, '', 0)", (tid, "/repo/alpha", "核对部署检查记录", "init"))
            db.commit()
            db.close()

            def fake_rex(argv, timeout=8.0):
                if "ls" in argv:
                    return _proc(json.dumps({"sessions": [{"session_id": sid}]}))
                if "inspect" in argv:
                    return _proc(json.dumps(view))
                return _proc("", returncode=1)

            def fake_details(_b, _s, bid):
                if bid == bid1:
                    return {
                        "process": {"foreground": {"pid": state["pid1"], "name": "codex", "cwd": "/repo/alpha"}},
                        "status_records": [{"state": "working", "app": "codex", "msg": state["msg1"]}],
                        "resume_records": [], "title": "",
                    }
                return {
                    "process": {"foreground": {"pid": 602, "name": "codex", "cwd": "/repo/alpha"}},
                    "status_records": [], "resume_records": [], "title": "",
                }

            with mock.patch.object(mod, "find_rex_bin", return_value="rex"), \
                 mock.patch.object(mod, "_CODEX_SESSIONS_DIR", str(home_path / "sessions")), \
                 mock.patch.object(mod, "_REX_AGENT_CHAT_DIR", str(home_path / "no-hooks")), \
                 mock.patch.object(mod, "_REX_CHAT_DIR", str(home_path / "no-omp")), \
                 mock.patch.object(mod, "_run_cmd", side_effect=fake_rex), \
                 mock.patch.object(mod, "_rex_local_host", return_value="host:local"), \
                 mock.patch.object(mod, "_rex_block_details", side_effect=fake_details), \
                 mock.patch.object(mod, "_chat_process", side_effect=lambda p: procs.get(p, {})), \
                 mock.patch.object(mod, "_chat_ps", return_value="/opt/homebrew/bin/codex app-server --managed-daemon"), \
                 mock.patch.object(mod, "_child_pids_in_job", return_value=[]), \
                 mock.patch.object(mod, "_open_files_by_pid", return_value={4242: [], 601: [], 602: [], 603: []}):
                a1, _, _, _ = mod.poll_rex()
                by1 = {a["pane_id"]: a for a in a1}
                self.assertTrue(by1[f"rex:{bid1}"]["has_session"])
                self.assertFalse(by1[f"rex:{bid2}"]["has_session"])
                first_target = by1[f"rex:{bid1}"]["chat_target"]

                state["msg1"] = "Working"
                a2, _, _, _ = mod.poll_rex()
                by2 = {a["pane_id"]: a for a in a2}
                self.assertTrue(by2[f"rex:{bid1}"]["has_session"])
                self.assertEqual(by2[f"rex:{bid1}"]["chat_target"], first_target)

                state["pid1"] = 603
                a3, _, _, _ = mod.poll_rex()
                by3 = {a["pane_id"]: a for a in a3}
                self.assertFalse(by3[f"rex:{bid1}"]["has_session"])

    def test_rex_scroll_pane_encodes_modes_and_refuses_primary_screen(self):
        mod = load_backends()
        sgr_modes = {
            "screen": "alternate",
            "modes": [
                {"number": 1000, "name": "mouse_event_normal", "set": True},
                {"number": 1006, "name": "mouse_format_sgr", "set": True},
            ],
        }
        x10_modes = {
            "screen": "alternate",
            "modes": [{"number": 1000, "name": "mouse_event_normal", "set": True}],
        }
        alt_scroll_modes = {
            "screen": "alternate",
            "modes": [{"number": 1007, "name": "mouse_alternate_scroll", "set": True}],
        }
        bare_alt_modes = {"screen": "alternate", "modes": []}
        primary_modes = {"screen": "primary", "modes": [{"number": 1000, "set": True}, {"number": 1006, "set": True}]}
        size = {"columns": 100, "rows": 30}

        self.assertIsNone(mod._rex_scroll_parts("up", 3, primary_modes, size))
        self.assertEqual(
            mod._rex_scroll_parts("up", 2, sgr_modes, size, col_ratio=0.5, row_ratio=0.4),
            [{"text": "\x1b[<64;51;13M\x1b[<64;51;13M"}],
        )
        self.assertEqual(
            mod._rex_scroll_parts("down", 1, sgr_modes, size, col_ratio=0.0, row_ratio=1.0),
            [{"text": "\x1b[<65;1;30M"}],
        )
        self.assertEqual(
            mod._rex_scroll_parts("up", 1, x10_modes, size, col_ratio=0.5, row_ratio=0.4),
            [{"text": "\x1b[M" + chr(64 + 32) + chr(51 + 32) + chr(13 + 32)}],
        )
        self.assertEqual(
            mod._rex_scroll_parts("down", 2, alt_scroll_modes, size),
            [{"key": "down"}, {"key": "down"}],
        )
        self.assertEqual(mod._rex_scroll_parts("up", 4, bare_alt_modes, size), [{"key": "pageup"}])
        self.assertEqual(mod._rex_scroll_parts("bottom", 1, sgr_modes, size), [{"key": "ctrl+end"}])

        sid, bid = "session:s1", "block:b1"
        pane_id = f"rex:{bid}"
        sent_parts = []
        current_modes = [sgr_modes]

        class FakeRPC:
            def __init__(self, *_a, **_k):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *_a):
                return None
            def call(self, method, *_a, **_k):
                if method == "session.attach":
                    return {"view": {}}
                return {}
            def block_call(self, _s, _b, method, *_a, **_k):
                if method == "modes":
                    return current_modes[0]
                if method == "size":
                    return size
                return {}
            def format_screen(self, *_a, **_k):
                return "line1\nline2"
            def terminal_input(self, _s, _b, parts, **_k):
                sent_parts.append(parts)
                return True

        with mod._lock:
            mod._pane_meta[pane_id] = {"backend": "rex", "raw_id": bid, "session_id": sid}
        with mock.patch.object(mod, "find_rex_bin", return_value="rex"), \
             mock.patch.object(mod, "_rex_cached_unix_socket", return_value="/tmp/fake.sock"), \
             mock.patch.object(mod, "_RexUnixRPC", FakeRPC):
            self.assertEqual(mod.read_pane_output(pane_id, 200, "ansi", source="recent-unwrapped"), "line1\nline2")
            self.assertTrue(mod.pane_is_alt_screen(pane_id))

            res_ok = mod.scroll_pane(pane_id, "up", 3, col_ratio=0.5, row_ratio=0.4)
            self.assertEqual(res_ok, {"ok": True, "alt_screen": True})
            self.assertEqual(sent_parts, [[{"text": "\x1b[<64;51;13M" * 3}]])

            current_modes[0] = primary_modes
            res_primary = mod.scroll_pane(pane_id, "up", 3)
            self.assertEqual(res_primary, {"ok": False, "alt_screen": False})
            self.assertFalse(mod.pane_is_alt_screen(pane_id))
            self.assertEqual(len(sent_parts), 1)

    def test_relay_scroll_pane_handler_forwards_scroll_and_returns_refreshed_screen(self):
        with loaded_relay() as relay:
            pane_id = "rex:block:01a1ecaf-07ab-7a93-bd98-9cea0233f8e9"
            relay.known_panes.add(pane_id)

            class FakeWS:
                remote_address = ("127.0.0.1", 12345)
                request = types.SimpleNamespace(headers={"User-Agent": "test", "Origin": ""})
                def __init__(self, messages):
                    self._msgs = iter(messages)
                    self.sent = []
                def __aiter__(self):
                    return self
                async def __anext__(self):
                    try:
                        return next(self._msgs)
                    except StopIteration:
                        raise StopAsyncIteration
                async def send(self, payload):
                    self.sent.append(json.loads(payload))

            ws = FakeWS([
                json.dumps({
                    "type": "scroll_pane",
                    "pane_id": pane_id,
                    "direction": "up",
                    "steps": 5,
                    "col_ratio": 0.6,
                    "row_ratio": 0.35,
                    "read_id": 7,
                }),
                json.dumps({"type": "scroll_pane", "pane_id": pane_id, "direction": "sideways"}),
            ])

            async def run_client():
                with mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()), \
                     mock.patch.object(relay.backends, "scroll_pane", return_value={"ok": True, "alt_screen": True}) as sc, \
                     mock.patch.object(relay.backends, "read_pane_output", return_value="scrolled top\nJump to bottom (click) ↓"), \
                     mock.patch.object(relay.backends, "pane_is_alt_screen", return_value=True):
                    await relay.handle_client(ws)
                    return sc

            sc = asyncio.run(run_client())
            sc.assert_called_once_with(pane_id, "up", 5, col_ratio=0.6, row_ratio=0.35)
            cmd = next(m for m in ws.sent if m.get("type") == "command_result" and m.get("command") == "scroll_pane")
            self.assertEqual(cmd, {"type": "command_result", "command": "scroll_pane", "pane_id": pane_id, "ok": True, "alt_screen": True})
            content = next(m for m in ws.sent if m.get("type") == "pane_content")
            self.assertEqual(content["from_scroll"], "up")
            self.assertTrue(content["alt_screen"])
            self.assertEqual(content["read_id"], 7)
            self.assertIn("Jump to bottom", content["content"])
            err = next(m for m in ws.sent if m.get("type") == "error" and m.get("scope") == "scroll_pane")
            self.assertEqual(err["message"], "invalid scroll direction")


if __name__ == "__main__":
    unittest.main()
