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

    def test_poll_rex_maps_sessions_windows_agents_and_shells(self):
        mod = load_backends()
        sid = "session:01a1ecac-f941-7db7-a626-1b2c73a5e5be"
        wid = "window:01a1ecac-f942-73f3-bb3b-2afe844576d5"
        bid1 = "block:01a1ecaf-07ab-7a93-bd98-9cea0233f8e9"
        bid2 = "block:01a1ecaf-5fbe-7036-9626-027a19c38813"

        def fake_run(argv, timeout=8.0):
            if "ls" in argv:
                return _proc(json.dumps({"sessions": [{"session_id": sid, "label": "Work"}]}))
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
                                {"block_id": bid1, "label": "codex-main", "creator_name": "com.superlogical.terminal"},
                                {"block_id": bid2, "label": "shell", "creator_name": "com.superlogical.terminal"},
                            ]
                        }],
                    }],
                }))
            if argv[-1] == "process":
                if bid1 in argv:
                    return _proc(json.dumps({"foreground": {"name": "codex", "cwd": "/repo/api"}}))
                return _proc(json.dumps({"foreground": {"name": "zsh", "cwd": "/repo/api"}}))
            if argv[-1] == "program_status":
                if bid1 in argv:
                    return _proc(json.dumps({"records": [{"state": "working", "app": "codex", "msg": "Running tests"}]}))
                return _proc(json.dumps({"records": []}))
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


if __name__ == "__main__":
    unittest.main()
