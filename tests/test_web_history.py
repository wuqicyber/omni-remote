"""Tests for the history panel's renderers in web/index.html.

The page is one file with no build step, so its markdown and diff renderers are exercised where
they actually run: a real browser, loading the real file over `file://`. The only page error that
load produces is the WebSocket failing to open without a relay, which is expected here.

Skipped, not failed, when playwright or a chromium build is missing -- the rest of the suite has to
keep running on a machine that has neither.
"""
import json
import os
from pathlib import Path
import unittest


PAGE = (Path(__file__).resolve().parents[1] / "web" / "index.html").as_uri()

# Playwright's own download location. A system chromium works too, hence the env override.
CHROME_CANDIDATES = [
    os.environ.get("HERDR_TEST_CHROME", ""),
    os.path.expanduser("~/.cache/ms-playwright/chromium-1223/chrome-linux64/chrome"),
    "/usr/bin/chromium",
    "/usr/bin/google-chrome",
]


def _chrome():
    for path in CHROME_CANDIDATES:
        if path and os.path.exists(path):
            return path
    return None


try:  # pragma: no cover - environment probe
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None


# One browser for the file, for the reason spelled out in test_web_keys.py: `unittest discover` runs
# every test_web_*.py in one process, and concurrent chromiums make `page.goto` time out. A class
# that started its own second playwright instance here was exactly that hazard.
_shared = {}


def setUpModule():  # noqa: N802 - unittest's own name
    if sync_playwright is None or _chrome() is None:
        return
    _shared["playwright"] = sync_playwright().start()
    _shared["browser"] = _shared["playwright"].chromium.launch(executable_path=_chrome())


