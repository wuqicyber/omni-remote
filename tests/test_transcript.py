"""Tests for relay/transcript.py -- the agent-transcript reader behind `get_history`.

Fixtures are cut from the real shapes on this machine (196 transcripts, 24716 turns) rather than
invented: the row types, the envelope tags, the duplicate-row replay and the tool_result folding
are all things claude actually writes.
"""
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


TRANSCRIPT_PATH = Path(__file__).resolve().parents[1] / "relay" / "transcript.py"


def load_transcript(environment=None):
    with mock.patch.dict(os.environ, environment or {}, clear=False):
        for name, value in (environment or {}).items():
            if value is None:
                os.environ.pop(name, None)
        spec = importlib.util.spec_from_file_location("herdr_transcript_under_test", TRANSCRIPT_PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module


transcript = load_transcript()


SESSION = "1b3d9f8a-2c4e-4a6b-8d0f-112233445566"


def row(**fields):
    fields.setdefault("uuid", f"u{fields.pop('_n', 0)}")
    fields.setdefault("timestamp", "2026-08-21T00:00:00.000Z")
    return fields


def user_row(content, uuid="u1", **extra):
    return row(type="user", uuid=uuid, message={"role": "user", "content": content}, **extra)


def assistant_row(blocks, uuid="a1", **extra):
    return row(type="assistant", uuid=uuid, message={"role": "assistant", "content": blocks}, **extra)


def write_transcript(root, rows, session=SESSION, project="-home-someone-project"):
    directory = Path(root) / project
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{session}.jsonl"
    with open(path, "w", encoding="utf-8") as handle:
        for item in rows:
            handle.write(json.dumps(item) + "\n")
    return path


def parse(rows):
    return transcript.parse_claude(json.dumps(item) for item in rows)


class ParseTests(unittest.TestCase):
    def test_a_plain_exchange_becomes_two_turns_with_a_title(self):
        turns, title = parse([
            {"type": "ai-title", "aiTitle": "first guess"},
            user_row("does this work?"),
            assistant_row([{"type": "text", "text": "it does"}]),
            {"type": "ai-title", "aiTitle": "final title"},
        ])
        self.assertEqual(title, "final title")  # the last one wins
        self.assertEqual([(t["role"], t["text"]) for t in turns],
                         [("user", "does this work?"), ("assistant", "it does")])
        self.assertEqual(turns[0]["ts"], "2026-08-21T00:00:00.000Z")
        self.assertFalse(turns[0]["truncated"])

    def test_thinking_blocks_are_dropped_and_tool_use_becomes_one_line(self):
        turns, _ = parse([assistant_row([
            {"type": "thinking", "thinking": "a long private deliberation"},
            {"type": "text", "text": "here goes"},
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls -la /tmp"}},
        ])])
        self.assertEqual([(t["role"], t["text"]) for t in turns],
                         [("assistant", "here goes"), ("tool", "Bash(ls -la /tmp)")])
        # Two turns off one row still need distinct ids, because ids are pagination cursors.
        self.assertEqual(len({t["uuid"] for t in turns}), 2)

    def test_a_tool_result_folds_into_the_call_it_answers(self):
        turns, _ = parse([
            assistant_row([{"type": "tool_use", "id": "t1", "name": "Read",
                            "input": {"file_path": "/etc/hosts"}}]),
            user_row([{"type": "tool_result", "tool_use_id": "t1",
                       "content": "127.0.0.1 localhost\nmore lines"}], uuid="u2"),
        ])
        self.assertEqual(len(turns), 1)  # the result is not a turn of its own
        self.assertEqual(turns[0]["role"], "tool")
        self.assertEqual(turns[0]["text"], "Read(/etc/hosts) → 127.0.0.1 localhost")

    def test_a_failed_tool_result_is_marked(self):
        turns, _ = parse([
            assistant_row([{"type": "tool_use", "id": "t1", "name": "Bash",
                            "input": {"command": "false"}}]),
            user_row([{"type": "tool_result", "tool_use_id": "t1", "is_error": True,
                       "content": [{"type": "text", "text": "exit 1"}]}], uuid="u2"),
        ])
        self.assertEqual(turns[0]["text"], "Bash(false) ! exit 1")

    def test_the_user_channel_envelopes_each_land_where_they_belong(self):
        cases = [
            # (row, expected (role, text) or None when the row is not a turn)
            (user_row("plain words"), ("user", "plain words")),
            (user_row("<system-reminder>context for the model</system-reminder>"), None),
            (user_row("<local-command-caveat>ignore this</local-command-caveat>"), None),
            # isMeta is how claude marks an injected envelope; a skill body arrives on this shape.
            (user_row([{"type": "text", "text": "# Skill\nrules"}], isMeta=True), None),
            (user_row("[Image: original 1440x2337]", isMeta=True), None),
            (user_row("<command-name>/compact</command-name>\n<command-args></command-args>"),
             ("user", "/compact")),
            # The tags come in either order in the wild.
            (user_row("<command-message>grill-me</command-message>\n"
                      "<command-name>/grill-me</command-name>\n<command-args>go deep</command-args>"),
             ("user", "/grill-me go deep")),
            (user_row("<local-command-stdout>Set model to Opus 5</local-command-stdout>"),
             ("note", "Set model to Opus 5")),
            (user_row("<bash-input> git status</bash-input>"), ("user", "! git status")),
            (user_row("<task-notification>\n<task-id>bz3</task-id>\n"
                      "<summary>Monitor event: read the file</summary>\n"
                      "<event>a whole pile of context</event>\n</task-notification>"),
             ("note", "Monitor event: read the file")),
            (user_row([{"type": "text", "text": "[Request interrupted by user]"}],
                      interruptedMessageId="a1"),
             ("note", "[Request interrupted by user]")),
            (user_row("This session is being continued from a previous conversation",
                      isCompactSummary=True),
             ("note", "This session is being continued from a previous conversation")),
            (user_row(""), None),
        ]
        for source, expected in cases:
            with self.subTest(content=json.dumps(source.get("message"))[:60]):
                turns, _ = parse([source])
                actual = (turns[0]["role"], turns[0]["text"]) if turns else None
                self.assertEqual(actual, expected)

    def test_system_rows_keep_only_the_ones_that_carry_meaning(self):
        turns, _ = parse([
            {"type": "system", "uuid": "s1", "subtype": "turn_duration", "durationMs": 1567397},
            {"type": "system", "uuid": "s2", "subtype": "compact_boundary",
             "content": "Conversation compacted"},
            {"type": "system", "uuid": "s3", "subtype": "away_summary",
             "content": "Goal was simplifying the UI; done and committed."},
            {"type": "system", "uuid": "s4", "subtype": "stop_hook_summary", "content": None},
        ])
        self.assertEqual([t["text"] for t in turns],
                         ["Conversation compacted", "Goal was simplifying the UI; done and committed."])
        self.assertTrue(all(t["role"] == "note" for t in turns))

    def test_an_api_error_row_is_a_note_not_the_agent_talking(self):
        turns, _ = parse([assistant_row([{"type": "text", "text": "API Error: overloaded"}],
                                        isApiErrorMessage=True)])
        self.assertEqual(turns[0]["role"], "note")

    def test_sidechain_rows_are_dropped(self):
        turns, _ = parse([
            user_row("what a subagent was told", isSidechain=True),
            assistant_row([{"type": "text", "text": "what it answered"}], isSidechain=True),
            user_row("what the operator said", uuid="u9"),
        ])
        self.assertEqual([t["text"] for t in turns], ["what the operator said"])

    def test_replayed_rows_are_not_replayed_turns(self):
        """A resumed session re-appends what it loaded: 591 of 2602 rows in one real transcript."""
        duplicated = user_row("said once", uuid="dup")
        turns, _ = parse([duplicated, duplicated, assistant_row([{"type": "text", "text": "ack"}])])
        self.assertEqual([t["text"] for t in turns], ["said once", "ack"])

    def test_a_torn_last_line_and_a_non_object_row_are_skipped_not_raised(self):
        lines = [
            json.dumps(user_row("intact")),
            "[1, 2, 3]",
            "not json at all",
            json.dumps(assistant_row([{"type": "text", "text": "also intact"}]))[:40],
        ]
        turns, _ = transcript.parse_claude(lines)
        self.assertEqual([t["text"] for t in turns], ["intact"])

    def test_long_text_is_clipped_and_flagged(self):
        turns, _ = parse([user_row("x" * (transcript.TEXT_LIMIT + 500))])
        self.assertEqual(len(turns[0]["text"]), transcript.TEXT_LIMIT)
        self.assertTrue(turns[0]["truncated"])

    def test_long_assistant_reply_is_preserved_and_multiline_tool_output_survives(self):
        long_reply = "段落总结：\n" + ("这是一段完整的输出内容，不能被 4000 字截断。" * 500)
        self.assertGreater(len(long_reply), 10000)
        turns, _ = parse([
            assistant_row([
                {"type": "text", "text": long_reply},
                {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "pytest -q"}},
            ], uuid="a1"),
            user_row([
                {"type": "tool_result", "tool_use_id": "t1", "is_error": True,
                 "content": "FAILED test_a.py::test_one\nAssertionError: expected 1 == 2\nline 3"},
            ], uuid="u2"),
        ])
        self.assertEqual(turns[0]["text"], long_reply.strip())
        self.assertFalse(turns[0]["truncated"])
        self.assertEqual(turns[1]["result"], "FAILED test_a.py::test_one")
        self.assertIn("AssertionError: expected 1 == 2", turns[1]["output"])
        self.assertIn("line 3", turns[1]["output"])

    def test_ansi_escapes_never_reach_a_turn(self):
        turns, _ = parse([user_row("<local-command-stdout>\x1b[2mCompacted\x1b[22m</local-command-stdout>")])
        self.assertEqual(turns[0]["text"], "Compacted")


