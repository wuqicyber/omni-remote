"""Tests for how web/index.html renders and drives the panes with no agent in them.

Two thirds of the panes on a real herdr host are these, so the questions worth measuring are
whether they are visibly NOT agents, whether the space filters reach them, and whether opening one
offers the things that only make sense for a terminal (scrollback) and hides the ones that don't
(a transcript). All of it is asserted against the rendered DOM rather than the source, because
every one of those is a claim about what a thumb finds on the screen.

Skipped, not failed, when playwright or a chromium build is missing.
"""
import json
import os
from pathlib import Path
import unittest


PAGE = (Path(__file__).resolve().parents[1] / "web" / "index.html").as_uri()

CHROME_CANDIDATES = [
    os.environ.get("HERDR_TEST_CHROME", ""),
    os.path.expanduser("~/.cache/ms-playwright/chromium-1223/chrome-linux64/chrome"),
    "/usr/bin/chromium",
    "/usr/bin/google-chrome",
]

PHONE = {"width": 390, "height": 844}


def _chrome():
    for path in CHROME_CANDIDATES:
        if path and os.path.exists(path):
            return path
    return None


try:  # pragma: no cover - environment probe
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None


# One browser for the file, for the reason spelled out in test_web_keys.py: `unittest discover`
# runs every test_web_*.py in one process and concurrent chromiums make `page.goto` time out.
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


def _agent(pane_id, workspace, tab, status="idle", **extra):
    return {"pane_id": pane_id, "agent": "claude", "label": "", "status": status,
            "cwd": "/work/api", "project": "api", "host": "local", "remote": None,
            "workspace_id": workspace, "tab_id": tab, "title": "", "focused": False,
            "scrollback": 0, "viewport_rows": 40, "has_session": True, **extra}


def _shell(pane_id, workspace, tab, **extra):
    return {"pane_id": pane_id, "label": "", "cwd": "/work/api", "project": "api",
            "host": "local", "remote": None, "workspace_id": workspace, "tab_id": tab,
            "focused": False, "scrollback": 693, "viewport_rows": 68, **extra}


