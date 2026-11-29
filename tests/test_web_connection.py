"""Tests for how web/ holds its one WebSocket: switching relays, and reconnecting after a drop.

Every claim is about event ORDER, so it is measured in a browser against a stand-in socket whose
`close()` fires `onclose` on a later task -- the ordering that made a relay switch cycle
offline -> connecting -> live every 3s until the page was reloaded.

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

RELAY_A = "ws://relay-a.test:8375"
RELAY_B = "ws://relay-b.test:8375"

PAST_RECONNECT = 3600  # past the app's own 3s, so "no timer fired" is a real claim


def _chrome():
    for path in CHROME_CANDIDATES:
        if path and os.path.exists(path):
            return path
    return None


try:  # pragma: no cover - environment probe
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None


# One browser for the file, one playwright for the process -- see test_web_keys.py: a second
# playwright instance under `unittest discover` is what makes `page.goto` time out.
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


FAKE_SOCKET = """
window.__sockets = [];
class FakeSocket {
  constructor(url) {
    this.url = url;
    this.readyState = 0;
    this.closedByApp = false;
    this.sent = [];
    this.onopen = this.onclose = this.onerror = this.onmessage = null;
    window.__sockets.push(this);
  }
  send(data) { this.sent.push(data); }
  close() {
    if (this.readyState === 3) return;
    this.closedByApp = true;
    this.readyState = 3;
    setTimeout(() => { if (this.onclose) this.onclose({}); }, 0);
  }
}
FakeSocket.CONNECTING = 0; FakeSocket.OPEN = 1; FakeSocket.CLOSING = 2; FakeSocket.CLOSED = 3;
window.WebSocket = FakeSocket;