class ToolCallTests(unittest.TestCase):
    """A file edit carries both sides in its own input; none of it used to survive parsing."""

    def tool_turn(self, name, args):
        turns, _ = parse([assistant_row(
            [{"type": "tool_use", "id": "t1", "name": name, "input": args}], uuid="a1")])
        self.assertEqual(len(turns), 1)
        return turns[0]

    def test_an_edit_becomes_a_diff_of_its_two_sides(self):
        turn = self.tool_turn("Edit", {
            "file_path": "/repo/relay/herdr_relay.py",
            "old_string": "def a():\n    return 1\n\n\ndef b():\n    pass\n",
            "new_string": "def a():\n    return 2\n\n\ndef b():\n    pass\n",
        })
        self.assertEqual(turn["tool"], "Edit")
        self.assertEqual(turn["target"], "/repo/relay/herdr_relay.py")
        self.assertEqual(turn["diff"].splitlines(),
                         [" def a():", "-    return 1", "+    return 2", " ", " ", " def b():"])
        self.assertEqual((turn["added"], turn["removed"]), (1, 1))
        self.assertNotIn("diff_clipped", turn)
        # The one-line summary is untouched: every other client renders that string and knows
        # nothing about these fields.
        self.assertEqual(turn["text"], "Edit(/repo/relay/herdr_relay.py)")

    def test_no_line_numbers_are_invented_for_a_fragment(self):
        """old_string is a fragment of the file, so difflib's @@ numbers count from the fragment --
        they would not match the editor the reader is about to open. A gap becomes `...`."""
        lines = [f"line {i:02d}" for i in range(40)]
        changed = list(lines)
        changed[2] = "CHANGED early"
        changed[30] = "CHANGED late"
        turn = self.tool_turn("Edit", {"file_path": "/repo/f", "old_string": "\n".join(lines),
                                       "new_string": "\n".join(changed)})
        self.assertNotIn("@@", turn["diff"])
        self.assertIn(transcript.DIFF_GAP, turn["diff"].splitlines())
        self.assertEqual((turn["added"], turn["removed"]), (2, 2))

    def test_a_removed_line_that_starts_with_dashes_survives(self):
        """It renders as `---flag=1`, which a prefix test for difflib's header would have eaten."""
        turn = self.tool_turn("Edit", {"file_path": "/repo/f",
                                       "old_string": "--flag=1\nkeep\n", "new_string": "keep\n"})
        self.assertEqual(turn["diff"].splitlines(), ["---flag=1", " keep"])
        self.assertEqual((turn["added"], turn["removed"]), (0, 1))

    def test_a_write_is_all_additions_and_only_its_head(self):
        content = "\n".join(f"line {i}" for i in range(200))
        turn = self.tool_turn("Write", {"file_path": "/repo/new.py", "content": content})
        lines = turn["diff"].splitlines()
        self.assertEqual(len(lines), transcript.DIFF_MAX_LINES)
        self.assertTrue(all(line.startswith("+") for line in lines))
        # The count is the whole file even though the body is its head, so a client can say
        # "+200, showing 40" rather than implying the file is 40 lines long.
        self.assertEqual((turn["added"], turn["removed"]), (200, 0))
        self.assertTrue(turn["diff_clipped"])

    def test_a_single_enormous_line_is_capped_by_characters_too(self):
        turn = self.tool_turn("Write", {"file_path": "/repo/bundle.js", "content": "x" * 9000})
        self.assertLessEqual(len(turn["diff"]), transcript.DIFF_MAX_CHARS)
        self.assertTrue(turn["diff_clipped"])

    def test_multiedit_shows_every_edit_separated(self):
        turn = self.tool_turn("MultiEdit", {"file_path": "/repo/f", "edits": [
            {"old_string": "one\n", "new_string": "uno\n"},
            {"old_string": "two\n", "new_string": "dos\n"},
        ]})
        self.assertEqual(turn["diff"].splitlines(),
                         ["-one", "+uno", transcript.DIFF_GAP, "-two", "+dos"])
        self.assertEqual((turn["added"], turn["removed"]), (2, 2))

    def test_a_tool_that_changes_no_file_carries_no_diff(self):
        turn = self.tool_turn("Bash", {"command": "ls -la", "description": "list"})
        self.assertEqual(turn["tool"], "Bash")
        self.assertEqual(turn["target"], "ls -la")
        self.assertNotIn("diff", turn)
        # A search leads with what it searched for, and a tool with none of the known keys falls
        # back to its own JSON rather than showing just its name.
        self.assertEqual(self.tool_turn("ToolSearch", {"query": "select:Read", "max_results": 2})
                         ["target"], "select:Read")
        self.assertEqual(self.tool_turn("Odd", {"weird": 3})["target"], '{"weird": 3}')

    def test_a_malformed_edit_input_does_not_raise(self):
        for args in ({"file_path": "/f"}, {"old_string": None, "new_string": "x"},
                     {"edits": "not a list"}, {"edits": [None, {"old_string": 1}]}, "not a dict"):
            turn = self.tool_turn("Edit", args)
            self.assertNotIn("diff", turn)

    def test_a_failed_tool_call_says_so(self):
        turns, _ = parse([
            assistant_row([{"type": "tool_use", "id": "t1", "name": "Bash",
                            "input": {"command": "false"}}], uuid="a1"),
            user_row([{"type": "tool_result", "tool_use_id": "t1", "is_error": True,
                       "content": "exit status 1"}], uuid="u2"),
        ])
        self.assertTrue(turns[0]["error"])
        self.assertIn("!", turns[0]["text"])

    def test_a_successful_tool_call_is_not_flagged(self):
        turns, _ = parse([
            assistant_row([{"type": "tool_use", "id": "t1", "name": "Bash",
                            "input": {"command": "true"}}], uuid="a1"),
            user_row([{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}], uuid="u2"),
        ])
        self.assertNotIn("error", turns[0])

    def test_claude_queue_operations_emit_pending_and_reconcile_materialized(self):
        rows = [
            user_row("first turn", uuid="u1"),
            {"type": "queue-operation", "operation": "enqueue", "timestamp": "2026-08-21T00:00:02Z",
             "content": "<task-notification><status>completed</status></task-notification>"},
            {"type": "queue-operation", "operation": "enqueue", "timestamp": "2026-08-21T00:00:03Z",
             "content": "removed prompt"},
            {"type": "queue-operation", "operation": "remove", "timestamp": "2026-08-21T00:00:04Z",
             "content": "removed prompt"},
            {"type": "queue-operation", "operation": "enqueue", "timestamp": "2026-08-21T00:00:05Z",
             "content": "already delivered"},
            {"type": "queue-operation", "operation": "enqueue", "timestamp": "2026-08-21T00:00:06Z",
             "content": "still waiting"},
            user_row("already delivered", uuid="u2"),
        ]
        turns, _ = parse(rows)
        self.assertEqual([(t["role"], t["text"], bool(t.get("queued"))) for t in turns], [
            ("user", "first turn", False),
            ("user", "already delivered", False),
            ("user", "still waiting", True),
        ])
        # Once the queued prompt is dequeued, it stops appearing as queued.
        rows.append({"type": "queue-operation", "operation": "dequeue",
                     "timestamp": "2026-08-21T00:00:07Z", "content": "still waiting"})
        turns_after, _ = parse(rows)
        self.assertEqual([(t["role"], t["text"], bool(t.get("queued"))) for t in turns_after], [
            ("user", "first turn", False),
            ("user", "already delivered", False),
        ])


class PaginationTests(unittest.TestCase):
    def turns(self, count=10, every_other_tool=True):
        rows = []
        for index in range(count):
            if every_other_tool and index % 2:
                rows.append(assistant_row(
                    [{"type": "tool_use", "id": f"t{index}", "name": "Bash",
                      "input": {"command": f"echo {index}"}}], uuid=f"a{index}"))
            else:
                rows.append(user_row(f"message {index}", uuid=f"u{index}"))
        return parse(rows)[0]

    def test_the_newest_page_comes_back_oldest_first(self):
        page, total, has_more = transcript.paginate(self.turns(10), 2, None, False)
        self.assertEqual([t["text"] for t in page], ["message 6", "message 8"])
        self.assertEqual(total, 5)
        self.assertTrue(has_more)

    def test_a_cursor_walks_backwards_without_gaps_or_repeats(self):
        turns = self.turns(20)
        seen, cursor = [], None
        while True:
            page, total, has_more = transcript.paginate(turns, 3, cursor, False)
            seen = page + seen
            if not has_more or not page:
                break
            cursor = page[0]["uuid"]
        self.assertEqual(len(seen), total)
        self.assertEqual(len({t["uuid"] for t in seen}), total)

    def test_an_unknown_cursor_degrades_to_the_newest_page(self):
        turns = self.turns(10)
        newest, _, _ = transcript.paginate(turns, 2, None, False)
        page, _, _ = transcript.paginate(turns, 2, "a-cursor-from-a-rewritten-file", False)
        self.assertEqual(page, newest)

    def test_tool_turns_neither_show_nor_consume_a_slot_by_default(self):
        turns = self.turns(10)
        without, total_without, _ = transcript.paginate(turns, 5, None, False)
        with_tools, total_with, _ = transcript.paginate(turns, 5, None, True)
        self.assertEqual(total_without, 5)
        self.assertEqual(total_with, 10)
        self.assertNotIn("tool", [t["role"] for t in without])
        self.assertIn("tool", [t["role"] for t in with_tools])

    def test_the_byte_budget_cuts_a_page_short_and_says_there_is_more(self):
        turns, _ = parse([user_row("x" * 3000, uuid=f"u{index}") for index in range(200)])
        page, total, has_more = transcript.paginate(turns, 200, None, False)
        self.assertEqual(total, 200)
        self.assertLess(len(page), 200)
        self.assertTrue(has_more)
        self.assertLessEqual(sum(len(t["text"]) for t in page), transcript.PAGE_TEXT_BUDGET)

    def test_one_oversized_turn_is_still_returned(self):
        turns, _ = parse([user_row("x" * transcript.TEXT_LIMIT)])
        with mock.patch.object(transcript, "PAGE_TEXT_BUDGET", 10):
            page, _, has_more = transcript.paginate(turns, 200, None, False)
        self.assertEqual(len(page), 1)
        self.assertFalse(has_more)


class DiffBudgetTests(unittest.TestCase):
    def edits(self, count, lines_each):
        """`count` Edit calls, each with a diff of roughly `lines_each` lines."""
        rows = []
        for index in range(count):
            old = "\n".join(f"old {index} {i}" for i in range(lines_each))
            new = "\n".join(f"new {index} {i}" for i in range(lines_each))
            rows.append(assistant_row(
                [{"type": "tool_use", "id": f"t{index}", "name": "Edit",
                  "input": {"file_path": f"/repo/f{index}", "old_string": old,
                            "new_string": new}}], uuid=f"a{index}"))
        return parse(rows)[0]

    def test_a_page_of_diffs_stays_inside_the_advertised_budget(self):
        turns = self.edits(120, transcript.DIFF_MAX_LINES)
        page, total, has_more = transcript.paginate(turns, 120, None, True)
        self.assertEqual(total, 120)
        payload = sum(len(t["text"]) + len(t.get("diff") or "") for t in page)
        self.assertLessEqual(payload, transcript.PAGE_TEXT_BUDGET)
        # Cut by the budget, not by the limit -- and the rest is still reachable.
        self.assertLess(len(page), 120)
        self.assertTrue(has_more)

    def test_the_newest_turn_is_served_even_if_it_alone_blows_the_budget(self):
        turns = self.edits(1, transcript.DIFF_MAX_LINES)
        turns[0]["text"] = "x" * (transcript.PAGE_TEXT_BUDGET * 2)
        page, _, _ = transcript.paginate(turns, 10, None, True)
        self.assertEqual(len(page), 1)

    def test_diffs_cost_nothing_when_tools_are_filtered_out(self):
        turns = self.edits(120, transcript.DIFF_MAX_LINES)
        page, total, has_more = transcript.paginate(turns, 120, None, False)
        self.assertEqual((page, total, has_more), ([], 0, False))


class LocateTests(unittest.TestCase):
    def test_a_uuid_is_required_before_any_path_is_built(self):
        rejected = [
            "../../../etc/passwd",
            "1b3d9f8a-2c4e-4a6b-8d0f-112233445566/../../secret",
            "1b3d9f8a2c4e4a6b8d0f112233445566",
            "zzzzzzzz-2c4e-4a6b-8d0f-112233445566",
            "1b3d9f8a-2c4e-4a6b-8d0f-11223344556",
            "",
        ]
        for value in rejected:
            with self.subTest(value=value):
                self.assertIsNone(transcript.UUID_RE.match(value))
                body = transcript.history({"kind": "id", "value": value}, agent="claude")
                self.assertEqual(body["unavailable"], "no-session")
        self.assertTrue(transcript.UUID_RE.match(SESSION))

    def test_roots_are_searched_in_order(self):
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            write_transcript(second, [user_row("in the second root")])
            self.assertIsNone(transcript.locate_claude(SESSION, roots=[first]))
            found = transcript.locate_claude(SESSION, roots=[first, second])
            self.assertTrue(found.startswith(second))

    def test_a_path_style_session_ref_is_refused_until_a_harness_needs_it(self):
        body = transcript.history({"kind": "path", "value": "/home/x/.pi/session.jsonl"},
                                  agent="claude")
        self.assertEqual(body["unavailable"], "no-session")

    def test_a_harness_with_no_reader_says_unsupported_not_no_session(self):
        body = transcript.history({"kind": "id", "value": SESSION, "agent": "aider"})
        self.assertEqual(body["unavailable"], "unsupported")
        self.assertEqual(body["agent"], "aider")


