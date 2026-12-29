"""The capabilities ask is put again when the first one went unanswered, and
the New-session sheet follows the answer when it lands.

The shell's own functions are taken out of the assembled document and run in
node against a scripted fetch and just enough DOM: what is worth proving is
which requests go out and whether the sheet shows its Folder and Start with
rows, and the skip tick under them, not how the rows look.
"""

import importlib.util
import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def doc():
    spec = importlib.util.spec_from_file_location("build_mobile", REPO / "build_mobile.py")
    bm = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bm)
    return bm.assemble()


def chunk(doc, head, end="\n}\n"):
    at = doc.index("\n" + head) + 1
    return doc[at:doc.index(end, at) + len(end)]


HARNESS = r"""
class ClassList {
  constructor() { this.s = new Set(); }
  contains(c) { return this.s.has(c); }
  add(c) { this.s.add(c); }
  remove(c) { this.s.delete(c); }
  toggle(c, on) { if (on === undefined) on = !this.s.has(c); on ? this.s.add(c) : this.s.delete(c); }
}
class Node {
  constructor(id) { this.id = id; this.hidden = false; this.value = ""; this.placeholder = "";
                    this.classList = new ClassList(); this.childNodes = []; this.text = "";
                    this.style = {}; this.checked = false; this.on = {}; }
  appendChild(c) { this.childNodes.push(c); return c; }
  addEventListener(t, f) { this.on[t] = f; }
  focus() { document.activeElement = this; }
  set textContent(v) { this.text = v; this.childNodes = []; }
  get textContent() { return this.text; }
}
const listeners = {};
const document = {
  hidden: false, activeElement: null,
  addEventListener(t, f) { (listeners[t] = listeners[t] || []).push(f); },
};
const nodes = {};
function $(id) { return nodes[id] || (nodes[id] = new Node(id)); }
function el(tag, attrs, text) { const n = new Node(tag); n.text = text || ""; return n; }
function fillPathLabel() {}
function folderSessionName(p) { return p; }
function showSheet(on, id) { $(id).classList.toggle("show", on); }
function showNewPick() {}
function newPickOpen() { return false; }
function renderNewPick() {}
function dbg() {}
// The address in force; a Settings re-point changes it without a switch.
let base = "https://box.example.net/";
function apiURL(p) { return base + p; }
function authHeaders() { return {}; }
for (const f of ["syncVersionRow", "syncGitCap", "syncSearchCap", "syncComposeAttach",
                 "syncRefCap", "syncScCap", "syncThumbsCap", "syncBrowseCap", "syncPairCard",
                 "syncRestoreCard", "learnProfileHost", "renderSessions", "noteRestorable",
                 "noteActiveVerdict", "syncReportEntry", "featuresFirstListHint",
                 "updateProfile", "syncProfileSwitcher", "syncProfilePick",
                 "syncConnectionName", "syncFilesKey", "clearTimeout"]) globalThis[f] = () => {};
let demoMode = false, paired = true, profileGen = 0, sessListGen = 0, sessDrag = null;
let sessionsEverLoaded = false;
const cfg = { newAgent: "", newSkip: false };
function usageCount() {}
function toast() {}
function openTerminal() {}
function needsSetup() { return !paired; }
function demoApiOn() { return demoMode || needsSetup(); }

// The scripted backend. Each /api/version answer is taken from `versions` in
// turn (the last one repeats); "fail" throws as a dropped network does and
// "hold" stays pending until release() is called.
let versions = [];
const asked = [];
const askedAt = [];
let held = null;
function release() { const h = held; held = null; h(); }
function reply(status, body) {
  return Promise.resolve({ ok: status >= 200 && status < 300, status,
                           json: async () => body });
}
const ALL_CAPS = { version: "0.9.400", capabilities: { session_start: true } };
const OLD_CAPS = { version: "0.9.40", capabilities: { git: true } };
const AGENTS = [{ id: "claude", label: "Claude Code", available: true }];
let agents = AGENTS;
const posted = [];
async function fetch(url, opts) {
  const path = url.replace(base, "");
  asked.push(path);
  askedAt.push(url);
  if (path === "api/version") {
    const a = versions.length > 1 ? versions.shift() : versions[0];
    if (a === "fail") throw new TypeError("Load failed");
    if (a === "hold") { await new Promise((r) => { held = r; }); return reply(200, ALL_CAPS); }
    return reply(200, a);
  }
  if (path === "api/sessions") return reply(200, { sessions: [] });
  if (path === "api/session/options")
    return reply(200, { home: "/home/u", agents });
  if (path === "api/session") {
    const body = JSON.parse(opts.body);
    posted.push(body);
    return reply(200, { session: body.name });
  }
  return reply(404, {});
}
const tick = () => new Promise((r) => setTimeout(r, 0));
const versionAsks = () => asked.filter((p) => p === "api/version").length;
const sheet = () => ({ rows: !$("new-start").hidden, name: $("new-name").value,
                       focused: document.activeElement === $("new-name"),
                       agents: $("new-agent").childNodes.map((b) => b.text) });
"""


