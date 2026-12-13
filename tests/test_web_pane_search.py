"""Browser coverage for the local cross-source jump dialog; all relay data is a fixture."""
import unittest

from test_web_shell import PAGE, PHONE, _agent, _chrome, _shell, sync_playwright

if sync_playwright is not None:
    from playwright.sync_api import expect


_shared = {}
SHELL_ID = "rex:block:worker-1234"
SHELL_LABEL = "Nightly shell"
PROJECT = "Shipping Hub"
SNAPSHOT = {
    "type": "agents",
    "agents": [
        _agent("wA:p1", "wA", "wA:t1", label="Local reviewer"),
        _agent("hc:p2", "hc:billing", "hc:t2", label="Core reviewer", host="build-box",
               source="herdr-core", project="checkout", cwd="/srv/finance/reviews"),
    ],
    "panes": [
        _shell(SHELL_ID, "rex:shipping", "rex:t1", label=SHELL_LABEL, host="cloud-a",
               source="rex", project="deliveries", cwd="/srv/ship/releases"),
    ],
    "spaces": {
        "workspaces": [
            {"workspace_id": "wA", "label": "Local API", "host": "local", "source": "herdr"},
            {"workspace_id": "hc:billing", "label": "Billing Ops", "host": "build-box",
             "source": "herdr-core"},
            {"workspace_id": "rex:shipping", "label": PROJECT, "host": "cloud-a", "source": "rex"},
        ],
        "tabs": [],
    },
}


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
class WebPaneSearchTests(unittest.TestCase):
    def setUp(self):
        self.page = _shared["browser"].new_page(viewport=PHONE)
        self.addCleanup(self.page.close)
        # No real connection, including the auto-connect timer on file://.
        self.page.add_init_script("""
          localStorage.setItem('herdr_relay_url', 'ws://fixture.invalid');
          window.searchRequests = [];
          window.WebSocket = class {
            static OPEN = 1;
            readyState = 1;
            send(payload) { searchRequests.push(JSON.parse(payload)); }
          };
        """)
        self.page.goto(PAGE)
        self.page.wait_for_function("ws?.readyState === WebSocket.OPEN")
        self.page.evaluate("s => { searchRequests.length = 0; handleMessage(s); }", SNAPSHOT)
        self.trigger = self.page.locator("#paneSearchButton")
        self.dialog = self.page.locator("#paneSearchDialog")
        self.field = self.dialog.locator("#paneSearchInput")
        self.results = self.dialog.locator("#paneSearchResults")

    def open_search(self):
        self.trigger.press("Enter")
        expect(self.dialog).to_be_visible()
        expect(self.field).to_be_focused()

    def requests(self):
        return self.page.evaluate("searchRequests")

    def select_source(self, source):
        self.page.locator("#omniFilterButton").click()
        self.page.select_option("#sourceFilter", source)
        self.page.locator("#applyOmniFilters").click()

    def test_keyboard_search_starts_with_recent_sessions_and_opens_selected_task(self):
        self.page.evaluate("""id => {
          agents[0] = {...agents[0], title: 'Review changes', status: 'working', last_active_at: 2};
          agents[1] = {...agents[1], last_seen_at: 3};
          agents.push({...agents[0], pane_id: id, title: 'Ambiguous task', last_seen_at: 4});
          render();
        }""", SHELL_ID)
        inbox = self.page.locator("#navModeInbox")
        inbox.focus()
        self.page.keyboard.press("Meta+k")
        expect(self.field).to_be_focused()
        self.page.keyboard.press("Escape")
        expect(inbox).to_be_focused()

        self.page.keyboard.press("Control+k")
        recent = self.results.get_by_role("region", name="Recent")
        expect(recent.locator(".pane-search-name")).to_have_text(["Core reviewer", "Review changes"])
        self.assertEqual(self.requests(), [])
        self.page.keyboard.press("ArrowDown")
        expect(recent.get_by_role("button", name="Core reviewer", exact=False)).to_be_focused()
        self.page.keyboard.press("ArrowDown")
        result = recent.get_by_role("button", name="Review changes", exact=False)
        expect(result).to_be_focused()
        expect(result).to_contain_text("Local API")
        expect(result).to_contain_text("Working")
        self.page.keyboard.press("Enter")
        expect(self.dialog).to_be_hidden()
        expect(self.page.locator("#terminalView")).to_be_visible()
        self.assertEqual(self.page.evaluate("activePane"), "wA:p1")

    def test_search_bypasses_source_filter_and_matches_words_across_fields(self):
        self.select_source("herdr")
        expect(self.page.locator('#agents [data-pane-id="hc:p2"]')).to_have_count(0)
        self.open_search()
        self.field.fill("ReViEwEr   APP /srv/finance BILLING build-box")
        agents = self.results.get_by_role("region", name="Agents")
        result = agents.get_by_role("button", name="Core reviewer", exact=False)
        expect(result).to_be_visible()
        expect(result).to_contain_text("Herdr App")
        expect(result).to_contain_text("build-box")
        expect(self.results.get_by_role("button")).to_have_count(1)
        self.assertEqual(self.requests(), [])
        self.field.press("Escape")
        expect(self.dialog).to_be_hidden()
        expect(self.trigger).to_be_focused()
        expect(self.page.locator("#sourceFilter")).to_have_value("herdr")
        self.assertEqual(self.page.evaluate("navStack.length"), 0)

    def test_shell_opens_by_enter_without_a_request_while_typing(self):
        self.select_source("herdr")
        self.open_search()
        self.field.fill("nightly rex cloud-a /srv/ship")
        terminals = self.results.get_by_role("region", name="Terminals")
        expect(terminals.get_by_role("button", name=SHELL_LABEL, exact=False)).to_be_enabled()
        self.assertEqual(self.requests(), [])
        self.field.press("Enter")
        expect(self.dialog).to_be_hidden()
        expect(self.page.locator("#terminalView")).to_be_visible()
        expect(self.page.locator("#termTitle")).to_contain_text(SHELL_LABEL)
        self.assertEqual(self.page.evaluate("activePane"), SHELL_ID)
        self.assertEqual([(request["type"], request["pane_id"]) for request in self.requests()],
                         [("read_pane", SHELL_ID)])
        self.assertEqual(self.page.evaluate("navStack.map(x => x.key)"), ["terminal"])

    def test_project_opens_across_sources_without_opening_a_pane(self):
        self.select_source("herdr-core")
        self.open_search()
        self.field.fill("shipping releases rex cloud-a")
        projects = self.results.get_by_role("region", name="Projects")
        projects.get_by_role("button", name=PROJECT, exact=False).click()
        expect(self.dialog).to_be_hidden()
        expect(self.page.locator("#agents .space-location-title")).to_contain_text(PROJECT)
        expect(self.page.locator(f'#agents [data-pane-id="{SHELL_ID}"]')).to_be_visible()
        self.assertEqual(self.page.evaluate("activeWorkspace"), "cloud-a|rex:shipping")
        self.assertEqual(self.requests(), [])

    def test_duplicate_pane_id_is_unavailable_even_if_the_other_row_is_hidden(self):
        self.page.evaluate("""id => {
          agents.push({...agents[0], pane_id: id});
          render();
        }""", SHELL_ID)
        self.select_source("rex")
        self.open_search()
        self.field.fill("nightly shell")
        unavailable = self.results.get_by_role("button", name=SHELL_LABEL, exact=False)
        expect(unavailable).to_be_disabled()
        expect(unavailable).to_contain_text("Several hosts use this pane ID.")
        expect(self.results.get_by_role("button")).to_have_count(1)
        self.field.press("Enter")
        expect(self.dialog).to_be_visible()
        self.assertIsNone(self.page.evaluate("activePane"))
        self.assertEqual(self.requests(), [])

    def test_snapshot_preserves_query_and_keyboard_result_focus(self):
        label = "<b data-search-probe>Search Probe</b>"
        self.page.evaluate("""label => { agents[0].label = label; render(); }""", label)
        self.open_search()
        self.field.fill("search probe")
        result = self.results.get_by_role("button", name=label, exact=False)
        expect(result).to_be_visible()
        expect(self.dialog.locator("[data-search-probe]")).to_have_count(0)
        # Reach the result by keyboard, whether the close control is before or after the field.
        for _ in range(2):
            if result.evaluate("el => el === document.activeElement"):
                break
            self.page.keyboard.press("Tab")
        expect(result).to_be_focused()
        before = result.element_handle()
        self.page.evaluate("""() => {
          handleMessage({type: 'agents', agents: agents.map(agent => ({...agent, focused: true})),
            panes: shellPanes, spaces});
        }""")
        self.assertTrue(result.evaluate("(el, previous) => el === previous", before))
        expect(result).to_be_focused()
        self.page.evaluate("""() => {
          agents[0].agent = 'codex';
          render();
        }""")
        expect(self.field).to_have_value("search probe")
        expect(result).to_contain_text("codex")
        expect(result).to_be_focused()
        result.press("Enter")
        expect(self.dialog).to_be_hidden()
        expect(self.page.locator("#terminalView")).to_be_visible()
        self.assertEqual(self.page.evaluate("activePane"), "wA:p1")

    def test_backdrop_click_dismisses_and_restores_keyboard_focus(self):
        self.open_search()
        bounds = self.dialog.bounding_box()
        outside_y = 1 if bounds["y"] > 1 else PHONE["height"] - 1
        self.page.mouse.click(PHONE["width"] / 2, outside_y)
        expect(self.dialog).to_be_hidden()
        expect(self.trigger).to_be_focused()
        self.assertEqual(self.page.evaluate("navStack.length"), 0)
        self.assertEqual(self.requests(), [])
