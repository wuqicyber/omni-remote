from contextlib import ExitStack
import importlib.util
import json
from pathlib import Path
import os
import sys
import tempfile
import unittest
from unittest import mock

from test_backends import BACKENDS_PATH, _proc, load_backends
from test_herdr_relay import loaded_relay


FIRST = "aaaaaaaa-aaaa-4aaa-aaaa-aaaaaaaaaaaa"
SECOND = "bbbbbbbb-bbbb-4bbb-bbbb-bbbbbbbbbbbb"


def process(pid, ppid, pgid, agent=None, tty="ttys004", interactive=True):
    return {"pid": pid, "ppid": ppid, "pgid": pgid, "tty": tty, "interactive": interactive,
            "started": "Sun Nov 29 00:00:00 2026", "agent": agent}


@unittest.skipUnless(os.name == "posix", "requires local POSIX process identity")
class AgentChatTests(unittest.TestCase):
    def setUp(self):
        self.backends = load_backends()
        spec = importlib.util.spec_from_file_location("omni_agent_chat_test", BACKENDS_PATH.with_name("agent_chat.py"))
        self.hook = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, {"backends": self.backends}):
            spec.loader.exec_module(self.hook)
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(mock.patch.object(self.backends, "_CORE_AGENT_CHAT_DIR", str(self.root / "core")))
        stack.enter_context(mock.patch.object(self.backends, "_REX_AGENT_CHAT_DIR", str(self.root / "rex")))
        self.owners = {}
        stack.enter_context(mock.patch.object(self.backends, "_chat_process", side_effect=lambda pid: self.owners.get(pid, {})))

    def report(self, env, pid, agent, session, stamp, event="SessionStart", path=None):
        with mock.patch.dict(os.environ, {"REX_BLOCK": "", "HC_TERMINAL_ID": "", **env}), \
             mock.patch.object(self.hook, "interactive_owner", return_value=self.owners[pid]):
            self.hook.report(agent, {"hook_event_name": event, "session_id": session,
                                     "transcript_path": path, "prompt": "must not persist"}, stamp)

    def test_same_directory_core_panes_keep_distinct_conversations_until_each_ends(self):
        self.owners.update({42: process(42, 41, 41, "claude"), 52: process(52, 51, 52, "claude", "ttys005")})
        self.report({"HC_TERMINAL_ID": "t1"}, 42, "claude", FIRST, 1)
        self.report({"HC_TERMINAL_ID": "t2"}, 52, "claude", SECOND, 2)
        self.assertNotIn("must not persist", (self.root / "core" / "t1.json").read_text())
        current = {"t1": {"pid": 41, "name": "zsh"}, "t2": {"pid": 52, "name": "claude"}}

        def native(argv, timeout):
            if argv[1] == "get":
                return _proc(json.dumps({"address": argv[2], "state": "live", "foreground": current[argv[2]]}))
            return _proc(json.dumps({"terminals": [{"state": "live", "address": addr,
                        "cwd": "/same/repo", "foreground": fg} for addr, fg in current.items()]}))

        with mock.patch.object(self.backends, "find_hc_bin", return_value="hc"), \
             mock.patch.object(self.backends, "_hc_app_layout", return_value={}), \
             mock.patch.object(self.backends, "_run_cmd", side_effect=native):
            agents, _, _, _ = self.backends.poll_hc()
            a, b = agents
            self.assertEqual([a["agent"], b["agent"]], ["claude", "claude"])
            self.assertNotEqual(a["chat_target"], b["chat_target"])
            meta_a = self.backends.get_pane_meta("hc:t1")
            meta_b = self.backends.get_pane_meta("hc:t2")
            self.assertEqual(meta_a["session_ref"]["value"], FIRST)
            self.assertEqual(meta_b["session_ref"]["value"], SECOND)
            self.assertTrue(self.backends.core_chat_current(meta_a, a["chat_target"]))
            self.report({"HC_TERMINAL_ID": "t1"}, 42, "claude", SECOND, 4)
            self.report({"HC_TERMINAL_ID": "t1"}, 42, "claude", FIRST, 5, "SessionEnd")
            self.report({"HC_TERMINAL_ID": "t1"}, 42, "claude", FIRST, 3, "UserPromptSubmit")
            self.assertFalse(self.backends.core_chat_current(meta_a, a["chat_target"]))
            self.assertEqual(self.backends._hc_chat_binding("hc", "t1")[0]["value"], SECOND)
            self.report({"HC_TERMINAL_ID": "t1"}, 42, "claude", SECOND, 6, "SessionEnd")
            self.assertEqual(self.backends._hc_chat_binding("hc", "t1"), (None, None))
            self.owners[52]["started"] = "Sun Nov 29 01:00:00 2026"
            self.assertFalse(self.backends.core_chat_current(meta_b, b["chat_target"]))

    def test_rex_live_hook_works_without_a_resume_rule_and_rechecks_the_host(self):
        bid, sid, host = "block:a", "session:a", "host:local"
        self.owners[42] = process(42, 41, 42, "codex")
        self.report({"REX_BLOCK": bid}, 42, "codex", FIRST, 1)
        foreground = {"name": "codex", "pid": 42, "cwd": "/same/repo"}
        block = {"creator_name": "com.superlogical.terminal", "block_id": bid, "host_id": host}
        view = {"windows": [{"window_id": "window:a", "layers": [{"kind": "tiled", "blocks": [block]}]}]}
        resume = {"chosen": True, "trusted": False, "untrusted_reason": "no_rule", "command": ["codex", "resume", SECOND]}
        detail = {"process": {"foreground": foreground}, "resume_records": [resume]}

        def native(argv, timeout):
            return _proc(json.dumps({"sessions": [{"session_id": sid}]} if "ls" in argv else view))

        with mock.patch.object(self.backends, "find_rex_bin", return_value="rex"), \
             mock.patch.object(self.backends, "_run_cmd", side_effect=native), \
             mock.patch.object(self.backends, "_rex_local_host", return_value=host), \
             mock.patch.object(self.backends, "_rex_block_details", return_value=detail), \
             mock.patch.object(self.backends, "_rex_block_call", return_value=detail["process"]):
            agents, _, _, _ = self.backends.poll_rex()
            [agent] = agents
            meta = self.backends.get_pane_meta(agent["pane_id"])
            self.assertEqual(meta["session_ref"]["value"], FIRST)
            self.assertNotIn(FIRST, json.dumps(agent))
            token = agent["chat_target"]
            self.assertTrue(self.backends.rex_bridge_chat_current(meta, token))
            block["host_id"] = "host:remote"
            self.assertFalse(self.backends.rex_bridge_chat_current(meta, token))
            block["host_id"] = host
            self.report({"REX_BLOCK": bid}, 42, "codex", SECOND, 2, "UserPromptSubmit")
            self.assertFalse(self.backends.rex_bridge_chat_current(meta, token))
            self.assertTrue(self.backends.poll_rex()[0][0]["has_session"])
            self.report({"REX_BLOCK": bid}, 42, "codex", SECOND, 3, "SessionEnd")
            resume.update(trusted=True, owner={"pid": 42}, program="codex", command=["codex", "resume", FIRST])
            self.assertFalse(self.backends.poll_rex()[0][0]["has_session"])

    def test_hook_rejects_shared_daemons_and_headless_children(self):
        self.owners.update({42: process(42, 41, 41, "codex"), 41: process(41, 1, 41, "codex")})
        with mock.patch.object(os, "getppid", return_value=42), \
             mock.patch.object(self.backends, "_chat_ps", side_effect=lambda pid, _: {
                 42: "codex app-server", 41: "codex --disable daemon_auto_start",
             }[pid]):
            self.assertEqual(self.hook.interactive_owner("codex"), self.owners[41])
            self.owners[42].update(interactive=False, tty="??")
            self.assertIsNone(self.hook.interactive_owner("codex"))
        self.owners.update({42: process(42, 41, 41, "claude"), 41: process(41, 1, 41, "claude")})
        with mock.patch.object(os, "getppid", return_value=42), \
             mock.patch.object(self.backends, "_chat_ps", return_value="claude -p task"):
            self.assertIsNone(self.hook.interactive_owner("claude"))

    def test_reported_path_never_falls_back_to_another_file_or_escapes_root(self):
        allowed = self.root / "projects"
        project = allowed / "repo"
        project.mkdir(parents=True)
        transcript = project / f"{FIRST}.jsonl"
        transcript.write_text(json.dumps({"type": "user", "uuid": "message", "message": {
            "role": "user", "content": "right conversation",
        }}) + "\n")
        ref = {"agent": "claude", "kind": "id", "value": FIRST, "transcript_path": str(transcript)}
        with loaded_relay() as relay, mock.patch.object(relay.transcript, "LOCAL_ROOTS", [str(allowed)]):
            self.assertEqual(relay.transcript.history(ref)["messages"][0]["text"], "right conversation")
            outside = self.root / transcript.name
            outside.write_text(transcript.read_text())
            escaped = allowed / transcript.name
            escaped.symlink_to(outside)
            for path in (outside, escaped, project / f"{SECOND}.jsonl"):
                with self.subTest(path=path):
                    body = relay.transcript.history({**ref, "transcript_path": str(path)})
                    self.assertEqual(body["unavailable"], "no-log")
                    self.assertEqual(body["messages"], [])