@pytest.fixture(scope="module")
def run(doc, tmp_path_factory):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not on PATH")
    parts = [HARNESS,
             chunk(doc, "let versionAsk = null;", "const VERSION_FOREGROUND_GAP_MS = 10000;\n"),
             "let serverCaps = null, serverVersion = '', updateTimer = null, updating = false, updateFailed = false, updateResumeChecked = false;",
             chunk(doc, "function hasCapStrict("),
             chunk(doc, "function fetchServerVersion("),
             chunk(doc, "async function askServerVersion("),
             chunk(doc, "function noteVersionAnswer("),
             chunk(doc, "function versionAnswered("),
             chunk(doc, "function askVersionIfUnknown("),
             chunk(doc, 'document.addEventListener("visibilitychange", () => {\n  if (document.hidden || demoApiOn()) return;',
                   "\n});\n"),
             chunk(doc, "function versionResetForProfile("),
             chunk(doc, "async function loadSessions("),
             chunk(doc, "function defaultSessionName("),
             chunk(doc, "function openNewSession("),
             "let newDir = '', newAgent = '', newOpts = null, newOptsAt = '', newOptsSeq = 0;",
             chunk(doc, "function newStartOn("),
             chunk(doc, "function newOptsNow("),
             chunk(doc, "function newHome("),
             chunk(doc, "async function loadNewOpts("),
             chunk(doc, "function newAgentsOffered("),
             chunk(doc, "function newAgentChosen("),
             chunk(doc, "function newSkipOffered("),
             chunk(doc, "function newDefaultName("),
             chunk(doc, "function syncNewStart("),
             chunk(doc, "async function createSessionNamed("),
             "let creatingSession = false;",
             chunk(doc, "async function createAndOpenSession("),
             chunk(doc, "async function createSession("),
             r"""
// The boot ask the shell makes at launch is the first one in every scenario.
function boot() { fetchServerVersion(); }
function reset(v) {
  profileGen++; versionResetForProfile(); asked.length = 0; versions = v;
  newOpts = null; $("sheet-new").classList.remove("show"); $("new-start").hidden = false;
  versionAskedAt = 0;
}
const out = {};
(async () => {
  // (a) The launch ask dies with the tailnet; the list then loads.
  reset(["fail", ALL_CAPS]);
  boot(); await tick(); await tick();
  out.a_after_fail = { caps: serverCaps, asks: versionAsks() };
  await loadSessions(); await tick(); await tick();
  out.a_after_list = { asks: versionAsks(), on: newStartOn() };
  openNewSession(); await tick(); await tick();
  out.a_sheet = sheet();
  await loadSessions(); await loadSessions(); await tick();
  out.a_asks_after_more_lists = versionAsks();

  // (b) The sheet opens while the launch ask is still on its way.
  reset(["hold"]);
  boot(); await tick();
  openNewSession(); await tick();
  out.b_while_pending = { sheet: sheet(), asks: versionAsks() };
  $("new-name").value = "my-work";
  release(); await tick(); await tick(); await tick(); await tick();
  out.b_after = { sheet: sheet(), asks: versionAsks(),
                  options: asked.filter((p) => p === "api/session/options").length };

  // (c) A server that answers without session_start keeps the name-only sheet
  // and is not asked again by list loads or the sheet.
  reset([OLD_CAPS]);
  boot(); await tick(); await tick();
  for (let i = 0; i < 5; i++) { await loadSessions(); openNewSession(); await tick(); }
  out.c = { sheet: sheet(), asks: versionAsks(),
            options: asked.filter((p) => p === "api/session/options").length };
  // ... and one with no map at all, likewise.
  reset([{ version: "0.9.30" }]);
  boot(); await tick(); await tick();
  for (let i = 0; i < 5; i++) { await loadSessions(); openNewSession(); await tick(); }
  out.c_nomap = { sheet: sheet(), asks: versionAsks() };

  // A profile switch while an ask is pending: the new computer gets its own
  // ask, and the old one's answer is not written down for it.
  reset(["hold"]);
  boot(); await tick();
  reset([OLD_CAPS]);
  boot(); await tick(); await tick();
  release(); await tick(); await tick();
  out.switch = { asks: versionAsks(), on: newStartOn(), caps: serverCaps };

  // Foreground: unanswered asks again; a fresh answer does not; flapping is
  // throttled.
  reset(["fail"]);
  boot(); await tick(); await tick();
  versionAskedAt = 0;
  const fire = () => listeners.visibilitychange.forEach((f) => f());
  fire(); fire(); fire(); await tick(); await tick();
  out.fg_unknown = versionAsks();
  versions = [ALL_CAPS]; versionAskedAt = 0;
  fire(); await tick(); await tick();
  const n = versionAsks();
  versionAskedAt = 0; fire(); await tick();
  out.fg_fresh = versionAsks() - n;
  versionAskedAt = 0; versionAnsweredAt = Date.now() - 61000; fire(); await tick();
  out.fg_stale = versionAsks() - n;

  // Unpaired and demo: the two re-ask paths ask nothing.
  reset([ALL_CAPS]);
  paired = false; askVersionIfUnknown(); versionAskedAt = 0; fire(); await tick();
  paired = true; demoMode = true; askVersionIfUnknown(); versionAskedAt = 0; fire(); await tick();
  demoMode = false;
  out.quiet = versionAsks();

  // Re-pointed in Settings without a switch: A's answer does not count for B,
  // so once B's own ask has failed, a list load from B asks B again.
  reset([ALL_CAPS]);
  boot(); await tick(); await tick();
  base = "https://other.example.net/";
  versions = ["fail", ALL_CAPS];
  fetchServerVersion(); await tick(); await tick();
  const before = askedAt.length;
  await loadSessions(); await tick(); await tick();
  out.readdress = { reasks: askedAt.slice(before).filter((u) => u.endsWith("api/version")),
                    answered: versionAnswered() };
  await loadSessions(); await tick();
  out.readdress_after = askedAt.filter((u) => u === base + "api/version").length;

  // The skip tick: only beside an agent whose server says it can start so, and
  // sent only from there.
  reset([ALL_CAPS]);
  boot(); await tick(); await tick();
  const pick = (label) => $("new-agent").childNodes.find((b) => b.text === label).on.click();
  const skipRow = () => !$("new-skip-row").hidden;
  const create = async () => {
    $("new-name").value = "s"; await createSession(); await tick();
    return { body: posted[posted.length - 1], agent: cfg.newAgent, skip: cfg.newSkip };
  };
  agents = AGENTS.concat({ id: "gemini", label: "Gemini", available: true, skip: true });
  openNewSession(); await tick(); await tick();
  const s = out.skip = { shell: skipRow() };
  pick("Gemini"); s.gemini = skipRow();
  s.unticked = await create();
  $("new-skip").checked = true;
  pick("Claude Code"); s.old_entry = skipRow();
  s.old_entry_sent = await create();
  pick("Shell"); s.shell_again = skipRow();
  s.shell_sent = await create();
  pick("Gemini"); s.kept = skipRow() && $("new-skip").checked;
  s.ticked = await create();
  $("new-skip").checked = false;
  openNewSession(); await tick(); await tick();
  s.remembered = skipRow() && $("new-skip").checked;
  // The remembered tick against an older server: hidden, not sent, not lost.
  agents = [{ id: "gemini", label: "Gemini", available: true }];
  openNewSession(); await tick(); await tick();
  s.older = skipRow();
  s.older_sent = await create();
  console.log(JSON.stringify(out));
})();
"""]
    f = tmp_path_factory.mktemp("reask") / "reask.cjs"
    f.write_text("\n".join(parts), encoding="utf-8")
    r = subprocess.run([node, str(f)], capture_output=True, timeout=60)
    assert r.returncode == 0, r.stderr.decode()
    return json.loads(r.stdout.decode())