window.__sock = i => window.__sockets[i];
window.__open = i => { const s = window.__sockets[i]; s.readyState = 1; if (s.onopen) s.onopen({}); };
window.__drop = i => { const s = window.__sockets[i]; s.readyState = 3; if (s.onclose) s.onclose({}); };
window.__msg = (i, payload) => {
  const s = window.__sockets[i];
  if (s.onmessage) s.onmessage({data: JSON.stringify(payload)});
};
window.__conn = () => document.getElementById('connLabel').textContent;
window.__state = () => window.__sockets.map(s => ({url: s.url, readyState: s.readyState, closedByApp: s.closedByApp}));
"""


def _seed(url, sessions):
    # A script BODY, not a function: an arrow expression here is never called, and the app then
    # boots against its own `ws://` fallback instead of the seeded relay.
    return (
        "localStorage.setItem('herdr_relay_url', %s);\n"
        "localStorage.removeItem('herdr_relay_token');\n"
        "localStorage.setItem('herdr_sessions', %s);\n"
    ) % (json.dumps(url), json.dumps(json.dumps(sessions)))


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
@unittest.skipIf(_chrome() is None, "no chromium build available")
class WebConnectionTests(unittest.TestCase):
    """One live socket at a time, and one pending reconnect at a time."""

    def setUp(self):
        # A page per test: a reconnect timer left over from one would look just like the bug the
        # next one is measuring.
        self.page = _shared["browser"].new_page(viewport=PHONE)
        self.page.add_init_script(
            _seed(RELAY_A, [{"name": "A", "url": RELAY_A}, {"name": "B", "url": RELAY_B}])
        )
        self.page.add_init_script(FAKE_SOCKET)
        self.page.goto(PAGE)  # nav.js boots the first connect on a 100ms timer
        self.page.wait_for_function("() => window.__sockets.length === 1")
        self.page.evaluate("() => __open(0)")
        self.assertEqual(self.page.evaluate("() => __conn()"), "syncing…")
        self.page.evaluate("__msg(0, {type: 'agents', agents: []})")
        self.assertEqual(self.page.evaluate("() => __conn()"), "live")

    def tearDown(self):
        self.page.close()

    def switch_to_b(self):
        """What the reader does: tap the other saved session."""
        self.page.evaluate("() => switchSession(1)")
        self.page.wait_for_function("() => window.__sockets.length === 2")
        self.page.evaluate("() => __open(1)")

    # --- the reported bug ---

    def test_a_relay_switch_leaves_one_live_socket(self):
        """The old socket's late close must not take the new socket down with it."""
        self.switch_to_b()
        self.page.evaluate("__msg(1, {type: 'agents', agents: []})")
        self.assertEqual(self.page.evaluate("() => __conn()"), "live")
        self.page.wait_for_timeout(PAST_RECONNECT)
        state = self.page.evaluate("() => __state()")
        self.assertEqual(len(state), 2, "a third socket means a reconnect fired: %s" % state)
        self.assertEqual(state[1]["url"], RELAY_B)
        self.assertFalse(state[1]["closedByApp"], "the healthy socket was closed again")
        self.assertEqual(self.page.evaluate("() => __conn()"), "live")

    def test_the_old_sockets_close_does_not_report_offline(self):
        """The status after a switch is the NEW socket's, not the departing one's."""
        self.page.evaluate("() => switchSession(1)")
        # Let the old socket's queued close land before the new one opens -- the ordering that
        # used to paint 'offline' over a connecting socket.
        self.page.wait_for_timeout(50)
        self.assertEqual(self.page.evaluate("() => __conn()"), "connecting…")
        self.page.evaluate("() => __open(1)")
        self.assertEqual(self.page.evaluate("() => __conn()"), "syncing…")
        self.page.evaluate("__msg(1, {type: 'agents', agents: []})")
        self.assertEqual(self.page.evaluate("() => __conn()"), "live")

    def test_a_message_from_the_relay_left_behind_is_ignored(self):
        """A snapshot in flight from relay A must not merge into relay B's state."""
        self.page.evaluate(
            "() => __msg(0, {type: 'agents', agents: [{pane_id: 'a:p1', agent: 'claude', status: 'idle'}]})"
        )
        self.assertEqual(self.page.evaluate("() => agents.map(a => a.pane_id)"), ["a:p1"])
        self.switch_to_b()
        self.page.evaluate(
            "() => __msg(0, {type: 'agents', agents: [{pane_id: 'stale:p9', agent: 'claude', status: 'idle'}]})"
        )
        self.assertEqual(self.page.evaluate("() => agents.map(a => a.pane_id)"), ["a:p1"])

    # --- and the reconnect it must not have broken ---

    def test_a_dropped_socket_reconnects_once(self):
        """The guard is per socket, not a way of switching reconnection off."""
        self.page.evaluate("() => __drop(0)")
        self.assertEqual(self.page.evaluate("() => __conn()"), "offline")
        self.page.wait_for_function("() => window.__sockets.length === 2", timeout=6000)
        self.page.evaluate("() => __open(1)")
        self.page.evaluate("__msg(1, {type: 'agents', agents: []})")
        self.assertEqual(self.page.evaluate("() => __conn()"), "live")
        self.page.wait_for_timeout(PAST_RECONNECT)
        self.assertEqual(len(self.page.evaluate("() => __state()")), 2)

    def test_a_manual_connect_does_not_fork_the_reconnect_chain(self):
        """Two chains would each keep closing the other's socket, which is the same loop."""
        self.page.evaluate("() => __drop(0)")   # schedules a reconnect
        self.page.evaluate("() => connect()")   # the reader, not waiting for it
        self.page.wait_for_function("() => window.__sockets.length === 2")
        self.page.evaluate("() => __open(1)")
        self.page.evaluate("__msg(1, {type: 'agents', agents: []})")
        self.page.wait_for_timeout(PAST_RECONNECT)
        state = self.page.evaluate("() => __state()")
        self.assertEqual(len(state), 2, "the scheduled reconnect survived the manual one: %s" % state)
        self.assertFalse(state[1]["closedByApp"])
        self.assertEqual(self.page.evaluate("() => __conn()"), "live")



