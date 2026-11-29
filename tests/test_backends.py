"""Unit tests for omni-remote multi-backend integration (herdr-core / hc and Rex)."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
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


if __name__ == "__main__":
    unittest.main()