def test_a_failed_launch_ask_is_put_again_once_the_list_loads(run):
    assert run["a_after_fail"] == {"caps": None, "asks": 1}
    assert run["a_after_list"] == {"asks": 2, "on": True}
    assert run["a_sheet"]["rows"] is True
    assert run["a_sheet"]["agents"] == ["Shell", "Claude Code"]
    # Answered: later list loads ask nothing more.
    assert run["a_asks_after_more_lists"] == 2


def test_a_sheet_opened_before_the_answer_takes_the_rows_and_keeps_the_name(run):
    pending = run["b_while_pending"]
    assert pending["sheet"]["rows"] is False
    # The sheet shares the launch ask rather than starting a second one.
    assert pending["asks"] == 1
    after = run["b_after"]
    assert after["sheet"] == {"rows": True, "name": "my-work", "focused": True,
                              "agents": ["Shell", "Claude Code"]}
    assert after["asks"] == 1
    assert after["options"] == 1


def test_a_server_without_session_start_keeps_the_name_only_sheet(run):
    assert run["c"]["sheet"]["rows"] is False
    assert run["c"]["asks"] == 1
    assert run["c"]["options"] == 0
    assert run["c_nomap"]["sheet"]["rows"] is False
    assert run["c_nomap"]["asks"] == 1