class ReadAndCacheTests(unittest.TestCase):
    def setUp(self):
        transcript.cache_clear()
        self.addCleanup(transcript.cache_clear)

    def test_a_second_call_reuses_the_parse(self):
        with tempfile.TemporaryDirectory() as root:
            write_transcript(root, [user_row("cached?")])
            with mock.patch.object(transcript, "LOCAL_ROOTS", [root]), \
                 mock.patch.object(transcript, "read_local", wraps=transcript.read_local) as reader:
                first = transcript.history({"kind": "id", "value": SESSION}, agent="claude")
                second = transcript.history({"kind": "id", "value": SESSION}, agent="claude")
            self.assertEqual(reader.call_count, 1)
            self.assertEqual(first["messages"], second["messages"])

    def test_a_grown_file_is_reparsed(self):
        with tempfile.TemporaryDirectory() as root:
            path = write_transcript(root, [user_row("first")])
            with mock.patch.object(transcript, "LOCAL_ROOTS", [root]):
                before = transcript.history({"kind": "id", "value": SESSION}, agent="claude")
                with open(path, "a", encoding="utf-8") as handle:
                    handle.write(json.dumps(user_row("second", uuid="u2")) + "\n")
                after = transcript.history({"kind": "id", "value": SESSION}, agent="claude")
        self.assertEqual([m["text"] for m in before["messages"]], ["first"])
        self.assertEqual([m["text"] for m in after["messages"]], ["first", "second"])

    def test_the_cache_holds_a_bounded_number_of_sessions(self):
        for index in range(transcript.CACHE_SIZE + 2):
            transcript.cache_put((None, f"/p{index}"), (index,), ([], "", False))
        self.assertEqual(len(transcript._cache), transcript.CACHE_SIZE)
        self.assertEqual(transcript.cache_peek_size((None, "/p0")), 0)  # evicted

    def test_only_the_tail_of_an_oversized_file_is_read(self):
        with tempfile.TemporaryDirectory() as root:
            rows = [user_row(f"message {index}", uuid=f"u{index}") for index in range(50)]
            path = write_transcript(root, rows)
            size = os.path.getsize(path)
            with mock.patch.object(transcript, "MAX_BYTES", size // 2), \
                 mock.patch.object(transcript, "TAIL_BYTES", size // 4):
                lines, file_truncated = transcript.read_local(str(path))
        self.assertTrue(file_truncated)
        turns, _ = transcript.parse_claude(lines)
        self.assertLess(len(turns), 50)
        self.assertEqual(turns[-1]["text"], "message 49")
        # The tail starts mid-line; that fragment must not reach the parser as a torn row.
        self.assertTrue(all(t["text"].startswith("message ") for t in turns))

    def test_incremental_append_reuses_state_without_full_reread_or_snapshot_mutation(self):
        with tempfile.TemporaryDirectory() as root:
            path = write_transcript(root, [
                user_row("start", uuid="u1"),
                assistant_row([{"type": "tool_use", "id": "t1", "name": "Bash",
                                "input": {"command": "echo hi"}}], uuid="a1"),
            ])
            with mock.patch.object(transcript, "LOCAL_ROOTS", [root]), \
                 mock.patch.object(transcript, "read_local", wraps=transcript.read_local) as reader:
                first = transcript.history({"kind": "id", "value": SESSION}, agent="claude", include_tools=True)
                self.assertEqual(reader.call_count, 1)
                self.assertEqual(first["messages"][1]["text"], "Bash(echo hi)")

                # Exact hit does no disk read.
                exact = transcript.history({"kind": "id", "value": SESSION}, agent="claude", include_tools=True)
                self.assertEqual(reader.call_count, 1)
                self.assertEqual(exact["messages"], first["messages"])

                # Appending a tool_result and assistant reply parses only the tail without re-calling read_local.
                with open(path, "a", encoding="utf-8") as handle:
                    handle.write(json.dumps(user_row([
                        {"type": "tool_result", "tool_use_id": "t1", "content": "hi\nsecond line"},
                    ], uuid="u2")) + "\n")
                    handle.write(json.dumps(assistant_row([{"type": "text", "text": "all set"}], uuid="a2")) + "\n")
                second = transcript.history({"kind": "id", "value": SESSION}, agent="claude", include_tools=True)
                self.assertEqual(reader.call_count, 1)

            # Prior snapshot must not have been mutated in place when tool_result folded.
            self.assertEqual(first["messages"][1]["text"], "Bash(echo hi)")
            self.assertEqual(second["messages"][1]["text"], "Bash(echo hi) → hi")
            self.assertEqual([m["role"] for m in second["messages"]], ["user", "tool", "assistant"])
            self.assertEqual(second["messages"][2]["text"], "all set")

    def test_incremental_handles_no_trailing_newline_and_torn_line_completion(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / "-proj"
            directory.mkdir()
            path = directory / f"{SESSION}.jsonl"
            line1 = json.dumps(user_row("one", uuid="u1"))
            line2 = json.dumps(user_row("two", uuid="u2"))
            # Initial file has a complete JSON row with no trailing newline.
            path.write_text(line1, encoding="utf-8")
            with mock.patch.object(transcript, "LOCAL_ROOTS", [root]), \
                 mock.patch.object(transcript, "read_local", wraps=transcript.read_local) as reader:
                first = transcript.history({"kind": "id", "value": SESSION}, agent="claude")
                self.assertEqual([m["text"] for m in first["messages"]], ["one"])
                self.assertEqual(reader.call_count, 1)

                # Complete line 1 with newline, plus a torn prefix of line 2.
                with open(path, "a", encoding="utf-8") as handle:
                    handle.write("\n" + line2[:20])
                mid = transcript.history({"kind": "id", "value": SESSION}, agent="claude")
                self.assertEqual([m["text"] for m in mid["messages"]], ["one"])
                self.assertEqual(reader.call_count, 1)

                # Finish line 2 without trailing newline yet; it should still parse once.
                with open(path, "a", encoding="utf-8") as handle:
                    handle.write(line2[20:])
                almost = transcript.history({"kind": "id", "value": SESSION}, agent="claude")
                self.assertEqual([m["text"] for m in almost["messages"]], ["one", "two"])
                self.assertEqual(reader.call_count, 1)

                # Finally append the newline + third row; line 2 must not duplicate.
                with open(path, "a", encoding="utf-8") as handle:
                    handle.write("\n" + json.dumps(user_row("three", uuid="u3")) + "\n")
                final = transcript.history({"kind": "id", "value": SESSION}, agent="claude")
                self.assertEqual([m["text"] for m in final["messages"]], ["one", "two", "three"])
                self.assertEqual(reader.call_count, 1)

    def test_incremental_falls_back_on_truncate_and_inode_replacement(self):
        with tempfile.TemporaryDirectory() as root:
            path = write_transcript(root, [
                user_row("very long original message " + ("x" * 100), uuid="u1"),
                user_row("second original message", uuid="u2"),
            ])
            with mock.patch.object(transcript, "LOCAL_ROOTS", [root]), \
                 mock.patch.object(transcript, "read_local", wraps=transcript.read_local) as reader:
                first = transcript.history({"kind": "id", "value": SESSION}, agent="claude")
                self.assertEqual(len(first["messages"]), 2)
                self.assertEqual(reader.call_count, 1)

                # Truncate & rewrite smaller in place -> falls back to full read_local.
                path.write_text(json.dumps(user_row("rewritten", uuid="u9")) + "\n", encoding="utf-8")
                after_trunc = transcript.history({"kind": "id", "value": SESSION}, agent="claude")
                self.assertEqual([m["text"] for m in after_trunc["messages"]], ["rewritten"])
                self.assertEqual(reader.call_count, 2)

                # Atomic replace with a new inode (even if larger) -> falls back to full read_local.
                replacement = path.with_suffix(".tmp")
                replacement.write_text(
                    json.dumps(user_row("replaced atomic payload " + ("y" * 200), uuid="u10")) + "\n",
                    encoding="utf-8",
                )
                os.replace(replacement, path)
                after_replace = transcript.history({"kind": "id", "value": SESSION}, agent="claude")
                self.assertEqual([m["uuid"] for m in after_replace["messages"]], ["u10"])
                self.assertEqual(reader.call_count, 3)

    def test_incremental_claude_queued_turns_reconcile_across_appends(self):
        with tempfile.TemporaryDirectory() as root:
            path = write_transcript(root, [
                user_row("first", uuid="u1"),
                {"type": "queue-operation", "operation": "enqueue",
                 "timestamp": "2026-08-21T00:00:02Z", "content": "queued follow-up"},
                {"type": "queue-operation", "operation": "enqueue",
                 "timestamp": "2026-08-21T00:00:03Z", "content": "second queued"},
            ])
            with mock.patch.object(transcript, "LOCAL_ROOTS", [root]), \
                 mock.patch.object(transcript, "read_local", wraps=transcript.read_local) as reader:
                before = transcript.history({"kind": "id", "value": SESSION}, agent="claude")
                self.assertEqual([(m["text"], bool(m.get("queued"))) for m in before["messages"]], [
                    ("first", False),
                    ("queued follow-up", True),
                    ("second queued", True),
                ])

                # Materialize first queued prompt and dequeue second in an incremental append.
                with open(path, "a", encoding="utf-8") as handle:
                    handle.write(json.dumps(user_row("queued follow-up", uuid="u2")) + "\n")
                    handle.write(json.dumps({"type": "queue-operation", "operation": "dequeue",
                                             "timestamp": "2026-08-21T00:00:05Z"}) + "\n")
                after = transcript.history({"kind": "id", "value": SESSION}, agent="claude")
                self.assertEqual(reader.call_count, 1)
                self.assertEqual([(m["text"], bool(m.get("queued"))) for m in after["messages"]], [
                    ("first", False),
                    ("queued follow-up", False),
                ])


class DegradationTests(unittest.TestCase):
    def test_the_switch_turns_it_off(self):
        disabled = load_transcript({"HERDR_TRANSCRIPT": "0"})
        self.assertFalse(disabled.ENABLED)
        self.assertEqual(disabled.history({"kind": "id", "value": SESSION})["unavailable"],
                         "disabled")

    def test_a_pane_with_no_session_ref(self):
        self.assertEqual(transcript.history(None)["unavailable"], "no-session")
        self.assertEqual(transcript.history({})["unavailable"], "no-session")

    def test_a_session_whose_file_is_not_there_yet(self):
        with tempfile.TemporaryDirectory() as root:
            with mock.patch.object(transcript, "LOCAL_ROOTS", [root]):
                body = transcript.history({"kind": "id", "value": SESSION}, agent="claude")
        self.assertEqual(body["unavailable"], "no-log")

    def test_a_read_failure_reports_error_without_leaking_the_exception(self):
        logger = mock.Mock()
        with tempfile.TemporaryDirectory() as root:
            write_transcript(root, [user_row("unreadable")])
            with mock.patch.object(transcript, "LOCAL_ROOTS", [root]), \
                 mock.patch.object(transcript, "read_local",
                                   side_effect=OSError("/secret/path is not readable")):
                body = transcript.history({"kind": "id", "value": SESSION}, agent="claude", log=logger)
        self.assertEqual(body["unavailable"], "error")
        self.assertEqual(body["messages"], [])
        self.assertNotIn("secret", json.dumps(body))
        logger.exception.assert_called_once()

    def test_a_nonsense_limit_falls_back_instead_of_raising(self):
        with tempfile.TemporaryDirectory() as root:
            write_transcript(root, [user_row("still answered")])
            with mock.patch.object(transcript, "LOCAL_ROOTS", [root]):
                transcript.cache_clear()
                for limit in ("lots", None, 0, -5, 10 ** 9, {"n": 3}):
                    with self.subTest(limit=limit):
                        body = transcript.history({"kind": "id", "value": SESSION},
                                                  agent="claude", limit=limit)
                        self.assertEqual([m["text"] for m in body["messages"]], ["still answered"])

    def test_a_bad_byte_limit_in_the_environment_does_not_stop_the_relay(self):
        module = load_transcript({"HERDR_TRANSCRIPT_MAX_BYTES": "not a number"})
        self.assertEqual(module.MAX_BYTES, 64 * 1024 * 1024)


class RemoteTests(unittest.TestCase):
    def setUp(self):
        transcript.cache_clear()
        self.addCleanup(transcript.cache_clear)

    def rows_blob(self, rows, size=None):
        body = "".join(json.dumps(item) + "\n" for item in rows).encode()
        return f"SIZE {size if size is not None else len(body)}\n".encode() + body

    def test_a_size_frame_and_a_tail_become_turns(self):
        calls = []

        def runner(remote, script, ssh_args=()):
            calls.append((remote, script, ssh_args))
            return 0, self.rows_blob([user_row("from the far side")])

        body = transcript.history({"kind": "id", "value": SESSION}, remote="build-box",
                                 agent="claude", ssh_args=("-o", "BatchMode=yes"),
                                 remote_runner=runner)
        self.assertEqual([m["text"] for m in body["messages"]], ["from the far side"])
        self.assertFalse(body["file_truncated"])
        self.assertEqual(len(calls), 1)
        remote, script, ssh_args = calls[0]
        self.assertEqual(remote, "build-box")
        self.assertEqual(ssh_args, ("-o", "BatchMode=yes"))
        # The only interpolated value is a validated uuid, and the far side needs nothing but sh.
        self.assertIn(f"{SESSION}.jsonl", script)
        self.assertNotIn(";rm", script)
        for word in ("ls", "wc", "tail", "head"):
            self.assertIn(word, script)

    def test_nofile_is_no_log(self):
        body = transcript.history({"kind": "id", "value": SESSION}, remote="build-box",
                                 agent="claude", remote_runner=lambda *a, **k: (0, b"NOFILE\n"))
        self.assertEqual(body["unavailable"], "no-log")

    def test_short_bytes_against_the_reported_size_means_truncated(self):
        rows = [user_row(f"message {index}", uuid=f"u{index}") for index in range(5)]
        blob = self.rows_blob(rows, size=10 ** 7)
        body = transcript.history({"kind": "id", "value": SESSION}, remote="build-box",
                                 agent="claude", remote_runner=lambda *a, **k: (0, blob))
        self.assertTrue(body["file_truncated"])
        # The first line of a tail is a fragment and is dropped, so message 0 is gone.
        self.assertEqual([m["text"] for m in body["messages"]],
                         ["message 1", "message 2", "message 3", "message 4"])

    def test_an_unchanged_size_answers_cached_and_moves_no_bytes(self):
        blob = self.rows_blob([user_row("only fetched once")])
        scripts = []

        def runner(remote, script, ssh_args=()):
            scripts.append(script)
            if "CACHED" in script and len(scripts) > 1:
                return 0, b"CACHED\n"
            return 0, blob

        first = transcript.history({"kind": "id", "value": SESSION}, remote="build-box",
                                  agent="claude", remote_runner=runner)
        second = transcript.history({"kind": "id", "value": SESSION}, remote="build-box",
                                   agent="claude", remote_runner=runner)
        self.assertEqual(first["messages"], second["messages"])
        self.assertNotIn("CACHED", scripts[0])  # nothing cached yet, no shortcut offered
        self.assertIn("CACHED", scripts[1])     # second probe offers the size it already has

    def test_cached_after_an_eviction_refetches_instead_of_returning_nothing(self):
        blob = self.rows_blob([user_row("still here")])
        replies = [(0, blob), (0, b"CACHED\n"), (0, blob)]

        def runner(remote, script, ssh_args=()):
            return replies.pop(0)

        transcript.history({"kind": "id", "value": SESSION}, remote="box", agent="claude",
                           remote_runner=runner)
        transcript.cache_clear()  # evicted between the probe and the read
        body = transcript.history({"kind": "id", "value": SESSION}, remote="box", agent="claude",
                                  remote_runner=runner)
        self.assertEqual([m["text"] for m in body["messages"]], ["still here"])
        self.assertEqual(replies, [])

    def test_a_failed_ssh_is_an_error_not_an_empty_history(self):
        body = transcript.history({"kind": "id", "value": SESSION}, remote="box", agent="claude",
                                  remote_runner=lambda *a, **k: (255, b""))
        self.assertEqual(body["unavailable"], "error")

    def test_an_unexpected_frame_is_an_error(self):
        body = transcript.history({"kind": "id", "value": SESSION}, remote="box", agent="claude",
                                  remote_runner=lambda *a, **k: (0, b"bash: ls: command not found\n"))
        self.assertEqual(body["unavailable"], "error")

    def test_a_root_that_would_not_survive_a_shell_is_dropped(self):
        with self.assertRaises(ValueError):
            transcript.remote_probe_script(SESSION, ["$HOME/x; rm -rf /"], 0, 4096)
        script = transcript.remote_probe_script(SESSION, ["$HOME/.claude/projects"], 0, 4096)
        self.assertIn("$HOME/.claude/projects", script)


def pi_message(role, content, mid="m1", **extra):
    return {"type": "message", "id": mid, "timestamp": "2026-08-21T00:00:00.000Z",
            "message": {"role": role, "content": content}, **extra}


class PiTests(unittest.TestCase):
    """pi hands over an absolute path (kind 'path'), and its blocks are toolCall/toolResult."""

    def parse_pi(self, rows):
        return transcript.parse_pi(json.dumps(r) for r in rows)

    def test_user_and_assistant_text_become_turns(self):
        turns, _ = self.parse_pi([
            pi_message("user", [{"type": "text", "text": "do the thing"}], mid="m1"),
            pi_message("assistant", [{"type": "text", "text": "done"}], mid="m2"),
        ])
        self.assertEqual([(t["role"], t["text"]) for t in turns],
                         [("user", "do the thing"), ("assistant", "done")])

    def test_thinking_blocks_are_dropped(self):
        turns, _ = self.parse_pi([
            pi_message("assistant", [
                {"type": "thinking", "thinking": "secret plan"},
                {"type": "text", "text": "visible"},
            ]),
        ])
        self.assertEqual([t["text"] for t in turns], ["visible"])

    def test_toolcall_arguments_are_a_json_string(self):
        turns, _ = self.parse_pi([
            pi_message("assistant", [
                {"type": "toolCall", "id": "tc1", "name": "bash",
                 "arguments": json.dumps({"command": "ls -la"})},
            ]),
        ])
        tool = turns[0]
        self.assertEqual(tool["role"], "tool")
        self.assertEqual(tool["tool"], "bash")
        self.assertIn("ls -la", tool["text"])

    def test_toolresult_folds_onto_its_call(self):
        turns, _ = self.parse_pi([
            pi_message("assistant", [
                {"type": "toolCall", "id": "tc1", "name": "bash",
                 "arguments": json.dumps({"command": "echo hi"})},
            ], mid="m1"),
            pi_message("toolResult", [{"type": "text", "text": "hi"}], mid="m2", toolCallId="tc1"),
        ])
        self.assertEqual(len(turns), 1)
        self.assertIn("\u2192 hi", turns[0]["text"])

    def test_failed_tool_result_keeps_its_error_and_reason(self):
        failed = pi_message("toolResult", [{"type": "text", "text": "Access denied"}], mid="m2")
        failed["message"].update(toolCallId="tc1", isError=True)
        turns, _ = self.parse_pi([
            pi_message("assistant", [
                {"type": "toolCall", "id": "tc1", "name": "read",
                 "arguments": {"path": "/tmp/test"}},
            ]),
            failed,
        ])
        self.assertTrue(turns[0]["error"])
        self.assertEqual(turns[0]["result"], "Access denied")

    def test_duplicate_ids_are_deduped(self):
        turns, _ = self.parse_pi([
            pi_message("user", [{"type": "text", "text": "once"}], mid="dup"),
            pi_message("user", [{"type": "text", "text": "once"}], mid="dup"),
        ])
        self.assertEqual(len(turns), 1)

    def test_history_reads_a_pi_path_inside_a_root(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "sess.jsonl"
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(pi_message("user", [{"type": "text", "text": "hello"}])) + "\n")
            mod = load_transcript({"HERDR_PI_ROOTS": root})
            body = mod.history({"agent": "pi", "kind": "path", "value": str(path)}, agent="pi")
            self.assertIsNone(body["unavailable"])
            self.assertEqual(body["messages"][0]["text"], "hello")
            self.assertEqual(body["agent"], "pi")

    def test_history_refuses_a_path_outside_every_root(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as elsewhere:
            path = Path(elsewhere) / "sess.jsonl"
            path.write_text(json.dumps(pi_message("user", [{"type": "text", "text": "x"}])) + "\n")
            mod = load_transcript({"HERDR_PI_ROOTS": root})
            body = mod.history({"agent": "pi", "kind": "path", "value": str(path)}, agent="pi")
            self.assertEqual(body["unavailable"], "no-log")

    def test_pi_with_an_id_kind_is_no_session(self):
        body = transcript.history({"agent": "pi", "kind": "id", "value": SESSION}, agent="pi")
        self.assertEqual(body["unavailable"], "no-session")

    def test_claude_with_a_path_kind_is_no_session(self):
        body = transcript.history({"agent": "claude", "kind": "path", "value": "/tmp/x.jsonl"},
                                  agent="claude")
        self.assertEqual(body["unavailable"], "no-session")

    def test_omp_lowercase_write_produces_addition_diff(self):
        turns, _ = self.parse_pi([
            pi_message("assistant", [
                {"type": "toolCall", "id": "tc1", "name": "write",
                 "arguments": {"path": "src/new.py", "content": "x = 1\ny = 2\n"}},
            ], mid="m1"),
        ])
        tool = turns[0]
        self.assertEqual(tool["target"], "src/new.py")
        self.assertEqual(tool["diff"].splitlines(), ["+x = 1", "+y = 2"])
        self.assertEqual((tool["added"], tool["removed"]), (2, 0))

    def test_omp_edit_patch_extracts_clean_targets_and_fallback_diff(self):
        patch = "\n".join([
            "*** Begin Patch",
            "[relay/a.py#deadbeef]",
            "DEL 10#ab",
            "old_a = 1",
            "PUT 10#ab",
            "new_a = 2",
            "[relay/b.py#1234abcd]",
            "PUT 1#00",
            "added_b = 3",
            "*** End Patch",
        ])
        turns, _ = self.parse_pi([
            pi_message("assistant", [
                {"type": "toolCall", "id": "tc1", "name": "edit",
                 "arguments": {"patch": patch}},
            ], mid="m1"),
        ])
        tool = turns[0]
        self.assertEqual(tool["target"], "relay/a.py, relay/b.py")
        self.assertNotIn("Begin Patch", tool["text"])
        self.assertEqual(tool["diff"].splitlines(), [
            "=== relay/a.py",
            "-old_a = 1",
            "+new_a = 2",
            "=== relay/b.py",
            "+added_b = 3",
        ])
        # `=== <path>` headers must never inflate added/removed counts.
        self.assertEqual((tool["added"], tool["removed"]), (2, 1))

    def test_omp_edit_patch_real_range_anchors_do_not_double_prefix(self):
        patch = "\n".join([
            "*** Begin Patch",
            "[src/PrestoConfig.java#5D9A]",
            "PUT 39.=43:",
            "+        return new SimpleDriverDataSource(driver);",
            "[src/app.yml#655F]",
            "PUT >18:",
            "+      show-components: always",
            "*** End Patch",
        ])
        turns, _ = self.parse_pi([
            pi_message("assistant", [
                {"type": "toolCall", "id": "tc1", "name": "edit",
                 "arguments": {"input": patch}},
            ], mid="m1"),
        ])
        tool = turns[0]
        self.assertEqual(tool["target"], "src/PrestoConfig.java, src/app.yml")
        self.assertEqual(tool["diff"].splitlines(), [
            "=== src/PrestoConfig.java",
            "+        return new SimpleDriverDataSource(driver);",
            "=== src/app.yml",
            "+      show-components: always",
        ])
        self.assertEqual((tool["added"], tool["removed"]), (2, 0))

    def test_omp_toolresult_details_override_fallback_diff(self):
        # 1. oldText / newText details
        call_patch = "*** Begin Patch\n[src/app.py#ab12]\nPUT 1#00\nweak\n*** End Patch"
        res_old_new = pi_message("toolResult", [{"type": "text", "text": "Updated src/app.py"}], mid="r1")
        res_old_new["message"].update(toolCallId="tc1", details={
            "oldText": "alpha = 1\nbeta = 2\n",
            "newText": "alpha = 1\nbeta = 3\n",
        })
        # 2. numbered diff with blank gap line
        res_numbered = pi_message("toolResult", [{"type": "text", "text": "Updated src/lib.py"}], mid="r2")
        res_numbered["message"].update(toolCallId="tc2", details={
            "diff": " 38|keep_one\n-39|old_one\n+39|new_one\n\n 80|keep_two\n-81|old_two\n+81|new_two\n",
        })
        # 3. multi-file perFileResults mixing diff and oldText/newText
        res_multi = pi_message("toolResult", [{"type": "text", "text": "Updated 2 files"}], mid="r3")
        res_multi["message"].update(toolCallId="tc3", details={
            "perFileResults": [
                {"path": "a.py", "oldText": "x = 1\n", "newText": "x = 2\n"},
                {"path": "b.py", "diff": " 1|top\n-2|drop\n+2|add1\n+3|add2"},
            ],
        })
        turns, _ = self.parse_pi([
            pi_message("assistant", [
                {"type": "toolCall", "id": "tc1", "name": "edit", "arguments": {"patch": call_patch}},
                {"type": "toolCall", "id": "tc2", "name": "edit", "arguments": {"path": "src/lib.py"}},
                {"type": "toolCall", "id": "tc3", "name": "edit", "arguments": {"patch": call_patch}},
            ], mid="m1"),
            res_old_new,
            res_numbered,
            res_multi,
        ])
        self.assertEqual(turns[0]["diff"].splitlines(), [" alpha = 1", "-beta = 2", "+beta = 3"])
        self.assertEqual((turns[0]["added"], turns[0]["removed"]), (1, 1))
        self.assertEqual(turns[1]["diff"].splitlines(), [
            " keep_one", "-old_one", "+new_one", transcript.DIFF_GAP, " keep_two", "-old_two", "+new_two",
        ])
        self.assertEqual((turns[1]["added"], turns[1]["removed"]), (2, 2))
        self.assertEqual(turns[2]["diff"].splitlines(), [
            "=== a.py", "-x = 1", "+x = 2", "=== b.py", " top", "-drop", "+add1", "+add2",
        ])
        self.assertEqual((turns[2]["added"], turns[2]["removed"]), (3, 2))


KIMI_SESSION = f"session_{SESSION}"
KIMI_TIME = 1791219687380  # epoch ms, the shape every kimi row is stamped with


def kimi_appended(role, content, source="input", calls=(), tool_call_id=None, time=KIMI_TIME):
    """One `agent.message.appended` row, the only kimi channel that carries finished messages."""
    message = {"role": role, "content": content}
    if calls:
        message["toolCalls"] = calls
    if tool_call_id:
        message["toolCallId"] = tool_call_id
    return {"type": "agent.message.appended", "time": time,
            "message": {"message": message, "meta": {"source": source}}}


def write_kimi_wire(root, rows, session=KIMI_SESSION, workspace="wd_project_ab12cd34ef56"):
    directory = Path(root) / workspace / session / "agents" / "main"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "wire.jsonl"
    with open(path, "w", encoding="utf-8") as handle:
        for item in rows:
            handle.write(json.dumps(item) + "\n")
    return path


class KimiTests(unittest.TestCase):
    """kimi hands over a `session_<uuid>` leaf (kind 'id'); wire.jsonl is an event stream whose
    finished messages all arrive on `agent.message.appended`."""

    def parse_kimi(self, rows):
        return transcript.parse_kimi(json.dumps(r) for r in rows)

    def test_user_and_assistant_text_become_turns(self):
        turns, _ = self.parse_kimi([
            kimi_appended("user", [{"type": "text", "text": "do the thing"}]),
            kimi_appended("assistant", [{"type": "text", "text": "done"}], source="llm"),
        ])
        self.assertEqual([(t["role"], t["text"]) for t in turns],
                         [("user", "do the thing"), ("assistant", "done")])
        # Epoch milliseconds become the ISO string every client already renders.
        self.assertEqual(turns[0]["ts"], "2026-10-05T17:01:27.380Z")

    def test_thinking_blocks_are_dropped(self):
        turns, _ = self.parse_kimi([
            kimi_appended("assistant", [
                {"type": "think", "think": "secret plan"},
                {"type": "text", "text": "visible"},
            ], source="llm"),
        ])
        self.assertEqual([t["text"] for t in turns], ["visible"])

    def test_notify_is_a_note_not_the_person_talking(self):
        turns, _ = self.parse_kimi([
            kimi_appended("user", [{"type": "text", "text": "background task finished"}],
                          source="notify"),
        ])
        self.assertEqual(turns[0]["role"], "note")

    def test_tool_calls_come_from_a_json_string_and_carry_a_diff(self):
        turns, _ = self.parse_kimi([
            kimi_appended("assistant", [], source="llm", calls=[
                {"type": "function", "id": "call_1", "name": "Edit", "arguments": json.dumps({
                    "file_path": "/repo/f",
                    "old_string": "one\n", "new_string": "uno\n"})},
            ]),
        ])
        tool = turns[0]
        self.assertEqual((tool["role"], tool["tool"], tool["target"]),
                         ("tool", "Edit", "/repo/f"))
        self.assertEqual(tool["diff"].splitlines(), ["-one", "+uno"])

    def test_a_tool_result_folds_onto_its_call_by_toolcallid(self):
        turns, _ = self.parse_kimi([
            kimi_appended("assistant", [], source="llm", calls=[
                {"type": "function", "id": "call_1", "name": "Bash",
                 "arguments": json.dumps({"command": "echo hi"})},
            ]),
            kimi_appended("tool", [
                {"type": "text", "text": "<image path=\"/tmp/a.png\">"},
                {"type": "image_url", "imageUrl": {"url": "data:image/png;base64,AAAA"}},
                {"type": "text", "text": "</image>"},
            ], source="tool", tool_call_id="call_1"),
        ])
        self.assertEqual(len(turns), 1)
        self.assertIn("\u2192 <image path=\"/tmp/a.png\">", turns[0]["text"])
        # The base64 image never reaches a turn, whichever block carried it.
        self.assertNotIn("base64", turns[0]["text"])

    def test_the_other_two_channels_are_not_read_so_nothing_is_counted_twice(self):
        """The typed prompt also arrives on `context.append_message`, and the machinery's
        injections arrive there too; the loop events are the streaming trace."""
        rows = [
            {"type": "context.append_message", "agentId": "main", "time": KIMI_TIME,
             "message": {"role": "user", "content": [{"type": "text", "text": "do the thing"}],
                         "origin": {"kind": "user"}}},
            {"type": "context.append_message", "agentId": "main", "time": KIMI_TIME,
             "message": {"role": "user", "content": [{"type": "text", "text": "<system-reminder>"}],
                         "origin": {"kind": "injection"}}},
            {"type": "context.append_loop_event", "agentId": "main", "time": KIMI_TIME,
             "event": {"type": "content.part", "text": "streamed"}},
            kimi_appended("user", [{"type": "text", "text": "do the thing"}]),
        ]
        turns, _ = self.parse_kimi(rows)
        self.assertEqual([(t["role"], t["text"]) for t in turns], [("user", "do the thing")])

    def test_turn_ids_are_unique_without_a_row_uuid(self):
        """kimi rows carry no message id, so ids fall back to turn-N -- pagination cursors still
        need every one of them distinct."""
        turns, _ = self.parse_kimi([
            kimi_appended("user", [{"type": "text", "text": "ask"}]),
            kimi_appended("assistant", [{"type": "text", "text": "answer"}], source="llm"),
            kimi_appended("assistant", [{"type": "text", "text": "and more"}], source="llm"),
        ])
        self.assertEqual(len({t["uuid"] for t in turns}), 3)

    def test_a_torn_last_line_is_skipped_not_raised(self):
        lines = [json.dumps(kimi_appended("user", [{"type": "text", "text": "intact"}])),
                 json.dumps(kimi_appended("user", [{"type": "text", "text": "torn"}]))[:40]]
        turns, _ = transcript.parse_kimi(lines)
        self.assertEqual([t["text"] for t in turns], ["intact"])

    def test_a_kimi_id_needs_its_prefix_and_a_uuid(self):
        rejected = [SESSION, "../" + KIMI_SESSION, KIMI_SESSION.upper() + "/x",
                    "session_" + SESSION[:-2], ""]
        for value in rejected:
            with self.subTest(value=value):
                self.assertIsNone(transcript.SESSION_ID_RE.match(value))
                body = transcript.history({"agent": "kimi", "kind": "id", "value": value},
                                          agent="kimi")
                self.assertEqual(body["unavailable"], "no-session")
        # And the prefix is kimi's, not a general relaxation: claude still wants a bare uuid.
        body = transcript.history({"agent": "claude", "kind": "id", "value": KIMI_SESSION},
                                  agent="claude")
        self.assertEqual(body["unavailable"], "no-session")

    def test_history_reads_the_wire_under_a_kimi_root(self):
        with tempfile.TemporaryDirectory() as root:
            write_kimi_wire(root, [kimi_appended("user", [{"type": "text", "text": "hello"}])])
            mod = load_transcript({"HERDR_KIMI_ROOTS": root})
            body = mod.history({"agent": "kimi", "kind": "id", "value": KIMI_SESSION}, agent="kimi")
        self.assertIsNone(body["unavailable"])
        self.assertEqual(body["messages"][0]["text"], "hello")
        self.assertEqual(body["agent"], "kimi")

    def test_a_session_directory_that_is_not_there_yet_is_no_log(self):
        with tempfile.TemporaryDirectory() as root:
            mod = load_transcript({"HERDR_KIMI_ROOTS": root})
            body = mod.history({"agent": "kimi", "kind": "id", "value": KIMI_SESSION}, agent="kimi")
        self.assertEqual(body["unavailable"], "no-log")


def write_agy_transcript(root, session_id, rows, filename="transcript_full.jsonl"):
    path = os.path.join(root, session_id.lower(), ".system_generated", "logs", filename)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row) + "\n")
    return path


class AgyTests(unittest.TestCase):
    PARENT_ID = "11111111-1111-4111-8111-111111111111"
    CHILD_ID = "22222222-2222-4222-8222-222222222222"

    def test_user_prompt_strips_envelopes_and_assistant_drops_thinking(self):
        rows = [
            {
                "step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT",
                "status": "DONE", "created_at": "2026-11-30T07:47:23Z",
                "content": "<USER_REQUEST>\nFix the chat bubbles\n</USER_REQUEST>\n"
                           "<ADDITIONAL_METADATA>\nlocal time\n</ADDITIONAL_METADATA>\n"
                           "<USER_SETTINGS_CHANGE>\nmodel\n</USER_SETTINGS_CHANGE>",
            },
            {
                "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                "status": "DONE", "created_at": "2026-11-30T07:47:24Z",
                "thinking": "private chain of thought",
                "content": "Done — bubbles are enabled.",
            },
        ]
        turns, title = transcript.parse_agy([json.dumps(r) for r in rows])
        self.assertEqual(title, "")
        self.assertEqual([(t["role"], t["text"]) for t in turns], [
            ("user", "Fix the chat bubbles"),
            ("assistant", "Done — bubbles are enabled."),
        ])
        self.assertEqual([t["uuid"] for t in turns], ["step-0", "step-1"])

    def test_tool_calls_pair_positionally_and_attach_diffs_and_errors(self):
        rows = [
            {
                "step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE",
                "status": "DONE", "created_at": "2026-11-30T07:48:00Z",
                "tool_calls": [
                    {"name": "edit_file", "args": {"Path": "/repo/app.py", "Target": "a = 1", "Replacement": "a = 2"}},
                    {"name": "run_command", "args": {"CommandLine": "pytest -q"}},
                ],
            },
            {
                "step_index": 3, "source": "MODEL", "type": "GENERIC", "status": "DONE",
                "content": "Created At: 2026-11-29T21:48:00-10:00\nCompleted At: 2026-11-29T21:48:01-10:00\nMade 1 replacement in /repo/app.py.",
            },
            {
                "step_index": 4, "source": "MODEL", "type": "GENERIC", "status": "ERROR",
                "error": "command exited 1",
                "content": "Created At: 2026-11-29T21:48:01-10:00\nEncountered error in step execution: command exited 1",
            },
            {
                "step_index": 5, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE",
                "content": "# Resuming from a compaction",
            },
            {
                "step_index": 6, "source": "SYSTEM", "type": "ERROR_MESSAGE", "status": "DONE",
                "error": "API error: EOF",
            },
            {
                "step_index": 7, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE",
                "content": "<SYSTEM_MESSAGE>internal</SYSTEM_MESSAGE>",
            },
        ]
        turns, _ = transcript.parse_agy([json.dumps(r) for r in rows])
        self.assertEqual([t["role"] for t in turns], ["tool", "tool", "note", "note"])
        self.assertEqual(turns[0]["tool"], "edit_file")
        self.assertEqual(turns[0]["target"], "/repo/app.py")
        self.assertEqual(turns[0]["added"], 1)
        self.assertEqual(turns[0]["removed"], 1)
        self.assertIn("-a = 1", turns[0]["diff"])
        self.assertIn("+a = 2", turns[0]["diff"])
        self.assertIn("→ Made 1 replacement", turns[0]["text"])
        self.assertTrue(turns[1]["error"])
        self.assertEqual(turns[1]["result"], "command exited 1")
        self.assertEqual(turns[2]["text"], "Compacted conversation")
        self.assertEqual(turns[3]["text"], "API error: EOF")

    def test_edit_file_with_edits_list_produces_multi_hunk_diff(self):
        rows = [{
            "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
            "status": "DONE", "created_at": "2026-11-30T07:48:00Z",
            "tool_calls": [{
                "name": "edit_file",
                "args": {
                    "Path": "/repo/app.py",
                    "Edits": [
                        {"Target": "one = 1\n", "Replacement": "one = 10\n"},
                        {"Target": "two = 2\n", "Replacement": ""},
                    ],
                },
            }],
        }]
        turns, _ = transcript.parse_agy([json.dumps(r) for r in rows])
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["target"], "/repo/app.py")
        self.assertEqual(turns[0]["diff"].splitlines(), [
            "-one = 1", "+one = 10", transcript.DIFF_GAP, "-two = 2",
        ])
        self.assertEqual((turns[0]["added"], turns[0]["removed"]), (1, 2))

    def test_compact_transcript_fallback_decodes_json_string_args(self):
        with tempfile.TemporaryDirectory() as root:
            write_agy_transcript(root, self.PARENT_ID, [
                {
                    "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                    "status": "DONE", "created_at": "2026-11-30T07:48:00Z",
                    "tool_calls": [{"name": "read_file", "args": {"Path": '"/repo/README.md"'}}],
                },
            ], filename="transcript.jsonl")
            mod = load_transcript({"HERDR_AGY_ROOTS": root})
            body = mod.history({"agent": "agy", "kind": "id", "value": self.PARENT_ID},
                               include_tools=True, agent="agy")
        self.assertIsNone(body["unavailable"])
        self.assertEqual(body["messages"][0]["target"], "/repo/README.md")

    def test_subagent_id_resolves_to_parent_conversation(self):
        with tempfile.TemporaryDirectory() as root:
            write_agy_transcript(root, self.PARENT_ID, [
                {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT",
                 "status": "DONE", "content": "<USER_REQUEST>\ntop-level ask\n</USER_REQUEST>"},
            ])
            write_agy_transcript(root, self.CHILD_ID, [
                {"step_index": 0, "source": "SYSTEM", "type": "SYSTEM_MESSAGE",
                 "status": "DONE",
                 "content": f"[Message] timestamp=2026-11-30 sender={self.PARENT_ID} subagent task"},
            ])
            mod = load_transcript({"HERDR_AGY_ROOTS": root})
            body = mod.history({"agent": "agy", "kind": "id", "value": self.CHILD_ID}, agent="agy")
        self.assertIsNone(body["unavailable"])
        self.assertEqual(body["messages"][0]["text"], "top-level ask")

    def test_invalid_id_missing_file_and_symlink_escape_are_rejected(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
            secret = os.path.join(outside, "transcript_full.jsonl")
            with open(secret, "w", encoding="utf-8") as handle:
                handle.write(json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "secret"}) + "\n")
            logs_dir = os.path.join(root, self.PARENT_ID, ".system_generated", "logs")
            os.makedirs(logs_dir)
            os.symlink(secret, os.path.join(logs_dir, "transcript_full.jsonl"))
            mod = load_transcript({"HERDR_AGY_ROOTS": root})
            self.assertEqual(mod.history({"agent": "agy", "kind": "id", "value": self.PARENT_ID})["unavailable"], "no-log")
            self.assertEqual(mod.history({"agent": "agy", "kind": "id", "value": "../bad"})["unavailable"], "no-session")
            self.assertEqual(mod.history({"agent": "agy", "kind": "id", "value": self.CHILD_ID})["unavailable"], "no-log")

    def test_active_presence_lock_without_transcript_returns_empty_ready_history(self):
        with tempfile.TemporaryDirectory() as data_dir, tempfile.TemporaryDirectory() as outside:
            brain = Path(data_dir) / "brain"
            presence = Path(data_dir) / "presence"
            brain.mkdir()
            presence.mkdir()
            (presence / f"{self.PARENT_ID}.lock").write_text("", encoding="utf-8")
            escaped = Path(outside) / "escape.lock"
            escaped.write_text("", encoding="utf-8")
            os.symlink(escaped, presence / f"{self.CHILD_ID}.lock")

            mod = load_transcript({"HERDR_AGY_ROOTS": str(brain)})
            ready = mod.history({"agent": "agy", "kind": "id", "value": self.PARENT_ID}, agent="agy")
            self.assertIsNone(ready["unavailable"])
            self.assertEqual(ready["messages"], [])
            self.assertEqual(ready["total"], 0)
            self.assertEqual(ready["agent"], "agy")

            # Absent lock and symlink escaping data_dir still report no-log.
            absent_id = "33333333-3333-4333-8333-333333333333"
            self.assertEqual(
                mod.history({"agent": "agy", "kind": "id", "value": absent_id}, agent="agy")["unavailable"],
                "no-log",
            )
            self.assertEqual(
                mod.history({"agent": "agy", "kind": "id", "value": self.CHILD_ID}, agent="agy")["unavailable"],
                "no-log",
            )

    def test_history_user_turns_out_collects_user_turns_outside_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / SESSION / ".system_generated" / "logs" / "transcript_full.jsonl"
            log.parent.mkdir(parents=True)
            rows = [
                {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-12T08:00:00Z",
                 "content": "<USER_REQUEST>\nearlier prompt\n</USER_REQUEST>"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-12T08:00:05Z",
                 "content": "reply 1"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "created_at": "2026-12-12T08:00:10Z",
                 "content": "reply 2"},
                {"step_index": 3, "type": "PLANNER_RESPONSE", "created_at": "2026-12-12T08:00:15Z",
                 "content": "reply 3"},
            ]
            log.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            collected = []
            with mock.patch.object(transcript, "AGY_ROOTS", [tmp]):
                body = transcript.history(
                    {"agent": "agy", "kind": "id", "value": SESSION},
                    limit=2,
                    user_turns_out=collected,
                )
            self.assertEqual([m["uuid"] for m in body["messages"]], ["step-2", "step-3"])
            self.assertEqual([m["uuid"] for m in collected], ["step-0"])
            self.assertEqual(collected[0]["text"], "earlier prompt")
            self.assertEqual(
                set(body.keys()),
                {"messages", "total", "has_more", "title", "agent", "file_truncated", "unavailable"},
            )