@unittest.skipIf(sync_playwright is None, "playwright is not installed")
@unittest.skipIf(_chrome() is None, "no chromium build available")
class WebUndeliveredTextTests(unittest.TestCase):
    """Replies stay in the editor until a correlated relay receipt confirms the write."""

    def setUp(self):
        self.page = _shared["browser"].new_page(viewport=PHONE)
        self.page.add_init_script(_seed(RELAY_A, [{"name": "A", "url": RELAY_A}]))
        self.page.add_init_script(FAKE_SOCKET)
        self.page.goto(PAGE)
        self.page.wait_for_function("() => window.__sockets.length === 1")
        self.page.evaluate("() => __open(0)")

    def tearDown(self):
        self.page.close()

    def open_pane(self, status):
        self.page.evaluate(
            "s => { __msg(0, {type: 'agents', agents: [{pane_id: 'w1:p1', agent: 'opencode', status: s}]});"
            " openTerminal('w1:p1'); }", status)

    def type_and_send(self, text):
        self.page.evaluate("t => { document.getElementById('termInput').value = t; sendText(); }", text)

    def sent(self):
        return self.page.evaluate("() => __sock(0).sent.map(m => JSON.parse(m))")

    def box(self):
        return self.page.evaluate("() => document.getElementById('termInput').value")

    def notice(self):
        return self.page.evaluate(
            "() => { const e = document.getElementById('sendError'); return e.hidden ? null : e.textContent; }")

    def receipt(self, **fields):
        request = next(m for m in reversed(self.sent()) if m["type"] in ("agent_prompt", "respond"))
        result = {"type": "command_result", "command": request["type"], "request_id": request["request_id"],
                  "ok": True, "delivery": "written", **fields}
        self.page.evaluate("message => __msg(0, message)", result)

    def test_a_correlated_delivery_clears_the_exact_draft(self):
        self.open_pane("idle")
        self.type_and_send("你好，请检查一下")
        self.assertEqual([m["type"] for m in self.sent() if m["type"] != "read_pane"], ["agent_prompt"])
        self.assertEqual(self.sent()[-1]["text"], "你好，请检查一下")
        self.assertEqual(self.box(), "你好，请检查一下")
        self.assertTrue(self.page.locator("#termSendBtn").is_disabled())
        self.receipt(request_id="omni-reply-unknown")
        self.assertEqual(self.box(), "你好，请检查一下")
        self.receipt()
        self.assertEqual(self.box(), "")
        self.assertEqual(self.page.inner_text("#replyStatus"), "Written to terminal")

    def test_old_relay_success_without_delivery_evidence_does_not_clear_the_box(self):
        self.open_pane("idle")
        self.type_and_send("keep until confirmed")
        self.receipt(delivery=None)
        self.assertEqual(self.box(), "keep until confirmed")
        self.assertIn("not confirmed", self.page.inner_text("#replyStatus"))

    def test_a_refused_answer_explains_why_without_typing_or_retrying(self):
        self.open_pane("blocked")
        self.type_and_send("pode derrubar")
        before = len(self.sent())
        self.receipt(type="error", message="free-text response requires a detected question")
        self.assertEqual(self.box(), "pode derrubar")
        self.assertEqual(len(self.sent()), before)
        self.assertIn("detected question", self.notice())
        self.page.fill("#termInput", "outra coisa")
        self.assertIsNone(self.notice())

    def test_an_ack_does_not_overwrite_a_newer_draft(self):
        self.open_pane("idle")
        self.type_and_send("first")
        self.page.fill("#termInput", "second")
        self.receipt()
        self.assertEqual(self.box(), "second")

    def test_link_loss_keeps_the_draft_and_does_not_resend_on_reconnect(self):
        self.open_pane("idle")
        self.type_and_send("keep this")
        self.page.evaluate("__drop(0)")
        self.assertEqual(self.box(), "keep this")
        self.assertEqual(self.page.inner_text("#sessionConnection"), "Offline")
        self.assertIn("not confirmed", self.page.inner_text("#replyStatus"))
        self.page.evaluate("connect(); __open(1)")
        self.assertEqual(self.page.evaluate("__sock(1).sent.length"), 0)
        self.assertEqual(self.box(), "keep this")

    def test_chat_distinguishes_sending_written_and_working(self):
        self.page.evaluate("""() => {
          __msg(0, {type:'agents', agents:[
            {pane_id:'w1:p1', agent:'omp', status:'idle', has_session:true}]});
          openTerminal('w1:p1');
          clearInterval(refreshInterval);
          const req = JSON.parse(__sock(0).sent.at(-1));
          __msg(0,{type:'history', pane_id:'w1:p1', request_id:req.request_id, messages:[], total:0});
        }""")
        chat = self.page.locator("#termHistory")
        working = chat.locator("#historyWorking")
        receipt = self.page.locator("#replyStatus")
        self.assertTrue(chat.is_visible())
        self.assertFalse(working.is_visible())

        self.page.fill("#termInput", "Review the draft")
        self.page.locator("#termSendBtn").click()
        self.assertEqual(receipt.inner_text(), "Sending…")
        self.assertTrue(self.page.locator("#termSendBtn").is_disabled())
        self.assertFalse(working.is_visible())
        self.receipt()
        self.assertEqual(receipt.inner_text(), "Written to terminal")
        self.assertFalse(working.is_visible())

        def agent_status(status):
            self.page.evaluate("s => __msg(0, {type:'agent_update', agent:{pane_id:'w1:p1', status:s}})", status)
        agent_status("working")
        self.assertTrue(working.is_visible())
        self.assertEqual(working.inner_text(), "Working")
        agent_status("done")
        self.assertFalse(working.is_visible())
        agent_status("working")
        self.page.evaluate("__drop(0)")
        self.assertFalse(working.is_visible())

    def test_reconnected_terminal_waits_for_the_current_pane_and_keeps_the_draft(self):
        self.open_pane("idle")
        self.page.fill("#termInput", "unfinished draft")
        self.page.evaluate("__msg(0, {type: 'pane_content', pane_id: 'w1:p1', content: 'cached output'})")
        self.page.evaluate("__drop(0)")
        status = self.page.locator("#sessionConnection")
        self.assertEqual(status.inner_text(), "Offline · cached")
        self.page.evaluate("connect(); __open(1)")
        self.assertEqual(status.inner_text(), "Syncing · cached")
        self.page.evaluate("sendText()")
        self.assertEqual(self.page.evaluate("__sock(1).sent.length"), 0)
        self.assertEqual(self.box(), "unfinished draft")

        self.page.evaluate("""() => {
          __msg(1, {type: 'agents', agents: [{pane_id: 'w1:p1', agent: 'opencode', status: 'idle'}]});
          __msg(1, {type: 'pane_content', pane_id: 'w1:p2', content: 'other pane'});
          __msg(1, {type: 'pane_content', pane_id: 'w1:p1', content: ''});
        }""")
        self.assertEqual(self.page.evaluate("__conn()"), "live")
        self.assertEqual(status.inner_text(), "Syncing · cached")
        self.assertEqual(self.page.inner_text("#termContent"), "cached output")
        self.assertEqual(self.page.evaluate("__sock(1).sent.map(m => JSON.parse(m).type)"), ["read_pane"])
        self.page.evaluate("__msg(1, {type: 'pane_content', pane_id: 'w1:p1', content: 'fresh output'})")
        self.assertFalse(status.is_visible())
        self.assertEqual(self.page.inner_text("#termContent"), "fresh output")
        self.assertEqual(self.box(), "unfinished draft")

    def test_terminal_cache_waits_for_a_matching_confirmation_on_the_new_socket(self):
        self.open_pane("idle")
        self.page.evaluate("""() => {
          const first = JSON.parse(__sock(0).sent.at(-1));
          __msg(0, {type:'pane_content', pane_id:'w1:p1', read_id:first.read_id,
            content:'cached terminal', revision:'visible-screen'});
          __drop(0);
          connect();
          __open(1);
          __msg(1, {type:'agents', agents:[{pane_id:'w1:p1',agent:'opencode',status:'idle'}]});
        }""")
        req = self.page.evaluate("JSON.parse(__sock(1).sent.at(-1))")
        self.assertEqual((req["type"], req["if_revision"]), ("read_pane", "visible-screen"))
        status = self.page.locator("#sessionConnection")
        self.page.evaluate("""id => __msg(1,{type:'pane_content',pane_id:'w1:p1',read_id:id-1,
          revision:'visible-screen',not_modified:true})""", req["read_id"])
        self.assertEqual(status.inner_text(), "Syncing · cached")
        self.page.evaluate("""id => __msg(1,{type:'pane_content',pane_id:'w1:p1',read_id:id,
          revision:'visible-screen',not_modified:true})""", req["read_id"])
        self.assertFalse(status.is_visible())
        self.assertEqual(self.page.inner_text("#termContent"), "cached terminal")

    def test_reconnected_chat_can_confirm_cached_content_without_rendering_it_again(self):
        self.page.evaluate("""() => {
          const pane = {pane_id: 'w1:p1', agent: 'omp', status: 'idle', has_session: true};
          window.chatSnapshot = {type: 'agents', agents: [pane]};
          __msg(0, chatSnapshot);
          openTerminal(pane.pane_id);
          const req = JSON.parse(__sock(0).sent.at(-1));
          __msg(0, {type: 'history', pane_id: pane.pane_id, request_id: req.request_id,
            revision: 'same-revision', total: 1, messages: [{uuid: 'u1', role: 'user', text: 'cached turn'}]});
          window.cachedTurn = document.querySelector('#historyContent .msg');
          __drop(0);
          connect();
          __open(1);
          __msg(1, chatSnapshot);
        }""")
        status = self.page.locator("#sessionConnection")
        self.assertEqual(status.inner_text(), "Syncing · cached")
        self.assertTrue(self.page.get_by_text("cached turn", exact=True).is_visible())
        request = self.page.evaluate("JSON.parse(__sock(1).sent.at(-1))")
        self.assertEqual((request["type"], request["if_revision"]), ("get_history", "same-revision"))
        self.page.evaluate("""request => {
          __msg(1, {type: 'pane_content', pane_id: 'w1:p1', content: 'terminal only'});
          __msg(1, {type: 'history', pane_id: 'w1:p1', request_id: request - 1, not_modified: true});
        }""", request["request_id"])
        self.assertEqual(status.inner_text(), "Syncing · cached")
        self.page.evaluate("""request => __msg(1, {type: 'history', pane_id: 'w1:p1',
          request_id: request, not_modified: true})""", request["request_id"])
        self.assertFalse(status.is_visible())
        self.assertTrue(self.page.evaluate("cachedTurn === document.querySelector('#historyContent .msg')"))

    def test_drafts_stay_with_their_pane_after_switching_and_reload(self):
        self.open_pane("idle")
        self.page.fill("#termInput", "first pane")
        self.page.evaluate("""() => {
          agents.push({pane_id: 'w1:p2', agent: 'omp', status: 'idle'});
          openTerminal('w1:p2');
        }""")
        self.assertEqual(self.box(), "")
        self.page.fill("#termInput", "second pane")
        self.page.reload()
        self.page.wait_for_function("window.__sockets.length === 1")
        self.page.evaluate("__open(0)")
        self.open_pane("idle")
        self.assertEqual(self.box(), "first pane")

    def test_compose_keeps_multiline_text_on_unconfirmed_delivery(self):
        self.open_pane("idle")
        self.page.locator("#composeToggleBtn").click()
        self.page.fill("#composeInput", "line 1\n第二行")
        self.page.locator("#composeSendBtn").click()
        self.assertEqual(self.sent()[-1]["text"], "line 1\n第二行")
        self.receipt(ok=False, delivery="unconfirmed")
        self.assertEqual(self.page.input_value("#composeInput"), "line 1\n第二行")
        self.assertIn("not confirmed", self.page.inner_text("#replyStatus"))

    def test_chinese_interface_does_not_translate_the_pane_name_or_draft(self):
        self.open_pane("working")
        self.page.fill("#termInput", "保留这段原文")
        self.page.evaluate("toggleSettings()")
        self.page.select_option("#appLanguage", "zh-CN")
        self.assertEqual(self.page.get_attribute("html", "lang"), "zh-CN")
        self.assertEqual(self.page.inner_text("#settingsView h2"), "设置")
        self.assertEqual(self.page.get_attribute("#paneSearchButton", "aria-label"), "跳到会话")
        self.page.evaluate("closePanel()")
        self.assertEqual(self.page.input_value("#termInput"), "保留这段原文")
        self.assertIn("opencode", self.page.inner_text("#termTitle"))
        self.page.reload()
        self.assertEqual(self.page.get_attribute("html", "lang"), "zh-CN")
        self.page.evaluate("toggleSettings()")
        self.page.select_option("#appLanguage", "en")
        self.assertEqual(self.page.inner_text("#settingsView h2"), "Settings")

    def test_a_closed_socket_keeps_the_text_and_sends_nothing(self):
        self.open_pane("idle")
        before = len(self.sent())
        self.page.evaluate("() => { __sock(0).readyState = 3; }")  # the page slept; no onclose yet
        self.type_and_send("still here")
        self.assertEqual(len(self.sent()), before)
        self.assertEqual(self.box(), "still here")
        self.assertIn("Not connected", self.notice())

if __name__ == "__main__":
    unittest.main()