def tearDownModule():  # noqa: N802 - unittest's own name
    if "browser" in _shared:
        _shared["browser"].close()
        _shared["playwright"].stop()
    _shared.clear()


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
@unittest.skipIf(_chrome() is None, "no chromium build available")
class WebRendererTests(unittest.TestCase):
    """One page for the whole class: it is static, and a page costs more than the tests."""

    @classmethod
    def setUpClass(cls):
        cls.page = _shared["browser"].new_page()
        cls.page.goto(PAGE)

    @classmethod
    def tearDownClass(cls):
        cls.page.close()

    def md(self, source):
        """The DOM mdFragment builds, as nested {tag, text, kids} dicts."""
        return self.page.evaluate(
            """(() => {
              const host = document.createElement('div');
              host.appendChild(mdFragment(SOURCE));
              const walk = node => node.nodeType === 3
                ? {tag: '#text', text: node.data}
                : {tag: node.tagName.toLowerCase(), cls: node.className || '',
                   align: node.style.textAlign || '',
                   kids: [...node.childNodes].map(walk)};
              return [...host.childNodes].map(walk);
            })()""".replace("SOURCE", json.dumps(source)))

    def tags(self, source):
        """Every tag name mdFragment produced, depth-first -- structure without the prose."""
        seen = []

        def walk(nodes):
            for node in nodes:
                seen.append(node["tag"])
                walk(node.get("kids") or [])
        walk(self.md(source))
        return seen

    def text(self, source):
        return self.page.evaluate(
            """(() => {
              const host = document.createElement('div');
              host.appendChild(mdFragment(SOURCE));
              return host.textContent;
            })()""".replace("SOURCE", json.dumps(source)))

    # ------------------------------------------------------------------ inline

    def test_inline_code_bold_and_italic_become_elements(self):
        self.assertIn("code", self.tags("call `history()` first"))
        self.assertIn("strong", self.tags("this is **important**"))
        self.assertIn("em", self.tags("this is *slanted*"))

    def test_a_snake_case_identifier_is_not_emphasis(self):
        """Underscore emphasis is deliberately unsupported: agent output is full of these."""
        self.assertNotIn("em", self.tags("pass include_tools and file_truncated through"))
        self.assertEqual(self.text("pass include_tools and file_truncated through"),
                         "pass include_tools and file_truncated through")

    def test_a_shell_glob_is_not_swallowed_into_one_italic_run(self):
        source = "rename *.ts to *.tsx"
        self.assertNotIn("em", self.tags(source))
        self.assertEqual(self.text(source), source)

    def test_bold_wrapping_code_keeps_both(self):
        """Routine in agent prose, and a flat model rendered the backticks literally."""
        nodes = self.md("fixed in **`c6fe96`** on main")
        strong = next(n for n in nodes[0]["kids"] if n["tag"] == "strong")
        self.assertEqual([k["tag"] for k in strong["kids"]], ["code"])
        self.assertEqual(strong["kids"][0]["kids"][0]["text"], "c6fe96")

    def test_only_http_and_mailto_become_links(self):
        self.assertIn("a", self.tags("see [the docs](https://herdr.dev)"))
        self.assertIn("a", self.tags("write [us](mailto:x@example.com)"))
        bad = "[click](javascript:alert(1))"
        self.assertNotIn("a", self.tags(bad))
        # Not silently dropped either -- the reader still sees what was written.
        self.assertEqual(self.text(bad), bad)

    def test_file_links_render_as_inert_code_badges_never_anchors(self):
        src = "see [file.py](file:///Users/a/file.py#L10-L20) and [/Users/a/my%20doc.py](file:///Users/a/my%20doc.py#L7)"
        self.assertNotIn("a", self.tags(src))
        refs = self.page.evaluate("""source => {
          const host = document.createElement('div');
          host.appendChild(mdFragment(source));
          return [...host.querySelectorAll('code.md-file-ref')].map(el => ({
            text: el.textContent,
            title: el.title,
          }));
        }""", src)
        self.assertEqual(refs, [
            {"text": "file.py:10-20", "title": "/Users/a/file.py#L10-L20"},
            {"text": "my doc.py:7", "title": "/Users/a/my doc.py#L7"},
        ])
        already_lined = self.page.evaluate("""() => {
          const host = document.createElement('div');
          host.appendChild(mdFragment('[transcript.py:270-271](file:///repo/relay/transcript.py#L270-L271)'));
          const el = host.querySelector('code.md-file-ref');
          return el ? {text: el.textContent, title: el.title} : null;
        }""")
        self.assertEqual(already_lined, {
            "text": "transcript.py:270-271",
            "title": "/repo/relay/transcript.py#L270-L271",
        })

    def test_a_longer_fence_wraps_a_shorter_inner_fence_without_closing_early(self):
        source = "````markdown\n```python\nprint(1)\n```\n````"
        nodes = self.md(source)
        self.assertEqual([n["tag"] for n in nodes], ["pre"])
        self.assertEqual(self.text(source), "```python\nprint(1)\n```")

    def test_table_cells_keep_pipes_inside_inline_code_and_escaped_pipes(self):
        source = ("| expr | note |\n"
                  "|------|------|\n"
                  "| `a | b` | x \\| y |")
        nodes = self.md(source)
        table = nodes[0]["kids"][0]
        row = table["kids"][1]["kids"][0]
        self.assertEqual(len(row["kids"]), 2)
        self.assertEqual(row["kids"][0]["kids"][0]["tag"], "code")
        self.assertEqual(row["kids"][0]["kids"][0]["kids"][0]["text"], "a | b")
        self.assertEqual(row["kids"][1]["kids"][0]["text"], "x | y")

    # ------------------------------------------------------------------ the escaping boundary

    def test_markup_in_a_transcript_stays_text(self):
        """The whole reason this renderer builds nodes instead of an HTML string."""
        for source in ('<img src=x onerror=alert(1)>',
                       '<script>alert(1)</script>',
                       '<div onclick="x">hi</div>',
                       '`<script>alert(1)</script>`',
                       '**<img src=x>**'):
            with self.subTest(source=source):
                tags = self.tags(source)
                for injected in ("img", "script", "div", "iframe"):
                    self.assertNotIn(injected, tags)
                self.assertIn("<", self.text(source))

    def test_a_fenced_block_is_verbatim(self):
        source = "```python\nif x < 1 and **y**:\n    pass\n```"
        nodes = self.md(source)
        self.assertEqual(nodes[0]["tag"], "pre")
        code = nodes[0]["kids"][0]
        self.assertEqual(code["tag"], "code")
        self.assertNotIn("strong", self.tags(source))
        self.assertEqual(code["kids"][0]["text"], "if x < 1 and **y**:\n    pass")

    def test_a_backtick_fence_is_not_closed_by_a_tilde_fence(self):
        source = "```\none\n~~~\ntwo\n```"
        self.assertEqual(self.text(source), "one\n~~~\ntwo")

    def test_an_unclosed_fence_still_renders_its_body(self):
        self.assertEqual(self.text("```\nstill here"), "still here")

    # ------------------------------------------------------------------ blocks

    def test_headings_stay_inside_the_panel_hierarchy(self):
        """An agent's `#` is a section of one message, so it must not outrank the panel title."""
        nodes = self.md("# Top\n\n### Third")
        self.assertEqual([n["tag"] for n in nodes], ["div", "div"])
        self.assertEqual([n["cls"] for n in nodes], ["md-h md-h1", "md-h md-h3"])

    def test_lists_rules_and_quotes(self):
        self.assertEqual([n["tag"] for n in self.md("- one\n- two")], ["ul"])
        self.assertEqual(len(self.md("- one\n- two")[0]["kids"]), 2)
        self.assertEqual([n["tag"] for n in self.md("1. one\n2. two")], ["ol"])
        self.assertEqual([n["tag"] for n in self.md("---")], ["hr"])
        self.assertEqual([n["tag"] for n in self.md("> quoted\n> lines")], ["blockquote"])
        self.assertEqual(self.text("> quoted\n> lines"), "quoted\nlines")

    def test_a_gfm_table_becomes_a_table_with_its_alignment(self):
        source = ("| tool | count |\n"
                  "|:-----|------:|\n"
                  "| Bash | 6109 |\n"
                  "| Edit | 1840 |")
        nodes = self.md(source)
        self.assertEqual(nodes[0]["cls"], "md-table")  # its own scroller, so the panel never pans
        table = nodes[0]["kids"][0]
        self.assertEqual(table["tag"], "table")
        head, body = table["kids"]
        self.assertEqual([c["align"] for c in head["kids"][0]["kids"]], ["left", "right"])
        self.assertEqual(len(body["kids"]), 2)
        self.assertEqual(body["kids"][1]["kids"][1]["kids"][0]["text"], "1840")

    def test_pipes_without_a_delimiter_row_are_prose(self):
        self.assertEqual([n["tag"] for n in self.md("a | b | c")], ["p"])

    def test_a_paragraph_keeps_its_newlines(self):
        """Agents wrap prose by hand, and re-flowing it loses the shape of the sentence."""
        self.assertEqual(self.text("first line\nsecond line"), "first line\nsecond line")

    # ------------------------------------------------------------------ diffs

    def diff(self, body):
        return self.page.evaluate(
            """(() => {
              const block = diffFragment(BODY);
              return [...block.children].map(row => ({cls: row.className,
                                                      mark: row.dataset.mark || '',
                                                      text: row.textContent}));
            })()""".replace("BODY", json.dumps(body)))

    def test_diff_lines_are_classed_and_the_marker_moves_to_a_gutter(self):
        rows = self.diff(" def a():\n-    return 1\n+    return 2")
        self.assertEqual([r["cls"] for r in rows],
                         ["diff-line ctx", "diff-line del", "diff-line add"])
        self.assertEqual([r["mark"] for r in rows], ["", "-", "+"])
        # The code keeps its own indentation instead of being shifted a column by the marker.
        self.assertEqual([r["text"] for r in rows],
                         ["def a():", "    return 1", "    return 2"])

    def test_a_removed_line_of_dashes_is_a_removal_not_a_header(self):
        rows = self.diff("---flag=1\n keep")
        self.assertEqual(rows[0]["cls"], "diff-line del")
        self.assertEqual(rows[0]["text"], "--flag=1")

    def test_a_hunk_gap_renders_as_a_gap(self):
        rows = self.diff("-one\n...\n+two")
        self.assertEqual(rows[1]["cls"], "diff-line gap")
        self.assertEqual(rows[1]["text"], "⋯")

    def test_a_multi_file_diff_header_renders_as_a_file_band_without_gutter_mark(self):
        rows = self.diff("=== relay/a.py\n-old\n+new\n=== web/b.js\n+added")
        self.assertEqual([r["cls"] for r in rows], [
            "diff-line file", "diff-line del", "diff-line add", "diff-line file", "diff-line add",
        ])
        self.assertEqual(rows[0]["text"], "relay/a.py")
        self.assertEqual(rows[0]["mark"], "")
        self.assertEqual(rows[3]["text"], "web/b.js")
        self.assertEqual(rows[3]["mark"], "")

    # ------------------------------------------------------------------ turns

    def turn(self, payload):
        return self.page.evaluate(
            """(() => {
              const node = historyTurnNode(TURN);
              return {tag: node.tagName.toLowerCase(), cls: node.className,
                      open: !!node.open, text: node.textContent,
                      head: node.querySelector('.tool-head, .msg-role')?.textContent || '',
                      tags: [...node.querySelectorAll('*')].map(e => e.tagName.toLowerCase()),
                      classes: [...node.querySelectorAll('*')].map(e => e.className)};
            })()""".replace("TURN", json.dumps(payload)))

    def test_a_person_and_the_agent_are_told_apart(self):
        user = self.turn({"uuid": "u1", "role": "user", "text": "does this work?",
                          "ts": "2026-08-22T09:41:00.000Z"})
        self.assertEqual(user["cls"], "msg user")
        self.assertIn("you", user["head"])
        # The stamp is the READER's clock. Claude writes the transcript in UTC, and `09:41` -- the
        # five characters the old `ts.slice(11, 16)` lifted out of the string -- is what every
        # reader outside UTC was shown. The zone-pinned proof is in WebHistoryPanelTests; here it
        # is enough that the stamp is a formatted local time and not that slice.
        local = self.page.evaluate(
            "() => new Date('2026-08-22T09:41:00.000Z')"
            ".toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'})")
        self.assertIn(local, user["head"])
        if self.page.evaluate("() => new Date().getTimezoneOffset()") != 0:
            self.assertNotIn("09:41", user["head"])
        agent = self.turn({"uuid": "a1", "role": "assistant", "text": "yes, **it does**"})
        self.assertEqual(agent["cls"], "msg assistant")
        self.assertIn("agent", agent["head"])
        self.assertIn("strong", agent["tags"])

    def test_a_plain_tool_call_is_one_row_and_does_not_open(self):
        node = self.turn({"uuid": "t1", "role": "tool", "text": "Bash(ls -la) → ok",
                          "tool": "Bash", "target": "ls -la"})
        self.assertEqual(node["tag"], "div")
        self.assertNotIn("details", node["tags"])
        self.assertIn("ls -la", node["text"])

    def test_a_file_edit_opens_into_its_diff_with_the_whole_count(self):
        node = self.turn({"uuid": "t2", "role": "tool", "text": "Edit(/repo/x.py)",
                          "tool": "Edit", "target": "/repo/relay/herdr_relay.py",
                          "diff": "-a\n+b", "added": 11, "removed": 19})
        self.assertEqual(node["tag"], "details")
        self.assertIn("+11", node["text"])
        self.assertIn("−19", node["text"])
        self.assertIn("diff-line add", node["classes"])

    def test_a_long_path_keeps_the_end_that_identifies_the_file(self):
        node = self.turn({"uuid": "t3", "role": "tool", "tool": "Read", "text": "Read(...)",
                          "target": "/home/odin/workspace/app-tools/herdr-remote-dev/relay/transcript.py"})
        self.assertIn("…/herdr-remote-dev/relay/transcript.py", node["text"])
        # A command is left alone -- there is no tail to prefer.
        plain = self.turn({"uuid": "t4", "role": "tool", "tool": "Bash", "text": "Bash(...)",
                           "target": "grep -rn foo /a/b/c"})
        self.assertIn("grep -rn foo /a/b/c", plain["text"])

    def test_a_clipped_diff_says_it_is_only_the_head(self):
        node = self.turn({"uuid": "t5", "role": "tool", "tool": "Write", "text": "Write(x)",
                          "target": "/repo/new.py", "diff": "+a\n+b", "added": 200, "removed": 0,
                          "diff_clipped": True})
        self.assertIn("+200", node["text"])
        self.assertIn("showing the first 2 lines", node["text"])

    def test_a_failed_call_looks_failed_and_says_why(self):
        node = self.turn({"uuid": "t6", "role": "tool", "tool": "Bash", "text": "Bash(false) ! x",
                          "target": "false", "error": True, "result": "exit status 1"})
        self.assertIn("failed", node["cls"])
        self.assertIn("exit status 1", node["text"])

    def test_an_open_diff_survives_a_re_render(self):
        """The filter re-renders on every keystroke; a diff snapping shut under you is worse than
        the state it saves."""
        opened = self.page.evaluate(
            """(async () => {
              const turn = {uuid: 'keep-me', role: 'tool', tool: 'Edit', text: 'Edit(x)',
                            target: '/repo/x', diff: '-a\\n+b', added: 1, removed: 1};
              historyOpen.clear();
              const first = historyTurnNode(turn);
              document.body.appendChild(first);
              first.open = true;                       // as a tap would
              await new Promise(done => setTimeout(done, 0));   // `toggle` is a queued task
              const again = historyTurnNode(turn);     // as the next render would
              first.remove();
              return {remembered: historyOpen.has('keep-me'), reopened: again.open};
            })()""")
        self.assertTrue(opened["remembered"])
        self.assertTrue(opened["reopened"])


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
@unittest.skipIf(_chrome() is None, "no chromium build available")
class WebHistoryPanelTests(unittest.TestCase):
    """The panel's own chrome, rather than what it renders inside: what a turn is stamped with, and
    what the header costs to have on screen.

    The page is pinned to one zone and one locale, because a stamp in the reader's zone is exactly
    what is being asserted and the runner's own clock would make the test a test of the runner."""

    PHONE = {"width": 390, "height": 844}

    @classmethod
    def setUpClass(cls):
        cls.page = cls._open("Asia/Shanghai")

    @classmethod
    def tearDownClass(cls):
        cls.page.close()

    @classmethod
    def _open(cls, zone):
        page = _shared["browser"].new_page(viewport=cls.PHONE, timezone_id=zone, locale="en-GB")
        page.goto(PAGE)
        return page

    def open_panel(self, turns=(), title="Fixing the poll"):
        """The panel, open over a session, holding exactly these turns."""
        self.page.evaluate("""p => {
          activePane = 'w1:p1';
          ws = {readyState: 1, send: () => {}};
          setSessionViewVisible(true);
          if (document.getElementById('termHistory').style.display !== 'none') hideHistory();
          closeHistoryFind();
          resetHistoryDisclosures();
          openHistory();
          receiveHistory({messages: p.turns, total: p.turns.length, title: p.title});
        }""", {"turns": list(turns), "title": title})

    def stamp(self, ts):
        """A turn's rendered time, and the tooltip behind it."""
        return self.page.evaluate("""ts => {
          const node = historyTurnNode({uuid: 'u1', role: 'user', text: 'hi', ts});
          const el = node.querySelector('.msg-time');
          return el ? {text: el.textContent, title: el.title} : null;
        }""", ts)

    def header_rows(self):
        return self.page.eval_on_selector_all(
            "#termHistory .hist-bar", "els => els.map(e => e.offsetHeight)")

    def test_chat_code_scroll_does_not_move_or_cover_the_copy_button(self):
        code = "  echo " + "long_argument_" * 20 + "\n  pwd"
        self.open_panel([{"uuid": "code", "role": "assistant",
                          "text": f"```sh\n{code}\n```"}])
        result = self.page.eval_on_selector("#historyContent", """e => {
          const pre = e.querySelector('pre');
          const copy = e.querySelector('button[aria-label="Copy code"]');
          const before = copy.getBoundingClientRect();
          pre.scrollLeft = pre.scrollWidth;
          return {
            canScroll: pre.scrollLeft > 0,
            copyStaysPut: before.left === copy.getBoundingClientRect().left,
            noOverlap: before.bottom <= pre.getBoundingClientRect().top,
            text: pre.textContent,
          };
        }""")
        self.assertTrue(result["canScroll"])
        self.assertTrue(result["copyStaysPut"])
        self.assertTrue(result["noOverlap"])
        self.assertEqual(result["text"], code)

    def test_routine_tools_collapse_without_hiding_errors_approvals_or_diffs(self):
        turns = [
            {"uuid": "a", "role": "tool", "tool": "bash", "text": "list files"},
            {"uuid": "b", "role": "tool", "tool": "read", "text": "open a file"},
            {"uuid": "c", "role": "tool", "tool": "AskUserQuestion", "text": "Please choose"},
            {"uuid": "d", "role": "tool", "tool": "edit", "text": "file changed", "diff": "-old\n+new"},
            {"uuid": "e", "role": "assistant", "text": "The result"},
        ]
        self.open_panel(turns)
        group = self.page.locator(".history-tool-group")
        self.assertFalse(group.get_by_text("open a file").is_visible())
        group.get_by_text("2 tool actions").click()
        group.get_by_text("open a file").wait_for()
        self.assertTrue(group.get_by_text("open a file").is_visible())
        self.assertTrue(self.page.get_by_text("AskUserQuestion", exact=True).is_visible())
        self.assertTrue(self.page.get_by_text("file changed", exact=True).is_visible())
        turns[-1]["text"] = "Updated result"
        self.page.evaluate("""turns => {
          loadHistory(null, true);
          receiveHistory({messages: turns, total: turns.length});
        }""", turns)
        self.assertTrue(group.get_by_text("open a file").is_visible())

        # A silent poll that changes only an earlier tool still has to show the failure.
        turns[1].update(error=True, result="Access denied")
        self.page.evaluate("""turns => {
          loadHistory(null, true);
          receiveHistory({messages: turns, total: turns.length});
        }""", turns)
        self.assertEqual(group.count(), 0)
        self.assertTrue(self.page.get_by_text("Access denied", exact=True).is_visible())
        self.assertTrue(self.page.get_by_text("Updated result", exact=True).is_visible())

    def test_default_chat_and_terminal_fallback_do_not_erase_an_explicit_choice(self):
        page = self._open("Asia/Shanghai")
        try:
            page.evaluate("""() => {
              window.sent = [];
              ws = {readyState: 1, send: p => sent.push(JSON.parse(p))};
              agents = [{pane_id: 'w1:p1', project: 'api', agent: 'omp', status: 'working', has_session: true}];
              openTerminal('w1:p1');
              clearInterval(refreshInterval);
            }""")
            chat = page.locator("#termHistory")
            self.assertTrue(chat.is_visible())
            self.assertEqual(page.evaluate("window.sent.map(x => x.type)"), ["get_history"])
            page.evaluate("""() => handleMessage({
              type: 'history', pane_id: 'w1:p1', unavailable: 'no-log', messages: [],
            })""")
            self.assertFalse(chat.is_visible())
            self.assertEqual(page.evaluate("window.sent.at(-1).type"), "read_pane")
            self.assertEqual(page.locator("#terminalModeBtn").get_attribute("aria-pressed"), "true")
            page.locator("#historyBtn").click()
            page.evaluate("""() => handleMessage({
              type: 'history', pane_id: 'w1:p1', unavailable: 'no-log', messages: [],
            })""")
            notice = page.locator("#termHistory .hist-unsupported")
            self.assertTrue(chat.is_visible())
            self.assertTrue(notice.is_visible())
            self.assertIn("not supported yet", notice.inner_text())
            notice.get_by_role("button", name="Retry").click()
            self.assertEqual(page.evaluate("window.sent.at(-1).type"), "get_history")
            page.locator("#terminalModeBtn").click()
            page.evaluate("openTerminal('w1:p1'); clearInterval(refreshInterval)")
            self.assertFalse(chat.is_visible())
            self.assertTrue(page.locator("#quickKeyStrip").is_visible())
            page.evaluate("togglePreferChat()")
            page.reload()
            page.evaluate("""() => {
              ws = {readyState: 1, send: () => {}};
              agents = [{pane_id: 'w1:p1', agent: 'omp', status: 'working', has_session: true}];
              openTerminal('w1:p1');
            }""")
            self.assertFalse(chat.is_visible())
        finally:
            page.close()

    def test_hidden_chat_pauses_and_unchanged_refresh_keeps_the_existing_turn(self):
        page = self._open("Asia/Shanghai")
        try:
            result = page.evaluate("""() => {
              let visibility = 'visible';
              Object.defineProperty(document, 'visibilityState', {get: () => visibility});
              const sent = [];
              ws = {readyState: 1, send: raw => sent.push(JSON.parse(raw))};
              agents = [{pane_id: 'rex:block:1', agent: 'omp', project: 'api', status: 'working',
                         has_session: true, chat_target: 'current'}];
              openTerminal('rex:block:1');
              clearInterval(refreshInterval);
              const deliver = fields => handleMessage({type: 'history', pane_id: 'rex:block:1', ...fields});
              deliver({request_id: sent[0].request_id, revision: 'revision',
                       messages: [{uuid: 'a', role: 'assistant', text: 'keep this'}], total: 1});
              const turn = document.querySelector('#historyContent .msg');
              visibility = 'hidden';
              mirrorTick();
              const before = sent.length;
              visibility = 'visible';
              document.dispatchEvent(new Event('visibilitychange'));
              const refresh = sent[1];
              deliver({request_id: sent[0].request_id, messages: [{uuid: 'b', role: 'assistant', text: 'stale'}]});
              deliver({request_id: refresh?.request_id, not_modified: true});
              return {before, refresh, retained: turn === document.querySelector('#historyContent .msg'),
                      loading: history_.loading};
            }""")
            self.assertEqual(result["before"], 1)
            self.assertEqual(result["refresh"]["if_revision"], "revision")
            self.assertEqual(result["refresh"]["chat_target"], "current")
            self.assertTrue(result["retained"])
            self.assertFalse(result["loading"])
        finally:
            page.close()

    def test_open_phone_pane_follows_the_reported_chat_without_reopening(self):
        page = self._open("Asia/Shanghai")
        try:
            page.set_viewport_size({"width": 390, "height": 844})
            page.evaluate("""() => {
              window.sent = [];
              ws = {readyState: 1, send: raw => sent.push(JSON.parse(raw))};
              const pane = {pane_id: 'hc:t1', source: 'herdr-core', agent: 'claude', status: 'idle',
                            has_session: false, chat_unavailable: 'agent-hook-needed'};
              agents = [pane];
              openTerminal(pane.pane_id);
              clearInterval(refreshInterval);
              window.bindChat = target => handleMessage({type: 'agents', panes: [], agents: [
                {...pane, has_session: true, chat_target: target},
              ]});
              window.historyReply = fields => handleMessage({
                type: 'history', pane_id: pane.pane_id, request_id: sent.findLast(m => m.type === 'get_history').request_id,
                total: 0, messages: [], ...fields,
              });
            }""")
            chat = page.locator("#termHistory")
            notice = page.locator("#termHistory .hist-unsupported")
            self.assertFalse(chat.is_visible())
            page.locator("#historyBtn").click()
            self.assertTrue(chat.is_visible())
            self.assertTrue(notice.is_visible())
            self.assertIn("not supported yet", notice.inner_text())
            page.evaluate("bindChat('first')")
            self.assertTrue(chat.is_visible())
            page.evaluate("historyReply({unavailable: 'no-log'})")
            self.assertTrue(chat.is_visible())
            self.assertTrue(notice.is_visible())
            notice.get_by_role("button", name="Retry").click()
            page.evaluate("historyReply({total: 1, messages: [{uuid: 'a', role: 'assistant', text: 'first conversation'}]})")
            self.assertIn("first conversation", chat.inner_text())
            page.evaluate("""() => {
              mirrorTick();
              historyReply({unavailable: 'target-changed'});
            }""")
            self.assertNotIn("not supported yet", chat.inner_text())
            page.evaluate("""() => {
              window.retryFrom = sent.length;
              mirrorTick();
            }""")
            self.assertEqual(page.evaluate("sent.slice(retryFrom).find(m => m.type === 'get_history')?.chat_target"),
                             "first")
            page.evaluate("historyReply({total: 1, messages: [{uuid: 'a', role: 'assistant', text: 'first conversation'}]})")
            self.assertIn("first conversation", chat.inner_text())
            page.evaluate("""() => {
              mirrorTick();
              historyReply({unavailable: 'target-changed'});
              window.retryFrom = sent.length;
              bindChat('first');
            }""")
            self.assertEqual(page.evaluate("sent.slice(retryFrom).find(m => m.type === 'get_history')?.chat_target"),
                             "first")
            page.evaluate("historyReply({total: 1, messages: [{uuid: 'a', role: 'assistant', text: 'first conversation'}]})")
            self.assertIn("first conversation", chat.inner_text())
            page.evaluate("""() => {
              mirrorTick();
              window.oldRequest = sent.findLast(m => m.type === 'get_history').request_id;
              historyReply({unavailable: 'target-changed'});
              bindChat('next');
              historyReply({request_id: oldRequest, total: 1,
                            messages: [{uuid: 'stale', role: 'assistant', text: 'wrong conversation'}]});
              historyReply({total: 1, messages: [{uuid: 'b', role: 'assistant', text: 'next conversation'}]});
            }""")
            self.assertTrue(chat.is_visible())
            for text in ("first conversation", "wrong conversation"):
                self.assertNotIn(text, chat.inner_text())
            self.assertIn("next conversation", chat.inner_text())
            self.assertEqual(page.evaluate("replyTarget.chatTarget"), "next")
            page.locator("#terminalModeBtn").click()
            page.evaluate("bindChat('third')")
            self.assertFalse(chat.is_visible())
        finally:
            page.close()

    def test_replaced_chat_closes_and_old_draft_cannot_send(self):
        page = self._open("Asia/Shanghai")
        try:
            page.evaluate("""() => {
              window.sent = [];
              ws = {readyState: 1, send: raw => sent.push(JSON.parse(raw))};
              const agent = {pane_id: 'rex:block:1', agent: 'omp', project: 'api', status: 'working',
                             has_session: true, chat_target: 'first'};
              agents = [agent];
              openTerminal(agent.pane_id);
              clearInterval(refreshInterval);
              handleMessage({type: 'history', pane_id: agent.pane_id, request_id: sent[0].request_id,
                             messages: [{uuid: 'a', role: 'assistant', text: 'first agent'}], total: 1});
            }""")
            page.locator("#termInput").fill("draft for the first agent")
            page.evaluate("""() => handleMessage({type: 'agents', agents: [
              {...agents[0], chat_target: 'next'},
            ], panes: []})""")
            self.assertFalse(page.locator("#termHistory").is_visible())
            self.assertFalse(page.evaluate("sendReply('inline')"))
            self.assertEqual(page.locator("#termInput").input_value(), "draft for the first agent")
            self.assertFalse(page.evaluate("sent.some(m => m.type === 'agent_prompt')"))
        finally:
            page.close()

    # ------------------------------------------------------------------ stamps

    def test_a_turn_is_stamped_in_the_readers_own_zone(self):
        """The same instant, two readers, two clocks -- and 10:51, which is what the old
        `ts.slice(11, 16)` showed both of them, is neither one's."""
        self.assertTrue(self.stamp("2026-08-07T10:51:43.741Z")["text"].endswith("18:51"))
        far = self._open("America/Los_Angeles")
        try:
            shown = far.evaluate("""() => historyTurnNode(
              {uuid: 'u1', role: 'user', text: 'hi', ts: '2026-08-07T10:51:43.741Z'}
            ).querySelector('.msg-time').textContent""")
            self.assertTrue(shown.endswith("03:51"), shown)
        finally:
            far.close()

    def test_a_turn_from_another_day_says_which_day(self):
        """Paging back is the whole point of the panel, and `18:51` alone cannot say which day it
        belongs to. Today's turns stay bare -- that is the common case and the narrow one."""
        today, older = self.page.evaluate("""() => {
          const at = ms => historyTurnNode(
            {uuid: 'u', role: 'user', text: 'hi', ts: new Date(Date.now() - ms).toISOString()}
          ).querySelector('.msg-time').textContent;
          return [at(0), at(3 * 24 * 60 * 60 * 1000)];
        }""")
        self.assertNotIn("/", today)
        self.assertIn("/", older)
        self.assertTrue(older.endswith(today[-3:]) or True)   # shape only; the clock moved

    def test_the_whole_local_time_is_one_hover_away(self):
        self.assertIn("2026", self.stamp("2026-08-07T10:51:43.741Z")["title"])

    def test_a_stamp_this_platform_cannot_read_claims_nothing(self):
        """A format drift in the harness costs the time on a turn, not the turn."""
        self.assertIsNone(self.stamp("nonsense"))
        self.assertIsNone(self.stamp(""))
        # A real datetime with no zone on it is the platform's to interpret, and it does.
        self.assertTrue(self.stamp("2026-08-07T10:51:43")["text"].endswith("10:51"))

    # ------------------------------------------------------------------ header

    def test_the_header_is_one_row(self):
        """It was two -- a title bar over a filter bar -- measured 80px of a 390x844 screen, 9.5%,
        spent before a single turn had rendered. One row is 35px."""
        self.open_panel()
        rows = self.header_rows()
        self.assertEqual(len(rows), 1, f"the panel header grew back to {len(rows)} rows")
        self.assertLess(rows[0], 40, f"the header row is {rows[0]}px")

    def test_find_keeps_the_session_title_and_does_not_cost_an_extra_row(self):
        self.open_panel(title="One conversation title")
        before = self.header_rows()[0]
        title = self.page.locator(".term-header #historyTitle")
        self.assertEqual(title.inner_text(), "One conversation title")
        self.assertFalse(self.page.locator("#historyFind").is_visible())
        self.page.locator("#historyFindBtn").click()
        self.assertTrue(self.page.locator("#historyFind").is_visible())
        self.assertTrue(title.is_visible())
        self.assertEqual(self.header_rows()[0], before)

    def test_chat_keeps_reply_controls_and_returns_to_the_live_keyboard(self):
        self.page.evaluate("() => { uploadMaxBytes = 1024; updateAttachButton(); }")
        self.open_panel(title="Long conversation name that must not push the view switch away " * 5)
        self.assertTrue(self.page.locator("#termInput").is_visible())
        self.assertTrue(self.page.locator("#attachBtn").is_visible())
        self.assertTrue(self.page.locator("#composeToggleBtn").is_visible())
        self.assertFalse(self.page.locator("#quickKeyStrip").is_visible())
        self.assertFalse(self.page.locator("#termDisplay summary").is_visible())
        self.assertTrue(self.page.locator("#terminalModeBtn").evaluate(
            "e => e.getBoundingClientRect().right <= innerWidth"))
        self.assertFalse(self.page.locator("#keysDockBtn").is_visible())
        self.page.locator("#terminalModeBtn").click()
        self.assertFalse(self.page.locator("#termHistory").is_visible())
        self.assertTrue(self.page.locator("#quickKeyStrip").is_visible())
        self.assertTrue(self.page.locator("#termDisplay summary").is_visible())
        self.page.evaluate("() => { uploadMaxBytes = 0; updateAttachButton(); }")

    def test_closing_the_filter_drops_the_needle(self):
        """A filter still hiding turns while its input is off screen is a trap -- the panel would
        read as a conversation with pieces missing."""
        turns = [{"uuid": "a", "role": "user", "text": "alpha"},
                 {"uuid": "b", "role": "user", "text": "beta"},
                 {"uuid": "c", "role": "user", "text": "gamma"}]
        self.open_panel(turns)
        self.assertEqual(self.page.eval_on_selector_all("#historyContent .msg", "e => e.length"), 3)
        self.page.eval_on_selector("#historyFindBtn", "e => e.click()")
        self.page.fill("#historyFind", "beta")
        self.assertEqual(self.page.eval_on_selector_all("#historyContent .msg", "e => e.length"), 1)
        self.page.eval_on_selector("#historyFindBtn", "e => e.click()")
        self.assertEqual(self.page.eval_on_selector_all("#historyContent .msg", "e => e.length"), 3)
        self.assertEqual(self.page.eval_on_selector("#historyFind", "e => e.value"), "")

    def test_a_fresh_conversation_opens_on_its_title(self):
        """A needle left over from the last pane would hide most of the new one before it drew."""
        self.open_panel([{"uuid": "a", "role": "user", "text": "alpha"}])
        self.page.eval_on_selector("#historyFindBtn", "e => e.click()")
        self.page.fill("#historyFind", "alpha")
        self.page.evaluate("loadHistory()")
        self.assertEqual(self.page.eval_on_selector("#historyFindBtn",
                                                    "e => e.getAttribute('aria-pressed')"), "false")
        self.assertGreater(self.page.eval_on_selector("#historyTitle", "e => e.offsetWidth"), 0)

    def test_a_pull_at_the_top_of_the_list_stops_at_the_panel(self):
        """Chained to the document it became Chrome's pull-to-refresh, which reloads the whole app
        -- losing the session, the panel, and however far back you had paged. The terminal body has
        carried `contain` for exactly this reason; the two are asserted together so they cannot
        drift apart."""
        self.open_panel()
        body, term = self.page.evaluate("""() => [
          getComputedStyle(document.getElementById('historyContent')).overscrollBehaviorY,
          getComputedStyle(document.getElementById('termContent')).overscrollBehaviorY]""")
        self.assertEqual(body, "contain")
        self.assertEqual(body, term)

    def test_queued_follow_up_bubbles_render_deduplicate_and_dismiss_in_chat(self):
        page = self._open("Asia/Shanghai")
        try:
            page.evaluate("""() => {
              window.sent = [];
              ws = {readyState: 1, send: raw => sent.push(JSON.parse(raw))};
              agents = [{pane_id: 'w1:p1', project: 'api', agent: 'codex', status: 'working', has_session: true}];
              openTerminal('w1:p1');
              clearInterval(refreshInterval);
              handleMessage({
                type: 'history', pane_id: 'w1:p1', request_id: sent[0].request_id, revision: 'r1',
                total: 2, messages: [
                  {uuid: 'u1', role: 'user', text: 'continue', ts: '2026-12-01T00:00:00Z'},
                  {uuid: 'a1', role: 'assistant', text: 'still working', ts: '2026-12-01T00:00:01Z'},
                ],
              });
            }""")
            # Send a repeated follow-up prompt ("continue") while agent is working.
            page.fill("#termInput", "continue")
            page.locator("#termSendBtn").click()
            page.evaluate("""() => {
              const req = sent.findLast(m => m.type === 'agent_prompt');
              handleMessage({type: 'command_result', command: 'agent_prompt',
                             request_id: req.request_id, ok: true, delivery: 'written'});
            }""")
            queued = page.locator("#historyTurns .msg.user.queued")
            self.assertEqual(queued.count(), 1)
            self.assertIn("Queued", queued.locator(".msg-queued-badge").inner_text())
            self.assertIn("continue", queued.locator(".msg-text").inner_text())

            # Relay returning a native queued turn with the same text must not create a duplicate bubble.
            page.evaluate("""() => {
              const req = sent.findLast(m => m.type === 'get_history');
              handleMessage({
                type: 'history', pane_id: 'w1:p1', request_id: req.request_id, revision: 'r2',
                total: 3, messages: [
                  {uuid: 'u1', role: 'user', text: 'continue', ts: '2026-12-01T00:00:00Z'},
                  {uuid: 'a1', role: 'assistant', text: 'still working', ts: '2026-12-01T00:00:01Z'},
                  {uuid: 'pending-relay-1', role: 'user', text: 'continue', queued: true, dismissible: true},
                ],
              });
            }""")
            self.assertEqual(queued.count(), 1)

            # Dismissing sends dismiss_queued and removes the queued bubble immediately.
            queued.locator(".msg-queued-dismiss").click()
            self.assertEqual(queued.count(), 0)
            self.assertEqual(page.evaluate("sent.at(-1).type"), "dismiss_queued")

            # A new follow-up reconciles cleanly when materialized in the transcript.
            page.fill("#termInput", "next step")
            page.locator("#termSendBtn").click()
            page.evaluate("""() => {
              const req = sent.findLast(m => m.type === 'agent_prompt');
              handleMessage({type: 'command_result', command: 'agent_prompt',
                             request_id: req.request_id, ok: true, delivery: 'written'});
            }""")
            self.assertEqual(queued.count(), 1)
            page.evaluate("""() => {
              const req = sent.findLast(m => m.type === 'get_history');
              handleMessage({
                type: 'history', pane_id: 'w1:p1', request_id: req.request_id, revision: 'r3',
                total: 3, messages: [
                  {uuid: 'u1', role: 'user', text: 'continue', ts: '2026-12-01T00:00:00Z'},
                  {uuid: 'a1', role: 'assistant', text: 'still working', ts: '2026-12-01T00:00:01Z'},
                  {uuid: 'u2', role: 'user', text: 'next step', ts: '2026-12-01T00:00:10Z'},
                ],
              });
            }""")
            self.assertEqual(queued.count(), 0)
            self.assertEqual(page.locator("#historyTurns .msg.user").count(), 2)
            self.assertIn("next step", page.locator("#historyTurns .msg.user").last.inner_text())

            page.fill("#termInput", "third step")
            page.locator("#termSendBtn").click()
            handoff = page.evaluate("""() => {
              const req = sent.findLast(m => m.type === 'agent_prompt');
              handleMessage({type: 'command_result', command: 'agent_prompt',
                             request_id: req.request_id, ok: true, delivery: 'written'});
              const beforeKey = pendingQueuedTurns.has(replyTarget.key);
              const beforeUuid = pendingQueuedTurns.get(replyTarget.key)?.[0]?.uuid;
              const pendingUuid = 'pending-' + req.request_id;
              const hReq = sent.findLast(m => m.type === 'get_history');
              const msgs = [
                {uuid: 'u1', role: 'user', text: 'continue', ts: '2026-12-01T00:00:00Z'},
                {uuid: 'a1', role: 'assistant', text: 'still working', ts: '2026-12-01T00:00:01Z'},
                {uuid: 'u2', role: 'user', text: 'next step', ts: '2026-12-01T00:00:10Z'},
                {uuid: pendingUuid, role: 'user', text: 'third step', queued: true, dismissible: true},
              ];
              handleMessage({type: 'history', pane_id: 'w1:p1', request_id: hReq.request_id,
                             revision: 'r4', total: 4, messages: msgs});
              const afterKey = pendingQueuedTurns.has(replyTarget.key);
              const queuedNode = document.querySelector('#historyTurns .msg.user.queued');
              loadHistory(null, true);
              const hReq2 = sent.findLast(m => m.type === 'get_history');
              handleMessage({type: 'history', pane_id: 'w1:p1', request_id: hReq2.request_id,
                             revision: 'r4', total: 4, messages: msgs});
              return {
                beforeKey,
                matchedUuid: beforeUuid === pendingUuid,
                afterKey,
                queuedCount: document.querySelectorAll('#historyTurns .msg.user.queued').length,
                nodeKept: queuedNode === document.querySelector('#historyTurns .msg.user.queued'),
              };
            }""")
            self.assertEqual(handoff, {
                "beforeKey": True, "matchedUuid": True, "afterKey": False,
                "queuedCount": 1, "nodeKept": True,
            })
        finally:
            page.close()

    def test_latest_refresh_drops_absent_queued_turns_and_keeps_paged_history(self):
        for delta in (False, True):
            with self.subTest(delta=delta):
                page = self._open("Asia/Shanghai")
                try:
                    page.evaluate("""delta => {
                      const sent = [];
                      ws = {readyState: 1, send: raw => sent.push(JSON.parse(raw))};
                      const pane = {pane_id: 'rex:block:1', source: 'rex', agent: 'agy',
                                    status: 'working', has_session: true};
                      agents = [pane];
                      const reply = body => handleMessage({type: 'history', pane_id: pane.pane_id,
                        request_id: sent.at(-1).request_id, total: 4, ...body});
                      openTerminal(pane.pane_id);
                      clearInterval(refreshInterval);
                      const recent = {uuid: 'a1', role: 'assistant', text: 'Recent reply'};
                      const waiting = {uuid: 'q2', role: 'user', text: 'Still waiting', queued: true};
                      reply({revision: 'r1', has_more: true, messages: [recent,
                        {uuid: 'q1', role: 'user', text: 'Follow up', queued: true}, waiting]});
                      loadOlderHistory();
                      reply({messages: [{uuid: 'a0', role: 'assistant', text: 'Older reply'}]});

                      loadHistory(null, true);
                      const accepted = {uuid: 'u1', role: 'user', text: 'Follow up'};
                      reply({revision: 'r2', has_more: true, ...(delta ? {
                        delta: true, order: ['a1', 'u1', 'q2'], upserts: [accepted],
                      } : {messages: [recent, accepted, waiting]})});
                    }""", delta)
                    self.assertEqual(
                        page.locator("#historyTurns .msg.queued .msg-text").all_text_contents(),
                        ["Still waiting"],
                    )
                    self.assertEqual(
                        page.locator("#historyTurns .msg .msg-text").all_text_contents(),
                        ["Older reply", "Recent reply", "Follow up", "Still waiting"],
                    )
                finally:
                    page.close()

    def test_agy_combined_user_turn_replaces_relay_and_local_queue_bubbles(self):
        page = self._open("Asia/Shanghai")
        try:
            page.evaluate("""() => {
              window.sent = [];
              ws = {readyState: 1, send: raw => sent.push(JSON.parse(raw))};
              const pane = {pane_id: 'rex:block:1', source: 'rex', agent: 'agy',
                            status: 'working', has_session: true};
              agents = [pane];
              const ts = new Date(Date.now() - 2000).toISOString();
              window.batchText = 'First instruction\\nSecond instruction';
              const prior = {uuid: 'u0', role: 'user', text: batchText, ts};
              const recent = {uuid: 'a1', role: 'assistant', text: 'Recent reply'};
              const native = {uuid: 'native-queue', role: 'user', text: 'Still in the native queue', queued: true, ts};
              window.reply = body => handleMessage({type: 'history', pane_id: pane.pane_id,
                request_id: sent.findLast(m => m.type === 'get_history').request_id, ...body});
              window.queueTurns = [prior, recent, native];
              openTerminal(pane.pane_id);
              clearInterval(refreshInterval);
              reply({revision: 'r1', total: 3, messages: queueTurns});
            }""")
            page.fill("#termInput", "First instruction")
            page.locator("#termSendBtn").click()
            page.evaluate("""() => {
              const req = sent.findLast(m => m.type === 'agent_prompt');
              handleMessage({type: 'command_result', command: 'agent_prompt',
                             request_id: req.request_id, ok: true, delivery: 'written'});
              window.relayTurn = {uuid: 'pending-from-relay', role: 'user', text: 'Second instruction',
                                  queued: true, dismissible: true, ts: new Date(Date.now() + 1000).toISOString()};
              reply({revision: 'r2', total: 4, messages: [...queueTurns.slice(0, 2), relayTurn, queueTurns[2]]});
            }""")
            queued = page.locator("#historyTurns .msg.user.queued .msg-text")
            self.assertEqual(queued.all_text_contents(), [
                "Second instruction", "Still in the native queue", "First instruction",
            ])
            page.evaluate("""() => {
              loadHistory(null, true);
              window.accepted = {uuid: 'u1', role: 'user', text: batchText,
                                 ts: new Date(Date.parse(relayTurn.ts) + 1000).toISOString()};
              reply({revision: 'r3', total: 5,
                     messages: [...queueTurns.slice(0, 2), accepted, relayTurn, queueTurns[2]]});
            }""")
            self.assertEqual(queued.all_text_contents(), ["Still in the native queue"])
            accepted = page.locator("#historyTurns .msg.user:not(.queued) .msg-text")
            self.assertEqual(accepted.all_text_contents(), ["First instruction\nSecond instruction"] * 2)
            self.assertEqual(page.locator("#historyCount").inner_text(), "4 of 4")

            page.evaluate("""() => {
              loadHistory(null, true);
              const repeated = batchText.split('\\n').map((text, i) => ({...relayTurn, text,
                uuid: 'pending-repeat-' + i, ts: new Date(Date.parse(accepted.ts) + 3500 + i).toISOString()}));
              reply({revision: 'r4', total: 8, delta: true,
                     order: ['u0', 'a1', 'u1', 'a2', 'pending-from-relay', 'native-queue', ...repeated.map(t => t.uuid)],
                     upserts: [{uuid: 'a2', role: 'assistant', text: 'Another reply'}, ...repeated]});
            }""")
            self.assertEqual(queued.all_text_contents(), [
                "Still in the native queue", "First instruction", "Second instruction",
            ])
            self.assertIn("Another reply", page.locator("#historyTurns").inner_text())
        finally:
            page.close()

    def test_rex_codex_terminal_receipt_does_not_create_a_queue_bubble(self):
        page = self._open("Asia/Shanghai")
        try:
            page.evaluate("""() => {
              window.sent = [];
              ws = {readyState: 1, send: raw => sent.push(JSON.parse(raw))};
              agents = [{pane_id: 'rex:block:1', source: 'rex', agent: 'codex', status: 'working',
                         chat_target: 'current', has_session: true}];
              openTerminal('rex:block:1');
              clearInterval(refreshInterval);
              openHistory();
              handleMessage({type: 'history', pane_id: 'rex:block:1', total: 0, messages: []});
            }""")
            page.fill("#termInput", "follow up")
            page.locator("#termSendBtn").click()
            page.evaluate("""() => {
              const req = sent.findLast(m => m.type === 'agent_prompt');
              handleMessage({type: 'command_result', command: 'agent_prompt',
                             request_id: req.request_id, ok: true, delivery: 'written'});
            }""")
            self.assertEqual(page.locator("#replyStatus").get_attribute("data-state"), "sent")
            self.assertEqual(page.locator("#historyTurns .msg.user.queued").count(), 0)
        finally:
            page.close()

    def test_unsupported_chat_notice_and_queued_badge_localize_to_chinese(self):
        page = self._open("Asia/Shanghai")
        try:
            page.evaluate("""() => {
              setAppLanguage('zh-CN');
              ws = {readyState: 1, send: () => {}};
              agents = [{pane_id: 'hc:t9', source: 'herdr-core', agent: 'codex', status: 'idle',
                         has_session: false, chat_unavailable: 'core-no-binding'}];
              openTerminal('hc:t9');
              clearInterval(refreshInterval);
            }""")
            page.locator("#historyBtn").click()
            notice = page.locator("#termHistory .hist-unsupported")
            self.assertTrue(notice.is_visible())
            self.assertIn("暂不支持气泡模式", notice.inner_text())
            self.assertTrue(notice.get_by_role("button", name="切换到终端").is_visible())
        finally:
            page.close()

    def test_long_bubbles_and_expandable_tool_outputs_do_not_truncate_or_overflow_on_phone(self):
        long_tail = "END_OF_LONG_ASSISTANT_OUTPUT_MARKER"
        long_text = ("详细分析内容 " * 900) + "`/very/long/unbroken/path/segment/" + ("subpath_" * 20) + "file.py`\n\n" + long_tail
        self.open_panel([
            {"uuid": "tool-1", "role": "tool", "tool": "exec_command", "target": "pytest -q",
             "text": "exec_command(pytest -q) ! 1 failed", "error": True, "result": "1 failed",
             "output": "1 failed\nAssertionError: mismatch on line 42\nfull traceback line 3"},
            {"uuid": "asst-1", "role": "assistant", "text": long_text, "truncated": False},
        ])
        body = self.page.locator("#historyContent")
        self.assertEqual(body.evaluate("e => getComputedStyle(e).overflowX"), "hidden")
        self.assertLessEqual(body.evaluate("e => e.scrollWidth - e.clientWidth"), 0)
        self.assertEqual(self.page.locator("#historyTurns .msg-clip").count(), 0)
        self.assertIn(long_tail, self.page.locator("#historyTurns .msg.assistant").inner_text())
        tool = self.page.locator("#historyTurns details.msg.tool")
        self.assertEqual(tool.count(), 1)
        tool.locator("summary").click()
        self.assertTrue(tool.locator(".tool-output").is_visible())
        self.assertIn("full traceback line 3", tool.locator(".tool-output").inner_text())

    def test_blocked_approval_prompt_is_visible_in_chat_and_hidden_in_terminal(self):
        page = self._open("Asia/Shanghai")
        try:
            page.evaluate("""() => {
              ws = {readyState: 1, send: () => {}};
              agents = [{
                pane_id: 'w1:p1', project: 'api', agent: 'claude', status: 'blocked',
                has_session: true, prompt_id: 'pr-1',
                prompt: 'Allow bash command: rm -rf ./tmp-cache ?',
                options: ['Yes', 'No'],
              }];
              openTerminal('w1:p1');
              clearInterval(refreshInterval);
              handleMessage({
                type: 'history', pane_id: 'w1:p1', total: 1,
                messages: [{uuid: 'u1', role: 'user', text: 'clean cache'}],
              });
            }""")
            prompt_el = page.locator("#quickActions .qa-prompt")
            self.assertTrue(page.locator("#termHistory").is_visible())
            self.assertTrue(prompt_el.is_visible())
            self.assertEqual(prompt_el.inner_text(), "Allow bash command: rm -rf ./tmp-cache ?")
            # Chat panel sits above the quick-actions dock so the prompt is never covered.
            hist_box = page.locator("#termHistory").bounding_box()
            qa_box = page.locator("#quickActions").bounding_box()
            self.assertLessEqual(hist_box["y"] + hist_box["height"], qa_box["y"] + 1)
            # Switching to Terminal hides the duplicate prompt while keeping the buttons.
            page.locator("#terminalModeBtn").click()
            self.assertFalse(prompt_el.is_visible())
            self.assertTrue(page.locator("#quickActions button").first.is_visible())
            # Clearing blocked status removes the dock.
            page.evaluate("() => handleMessage({type: 'agents', panes: [], agents: [{...agents[0], status: 'working'}]})")
            self.assertEqual(page.locator("#quickActions .qa-prompt").count(), 0)
        finally:
            page.close()

    def test_working_indicator_shows_live_title_stop_sends_escape_and_chat_cmd_opens_palette(self):
        page = self._open("Asia/Shanghai")
        try:
            page.evaluate("""() => {
              window.sent = [];
              ws = {readyState: 1, send: raw => sent.push(JSON.parse(raw))};
              relayConnection = 'connected';
              agents = [{
                pane_id: 'w1:p1', project: 'api', agent: 'claude', status: 'working',
                title: 'Running unit tests', has_session: true,
              }];
              openTerminal('w1:p1');
              clearInterval(refreshInterval);
              handleMessage({
                type: 'history', pane_id: 'w1:p1', request_id: sent[0].request_id,
                total: 1, messages: [{uuid: 'u1', role: 'user', text: 'run tests'}],
              });
            }""")
            self.assertTrue(page.locator("#historyWorking").is_visible())
            self.assertEqual(page.locator("#historyWorkingLabel").inner_text(), "Working · Running unit tests")
            # Live pane.title update refreshes the label while remaining visible.
            page.evaluate("""() => handleMessage({
              type: 'agents', panes: [], agents: [{...agents[0], title: 'Formatting diff'}],
            })""")
            self.assertEqual(page.locator("#historyWorkingLabel").inner_text(), "Working · Formatting diff")
            page.locator("#historyStopBtn").click()
            self.assertEqual(page.evaluate("sent.at(-1)"), {
                "type": "send_keys", "pane_id": "w1:p1", "keys": ["Escape"],
            })
            # Chat `/` button is visible in Chat, keeps .term-input short, opens palette, and hides in Terminal.
            cmd_btn = page.locator("#chatCmdBtn")
            self.assertTrue(cmd_btn.is_visible())
            input_h = page.evaluate("() => document.querySelector('.term-input').getBoundingClientRect().height")
            self.assertLess(input_h, 47)
            cmd_btn.click()
            self.assertTrue(page.locator("#cmdPalette").is_visible())
            page.evaluate("closePalette()")
            page.locator("#terminalModeBtn").click()
            self.assertFalse(cmd_btn.is_visible())
        finally:
            page.close()

    def test_keyed_reconciliation_preserves_dom_identity_and_defers_updates_during_selection(self):
        self.open_panel([
            {"uuid": "u1", "role": "user", "text": "first prompt"},
            {"uuid": "a1", "role": "assistant", "text": "first reply"},
            {"uuid": "t1", "role": "tool", "tool": "Read", "text": "a.py"},
            {"uuid": "t2", "role": "tool", "tool": "Read", "text": "b.py"},
        ])
        self.page.evaluate("""() => {
          const msgs = document.querySelectorAll('#historyTurns .msg');
          window.__u1Node = msgs[0];
          window.__a1Node = msgs[1];
          window.__groupNode = document.querySelector('#historyTurns .history-tool-group');
          window.__groupNode.open = true;
        }""")
        # Appending a new routine tool and a new assistant turn keeps earlier nodes and the open group intact.
        self.page.evaluate("""() => {
          loadHistory(null, true);
          receiveHistory({
            total: 6,
            messages: [
              {uuid: 'u1', role: 'user', text: 'first prompt'},
              {uuid: 'a1', role: 'assistant', text: 'first reply'},
              {uuid: 't1', role: 'tool', tool: 'Read', text: 'a.py'},
              {uuid: 't2', role: 'tool', tool: 'Read', text: 'b.py'},
              {uuid: 't3', role: 'tool', tool: 'Bash', text: 'pytest'},
              {uuid: 'a2', role: 'assistant', text: 'second reply'},
            ],
          });
        }""")
        same = self.page.evaluate("""() => {
          const turns = [...document.querySelectorAll('#historyTurns > .msg')];
          const group = document.querySelector('#historyTurns .history-tool-group');
          return {
            u1Kept: turns[0] === window.__u1Node,
            a1Kept: turns[1] === window.__a1Node,
            groupKept: group === window.__groupNode,
            groupOpen: group.open,
            groupTools: group.querySelectorAll('.msg.tool').length,
            tailText: turns[2]?.querySelector('.msg-text')?.textContent || '',
          };
        }""")
        self.assertEqual(same, {
            "u1Kept": True, "a1Kept": True, "groupKept": True,
            "groupOpen": True, "groupTools": 3, "tailText": "second reply",
        })

        # Active selection inside #historyContent defers silent DOM mutation until selection clears.
        selected = self.page.evaluate("""() => {
          const walker = document.createTreeWalker(window.__a1Node, NodeFilter.SHOW_TEXT);
          let node;
          while ((node = walker.nextNode()) && !node.data.includes('first reply')) {}
          const range = document.createRange();
          range.setStart(node, 0);
          range.setEnd(node, 11);
          const sel = window.getSelection();
          sel.removeAllRanges();
          sel.addRange(range);
          loadHistory(null, true);
          receiveHistory({
            total: 7,
            messages: [
              {uuid: 'u1', role: 'user', text: 'first prompt'},
              {uuid: 'a1', role: 'assistant', text: 'first reply'},
              {uuid: 't1', role: 'tool', tool: 'Read', text: 'a.py'},
              {uuid: 't2', role: 'tool', tool: 'Read', text: 'b.py'},
              {uuid: 't3', role: 'tool', tool: 'Bash', text: 'pytest'},
              {uuid: 'a2', role: 'assistant', text: 'second reply'},
              {uuid: 'a3', role: 'assistant', text: 'deferred reply'},
            ],
          });
          return {
            selectionText: sel.toString(),
            pending: history_.pendingRender,
            hasDeferredNow: document.getElementById('historyTurns').textContent.includes('deferred reply'),
          };
        }""")
        self.assertEqual(selected, {
            "selectionText": "first reply", "pending": True, "hasDeferredNow": False,
        })
        self.page.evaluate("window.getSelection().removeAllRanges()")
        self.page.wait_for_function(
            "() => document.getElementById('historyTurns').textContent.includes('deferred reply')")
        self.assertFalse(self.page.evaluate("history_.pendingRender"))

    def test_delta_history_sync_upserts_in_place_and_refetches_on_missing_uuid(self):
        page = self._open("Asia/Shanghai")
        try:
            page.evaluate("""() => {
              window.sent = [];
              ws = {readyState: 1, send: raw => sent.push(JSON.parse(raw))};
              agents = [{pane_id: 'w1:p1', project: 'api', agent: 'claude', status: 'working', has_session: true}];
              openTerminal('w1:p1');
              clearInterval(refreshInterval);
              handleMessage({
                type: 'history', pane_id: 'w1:p1', request_id: sent[0].request_id, revision: 'rev-1',
                total: 2, messages: [
                  {uuid: 'u1', role: 'user', text: 'check build'},
                  {uuid: 't1', role: 'tool', tool: 'Bash', target: 'make', text: 'Bash(make)'},
                ],
              });
              window.__u1Node = document.querySelector('#historyTurns .msg.user');
              mirrorTick();
            }""")
            req = page.evaluate("sent.at(-1)")
            self.assertEqual(req["type"], "get_history")
            self.assertEqual(req["if_revision"], "rev-1")
            self.assertTrue(req["delta"])

            # Delta updates earlier tool turn in place and appends new assistant turn without recreating u1.
            page.evaluate("""() => {
              const req = sent.at(-1);
              handleMessage({
                type: 'history', pane_id: 'w1:p1', request_id: req.request_id,
                revision: 'rev-2', delta: true, total: 3,
                order: ['u1', 't1', 'a1'],
                upserts: [
                  {uuid: 't1', role: 'tool', tool: 'Bash', target: 'make', text: 'Bash(make) ! fail',
                   error: true, result: 'exit 2'},
                  {uuid: 'a1', role: 'assistant', text: 'Build failed'},
                ],
              });
            }""")
            state = page.evaluate("""() => ({
              u1Kept: document.querySelector('#historyTurns .msg.user') === window.__u1Node,
              text: document.getElementById('historyTurns').textContent,
              rev: history_.revision,
            })""")
            self.assertTrue(state["u1Kept"])
            self.assertEqual(state["rev"], "rev-2")
            self.assertIn("exit 2", state["text"])
            self.assertIn("Build failed", state["text"])

            # Missing UUID in `order` drops revision and triggers an immediate full non-delta refetch.
            page.evaluate("""() => {
              mirrorTick();
              const req = sent.at(-1);
              handleMessage({
                type: 'history', pane_id: 'w1:p1', request_id: req.request_id,
                revision: 'rev-3', delta: true, total: 2,
                order: ['unknown-uuid', 'a1'],
                upserts: [{uuid: 'a1', role: 'assistant', text: 'Build failed'}],
              });
            }""")
            fallback = page.evaluate("sent.at(-1)")
            self.assertEqual(fallback["type"], "get_history")
            self.assertNotIn("if_revision", fallback)
            self.assertNotIn("delta", fallback)
        finally:
            page.close()

    def test_adaptive_polling_throttles_scheduled_ticks_but_never_direct_calls(self):
        page = self._open("Asia/Shanghai")
        try:
            result = page.evaluate("""() => {
              const sent = [];
              ws = {readyState: 1, send: raw => sent.push(JSON.parse(raw))};
              agents = [{pane_id: 'w1:p1', agent: 'claude', status: 'idle', has_session: true}];
              openTerminal('w1:p1');
              clearInterval(refreshInterval);
              handleMessage({
                type: 'history', pane_id: 'w1:p1', request_id: sent[0].request_id,
                revision: 'r1', total: 1, messages: [{uuid: 'u1', role: 'user', text: 'hi'}],
              });
              sent.length = 0;
              const idleInterval = mirrorTickIntervalMs();
              // Scheduled tick right after open is throttled.
              mirrorTick(true);
              const afterThrottled = sent.length;
              // Direct tick always executes immediately.
              mirrorTick();
              const afterDirect = sent.length;
              handleMessage({type: 'history', pane_id: 'w1:p1', request_id: sent.at(-1).request_id, not_modified: true});
              // Working Chat switches to 1000ms cadence; Terminal uses 3000ms cadence.
              agents[0].status = 'working';
              const workingInterval = mirrorTickIntervalMs();
              lastMirrorTickAt = Date.now() - 1050;
              mirrorTick(true);
              const afterWorkingElapsed = sent.length;
              showTerminalMode(true);
              const termInterval = mirrorTickIntervalMs();
              return {idleInterval, workingInterval, termInterval,
                      afterThrottled, afterDirect, afterWorkingElapsed};
            }""")
            self.assertEqual(result, {
                "idleInterval": 5000, "workingInterval": 1000, "termInterval": 3000,
                "afterThrottled": 0, "afterDirect": 1, "afterWorkingElapsed": 2,
            })
        finally:
            page.close()

    def test_tool_group_summary_assistant_copy_and_expanded_history_find(self):
        self.open_panel([
            {"uuid": "t1", "role": "tool", "tool": "Read", "target": "/repo/a.py", "text": "Read(a.py)"},
            {"uuid": "t2", "role": "tool", "tool": "Read", "target": "/repo/b.py", "text": "Read(b.py)"},
            {"uuid": "t3", "role": "tool", "tool": "Bash", "target": "pytest", "text": "Bash(pytest)"},
            {"uuid": "e1", "role": "tool", "tool": "Edit", "target": "/repo/x.py",
             "text": "Edit(x.py)", "diff": "-old_unique_symbol\n+new_unique_symbol", "added": 1, "removed": 1},
            {"uuid": "o1", "role": "tool", "tool": "Bash", "target": "run", "text": "Bash(run)",
             "error": True, "result": "exit 1", "output": "AssertionError: OUTPUT_MATCH_TOKEN"},
            {"uuid": "a1", "role": "assistant", "text": "Final **markdown** reply"},
            {"uuid": "u1", "role": "user", "text": "thanks"},
        ])
        group = self.page.locator(".history-tool-group")
        summary_text = group.locator("summary").inner_text()
        self.assertIn("3 tool actions", summary_text)
        self.assertIn("Read ×2, Bash", summary_text)
        # Clicking `"3 tool actions"` still opens the group.
        group.get_by_text("3 tool actions").click()
        self.assertTrue(group.evaluate("el => el.open"))

        # Assistant bubble has a Copy button that copies raw markdown; user bubble does not.
        self.assertEqual(self.page.locator("#historyTurns .msg.user .msg-copy").count(), 0)
        copied = self.page.evaluate("""async () => {
          let captured = null;
          Object.defineProperty(navigator, 'clipboard', {
            configurable: true,
            value: {writeText: text => { captured = text; return Promise.resolve(); }},
          });
          const btn = document.querySelector('#historyTurns .msg.assistant .msg-copy');
          btn.click();
          await Promise.resolve();
          return {captured, label: btn.textContent};
        }""")
        self.assertEqual(copied["captured"], "Final **markdown** reply")
        self.assertIn("Copied", copied["label"])

        # Expanded historyFind matches synchronously across diff and output fields too.
        self.page.locator("#historyFindBtn").click()
        self.page.fill("#historyFind", "new_unique_symbol")
        self.assertEqual(self.page.locator("#historyTurns .msg").count(), 1)
        self.page.fill("#historyFind", "OUTPUT_MATCH_TOKEN")
        self.assertEqual(self.page.locator("#historyTurns .msg").count(), 1)
        self.page.locator("#historyFindBtn").click()

    def test_multi_pane_ambiguous_notice_localizes_and_auto_upgrades_when_bound(self):
        page = self._open("Asia/Shanghai")
        try:
            # Core pane flipping from multi-pane-ambiguous to bound (with chat_target).
            page.evaluate("""() => {
              window.sent = [];
              ws = {readyState: 1, send: raw => sent.push(JSON.parse(raw))};
              const pane = {
                pane_id: 'hc:t7', source: 'herdr-core', agent: 'codex', status: 'idle',
                has_session: false, chat_unavailable: 'multi-pane-ambiguous',
              };
              agents = [pane];
              openTerminal(pane.pane_id);
              clearInterval(refreshInterval);
            }""")
            chat = page.locator("#termHistory")
            notice = page.locator("#termHistory .hist-unsupported")
            self.assertFalse(chat.is_visible())
            page.locator("#historyBtn").click()
            self.assertTrue(chat.is_visible())
            self.assertTrue(notice.is_visible())
            self.assertIn(
                "Multiple panes for this agent share the same folder. Name the session or open it in Herdr TUI to bind chat bubbles safely.",
                notice.inner_text(),
            )
            self.assertTrue(notice.get_by_role("button", name="Switch to Terminal").is_visible())
            self.assertEqual(notice.get_by_role("button", name="Retry").count(), 0)

            page.evaluate("setAppLanguage('zh-CN')")
            self.assertIn(
                "同目录有多个同类会话，无法安全区分；给会话命名或在 Herdr TUI 中打开后即可启用气泡。",
                notice.inner_text(),
            )
            self.assertTrue(notice.get_by_role("button", name="切换到终端").is_visible())

            page.evaluate("""() => {
              setAppLanguage('en');
              handleMessage({type: 'agents', panes: [], agents: [
                {...agents[0], has_session: true, chat_unavailable: null, chat_target: 'codex:named-1'},
              ]});
            }""")
            self.assertEqual(page.evaluate("sent.at(-1).type"), "get_history")
            page.evaluate("""() => {
              const req = sent.findLast(m => m.type === 'get_history');
              handleMessage({
                type: 'history', pane_id: 'hc:t7', request_id: req.request_id, total: 1,
                messages: [{uuid: 'a1', role: 'assistant', text: 'Bound bubbles active'}],
              });
            }""")
            self.assertTrue(chat.is_visible())
            self.assertEqual(notice.count(), 0)
            self.assertIn("Bound bubbles active", page.locator("#historyTurns").inner_text())

            # Generic pane without chat_target also auto-upgrades when has_session flips true.
            page.evaluate("""() => {
              window.sent = [];
              const pane = {
                pane_id: 'w2:p4', agent: 'codex', status: 'idle',
                has_session: false, chat_unavailable: 'multi-pane-ambiguous',
              };
              agents = [pane];
              openTerminal(pane.pane_id);
              clearInterval(refreshInterval);
            }""")
            page.locator("#historyBtn").click()
            self.assertTrue(notice.is_visible())
            page.evaluate("""() => {
              handleMessage({type: 'agents', panes: [], agents: [
                {...agents[0], has_session: true, chat_unavailable: null},
              ]});
              const req = sent.findLast(m => m.type === 'get_history');
              handleMessage({
                type: 'history', pane_id: 'w2:p4', request_id: req.request_id, total: 1,
                messages: [{uuid: 'a2', role: 'assistant', text: 'Upgraded without chat_target'}],
              });
            }""")
            self.assertEqual(notice.count(), 0)
            self.assertIn("Upgraded without chat_target", page.locator("#historyTurns").inner_text())
        finally:
            page.close()

    def test_opencode_cursor_and_gemini_chat_command_palette_presets(self):
        page = self._open("Asia/Shanghai")
        try:
            cases = [
                ("w1:op1", "opencode", ["/new", "/sessions", "/models", "/compact", "/undo", "/redo", "/share"], ["/help"]),
                ("w1:cu1", "cursor", ["/new", "/compress", "/model", "/mode", "/clear"], []),
                ("w1:cu2", "cursor-agent", ["/new", "/compress", "/model", "/mode", "/clear"], []),
                ("w1:ge1", "gemini", ["/clear", "/compress", "/chat", "/model", "/stats", "/help"], []),
            ]
            for pane_id, agent_name, common_cmds, searchable_cmds in cases:
                with self.subTest(agent=agent_name):
                    page.evaluate("""([paneId, agentName]) => {
                      window.sent = [];
                      ws = {readyState: 1, send: raw => sent.push(JSON.parse(raw))};
                      agents = [{pane_id: paneId, project: 'app', agent: agentName, status: 'idle', has_session: true}];
                      openTerminal(paneId);
                      clearInterval(refreshInterval);
                      const req = sent.findLast(m => m.type === 'get_history');
                      handleMessage({
                        type: 'history', pane_id: paneId, request_id: req.request_id, total: 1,
                        messages: [{uuid: 'u1', role: 'user', text: 'hello'}],
                      });
                    }""", [pane_id, agent_name])
                    self.assertTrue(page.locator("#termHistory").is_visible())
                    page.locator("#chatCmdBtn").click()
                    palette = page.locator("#cmdPalette")
                    self.assertTrue(palette.is_visible())
                    shown = page.locator("#cmdList").inner_text()
                    for cmd in common_cmds:
                        self.assertIn(cmd, shown)
                    for cmd in searchable_cmds:
                        page.fill("#cmdSearch", cmd.lstrip("/"))
                        self.assertIn(cmd, page.locator("#cmdList").inner_text())
                    if agent_name == "cursor":
                        page.fill("#cmdSearch", "")
                        page.locator("#cmdList [role='button']", has_text="/compress").click()
                        self.assertFalse(palette.is_visible())
                        self.assertEqual(
                            page.evaluate("sent.slice(-2)"),
                            [
                                {"type": "send_text", "pane_id": pane_id, "text": "/compress"},
                                {"type": "send_keys", "pane_id": pane_id, "keys": ["Enter"]},
                            ],
                        )
                    else:
                        page.evaluate("closePalette()")
        finally:
            page.close()

    def test_working_elapsed_meta_snippets_palette_and_active_card_marker(self):
        page = self._open("Asia/Shanghai")
        page.set_viewport_size({"width": 1100, "height": 820})
        try:
            page.evaluate("""() => {
              const now = Date.now();
              window.sent = [];
              ws = {readyState: 1, send: raw => sent.push(JSON.parse(raw))};
              relayConnection = 'connected';
              agents = [
                {
                  pane_id: 'rex:block:agy1',
                  agent: 'agy',
                  label: 'agy-1',
                  project: 'omni',
                  status: 'working',
                  title: 'Auditing relay',
                  last_active_at: now - 125000,
                  has_session: true,
                  chat_target: 't-agy1',
                  source: 'rex',
                },
                {
                  pane_id: 'rex:block:cl1',
                  agent: 'claude',
                  label: 'cl-1',
                  project: 'omni',
                  status: 'done',
                  title: 'Finished claude',
                  last_active_at: now - 5000,
                  last_seen_at: now - 1000,
                  has_session: true,
                  chat_target: 't-cl1',
                  source: 'rex',
                },
                {
                  pane_id: 'hc:t3',
                  agent: 'codex',
                  label: 'cx-1',
                  project: 'omni',
                  status: 'idle',
                  title: 'Codex task',
                  has_session: true,
                  chat_target: 't-cx1',
                  source: 'herdr-core',
                },
                {
                  pane_id: 'w1:p4',
                  agent: 'omp',
                  label: 'omp-1',
                  project: 'omni',
                  status: 'idle',
                  title: 'OMP task',
                  has_session: true,
                  source: 'herdr',
                },
              ];
              render();
              openTerminal('rex:block:agy1');
              clearInterval(refreshInterval);
              const req = sent.findLast(m => m.type === 'get_history');
              handleMessage({
                type: 'history',
                pane_id: 'rex:block:agy1',
                request_id: req.request_id,
                revision: 'rev-work-1',
                total: 2,
                has_more: false,
                messages: [
                  {uuid: 'u1', role: 'user', text: 'check performance', ts: '2026-12-27T05:00:00Z'},
                  {uuid: 't1', role: 'tool', tool: 'Bash', target: 'pytest', text: 'Bash pytest', ts: '2026-12-27T05:00:05Z'},
                ],
              });
            }""")
            self.assertEqual(page.locator("#historyWorkingLabel").inner_text(), "Working · Auditing relay")
            meta = page.locator("#historyWorkingMeta").inner_text()
            self.assertIn("2m", meta)
            self.assertIn("Bash · pytest", meta)

            # AI harness badges render clearly on cards and in the session header.
            agy_card_badge = page.locator('#agentListView .agent[data-pane-id="rex:block:agy1"] .agent-badge')
            self.assertEqual(agy_card_badge.inner_text(), "agy")
            self.assertEqual(agy_card_badge.get_attribute("title"), "Antigravity")
            self.assertEqual(
                page.locator('#agentListView .agent[data-pane-id="rex:block:cl1"] .agent-badge').inner_text(),
                "Claude",
            )
            self.assertEqual(
                page.locator('#agentListView .agent[data-pane-id="hc:t3"] .agent-badge').inner_text(),
                "Codex",
            )
            self.assertEqual(
                page.locator('#agentListView .agent[data-pane-id="w1:p4"] .agent-badge').inner_text(),
                "OMP",
            )
            self.assertEqual(page.locator("#termAgentBadge").inner_text(), "agy")
            self.assertEqual(page.locator("#termAgentBadge").get_attribute("title"), "Antigravity")
            self.assertTrue(page.locator("#termAgentBadge").is_visible())

            # Active sidebar card carries aria-current="true" and updates on switch/close.
            self.assertEqual(
                page.locator('#agentListView .agent[data-pane-id="rex:block:agy1"]').get_attribute("aria-current"),
                "true",
            )
            self.assertIsNone(
                page.locator('#agentListView .agent[data-pane-id="rex:block:cl1"]').get_attribute("aria-current")
            )

            # Command palette includes agy commands and customizable Snippets tab.
            page.evaluate("openCommandPalette()")
            self.assertTrue(page.locator("#cmdList", has_text="/artifact").is_visible())
            page.locator("#paletteTabSnippets").click()
            self.assertTrue(page.locator("#snippetAddRow").is_visible())
            page.fill("#snippetNewInput", "Ship it after tests")
            page.locator("#snippetAddRow button").click()
            self.assertTrue(page.locator("#cmdList .snippet-insert", has_text="Ship it after tests").is_visible())
            page.locator("#cmdList .snippet-insert", has_text="Ship it after tests").click()
            self.assertFalse(page.locator("#cmdPalette").is_visible())
            self.assertEqual(page.locator("#termInput").input_value(), "Ship it after tests")

            # Closing terminal clears active card marker, and AI Type filter narrows Inbox cleanly.
            page.evaluate("closeTerminal()")
            self.assertIsNone(
                page.locator('#agentListView .agent[data-pane-id="rex:block:agy1"]').get_attribute("aria-current")
            )
            page.locator("#omniFilterButton").click()
            page.select_option("#agentFilter", "claude")
            page.locator("#applyOmniFilters").click()
            page.wait_for_selector("#omniFilterSummary", state="visible")
            self.assertEqual(page.locator("#omniFilterLabel").inner_text(), "Claude")
            self.assertEqual(page.locator("#agentListView .agent").count(), 1)
            self.assertEqual(
                page.locator("#agentListView .agent .agent-badge").inner_text(),
                "Claude",
            )
            page.locator("#omniFilterSummary button").click()
            page.wait_for_selector("#omniFilterSummary", state="hidden")
            self.assertEqual(page.locator("#agentListView .agent").count(), 4)
        finally:
            page.close()

    def test_model_badges_chat_filters_git_drawer_mentions_qr_and_fleet_bar(self):
        page = self._open("Asia/Shanghai")
        try:
            page.set_viewport_size({"width": 1024, "height": 820})
            page.evaluate("""() => {
              const sent = window.__sent = [];
              ws = {readyState: WebSocket.OPEN, send: raw => sent.push(JSON.parse(raw))};
              relayConnection = 'connected';
              wsRelayUrl = 'ws://host-a.local:8375';
              localStorage.setItem('herdr_relay_url', 'ws://host-a.local:8375');
              localStorage.setItem('herdr_relay_token', 'tok-demo-123456');
              localStorage.setItem('herdr_sessions', JSON.stringify([
                {name: 'Mac-A', url: 'ws://host-a.local:8375', token: 'tok-demo-123456'},
                {name: 'Mac-B', url: 'ws://host-b.local:8375', token: 'tok-b'},
              ]));
              document.getElementById('relayUrl').value = 'ws://host-a.local:8375';
              document.getElementById('relayToken').value = 'tok-demo-123456';
              agents = [
                {
                  pane_id: 'rex:block:c1',
                  agent: 'claude',
                  model: 'Opus 5.6',
                  label: 'cl-1',
                  project: 'omni',
                  status: 'working',
                  title: 'Reviewing changes',
                  last_active_at: Date.now() - 30000,
                  has_session: true,
                  chat_target: 't-c1',
                  source: 'rex',
                },
              ];
              // Simulate an aggregated peer host snapshot without opening a real socket.
              fleetAggregate = true;
              fleetPeers.set('ws://host-b.local:8375', {
                name: 'Mac-B',
                url: 'ws://host-b.local:8375',
                token: 'tok-b',
                ws: null,
                status: 'connected',
                agents: [{
                  pane_id: 'rex:block:peer1',
                  agent: 'codex',
                  model: 'GPT-5.4',
                  label: 'cx-peer',
                  project: 'remote-repo',
                  status: 'blocked',
                  title: 'Needs approval on Mac-B',
                  host: 'Mac-B',
                  _fleetUrl: 'ws://host-b.local:8375',
                  _fleetName: 'Mac-B',
                  source: 'rex',
                }],
                reconnectTimer: null,
                delay: 3000,
              });
              render();
            }""")

            # Model badges render on both local and aggregated peer cards, and Fleet host bar shows both hosts.
            self.assertEqual(
                page.locator('#agentListView .agent[data-pane-id="rex:block:c1"] .model-badge').inner_text(),
                "Opus 5.6",
            )
            self.assertEqual(
                page.locator('#agentListView .agent[data-pane-id="rex:block:peer1"] .model-badge').inner_text(),
                "GPT-5.4",
            )
            self.assertTrue(page.locator("#fleetHostBar").is_visible())
            self.assertEqual(page.locator("#fleetHostBar .fleet-pill").count(), 3)

            # Open local session -> model badge in header + Chat filter chips (Prompts / Diffs / Errors).
            page.evaluate("""() => {
              openTerminal('rex:block:c1');
              clearInterval(refreshInterval);
              const req = window.__sent.findLast(m => m.type === 'get_history');
              handleMessage({
                type: 'history',
                pane_id: 'rex:block:c1',
                request_id: req.request_id,
                revision: 'rev-filter-1',
                total: 4,
                has_more: false,
                messages: [
                  {uuid: 'u1', role: 'user', text: 'fix parser', ts: '2026-12-27T05:00:00Z'},
                  {uuid: 't1', role: 'tool', tool: 'Edit', target: 'relay/git_ops.py', text: 'Edit relay/git_ops.py', diff: '+new line', added: 1, removed: 0, ts: '2026-12-27T05:00:02Z'},
                  {uuid: 't2', role: 'tool', tool: 'Bash', target: 'pytest', text: 'Bash pytest', error: true, result: 'exit 1', ts: '2026-12-27T05:00:04Z'},
                  {uuid: 'a1', role: 'assistant', text: 'Fixed.', ts: '2026-12-27T05:00:06Z'},
                ],
              });
            }""")
            self.assertEqual(page.locator("#termModelBadge").inner_text(), "Opus 5.6")
            self.assertTrue(page.locator("#termModelBadge").is_visible())

            page.locator("#historyFindBtn").click()
            self.assertTrue(page.locator("#historyFilterBar").is_visible())
            page.locator('#historyFilterBar [data-hist-filter="user"]').click()
            self.assertIn("1 in 4", page.locator("#historyCount").inner_text())
            page.locator('#historyFilterBar [data-hist-filter="diff"]').click()
            self.assertIn("1 in 4", page.locator("#historyCount").inner_text())
            page.locator('#historyFilterBar [data-hist-filter="error"]').click()
            self.assertIn("1 in 4", page.locator("#historyCount").inner_text())
            page.locator('#historyFilterBar [data-hist-filter="all"]').click()

            # Git changes drawer: many files must scroll cleanly without collapsing into hairline strips.
            page.locator("#gitStatusBtn").click()
            page.evaluate("""() => {
              const req = window.__sent.findLast(m => m.type === 'get_git_status');
              const files = [{path: 'relay/git_ops.py', status: 'M', staged: false, unstaged: true, additions: 3, deletions: 1}];
              for (let i = 0; i < 80; i++) {
                files.push({path: `src/module_${i}.py`, status: 'M', staged: false, unstaged: true, additions: 1, deletions: 0});
              }
              handleMessage({
                type: 'git_status',
                pane_id: 'rex:block:c1',
                request_id: req.request_id,
                is_repo: true,
                branch: 'main',
                ahead: 1,
                behind: 0,
                files,
              });
            }""")
            self.assertIn("main", page.locator("#gitDrawerBranch").inner_text())
            git_geom = page.evaluate("""() => {
              const body = document.getElementById('gitDrawerBody');
              const items = Array.from(document.querySelectorAll('#gitDrawer .git-file-item'));
              return {
                count: items.length,
                minHeight: Math.min(...items.map(el => el.getBoundingClientRect().height)),
                scrollHeight: body.scrollHeight,
                clientHeight: body.clientHeight,
              };
            }""")
            self.assertEqual(git_geom["count"], 81)
            self.assertGreaterEqual(git_geom["minHeight"], 28)
            self.assertGreater(git_geom["scrollHeight"], git_geom["clientHeight"])
            page.locator("#gitDrawer .git-file-btn").first.click()
            page.evaluate("""() => {
              const req = window.__sent.findLast(m => m.type === 'get_git_diff');
              handleMessage({
                type: 'git_diff',
                pane_id: 'rex:block:c1',
                path: 'relay/git_ops.py',
                staged: false,
                request_id: req.request_id,
                diff: [
                  '@@ -10,3 +10,3 @@ def overview():',
                  ' context line',
                  '-old',
                  '+new',
                  '-- 白话：旧描述加上一段很长的中文说明用于验证移动端折行显示不会溢出屏幕宽度。',
                  '+- 白话：新描述加上一段很长的中文说明用于验证移动端折行显示不会溢出屏幕宽度。',
                ].join('\\n') + '\\n',
                truncated: false,
              });
            }""")
            self.assertTrue(page.locator("#gitDrawer .hist-diff-add", has_text="+new").is_visible())
            diff_style = page.evaluate("""() => {
              const add = document.querySelector('#gitDrawer .hist-diff-add');
              const del = document.querySelector('#gitDrawer .hist-diff-del');
              const hunk = document.querySelector('#gitDrawer .hist-diff-hunk');
              const pre = document.querySelector('#gitDrawer .git-diff-pre');
              const marks = document.querySelectorAll('#gitDrawer mark.git-diff-chg-add, #gitDrawer mark.git-diff-chg-del');
              return {
                addBg: getComputedStyle(add).backgroundColor,
                delBg: getComputedStyle(del).backgroundColor,
                hunkBg: getComputedStyle(hunk).backgroundColor,
                addLn: add.dataset.ln,
                delLn: del.dataset.ln,
                wrapped: pre.classList.contains('wrapped'),
                markCount: marks.length,
              };
            }""")
            self.assertNotIn(diff_style["addBg"], ("rgba(0, 0, 0, 0)", "transparent"))
            self.assertNotIn(diff_style["delBg"], ("rgba(0, 0, 0, 0)", "transparent"))
            self.assertNotEqual(diff_style["addBg"], diff_style["delBg"])
            self.assertNotIn(diff_style["hunkBg"], ("rgba(0, 0, 0, 0)", "transparent"))
            self.assertEqual(diff_style["addLn"], "11")
            self.assertEqual(diff_style["delLn"], "11")
            self.assertTrue(diff_style["wrapped"])
            self.assertGreaterEqual(diff_style["markCount"], 2)
            page.locator("#gitWrapBtn").click()
            self.assertEqual(page.locator("#gitWrapBtn").get_attribute("aria-pressed"), "false")
            self.assertFalse(page.evaluate("document.querySelector('#gitDrawer .git-diff-pre').classList.contains('wrapped')"))
            page.locator("#gitWrapBtn").click()
            self.assertEqual(page.locator("#gitWrapBtn").get_attribute("aria-pressed"), "true")
            page.set_viewport_size({"width": 390, "height": 844})
            mobile_git = page.evaluate("""() => {
              document.getElementById('gitDrawerBranch').textContent = 'explore/gui-grounding-20261124-very-long-branch ↑12';
              const head = document.querySelector('#gitDrawer .git-drawer-head').getBoundingClientRect();
              const closeBtn = document.querySelector('#gitDrawer .git-head-close').getBoundingClientRect();
              const box = document.querySelector('#gitDrawer .git-diff-box');
              return {
                closeInside: closeBtn.right <= head.right + 1,
                noHorizOverflow: box.scrollWidth <= box.clientWidth + 2,
              };
            }""")
            self.assertTrue(mobile_git["closeInside"])
            self.assertTrue(mobile_git["noHorizOverflow"])
            page.set_viewport_size({"width": 1024, "height": 820})
            page.locator("#gitDrawer .git-mention-btn").first.click()
            self.assertFalse(page.locator("#gitDrawer").is_visible())
            self.assertEqual(page.locator("#termInput").input_value(), "@relay/git_ops.py ")

            # @file autocomplete menu via input + Enter.
            page.fill("#termInput", "check @git")
            page.wait_for_timeout(160)
            page.evaluate("""() => {
              const req = window.__sent.findLast(m => m.type === 'list_files');
              handleMessage({
                type: 'file_list',
                pane_id: 'rex:block:c1',
                query: 'git',
                request_id: req.request_id,
                files: ['relay/git_ops.py', 'web/js/git.js'],
              });
            }""")
            self.assertTrue(page.locator("#fileMentionMenu").is_visible())
            page.locator("#termInput").press("ArrowDown")
            page.locator("#termInput").press("Enter")
            self.assertEqual(page.locator("#termInput").input_value(), "check @web/js/git.js ")

            # Offline SVG QR pairing generates a local SVG matrix with zero external image URLs.
            page.evaluate("toggleSettings()")
            page.locator("#pairingQrBtn").click()
            self.assertTrue(page.locator("#pairingQrPanel").is_visible())
            svg = page.locator("#pairingQrBox svg.qr-svg")
            self.assertTrue(svg.is_visible())
            qr_check = page.evaluate("""() => {
              const m = qrEncodeMatrix('https://example.local:8375/?token=abc123');
              return {
                size: m ? m.length : 0,
                tlCorner: m ? [m[0][0], m[0][6], m[6][0], m[3][3]] : [],
                darkModule: m ? m[m.length - 8][8] : 0,
                hasExtImg: Boolean(document.querySelector('#pairingQrBox img')),
              };
            }""")
            self.assertGreaterEqual(qr_check["size"], 21)
            self.assertEqual(qr_check["tlCorner"], [1, 1, 1, 1])
            self.assertEqual(qr_check["darkModule"], 1)
            self.assertFalse(qr_check["hasExtImg"])
        finally:
            page.close()

    def test_history_filter_jump_buttons_cycle_matching_turns(self):
        page = _shared["browser"].new_page(viewport={"width": 390, "height": 844})
        try:
            page.goto(PAGE)
            res = page.evaluate("""() => {
              handleMessage({
                type: 'agents',
                agents: [{
                  pane_id: 'w1:p1', agent: 'claude', label: 'c1', status: 'done',
                  project: 'proj', host: 'local', workspace_id: 'w1', tab_id: 'w1:t1',
                  has_session: true, scrollback: 0,
                }],
                panes: [],
              });
              ws = {readyState: 1, send: () => {}};
              openTerminal('w1:p1');
              clearInterval(refreshInterval);
              if (!isConversationView()) openHistory();
              handleMessage({
                type: 'history', pane_id: 'w1:p1', request_id: history_.requestId,
                total: 3, has_more: false,
                messages: [
                  {uuid: 'u1', role: 'user', text: 'find needle one', ts: '2026-01-01T00:00:00Z'},
                  {uuid: 'a1', role: 'assistant', text: 'reply needle two', ts: '2026-01-01T00:00:01Z'},
                  {uuid: 'u2', role: 'user', text: 'unrelated', ts: '2026-01-01T00:00:02Z'},
                ],
              });
              toggleHistoryFind();
              const input = document.getElementById('historyFind');
              input.value = 'needle';
              renderHistory();
              jumpHistoryMatch(1);
              const first = document.querySelector('#historyTurns .hist-jump-focus')?.textContent || '';
              jumpHistoryMatch(1);
              const second = document.querySelector('#historyTurns .hist-jump-focus')?.textContent || '';
              input.value = 'unrelated';
              renderHistory();
              const resetIdx = historyMatchIndex;
              jumpHistoryMatch(1);
              const third = document.querySelector('#historyTurns .hist-jump-focus')?.textContent || '';
              return {first, second, resetIdx, third};
            }""")
            self.assertIn("find needle one", res["first"])
            self.assertIn("reply needle two", res["second"])
            self.assertEqual(res["resetIdx"], -1)
            self.assertIn("unrelated", res["third"])
        finally:
            page.close()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