def _create_opencode_db(path):
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE session (id TEXT PRIMARY KEY, parent_id TEXT, directory TEXT, "
        "title TEXT, time_created INTEGER, time_updated INTEGER)"
    )
    conn.execute(
        "CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, data TEXT)"
    )
    conn.execute(
        "CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT, time_created INTEGER, data TEXT)"
    )
    return conn


class OpenCodeTests(unittest.TestCase):
    SID = "ses_01ABCDEF12345678"

    def test_sqlite_parser_renders_turns_diffs_errors_files_and_caches(self):
        with tempfile.TemporaryDirectory() as root:
            db_path = Path(root) / "opencode.db"
            conn = _create_opencode_db(db_path)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                "INSERT INTO session VALUES (?, NULL, ?, ?, ?, ?)",
                (self.SID, "/repo/app", "Polish chat UI", 1765000000000, 1765000010000),
            )
            conn.executemany(
                "INSERT INTO message VALUES (?, ?, ?, ?)",
                [
                    ("m1", self.SID, 1765000001000, json.dumps({"role": "user"})),
                    ("m2", self.SID, 1765000002000, json.dumps({"role": "assistant"})),
                    ("m3", self.SID, 1765000005000, json.dumps({"role": "user"})),
                    ("m4", self.SID, 1765000006000, json.dumps({
                        "role": "assistant", "error": {"name": "APIError", "data": {"message": "rate limited"}},
                    })),
                ],
            )
            conn.executemany(
                "INSERT INTO part VALUES (?, ?, ?, ?, ?)",
                [
                    ("p1", "m1", self.SID, 1765000001000, json.dumps({"type": "text", "text": "Fix edit diff"})),
                    ("p2", "m2", self.SID, 1765000002001, json.dumps({"type": "reasoning", "text": "hidden chain"})),
                    ("p3", "m2", self.SID, 1765000002002, json.dumps({"type": "step-start"})),
                    ("p4", "m2", self.SID, 1765000002003, json.dumps({
                        "type": "tool", "tool": "edit",
                        "state": {
                            "status": "completed",
                            "input": {"filePath": "/repo/app/a.py", "oldString": "x = 1", "newString": "x = 2"},
                            "output": "Edited /repo/app/a.py",
                        },
                    })),
                    ("p5", "m2", self.SID, 1765000002004, json.dumps({
                        "type": "tool", "tool": "write",
                        "state": {
                            "status": "completed",
                            "input": {"filePath": "/repo/app/new.py", "content": "a = 1\nb = 2\n"},
                            "output": "Wrote file",
                        },
                    })),
                    ("p6", "m2", self.SID, 1765000002005, json.dumps({
                        "type": "tool", "tool": "apply",
                        "state": {
                            "status": "completed",
                            "input": {"filepath": "/repo/app/b.py"},
                            "metadata": {"diff": "@@ -1 +1 @@\n-old\n+new\n"},
                        },
                    })),
                    ("p7", "m2", self.SID, 1765000002006, json.dumps({
                        "type": "tool", "tool": "bash",
                        "state": {
                            "status": "completed",
                            "input": {"command": "pytest -q"},
                            "output": "line 1\nline 2\nline 3",
                        },
                    })),
                    ("p8", "m2", self.SID, 1765000002007, json.dumps({
                        "type": "tool", "tool": "bash",
                        "state": {
                            "status": "error",
                            "input": {"command": "false"},
                            "error": "command failed\ndetail line",
                        },
                    })),
                    ("p9", "m2", self.SID, 1765000002008, json.dumps({"type": "patch", "files": ["/repo/app/a.py"]})),
                    ("p10", "m2", self.SID, 1765000002009, json.dumps({"type": "step-finish"})),
                    ("p11", "m2", self.SID, 1765000002010, json.dumps({"type": "text", "text": "All fixed."})),
                    ("p12", "m3", self.SID, 1765000005000, json.dumps({
                        "type": "file", "filename": "screenshot.png",
                        "url": "data:image/png;base64,SECRETBASE64PAYLOAD",
                    })),
                ],
            )
            conn.commit()

            mod = load_transcript({"HERDR_OPENCODE_DB": str(db_path)})
            with mock.patch.object(mod, "_opencode_sqlite_turns", wraps=mod._opencode_sqlite_turns) as reader:
                first = mod.history({"agent": "opencode", "kind": "id", "value": self.SID},
                                    include_tools=True, agent="opencode")
                second = mod.history({"agent": "opencode", "kind": "id", "value": self.SID},
                                     include_tools=True, agent="opencode")
                self.assertEqual(reader.call_count, 1)
                self.assertEqual(first, second)

                self.assertIsNone(first["unavailable"])
                self.assertEqual(first["title"], "Polish chat UI")
                self.assertEqual(first["agent"], "opencode")
                msgs = first["messages"]
                self.assertEqual([m["role"] for m in msgs], [
                    "user", "tool", "tool", "tool", "tool", "tool", "assistant", "user", "note",
                ])
                self.assertEqual(msgs[0]["text"], "Fix edit diff")
                self.assertEqual(msgs[1]["target"], "/repo/app/a.py")
                self.assertEqual(msgs[1]["diff"].splitlines(), ["-x = 1", "+x = 2"])
                self.assertEqual(msgs[2]["diff"].splitlines(), ["+a = 1", "+b = 2"])
                self.assertEqual(msgs[3]["diff"].splitlines(), ["-old", "+new"])
                self.assertEqual(msgs[4]["output"], "line 1\nline 2\nline 3")
                self.assertTrue(msgs[5]["error"])
                self.assertEqual(msgs[5]["result"], "command failed")
                self.assertEqual(msgs[5]["output"], "command failed\ndetail line")
                self.assertEqual(msgs[6]["text"], "All fixed.")
                self.assertEqual(msgs[7]["text"], "[file: screenshot.png]")
                self.assertNotIn("SECRETBASE64PAYLOAD", json.dumps(first))
                self.assertNotIn("hidden chain", json.dumps(first))
                self.assertEqual(msgs[8]["text"], "rate limited")

                # Appending a new turn updates DB/WAL stamp and invalidates cache.
                conn.execute("INSERT INTO message VALUES (?, ?, ?, ?)",
                             ("m5", self.SID, 1765000009000, json.dumps({"role": "user"})))
                conn.execute("INSERT INTO part VALUES (?, ?, ?, ?, ?)",
                             ("p13", "m5", self.SID, 1765000009000, json.dumps({"type": "text", "text": "Thanks!"})))
                conn.commit()
                third = mod.history({"agent": "opencode", "kind": "id", "value": self.SID}, agent="opencode")
                self.assertEqual(reader.call_count, 2)
                self.assertEqual(third["messages"][-1]["text"], "Thanks!")

            conn.close()
            self.assertEqual(
                mod.history({"agent": "opencode", "kind": "id", "value": "ses_missing1234"}, agent="opencode")["unavailable"],
                "no-log",
            )
            self.assertEqual(
                mod.history({"agent": "opencode", "kind": "id", "value": "bad-id"}, agent="opencode")["unavailable"],
                "no-session",
            )
            self.assertEqual(
                mod.history({"agent": "opencode", "kind": "id", "value": self.SID}, remote="box", agent="opencode")["unavailable"],
                "unsupported",
            )

    def test_text_plus_file_and_multi_db_lookup(self):
        sid2 = "ses_seconddb123456"
        with tempfile.TemporaryDirectory() as root:
            db1 = Path(root) / "empty.db"
            db2_dir = Path(root) / "sub"
            db2_dir.mkdir()
            db2 = db2_dir / "opencode.db"
            for path in (db1, db2):
                c = sqlite3.connect(path)
                c.execute("CREATE TABLE session (id TEXT PRIMARY KEY, parent_id TEXT, directory TEXT, title TEXT, time_created INTEGER, time_updated INTEGER)")
                c.execute("CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, data TEXT)")
                c.execute("CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT, time_created INTEGER, data TEXT)")
                c.commit()
                c.close()
            c2 = sqlite3.connect(db2)
            c2.execute("INSERT INTO session VALUES (?, NULL, '/repo', 'Second DB', 1765000000000, 1765000001000)", (sid2,))
            c2.execute("INSERT INTO message VALUES ('m1', ?, 1765000000100, ?)", (sid2, json.dumps({"role": "user"})))
            c2.execute("INSERT INTO part VALUES ('p1', 'm1', ?, 1765000000101, ?)", (sid2, json.dumps({"type": "text", "text": "See image"})))
            c2.execute("INSERT INTO part VALUES ('p2', 'm1', ?, 1765000000102, ?)", (sid2, json.dumps({"type": "file", "filename": "ui.png"})))
            c2.commit()
            c2.close()
            mod = load_transcript({"HERDR_OPENCODE_DB": f"{db1},{db2_dir}"})
            res = mod.history({"agent": "opencode", "kind": "id", "value": sid2}, agent="opencode")
            self.assertIsNone(res["unavailable"])
            self.assertEqual(res["title"], "Second DB")
            self.assertEqual([m["text"] for m in res["messages"]], ["See image\n[file: ui.png]"])