def test_a_switch_neither_waits_on_nor_takes_the_old_computers_answer(run):
    # One ask since the switch, answered by the new computer; the old one's
    # answer, released afterwards, is dropped.
    assert run["switch"] == {"asks": 1, "on": False, "caps": {"git": True}}


def test_the_foreground_asks_when_unknown_or_stale_and_is_throttled(run):
    assert run["fg_unknown"] == 2
    assert run["fg_fresh"] == 0
    assert run["fg_stale"] == 1


def test_unpaired_and_demo_ask_nothing(run):
    assert run["quiet"] == 0


def test_an_answer_from_the_last_address_does_not_count_for_the_new_one(run):
    assert run["readdress"] == {"reasks": ["https://other.example.net/api/version"],
                                "answered": True}
    # B's direct ask and the one re-ask; answered now, so no more.
    assert run["readdress_after"] == 2


def test_the_skip_tick_shows_only_where_the_server_offers_it(run):
    s = run["skip"]
    assert s["shell"] is False and s["shell_again"] is False
    assert s["gemini"] is True
    assert s["old_entry"] is False and s["older"] is False


def test_skip_is_sent_and_remembered_only_from_a_shown_tick(run):
    s = run["skip"]
    gemini = {"name": "s", "dir": "", "agent": "gemini"}
    assert s["unticked"] == {"body": gemini, "agent": "gemini", "skip": False}
    # Ticked but hidden: neither sent nor remembered.
    assert s["old_entry_sent"] == {"body": {"name": "s", "dir": "", "agent": "claude"},
                                   "agent": "claude", "skip": False}
    assert s["shell_sent"] == {"body": {"name": "s", "dir": ""}, "agent": "", "skip": False}
    # The tick outlived the changes of agent.
    assert s["kept"] is True
    assert s["ticked"] == {"body": {**gemini, "skip": True}, "agent": "gemini", "skip": True}
    assert s["remembered"] is True
    assert s["older_sent"] == {"body": gemini, "agent": "gemini", "skip": True}