# One agent and three terminals over two workspaces: enough for the chip strip to come up, for a
# tab that holds only a terminal, and for a remote one.
SNAPSHOT = {
    "type": "agents",
    "agents": [_agent("wE:pH", "wE", "wE:t1", status="working")],
    "spaces": {
        "workspaces": [
            {"workspace_id": "wE", "label": "api", "number": 1, "focused": True,
             "tab_count": 2, "pane_count": 4, "host": "local"},
            {"workspace_id": "w6", "label": "kv", "number": 2, "focused": False,
             "tab_count": 1, "pane_count": 1, "host": "local"},
        ],
        "tabs": [
            {"tab_id": "wE:t1", "workspace_id": "wE", "label": "1", "number": 1,
             "focused": True, "pane_count": 2, "host": "local"},
            {"tab_id": "wE:t2", "workspace_id": "wE", "label": "logs", "number": 2,
             "focused": False, "pane_count": 1, "host": "local"},
            {"tab_id": "w6:t1", "workspace_id": "w6", "label": "1", "number": 1,
             "focused": False, "pane_count": 1, "host": "local"},
        ],
    },
    "panes": [
        _shell("wE:p2", "wE", "wE:t1", focused=True),
        _shell("wE:p5", "wE", "wE:t2", scrollback=0),
        _shell("w6:p3", "w6", "w6:t1", host="gpu-box", remote="gpu-box", project="kv"),
    ],
}


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
@unittest.skipIf(_chrome() is None, "no chromium build available")
class WebShellPaneListTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.page = _shared["browser"].new_page(viewport=PHONE)
        cls.page.goto(PAGE)

    @classmethod
    def tearDownClass(cls):
        cls.page.close()

    def setUp(self):
        self.page.evaluate("s => { activeWorkspace = null; activeTab = null; handleMessage(s); }",
                           SNAPSHOT)

    def cards(self):
        return self.page.eval_on_selector_all(
            "#agents .agent",
            "els => els.map(e => ({id: e.dataset.paneId, shell: e.dataset.shell === '1'}))")

    def headers(self):
        return self.page.eval_on_selector_all(
            "#agents .section-header", "els => els.map(e => e.innerText.split('\\n')[0])")

    def sequence(self):
        """The list in document order, headings included."""
        return self.page.eval_on_selector_all(
            "#agents > :not(.inbox-section), #agents .inbox-section > .section-header, "
            "#agents .inbox-row > .agent", """els => els.map(e =>
          e.classList.contains('section-header')
            ? {kind: 'head', name: e.querySelector('.sec-label').textContent}
            : e.classList.contains('tab-heading')
              ? {kind: 'tab', name: e.innerText.split('\\n')[0].replace(/\\s*\\(\\d+\\)$/, '')}
              : e.classList.contains('agent')
                ? {kind: e.dataset.shell === '1' ? 'shell' : 'agent', id: e.dataset.paneId}
                : {kind: e.classList.contains('chip-strip') ? 'chips' : 'other'})""")

    def in_space(self, key):
        """Every pane the space view draws for one space, in order."""
        self.page.evaluate(f"selectWorkspace('{key}')")
        return [n["id"] for n in self.sequence() if n["kind"] in ("agent", "shell")]

    def test_a_terminal_lives_under_its_tab_in_the_space_view(self):
        """Not in the herd, which is agents only: two thirds of the panes on a real host are these,
        and they have no status to triage. The space view is where "what is in this tab" is the
        question being asked, so it shows both kinds together."""
        self.page.evaluate("selectWorkspace('local|wE')")
        self.assertEqual(
            [(n.get("name") or n.get("id")) for n in self.sequence()
             if n["kind"] in ("tab", "agent", "shell")],
            ["Tab 1", "wE:pH", "wE:p2", "logs", "wE:p5"])

    def test_no_terminal_is_stranded(self):
        """Including w6:p3, whose host disagrees with its space's. The herd cannot show it, so every
        one of them has to be reachable by picking a space -- and w6's chip is what offers it."""
        reachable = set(self.in_space("local|wE")) | set(self.in_space("gpu-box|w6"))
        self.assertLessEqual({p["pane_id"] for p in SNAPSHOT["panes"]}, reachable)

    def test_a_terminal_is_never_drawn_as_an_agent(self):
        """The whole reason the relay ships them in a separate array. Not an ordering claim: a group
        is ordered by tab, so a terminal in an earlier tab legitimately precedes an agent in a later
        one. What must hold is that no `panes` entry is ever rendered by agentCard -- it would show
        up with an empty harness name and a fourth shade of status grey."""
        drawn = {}
        for key in ("local|wE", "gpu-box|w6"):
            self.page.evaluate(f"selectWorkspace('{key}')")
            drawn.update({n["id"]: n["kind"] for n in self.sequence()
                          if n["kind"] in ("agent", "shell")})
        for pane in SNAPSHOT["panes"]:
            self.assertEqual(drawn.get(pane["pane_id"]), "shell", pane["pane_id"])
        for agent in SNAPSHOT["agents"]:
            self.assertEqual(drawn.get(agent["pane_id"]), "agent", agent["pane_id"])

    def test_a_terminal_is_visibly_not_an_agent(self):
        """A status dot it does not have would be a fifth shade competing with the four triage
        buckets; hollow is not a shade."""
        self.page.evaluate("selectWorkspace('local|wE')")
        filled, hollow = self.page.evaluate("""() => {
          const dot = sel => {
            const s = getComputedStyle(document.querySelector(sel + ' .dot'));
            return [s.backgroundColor, s.borderStyle, s.borderWidth];
          };
          return [dot('[data-pane-id="wE:pH"]'), dot('[data-pane-id="wE:p2"]')];
        }""")
        self.assertEqual(filled[1], "none")
        self.assertNotEqual(hollow[1], "none")
        self.assertIn(hollow[0], ("rgba(0, 0, 0, 0)", "transparent"))

    def test_the_space_filters_reach_them(self):
        self.page.evaluate("selectWorkspace('local|wE')")
        self.assertEqual([c["id"] for c in self.cards()], ["wE:pH", "wE:p2", "wE:p5"])
        self.page.evaluate("selectTab('local|wE:t2')")
        self.assertEqual([c["id"] for c in self.cards()], ["wE:p5"])

    def test_a_tab_holding_only_a_terminal_shows_it_rather_than_apologising(self):
        """`emptySpaceNotice` used to be the only thing such a tab could render."""
        self.page.evaluate("selectWorkspace('local|wE'); selectTab('local|wE:t2')")
        self.assertEqual([c["id"] for c in self.cards()], ["wE:p5"])
        self.assertEqual(
            self.page.eval_on_selector_all("#agents .empty", "els => els.map(e => e.innerText)"),
            [])

    def test_the_id_is_on_the_card_because_the_directory_is_not_unique(self):
        """Measured on a real host: 20 shell panes, 12 distinct cwd basenames -- and only 12 within
        their own workspaces either. Which line it lands on depends on whether a heading has
        already said the project (paneLabel); that it is on the card at all does not."""
        for view in ("selectWorkspace('local|wE')", "selectWorkspace('local|wE'); selectTab('local|wE:t1')"):
            with self.subTest(view=view):
                self.page.evaluate(f"() => {{ {view}; render(); }}")
                card = self.page.eval_on_selector('[data-pane-id="wE:p2"]', "e => e.innerText")
                self.assertIn("wE:p2", card)
                self.assertEqual(card.count("wE:p2"), 1, "the id was printed twice")

    def test_a_remote_terminal_says_which_host(self):
        self.page.evaluate("selectWorkspace('gpu-box|w6')")
        text = self.page.eval_on_selector('[data-pane-id="w6:p3"]', "e => e.innerText")
        self.assertIn("@gpu-box", text)

    def test_a_relay_that_sends_no_panes_renders_exactly_as_before(self):
        """HERDR_SHELL_PANES off, or a relay older than it: the key is simply absent."""
        without = {k: v for k, v in SNAPSHOT.items() if k != "panes"}
        self.page.evaluate("s => { shellPanes = []; activeWorkspace = null; activeTab = null;"
                           " handleMessage(s); }", without)
        self.assertEqual([c["id"] for c in self.cards()], ["wE:pH"])
        self.assertNotIn("TERMINALS", self.headers())


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
@unittest.skipIf(_chrome() is None, "no chromium build available")
class WebShellPaneSessionTests(unittest.TestCase):
    """Opening one. A terminal offers scrollback and no transcript; an agent pane is the reverse."""

    @classmethod
    def setUpClass(cls):
        cls.page = _shared["browser"].new_page(viewport=PHONE)
        cls.page.goto(PAGE)
        cls.page.evaluate("preferChatView = false")

    @classmethod
    def tearDownClass(cls):
        cls.page.close()

    def setUp(self):
        self.page.evaluate("""s => {
          activeWorkspace = null; activeTab = null;
          handleMessage(s);
          window.__sent = [];
          paneProcess = {};
          ws = {readyState: 1, send: p => window.__sent.push(JSON.parse(p))};
        }""", SNAPSHOT)

    def sent(self):
        return self.page.evaluate("window.__sent")

    def test_shell_can_switch_to_chat_without_requesting_a_transcript(self):
        self.page.evaluate("openTerminal('wE:p2')")
        self.page.locator("#historyBtn").click()
        self.assertTrue(self.page.locator("#sessionLiveNote").is_visible())
        self.assertTrue(self.page.locator("#termInput").is_visible())
        self.assertFalse(self.page.locator("#historyRetryBtn").is_visible())
        self.assertFalse(any(m["type"] == "get_history" for m in self.sent()))
        self.page.locator("#terminalModeBtn").click()
        self.assertTrue(self.page.locator("#quickKeyStrip").is_visible())

    def test_scrollback_is_offered_where_there_is_a_ring_and_not_where_there_is_none(self):
        """`canLoadMore` asks what a read could return, which is the one thing scrollback says.

        It is NOT a way to tell an agent pane from a terminal -- the fixture's agent reports 0
        because a pane on the alternate screen can, not because agent panes must. Nor is the answer
        stable per pane on herdr 0.8.2: one measurement on this host had 9 of 10 agent panes
        reporting a ring, a later one had all 9 reporting 0."""
        self.page.evaluate("openTerminal('wE:p2')")
        self.assertEqual(self.page.evaluate("paneScrollback()"), 693)
        self.assertTrue(self.page.evaluate("canLoadMore()"))
        self.page.evaluate("openTerminal('wE:pH')")
        self.assertFalse(self.page.evaluate("canLoadMore()"))

    def test_auto_keeps_agent_columns_and_wraps_shells_regardless_of_scrollback(self):
        for pane, ring, source in (("wE:pH", 1662, "recent"), ("wE:pH", 0, "recent"),
                                   ("wE:p2", 693, "recent-unwrapped"), ("wE:p5", 0, "recent-unwrapped")):
            with self.subTest(pane=pane, ring=ring):
                self.page.evaluate("""([p, r]) => {
                  paneById(p).scrollback = r;
                  openTerminal(p); window.__sent = []; refreshPane();
                }""", [pane, ring])
                self.assertEqual(self.sent()[0]["source"], source)
                self.assertEqual(self.sent()[0]["lines"], 200)
                self.assertEqual(self.page.locator("#termContent").evaluate("e => e.classList.contains('wrapped')"),
                                 source == "recent-unwrapped")

    def test_tui_agy_wraps_on_a_phone_but_original_columns_are_still_available(self):
        line = "  " + "很长的终端输出" * 45 + " tail"
        self.page.evaluate("""content => {
          openTerminal('wE:pH');
          clearInterval(refreshInterval);
          handleMessage({type:'agents', agents:agents.map(p =>
            p.pane_id === activePane ? {...p, agent:'agy'} : p)});
          handleMessage({type:'pane_content', pane_id:activePane,
                         content, read_id:__sent.at(-1).read_id});
        }""", line)
        box = self.page.locator("#termContent")
        self.assertEqual(self.sent()[-1]["source"], "recent-unwrapped")
        self.assertEqual(box.evaluate("e => getComputedStyle(e).overflowX"), "hidden")
        self.assertTrue(box.evaluate("e => e.scrollWidth === e.clientWidth"))
        self.assertEqual(box.text_content(), line)
        self.page.locator("#termDisplay summary").click()
        self.page.get_by_role("button", name="Original layout").click()
        self.assertEqual(self.sent()[-1]["source"], "recent")
        self.assertTrue(box.evaluate("e => e.scrollWidth > e.clientWidth"))
        self.page.get_by_role("button", name="Auto", exact=True).click()
        self.assertTrue(box.evaluate("e => e.scrollWidth === e.clientWidth"))
        self.page.locator("#termDisplay summary").click()

    def test_paging_back_also_requests_logical_lines_and_stops_the_tick(self):
        """History does not change under you, and it is not re-fetched on a timer either."""
        self.page.evaluate("openTerminal('wE:p2'); window.__sent = []; loadMore()")
        read = self.sent()[0]
        self.assertEqual(read["source"], "recent-unwrapped")
        self.assertEqual(read["lines"], 600)

        self.page.evaluate("window.__sent = []; mirrorTick()")
        self.assertEqual(self.sent(), [], "the tick replaced the page the reader had paged back to")

    def test_layout_menu_can_wrap_an_agent_and_return_to_its_original_rows(self):
        self.page.evaluate("openTerminal('wE:pH'); window.__sent = []")
        self.page.locator("#termDisplay summary").click()
        self.page.get_by_role("button", name="Phone reading").click()
        self.assertEqual(self.sent()[-1]["source"], "recent-unwrapped")
        self.assertEqual(self.page.get_by_role("button", name="Phone reading").get_attribute("aria-pressed"), "true")
        self.page.get_by_role("button", name="Auto", exact=True).click()
        self.assertEqual(self.sent()[-1]["source"], "recent")
        self.page.locator("#termDisplay summary").click()

    def test_a_shell_becoming_an_agent_switches_auto_layout_without_reopening(self):
        result = self.page.evaluate("""() => {
          openTerminal('wE:p2');
          clearInterval(refreshInterval);
          const prior = __sent.at(-1);
          handleMessage({type:'pane_content', pane_id:activePane, content:'known old output', read_id:prior.read_id});
          const shell = paneById(activePane);
          handleMessage({type:'agents', agents:[{...shell, agent:'omp', status:'idle'}],
                         panes:[]});
          const next = __sent.at(-1);
          handleMessage({type:'pane_content', pane_id:activePane, content:'old layout', read_id:prior.read_id});
          const box = document.getElementById('termContent');
          return [activePane, prior.source, next.source, box.classList.contains('wrapped'), box.textContent];
        }""")
        self.assertEqual(result, ["wE:p2", "recent-unwrapped", "recent", False, "known old output"])

    def test_an_explicit_older_layout_preference_is_preserved(self):
        page = _shared["browser"].new_page(viewport=PHONE)
        try:
            page.add_init_script("localStorage.setItem('omni_term_wrap', '0');")
            page.goto(PAGE)
            page.evaluate("""s => {
              handleMessage(s);
              window.__sent = [];
              ws = {readyState: 1, send: p => window.__sent.push(JSON.parse(p))};
              openTerminal('wE:p2'); clearInterval(refreshInterval);
            }""", SNAPSHOT)
            self.assertEqual(page.evaluate("__sent.at(-1).source"), "recent")
            page.locator("#termDisplay summary").click(timeout=4000)
            self.assertEqual(page.get_by_role("button", name="Original layout").get_attribute("aria-pressed"),
                             "true")
        finally:
            page.close()

    def test_the_phone_uses_smaller_output_type_without_shrinking_the_editor(self):
        self.page.evaluate("openTerminal('wE:p2')")
        sizes = self.page.evaluate("""() => ['termContent', 'termInput'].map(
          id => getComputedStyle(document.getElementById(id)).fontSize)""")
        self.assertEqual(sizes, ["12px", "16px"])

    def test_refresh_is_the_way_back_to_the_live_screen(self):
        """A bare re-read would fetch the same page of history again -- a button that does nothing.
        It is also the only way back, since the tick is stopped while a page is held."""
        self.page.evaluate("openTerminal('wE:p2'); loadMore(); window.__sent = []; followPane()")
        # The window size, not the source, tells a held page from a live one.
        self.assertEqual(self.sent()[0]["lines"], 200)
        self.assertEqual(self.page.evaluate("paneLines"), 200)

        self.page.evaluate("window.__sent = []; mirrorTick()")
        self.assertEqual(self.sent()[0]["lines"], 200, "the tick did not resume")

    def test_terminal_short_reply_keeps_nodes_and_scroll(self):
        result = self.page.evaluate("""() => {
          openTerminal('wE:p2');
          clearInterval(refreshInterval);
          const pane = 'wE:p2';
          const first = __sent.at(-1);
          const box = document.getElementById('termContent');
          const content = Array.from({length:90}, (_, i) => 'row ' + i).join('\\n');
          handleMessage({type:'pane_content', pane_id:pane, read_id:first.read_id,
                         content, revision:'same-screen'});
          const node = box.firstChild;
          box.scrollTop = 25;
          refreshPane();
          const again = __sent.at(-1);
          handleMessage({type:'pane_content', pane_id:pane, read_id:again.read_id,
                         not_modified:true, revision:'same-screen'});
          return {tag:again.if_revision, same:box.firstChild === node, scroll:box.scrollTop};
        }""")
        self.assertEqual(result, {"tag": "same-screen", "same": True, "scroll": 25})

    def test_slow_terminal_read_can_land_but_late_older_response_cannot_repaint(self):
        result = self.page.evaluate("""() => {
          openTerminal('wE:p2');
          clearInterval(refreshInterval);
          const pane = 'wE:p2', box = document.getElementById('termContent');
          const render = (request, content) => handleMessage({type:'pane_content', pane_id:pane,
            read_id:request.read_id, content, revision:content});
          refreshPane();
          const slow = __sent.at(-1);
          refreshPane();
          const latest = __sent.at(-1);
          render(slow, 'slow response');
          const afterSlow = box.textContent;
          render(latest, 'new response');
          render(slow, 'outdated response');
          const afterLate = box.textContent;
          openTerminal('wE:p5');
          openTerminal(pane);
          render(latest, 'response from the previous visit');
          return [afterSlow, afterLate, box.textContent];
        }""")
        self.assertEqual(result, ["slow response", "new response", "Loading…"])

    def test_terminal_tags_do_not_cross_wrap_scrollback_or_a_rebuilt_search(self):
        result = self.page.evaluate("""() => {
          openTerminal('wE:p2');
          clearInterval(refreshInterval);
          const pane = 'wE:p2', box = document.getElementById('termContent');
          const render = (request, content) => handleMessage({type:'pane_content', pane_id:pane,
            read_id:request.read_id, content, revision:content});
          followPane();
          const first = __sent.at(-1);
          render(first, 'logical lines');
          setTerminalLayout('original');
          const wrapped = __sent.at(-1);
          render(first, 'late logical lines');
          const beforeNew = box.textContent;
          render(wrapped, 'physical lines');
          loadMore();
          const older = __sent.at(-1);
          render(older, 'older physical lines');
          followPane();
          const live = __sent.at(-1);
          render(live, 'new physical lines');
          document.getElementById('searchInput').value = 'physical';
          doSearch();
          refreshPane();
          const afterSearch = __sent.at(-1);
          hideSearch();
          setTerminalLayout('auto');
          return {beforeNew, wrapped:wrapped.source, first:first.source, older:older.lines,
            live:live.lines, conditional:[wrapped, older, live, afterSearch].map(r => 'if_revision' in r)};
        }""")
        self.assertEqual(result["beforeNew"], "logical lines")
        self.assertNotEqual(result["wrapped"], result["first"])
        self.assertEqual((result["older"], result["live"]), (600, 200))
        self.assertEqual(result["conditional"], [False] * 4)

    def test_the_process_is_asked_for_once_per_terminal_and_never_for_an_agent(self):
        """One extra CLI call on the relay, which is one SSH round trip for a remote host."""
        self.page.evaluate("openTerminal('wE:p2')")
        first = [m for m in self.sent() if m["type"] == "read_pane"]
        self.assertTrue(first[0].get("process"), "the opening read did not ask for the process")

        self.page.evaluate("""() => {
          window.__sent = [];
          handleMessage({type: 'pane_content', pane_id: 'wE:p2', content: 'x',
                         process: {name: 'vim', cmdline: 'vim relay/herdr_relay.py'}});
          refreshPane();
        }""")
        self.assertFalse(self.sent()[0].get("process"),
                         "the mirror tick asked for the process again")

        self.page.evaluate("openTerminal('wE:pH'); window.__sent = []; refreshPane()")
        self.assertFalse(self.sent()[0].get("process"),
                         "an agent pane was charged for a process lookup")

    def test_the_process_replaces_the_id_in_the_title_once_it_arrives(self):
        self.page.evaluate("openTerminal('wE:p2')")
        self.assertIn("wE:p2", self.page.eval_on_selector("#termTitle", "e => e.textContent"))
        self.page.evaluate("""() => handleMessage({type: 'pane_content', pane_id: 'wE:p2',
          content: 'x', process: {name: 'vim', cmdline: 'vim x'}})""")
        self.assertIn("vim", self.page.eval_on_selector("#termTitle", "e => e.textContent"))

    def test_typing_into_a_terminal_is_one_respond_not_send_text_plus_enter(self):
        """The relay runs both halves and audits it as respond_shell -- the line that says a
        command was run rather than text typed at an agent."""
        self.page.evaluate("""() => {
          openTerminal('wE:p2');
          window.__sent = [];
          document.getElementById('termInput').value = 'ls -la';
          sendText();
        }""")
        self.assertEqual([m["type"] for m in self.sent() if m["type"] != "read_pane"],
                         ["respond"])
        self.assertEqual(self.sent()[0]["text"], "ls -la")

    def test_typing_into_an_idle_agent_submits_one_correlated_prompt(self):
        self.page.evaluate("""() => {
          openTerminal('wE:pH');
          window.__sent = [];
          document.getElementById('termInput').value = 'hello';
          sendText();
        }""")
        prompt, = [m for m in self.sent() if m["type"] != "read_pane"]
        self.assertEqual((prompt["type"], prompt["text"], prompt["pane_kind"]),
                         ("agent_prompt", "hello", "agent"))
        self.assertTrue(prompt["request_id"].startswith("omni-reply-"))


if __name__ == "__main__":
    unittest.main()