class CursorTests(unittest.TestCase):
    SID = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa"

    def test_locator_parser_diffs_and_incremental_append(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
            path = Path(root) / "proj-a" / "agent-transcripts" / self.SID / f"{self.SID}.jsonl"
            path.parent.mkdir(parents=True)
            rows = [
                {"role": "user", "message": {"content": [{"type": "text", "text": "<user_query>\nFix auth\n</user_query>"}]}},
                {"role": "assistant", "message": {"content": [
                    {"type": "thinking", "text": "private"},
                    {"type": "tool_use", "id": "t1", "name": "StrReplace",
                     "input": {"file_path": "/repo/auth.py", "old_string": "ok = False", "new_string": "ok = True"}},
                ]}},
                {"role": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": "Applied replacement"},
                ]}},
            ]
            path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

            # Symlink escaping root must be rejected.
            escaped_sid = "bbbbbbbb-1111-4111-8111-bbbbbbbbbbbb"
            secret = Path(outside) / f"{escaped_sid}.jsonl"
            secret.write_text('{"role":"user","message":{"content":[{"type":"text","text":"secret"}]}}\n', encoding="utf-8")
            esc_dir = Path(root) / "proj-a" / "agent-transcripts"
            os.symlink(secret, esc_dir / f"{escaped_sid}.jsonl")

            mod = load_transcript({"HERDR_CURSOR_ROOTS": root})
            with mock.patch.object(mod, "read_local", wraps=mod.read_local) as reader:
                first = mod.history({"agent": "cursor", "kind": "id", "value": self.SID},
                                    include_tools=True, agent="cursor")
                self.assertIsNone(first["unavailable"])
                self.assertEqual([m["role"] for m in first["messages"]], ["user", "tool"])
                self.assertEqual(first["messages"][0]["text"], "Fix auth")
                self.assertEqual(first["messages"][1]["tool"], "StrReplace")
                self.assertEqual(first["messages"][1]["diff"].splitlines(), ["-ok = False", "+ok = True"])
                self.assertIn("→ Applied replacement", first["messages"][1]["text"])
                self.assertEqual(reader.call_count, 1)

                # Incremental append parses only delta without full re-read.
                with path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps({
                        "role": "assistant",
                        "message": {"content": [{"type": "text", "text": "Fixed auth."}]},
                    }) + "\n")
                second = mod.history({"agent": "cursor", "kind": "id", "value": self.SID},
                                     include_tools=True, agent="cursor")
                self.assertEqual(reader.call_count, 1)
                self.assertEqual(second["messages"][0]["uuid"], first["messages"][0]["uuid"])
                self.assertEqual(second["messages"][-1]["text"], "Fixed auth.")

            self.assertEqual(
                mod.history({"agent": "cursor", "kind": "id", "value": escaped_sid}, agent="cursor")["unavailable"],
                "no-log",
            )

    def test_attached_files_prefix_is_stripped_leaving_user_query(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "proj-a" / "agent-transcripts" / self.SID / f"{self.SID}.jsonl"
            path.parent.mkdir(parents=True)
            rows = [
                {"role": "user", "message": {"content": [{"type": "text", "text": (
                    '<attached_files>\n\n'
                    '<code_selection path="/repo/a.py" lines="1-5">\n'
                    'L1: <user_query>decoy inside selection</user_query>\n'
                    '</code_selection>\n\n'
                    '</attached_files>\n'
                    '<user_query>\n@a.py:1-5 Fix the crash\n</user_query>'
                )}]}},
                {"role": "user", "message": {"content": [{"type": "text", "text": (
                    "Explain what <user_query>foo</user_query> means inline"
                )}]}},
            ]
            path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
            mod = load_transcript({"HERDR_CURSOR_ROOTS": root})
            body = mod.history({"agent": "cursor", "kind": "id", "value": self.SID}, agent="cursor")
            self.assertIsNone(body["unavailable"])
            self.assertEqual([m["text"] for m in body["messages"]], [
                "@a.py:1-5 Fix the crash",
                "Explain what <user_query>foo</user_query> means inline",
            ])

    def test_repeated_identical_idless_rows_are_not_dropped(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "proj-a" / "agent-transcripts" / self.SID / f"{self.SID}.jsonl"
            path.parent.mkdir(parents=True)
            row = json.dumps({"role": "user", "message": {"content": [{"type": "text", "text": "<user_query>yes</user_query>"}]}})
            path.write_text(f"{row}\n{row}\n", encoding="utf-8")
            mod = load_transcript({"HERDR_CURSOR_ROOTS": root})
            body = mod.history({"agent": "cursor", "kind": "id", "value": self.SID}, agent="cursor")
            self.assertIsNone(body["unavailable"])
            self.assertEqual([m["text"] for m in body["messages"]], ["yes", "yes"])
            self.assertEqual(len({m["uuid"] for m in body["messages"]}), 2)


class GeminiTests(unittest.TestCase):
    SID_A = "abcdef12-1111-4111-8111-111111111111"
    SID_B = "abcdef12-2222-4222-8222-222222222222"

    def test_jsonl_rewind_set_tool_diffs_and_prefix_collision_safety(self):
        with tempfile.TemporaryDirectory() as root:
            chats = Path(root) / "projhash" / "chats"
            chats.mkdir(parents=True)
            # Decoy file sharing the exact same 8-char prefix (`abcdef12`) but a different full UUID.
            decoy = chats / "session-2026-12-06T00-00-abcdef12.jsonl"
            decoy.write_text(
                json.dumps({"sessionId": self.SID_B, "summary": "Wrong session"}) + "\n"
                + json.dumps({"id": "d1", "type": "user", "content": "wrong"}) + "\n",
                encoding="utf-8",
            )
            target = chats / "session-2026-12-06T01-00-abcdef12.jsonl"
            rows = [
                {"sessionId": self.SID_A, "projectHash": "projhash", "summary": "Initial title"},
                {"id": "m1", "timestamp": "2026-12-06T01:00:00Z", "type": "user",
                 "content": [{"text": "Update config"}]},
                {"id": "m2", "timestamp": "2026-12-06T01:00:01Z", "type": "gemini",
                 "content": "Trying wrong path", "thoughts": [{"description": "hidden"}]},
                {"$rewindTo": "m2"},
                {"id": "m3", "timestamp": "2026-12-06T01:00:02Z", "type": "gemini",
                 "content": "Updated cleanly.",
                 "toolCalls": [
                     {"id": "tc1", "name": "replace",
                      "args": {"file_path": "/repo/cfg.py", "old_string": "v = 1", "new_string": "v = 2"},
                      "status": "success",
                      "result": [{"functionResponse": {"response": {"output": "Replaced 1 occurrence"}}}]},
                     {"id": "tc2", "name": "write_file",
                      "args": {"file_path": "/repo/new.py", "content": "ok = True\n"},
                      "status": "success"},
                     {"id": "tc3", "name": "run_shell_command",
                      "args": {"command": "pytest"},
                      "status": "error",
                      "result": [{"functionResponse": {"response": {"error": "1 failed\ndetail"}}}]},
                 ]},
                {"id": "m4", "timestamp": "2026-12-06T01:00:03Z", "type": "info", "content": "Context compacted"},
                {"$set": {"summary": "Final Gemini Summary"}},
            ]
            target.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

            mod = load_transcript({"HERDR_GEMINI_ROOTS": root})
            body = mod.history({"agent": "gemini", "kind": "id", "value": self.SID_A},
                               include_tools=True, agent="gemini")
            self.assertIsNone(body["unavailable"])
            self.assertEqual(body["title"], "Final Gemini Summary")
            self.assertEqual(body["agent"], "gemini")
            msgs = body["messages"]
            self.assertEqual([m["role"] for m in msgs], ["user", "assistant", "tool", "tool", "tool", "note"])
            self.assertEqual(msgs[0]["text"], "Update config")
            self.assertEqual(msgs[1]["text"], "Updated cleanly.")
            self.assertNotIn("Trying wrong path", json.dumps(body))
            self.assertEqual(msgs[2]["diff"].splitlines(), ["-v = 1", "+v = 2"])
            self.assertIn("→ Replaced 1 occurrence", msgs[2]["text"])
            self.assertEqual(msgs[3]["diff"].splitlines(), ["+ok = True"])
            self.assertTrue(msgs[4]["error"])
            self.assertEqual(msgs[4]["result"], "1 failed")
            self.assertEqual(msgs[4]["output"], "1 failed\ndetail")
            self.assertEqual(msgs[5]["text"], "Context compacted")

            # Missing third UUID with same prefix must never bind to decoy/target.
            other = "abcdef12-9999-4999-8999-999999999999"
            self.assertEqual(
                mod.history({"agent": "gemini", "kind": "id", "value": other}, agent="gemini")["unavailable"],
                "no-log",
            )

    def test_legacy_pretty_printed_json_format(self):
        with tempfile.TemporaryDirectory() as root:
            chats = Path(root) / "legacyhash" / "chats"
            chats.mkdir(parents=True)
            legacy_file = chats / "session-2026-01-01T00-00-abcdef12.json"
            legacy_file.write_text(json.dumps({
                "sessionId": self.SID_A,
                "summary": "Legacy Session",
                "messages": [
                    {"id": "u1", "timestamp": "2026-01-01T00:00:00Z", "type": "user", "content": "Hello"},
                    {"id": "g1", "timestamp": "2026-01-01T00:00:01Z", "type": "gemini", "content": "Hi there"},
                ],
            }, indent=2), encoding="utf-8")
            mod = load_transcript({"HERDR_GEMINI_ROOTS": root})
            body = mod.history({"agent": "gemini", "kind": "id", "value": self.SID_A}, agent="gemini")
            self.assertIsNone(body["unavailable"])
            self.assertEqual(body["title"], "Legacy Session")
            self.assertEqual([(m["role"], m["text"]) for m in body["messages"]], [
                ("user", "Hello"), ("assistant", "Hi there"),
            ])

    def test_legacy_json_with_single_line_objects_and_duplicate_idless_messages(self):
        with tempfile.TemporaryDirectory() as root:
            chats = Path(root) / "legacyhash" / "chats"
            chats.mkdir(parents=True)
            legacy_file = chats / "session-2026-01-02T00-00-abcdef12.json"
            legacy_file.write_text(
                '{\n'
                f'  "sessionId": "{self.SID_A}",\n'
                '  "summary": "Compact Inner",\n'
                '  "messages": [\n'
                '    {"type": "user", "content": "ok"},\n'
                '    {"type": "user", "content": "ok"}\n'
                '  ]\n'
                '}\n',
                encoding="utf-8",
            )
            mod = load_transcript({"HERDR_GEMINI_ROOTS": root})
            body = mod.history({"agent": "gemini", "kind": "id", "value": self.SID_A}, agent="gemini")
            self.assertIsNone(body["unavailable"])
            self.assertEqual(body["title"], "Compact Inner")
            self.assertEqual([m["text"] for m in body["messages"]], ["ok", "ok"])
            self.assertEqual(len({m["uuid"] for m in body["messages"]}), 2)


class ExtendedRemoteTests(unittest.TestCase):
    def setUp(self):
        transcript.cache_clear()
        self.addCleanup(transcript.cache_clear)

    @unittest.skipIf(os.name == "nt", "remote probes require a POSIX shell")
    def test_remote_probe_and_load_for_agy_cursor_kimi_gemini_omp_and_pi(self):
        def run_local_sh(_remote, script, _ssh_args=()):
            proc = subprocess.run(["sh", "-c", script], capture_output=True, check=False)
            return proc.returncode, proc.stdout

        with tempfile.TemporaryDirectory() as root:
            # 1. agy: prefers transcript_full.jsonl over transcript.jsonl
            agy_root = Path(root) / "agy"
            write_agy_transcript(str(agy_root), SESSION, [
                {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>from compact</USER_REQUEST>"},
            ], filename="transcript.jsonl")
            write_agy_transcript(str(agy_root), SESSION, [
                {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>from full</USER_REQUEST>"},
            ], filename="transcript_full.jsonl")
            with mock.patch.object(transcript, "REMOTE_AGY_ROOTS", [str(agy_root)]):
                agy = transcript.history({"agent": "agy", "kind": "id", "value": SESSION},
                                         remote="box", remote_runner=run_local_sh)
            self.assertIsNone(agy["unavailable"])
            self.assertEqual([m["text"] for m in agy["messages"]], ["from full"])

            # agy falls back to transcript.jsonl when transcript_full.jsonl is absent.
            compact_only = "44444444-4444-4444-8444-444444444444"
            write_agy_transcript(str(agy_root), compact_only, [
                {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>compact only</USER_REQUEST>"},
            ], filename="transcript.jsonl")
            with mock.patch.object(transcript, "REMOTE_AGY_ROOTS", [str(agy_root)]):
                agy_fb = transcript.history({"agent": "agy", "kind": "id", "value": compact_only},
                                            remote="box", remote_runner=run_local_sh)
            self.assertIsNone(agy_fb["unavailable"])
            self.assertEqual([m["text"] for m in agy_fb["messages"]], ["compact only"])

            # 2. cursor
            cursor_root = Path(root) / "cursor"
            cursor_file = cursor_root / "p1" / "agent-transcripts" / SESSION / f"{SESSION}.jsonl"
            cursor_file.parent.mkdir(parents=True)
            cursor_file.write_text(json.dumps({
                "role": "user", "message": {"content": [{"type": "text", "text": "<user_query>hi cursor</user_query>"}]},
            }) + "\n", encoding="utf-8")
            with mock.patch.object(transcript, "REMOTE_CURSOR_ROOTS", [str(cursor_root)]):
                cur = transcript.history({"agent": "cursor", "kind": "id", "value": SESSION},
                                         remote="box", remote_runner=run_local_sh)
            self.assertIsNone(cur["unavailable"])
            self.assertEqual([m["text"] for m in cur["messages"]], ["hi cursor"])

            # 3. kimi
            kimi_root = Path(root) / "kimi"
            write_kimi_wire(str(kimi_root), [kimi_appended("user", [{"type": "text", "text": "hi kimi"}])])
            with mock.patch.object(transcript, "REMOTE_KIMI_ROOTS", [str(kimi_root)]):
                km = transcript.history({"agent": "kimi", "kind": "id", "value": KIMI_SESSION},
                                        remote="box", remote_runner=run_local_sh)
            self.assertIsNone(km["unavailable"])
            self.assertEqual([m["text"] for m in km["messages"]], ["hi kimi"])

            # 4. gemini (with 8-char prefix collision decoy!)
            gem_root = Path(root) / "gemini"
            gem_chats = gem_root / "proj" / "chats"
            gem_chats.mkdir(parents=True)
            short8 = SESSION[:8]
            other_same_prefix = f"{short8}-9999-4999-8999-999999999999"
            (gem_chats / f"session-2026-01-01-{short8}.jsonl").write_text(
                json.dumps({"sessionId": other_same_prefix}) + "\n"
                + json.dumps({"id": "x1", "type": "user", "content": "decoy"}) + "\n",
                encoding="utf-8",
            )
            (gem_chats / f"session-2026-01-02-{short8}.jsonl").write_text(
                json.dumps({"sessionId": SESSION, "summary": "Remote Gem"}) + "\n"
                + json.dumps({"id": "g1", "type": "user", "content": "hi gemini"}) + "\n",
                encoding="utf-8",
            )
            with mock.patch.object(transcript, "REMOTE_GEMINI_ROOTS", [str(gem_root)]):
                gm = transcript.history({"agent": "gemini", "kind": "id", "value": SESSION},
                                        remote="box", remote_runner=run_local_sh)
            self.assertIsNone(gm["unavailable"])
            self.assertEqual(gm["title"], "Remote Gem")
            self.assertEqual([m["text"] for m in gm["messages"]], ["hi gemini"])

            # 5. omp & pi
            omp_sessions = Path(root) / ".omp" / "agent" / "sessions"
            omp_file = omp_sessions / "proj" / "s1.jsonl"
            omp_file.parent.mkdir(parents=True)
            omp_file.write_text(json.dumps(pi_message("user", [{"type": "text", "text": "hi omp"}])) + "\n",
                                encoding="utf-8")
            with mock.patch.object(transcript, "REMOTE_OMP_ROOTS", [str(omp_sessions)]):
                omp = transcript.history({"agent": "omp", "kind": "path", "value": str(omp_file)},
                                         remote="box", remote_runner=run_local_sh)
            self.assertIsNone(omp["unavailable"])
            self.assertEqual([m["text"] for m in omp["messages"]], ["hi omp"])

            pi_sessions = Path(root) / ".pi" / "agent" / "sessions"
            pi_file = pi_sessions / "proj" / "s2.jsonl"
            pi_file.parent.mkdir(parents=True)
            pi_file.write_text(json.dumps(pi_message("user", [{"type": "text", "text": "hi pi"}])) + "\n",
                               encoding="utf-8")
            with mock.patch.object(transcript, "REMOTE_PI_ROOTS", [str(pi_sessions)]):
                pi = transcript.history({"agent": "pi", "kind": "path", "value": str(pi_file)},
                                        remote="box", remote_runner=run_local_sh)
            self.assertIsNone(pi["unavailable"])
            self.assertEqual([m["text"] for m in pi["messages"]], ["hi pi"])

    def test_remote_path_harnesses_reject_traversal_and_unsafe_paths(self):
        bad_cases = [
            ("omp", "/home/u/.omp/agent/sessions/../../etc/passwd.jsonl"),
            ("omp", "/home/u/.pi/agent/sessions/wrong_harness.jsonl"),
            ("omp", "relative/.omp/agent/sessions/a.jsonl"),
            ("omp", "/home/u/.omp/agent/sessions/a.txt"),
            ("omp", "/home/u/.omp/agent/sessions/a.jsonl\nid"),
            ("pi", "/tmp/outside.jsonl"),
            ("pi", "/home/u/.pi/agent/sessions/../escape.jsonl"),
            ("pi", "/home/u/.pi/agent/sessions/a\x00.jsonl"),
        ]
        for harness, bad_path in bad_cases:
            with self.subTest(harness=harness, path=bad_path):
                with self.assertRaises(ValueError):
                    transcript.remote_probe_script(
                        bad_path, [f"$HOME/.{harness}/agent/sessions"], 0, 4096, harness=harness,
                    )
                runner = mock.Mock()
                body = transcript.history(
                    {"agent": harness, "kind": "path", "value": bad_path},
                    remote="box", remote_runner=runner,
                )
                self.assertEqual(body["unavailable"], "no-session")
                runner.assert_not_called()

    def test_detect_model_normalizes_claude_codex_omp_and_agy(self):
        self.assertEqual(transcript.format_model_name("claude-opus-4-6"), "Opus 4.6")
        self.assertEqual(transcript.format_model_name("anthropic/claude-sonnet-4-5-20250929"), "Sonnet 4.5")
        self.assertEqual(transcript.format_model_name("gpt-5.4"), "GPT-5.4")
        self.assertEqual(transcript.format_model_name("gemini-2.5-pro"), "Gemini 2.5 Pro")
        self.assertEqual(transcript.extract_model_from_text("  Opus 5.6 │ gui-specdec\n"), "Opus 5.6")
        self.assertEqual(
            transcript.extract_model_from_text("  GPT-6.3 Astra high · weekly 99% left\n"),
            "GPT-6.3 Astra",
        )
        self.assertEqual(
            transcript.extract_model_from_text("  GPT-5.4 high · weekly 90% left\n"),
            "GPT-5.4",
        )

        transcript._model_cache.clear()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            claude_id = "11111111-2222-3333-4444-555555555555"
            claude_file = root / f"{claude_id}.jsonl"
            claude_file.write_text(
                json.dumps({"type": "assistant", "message": {"model": "claude-opus-4-6", "content": []}}) + "\n",
                encoding="utf-8",
            )
            codex_id = "22222222-2222-3333-4444-555555555555"
            codex_file = root / f"rollout-{codex_id}.jsonl"
            codex_file.write_text(
                json.dumps({"type": "turn_context", "payload": {"model": "gpt-5.4"}}) + "\n",
                encoding="utf-8",
            )
            omp_file = root / "omp-session.jsonl"
            omp_file.write_text(
                json.dumps({"type": "model_change", "modelId": "claude-sonnet-4-6"}) + "\n",
                encoding="utf-8",
            )
            agy_id = "33333333-2222-3333-4444-555555555555"
            agy_file = root / "transcript.jsonl"
            agy_file.write_text(
                json.dumps({"type": "TURN", "model": "gemini-2.5-pro"}) + "\n",
                encoding="utf-8",
            )

            with mock.patch.dict(transcript.HARNESSES, {
                "claude": (lambda _v: str(claude_file), transcript.parse_claude),
                "codex": (lambda _v: str(codex_file), transcript.parse_codex),
                "omp": (lambda _v: str(omp_file), transcript.parse_pi),
                "agy": (lambda _v: str(agy_file), transcript.parse_agy),
            }):
                self.assertEqual(
                    transcript.detect_model({"agent": "claude", "kind": "id", "value": claude_id}),
                    "Opus 4.6",
                )
                self.assertEqual(
                    transcript.detect_model({"agent": "codex", "kind": "id", "value": codex_id}),
                    "GPT-5.4",
                )
                self.assertEqual(
                    transcript.detect_model({"agent": "omp", "kind": "path", "value": str(omp_file)}),
                    "Sonnet 4.6",
                )
                self.assertEqual(
                    transcript.detect_model({"agent": "agy", "kind": "id", "value": agy_id}),
                    "Gemini 2.5 Pro",
                )


if __name__ == "__main__":
    unittest.main()
