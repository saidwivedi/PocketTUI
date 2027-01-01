"""The src/mobile -> mobile_app.html assembly.

The app is written split and served whole, so the thing worth pinning is that
assembly is a pure concatenation: deterministic, lossless, and leaving the
placeholders for the consumers that substitute them. Content is deliberately not
hashed — every UI change would move the hash and the test would only ever be
updated to match, which proves nothing.
"""

import importlib.util
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src" / "mobile"


def _load_build_mobile():
    spec = importlib.util.spec_from_file_location(
        "build_mobile", REPO / "build_mobile.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["build_mobile"] = mod
    spec.loader.exec_module(mod)
    return mod


build_mobile = _load_build_mobile()


@pytest.fixture(scope="module")
def doc():
    return build_mobile.assemble()


def test_assembly_is_deterministic(doc):
    assert build_mobile.assemble() == doc


def test_every_fragment_is_a_file():
    assert (SRC / "index.src.html").is_file()
    assert (SRC / "boot-theme.js").is_file()
    assert (SRC / "styles.css").is_file()
    for frag in build_mobile.JS_FRAGMENTS:
        assert (SRC / "js" / frag).is_file(), frag


def test_fragment_list_matches_the_directory():
    """A fragment on disk that no one includes is dead code that still looks live."""
    on_disk = {
        str(p.relative_to(SRC / "js"))
        for p in (SRC / "js").rglob("*.js")
    }
    assert on_disk == set(build_mobile.JS_FRAGMENTS)


def test_no_include_markers_survive(doc):
    assert "@include" not in doc


def test_every_fragment_appears_verbatim(doc):
    """Concatenation, not transformation: each fragment's bytes are in the output."""
    for rel in ["boot-theme.js", "styles.css"] + [
            "js/" + f for f in build_mobile.JS_FRAGMENTS]:
        text = (SRC / rel).read_text(encoding="utf-8")
        assert text in doc, rel


def test_fragments_appear_in_listed_order(doc):
    positions = [
        doc.index((SRC / "js" / f).read_text(encoding="utf-8"))
        for f in build_mobile.JS_FRAGMENTS
    ]
    assert positions == sorted(positions)


def test_document_structure(doc):
    assert doc.startswith("<!DOCTYPE html>\n<html lang=\"en\">\n<head>\n")
    assert doc.rstrip().endswith("</html>")
    for tag in ("<head>", "</head>", "<body>", "</body>", "<style>", "</style>"):
        assert doc.count(tag) == 1, tag
    # One inline script for the pre-paint theme, one for the app.
    assert doc.count("</script>") == doc.count("<script")


def test_style_block_holds_the_whole_stylesheet(doc):
    css = (SRC / "styles.css").read_text(encoding="utf-8")
    assert css.startswith("<style>\n")
    assert css.rstrip().endswith("</style>")
    head = doc[:doc.index("</head>")]
    assert css in head


def test_app_script_is_one_block(doc):
    """All the js fragments land inside a single <script> element."""
    body = doc[doc.index("<body>"):]
    first = (SRC / "js" / build_mobile.JS_FRAGMENTS[0]).read_text(encoding="utf-8")
    last = (SRC / "js" / build_mobile.JS_FRAGMENTS[-1]).read_text(encoding="utf-8")
    start, end = body.index(first), body.index(last)
    assert start < end
    # Nothing closes the script between the first fragment and the last.
    assert "</script>" not in body[start:end]


def test_placeholders_survive_assembly(doc):
    """app.py and build_mobile.py substitute these on the assembled document."""
    assert "__BACKEND_URL__" in doc
    assert doc.count("__CACHE_VERSION__") >= 2


def test_report_dialog_is_wired(doc):
    """The report sheet, its Settings row, and the endpoint it posts to."""
    assert 'id="sheet-report"' in doc
    assert 'id="btn-report"' in doc
    assert "https://pockettui.com/api/report" in doc


def test_report_sheet_can_attach_the_debug_recording(doc):
    """The founder, 2026-09-26: a report carries the debug log. Turning Debug
    log off asks whether to send it, and the sheet has an attach row that is
    hidden unless there is a recording."""
    sheet = doc[doc.index('<div class="sheet" id="sheet-report">'):]
    sheet = sheet[:sheet.index("</div>\n\n")]
    row = sheet[sheet.index('id="report-log-row"') - 30:]
    assert '<div class="toggle-row" id="report-log-row" hidden>' in row
    assert '<input id="report-log" type="checkbox" checked>' in row
    # After the diagnostics switch, before the details block.
    assert sheet.index('id="report-diag"') < sheet.index('id="report-log-row"') \
        < sheet.index('id="report-diag-details"')
    assert "#report-log-row[hidden] { display: none; }" in doc
    assert 'const DBG_REC_KEY = "pockettui_dbg_rec";' in doc
    # The toggle's off tap offers the log; its on tap starts a fresh recording.
    handler = doc[doc.index('$("dbg-toggle").addEventListener("change"'):]
    handler = handler[:handler.index("\n});\n")]
    assert "setDebug(e.target.checked, true);" in handler
    assert "if (!e.target.checked) offerDebugLog();" in handler
    offer = _js_chunk(doc, "async function offerDebugLog(")
    assert 'title: "Send the debug log to support?"' in offer
    assert 'confirmLabel: "Send log…"' in offer and "danger: false" in offer
    assert "openReport({ fromOff: true });" in offer
    # Any way out of the sheet but Send drops a log the turn-off path handed it.
    show = _js_chunk(doc, "function showSheet(")
    assert 'if (dbgRecHeld && !(on && id === "sheet-report")) dbgRecDiscard();' in show
    send = _js_chunk(doc, "async function sendReport(")
    assert '$("report-log").checked ? reportLogRec : null' in send
    assert "const REPORT_TIMEOUT = 30000;" in doc
    # Boot's re-enable carries the recording on (no fresh flag).
    assert "if (cfg.debug) setDebug(true);" in doc



def test_report_send_is_never_silent(doc, tmp_path):
    """The founder, 2026-09-27: Send with an empty box and a log attached did
    nothing at all. With a log attached the description is optional and a
    stand-in message goes out; without one, an empty box says so in red."""
    sheet = doc[doc.index('<div class="sheet" id="sheet-report">'):]
    assert ('<label for="report-msg" class="opt">What happened '
            '<span id="report-msg-opt" hidden>optional</span></label>') in sheet
    opener = _js_chunk(doc, "async function openReport(")
    assert '$("report-msg-opt").hidden = !reportLogRec;' in opener
    send = _js_chunk(doc, "async function sendReport(")
    assert "if (!message) { $(\"report-msg\").focus(); return; }" not in send
    empty = send[send.index("if (!message) {"):]
    empty = empty[:empty.index("return;")]
    assert 'showReportError("Please describe what went wrong.");' in empty
    assert ('$("report-msg").addEventListener("input", () => '
            '$("report-error").classList.remove("show"));') in doc
    code = _js_chunk(doc, "const REPORT_LOG_ONLY_MESSAGE") + "\n" + \
        _js_chunk(doc, "function reportMessage(")
    out = _node_json(tmp_path, "msg.mjs", code + """
console.log(JSON.stringify({
  logOnly: reportMessage("  \\n ", true),
  none: reportMessage("", false),
  typed: reportMessage(" it broke ", true),
  typedNoLog: reportMessage("it broke", false),
}));
""")
    assert out["logOnly"] == "Debug log sent from Settings (no description given)."
    assert out["none"] == ""
    assert out["typed"] == "it broke" and out["typedNoLog"] == "it broke"


def _dbg_rec_code(doc):
    at = doc.index("\nconst DBG_REC_KEY") + 1
    end = doc.index("\nfunction dbgRecResume(", at)
    return doc[at:doc.index("\n}\n", end) + 3]


def test_debug_recording_caps_persists_and_resumes(doc, tmp_path):
    """Newest lines win on both caps, the header survives them, storage is
    written only on save (the flush), a reload resumes rather than restarts,
    and a discard only ever removes the recording of a setting that is off."""
    code = _dbg_rec_code(doc)
    out = _node_json(tmp_path, "rec.mjs", f"""
const ls = {{}};
let writes = 0;
const localStorage = {{ getItem: (k) => (k in ls ? ls[k] : null),
  setItem: (k, v) => {{ writes++; ls[k] = v; }}, removeItem: (k) => {{ delete ls[k]; }} }};
let dbgOn = true;
function buildVersion() {{ return "v-test"; }}
function reportLogHeader() {{ return ["PocketTUI debug log", "started: now", ""]; }}
{code}
const got = {{}};
dbgRecStart();
got.startWrites = writes;
for (let i = 0; i < 4100; i++) dbgRecPush("line " + i);
got.writesBeforeSave = writes;
dbgRecSave(); dbgRecSave();
got.writesAfterSave = writes;
let r = dbgRecLoad();
got.count = r.lines.length;
got.first = r.lines[0];
got.head = r.head;
// The char cap: long lines evict by size well before 4000 of them.
dbgRecStart();
for (let i = 0; i < 400; i++) dbgRecPush(String(i).padEnd(1000, "."));
dbgRecSave();
r = dbgRecLoad();
got.bigCount = r.lines.length;
got.bigChars = r.chars <= DBG_REC_CHARS;
got.bigLast = r.lines[r.lines.length - 1].slice(0, 3);
// A reload: memory gone, storage kept, the same recording carries on.
dbgRec = null;
dbgRecResume();
got.resumed = dbgRec.lines.length === got.bigCount + 1 &&
  dbgRec.lines[dbgRec.lines.length - 1].startsWith("--- resumed after reload");
got.text = dbgRecText({{ head: ["h"], lines: ["a", "b"] }});
// Discard while on does nothing; while off, it removes the stored copy.
dbgRecSave();
dbgRecDiscard();
got.keptWhileOn = DBG_REC_KEY in ls;
dbgOn = false; dbgRecHeld = true;
dbgRecDiscard();
got.goneWhenOff = !(DBG_REC_KEY in ls) && !dbgRecHeld;
// A corrupt store reads as none.
ls[DBG_REC_KEY] = "{{nope";
got.corrupt = dbgRecLoad();
console.log(JSON.stringify(got));
""")
    assert out["startWrites"] == 1
    assert out["writesBeforeSave"] == 1
    assert out["writesAfterSave"] == 2
    assert out["count"] == 4000 and out["first"] == "line 100"
    assert out["head"] == ["PocketTUI debug log", "started: now", ""]
    assert 250 <= out["bigCount"] < 400 and out["bigChars"] and out["bigLast"] == "399"
    assert out["resumed"] is True
    assert out["text"] == "h\na\nb"
    assert out["keptWhileOn"] is True and out["goneWhenOff"] is True
    assert out["corrupt"] is None


def test_report_body_fits_the_log_under_the_endpoint_limits(doc, tmp_path):
    """A log that would take the report over the endpoint's byte or char cap
    loses its oldest lines at send time; the header stays and the cut is
    marked, so the endpoint never refuses it or cuts the header off."""
    consts = "\n".join(_js_chunk(doc, c) for c in (
        "const REPORT_MAX_BODY", "const REPORT_MAX_LOG"))
    body = _js_chunk(doc, "function reportBody(")
    out = _node_json(tmp_path, "body.mjs", f"""
{consts}
{body}
const fields = {{ message: "m", email: "", diag: "", website: "" }};
const got = {{}};
got.none = JSON.parse(reportBody(fields, null));
got.small = JSON.parse(reportBody(fields, {{ head: ["H"], lines: ["a", "b"] }})).log;
// Non-ASCII: under the char cap, over the byte cap as UTF-8.
const wide = [];
for (let i = 0; i < 3000; i++) wide.push(i + " " + "日本語".repeat(40));
let raw = reportBody(fields, {{ head: ["HEAD"], lines: wide }});
let log = JSON.parse(raw).log;
got.wideBytes = new TextEncoder().encode(raw).length <= REPORT_MAX_BODY;
got.wideHead = log.split("\\n")[0];
got.wideMarker = / earlier lines dropped to fit the report]$/.test(log.split("\\n")[1]) &&
  log.split("\\n")[1].startsWith("[");
got.wideLast = log.endsWith("2999 " + "日本語".repeat(40));
got.wideKeptBytes = new TextEncoder().encode(raw).length;
// ASCII over the char cap.
const ascii = [];
for (let i = 0; i < 3000; i++) ascii.push(String(i).padEnd(100, "x"));
log = JSON.parse(reportBody(fields, {{ head: ["HEAD"], lines: ascii }})).log;
got.asciiChars = log.length <= REPORT_MAX_LOG;
got.asciiHead = log.startsWith("HEAD\\n[");
got.asciiKept = log.length;
console.log(JSON.stringify(got));
""")
    assert "log" not in out["none"]
    assert out["small"] == "H\na\nb"
    assert out["wideBytes"] and out["wideHead"] == "HEAD" and out["wideMarker"] and out["wideLast"]
    # Only what had to go: the kept part fills most of the byte cap.
    assert out["wideKeptBytes"] > 300 * 1024
    assert out["asciiChars"] and out["asciiHead"] and out["asciiKept"] > 250 * 1024


def test_browser_zoom_scales_the_frame_not_the_page(doc):
    """The pane's zoom is a transform on the iframe, never the page's own.

    A proxied document told to zoom itself reports rects with the factor in
    them and applies it again to any length written back from one, which puts
    every rect-positioned overlay (jQuery .offset() into a select2 list, a
    date picker, a tooltip) at factor times where it belongs. Scaling the
    frame element leaves the page a CSS pixel of its own and still reflows it,
    because the frame is laid out at 1/factor of the pane.
    """
    assert "function browserApplyZoom(" in doc
    assert "frame.style.transform = factor === 1" in doc
    assert "pockettui-zoom" not in doc
    css = (SRC / "styles.css").read_text(encoding="utf-8")
    rule = re.search(r"\.browser-frame \{[^}]*\}", css).group(0)
    assert "transform-origin: 0 0;" in rule


def test_the_browser_pane_carries_one_zoom_key_and_a_star(doc):
    """Zoom is a key and a panel, and the pane's other new key is the bookmark.

    The two zoom keys are gone from the row itself — the panel under the one
    key is the only place a minus and a plus are left, which is what frees the
    slots on a pane that is 360px wide docked.
    """
    assert 'id="btn-browser-zoom"' in doc
    assert 'id="btn-browser-star"' in doc
    assert "btn-browser-zoom-out" not in doc and "btn-browser-zoom-in" not in doc
    for ident in ("browser-zoom-minus", "browser-zoom-pct", "browser-zoom-plus"):
        assert f'id="{ident}"' in doc, ident
    # The panel still draws the pair's glyphs, so the sprite keeps them.
    assert 'id="i-zoom-out"' in doc and 'id="i-zoom-in"' in doc
    assert 'id="i-m-star"' in doc and 'id="i-m-star-fill"' in doc


def test_the_computers_network_is_a_frame_that_cannot_take_the_top_window(doc):
    """The way through for a page that cannot run framed: an app written to be
    the top window (a portal reading top.EPCM through its views) is fetched
    under the computer's other permission and drawn in the same frame on the
    backend's real origin, so it is a page in its own right. There is no key
    for it any more (founder, 2026-09-24): the landing ladder puts a tab there
    by itself, so the frame keeps a sandbox that grants its origin back and
    withholds the top window, and a frame-breaking page throws instead of
    taking the app away."""
    assert 'id="btn-browser-tab"' not in doc
    assert '#btn-browser-tab' not in doc
    assert "Use the computer's network for this tab" not in doc
    assert "function syncBrowserLan(" not in doc
    assert '"browse_tab"' in doc or "hasCapStrict(\"browse_tab\")" in doc
    # No window of the device's own is opened any more — the founder asked for
    # the page in the pane, and nothing here should say otherwise.
    assert "Open in its own window" not in doc
    assert 'window.open("", "_blank")' not in doc
    # The mode is one attribute and the frame is replaced to change it: a
    # sandbox list is read when a frame loads, not when it is set. The list is
    # the template's with allow-same-origin added, never one without a sandbox,
    # except for a PDF, whose viewer is a plugin no sandbox lets run.
    frame = doc[doc.index("function browserFrame("):]
    frame = frame[:frame.index("\n}\n")]
    assert ("  if (tab.lan && tab.pdf) tab.frame.removeAttribute(\"sandbox\");\n"
            "  else if (tab.lan) {\n"
            "    tab.frame.setAttribute(\"sandbox\", tab.frame.getAttribute(\"sandbox\")"
            " + \" allow-same-origin\");\n"
            "  }") in frame
    tpl = doc[doc.index('<template id="browser-frame-tpl">'):]
    tpl = tpl[:tpl.index("</template>")]
    assert "allow-top-navigation" not in tpl and "allow-same-origin" not in tpl
    assert "function browserSetLan(" in doc and "function browserFlipLan(" in doc
    # A tab that has loaded nothing yet goes in through the hop that wipes this
    # origin's storage, never straight to the proxied page: the shell may once
    # have been served from this same address, and its pairing token would
    # still be sitting there. Past that hop the pages are ordinary ones —
    # re-entering would wipe what the page itself has since put there.
    assert '"/enter?to=" + encodeURIComponent(' in doc
    assert "target = tab.primed ? proxied : browserEnterUrl(proxied, rec);" in doc


def test_the_pane_carries_the_way_out_of_the_pane(doc):
    """The founder's arrow: this page in the browser the device runs, rather
    than in the pane. A tester had asked where the
    address a webapp printed went — before the pane it opened on their own
    machine, and since the pane it opens in the pane. The key is the way back
    to that, and an address the device cannot reach on its own goes out as the
    computer's own copy of the page (the tab flavour, the one the landing
    ladder already mints), which is what the relay did for a tapped localhost
    link."""
    assert 'id="btn-browser-out" hidden' in doc
    said = "Open this page in your browser"
    assert f'aria-label="{said}"' in doc and f'title="{said}"' in doc
    # An arrow leaving its box, from the side panes' glyph set.
    assert 'id="i-m-external"' in doc and 'href="#i-m-external"' in doc
    # A key inside the address capsule, left of reload, on the phone and
    # docked alike (founder, v0.9.170 follow-up): docked it is not hidden and
    # the more menu carries no row for it.
    wrap = doc[doc.index('<div id="browser-url-wrap">'):]
    wrap = wrap[:wrap.index("</div>")]
    assert wrap.index('id="browser-url"') < wrap.index('id="btn-browser-out"') < wrap.index('id="btn-browser-reload"')
    assert 'data-more="Open in your browser"' not in doc
    assert ':is(#screen-browser, #screen-browser-2).docked #browser-zoom-wrap { display: none; }' in doc
    assert ':is(#screen-browser, #screen-browser-2).docked :is(#browser-zoom-wrap, #btn-browser-out) { display: none; }' not in doc
    assert 'const keys = [...pane.querySelectorAll("[data-more], [data-more-narrow]")].filter((k) => !k.hidden' in doc
    assert "#btn-browser-out[hidden] { display: none; }" in doc
    # Nothing to hand over is the one state it is not in: a tab with no address
    # yet, which is what a new tab is until it lands somewhere.
    assert 'out.hidden = !browserUrlIn(tab);' in doc
    # The press opens a tab of the device's own browser and leaves this one
    # alone — an anchor click, because Safari's window.open returns null on the
    # noopener path (08-links.js's openUrl, for the same reason).
    assert "function browserOpenOutside(" in doc
    assert 'a.target = "_blank";' in doc
    assert "function browserOutPress(" in doc
    assert 'q("btn-browser-out").addEventListener("click"' in doc
    # A private address goes out as the computer's copy of the page, through
    # the same mint and the same Clear-Site-Data hop the landing ladder uses.
    assert "browserEnterUrl(browserProxied(url, rec), rec)" in doc
    assert ("toast(\"This address is only reachable from the computer;\"\n"
            "            + \" update it to open such pages here\");") in doc
    # And a streamed tab has it in its own menu, where the page's other
    # commands are (43-full-browser.js).
    assert 'item("Open in your browser", () => cb.openExternal());' in doc
    assert "openExternal: () => browserOutPress(tab)," in doc


def test_a_pdf_is_drawn_where_a_plugin_can_run(doc):
    """The founder opened a PDF in a proxy tab and got Chrome's own "This page
    has been blocked": the viewer is a plugin, and a plugin never runs inside
    the sandbox those frames carry. The backend answers such a document with a
    card that names the PDF (browse_pdf_response in app.py), and the pane shows
    it the only two ways there are — the same frame without the sandbox, served
    as a page in its own right, or the computer's own Chrome."""
    assert 'if (d.type === "pockettui-pdf") {' in doc
    assert "function browserPdfShow(" in doc and "function browserPdfLeave(" in doc
    # The tab is on the PDF, not on the card: the address field, the chip, the
    # record and the arrow all read the tab.
    assert ("  browserPush(tab, url);\n"
            '  if (name) { tab.title = name; tab.titleFor = url; }') in doc
    # The other flavour first, taken through the same flip the landing ladder
    # makes rather than a second way of doing it, for this document, with the
    # flavour the tab had remembered so the tab can be given it back.
    assert "function browserFlipLan(" in doc
    assert ("    tab.lanBefore = tab.lan;\n"
            "    tab.pdf = url;\n"
            "    browserFlipLan(tab, true);") in doc
    assert "  if (browserTabAllowed()) {" in doc
    # Then the stream, for that document alone: no host goes on the streamed
    # record for the sake of one file, which is what browserSetFull does not do.
    assert ('    toast("PDFs stream from the computer\'s Chrome");\n'
            "    browserSetFull(tab, true);") in doc
    assert "  if (tab.pdfAsked) {" in doc
    assert ('    toast("Use the arrow in the address field to open this PDF'
            ' in your browser");') in doc
    # And the tab's own flavour back at its next address, in the navigation that
    # is already being made.
    assert "  if (tab.pdf && url !== tab.pdf) browserPdfLeave(tab);" in doc
    # The frame made for the PDF has no sandbox, so it is given up at the next
    # address even when the flavour stays.
    assert ("  if (!!tab.lan !== back || (tab.frame && !tab.frame.hasAttribute(\"sandbox\"))) {\n"
            "    browserFlipLan(tab, back);") in doc
    # A PDF has no shim in it to report its landing, and the arrow reads the
    # answer the user gave rather than the one the document took.
    assert "    if (tab.pdf) return;" in doc
    assert "  if (tab.pdf ? tab.lanBefore : tab.lan) return true;" in doc


# The addresses the key hands to the computer rather than to this device's
# browser, run as the shell runs them. A table rather than a reading of the
# source: the rule is four lists in a trench coat, and only the answers matter.
ADDRESS_CASES = [
    ("localhost", True),
    ("LocalHost", True),
    ("127.0.0.1", True),
    ("127.1.2.3", True),
    ("0.0.0.0", True),
    ("10.1.2.3", True),
    ("172.20.0.1", True),
    ("172.16.0.1", True),
    ("172.31.255.1", True),
    ("192.168.1.5", True),
    ("169.254.10.1", True),
    ("[::1]", True),
    ("dev.local", True),
    ("printer.lan", True),
    ("wiki.internal", True),
    ("gpu.localnet", True),        # the suffix an institute hands out
    ("mybox", True),               # a name with no dot in it is a LAN name
    ("mybox.", True),              # a root dot is not part of the name
    # Public, every one of them: the device reaches these on its own, and the
    # computer has nothing to add.
    ("172.32.0.1", False),         # just outside 172.16/12
    ("172.15.0.1", False),
    ("11.0.0.1", False),
    ("example.net", False),
    ("box.example.net", False),
    ("8.8.8.8", False),
    ("", False),
    # This computer's own name, which is private-looking and the one address
    # every paired device does reach: the app itself is served from it.
    ("computer.example.net", False),
]


def test_the_way_out_tells_a_private_address_from_a_public_one(doc, tmp_path):
    """Which of the two ways a press takes, run rather than read. The shell
    answers it with 08-links.js's list — the terminal's own, so a link tapped
    there and a page in the pane cannot disagree — plus the institute suffix and
    minus the backend's own name, and those two corrections are what this pins.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not on PATH")
    src = "\n".join(_js_chunk(doc, name) for name in (
        "const PRIVATE_HOST_SUFFIXES", "function backendHost",
        "function isPrivateHost", "function browserAddressIsPrivate"))
    harness = f"""
const cfg = {{}};
globalThis.location = {{ href: "https://pockettui.com/" }};
function apiURL(p) {{ return "https://computer.example.net/" + p; }}
{src}
const cases = {json.dumps(ADDRESS_CASES)};
console.log(JSON.stringify(cases.map(([h]) => browserAddressIsPrivate(h))));
"""
    f = tmp_path / "addr.mjs"
    f.write_text(harness, encoding="utf-8")
    out = subprocess.run([node, str(f)], check=True, capture_output=True)
    got = json.loads(out.stdout.decode())
    assert got == [want for _, want in ADDRESS_CASES], list(
        zip([h for h, _ in ADDRESS_CASES], got))


def _js_chunk(doc, head):
    """One top-level declaration out of the assembled shell, brace to brace.

    The fragments are concatenated verbatim, so a declaration starts at column
    zero and ends at the first line that is a lone closing brace — or, for a
    const, at its own semicolon."""
    at = doc.index("\n" + head) + 1
    if head.startswith("const"):
        return doc[at:doc.index(";\n", at) + 1]
    end = doc.index("\n}\n", at) + 3
    return doc[at:end]


def test_the_address_capsule_holds_the_page_mode_and_reload(doc):
    """Back, forward, then the mode key on the row (founder: visible, lit
    while on, a tooltip saying what it does), then Safari's capsule: a glyph
    at its left that only mirrors the tab's mode, the address, reload at its
    right. The capsule glyph opens no menu. The network key that sat beside
    the monitor key is gone (founder, 2026-09-24): the landing ladder puts a
    tab on the computer's network, and the glyph still says so."""
    at = {name: doc.index(f'id="{name}"')
          for name in ("btn-browser-back", "btn-browser-fwd", "browser-url-wrap",
                       "browser-url", "btn-browser-reload", "btn-browser-full")}
    mode = doc.index('<span class="browser-mode" aria-hidden="true">')
    assert (at["btn-browser-back"] < at["btn-browser-fwd"]
            < at["btn-browser-full"]
            < at["browser-url-wrap"] < mode < at["browser-url"]
            < at["btn-browser-reload"])
    assert "browser-mode-wrap" not in doc and "menuRows" not in doc
    assert "#btn-browser-fwd + #btn-browser-full { margin-left: 8px; }" in doc
    assert ".browser-mode { margin-left: 3px; pointer-events: none; cursor: default; }" in doc
    assert 'glyph.setAttribute("href", full ? "#i-m-monitor" : lan ? "#i-m-lan" : "#i-m-globe");' in doc
    # On is the accent over the pressed fill, not only the fill every hover has.
    assert ('.browser-topbar #btn-browser-full[aria-pressed="true"] {\n'
            "  color: var(--umber);\n"
            "  background: linear-gradient(var(--umber-soft), var(--umber-soft)), var(--m-fill2);") in doc
    # Unfocused, the field shows the host; focused, the whole address.
    assert "f.value = document.activeElement === f ? browserFieldUrl : browserHostOf(browserFieldUrl);" in doc


def test_a_tab_is_a_proxy_tab_unless_its_host_is_remembered(doc):
    """The proxy is what a tab is — it runs in the browser being read, so it is
    quick and its sound and video are the device's own — and the stream is where
    the pages the proxy cannot serve go. Which pages those are is remembered by
    host: the key on the address row puts a site on the stream and takes it off
    again, and every tab opened on a remembered host is streamed from its first
    navigation. The switch in Settings is the other way in, for a machine whose
    browser is wanted for everything. The key is a toggle per tab, and a
    streamed tab is never on the computer's network flavour as well: a page
    fetched by a browser running on the computer is on the computer's network
    already."""
    assert 'id="btn-browser-full" hidden' in doc
    off = "Stream this site from the computer's Chrome"
    on = "Streaming from the computer's Chrome — press to go back to the proxy"
    assert f'aria-label="{off}"' in doc and f'title="{off}"' in doc
    assert f'"{on}"' in doc
    assert '+ (host ? " (remembered for " + host + ")" : "");' in doc
    assert "function syncBrowserFull(" in doc and "function browserSetFull(" in doc
    # The default, and the two ways past it: the capability strictly checked,
    # the switch that streams everything, and the hosts that are remembered.
    assert ('  if (!hasCapStrict("browser_full")) return false;\n'
            "  return cfg.browserStreamAll || browserStreamsHost(url);") in doc
    assert "pockettui_browser_stream_all" in doc
    assert "pockettui_browser_stream_hosts" in doc
    assert 'id="browser-stream-toggle"' in doc
    assert ">Stream every tab from the computer's Chrome<" in doc
    # The record is written by the key, on the address the tab is on, and read
    # back by every navigation a proxy tab makes.
    assert "browserRememberStream(browserUrlIn(tab), true);" in doc
    assert "browserRememberStream(browserUrlIn(tab), false);" in doc
    assert ("  } else if (!tab.fullMode && browserStreamsHost(url)) {" in doc)
    # A page the proxy cannot serve hands itself over, and says why.
    assert 'if (d.type === "pockettui-stream") {' in doc
    assert ('"Google wants a real browser here; streaming it from the computer"'
            in doc)
    assert '"Sign-in pages stream from the computer\'s Chrome"' in doc
    assert '"The computer has no browser to stream from"' in doc
    # And the sites on the record are readable, and forgettable, from Settings.
    assert 'id="browser-stream-hosts"' in doc
    assert "function browserSyncStreamHosts(" in doc


def test_a_landing_the_proxy_did_not_serve_is_put_back_then_laddered(doc):
    """A proxied page that sets location.href to a root-relative path leaves the
    proxy's mount: the frame is sandboxed, so there is no hook to catch it, and
    what lands under `tailscale serve` is the front's bare 404 with the pane's
    address bar still showing the site. Everything the proxy does serve reports
    itself with a pockettui-* message, so a landing that says nothing inside the
    watchdog's window is that escape. The first one is loaded again in the proxy,
    on the address the pane last knew; only a second one soon after is a landing
    that did not work, and it goes to the landing ladder like every other
    failure. YouTube escapes this way and plays in the proxy, and remembering
    its host put it on the stream for good."""
    assert 'tab.frame.addEventListener("load", () => browserWatchLanding(tab));' in doc
    assert "function browserWatchLanding(" in doc
    assert "const BROWSER_LAND_WAIT = 1200;" in doc
    assert "const BROWSER_ESCAPE_AGAIN = 10000;" in doc
    # Every message from the frame counts as the document speaking, whatever it
    # had to say.
    assert ('if (typeof d.type === "string" && d.type.indexOf("pockettui-") === 0) {\n'
            "    tab.heardAt = Date.now();") in doc
    # Not for a tab that is already streamed, not for a load the pane started and
    # has had no report of yet.
    assert "    if (browserIsFull(tab)) return;" in doc
    assert "    if (tab.navigating) return;" in doc
    # A landing that held clears the count.
    assert ("    if (tab.heardAt >= at - BROWSER_LAND_GRACE) {         // the proxy's own page\n"
            "      // Held for the whole window with nothing newer landing, so whatever left\n"
            "      // before is not leaving on every load.\n"
            "      tab.escapes = 0;") in doc
    body = doc[doc.index("function browserWatchLanding("):]
    body = body[:body.index("\n}\n")]
    # First escape: back into the proxy, silently; second: the ladder, this tab
    # only, with nothing remembered.
    assert "tab.escapes = (again ? tab.escapes : 0) + 1;" in body
    assert "tab.escapedAt = { url: url, at: now };" in body
    assert ("    if (tab.escapes < 2) {\n"
            "      browserNavigateIn(tab, url, false);\n"
            "      return;\n"
            "    }") in body
    assert '    browserLandFailed(tab, "left the proxy twice", true);' in body
    assert "browserSwapMode(tab, true);" not in body
    assert "browserRememberStream" not in body
    assert "This site left the proxy" not in doc
    # The proxy's own hand-off still remembers the host.
    hand = doc[doc.index("function browserHandOff("):]
    hand = hand[:hand.index("\n}\n")]
    assert "browserRememberStream(url, true);" in hand
    # A streamed tab is zoomed on the computer — there is no element here to
    # scale, only a picture of one — and its history is the real browser's.
    assert "tab.full.setZoom(factor);" in doc
    assert 'browserFullSend(tab, delta < 0 ? "back" : "fwd");' in doc
    # Closing a tab closes the page on the computer; closing the pane does not,
    # for the reason a frame keeps its document.
    assert 'browserFullSend(tab, "close");' in doc
    assert "function browserHideFulls(" in doc


def test_a_page_that_did_not_land_is_tried_on_the_computers_network_once(doc):
    """The landing ladder that replaced the network key (founder, 2026-09-24).
    Whatever used to raise the hint bar, or stream a page that left the proxy
    twice, now asks the ladder: a proxy tab is loaded again, silently and once,
    in the computer's network flavour; a tab already there, or a computer that
    cannot give it, gets the hint bar as before. Nothing is written for the
    host, the pane's record or the tabs the page opens, and the flavour lasts
    until the tab is sent to another host."""
    fail = _js_chunk(doc, "function browserLandFailed(")
    assert "  if (tab.lanTrying) return;" in fail
    assert ("  if (browserLanNext(tab)) browserLanRetry(tab, reason, escaped);\n"
            "  else browserLandLast(tab, reason, escaped);") in fail
    nxt = _js_chunk(doc, "function browserLanNext(")
    assert ("  return !demoMode && !tab.lan && !tab.pdf && !browserIsFull(tab)"
            " && browserTabAllowed();") in nxt
    retry = _js_chunk(doc, "async function browserLanRetry(")
    # The user's own navigation, a closed tab and a torn-down pane all win over
    # a retry that was waiting for its token; the stale watchdog timer is
    # retired with the frame.
    assert "  const rec = browserTabTokenFresh() || await browserEnsureTabToken();" in retry
    assert "  if (!browserAlive(tab, gen) || tab.navs !== navs) return;" in retry
    assert "  if (!rec) { browserLandLast(tab, reason, escaped); return; }" in retry
    assert "  tab.landGen++;\n  browserSetLan(tab, true);" in retry
    for body in (fail, nxt, retry):
        assert "browserRememberStream" not in body
        assert "localStorage" not in body and "cfg." not in body
    # Every failure the hint bar was raised on goes through the ladder now, and
    # the hint itself is only ever its last step (browserLandLast).
    assert doc.count("browserHint(tab, ") == doc.count("browserHint(tab, reason)") == 2
    assert 'browserLandFailed(tab, "status " + d.status' in doc
    assert 'if (ladder) browserLandFailed(tab, "error " + (code || "?"));' in doc
    assert 'if (d.busted) browserLandFailed(tab, "top navigation blocked");' in doc
    assert 'else if (d.empty) browserLandFailed(tab, "empty page");' in doc
    # A new host starts on the proxy again; back, forward and reload do not.
    assert ("  if (push && tab.lan && !tab.pdf\n"
            "      && browserHostOf(url) !== browserHostOf(browserUrlIn(tab))) {\n"
            "    browserFlipLan(tab, false);\n"
            "  }\n"
            "  tab.navs++;") in doc
    # No inheritance by the tabs a page opens, and nothing in the record.
    assert "function browserMakeTab() {" in doc
    assert "browserMakeTab(tab.lan)" not in doc
    assert "{ url: u, lan: true }" not in doc
    # No step from a streamed tab down to the flavour is left anywhere.
    assert "browserFlipLan(tab, true);" in doc
    assert doc.count("browserFlipLan(tab, true);") == 1        # the PDF's


def test_a_window_a_streamed_page_opens_becomes_a_tab_of_the_pane(doc):
    """window.open in a streamed page makes a target on the computer that the
    pane knows nothing about, so the backend offers it (`newtab`) and the pane
    answers with `show` or `close`. Answered the way a browser does: a tab in
    front, adopting the page that is already loading in that target rather than
    loading it again — and at the cap the tab it was opened from goes there
    instead, because spending it beats the click going nowhere."""
    assert 'if (msg.type === "newtab")' in doc
    assert "function browserPopup(" in doc
    assert "const tab = browserMakeTab();" in doc
    assert "tab.fid = String(msg.tab);" in doc
    assert 'tab.target = String(msg.targetId || "");' in doc
    # The pane's own ids are "t<n><rand>" and the computer's popups are "p<n>",
    # so an adopted id can never be one this pane would mint for itself.
    assert 'return "t" + browserFidN + Math.random().toString(36).slice(2, 8);' in doc
    assert 'fullLink.send({ type: "close", tab: msg.tab });' in doc


def test_a_popup_opens_in_the_mode_its_site_would_get(doc):
    """A window a streamed page opens is adopted streamed only when its own site
    would be: a remembered host, the stream-all switch, or a sign-in page the
    opener's session lives behind. Anything else (a YouTube link on a streamed
    site) is closed on the computer and opened as a proxy tab, where it has
    sound. The sign-in list mirrors the backend's BROWSE_HANDOFF_HOSTS."""
    body = doc[doc.index("function browserPopup("):]
    body = body[:body.index("\n}\n")]
    assert ('if (url && url !== "about:blank" && !browserFullWanted(url) '
            "&& !browserSignInPage(url)) {") in body
    decide = body.index("!browserFullWanted(url)")
    assert body.index('fullLink.send({ type: "close", tab: msg.tab });') > decide
    assert "browserOpenFrom(from, url);" in body
    assert body.index("browserOpenFrom(from, url);") < body.index("tab.fullMode = true;")
    assert "const BROWSER_SIGNIN_HOSTS = {" in doc
    assert "BROWSE_HANDOFF_HOSTS in" in doc
    app = (REPO / "app.py").read_text()
    block = app[app.index("BROWSE_HANDOFF_HOSTS: dict = {"):]
    block = block[:block.index("}")]
    js = doc[doc.index("const BROWSER_SIGNIN_HOSTS = {"):]
    js = js[:js.index("};")]
    assert (sorted(re.findall(r'"([^"]+)":', block))
            == sorted(re.findall(r'"([^"]+)":', js)))


def test_what_a_streamed_page_asks_is_answered_by_the_pane(doc):
    """A dialog, an HTTP challenge and a file input each stop the page on the
    computer until an answer goes back over the pane's socket.

    The dialogs are the app's own sheets — a page's confirm() is the same
    question in the same words as every other question the app asks — with the
    alert's second answer taken away, since an alert has none. The other two are
    drawn over the picture of the page they belong to: with two panes open and
    tabs behind them there would be no saying whose challenge, or whose file
    dialog, a sheet in the middle of the window was.
    """
    assert 'else if (msg.type === "dialog") view.dialog(msg);' in doc
    assert 'else if (msg.type === "auth") view.auth(msg);' in doc
    assert 'else if (msg.type === "filechooser") view.chooser(msg);' in doc
    assert 'send({ type: "dialog", tab: tabId, accept: accept, text: typed });' in doc
    assert 'await appConfirm(text, { confirmLabel: "OK", okOnly: true, danger: false });' in doc
    assert '$("btn-confirm-cancel").hidden = !!opts.okOnly;' in doc
    assert 'await appConfirm("Leave this page?",' in doc
    # A queue rather than one sheet over another: appConfirm and appPrompt share
    # one resolver, and a second question raised over the first would leave the
    # first page stopped with nobody left to answer it. A background tab's
    # dialog waits for its tab and marks its chip meanwhile.
    assert "function fbAskTurn(" in doc
    assert "tab.chip.classList.toggle(\"ask\", !!(tab.full && tab.full.asking()));" in doc
    # The challenge sheet and the file bar, in the view's own markup.
    assert '<div class="fb-auth" hidden></div><div class="fb-ask" hidden></div>' in doc
    assert 'type: "password"' in doc
    assert 'send({ type: "auth", tab: tabId, cancel: true });' in doc
    # A file input needs a gesture and the page's own press was spent on the
    # canvas, so the bar's button is the gesture that opens the picker.
    assert "function pickFiles(" in doc and "input.click();" in doc
    assert 'send({ type: "files", tab: tabId, paths: paths });' in doc
    assert 'apiURL("api/browser/upload?name=" + encodeURIComponent(file.name))' in doc
    # As many as the op will pass on, said in both files.
    app_py = (REPO / "app.py").read_text(encoding="utf-8")
    assert "const FB_FILES_MAX = 32;" in doc
    assert "BROWSER_FILES_MAX = 32" in app_py


def test_a_download_the_computers_browser_makes_comes_to_this_device(doc):
    """The browser is on the computer, so that is where the file lands. The pane
    says so while it happens and then brings it over — small ones without being
    asked, since the device that asked is the device it was wanted on, and big
    ones on a yes, because that transfer is itself worth a question."""
    assert "function browserDownloaded(" in doc
    assert 'if (msg.type === "download")' in doc
    assert "const BROWSER_DL_MAX = 200 * 1024 * 1024;" in doc
    assert ("if (total && total <= BROWSER_DL_MAX) { downloadFile(path, name, total); return; }"
            in doc)
    assert 'toast("Download cancelled");' in doc


def test_a_chip_carries_its_pages_icon_and_says_when_it_was_given_up(doc):
    """Two things a streamed tab knows about itself that a chip can show: the
    icon the page sent, and that the computer gave its page up to stay inside
    the memory cap — which keeps the tab, so showing it again loads it. An
    absent favicon key is "nothing new" rather than "no icon"."""
    assert 'if (typeof msg.favicon === "string") tab.icon = msg.favicon;' in doc
    assert 'if (typeof msg.discarded === "boolean") tab.discarded = msg.discarded;' in doc
    assert 'icon = el("img", { class: "tab-icon", alt: "" });' in doc
    assert 'tab.chip.classList.toggle("dim", !!tab.discarded);' in doc
    css = (SRC / "styles.css").read_text(encoding="utf-8")
    assert re.search(r"\.tab-icon \{[^}]*width: 14px;", css)
    # The browser swapped under its tabs to stay inside the cap is a line, not
    # an overlay: the tab each pane was showing is already coming back.
    assert 'if (msg.code === "restarted")' in doc


def test_a_folded_row_stops_streaming_and_the_profile_can_be_cleared(doc):
    """A row the column folds away behind the other one's expand is
    display:none, which is nowhere to paint a picture arriving many times a
    second — so the stream stops there exactly as it does when the pane closes.
    And the one place the browsing session lives is a directory on the computer,
    which Settings can throw away once the panes have given up their pages."""
    assert "onFold: (hidden) => browserSetFolded(hidden)," in doc
    assert 'if (inst && inst.onFold) inst.onFold(cls === "side-hidden");' in doc
    assert "function browserSetFolded(" in doc
    assert 'id="btn-browser-clear"' in doc
    assert ">Clear browsing data<" in doc
    assert "async function browserClearProfile(" in doc
    assert 'apiURL("api/browser/reset")' in doc
    # Refused while a tab is open there, so the tabs go first — and a 409 in the
    # moment after that is the race, not the answer.
    assert "for (const pane of Object.values(browserPanes)) pane.clearFulls();" in doc
    assert "if (r.status !== 409) break;" in doc
    assert 'toast("Browser profile cleared");' in doc


def test_the_window_controls_sit_on_the_tool_row(doc):
    """Safari's tool row: the address in the middle, the page's and the pane's
    keys at its right end (star, zoom, the more menu, then expand and close
    after a short rule), and the tabs in a band of their own under it."""
    at = {name: doc.index(f'id="{name}"')
          for name in ("browser-url-wrap", "btn-browser-star",
                       "browser-zoom-wrap", "btn-browser-zoom",
                       "btn-browser-expand", "btn-browser-close",
                       "browser-tabs", "browser-tab-row", "btn-browser-newtab")}
    bar = doc.index('class="topbar browser-topbar"')
    tools = doc.index('<span class="browser-tools">')
    assert (bar < at["browser-url-wrap"] < tools < at["btn-browser-star"]
            < at["browser-zoom-wrap"] < at["btn-browser-zoom"]
            < at["btn-browser-expand"] < at["btn-browser-close"]
            < at["browser-tabs"] < at["browser-tab-row"] < at["btn-browser-newtab"])
    assert 'id="browser-tab-actions"' not in doc
    # Tabs are as wide as their names, capped, and shrink only when the row
    # would overflow; the row is as wide as its tabs, so the "+" follows the
    # last one, and a row too wide for the pane scrolls inside itself.
    css = (SRC / "styles.css").read_text(encoding="utf-8")
    chip = re.search(r"\.tab-chip \{[^}]*\}", css).group(0)
    assert "flex: 0 1 auto;" in chip and "min-width: 56px;" in chip and "max-width: 180px;" in chip
    row = re.search(r"#browser-tab-row \{[^}]*\}", css).group(0)
    assert "flex: 0 1 auto;" in row and "overflow-x: auto;" in row
    plus = re.search(r"#btn-browser-newtab \{[^}]*\}", css).group(0)
    assert "margin-left: 4px;" in plus and "flex: 0 0 26px;" in plus


def test_the_bookmarks_bar_is_a_row_of_links_not_a_second_row_of_tabs(doc):
    """Two rows of cards a few pixels apart read as one thing twice. The strip
    above the address row is the pane's tabs; this one is links, each one only
    the name of the page it saves — no star glyph before it."""
    assert 'el("span", { class: "bm-name" }, b.title || browserMarkName(url))' in doc
    assert 'svgIcon("i-star"), el("span", { class: "bm-name" }' not in doc
    # The title alone is what is capped and ellipsised; the link's own padding
    # sits outside it.
    assert ".bm-name {" in doc and "text-overflow: ellipsis;" in doc
    # No card: the border and the filled background the chips used are gone.
    body = doc[doc.index(".bm-chip {"):doc.index(".bm-del {")]
    assert "border: 1px solid" not in body and "var(--card-2)" not in body


def test_the_tab_strip_sits_under_the_tool_row(doc):
    """Where Safari puts it: the tool row, then the tabs, then the bookmarks,
    then the page."""
    assert (doc.index('class="topbar browser-topbar"') < doc.index('id="browser-tabs"')
            < doc.index('id="browser-bookmarks"') < doc.index('id="browser-wrap"'))


def test_the_pane_has_tabs_of_its_own(doc):
    """The pane is a browser: a strip of chips above the page, the lone tab
    included, and the button that opens another after the last of them.

    Every tab owns what the pane used to own once — its stack, where in it the
    frame is, and its own frame, kept in the wrap while the tab is off screen
    so coming back to it is not a reload. The frame is cut from the template
    the markup keeps, which is where the sandbox list lives; a frame built any
    other way would be a frame with other powers.
    """
    assert 'id="browser-tabs"' in doc
    assert 'id="btn-browser-newtab"' in doc
    assert 'title="New tab"' in doc
    # A "+" again: the network glyph moved to the key it now names, and a new
    # tab is the one thing a "+" has always meant.
    assert 'title="New tab"><svg><use href="#i-m-plus"/></svg>' in doc
    assert 'id="browser-frame-tpl"' in doc
    assert "function browserNewTab(" in doc and "function browserTab(" in doc
    assert "function browserShowTab(" in doc and "function browserCloseTab(" in doc
    assert "const BROWSER_TAB_MAX = 8;" in doc
    # The landing goes to the tab whose frame reported it, not to the one on
    # screen: a tab loading in the background keeps its own stack and name.
    assert "browserTabs.find((t) => t.frame && e.source === t.frame.contentWindow)" in doc
    # The laptop start page is gone with the button that opened it: the "+"
    # opens a tab in here now.
    assert "/start" not in doc and "browserStartUrl" not in doc
    # A tab remembers which of the modes it was left in, so a reload brings it
    # back the way it was: on the computer's own network, or running in the
    # computer's own browser (browserSeedMode).
    assert "function browserSeedMode(" in doc
    assert "tab.lan = !!(rec && rec.lan);" in doc
    assert "tab.fullMode = full || tab.lan ? false : null;" in doc


def test_a_session_switch_leaves_the_pane_one_empty_tab(doc):
    """The rail's stash puts every open strip away with the session being left,
    and the panes then drop their tabs: without that the next session's globe
    reopened the last session's tabs. Only the stash path asks for it; a pane
    closed and reopened in the same session keeps its pages. A pane that is
    closed at the switch but still holds pages is stashed too, as a record
    that restores without opening the pane."""
    assert ('    view.browser = browserStash("browser");\n'
            '    view.browser2 = browserStash("browser#2");\n') in doc
    assert "    browserTeardown(true);\n" in doc
    assert doc.count("browserTeardown(true)") == 1
    pane = doc[doc.index("function browserTeardown(fresh = false) {\n  const wasDocked"):]
    pane = pane[:pane.index("\n}\n")]
    assert ("  if (fresh) {\n"
            "    browserTabs = [browserNewTab()];\n"
            "    browserActive = 0;") in pane
    assert ("function browserTeardown(fresh = false) {\n"
            "  for (const pane of Object.values(browserPanes)) pane.teardown(fresh);") in doc
    # The closed pane's half: held pages are stashed and the stash is taken on
    # a switch even when nothing else is up.
    assert "  held: () => browserTabs.some((t) => t.idx >= 0 || !!t.title)," in doc
    assert "  return pane && (pane.isOpen() || pane.held()) ? pane.stash() : null;" in doc
    assert "  if (browserAnyOpen() || browserAnyHeld()) {" in doc
    assert ("    } else if (browserAnyHeld() && name !== currentSession && currentSession) {\n"
            "      stashFileView(currentSession, null);") in doc
    # And a record left closed goes back closed: no open, no history entry.
    restore = doc[doc.index("function browserRestore(s) {"):]
    restore = restore[:restore.index("\n}\n")]
    assert "  if (!s.docked) { syncBrowserNav(); return; }" in restore
    assert "pushState" not in restore


# A docked pane's expand is its session's (founder, 2026-10-24: expanding the
# explorer in one tmux session expanded it in the next). The stash carries it,
# the restore puts it back through the one setter, a teardown forgets it, and
# the remembered value (cfg) follows the pane on screen.
FILES_EXPAND_HARNESS = """
const cfg = {{ filesExpanded: {start} }};
const id = "files";
let filesExpanded = cfg.filesExpanded;
let filesDocked = false, filesOrigin = null, filesStack = [], filesPath = "";
let filesSyncedCwd = "", filesHeldAt = "", filesRef = "", filesRefRoot = "";
let filesRepo = null, filesRepoAsked = "", ws = null, wsHanded = false;
let filesHistoryOn = false, filesHistory = null, filesHistoryDiff = null;
let filesHistoryRoot = "", filesHistoryHanded = false, filesListStale = false;
let filesListY = 0, filesHistoryY = 0;
function filesHistoryEnd() {{}}
function syncHistoryView() {{}}
function filesScrollY() {{ return 0; }}
function filesScrollTo() {{}}
const full = [];
function sideSetFull(pane, on) {{ full.push([pane, on]); }}
function sideClaim() {{ return true; }}
function sideDrop() {{}}
function workspace() {{ return {{ setOn() {{}}, beforeResize() {{}}, afterResize() {{}} }}; }}
const cls = () => ({{ add() {{}}, remove() {{}}, toggle() {{}} }});
const root = {{ classList: cls(), querySelectorAll: () => [] }};
function q() {{ return {{ style: {{}} }}; }}
function $() {{ return {{ classList: cls() }}; }}
function clearRefState() {{}}
function filesClearListing() {{}}
function syncRefBar() {{}}
function syncRefActions() {{}}
function syncChrome() {{}}
function countOpen() {{}}
function cachedListing() {{ return null; }}
function applyListing() {{}}
function loadDir() {{ return Promise.resolve(true); }}
function navigateDir() {{ return Promise.resolve(true); }}
{fns}
const out = {{}};
{body}
console.log(JSON.stringify(out));
"""


def _files_expand(doc, tmp_path, start, body):
    fns = "\n".join(_js_chunk(doc, head) for head in (
        "function syncFilesExpand() {", "function filesSetExpanded(v) {",
        "function openDockedFiles(path, opts, primed) {", "function filesStash() {",
        "function filesTeardown() {", "function filesRestore(s) {"))
    return _node_json(tmp_path, "files_expand.mjs", FILES_EXPAND_HARNESS.format(
        start=start, fns=fns, body=body))


def test_the_docked_explorer_s_expand_goes_with_its_session(doc, tmp_path):
    """Session A expands its pane and is left: the record says expanded, the
    teardown forgets it (flag and cfg), session B's fresh dock opens
    collapsed, and each session's record brings back its own state."""
    out = _files_expand(doc, tmp_path, "false", """
openDockedFiles("/a");
filesSetExpanded(true);
const rec = filesStash();
out.stashed = rec.expanded;
filesTeardown();
out.afterTeardown = [filesExpanded, cfg.filesExpanded];
openDockedFiles("/b");
out.freshDock = [filesExpanded, cfg.filesExpanded, full[full.length - 1]];
const recB = filesStash();
filesTeardown();
filesRestore(rec);
out.restoredA = [filesExpanded, cfg.filesExpanded, full[full.length - 1]];
filesTeardown();
filesRestore(recB);
out.restoredB = [filesExpanded, cfg.filesExpanded, full[full.length - 1]];
""")
    assert out == {"stashed": True,
                   "afterTeardown": [False, False],
                   "freshDock": [False, False, ["files", False]],
                   "restoredA": [True, True, ["files", True]],
                   "restoredB": [False, False, ["files", False]]}


def test_restoring_a_collapsed_record_collapses_an_expanded_flag(doc, tmp_path):
    """The restore sets the record's expand before the pane is drawn, even
    when the flag going in says expanded."""
    out = _files_expand(doc, tmp_path, "true", """
filesRestore({ stack: [], path: "/b", origin: "screen-term", docked: true, expanded: false });
out.collapsed = [filesExpanded, cfg.filesExpanded, full];
""")
    assert out == {"collapsed": [False, False, [["files", False]]]}
    restore = _js_chunk(doc, "function filesRestore(s) {")
    assert "  if (filesDocked) { sideClaim(id); filesSetExpanded(!!s.expanded); }" in restore
    assert "syncFilesExpand()" not in restore


BROWSER_EXPAND_HARNESS = """
const cfg = {{ browserExpanded: {start} }};
const id = "browser";
let browserExpanded = cfg.browserExpanded;
let browserDocked = false, browserOpen = false, browserOriginFrom = null;
let browserGen = 0, browserActive = 0;
function browserNewTab() {{ return {{ stack: [], idx: -1, title: "", titleFor: "", lan: false }}; }}
let browserTabs = [browserNewTab()];
let browserParked = null;
function browserTab() {{ return browserTabs[browserActive]; }}
function browserShowTab() {{}}
const full = [];
function sideSetFull(pane, on) {{ full.push([pane, on]); }}
function sideClaim() {{ return true; }}
function sideDrop() {{}}
const cls = () => ({{ add() {{}}, remove() {{}}, toggle() {{}} }});
const root = {{ classList: cls() }};
function q(name) {{ return name === "btn-browser-expand" ? null : {{ style: {{}} }}; }}
function browserIsFull() {{ return false; }}
function browserCancelGrab() {{}}
function browserDropPages() {{}}
function browserDropLink() {{}}
function showBrowserZoomMenu() {{}}
function browserSetField() {{}}
function renderBrowserTabs() {{}}
function syncBrowserNav() {{}}
function syncBrowserFull() {{}}
function browserRemember() {{}}
function browserNormalize(u) {{ return u; }}
function browserSeedMode() {{}}
function browserCurrentUrl() {{ return ""; }}
function browserNavigate() {{}}
{fns}
const out = {{}};
{body}
console.log(JSON.stringify(out));
"""


def _browser_expand(doc, tmp_path, start, body):
    fns = "\n".join(_js_chunk(doc, head) for head in (
        "function syncBrowserExpand() {", "function browserSetExpanded(v) {",
        "function openDockedBrowser(opts) {", "function browserStash() {",
        "function browserTeardown(fresh = false) {\n  const wasDocked",
        "function browserRestore(s) {"))
    return _node_json(tmp_path, "browser_expand.mjs", BROWSER_EXPAND_HARNESS.format(
        start=start, fns=fns, body=body))


def test_the_docked_browser_s_expand_goes_with_its_session(doc, tmp_path):
    """The docked explorer's rule for the browser pane, including a collapsed
    record restored over an expanded flag."""
    out = _browser_expand(doc, tmp_path, "false", """
openDockedBrowser();
browserSetExpanded(true);
const rec = browserStash();
out.stashed = rec.expanded;
browserTeardown(true);
out.afterTeardown = [browserExpanded, cfg.browserExpanded];
openDockedBrowser();
out.freshDock = [browserExpanded, cfg.browserExpanded, full[full.length - 1]];
const recB = browserStash();
browserTeardown(true);
browserRestore(rec);
out.restoredA = [browserExpanded, cfg.browserExpanded, full[full.length - 1]];
browserTeardown(true);
browserSetExpanded(true);
browserRestore(recB);
out.restoredB = [browserExpanded, cfg.browserExpanded, full[full.length - 1]];
""")
    assert out == {"stashed": True,
                   "afterTeardown": [False, False],
                   "freshDock": [False, False, ["browser", False]],
                   "restoredA": [True, True, ["browser", True]],
                   "restoredB": [False, False, ["browser", False]]}


def test_a_switch_folds_the_expand_a_closed_pane_kept(doc):
    """A pane closed while it filled the main area is not stashed, so its
    expand would ride into the tapped session's first dock: the switch folds
    every row's expand once the leaving session's panes are down, before the
    tapped session's records are restored."""
    at = doc.index("    if (currentSession && name !== currentSession) {\n"
                   "      for (const id of Object.keys(sideInst)) sideSetExpanded(id, false);\n"
                   "    }\n")
    assert doc.index("    } else if (browserAnyHeld() && name !== currentSession && currentSession) {") < at
    assert at < doc.index("  if (fileViews.has(name)) restoreFileView(name);")


def test_the_pane_offers_the_stream_where_a_proxied_page_did_not_work(doc):
    """A bar over the page, naming the key that would fix it.

    The proxy serves pages it cannot make work, and until now the only thing
    that said so was a toast about the load. The bar is the offer: the monitor
    glyph so the key is recognised on the row afterwards, the words, one press
    that does what the key does, and a cross. Inside the wrap, so it covers the
    page it is about and never the address row; a class rather than an id,
    because the second pane is a copy of this markup.
    """
    assert 'class="browser-hint" hidden' in doc
    assert doc.index('class="browser-hint" hidden') > doc.index('id="browser-wrap"')
    assert doc.index('class="browser-hint" hidden') < doc.index('id="browser-frame-tpl"')
    assert 'class="browser-hint-glyph" aria-hidden="true"><use href="#i-m-monitor"/>' in doc
    assert ">Stream</button>" in doc
    assert 'class="browser-hint-x"' in doc
    assert "Not working here? Stream this site from the computer's Chrome" in doc
    # The ways a page says it did not work, and the one bar they all raise once
    # the landing ladder's network step is spent.
    assert "function browserHint(" in doc and "function browserShowHint(" in doc
    assert "const ladder = !BROWSE_HINT_SKIP[code];" in doc
    assert "if (BROWSE_WALL_CODES[d.status]) {" in doc
    assert 'if (d.type === "pockettui-health") {' in doc
    # Never twice for a site, never on a streamed tab, never where there is no
    # browser to stream from — and down again on the tab's next page.
    assert "browserHintShown[host]" in doc
    assert "if (browserIsFull(tab)) return;" in doc
    assert "if (tab === browserHintFor) browserHideHint();" in doc
    # And the first proxy page this device opens says what the key is for, once.
    assert "function browserHintTip(" in doc
    assert 'BROWSER_HINT_SEEN_KEY = "pockettui_browser_hint_seen"' in doc


def test_every_pane_tab_carries_the_proxys_own_sandbox_list(doc):
    """The iframe attribute and the CSP header have to agree word for word, or
    the stricter of the two wins and the page loses a capability it was
    granted. One template, so there is one list to agree with."""
    sandbox = ("allow-scripts allow-forms allow-popups allow-modals "
               "allow-downloads allow-popups-to-escape-sandbox")
    assert f'sandbox="{sandbox}"' in doc
    assert doc.count('sandbox="allow-scripts') == 1
    app_py = (REPO / "app.py").read_text(encoding="utf-8")
    assert f'BROWSE_SANDBOX = ("sandbox allow-scripts' in app_py
    # Spelled out here as well as in app.py, because this is the pinning: the
    # markup and the header are two files that must say the same thing.
    assert f"sandbox {sandbox}" in re.sub(r'"\s*\n\s*"', "", app_py)


def _term_tap_handler(doc):
    """The terminal's tap rule, from its window constant to the end of the
    #term-host click listener (the touchend pair reader sits in between)."""
    at = doc.index("\nconst TERM_DOUBLE_TAP_MS") + 1
    click = doc.index('$("term-host").addEventListener("click"', at)
    return doc[at:doc.index("\n});\n", click) + 5]


# Each case is (touch, alternate buffer, focus before, steps) -> where the caret
# is after every step. A step is ("tap", ms) for a touchstart/touchend pair at
# that event time, ("drag", ms) for one that travelled, or ("click", ms) for the
# click the browser synthesizes. Real iOS may deliver a pair's clicks late or
# drop the second one, so the pair is read from the touches alone. The
# alternate buffer is where Claude Code runs, so it must not change where a tap
# goes. On touch a single tap moves nothing, whichever field had the caret.
TERM_TAP_CASES = [
    ("touch single tap, keyboard down", True, False, None,
     [("tap", 0), ("click", 10)], [None, None]),
    ("touch single tap, box focused", True, False, "compose",
     [("tap", 0), ("click", 10)], ["compose", "compose"]),
    ("touch single tap, terminal focused", True, False, "term",
     [("tap", 0), ("click", 10)], ["term", "term"]),
    ("touch taps far apart", True, False, None,
     [("tap", 0), ("click", 10), ("tap", 900), ("click", 910)],
     [None, None, None, None]),
    ("touch double tap", True, False, None,
     [("tap", 0), ("click", 10), ("tap", 200), ("click", 210)],
     [None, None, "term", "term"]),
    ("touch double tap from the box", True, False, "compose",
     [("tap", 0), ("click", 10), ("tap", 200), ("click", 210)],
     ["compose", "compose", "term", "term"]),
    ("touch triple tap starts a new pair", True, False, None,
     [("tap", 0), ("click", 10), ("tap", 200), ("click", 210),
      ("tap", 400), ("click", 410)],
     [None, None, "term", "term", "term", "term"]),
    ("touch double tap past the window is two singles", True, False, None,
     [("tap", 0), ("click", 10), ("tap", 600), ("click", 610)],
     [None, None, None, None]),
    ("touch second click swallowed", True, False, None,
     [("tap", 0), ("tap", 100), ("click", 110)], [None, "term", "term"]),
    ("touch clicks both late", True, False, None,
     [("tap", 0), ("tap", 150), ("click", 250), ("click", 750)],
     [None, "term", "term", "term"]),
    ("touch drag is not half a pair", True, False, None,
     [("tap", 0), ("click", 10), ("drag", 150), ("click", 160)],
     [None, None, None, None]),
    ("touch in the alternate buffer", True, True, None,
     [("tap", 0), ("click", 10)], [None, None]),
    ("touch double tap in the alternate buffer", True, True, None,
     [("tap", 0), ("click", 10), ("tap", 200), ("click", 210)],
     [None, None, "term", "term"]),
    ("real keyboard", False, False, None, [("click", 0)], ["term"]),
    ("real keyboard double tap", False, False, None,
     [("click", 0), ("click", 200)], ["term", "term"]),
]


@pytest.mark.parametrize("name,touch,alt,start,steps,want", TERM_TAP_CASES,
                         ids=[c[0] for c in TERM_TAP_CASES])
def test_a_terminal_tap_on_touch_moves_nothing_but_a_pair(doc, tmp_path, name, touch,
                                                          alt, start, steps, want):
    """Run rather than read: on touch a single tap leaves the caret wherever it
    was (box, terminal or nowhere) and a double tap, read from touchend event
    times, puts it in the terminal, whichever buffer is up (Claude Code lives
    in the alternate one) and however late or few the clicks are; beside a
    real keyboard every tap goes to the terminal. A double tap leaves the box's
    text where it was."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not on PATH")
    harness = f"""
let now = 10000;
Date.now = () => now;
let composeOpen = true;
const on = {{}};
const selectEndedAt = 0, dragScrolled = false, edgeSwipe = false, termGesture = false;
const box = {{ id: "compose-text", className: "", tagName: "TEXTAREA", value: "half a line",
  focus() {{ focused = "compose"; document.activeElement = box; }} }};
const helper = {{ id: "", className: "xterm-helper-textarea", tagName: "TEXTAREA" }};
let focused = {json.dumps(start)};
const document = {{ activeElement: {{ compose: box, term: helper }}[focused] || null }};
const host = {{ addEventListener(ev, fn) {{ (on[ev] = on[ev] || []).push(fn); }} }};
function $(id) {{ return id === "term-host" ? host : id === "compose-text" ? box : null; }}
const dbgLines = [];
function dbg(...p) {{ dbgLines.push(p.join(" ")); }}
function touchOnly() {{ return {json.dumps(touch)}; }}
function setCompose() {{ throw new Error("a terminal tap must not open the strip"); }}
const term = {{
  buffer: {{ active: {{ type: {json.dumps("alternate" if alt else "normal")} }} }},
  focus() {{ focused = "term"; document.activeElement = helper; }},
}};
{_term_tap_handler(doc)}
const fire = (ev, e) => (on[ev] || []).forEach(fn => fn(e));
const pt = (x) => ({{ clientX: x, clientY: 50 }});
const got = [];
for (const [kind, ms] of {json.dumps(steps)}) {{
  now = 10000 + ms;
  const t = 5000 + ms;
  if (kind === "click") fire("click", {{}});
  else {{
    fire("touchstart", {{ timeStamp: t - 40, touches: [pt(50)] }});
    if (kind === "drag") fire("touchmove", {{ timeStamp: t - 20, touches: [pt(90)] }});
    fire("touchend", {{ timeStamp: t, touches: [] }});
  }}
  got.push(focused);
}}
console.log(JSON.stringify({{ got, value: box.value, dbgLines }}));
"""
    f = tmp_path / "tap.mjs"
    f.write_text(harness, encoding="utf-8")
    out = json.loads(subprocess.run([node, str(f)], check=True,
                                    capture_output=True).stdout.decode())
    assert out["got"] == want
    assert out["value"] == "half a line"
    lines = out["dbgLines"]
    if not touch:
        assert lines == []
        return
    # Every accepted touch says its gap and how it was read; every pair says
    # where the caret landed; every click says it moved nothing.
    taps = [s for s in steps if s[0] == "tap"]
    assert len([l for l in lines if l.startswith("tap: touch gap=")]) == len(taps)
    for l in lines:
        if l.startswith("tap: terminal (double tap)"):
            assert "active=textarea.xterm-helper-textarea" in l
    clicks = [l for l in lines if l.startswith("tap: ignored (click)")]
    assert len(clicks) == len([s for s in steps if s[0] == "click"])
    # And every touch that was not taken says why.
    drags = [s for s in steps if s[0] == "drag"]
    assert [l for l in lines if l.startswith("tap: touch rejected")] == \
        ["tap: touch rejected moved(40px)"] * len(drags)


def test_a_terminal_tap_keeps_every_gesture_guard(doc):
    handler = _term_tap_handler(doc)
    assert handler.count("Date.now() - selectEndedAt < 350") == 2
    assert handler.count("!term || dragScrolled || edgeSwipe || termGesture") == 1
    # The touchend reader checks the same guards one by one, naming each.
    for why in ('"fingers="', '"selectEnded "', '"noterm"', '"dragScrolled"',
                '"edgeSwipe"', '"termGesture="', '"multi"', '"moved("', '"long("'):
        assert f'reject({why}' in handler
    assert 'host.addEventListener("touchcancel", (e) => {' in handler
    assert "e.detail" not in handler
    # The pair is timed by the touch's own event time, not by when the click
    # got round to being dispatched.
    assert "termTapAt = pair ? null : e.timeStamp;" in handler
    assert 'host.addEventListener("touchend", (e) => {' in handler
    assert "}, { passive: true });" in handler


@pytest.mark.parametrize("name,touch,active,held", [
    ("touch, box focused", True, "compose", True),
    ("touch, nothing focused", True, None, True),
    ("touch, pair already moved focus to xterm", True, "term", False),
    ("laptop, box focused", False, "compose", False),
    ("laptop, nothing focused", False, None, False),
])
def test_a_tap_press_reaches_xterm_without_its_focus(doc, tmp_path, name,
                                                     touch, active, held):
    """On touch the tap's mousedown still reaches xterm (whose report is what
    switches tmux panes), but xterm's own focus call inside that dispatch is a
    no-op and the press's default is prevented, so the caret stays where it
    was: no keyboard raised from nothing, no blur of the box. The hold ends
    with the dispatch, and a pair's term.focus() is never held. A pair has
    already focused xterm by the time its mousedowns arrive, so they pass; the
    laptop is never touched."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not on PATH")
    harness = f"""
let now = 10000;
Date.now = () => now;
let composeOpen = true;
const caps = {{}};
const selectEndedAt = 0, dragScrolled = false, edgeSwipe = false, termGesture = false;
const box = {{ id: "compose-text", className: "", tagName: "TEXTAREA", focus() {{}} }};
const helper = {{ id: "", className: "xterm-helper-textarea", tagName: "TEXTAREA",
  focus() {{ document.activeElement = helper; }} }};
const document = {{ activeElement: {{ compose: box, term: helper }}[{json.dumps(active)}] || null }};
const before = document.activeElement;
const host = {{ addEventListener(ev, fn, opt) {{ if (opt === true) caps[ev] = fn; }} }};
function $(id) {{ return id === "term-host" ? host : id === "compose-text" ? box : null; }}
const dbgLines = [];
function dbg(...p) {{ dbgLines.push(p.join(" ")); }}
function touchOnly() {{ return {json.dumps(touch)}; }}
function setCompose() {{}}
const term = {{ textarea: helper, focus() {{ helper.focus({{ preventScroll: true }}); }} }};
{_term_tap_handler(doc)}
let prevented = false, stopped = false;
caps.mousedown({{ preventDefault() {{ prevented = true; }}, stopPropagation() {{ stopped = true; }} }});
// xterm's own mousedown handler, later in the same dispatch.
term.focus();
const during = document.activeElement === before;
await new Promise(r => setTimeout(r, 5));
// After the dispatch the textarea takes focus again (the pair's path).
document.activeElement = before;
term.focus();
const after = document.activeElement === helper;
console.log(JSON.stringify({{ prevented, stopped, during, after, dbgLines }}));
"""
    f = tmp_path / "md.mjs"
    f.write_text(harness, encoding="utf-8")
    out = json.loads(subprocess.run([node, str(f)], check=True,
                                    capture_output=True).stdout.decode())
    assert out["stopped"] is False
    assert out["prevented"] is held
    assert out["during"] is (held or active == "term")
    assert out["after"] is True
    assert len([l for l in out["dbgLines"]
                if l.startswith("tap: mousedown focus held")]) == (1 if held else 0)


def _keyboard_geometry(doc):
    """The soft-keyboard geometry fragment, from its first declaration to the
    banner of the fragment after it."""
    at = doc.index("\nlet fullViewH = 0;") + 1
    return doc[at:doc.index("\n// " + "=" * 60 + "\n", at) + 1]


# Each case is (focus before, focus after, relatedTarget is a field, keyboard
# still up) -> whether the screen stays pinned through the focusout. A double
# tap moves the caret from the box to xterm's textarea (and a strip tap the
# other way) with the keyboard up the whole time; only a focusout to nothing
# is the keyboard leaving.
FOCUS_HOP_CASES = [
    ("double tap: box to xterm", "compose", "term", True, True),
    ("strip tap: xterm to box", "term", "compose", True, True),
    ("dismissal: box to nothing", "compose", None, False, False),
    ("dismissal: xterm to nothing", "term", None, False, False),
]


@pytest.mark.parametrize("name,start,end,kept_up,pinned", FOCUS_HOP_CASES,
                         ids=[c[0] for c in FOCUS_HOP_CASES])
def test_a_focus_hop_between_fields_keeps_the_keyboard_geometry(doc, tmp_path, name,
                                                                start, end, kept_up,
                                                                pinned):
    """Run rather than read: during focusout the caret is in neither field
    (activeElement is the body, as in WebKit and Blink), so reading the
    geometry there called the keyboard down on every box-to-xterm double tap,
    unpinned the screen and refit the grid to full height until the 300 ms
    re-read pinned it again: the strip and key bar dropped behind the keyboard
    and came back. A hop whose relatedTarget is a field keeps the pin
    throughout; a focusout to nothing still unpins at once."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not on PATH")
    harness = f"""
const on = {{}};
const add = (ev, fn) => {{ (on[ev] = on[ev] || []).push(fn); }};
const fire = (ev, e) => {{ for (const fn of on[ev] || []) fn(e || {{}}); }};
const vvOn = {{}};
const vv = {{ height: 844, offsetTop: 0, addEventListener(ev, fn) {{ vvOn[ev] = fn; }} }};
const window = {{ visualViewport: vv, innerHeight: 844, scrollX: 0, scrollY: 0,
  scrollTo() {{}}, addEventListener() {{}} }};
const screen = {{ width: 390, height: 844 }};
const body = {{ tagName: "BODY" }};
const box = {{ id: "compose-text", tagName: "TEXTAREA" }};
const helper = {{ tagName: "TEXTAREA", className: "xterm-helper-textarea" }};
const fields = {{ compose: box, term: helper }};
const document = {{ activeElement: body, addEventListener: add,
  documentElement: {{ style: {{ setProperty() {{}} }} }} }};
const getComputedStyle = () => ({{ lineHeight: "22px" }});
const scr = {{ classList: {{ contains: (c) => c === "active" }},
  style: {{ height: "", top: "", setProperty() {{}} }} }};
function $(id) {{ return id === "screen-term" ? scr : id === "compose-text" ? box : null; }}
const term = {{ textarea: helper }}, demoMode = false;
function keyboardUp() {{ return document.activeElement === box || document.activeElement === helper; }}
const dbgLines = [];
function dbg(...p) {{ dbgLines.push(p.join(" ")); }}
let fits = 0;
function refit() {{ fits++; }}
{_keyboard_geometry(doc)}
// Full height measured, then the caret goes into the first field from a tap and
// the keyboard rises.
vvOn.resize();
fire("touchstart");
document.activeElement = fields[{json.dumps(start)}];
vv.height = 508;
vvOn.resize();
const before = scr.style.height;
// el.focus() on the second field, or a blur: focusout first, with the caret in
// neither field, then focusin on the new one.
const next = fields[{json.dumps(end)}] || null;
if (!{json.dumps(kept_up)}) vv.height = 844;
document.activeElement = body;
fire("focusout", {{ target: fields[{json.dumps(start)}], relatedTarget: next }});
const during = scr.style.height;
if (next) {{ document.activeElement = next; fire("focusin", {{ target: next }}); }}
await new Promise((r) => setTimeout(r, 400));
console.log(JSON.stringify({{ before, during, after: scr.style.height, dbgLines }}));
// The pinned screen keeps the fragment's keyboard poll interval alive.
process.exit(0);
"""
    f = tmp_path / "hop.mjs"
    f.write_text(harness, encoding="utf-8")
    out = json.loads(subprocess.run([node, str(f)], check=True, timeout=30,
                                    capture_output=True).stdout.decode())
    assert out["before"] == "508px"
    if pinned:
        assert out["during"] == "508px"
        assert out["after"] == "508px"
        assert not [l for l in out["dbgLines"] if l.startswith("kb down")]
    else:
        assert out["during"] == ""
        assert out["after"] == ""
        assert len([l for l in out["dbgLines"] if l.startswith("kb down")]) == 1


def test_vendor_script_tags_survive(doc):
    for name in ("xterm.js", "addon-fit.js", "addon-webgl.js"):
        assert f'src="vendor/{name}?v=__CACHE_VERSION__"' in doc
    assert 'href="vendor/xterm.css?v=__CACHE_VERSION__"' in doc


def test_no_fragment_starts_mid_statement():
    """Each cut sits on a section banner, so fragments stay independently readable."""
    banner = re.compile(r"^// ={10,}\n|^// -{4,} ")
    for frag in build_mobile.JS_FRAGMENTS:
        text = (SRC / "js" / frag).read_text(encoding="utf-8")
        assert banner.match(text), frag


def test_emit_runtime_writes_the_flat_set(tmp_path, doc):
    build_mobile.emit_runtime(tmp_path, doc, "// sw")
    names = {p.name for p in tmp_path.iterdir()}
    assert names == {"mobile_app.html", "sw.js", "icon-192.png", "icon-512.png"}
    assert (tmp_path / "mobile_app.html").read_text(encoding="utf-8") == doc


def test_root_runtime_copy_is_current(doc):
    """The gitignored root copy is what app.py serves from a checkout."""
    root = REPO / "mobile_app.html"
    if not root.exists():
        pytest.skip("no build has been run in this checkout")
    assert root.read_text(encoding="utf-8") == doc


def test_a_page_that_escapes_twice_ends_in_the_stream_after_the_network(doc):
    """The watchdog's old hand-off, kept as the ladder's last rung for a page
    that leaves the proxy twice: the computer's network first, and where that
    did not keep it either (or cannot be had), this tab is streamed with the
    old toast. Every other failure still ends at the bar, and nothing is put
    on the host record."""
    assert '    browserLandFailed(tab, "left the proxy twice", true);' in doc
    last = _js_chunk(doc, "function browserLandLast(")
    assert ('  if ((escaped || tab.lanEscaped) && url && hasCapStrict("browser_full")) {'
            in last)
    assert '"This page left the proxy twice; streaming it from the computer"' in last
    assert "browserSwapMode(tab, true);" in last
    assert "browserRememberStream" not in last
    assert last.rstrip().endswith("browserHint(tab, reason);\n}")
    retry = _js_chunk(doc, "async function browserLanRetry(")
    assert "  if (!rec) { browserLandLast(tab, reason, escaped); return; }" in retry
    assert "  tab.lanEscaped = !!escaped;" in retry
    # The mark goes with the flavour.
    flip = _js_chunk(doc, "function browserFlipLan(")
    assert "  if (!on) tab.lanEscaped = false;" in flip



def _node_json(tmp_path, name, harness):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not on PATH")
    f = tmp_path / name
    f.write_text(harness, encoding="utf-8")
    return json.loads(subprocess.run([node, str(f)], check=True,
                                     capture_output=True).stdout.decode())


def _terminal_links(doc, tmp_path, cases):
    """Run the terminal link matcher (08-links.js) over rows of text, as a
    buffer of hard-newline rows the way tmux repaints them. Answers, per case
    and row, the paths the mouse path's provider returns for that row and the
    paths a tap on any cell of that row resolves to. A case's `sent` is the
    files the agent sent, as {text, path}; a tab after a character in a row
    makes it a wide one."""
    at = doc.index("\nconst LOCAL_PATH_RE") + 1
    code = _js_chunk(doc, "const FILES_MEDIA_RE") + "\n" + \
        doc[at:doc.index("\n// Which of the two things a tapped URL", at)]
    return _node_json(tmp_path, "links.mjs", code + """
let term;
const out = [];
for (const c of %s) {
  const rows = c.rows.map(r => r.padEnd(c.cols, " "));
  sentSpellings = c.sent || [];
  term = { cols: c.cols, buffer: { active: { getLine: i => rows[i] === undefined ? undefined
    : { isWrapped: false,
        translateToString: (trim, s, e) => rows[i].slice(s, e).replaceAll("\\t", ""),
        getCell: x => ({ getWidth: () => rows[i][x] === "\\t" ? 0 : rows[i][x + 1] === "\\t" ? 2 : 1,
                         getChars: () => rows[i][x] === " " ? "" : rows[i][x] }) } } } };
  out.push(rows.map((_, i) => {
    let provided;
    provideTermLinks(i + 1, l => { provided = l; });
    const tapped = new Set();
    for (let x = 1; x <= c.cols; x++) {
      const hit = linkAt(x, i + 1);
      if (hit) tapped.add(hit.path);
    }
    return { provided: (provided || []).map(l => l.text), tapped: [...tapped] };
  }));
}
console.log(JSON.stringify(out));
""" % json.dumps(cases))


def test_a_wrapped_path_links_whole_from_every_row(doc, tmp_path):
    """Founder, 2026-12-05: on a narrow pane a path that wraps over two or
    three rows did not open when tapped or clicked. The rows are what Claude
    Code and Codex really print at 45 columns: Claude Code indents a numbered
    item's continuation 5 columns and a nested bullet's 6 (past the 4 a seam
    used to hide) and repeats a blockquote's bar on every row; Codex breaks a
    path after a "/" or a "-", well short of the edge. Each must come out as
    the one whole path, from every row it covers, by click and by tap."""
    fixture = json.loads((REPO / "tests/fixtures/wrapped_paths_45cols.json")
                         .read_text("utf-8"))
    cases = [dict(c, cols=fixture["cols"]) for c in fixture["cases"]]
    got = _terminal_links(doc, tmp_path, cases)
    for case, rows in zip(cases, got):
        for i, (want, row) in enumerate(zip(case["links"], rows)):
            assert row["provided"] == want, (case["name"], i + 1, case["rows"][i])
            assert row["tapped"] == want, (case["name"], i + 1, case["rows"][i])


@pytest.mark.parametrize("name,cols,rows,links", [
    # A row that is full by chance, then unrelated text: the media path stops
    # at its extension rather than gluing on the next row's first word.
    ("coincidentally full", 19, ["see /x/a/plot12.png", "  and then more"],
     [["/x/a/plot12.png"], []]),
    ("two paths on a row", 40, ["/a/b.png and /c/d.jpg"],
     [["/a/b.png", "/c/d.jpg"], []]),
    ("url", 40, ["open https://example.com/a/b.png now"],
     [["https://example.com/a/b.png"]]),
    # A listing of long paths, one per row: a row ending in "/" is not the
    # start of the next row's path when that row starts a path of its own.
    ("listing of folders", 45,
     ["/home/user/project/outputs/run_a/", "/home/user/project/outputs/run_b/"],
     [["/home/user/project/outputs/run_a/"], ["/home/user/project/outputs/run_b/"]]),
    ("listing of files", 45,
     ["/home/user/project/outputs/run_a/plot.png",
      "/home/user/project/outputs/run_b/plot.png"],
     [["/home/user/project/outputs/run_a/plot.png"],
      ["/home/user/project/outputs/run_b/plot.png"]]),
    # A folder at the end of a short row, then prose: the next row's first
    # word would have fitted, so no wrapper broke there.
    ("folder then prose", 45,
     ["  Saved everything to /home/user/outputs/", "  and it is done."],
     [["/home/user/outputs/"], []]),
    # An indent deeper than where the row above's text started is a new block.
    ("deeper block under a full row", 30,
     ["  see /home/user/project/plots", "          and more text here"],
     [["/home/user/project/plots"], []]),
])
def test_a_wrapped_path_join_leaves_unrelated_rows_apart(doc, tmp_path, name, cols,
                                                         rows, links):
    got = _terminal_links(doc, tmp_path, [{"cols": cols, "rows": rows}])[0]
    for i, want in enumerate(links[:len(rows)]):
        assert got[i]["provided"] == want, (name, i + 1)
        assert got[i]["tapped"] == want, (name, i + 1)


_SENT = "/tmp/agent-1000/s/564899950403/scratchpad/loss_curves.png"
_SENT_CARD = [
    "● Validation loss for the three runs",
    "  ›      /tmp/agent-1000/s/564899950403/scratchp (57.8",
    "  [image]ad/loss_curves.png                      KB)",
]


@pytest.mark.parametrize("name,cols,rows,sent,links", [
    ("the card at 55 columns", 55, _SENT_CARD, {_SENT: []},
     [[], [_SENT], [_SENT]]),
    ("two files in one card", 55,
     _SENT_CARD + ["  ›      /tmp/agent-1000/s/564899950403/scratchp (1.2",
                   "         ad/runs.zip                            MB)"],
     {_SENT: [], "/tmp/agent-1000/s/564899950403/scratchpad/runs.zip": []},
     [[], [_SENT], [_SENT]] + 2 * [["/tmp/agent-1000/s/564899950403/scratchpad/runs.zip"]]),
    ("a card one row high", 90, ["  › [image] " + _SENT + " (57.8KB)"], {_SENT: []},
     [[_SENT]]),
    ("three rows", 40, ["  ›      /tmp/agent-1000/s/5648 (57", "  [image]99950403/scratchpad/lo .8",
                        "         ss_curves.png          KB)"], {_SENT: []},
     3 * [[_SENT]]),
    ("under the home folder", 40, ["  ›      ~/runs/plots/loss (57.8", "  [image]_curves.png       KB)"],
     {"/home/user/runs/plots/loss_curves.png": ["~/runs/plots/loss_curves.png"]},
     2 * [["/home/user/runs/plots/loss_curves.png"]]),
    ("from the working folder", 40, ["  › [image] out/loss curves.png (58KB)"],
     {"/srv/project/out/loss curves.png": ["out/loss curves.png"]},
     [["/srv/project/out/loss curves.png"]]),
    ("wide characters before it", 40, ["图\t表\t /srv/図\t/a.png (58KB)"],
     {"/srv/図/a.png": []}, [["/srv/図/a.png"]]),
    # Not the sent file: a longer path, and one whose rest is not there.
    ("a longer path", 60, ["see /srv/a.png/b and /srv/a.png.bak and x/srv/a.png"],
     {"/srv/a.png": []}, None),
    ("the rest is another", 55, _SENT_CARD[:2] + ["  [image]ad/other.png"], {_SENT: []}, None),
    # Beside one, an ordinary link is what it was.
    ("an ordinary link on the row", 70, ["/srv/a.png and /srv/b.png, https://example.com/x"],
     {"/srv/a.png": []}, [["/srv/a.png", "/srv/b.png", "https://example.com/x"]]),
])
def test_a_sent_file_links_whole_from_every_row_of_its_card(doc, tmp_path, name, cols,
                                                            rows, sent, links):
    """Claude Code's card for a sent file breaks the path inside a column of
    its own, with the size column between its pieces, so the path rule made a
    wrong path of its first row. A path known to be sent is matched whole.
    `links` None: the rows link exactly as with nothing sent."""
    spellings = [{"text": t, "path": p} for p, also in sent.items() for t in [p, *also]]
    got, plain = _terminal_links(doc, tmp_path, [
        {"cols": cols, "rows": rows, "sent": spellings}, {"cols": cols, "rows": rows}])
    if links is None:
        assert got == plain
        return
    for i, (want, row) in enumerate(zip(links, got)):
        assert sorted(row["tapped"]) == sorted(want), (name, i + 1)
        assert len(row["provided"]) == len(want), (name, i + 1)


def _sent_js(doc):
    """What decides about the files Claude sent (53-sent-files.js)."""
    return "\n".join([re.search(r"\n(let currentSession\b[^\n]*)", doc).group(1)]
                     + [_js_chunk(doc, h) for h in (
        "const FILES_MEDIA_RE", "const FILES_PDF_RE", "const FILES_MD_RE", "const FILES_HTML_RE",
        "const HC_BRIEF_RE", "function wsKindOf(", "function sentKind(", "function sentFiles(",
        "function sentDockable(", "async function sentWhere(", "async function sentReady(")])


def test_a_file_sent_twice_in_a_reply_is_there_once_per_content(doc, tmp_path):
    out = _node_json(tmp_path, "sent.mjs", _sent_js(doc) + """
const f = (path, sha, size) => ({ path, sha, size });
const send = (id, group, ...files) => ({ id, group, files });
const list = [send("1", "g", f("/a", "x", 1), f("/b", "", 5)), send("2", "g", f("/a", "x", 1)),
              send("3", "g", f("/a", "y", 1)), send("4", "g", f("/b", "", 5), f("/b", "", 6)),
              send("5", "h", f("/a", "x", 1))];
console.log(JSON.stringify(sentFiles(list).map((x) => [x.s.id, x.i, x.f.path])));
""")
    assert out == [["2", 0, "/a"], ["3", 0, "/a"], ["4", 0, "/b"], ["4", 1, "/b"], ["5", 0, "/a"]]


def test_the_bar_holds_every_file_newest_reply_first(doc, tmp_path):
    out = _node_json(tmp_path, "strip.mjs", "\n".join([_sent_js(doc)] + [
        re.search(r"\n(%s[^\n]*)" % re.escape(h), doc).group(1)
        for h in ("const sentAt", "function sentId(", "function sentNewest(")] + [
        _js_chunk(doc, h) for h in ("function sentReplies(", "function sentStripFiles(")]) + """
const send = (id, ts, group, ...paths) => ({ id, ts, group, files: paths.map((path) => ({ path, sha: path })) });
const list = [send("1", 1, "g", "/a", "/b"), send("2", 2, "h", "/c"), send("3", 3, "g2", "/d"),
              send("4", 4, "h", "/e", "/a")];
const got = () => sentStripFiles(list).map((x) => x.s.id + x.f.path);
const all = got();
sentAt.set("4/0", { path: "/e", state: "gone" });
sentAt.set("1/0", { path: "/kept/a", state: "ok" });
sentAt.set("1/1", { path: "/b", state: "changed" });
sentAt.set("3/0", null);
console.log(JSON.stringify([all, got()]));
""")
    assert out[0] == ["2/c", "4/e", "4/a", "3/d", "1/a", "1/b"]
    assert out[1] == ["2/c", "4/a", "3/d", "1/a", "1/b"]


def test_a_dismissal_holds_until_the_next_send(doc, tmp_path):
    """The cross remembers the newest send, so that the next brings the bar
    back; a file that opened in a tab is remembered the same way."""
    out = _node_json(tmp_path, "quiet.mjs", "\n".join(_js_chunk(doc, h) for h in (
        "const SENT_QUIET_KEY", "const SENT_QUIET_MAX", "function sentQuiet(",
        "function sentHush(")) + """
const kept = {}, localStorage = { getItem: (k) => kept[k], setItem: (k, v) => { kept[k] = v; } };
const got = [sentQuiet()];
kept[SENT_QUIET_KEY] = '{"broken"'; got.push(sentQuiet());
sentHush({ id: "a" }); sentHush({ id: "b" }); got.push(sentQuiet());
for (let i = 0; i < 300; i++) sentHush({ id: "n" + i });
got.push([sentQuiet().length, sentQuiet().at(-1)]);
console.log(JSON.stringify(got));
""")
    assert out == [[], [], ["a", "b"], [200, "n299"]]


def test_a_new_file_takes_the_docked_pane_only_from_its_listing(doc, tmp_path):
    busy = re.search(r"\n  isBusy: (\(\) =>.*?),\n  //", doc, re.S).group(1)
    out = _node_json(tmp_path, "dock.mjs", _sent_js(doc) + """
let pane, filesHistoryOn = false, typing = false, ws = null;
const root = { contains: () => true }, document = { activeElement: null };
const typingFocus = () => typing, filesTabPane = () => pane;
const at = { isBusy: %s, canDownload: () => true };
const s = { live: true, files: [{ path: "/r/page.html" }, { path: "/r/a.zip" }, { path: "/r/a.png" }] };
const none = { solo: null, on: false, groups: [], dirtyCount: () => 0 }, got = {};
got.undocked = sentDockable(s);
pane = at;
got.listing = sentDockable(s);
ws = none; got.listingAgain = sentDockable(s);
ws = { ...none, on: true, groups: [{ active: null }] }; got.expandedEmpty = sentDockable(s);
got.heardOfOnAttach = sentDockable({ ...s, live: false });
ws = { ...none, solo: { path: "/r/x.md" } }; got.fileOnView = sentDockable(s);
ws = { ...none, on: true, groups: [{ active: null }, { active: {} }] }; got.expandedFile = sentDockable(s);
ws = { ...none, dirtyCount: () => 1 }; got.unsaved = sentDockable(s);
ws = none; typing = true; got.typing = sentDockable(s);
typing = false; filesHistoryOn = true; got.history = sentDockable(s);
console.log(JSON.stringify(got));
""" % busy)
    assert out == {"undocked": -1, "listing": 2, "listingAgain": 2, "expandedEmpty": 2,
                   "heardOfOnAttach": -1, "fileOnView": -1, "expandedFile": -1,
                   "unsaved": -1, "typing": -1, "history": -1}


def test_the_sent_bar_waits_while_the_terminal_would_be_too_short(doc, tmp_path):
    """The rows there are go down and up again past the threshold: the bar goes
    and comes back at the same size, once each, and is not dismissed by it."""
    out = _node_json(tmp_path, "room.mjs", "\n".join(_js_chunk(doc, h) for h in (
        "const SENT_MIN_ROWS", "function sentRoom(")) + """
const on = new Set(), BAR = 4;
const classList = { contains: (c) => on.has(c), remove: (c) => on.delete(c),
                    toggle: (c, v) => { v ? on.add(c) : on.delete(c); } };
let sentUp = true, term = {}, screen = 30;
const $ = () => ({ classList });
const rows = () => screen - (on.has("show") ? BAR : 0);
const fitAddon = { proposeDimensions: () => (screen ? { rows: rows(), cols: 80 } : undefined) };
const got = [];
for (const s of [30, 20, 12, 12, 11, 11, 10, 6, 11, 12, 12, 13]) {
  screen = s;
  const changed = sentRoom();
  got.push([s, on.has("show"), changed, rows()]);
}
sentUp = false; const gone = [sentRoom(), on.has("show"), sentRoom()];
sentUp = true; screen = 0; const unmeasured = [sentRoom(), on.has("show")];
console.log(JSON.stringify({ got, gone, unmeasured }));
""")
    assert out["got"] == [
        [30, True, True, 26], [20, True, False, 16], [12, True, False, 8], [12, True, False, 8],
        [11, False, True, 11], [11, False, False, 11], [10, False, False, 10], [6, False, False, 6],
        [11, False, False, 11], [12, True, True, 8], [12, True, False, 8], [13, True, False, 9]]
    assert out["gone"] == [True, False, False] and out["unmeasured"] == [True, True]


def test_minimizing_the_sheet_brings_the_bar_back(doc, tmp_path):
    """Whatever had taken it down, the cross or the day's end; and it stays
    until the cross, which is remembered as ever."""
    out = _node_json(tmp_path, "min.mjs", "\n".join(_js_chunk(doc, h) for h in (
        "const SENT_FRESH_MS", "const SENT_QUIET_KEY", "const SENT_QUIET_MAX",
        "function sentQuiet(", "function sentHush(", "function sentUnhush(",
        "function sentWanted(", "function sentBring(", "function sentMediaOpen(",
        "function sentSheetMin(")) + """
const kept = {}, localStorage = { getItem: (k) => kept[k], setItem: (k, v) => { kept[k] = v; } };
let sentAsked = false, sentUp = false, room = true, sheet = true, told = 0, hours = 1, files = [{ s: { live: true } }];
const list = [], sentList = () => list, sentAt = new Map(), sentId = () => "";
const sentSync = () => { sentUp = sentWanted(list.at(-1), files); };
const showSheet = (on) => { sheet = on; }, sentSheetOpen = () => { sheet = true; }, toast = () => { told++; };
const $ = () => ({ classList: { contains: () => sentUp && room } });
const send = (id) => { list.push({ id, ts: Date.now() / 1000 - hours * 3600 }); };
const cross = () => { sentAsked = false; sentHush(list.at(-1)); sentSync(); };
const reload = () => { sentAsked = false; sentSync(); };
const got = {}, up = (k) => { got[k] = sentUp; };
send("1"); sentSync(); up("sent"); cross(); up("cross");
showSheet(false); sentSync(); up("the sheet's own cross");
sentSheetMin(); up("minimized"); got.sheet = sheet; sentSync(); up("a later sync"); reload(); up("reloaded");
cross(); up("cross again"); reload(); up("and reloaded");
list.length = 0; hours = 30; send("2"); reload(); up("old"); sentSheetMin(); sentSync(); up("old, minimized");
cross(); up("old, cross"); sentSheetMin(); reload(); up("old, reloaded");
got.told = told; room = false; sentSheetMin(); up("no room"); files = []; sentSheetMin(); up("all gone");
got.toldAfter = told;
// "Media by agents": the bar, or the sheet where the bar is up or has no room.
const media = (k) => { sheet = false; sentMediaOpen(); got[k] = [sentUp && room, sheet]; };
room = true; files = [{ s: { live: true } }]; list.length = 0; hours = 1; send("3"); reload();
media("up"); cross(); media("crossed"); hours = 30; send("4"); reload(); media("day old");
room = false; reload(); media("nowhere"); got.asked = sentAsked;
console.log(JSON.stringify(got));
""")
    assert out == {"sent": True, "cross": False, "the sheet's own cross": False,
                   "minimized": True, "sheet": False, "a later sync": True, "reloaded": True,
                   "cross again": False, "and reloaded": False,
                   "old": False, "old, minimized": True, "old, cross": False,
                   "old, reloaded": False, "told": 0, "no room": True, "all gone": False,
                   "toldAfter": 2, "up": [True, True], "crossed": [True, False],
                   "day old": [True, False], "nowhere": [False, True], "asked": False}


def test_the_viewer_pages_through_the_sent_pictures(doc, tmp_path):
    """In the bar's order, without what the viewer does not draw; one that is
    gone is passed over, and the ends hold. One file loads at a time, the one on
    screen first, and a step keeps what is whole and gives up what is not."""
    out = _node_json(tmp_path, "pager.mjs", "\n".join(_js_chunk(doc, h) for h in (
        "function sentPager(", "function sentCopied(", "function pagerStart(",
        "async function pagerCheck(", "function pagerLook(", "function pagerFill(",
        "async function pagerLoad(", "function pagerReady(", "function pagerDropSide(",
        "function pagerLand(", "async function pagerStep(", "function dropRest(")) + """
const ids = ["b", "clip.mp4", "notes", "gone", "gone2", "a", "c"], of = (id) => ({ id, f: { path: "/x/" + id, size: 1 } });
const all = ids.map(of), sentId = (x) => x.id, sentList = () => [], sentStripFiles = () => all;
const sentKind = (p) => (/notes/.test(p) ? "text" : /model/.test(p) ? "mesh" : "media");
const viewerKind = (p) => (/mp4/.test(p) ? "video" : "image");
const sentAt = new Map(all.map((x) => [x.id, { path: x.f.path, state: "ok" }]));
let asked = 0, sprung = 0, viewerPager = null, viewerPath = "", viewerFill = 0, held = null;
const sentSync = () => {}, pagerSync = () => {}, pagerDress = () => {}, pagerUndress = () => {}, pagerAt = () => "";
const hideImage = () => { viewerPager = null; }, told = [], sentGone = (x) => told.push(x.id);
const sentWhere = async (files) => { asked++; await held;
  return files.map((x) => ({ path: "/copy/" + x.id, state: /gone/.test(x.id) ? "gone" : "ok" })); };
const node = (tagName) => ({ tagName, style: {}, removeAttribute(k) { delete this[k]; }, replaceWith(n) { nodes[this.id] = n; },
                             remove() {}, pause() {}, decode: async () => {}, cloneNode() { return { ...node(tagName), id: this.id }; } });
const el = (tag) => node(tag.toUpperCase()), nodes = { "viewer-img": node("IMG"), "viewer-video": node("VIDEO"), viewer: { clientWidth: 400 } };
for (const id in nodes) nodes[id].id = id;
const $ = (id) => nodes[id], PAGER_MS = 0, pagerBox = (p, dir, s) => { s.box = node("DIV"); };
const pdfMint = async (h) => { h.url = h.path; return "ok"; };
const dropped = [], pagerDrop = (p, s) => { s.gone = true; dropped.push(s.path); };
const loads = [], fillViewer = (path) => { loads.push(path); };
const showImage = (path, p) => { if (p !== viewerPager) { viewerPath = path; pagerStart(p); fillViewer(path); } };
const pagerSettle = (p) => { const d = p.done; p.done = null; if (d) d(); };
const pagerSpring = () => { sprung++; }, viewerMedia = () => nodes["viewer-img"];
let viewerDrop = null;
const pagerGlide = (p, to, ms, done) => { p.done = done; };
const wait = () => new Promise((r) => setTimeout(r, 5));
const open = (x) => { showImage("/copy/" + x.id, sentPager(x)); return viewerPager; };
const begun = (p) => [1, -1].map((d) => p.side[d] && p.side[d].path + (p.side[d].begun ? " loading" : ""));
const names = (p) => p.items.map((x) => x.id);
const got = { names: names(sentPager(all[1])), at: sentPager(all[1]).at,
              model: sentPager(of("model")).items.length, other: names(sentPager(of("z"))) };
// Asked for before it is known where the files are.
let p = open(all[0]);
await Promise.all([pagerStep(1), pagerStep(1)]); pagerSettle(p); await wait();
Object.assign(got, { left: names(p), after: viewerPath, asked, dropped: [...dropped], loads: [...loads], waiting: begun(p) });
// The one on screen has come: the next begins, and only then the previous.
pagerReady(p, p.cur); await wait(); got.first = begun(p);
pagerReady(p, p.side[1]); await wait(); got.second = begun(p);
const media = p.side[1].media; await pagerStep(1); pagerSettle(p);
got.handed = nodes["viewer-img"] === media && media.id === "viewer-img" && loads.length === 3;
got.kept = p.side[-1].path === "/copy/a" && p.side[-1].ready;
await pagerStep(1); got.end = [viewerPath, sprung];
p = open(all[5]); viewerPager = null; await wait(); got.closed = !p.checked;
// Of what the server has a copy of, the neighbours are known at once.
held = new Promise(() => {}); p = open(all[5]); got.known = begun(p);
held = null; open(of("gone")); await wait(); got.told = told;
console.log(JSON.stringify(got));
""")
    assert out["names"] == ["b", "clip.mp4", "gone", "gone2", "a", "c"] and out["at"] == 1
    assert out["model"] == 1 and out["other"] == ["z"]
    assert out["left"] == ["b", "clip.mp4", "a", "c"] and out["after"] == "/copy/a"
    # Neither of the two skipped was whole: they, and what is behind them, go.
    assert out["asked"] == 1 and set(out["dropped"]) == {"/copy/b", "/copy/clip.mp4"}
    assert out["loads"] == ["/copy/b", "/copy/clip.mp4", "/copy/a"]
    assert out["waiting"] == ["/copy/c", "/copy/clip.mp4"]
    assert out["first"] == ["/copy/c loading", "/copy/clip.mp4"]
    assert out["second"] == ["/copy/c loading", "/copy/clip.mp4 loading"]
    assert out["handed"] and out["kept"] and out["end"] == ["/copy/c", 1]
    assert out["closed"] and out["known"] == ["/copy/c", None]
    assert out["told"] == ["gone"]


def test_what_a_touch_on_a_sent_picture_does(doc, tmp_path):
    out = _node_json(tmp_path, "touch.mjs", "\n".join(_js_chunk(doc, h) for h in (
        "function pagerTapped(", "function pagerDrag(", "function pagerFar(")) + """
let viewerPager = null, viewerSwipedAt = 0, touch = true, zoomed = false, went = [];
const nodes = { viewer: { getBoundingClientRect: () => ({ left: 0, width: 390 }) }, "viewer-img": {}, "viewer-video": {} };
const $ = (id) => nodes[id], touchOnly = () => touch, pagerStep = (d) => went.push(d);
const viewerZoom = { zoomed: () => zoomed };
const tap = (x, on = "viewer", n = 3, swiped = 0) => {
  viewerPager = { items: Array(n) }; viewerSwipedAt = swiped; went = [];
  return [pagerTapped({ clientX: x, target: nodes[on] }), ...went];
};
const got = { left: tap(20), middle: tap(195), right: tap(380),
              picture: tap(380, "viewer-img"), video: tap(380, "viewer-video"),
              alone: tap(380, "viewer", 1), swiped: tap(195, "viewer", 3, Date.now()) };
zoomed = true; got.zoomed = tap(380, "viewer-img"); zoomed = false;
touch = false; got.mouse = tap(380);
viewerPager = null; got.none = pagerTapped({ clientX: 380, target: nodes.viewer });
const edge = { edge: true, pages: true, drops: true }, mid = { pages: true, drops: true }, one = { drops: true }, line = {};
got.drags = [pagerDrag(edge, 9, 2), pagerDrag(edge, -9, 2), pagerDrag(mid, 9, 2), pagerDrag(one, 9, 2), pagerDrag(line, 9, 2)];
got.down = [pagerDrag(mid, 5, 9), pagerDrag(edge, 2, 9), pagerDrag(one, -5, 9), pagerDrag(mid, 5, -9), pagerDrag(line, 5, 9)];
got.far = [pagerFar(-100, 0, 390), pagerFar(-60, 0, 390), pagerFar(-60, -0.6, 390), pagerFar(-60, 0.6, 390), pagerFar(-20, -2, 390)];
console.log(JSON.stringify(got));
""")
    assert out == {
        "left": [True, -1], "middle": [False], "right": [True, 1],
        # At once: there is no double tap to wait for.
        "picture": [True, 1],
        "video": [False], "alone": [False], "swiped": [True],
        "zoomed": [False], "mouse": [False], "none": False,
        "drags": ["back", None, "page", None, None],
        # Down closes; up, and the timeline of a video, are left alone.
        "down": ["down", "down", "down", None, None],
        "far": [True, False, True, False, False]}


def test_a_picture_swiped_down_goes_out_or_back_to_rest(doc, tmp_path):
    out = _node_json(tmp_path, "drop.mjs", "\n".join(_js_chunk(doc, h) for h in (
        "function dropAt(", "function dropPut(", "function dropRest(", "function dropGo(")) + """
let viewerDrop = null, still = false, closed = 0;
const vars = {}, cls = new Set(), media = { style: {}, animate(f) { return { f, cancel() { this.off = true; } }; } };
const view = { clientHeight: 800, style: { setProperty: (k, v) => { vars[k] = v; }, removeProperty: (k) => { delete vars[k]; } },
               classList: { add: (c) => cls.add(c), remove: (c) => cls.delete(c) } };
const $ = () => view, viewerMedia = () => media, PAGER_MS = 1;
const window = { matchMedia: () => ({ matches: still }) }, hideImage = () => { closed++; dropRest(); };
const now = () => [media.style.translate, media.style.scale, vars["--veil"] ?? null, cls.size, closed];
const got = {};
dropPut(10, 200); got.under = now();
dropGo(false); got.from = viewerDrop.anim.f[0]; const a = viewerDrop.anim; a.onfinish(); got.rest = [...now(), a.off];
dropPut(0, 200); dropGo(true); got.leaving = [viewerDrop.leaving, viewerDrop.y, closed]; viewerDrop.anim.onfinish(); got.out = now();
// A second finger, or the cross on the way out.
dropPut(0, 200); dropGo(true); hideImage(); got.cut = now();
still = true; dropPut(0, 90); dropGo(false); got.still = now(); dropPut(0, 200); dropGo(true); got.stillOut = now();
dropRest(); console.log(JSON.stringify(got));
""")
    clear = ["", "", None, 0]
    assert out["under"][:2] == ["10px 200px", "0.9375"] and 0.6 < out["under"][2] < 0.7
    assert out["from"] == {"translate": "10px 200px", "scale": "0.9375"}
    assert out["rest"] == [*clear, 0, True]
    assert out["leaving"] == [True, 800, 0] and out["out"] == [*clear, 1]
    assert out["cut"] == [*clear, 2] and out["still"] == [*clear, 2] and out["stillOut"] == [*clear, 3]


def test_a_double_tap_zooms_in_the_workspace_and_not_in_the_viewer(doc, tmp_path):
    """The mouse's double click does in both, but not the one a browser makes
    up out of two taps."""
    out = _node_json(tmp_path, "zoom.mjs", _js_chunk(doc, "function bindZoom(") + """
const img = (...how) => {
  const on = {}, i = { style: {}, offsetWidth: 300, offsetHeight: 200, on,
                       addEventListener: (k, f) => { on[k] = f; }, getBoundingClientRect: () => ({ left: 0, top: 0, width: 300, height: 200 }) };
  i.zoom = bindZoom(i, ...how); return i;
};
const at = (x) => ({ clientX: x, clientY: 90 });
const tap = (i) => { i.on.touchstart({ touches: [at(200)] }); i.on.touchend({ touches: [], changedTouches: [at(200)] }); };
const pinch = (i, from, to) => {
  const two = (d) => ({ touches: [at(150 - d), at(150 + d)], preventDefault() {} });
  i.on.touchstart(two(from)); i.on.touchmove(two(to)); i.on.touchend({ touches: [], changedTouches: [at(0), at(0)] }); };
const got = {};
for (const [name, how] of [["workspace", []], ["viewer", [false]]]) {
  const i = img(...how), z = got[name] = [];
  tap(i); tap(i); i.on.dblclick(at(200)); z.push(i.zoom.zoomed());
  const j = img(...how); j.on.dblclick(at(200)); z.push(j.zoom.zoomed());
  const k = img(...how); pinch(k, 50, 100); z.push(k.zoom.zoomed()); pinch(k, 100, 51); z.push(k.zoom.zoomed());
}
console.log(JSON.stringify(got));
""")
    assert out == {"workspace": [True, True, True, False], "viewer": [False, True, True, False]}


def test_a_swipe_on_the_sent_bar_or_its_sheet(doc, tmp_path):
    """Up on the one, down on the other; sideways is the scrolling of what is
    under the finger. A third of the way or a flick goes through."""
    out = _node_json(tmp_path, "pull.mjs", _js_chunk(doc, "function sentPulls(")
                     + _js_chunk(doc, "function sentPulled(") + """
console.log(JSON.stringify({
  is: [sentPulls(true, 2, -6), sentPulls(true, 3, -9), sentPulls(true, 3, 9), sentPulls(true, 9, -3),
       sentPulls(false, 0, 9), sentPulls(false, 0, -9), sentPulls(false, -9, 4)],
  far: [sentPulled(140, 0, 133), sentPulled(120, 0, 133), sentPulled(30, 0.6, 133), sentPulled(20, 0.6, 133),
        sentPulled(200, -0.6, 133)] }));
""")
    assert out == {"is": [None, True, False, False, True, False, False],
                   "far": [True, False, True, False, False]}
    for sel in ("#sent-bar {", "#sent-strip {"):
        css = doc[doc.index("\n" + sel):]
        assert "touch-action: pan-x" in css[:css.index("}")]


def test_a_reply_in_the_sheet_reads_time_files_caption(doc, tmp_path):
    out = _node_json(tmp_path, "sheet.mjs", _js_chunk(doc, "function sentSheetFill(")
                     + _js_chunk(doc, "function sentSaidMore(") + """
const el = (tag, attrs, ...kids) => ({ ...attrs, kids: kids.filter(Boolean), appendChild(k) { this.kids.push(k); }, classList: { add() {} } });
const box = el("div", {}), $ = () => box, sentLazy = () => ({ stop() {}, watch() {} }), svgIcon = () => null;
let sentSheetThumbs = null; const sentSaidWidths = null, sentSaid = () => {};
const x = (caption, ts, id) => ({ s: { caption, ts, id }, i: 0, f: { path: "/r/" + id + ".png" } });
const sentReplies = () => [[x("One\\n\\n  two ", 5, "a"), x("One\\n\\n  two ", 5, "b"), x("three", 6, "c")], [x("", 4, "d")]];
const sentList = () => [], sentFiles = () => [], sentNewest = (f) => Math.max(...f.map((y) => y.s.ts)), draftWhen = (t) => "at " + t;
const baseName = (p) => p.split("/").pop(), sentSlot = () => null, sentKind = () => "media", sentAt = new Map(), sentId = () => "", sentOpen = () => {};
sentSheetFill();
const line = (over, left) => { const c = {}; const l = { scrollWidth: 300 + over, clientWidth: 300, scrollLeft: left,
  classList: { toggle: (k, v) => { c[k] = v; } }, removeAttribute() { delete this.tabIndex; } }; sentSaidMore(l); return [c.more, l.tabIndex ?? null]; };
console.log(JSON.stringify({ rows: box.kids.map((s) => s.kids.map((k) => [k.class, k.class === "sent-grid" ? k.kids.length : k.kids[0]])),
  names: box.kids[0].kids[1].kids.map((t) => t.kids[0].kids[0]), lines: [line(0, 0), line(80, 0), line(80, 80)] }));
""")
    assert out == {
        "rows": [[["sent-when", "at 6000"], ["sent-grid", 3], ["sent-said", "One two · three"]],
                 [["sent-when", "at 4000"], ["sent-grid", 1]]],
        "names": ["a.png", "b.png", "c.png"],
        # Faded and in reach of the keyboard only where there is more of it.
        "lines": [[False, None], [True, 0], [False, 0]]}


def test_the_files_key_shows_what_it_does(doc, tmp_path):
    """A picture where it asks which files; the folder, and straight to the
    explorer, in the pill, in the demo and on a server without the sends."""
    out = _node_json(tmp_path, "key.mjs", "\n".join(
        [re.search(r"\n(let %s\b[^\n]*)" % v, doc).group(1) for v in ("filesKeyAsking", "mediaKeyOn")]
        + [re.search(r"\n(function sentOffered\(.*?)\n// Both keys", doc, re.S).group(1)]
        + [_js_chunk(doc, h) for h in ("function dressFilesKey(",
                                       "function syncFilesKey(", "function filesKeyPressed(")]) + """
let demoMode = false, caps = null, icon = "", did = "";
const pillQuery = { matches: false }, svgIcon = (n) => n, hasCapStrict = (n) => !!caps && !!caps[n];
const key = { replaceChildren: (i) => { icon = i; }, setAttribute: (k, v) => { key[k] = v; },
              removeAttribute: (k) => { delete key[k]; } };
const syncFilesKeyOn = () => {};
const $ = () => ({ querySelector: (q) => (q === ".k-files" ? key : null) });
const openFilesAtCwd = () => { did = "explorer"; }, sentPopShow = () => { did = "asks"; };
const sentPopOn = () => false, sentSheetOn = () => false, sentPopFill = () => {}, sentPlace = () => {};
dressFilesKey(key);
const got = [];
const now = () => { syncFilesKey(); filesKeyPressed(); got.push([icon, did, /agents/.test(key["aria-label"]), key["aria-expanded"] || ""]); };
now(); caps = { sent_files: true }; now(); pillQuery.matches = true; now(); pillQuery.matches = false; now();
demoMode = true; now(); demoMode = false; caps = {}; now();
console.log(JSON.stringify(got));
""")
    asks, opens = ["i-image", "asks", True, "false"], ["i-folder", "explorer", False, ""]
    assert out == [opens, asks, opens, asks, opens, opens]


def test_the_pill_has_a_media_key_after_the_folder(doc):
    """Mic, folder, media, browser, report beside a pointer. The docked bar
    hides the media key: its files key already asks which files."""
    keys = doc[doc.index("\nconst KEYS = ["):doc.index("\n];", doc.index("\nconst KEYS = ["))]
    at = doc.index("   KEY PILL")
    docked, pill = doc[:at], doc[at:doc.index("   SETTINGS SHEET", at)]
    shown = pill[pill.index("  #keybar > .k-files,"):]
    shown = shown[:shown.index("{")]
    assert [c for c in re.findall(r'cls: "[^"]*?(k-\w+)"', keys) if "." + c in shown] == [
        "k-compose", "k-files", "k-media", "k-browser", "k-report"]
    assert "#keybar > .k-media.show," in shown
    hidden = re.search(r"\n((?:\.keybar > \.k-\w+,\n)+\.keybar > \.k-\w+) \{ display: none; \}", pill)
    assert ".keybar > .k-media," in hidden.group(1)
    assert pill.index(hidden.group(1)) < pill.index("@media") and ".k-media" not in docked
    key = re.search(r"\{[^{}]*media: true[^{}]*\}", keys).group(0)
    assert 'icon: "i-image"' in key and 'only: "collapsed"' in key and "focusing" not in key
    assert 'aria: "Media by agents", title: "Media by agents"' in key
    # A rebuild of the bar (Settings) keeps what the last sync said.
    build = _js_chunk(doc, "function buildKeybar(")
    assert 'if (k.media) b.classList.toggle("show", mediaKeyOn);' in build
    assert "if (k.media) { mediaKeyPressed(); return; }" in build


def test_the_media_key_is_there_while_the_server_can_send_files(doc, tmp_path):
    """However late the answer comes, through a change of computer and in and
    out of the demo; the width of the window is the stylesheet's business."""
    out = _node_json(tmp_path, "media.mjs", "\n".join(
        [re.search(r"\n(let %s\b[^\n]*)" % v, doc).group(1) for v in ("filesKeyAsking", "mediaKeyOn")]
        + [re.search(r"\n(function sentOffered\(.*?)\n// Both keys", doc, re.S).group(1)]
        + [_js_chunk(doc, h) for h in ("function syncFilesKey(", "function mediaKeyPressed(")]) + """
let demoMode = false, caps = null, sheet = false, files = [];
const pillQuery = { matches: true }, hasCapStrict = (n) => !!caps && caps[n] === true;
const shown = new Set(), did = [], got = [];
const key = { classList: { toggle: (c, v) => { v ? shown.add(c) : shown.delete(c); } } };
const $ = () => ({ querySelector: (q) => (q === ".k-media" ? key : null) });
const dressFilesKey = () => {}, syncFilesKeyOn = () => {};
const now = () => { syncFilesKey(); got.push([shown.has("show"), mediaKeyOn]); };
now(); caps = { sent_files: true }; now(); pillQuery.matches = false; now(); pillQuery.matches = true; now();
demoMode = true; now(); demoMode = false; now(); caps = null; now(); caps = {}; now();
const sentSheetOn = () => sheet, showSheet = (on) => { sheet = on; did.push("sheet " + on); };
const sentList = () => files, sentFiles = (l) => l, toast = (t) => did.push(t), sentMediaOpen = () => did.push("media");
mediaKeyPressed(); files = ["a"]; mediaKeyPressed(); sheet = true; mediaKeyPressed();
console.log(JSON.stringify({ got, did }));
""")
    on, off = [True, True], [False, False]
    assert out == {"got": [off, on, on, on, off, on, off, off],
                   "did": ["Nothing sent yet", "media", "sheet false"]}


def test_the_files_key_is_lit_while_what_it_opened_is_up(doc, tmp_path):
    out = _node_json(tmp_path, "lit.mjs", _js_chunk(doc, "function syncFilesKeyOn(")
                     + _js_chunk(doc, "function filesKeyPressed(") + """
let pop = false, sheet = false, filesKeyAsking = true, opened = 0;
const set = (on) => ({ contains: (c) => on.has(c), toggle: (c, v) => { v ? on.add(c) : on.delete(c); } });
const lit = new Set(), scrim = new Set(["show"]), key = { classList: set(lit), setAttribute: (k, v) => { key[k] = v; } };
const $ = (id) => (id === "keybar" ? { querySelector: () => key } : { classList: set(scrim) });
const sentPopOn = () => pop, sentSheetOn = () => sheet, filesKeyAsks = () => filesKeyAsking;
const sentPopFill = () => {}, sentPlace = () => {}, openFilesAtCwd = () => { opened++; };
const sentPopShow = (on) => { pop = on; syncFilesKeyOn(); }, showSheet = (on) => { sheet = on; syncFilesKeyOn(); };
const got = [], now = () => got.push([pop, sheet, lit.has("on"), key["aria-expanded"], scrim.has("over-bar")]);
filesKeyPressed(); now();
showSheet(true); sentPopShow(false); now();
filesKeyPressed(); now();
filesKeyPressed(); now(); filesKeyPressed(); now();
filesKeyAsking = false; showSheet(true); now();
console.log(JSON.stringify({ got, opened }));
""")
    row, off = [True, False, True, "true", False], [False, False, False, "false", False]
    # The last: the laptop's dialog, opened from the explorer's menu.
    assert out == {"got": [row, [False, True, True, "true", True], off, row, off,
                           [False, True, False, "false", False]], "opened": 0}


def test_a_tap_on_a_sent_file_is_dropped_once_the_session_changed(doc, tmp_path):
    out = _node_json(tmp_path, "tap.mjs", _sent_js(doc) + """
let sentKey = "p a", leave = false;
const toasts = [], asked = [], toast = (m) => toasts.push(m), baseName = (p) => p.split("/").pop();
const apiURL = (u) => u, authHeaders = (h) => h, states = [];
const fetch = async (u, o) => {
  asked.push(JSON.parse(o.body).files[0].beside);
  if (leave) { sentKey = "p b"; currentSession = "b"; }
  const f = states.shift();
  return f ? { ok: true, json: async () => ({ files: [f] }) } : { ok: false };
};
currentSession = "a";
const sentAt = new Map(), sentId = (x) => x.s.id + "/" + x.i, sentSync = () => {};
const sentGone = (x) => toast(baseName(x.f.path) + " no longer exists");
const x = { s: { id: "1" }, i: 0, f: { path: "/r/a.png" } }, got = [];
states.push({ path: "/kept/a.png", state: "ok" }, { path: "/r/a.png", state: "gone" }, null,
            { path: "/kept/a.png", state: "ok" });
got.push(await sentReady(x, "media"), await sentReady(x, "html"), await sentReady(x, "file"));
leave = true;
got.push(await sentReady(x, "reader"));
console.log(JSON.stringify({ got, toasts, asked }));
""")
    assert out == {"got": ["/kept/a.png", "", "/r/a.png", ""], "asked": [False, True, False, True],
                   "toasts": ["a.png no longer exists"]}


def _explorer_popstate(doc):
    at = doc.index('\nwindow.addEventListener("popstate", () => {') + 1
    return doc[at:doc.index("\n});\n", at) + 5]


def test_the_cross_over_a_docked_file_closes_the_file_not_the_pane(doc):
    """Founder, 2026-09-25: closing a PDF opened in the docked explorer closed
    the whole pane. The file's cross is its chip's, which closes that tab and
    leaves the listing it came from (drop shows the listing again, or the brief
    the file covered); the bar's own cross is the pane's way out."""
    assert 'aria-label="Close this file"' not in doc
    drop = _ws_inner(doc, "drop")
    assert ("if (tab === solo) showSolo(tab.over && !tab.over.closed ? tab.over : null);"
            in drop)
    assert 'id="btn-files-close"' in doc
    assert ('for (const btn of root.querySelectorAll(".dock-close")) {\n'
            '  btn.addEventListener("click", () => closeDockedFiles());') in doc


_CM6_STUB = """
const dispatched = [];
let compN = 0;
class Compartment {
  constructor() { this.id = ++compN; }
  of(x) { return { comp: this.id, x }; }
  reconfigure(x) { return { reconf: this.id, x }; }
}
class EditorView {
  constructor({ state, parent }) { this.state = state; this.parent = parent; }
  dispatch(tr) { dispatched.push({ host: this.parent, tr }); }
  destroy() { this.destroyed = true; }
}
EditorView.updateListener = { of: (f) => ({ listener: f }) };
EditorView.editable = { of: (v) => ({ editable: v }) };
EditorView.scrollIntoView = (pos, o) => ({ scrollTo: pos, y: o && o.y });
EditorView.decorations = { from: (f) => ({ decorationsFrom: f }) };
const StateField = { define: (spec) => ({ field: spec }) };
const Decoration = {
  line: (spec) => ({ range: (from) => ({ from, cls: spec.class }) }),
  set: (ranges) => ({ ranges }),
};
// Lines are 1-based and `from` is the offset of a line's first character.
function stubDoc(text) {
  const rows = String(text || "").split("\\n");
  const starts = rows.map((_, i) => rows.slice(0, i).join("\\n").length + (i ? 1 : 0));
  return { lines: rows.length, length: String(text || "").length,
           line: (n) => ({ number: n, from: starts[n - 1] }),
           toString: () => String(text || "") };
}
const EditorState = {
  create: (c) => ({ doc: stubDoc(c.doc), extensions: c.extensions }),
  readOnly: { of: (v) => ({ readOnly: v }) },
};
const mark = () => "m";
const window = { CM6: { Compartment, EditorView, EditorState, StateField, Decoration,
  keymap: { of: mark }, defaultKeymap: [], historyKeymap: [], indentWithTab: "tab",
  lineNumbers: mark, highlightActiveLineGutter: mark, highlightSpecialChars: mark,
  history: mark, drawSelection: mark, dropCursor: mark, indentOnInput: mark,
  bracketMatching: mark, highlightActiveLine: mark } };
function edVimExt() { return "vim"; }
function edWrapExt(path) { return "wrap " + path; }
function edThemeExt() { return "theme"; }
function edLanguage(path) { return "lang"; }
// The drafts module (51-drafts.js), which these views report edits to.
function draftOwner() { return null; }
function draftTouch() {}
function draftWrite() {}
function draftLetGo() {}
function draftClosedNote() {}
const edParked = new Set();
"""


def test_every_live_editor_view_follows_the_theme_until_it_is_dropped(doc, tmp_path):
    """The explorer will hold several editors at once, so the theme (and the
    global Wrap and Vim prefs) must reach every live view, not just the
    editor screen's; a dropped view must stop receiving them. A doc change
    marks its own rec dirty once, and a stashed state mounted under a new rec
    is brought up to date by the three compartment reconfigures."""
    chunks = "\n".join(_js_chunk(doc, h) for h in (
        "const edLive", "function edMakeView(", "function edDropView(",
        "function edRetheme("))
    out = _node_json(tmp_path, "views.mjs", _CM6_STUB + chunks + """
const dirt = [];
const onDirty = (rec, on) => dirt.push(rec.path + " " + on);
const a = edMakeView({ host: "A", path: "/a.py", content: "x", readOnly: false, onDirty });
const b = edMakeView({ host: "B", path: "/b.md", content: "y", readOnly: true, onDirty });
edRetheme();
const both = dispatched.splice(0).map((d) => d.host + " " + d.tr.effects.reconf);
const listener = a.view.state.extensions.find((e) => e && e.listener).listener;
listener({ docChanged: true, view: a.view });
listener({ docChanged: true, view: a.view });
listener({ docChanged: false, view: b.view });
edDropView(a);
edRetheme();
const after = dispatched.splice(0).map((d) => d.host);
const back = edMakeView({ host: "C", path: "/a.py", state: a.view.state, comps: a.comps, onDirty });
const restore = dispatched.splice(0).map((d) => d.tr.effects.map((e) => e.reconf + " " + e.x));
listener({ docChanged: true, view: back.view });
console.log(JSON.stringify({ both, dirt, destroyed: !!a.view.destroyed, after,
  live: edLive.size, restore, bRo: b.view.state.extensions.some((e) => Array.isArray(e) && e.length),
  backDirty: back.dirty, sameComps: back.comps === a.comps }));
""")
    assert out["both"] == ["A 1", "B 4"]
    assert out["destroyed"] and out["after"] == ["B"]
    assert out["dirt"] == ["/a.py true", "/a.py true"]
    assert out["restore"] == [["1 theme", "2 wrap /a.py", "3 vim"]]
    assert out["live"] == 2 and out["sameComps"] and out["backDirty"]
    assert out["bRo"]


# The editor's way in for a caller that knows where to look (the human-code
# brief, 2026-10-25): openEditor's line/lineEnd, ref/root and returnTo options.
_EDITOR_OPEN_HARNESS = """
let edRec = null, edView = null, edPath = "", edDirty = false, edReadOnly = false;
let edReturn = null;
const calls = [];
const els = {};
function $(id) {
  return els[id] || (els[id] = { id, textContent: "", style: {},
    classList: { set: new Set(), add(c) { this.set.add(c); }, remove(...c) { c.forEach((x) => this.set.delete(x)); },
                 contains(c) { return this.set.has(c); }, toggle() {} } });
}
const history = { pushState: () => calls.push("push") };
const location = { href: "x" };
const cfg = {};
function usageCount() {}
function baseName(p) { return p.split("/").pop(); }
function canDownload() { return true; }
async function ensureCM() {}
function toast(t) { calls.push("toast " + t); }
function edSetDirty() {}
function edSyncWrapButton() {}
function edSyncVimButton() {}
function filesTabPane() { return null; }
function coverFiles() {}
async function draftLookup() { return null; }
function draftApply() {}
function draftAway() { return false; }
const TEXT = "one\\ntwo\\nthree\\nfour\\nfive";
"""


def _editor_open_chunks(doc):
    return "\n".join(_js_chunk(doc, h) for h in (
        "const edLive", "function edMakeView(", "function edDropView(",
        "function edScreenView(", "function edBuild(", "async function openEditor(",
        "function edShortRef(", "function edClampLine(", "let edRangeComp",
        "function edRangeField(", "function edShowLine("))


def test_an_editor_opened_at_a_line_scrolls_there_and_tints_the_range(doc, tmp_path):
    """line/lineEnd put the caret at the start of `line`, centred, and a line
    decoration StateField in its own compartment tints line..lineEnd; a number
    past the end is held to the last line, and the next open, asked for no
    line, carries the compartment empty."""
    out = _node_json(tmp_path, "edline.mjs", _CM6_STUB + _EDITOR_OPEN_HARNESS
                     + _editor_open_chunks(doc) + """
async function fsReadText(path) { return { content: TEXT, hash: "h" }; }
const field = (rec) => {
  const c = rec.view.state.extensions.at(-1);
  return { comp: c.comp, field: c.x && c.x.field };
};
await openEditor("/r/a.py", { line: 3, lineEnd: 4 });
const first = field(edRec);
const marks = first.field.create(edRec.view.state).ranges;
const tr = dispatched.at(-1).tr;
await openEditor("/r/a.py", { line: 9 });
const clamped = { tr: dispatched.at(-1).tr,
  marks: field(edRec).field.create(edRec.view.state).ranges };
const n = dispatched.length;
await openEditor("/r/b.py", {});
const plain = field(edRec);
const provide = first.field.provide("F");
console.log(JSON.stringify({ marks, tr, clamped, plain, comp: first.comp,
  provide, moreDispatches: dispatched.length - n }));
""")
    # "one\ntwo\n" is 8 characters: line 3 starts at 8, line 4 at 14, line 5 at 19.
    assert out["marks"] == [{"from": 8, "cls": "cm-hc-range"},
                            {"from": 14, "cls": "cm-hc-range"}]
    assert out["tr"] == {"selection": {"anchor": 8},
                         "effects": {"scrollTo": 8, "y": "center"}}
    assert out["clamped"]["tr"]["selection"] == {"anchor": 19}
    assert out["clamped"]["marks"] == [{"from": 19, "cls": "cm-hc-range"}]
    assert out["provide"] == {"decorationsFrom": "F"}
    # Same compartment, nothing in it, and no scroll for a plain open.
    assert out["plain"] == {"comp": out["comp"]}
    assert out["moreDispatches"] == 0
    theme = _js_chunk(doc, "function edThemeExt(")
    assert '".cm-hc-range": { backgroundColor: rgbaHex(accent,' in theme
    assert theme.index('".cm-hc-range"') > theme.index('".cm-activeLine"')


@pytest.mark.parametrize("missing", [True, False])
def test_an_editor_opened_at_a_commit_falls_back_to_the_disk_when_it_is_gone(
        doc, tmp_path, missing):
    """ref/root read through fsReadTextAt, read-only. A commit the repo no
    longer has (400 bad_ref) reads the working tree instead, editable, with one
    toast naming the commit."""
    out = _node_json(tmp_path, "edref.mjs", _CM6_STUB + _EDITOR_OPEN_HARNESS
                     + _editor_open_chunks(doc) + f"""
const missing = {json.dumps(missing)};
async function fsReadText(path) {{ calls.push("read " + path); return null; }}
async function fsReadTextAt(path, ref, root) {{
  calls.push(["at", path, ref, root].join(" "));
  if (ref && missing) return {{ error: "bad_ref" }};
  return {{ content: TEXT, hash: ref ? "" : "h", readonly: !!ref }};
}}
await openEditor("/r/a.py", {{ ref: "cb139d1e2f3a4b5c6d7e8f90a1b2c3d4e5f60718", root: "/r" }});
console.log(JSON.stringify({{ calls, readOnly: edReadOnly, hash: edRec.hash }}));
""")
    sha = "cb139d1e2f3a4b5c6d7e8f90a1b2c3d4e5f60718"
    if missing:
        assert out["calls"] == [
            f"at /r/a.py {sha} /r",
            "toast cb139d1 is not in this repo, so this is the file as it is now",
            "at /r/a.py  ", "push"]
        assert out["readOnly"] is False and out["hash"] == "h"
    else:
        assert out["calls"] == [f"at /r/a.py {sha} /r", "push"]
        assert out["readOnly"] is True


def test_fs_read_text_at_hands_a_missing_commit_back_without_a_word(doc, tmp_path):
    """fsReadTextAt sends ref and root only with a ref and reports a bad_ref as
    {error} with no toast; fsReadText, the pane's branch read, keeps its one
    toast and null for the same answer."""
    out = _node_json(tmp_path, "readat.mjs", f"""
const urls = [], calls = [];
let reply = [400, {{ error: "bad_ref" }}];
async function fetch(url) {{
  urls.push(url);
  return {{ status: reply[0], ok: reply[0] === 200, json: async () => reply[1] }};
}}
function apiURL(p) {{ return p; }}
function authHeaders() {{ return {{}}; }}
function rejectToken() {{}}
function toast(t) {{ calls.push("toast " + t); }}
function baseName(p) {{ return p.split("/").pop(); }}
let filesRef = "main", filesRefRoot = "/r";
function refFor(path) {{ return path.startsWith("/r/") ? filesRef : ""; }}
{_js_chunk(doc, "async function fsReadTextAt(")}
{_js_chunk(doc, "async function fsReadText(")}
const atMissing = await fsReadTextAt("/r/a.py", "abc", "/r");
const quiet = calls.length;
const viaPane = await fsReadText("/r/a.py");
reply = [200, {{ content: "x" }}];
const disk = await fsReadTextAt("/r/a.py", "", "");
console.log(JSON.stringify({{ atMissing, quiet, viaPane, disk, urls, calls }}));
""")
    assert out["atMissing"] == {"error": "bad_ref"} and out["quiet"] == 0
    assert out["viaPane"] is None and out["calls"] == ["toast Couldn't read the file"]
    assert out["disk"] == {"content": "x"}
    assert out["urls"] == ["api/fs/read?path=%2Fr%2Fa.py&ref=abc&root=%2Fr",
                           "api/fs/read?path=%2Fr%2Fa.py&ref=main&root=%2Fr",
                           "api/fs/read?path=%2Fr%2Fa.py"]


def test_an_editor_opened_over_another_screen_hands_back_to_it(doc, tmp_path):
    """returnTo.show() runs on close in place of the listing coming back
    (uncoverFiles). It is spent by the close, and a stash drops it."""
    out = _node_json(tmp_path, "edret.mjs", f"""
const calls = [];
let edRec = {{ rec: 1 }}, edView = {{}}, edPath = "/r/a.py", edDirty = false;
let edReturn = {{ show: () => calls.push("show") }};
const el = {{ classList: {{ remove() {{}} }} }};
function $(id) {{ return el; }}
function uncoverFiles() {{ calls.push("uncover"); }}
function edDropView() {{ calls.push("drop"); }}
function edSetDirty() {{}}
function filesActivePath() {{ return ""; }}
function loadDir() {{}}
{_js_chunk(doc, "function closeEditor(")}
closeEditor();
const first = calls.splice(0);
closeEditor();
const second = calls.splice(0);
console.log(JSON.stringify({{ first, second, ret: edReturn }}));
""")
    assert out["first"] == ["show", "drop"]
    assert out["second"] == ["uncover"] and out["ret"] is None
    stash = _js_chunk(doc, "function edStash(")
    assert "edReturn = null;" in stash


# (viewer shown, stack depth) -> what the explorer's popstate does.
POPSTATE_CASES = [
    ("viewer over a subfolder", True, 2, ["hide", 'push {"files":true,"path":"/h/a"}'], 2),
    ("viewer over the entry folder", True, 1, ["hide", 'push {"files":true}'], 1),
    ("no viewer in a subfolder", False, 2, ["apply /h"], 1),
    ("no viewer at the entry folder", False, 1, ["closeExplorer"], 1),
]


@pytest.mark.parametrize("name,shown,depth,want,left", POPSTATE_CASES,
                         ids=[c[0] for c in POPSTATE_CASES])
def test_back_over_the_full_screen_viewer_closes_only_the_picture(doc, tmp_path, name,
                                                                  shown, depth, want, left):
    """The media viewer is an overlay with no history entry, so a back (iOS
    swipe, Android back, the browser's button) over it used to climb a folder
    or close the explorer with the picture still up. It now puts the picture
    away and re-pushes the folder's entry; without the viewer, back is as
    before."""
    handler = _explorer_popstate(doc)
    out = _node_json(tmp_path, "pop.mjs", f"""
const calls = [];
const on = {{}};
const window = {{ addEventListener(ev, fn) {{ on[ev] = fn; }} }};
const cls = (set) => ({{ contains: (c) => set.includes(c) }});
const els = {{
  "viewer": {{ classList: cls({json.dumps(["show"] if shown else [])}) }},
  "screen-editor": {{ classList: cls([]) }},
  "screen-reader": {{ classList: cls([]) }},
  "screen-humancode": {{ classList: cls([]) }},
}};
function $(id) {{ return els[id]; }}
function q(id) {{ return {{ classList: cls([]) }}; }}
const id = "files";
const root = {{ classList: cls(["active"]) }};
let filesDocked = false, filesClosing = false;
let filesStack = {json.dumps(["/h", "/h/a"][:depth])};
let filesPath = filesStack[filesStack.length - 1];
function editorPopped() {{ calls.push("editor"); }}
function closeReader() {{ calls.push("reader"); }}
function hideImage() {{ calls.push("hide"); }}
function filesEntryState() {{
  return filesPath === filesStack[0] ? {{ files: true }} : {{ files: true, path: filesPath }};
}}
const location = {{ href: "x" }};
const history = {{ pushState(s) {{ calls.push("push " + JSON.stringify(s)); }} }};
function closeExplorer() {{ calls.push("closeExplorer"); }}
function filesHistoryBack() {{ return false; }}
function cachedListing(p) {{ return {{ path: p }}; }}
function applyListing(d) {{ calls.push("apply " + d.path); }}
function loadDir(p) {{ calls.push("load " + p); }}
{handler}
on.popstate();
console.log(JSON.stringify({{ calls, left: filesStack.length }}));
""")
    assert out["calls"] == want
    assert out["left"] == left


def test_a_full_screen_file_view_gives_the_listing_its_scroll_back(doc, tmp_path):
    """The full-screen listing scrolls the page, and the editor or reader over
    it takes the page, so closing one used to land at the top of the folder.
    Where the listing was is kept when a view covers it and put back when the
    view goes; the reader handing its screen to the editor keeps the first
    reading."""
    assert "\nlet filesCoveredScroll = null;\n" in doc
    chunk = ("let filesCoveredScroll = null;\n" + _js_chunk(doc, "function coverFiles(")
             + "\n" + _js_chunk(doc, "function uncoverFiles("))
    out = _node_json(tmp_path, "scroll.mjs", f"""
const log = [];
let active = true;
const window = {{ scrollY: 640, scrollTo(x, y) {{ log.push(y); this.scrollY = y; }} }};
const filesPanes = {{ files: {{ isOpen: () => active, setActive: (on) => {{ active = on; }} }} }};
{chunk}
coverFiles();            // the reader covers the listing at 640
window.scrollY = 0;      // the reader's page
coverFiles();            // Edit: the listing is already covered
uncoverFiles();          // back to the listing
console.log(JSON.stringify([active, log]));
""")
    assert out == [True, [640]]


def _files_last_store(doc):
    at = doc.index("\nconst FILES_LAST_KEY") + 1
    end = doc.index("\nfunction dropProfileFilesLast(", at)
    return doc[at:doc.index("\n}\n", end) + 3]


def test_the_explorer_folder_is_remembered_per_session(doc, tmp_path):
    """Founder, 2026-09-25: reopening the explorer in a session goes back to the
    folder it was left at. Kept per session under the tmux id and creation
    time, so a rename keeps it, another session never sees it, a session that
    is gone (killed) loses it with the next list, and each computer (profile)
    has its own map."""
    store = _files_last_store(doc)
    out = _node_json(tmp_path, "store.mjs", f"""
const ls = {{}};
const localStorage = {{ getItem: (k) => (k in ls ? ls[k] : null), setItem: (k, v) => {{ ls[k] = v; }} }};
let profile = "p1";
function unreadProfileKey() {{ return profile; }}
{store}
const got = {{}};
keepFilesLast([{{ name: "work", sid: 3, created: 100 }}, {{ name: "play", sid: 4, created: 101 }}]);
rememberFilesDir("work", "/h/proj/src");
got.work = filesLastDir("work");
got.play = filesLastDir("play");
got.unknown = filesLastDir("nobody");
rememberFilesDir("nobody", "/x");
// Renamed: same tmux session, new name.
keepFilesLast([{{ name: "job", sid: 3, created: 100 }}, {{ name: "play", sid: 4, created: 101 }}]);
got.renamed = filesLastDir("job");
got.oldName = filesLastDir("work");
// Another computer's list: its own map, and it does not prune this one's.
profile = "p2";
keepFilesLast([{{ name: "job", sid: 3, created: 555 }}]);
got.otherProfile = filesLastDir("job");
profile = "p1";
keepFilesLast([{{ name: "job", sid: 3, created: 100 }}, {{ name: "play", sid: 4, created: 101 }}]);
got.back = filesLastDir("job");
// A tmux restart reuses $3 for a new session: different creation time.
keepFilesLast([{{ name: "job", sid: 3, created: 900 }}]);
got.reused = filesLastDir("job");
// Killed: the next list no longer names it.
keepFilesLast([{{ name: "a", sid: 7, created: 1 }}]);
rememberFilesDir("a", "/a");
forgetFilesDir("a");
got.forgot = filesLastDir("a");
rememberFilesDir("a", "/a2");
keepFilesLast([]);
got.pruned = JSON.parse(ls[FILES_LAST_KEY]).p1;
// A demo row has no sid and gets no key.
keepFilesLast([{{ name: "demo" }}]);
rememberFilesDir("demo", "/d");
got.demo = filesLastDir("demo");
console.log(JSON.stringify(got));
""")
    assert out == {"work": "/h/proj/src", "play": "", "unknown": "", "renamed": "/h/proj/src",
                   "oldName": "", "otherProfile": "", "back": "/h/proj/src", "reused": "",
                   "forgot": "", "pruned": {}, "demo": ""}
    # The list payload feeds it, a kill drops it at once, a forgotten computer
    # takes its map with it.
    assert "  keepFileViews(names);\n  keepFilesLast(sessions);\n" in doc
    assert "    dropFileView(name);\n    forgetFilesDir(name);\n" in doc
    assert "  dropProfileUnread(id);\n  dropProfileFilesLast(id);\n" in doc
    # Written from the markup's own pane, over a terminal, on the working tree.
    assert ('  if (id === "files" && filesOrigin === "screen-term" && !filesRef && currentSession\n'
            '      && root.classList.contains("active")) {\n'
            '    rememberFilesDir(currentSession, data.path);') in doc


# name, remembered folder, what the disk says about it, docked
# -> the folder opened, whether the memory was forgotten, synced cwd, held folder
OPEN_AT_CWD_CASES = [
    ("reopen restores the folder", "/h/p/deep", "ok", True,
     ["/h/p/deep"], False, "/h/p", "/h/p/deep"),
    ("reopen full screen", "/h/p/deep", "ok", False,
     ["/h/p/deep"], False, "", ""),
    ("new session follows the terminal", "", "ok", True,
     ["/h/p"], False, "/h/p", ""),
    ("remembered folder is the cwd", "/h/p", "ok", True,
     ["/h/p"], False, "/h/p", ""),
    ("missing folder falls back", "/h/p/gone", "not_found", True,
     ["/h/p"], True, "/h/p", ""),
    ("network failure falls back, memory kept", "/h/p/deep", "network", True,
     ["/h/p"], False, "/h/p", ""),
]


@pytest.mark.parametrize("name,held,disk,docked,opened,forgot,synced,heldAt",
                         OPEN_AT_CWD_CASES, ids=[c[0] for c in OPEN_AT_CWD_CASES])
def test_opening_the_explorer_goes_back_to_the_remembered_folder(
        doc, tmp_path, name, held, disk, docked, opened, forgot, synced, heldAt):
    fn = _js_chunk(doc, "async function filesOpenAtCwd(opts) {")
    out = _node_json(tmp_path, "open.mjs", f"""
const id = "files";
const filesPanes = {{}};
let currentSession = "work";
let filesPath = "", filesDocked = false, filesSyncedCwd = "", filesHeldAt = "stale";
const opened = [];
let forgot = false;
async function fetchPaneCwd() {{ return "/h/p"; }}
function filesLastDir(s) {{ return s === "work" ? {json.dumps(held)} : ""; }}
function forgetFilesDir(s) {{ forgot = true; }}
async function fsList(p) {{
  const disk = {json.dumps(disk)};
  if (disk === "ok") return {{ path: p }};
  const e = new Error(disk === "network" ? "Failed to fetch" : disk);
  if (disk !== "network") e.code = disk;
  throw e;
}}
async function openExplorer(p) {{ opened.push(p); filesPath = p; filesDocked = {json.dumps(docked)}; return true; }}
{fn}
await filesOpenAtCwd();
console.log(JSON.stringify({{ opened, forgot, filesSyncedCwd, filesHeldAt }}));
""")
    assert out == {"opened": opened, "forgot": forgot,
                   "filesSyncedCwd": synced, "filesHeldAt": heldAt}


# Following after a reopen at a remembered folder: steps of the tick's cwd
# answer (or "nav" for the user browsing one level in) -> folder after each.
FOLLOW_CASES = [
    ("unchanged cwd does not yank the pane", ["/h/p", "/h/p"], ["/h/p/deep", "/h/p/deep"]),
    ("a cd moves it, and it follows from there", ["/h/p/new", "/h/p/other"],
     ["/h/p/new", "/h/p/other"]),
    ("browsed away, a cd does not move it", ["nav", "/h/p/new"], ["/h/p/deep/sub", "/h/p/deep/sub"]),
]


@pytest.mark.parametrize("name,steps,want", FOLLOW_CASES, ids=[c[0] for c in FOLLOW_CASES])
def test_following_after_a_reopen_waits_for_the_terminal_to_move(doc, tmp_path, name, steps, want):
    chunk = (_js_chunk(doc, "function filesFollowsCwd() {") + "\nlet filesCwdBusy = false;\n"
             + _js_chunk(doc, "async function followPaneCwd() {"))
    assert "\nlet filesCwdBusy = false;\nasync function followPaneCwd() {" in doc
    out = _node_json(tmp_path, "follow.mjs", f"""
const cls = () => ({{ classList: {{ contains: () => false }} }});
function $(id) {{ return cls(); }}
function q(id) {{ return cls(); }}
let filesDocked = true, filesRef = "", ws = null;
let filesStack = ["/h/p/deep"], filesPath = "/h/p/deep";
let filesSyncedCwd = "/h/p", filesHeldAt = "/h/p/deep";
let answer = "";
async function fetchPaneCwd() {{ return answer; }}
async function loadDir(p) {{ filesPath = p; if (!filesStack.length) filesStack.push(p); return true; }}
{chunk}
const got = [];
for (const s of {json.dumps(steps)}) {{
  if (s === "nav") {{ filesPath = "/h/p/deep/sub"; filesStack.push(filesPath); }}
  else {{ answer = s; await followPaneCwd(); }}
  got.push(filesPath);
}}
console.log(JSON.stringify(got));
""")
    assert out == want


def test_a_closed_explorer_leaves_no_rows_for_the_next_open(doc, tmp_path):
    """Founder, v0.9.192: reopening showed the folder the pane was closed on,
    then jumped to the terminal's cwd once that listing landed (seconds on the
    cluster mount). Those rows were leftovers, not a restore. Every way out
    empties the rows and crumbs, so an open shows nothing until its own
    folder lands."""
    fn = _js_chunk(doc, "function filesClearListing() {")
    out = _node_json(tmp_path, "clear.mjs", f"""
const els = {{ "files-list": {{ innerHTML: "<div>old</div>" }},
  "files-crumbs": {{ innerHTML: "<b>paper</b>" }}, "files-empty": {{ style: {{ display: "block" }} }} }};
function q(id) {{ return els[id]; }}
let stopped = 0, filesEntries = [1, 2];
function stopThumbs() {{ stopped++; }}
function filesStopLoad() {{}}
{fn}
filesClearListing();
console.log(JSON.stringify([els["files-list"].innerHTML, els["files-crumbs"].innerHTML,
  els["files-empty"].style.display, filesEntries.length, stopped]));
""")
    assert out == ["", "", "none", 0, 1]
    for head in ("function closeExplorer() {", "function closeDockedFiles() {",
                 "function filesTeardown() {"):
        assert "  filesClearListing();\n" in _js_chunk(doc, head), head


# (x, y, menu w, h, pane box right, bottom) in a 1400x900 window -> left, top
MENU_PLACE_CASES = [
    ("opens at the pointer", 300, 200, 170, 130, 1400, 900, [300, 200]),
    ("flips left at the right edge", 1350, 200, 170, 130, 1400, 900, [1180, 200]),
    ("flips up at the bottom edge", 300, 850, 170, 130, 1400, 900, [300, 720]),
    ("flips both near the bottom-right row", 1380, 880, 170, 130, 1400, 900, [1210, 750]),
    ("flips up at a top-row pane's bottom", 900, 420, 170, 130, 1400, 450, [900, 290]),
    ("clamped inside the window after a flip", 100, 200, 170, 130, 200, 900, [6, 200]),
    ("taller than the room either way", 300, 60, 170, 130, 1400, 150, [300, 6]),
    ("exactly fits against the edge", 1224, 764, 170, 130, 1400, 900, [1224, 764]),
]


@pytest.mark.parametrize("name,x,y,w,h,right,bottom,want", MENU_PLACE_CASES,
                         ids=[c[0] for c in MENU_PLACE_CASES])
def test_the_right_click_menu_sits_at_the_pointer(doc, tmp_path, name, x, y, w, h,
                                                  right, bottom, want):
    """Founder, 2026-09-25: a right-click's actions open next to the file like
    a desktop file manager, not in a sheet in the middle. Top-left at the
    pointer, flipped left/up past the pane's edge, clamped 6px inside the
    window."""
    fn = _js_chunk(doc, "function filesMenuPlace(")
    out = _node_json(tmp_path, "place.mjs", f"""
{fn}
const p = filesMenuPlace({x}, {y}, {w}, {h}, {{ right: {right}, bottom: {bottom} }}, 1400, 900, 6);
console.log(JSON.stringify([p.left, p.top]));
""")
    assert out == want


def test_a_right_click_raises_the_menu_and_a_long_press_the_sheet(doc, tmp_path):
    """Same rows, same visibility rules; only a point decides the shape."""
    fn = _js_chunk(doc, "function filesShowActions(")
    out = _node_json(tmp_path, "route.mjs", f"""
const els = {{}};
function $(id) {{ return els[id] = els[id] || {{ style: {{}}, textContent: "" }}; }}
const FILES_HTML_RE = /\\.html?$/i;
function hasCap() {{ return false; }}
const shown = [];
function showSheet(on, id) {{ shown.push("sheet " + id); }}
function filesShowMenu(at) {{ shown.push("menu " + at.x + "," + at.y); }}
{fn}
filesShowActions({{ name: "a.html", type: "file" }}, {{ x: 5, y: 7 }});
filesShowActions({{ name: "docs", type: "dir" }});
console.log(JSON.stringify({{ shown, ctxEdit: els["ctx-file-edit"].style.display,
  ctxDl: els["ctx-file-download"].style.display, dl: els["btn-file-download"].style.display,
  edit: els["btn-file-edit"].style.display }}));
""")
    assert out == {"shown": ["menu 5,7", "sheet sheet-file-actions"], "ctxEdit": "",
                   "ctxDl": "", "dl": "none", "edit": "none"}
    wire = _js_chunk(doc, "function wireRow(")
    assert "if (pressedByTouch) { openFileActions(entry); return; }" in wire
    assert 'pressedByTouch = ev.pointerType === "touch";' in wire
    assert "openFileActions(entry, { x: ev.clientX, y: ev.clientY, pane: root });" in wire
    # Escape is claimed on the window, ahead of the explorer's own Escape.
    assert ('window.addEventListener("keydown", (e) => {\n'
            '  if (e.key !== "Escape" || !filesMenuOpen()) return;') in doc
    assert "function closeFilesMenus() { showViewMenu(false); showRefMenu(false); filesHideMenu(); }" in doc
    assert '<div id="file-ctx-menu" class="ctx-menu" role="menu" hidden>' in doc


# ---------------------------------------------------------------------------
# Folder upload
# ---------------------------------------------------------------------------
# A fake of the File and Directory Entries API, for the walk and the drop:
# a directory's reader hands out at most `page` entries per readEntries call,
# the way Chrome stops at 100, and counts the calls.
FAKE_ENTRIES = """
let readCalls = 0;
function fileEntry(name) {
  return { name, isFile: true, isDirectory: false,
           file: (ok) => ok({ name, size: 1 }) };
}
function dirEntry(name, kids, page = 100) {
  return { name, isFile: false, isDirectory: true, createReader() {
    let at = 0;
    return { readEntries(ok) {
      readCalls++;
      const out = kids.slice(at, at + page); at += out.length;
      setTimeout(() => ok(out), 0);
    } };
  } };
}
"""


def test_a_dropped_folder_is_walked_page_by_page_under_its_own_name(doc, tmp_path):
    """Chrome answers readEntries 100 at a time; a walk that stopped at the
    first page would drop the rest of a big folder without a word. relPath
    starts with the dropped folder's name, and a folder with nothing in it is
    reported for the upload to make."""
    fn = _js_chunk(doc, "async function walkDroppedDir(")
    out = _node_json(tmp_path, "walk.mjs", FAKE_ENTRIES + fn + """
const many = Array.from({ length: 250 }, (_, i) => fileEntry("f" + i + ".jpg"));
const tree = dirEntry("photos", [
  ...many,
  dirEntry("2026", [fileEntry("a.jpg"), dirEntry("empty", [])]),
  dirEntry("blank", []),
]);
const into = await walkDroppedDir(tree, "", { items: [], empty: [], unreadable: 0 });
const rels = into.items.map((it) => it.relPath);
console.log(JSON.stringify({ n: rels.length, first: rels[0], last: rels[rels.length - 1],
  f249: rels.includes("photos/f249.jpg"), nested: rels.includes("photos/2026/a.jpg"),
  empty: into.empty, readCalls, named: into.items[0].file.name }));
""")
    assert out == {"n": 251, "first": "photos/f0.jpg", "last": "photos/2026/a.jpg",
                   "f249": True, "nested": True,
                   "empty": ["photos/2026/empty", "photos/blank"],
                   # photos: 3 full-or-part pages + the empty one; 2026: 2;
                   # each empty folder: 1.
                   "readCalls": 4 + 2 + 1 + 1, "named": "f0.jpg"}


DROP_HANDLER_STUBS = """
let serverDirs = false;
const calls = [];
function hasCapStrict(name) { return name === "upload_dirs" && serverDirs; }
function demoApiOn() { return false; }
function clearDropHints() {}
function isUploadDrag() { return true; }
function toast(m) { calls.push(["toast", m]); }
function holdToast(m) {}
function hideToast() {}
function uploadFiles(items, empty) {
  calls.push(["upload", items.map((it) => it.relPath), empty || []]);
}
let dropHandler = null;
const filesDropZone = { addEventListener(type, fn) { if (type === "drop") dropHandler = fn; } };
function dataTransfer(entries) {
  return { items: entries.map((e) => ({ kind: "file", webkitGetAsEntry: () => e,
                                        getAsFile: () => (e.isFile ? { name: e.name } : null) })) };
}
function drop(entries) {
  return dropHandler({ dataTransfer: dataTransfer(entries), preventDefault() {} });
}
"""


def _drop_code(doc):
    at = doc.index('\nfilesDropZone.addEventListener("drop", (ev) => {') + 1
    return doc[at:doc.index("\n});\n", at) + 5]


def test_a_folder_drop_uploads_its_tree_where_the_server_takes_folders(doc, tmp_path):
    code = "\n".join([_js_chunk(doc, "function droppedEntries("),
                      _js_chunk(doc, "async function walkDroppedDir("),
                      _drop_code(doc),
                      _js_chunk(doc, "async function uploadDropped(")])
    out = _node_json(tmp_path, "drop.mjs", FAKE_ENTRIES + DROP_HANDLER_STUBS + code + """
const mixed = () => [fileEntry("notes.txt"),
                     dirEntry("photos", [fileEntry("a.jpg"), dirEntry("x", [])])];
// An older server: the files in a mixed drop go, the folder is left out, and
// a drop of nothing but folders says why nothing happened.
drop(mixed());
drop([dirEntry("photos", [fileEntry("a.jpg")])]);
serverDirs = true;
drop(mixed());
await new Promise((r) => setTimeout(r, 50));
console.log(JSON.stringify(calls));
""")
    assert out == [
        ["upload", ["notes.txt"], []],
        ["toast", "Update the server to upload folders"],
        ["upload", ["notes.txt", "photos/a.jpg"], ["photos/x"]],
    ]


# user agent, maxTouchPoints, input has webkitdirectory -> row offered
PICKER_CASES = [
    ("desktop chrome", "Mozilla/5.0 (X11; Linux x86_64) Chrome/140", 0, True, True),
    ("mac safari", "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Safari/605", 0, True, True),
    ("iphone", "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Safari/604", 5, True, False),
    ("ipad as mac", "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Safari/605", 5, True, False),
    ("android chrome", "Mozilla/5.0 (Linux; Android 14) Chrome/140 Mobile", 5, True, True),
    ("no property", "Mozilla/5.0 (X11; Linux x86_64) Firefox/50", 0, False, False),
]


@pytest.mark.parametrize("name,ua,touch,prop,want", PICKER_CASES,
                         ids=[c[0] for c in PICKER_CASES])
def test_the_folder_picker_row_is_offered_only_where_it_picks_a_folder(
        doc, tmp_path, name, ua, touch, prop, want):
    """iOS Safari has webkitdirectory and ignores it, so the property alone is
    not the test."""
    code = _js_chunk(doc, "function a2hsPlatform(") + _js_chunk(doc, "function folderPickerWorks(")
    out = _node_json(tmp_path, "picker.mjs", f"""
// Node has a navigator of its own, which plain assignment cannot replace.
Object.defineProperty(globalThis, "navigator", {{
  value: {{ userAgent: {json.dumps(ua)}, maxTouchPoints: {touch} }} }});
globalThis.document = {{ createElement: () => ({json.dumps(prop)} ? {{ webkitdirectory: false }} : {{}}) }};
{code}
console.log(JSON.stringify(folderPickerWorks()));
""")
    assert out is want
    # And the row is hidden where the server cannot make a tree's folders.
    assert ('  $("btn-files-upload-dir").hidden = !(hasCapStrict("upload_dirs") '
            '&& folderPickerWorks());') in doc
    assert ('<input type="file" id="files-upload-dir-input" webkitdirectory multiple '
            'style="display:none">') in doc


def test_a_tree_upload_asks_about_existing_files_once(doc, tmp_path):
    """The first file already there raises one question and its answer holds
    for the batch; a file in the way of a folder is a failure, not a replace;
    empty folders are made level by level; one summary at the end."""
    code = UPLOAD_SENDER(doc) + _js_chunk(doc, "async function uploadTree(") \
        + _js_chunk(doc, "async function uploadTreeFile(")
    out = {}
    for answer in (True, False):
        out[answer] = _node_json(tmp_path, f"tree{answer}.mjs", f"""
const filesPath = "/x", id = "files";
const disk = new Set(["/x/p/a.txt", "/x/p/b.txt"]);
const posts = [], mkdirs = [], asked = [], toasts = [], held = [];
function joinPath(d, n) {{ return d + "/" + n; }}
function apiURL(p) {{ return p; }}
function authHeaders() {{ return {{}}; }}
function rejectToken() {{}}
function holdToast(m) {{ held.push(m); }}
function hideToast() {{}}
function toast(m) {{ toasts.push(m); }}
function loadDir() {{}}
function filesRefreshPeers() {{}}
function wsWrote() {{}}
async function appConfirm(msg, opts) {{ asked.push(opts.title); return {json.dumps(answer)}; }}
async function fsPost(route, body) {{ mkdirs.push(body.path); return {{ ok: true, status: 200 }}; }}
function hasCapStrict(name) {{ return name === "upload_stream"; }}
function answer(url) {{
  const q = new URLSearchParams(url.split("?")[1]);
  const path = q.get("path");
  posts.push(path + (q.get("overwrite") ? " !" : "") + (q.get("mkdirs") ? "" : " NO-MKDIRS"));
  if (path.startsWith("/x/p/blocked")) return {{ status: 409, body: {{ error: "not_a_directory" }} }};
  if (disk.has(path) && !q.get("overwrite")) return {{ status: 409, body: {{ error: "exists" }} }};
  return {{ status: 200, body: {{}} }};
}}
{FAKE_XHR}
{code}
const it = (relPath) => ({{ file: {{ size: 3 }}, relPath }});
await uploadTree([it("p/a.txt"), it("p/new.txt"), it("p/b.txt"), it("p/blocked/c.txt")],
                 ["p/e1/e2"]);
console.log(JSON.stringify({{ posts, mkdirs, asked, toasts, held }}));
""")
    yes, no = out[True], out[False]
    assert yes["asked"] == no["asked"] == ["Some of these files already exist"]
    # Once the answer is yes, the rest go with overwrite=1 up front.
    assert yes["posts"] == ["/x/p/a.txt", "/x/p/a.txt !", "/x/p/new.txt !", "/x/p/b.txt !",
                            "/x/p/blocked/c.txt !"]
    assert yes["toasts"] == ["Uploaded 3 files, 1 failed"]
    assert no["posts"] == ["/x/p/a.txt", "/x/p/new.txt", "/x/p/b.txt", "/x/p/blocked/c.txt"]
    assert no["toasts"] == ["Uploaded 1 file, 2 skipped, 1 failed"]
    assert yes["mkdirs"] == ["/x/p", "/x/p/e1", "/x/p/e1/e2"]
    assert [m for m in yes["held"] if "%" not in m] == [
        "Uploading 1/4…", "Uploading 2/4…", "Uploading 3/4…", "Uploading 4/4…"]
    # Each file's bytes count on the same held line, under its i/n.
    assert "Uploading 1/4… 50%" in yes["held"]


# What the explorer's uploads go out through: the cap, the body-less check
# and the XMLHttpRequest sender, as the shell has them.
def UPLOAD_SENDER(doc):
    return "".join(_js_chunk(doc, head) for head in (
        "const DOWNLOAD_TICK_MS", "function uploadCap(", "const UPLOAD_CHECK_BYTES",
        "async function uploadCheck(", "function sendUpload("))


# An XMLHttpRequest that answers through answer(url) -> {status, body} and
# records the body it was handed; fetch (the check) answers the same way.
FAKE_XHR = """
const sent = [];
class XMLHttpRequest {
  constructor() { this.upload = {}; }
  open(method, url) { this.url = url; }
  setRequestHeader() {}
  send(body) {
    sent.push(body);
    if (this.upload.onprogress) this.upload.onprogress({ lengthComputable: true, loaded: 1, total: 2 });
    const a = answer(this.url);
    this.status = a.status; this.responseText = JSON.stringify(a.body);
    setTimeout(() => this.onload(), 0);
  }
}
async function fetch(url, opts) {
  const a = answer(url);
  return { ok: a.status < 300, status: a.status, json: async () => a.body };
}
"""


def test_a_big_upload_asks_before_it_sends_and_a_small_one_just_sends(doc, tmp_path):
    """Past UPLOAD_CHECK_BYTES the name is checked with no body, so a taken
    name costs no bytes and the Replace? question still comes; below it, and
    on a server without upload_stream, the body goes straight out. Over the
    cap, nothing is sent and the message names the real limit."""
    code = UPLOAD_SENDER(doc) + _js_chunk(doc, "async function uploadFile(")
    out = _node_json(tmp_path, "single.mjs", f"""
const filesPath = "/x";
const posts = [], asked = [], held = [];
let stream = true, replace = false;
function joinPath(d, n) {{ return d + "/" + n; }}
function apiURL(p) {{ return p; }}
function authHeaders() {{ return {{}}; }}
function rejectToken() {{}}
function holdToast(m, frac) {{ held.push([m, frac]); }}
function hideToast() {{}}
function confirm(m) {{ asked.push(m); return replace; }}
function hasCapStrict(name) {{ return name === "upload_stream" && stream; }}
function answer(url) {{
  const q = new URLSearchParams(url.split("?")[1]);
  posts.push([q.get("path"), q.get("check") ? "check" : "body", q.get("overwrite") ? "!" : ""]);
  if (q.get("path") === "/x/taken" && !q.get("overwrite")) return {{ status: 409, body: {{ error: "exists" }} }};
  return {{ status: 200, body: {{}} }};
}}
{FAKE_XHR}
{code}
const MB = 1024 * 1024;
const res = {{}};
res.bigTakenDeclined = [await uploadFile({{ file: {{ name: "taken", size: 100 * MB }}, relPath: "taken" }}, false, "taken"), posts.splice(0), sent.splice(0).length];
replace = true;
res.bigTakenReplaced = [await uploadFile({{ file: {{ name: "taken", size: 100 * MB }}, relPath: "taken" }}, false, "taken"), posts.splice(0), sent.splice(0).length];
res.smallTaken = [await uploadFile({{ file: {{ name: "taken", size: 10 }}, relPath: "taken" }}, false, "taken"), posts.splice(0)];
res.overCap = [await uploadFile({{ file: {{ name: "huge", size: 3 * 1024 * MB }}, relPath: "huge" }}, false, "huge"), posts.splice(0)];
stream = false;
res.oldServerBig = [await uploadFile({{ file: {{ name: "big", size: 60 * MB }}, relPath: "big" }}, false, "big"), posts.splice(0)];
res.oldServerFits = [await uploadFile({{ file: {{ name: "fits", size: 40 * MB }}, relPath: "fits" }}, false, "fits"), posts.splice(0)];
console.log(JSON.stringify({{ res, asked, held }}));
""")
    r = out["res"]
    assert r["bigTakenDeclined"] == ["", [["/x/taken", "check", ""]], 0]
    assert r["bigTakenReplaced"] == [None, [["/x/taken", "check", ""], ["/x/taken", "body", "!"]], 1]
    assert r["smallTaken"] == [None, [["/x/taken", "body", ""], ["/x/taken", "body", "!"]]]
    assert r["overCap"] == ["Too large to upload (2 GB max)", []]
    assert r["oldServerBig"] == ["Too large to upload (50 MB max)", []]
    assert r["oldServerFits"] == [None, [["/x/fits", "body", ""]]]
    assert out["asked"] == ["taken already exists here. Replace it?"] * 3
    assert ["Uploading taken… 50%", 0.5] in out["held"]


def test_plain_files_keep_the_flat_upload_and_a_ref_is_read_only(doc):
    fn = _js_chunk(doc, "async function uploadFiles(")
    assert 'if (demoApiOn()) { toast("Not in the demo"); return; }' in fn
    assert 'if (refFor(filesPath)) { toast("Read-only on " + refFor(filesPath)); return; }' in fn
    assert 'if (empty.length || items.some((it) => it.relPath.includes("/"))) {' in fn
    assert 'if (items.length === 1) { if (done) toast("Uploaded " + items[0].file.name); }' in fn
    assert 'if (!confirm(f.name + " already exists here. Replace it?")) return "";' in doc


def test_the_explorer_head_has_a_refresh_key(doc):
    """For pointers, which have no pull-down: first of the folder's keys, on
    every pane (the second is a clone of the first's markup), spinning while
    the listing reloads, at a ref as well since fsList reads the ref."""
    tools = doc[doc.index('<span class="files-tools">'):]
    assert tools.index('id="btn-files-refresh"') < tools.index('id="btn-files-add"')
    assert ('<button class="icon-btn" id="btn-files-refresh" aria-label="Refresh" data-more-narrow\n'
            '            title="Refresh"><svg><use href="#i-m-reload"/></svg></button>') in doc
    at = doc.index('q("btn-files-refresh").addEventListener("click", async () => {')
    handler = doc[at:doc.index("\n});\n", at)]
    assert 'btn.classList.add("spin");' in handler
    assert "loadDir(filesPath)" in handler
    assert 'btn.classList.remove("spin");' in handler
    assert ".icon-btn.spin svg { animation: spin" in doc


def test_the_branch_bar_has_a_history_key(doc):
    """Beside the branch pop-up on the path bar (row 1 is untouched), a pill in
    its shape with the commit glyph and a word that goes on a narrow bar, gated
    on the server's git_log, swapping the listing for #files-history, which the
    second pane's copy carries emptied; while on, the title names the branch."""
    ref = doc[doc.index('<div id="files-ref-wrap" hidden>'):]
    ref = ref[:ref.index('<div id="files-ref-menu"')]
    assert ref.index('id="btn-files-ref"') < ref.index('id="btn-files-history"')
    assert ('<button type="button" id="btn-files-history" aria-pressed="false" '
            'aria-label="Commit history" title="Commit history">'
            '<svg><use href="#i-m-commit"/></svg><span class="ref-label">History</span></button>') in doc
    assert 'i-m-history' not in doc
    css = (SRC / "styles.css").read_text(encoding="utf-8")
    assert "@container (max-width: 420px) { #btn-files-history .ref-label { display: none; } }" in css
    title = _js_chunk(doc, "function syncFilesTitle() {")
    assert '"History · " + ref' in title
    assert 'filesHistoryOn ? "#i-m-commit" : "#i-m-folder"' in title
    assert "  syncFilesTitle();\n}" in _js_chunk(doc, "function syncHistoryView() {")
    wrap = doc[doc.index('<div class="files-wrap">'):]
    wrap = wrap[:wrap.index("</div>\n</div>")]
    assert '<div id="files-history" hidden></div>' in wrap
    assert 'history: (filesHistoryHanded = filesHistoryOn) ? {' in doc
    assert '"files-list", "files-crumbs", "files-suggest", "files-history"' in doc
    key = _js_chunk(doc, "function syncHistoryKey() {")
    assert 'hasCapStrict("git_log")' in key
    assert "  syncRefCap();\n  syncScCap();\n" in doc


def test_source_control_fragment_sits_before_boot_and_runs_nothing_at_load(doc):
    """After the explorer and the diff pane whose helpers it calls, and every
    top-level statement a declaration (the bundle's TDZ rule)."""
    at = build_mobile.JS_FRAGMENTS.index
    assert at("37-git-diff.js") < at("49-human-code.js") < at("50-source-control.js") < at("27-boot.js")
    src = (SRC / "js" / "50-source-control.js").read_text(encoding="utf-8")
    for line in src.splitlines():
        if not line or line[0] in " /}":
            continue
        assert re.match(r"(?:async )?function ", line), line


def test_a_commit_diff_is_drawn_without_actions(doc):
    """diffRender with no h keeps each block's box and drops its pill; the
    commit view passes none, and the diff lines are styled outside the
    wide-layout block so a phone colours them too."""
    render = _js_chunk(doc, "function diffRender(")
    assert "h ? diffBlockActs(scope, path, header, hunk, block, h) : null);" in render
    view = _js_chunk(doc, "function scCommitDiffView(")
    assert 'diffRender(body, data, "commit", info.path, null);' in view
    css = (SRC / "styles.css").read_text(encoding="utf-8")
    assert "\n.diff-line {\n" in css and "\n  .diff-line {" not in css
    assert "\n.diff-line.add {" in css


def test_the_workspace_column_toggles_files_and_source_control(doc):
    """The tree's head is the folder label reRoot writes, then a segmented
    control of two words, Folder and Git, at the right end; the view is closure
    state (the stashed ws keeps it), the panel is made on the first switch, every
    status answer repaints it, and the server's git_log gates its tab through
    syncScCap."""
    ws = _js_chunk(doc, "function makeWorkspace(")
    assert 'el("div", { class: "ws-seg", role: "tablist", "aria-label": "Explorer view" },' in ws
    head_row = ws[ws.index('const treeHead = el("div", { class: "ws-tree-head" },'):]
    assert head_row.index("treeLabel,") < head_row.index('class: "ws-seg"')
    assert '"aria-label": "Folder tree" }, "Folder");' in ws
    assert 'el("button", { type: "button", class: "ws-seg-tab on", role: "tab",' in ws
    assert '"aria-label": "Git: changes, commit and history" }, "Git");' in ws
    head = ws[ws.index("const segFiles"):ws.index("const treeLabel")]
    assert "svgIcon" not in head
    assert '<symbol id="i-m-commit" viewBox="0 0 24 24"' in doc
    re_root = _ws_inner(doc, "reRoot")
    assert "treeLabel.textContent = wsFolderLabel(path, ctx.home());" in re_root
    assert "treeHead.textContent" not in ws
    assert 'let wsView = "files";' in ws
    assert 'el("aside", { class: "ws-tree" }, treeHead, treeBody, scBox)' in ws
    view = _ws_inner(doc, "setView")
    assert "scp = scPanel(scContext());" in view and "if (sc && !scp) {" in view
    assert "if (scp) scp.paint(gitFiles, gitRoot);" in _ws_inner(doc, "paintStatus")
    caps = _ws_inner(doc, "syncCaps")
    assert 'segSc.hidden = !hasCapStrict("git_log");' in caps
    assert "if (scp) { scp.destroy(); scp = null; }" in _ws_inner(doc, "destroy")
    assert "if (ws) ws.syncCaps();" in doc and "if (ws) ws.syncRef();" in doc
    ctx = _js_chunk(doc, "function wsContext() {")
    assert "refRoot: () => filesRefRoot," in ctx
    # The lists are the poll's rows split three ways, the actions the diff
    # pane's, and a commit waits on its message, its server and its tree.
    panel = _js_chunk(doc, "function scPanel(")
    assert 'all.filter((f) => f.staged)' in panel
    assert 'all.filter((f) => f.unstaged && f.status !== "??")' in panel
    assert 'all.filter((f) => f.status === "??")' in panel
    assert 'scSection("Untracked", true)' in panel
    assert '!hasCapStrict("git_commit")' in panel
    assert 'e.key === "Enter" && (e.ctrlKey || e.metaKey)' in panel
    row = _js_chunk(doc, "function scFileRow(")
    assert "diffBadge(scope, f.status)" in row and "diffFileActs(scope, f, h)" in row


def test_a_git_diff_tab_has_a_key_that_is_never_a_path(doc):
    """addTab takes a caller's key, the diff tab's names its scope, commit and
    file, so open() of the same path still finds only the editor; fillTab
    mounts the commit diff view, live only for the staged scope."""
    ws = _js_chunk(doc, "function makeWorkspace(")
    assert "tab.key = props.key || wsTabKey(tab.path, tab.ref);" in ws
    og = _ws_inner(doc, "openGitDiff")
    assert 'const key = "gitdiff:" + info.scope + ":" + (info.sha || "") + ":" + info.rel;' in og
    assert 'kind: "gitdiff"' in og
    assert 'if (tab.kind === "gitdiff") return fillGitDiff(tab);' in _ws_inner(doc, "fillTab")
    fill = _ws_inner(doc, "fillGitDiff")
    assert "h: staged ? {" in fill and "scCommitDiffView(" in fill
    view = _js_chunk(doc, "function scCommitDiffView(")
    assert 'if (staged) diffRender(body, data, "staged", info.path, ctx.h);' in view


def test_the_source_control_view_ends_in_the_branch_history(doc):
    """scPanel mounts scHistory under the lists with no back key, loads it when
    the repo or the ref moves and reloads it after a commit; a file of a
    commit opens as a read-only gitdiff tab of scope commit."""
    panel = _js_chunk(doc, "function scPanel(")
    assert "scHistory({ root: ctx.root, openCommitDiff: ctx.openCommitDiff });" in panel
    assert "if (root) history.load(ref || \"HEAD\");" in panel
    assert "if (api.history) api.history.reload();" in panel
    ctx = _ws_inner(doc, "scContext")
    assert 'openCommitDiff: (info) => openGitDiff({\n        scope: "commit",' in ctx
    assert 'branch: () => (filesRepo && filesRepo.current) || "",' in _js_chunk(doc, "function wsContext() {")


def test_the_commit_log_is_coloured_by_kind_with_palette_tokens(doc, tmp_path):
    """The checked-out branch, other branches, remote branches and tags each
    get a class; the rules colour them from the palette's tokens only, so a
    user palette and dark mode carry them; the graph rail and ring are the
    accent, filled on the tip."""
    stub = """
function el(tag, attrs, ...kids) { return { cls: attrs.class, text: kids.join("") }; }
"""
    out = _node_json(tmp_path, "pills.mjs", stub + _js_chunk(doc, "function scRefPills(") + """
console.log(JSON.stringify(scRefPills(["HEAD -> main, origin/main, origin/HEAD, feature/x, tag: v1, fork/dev"])
  .map((p) => p.cls + " " + p.text)));
""")
    assert out == ["sc-pill head main", "sc-pill remote origin/main", "sc-pill remote origin/HEAD",
                   "sc-pill branch feature/x", "sc-pill tag v1", "sc-pill branch fork/dev"]
    css = (SRC / "styles.css").read_text(encoding="utf-8")
    for sel in (".sc-pill {", ".sc-pill.head {", ".sc-pill.remote {", ".sc-pill.tag {",
                ".sc-graph::after {", ".sc-graph::before {", ".sc-sha {", ".sc-author {", ".sc-time {"):
        at = css.index("\n" + sel)
        rule = css[at:css.index("}", at)]
        assert "#" not in rule and not re.search(r"\brgba?\(", rule), sel
    assert ".sc-commit.tip > .sc-graph::after { background: var(--umber); }" in css
    hist = _js_chunk(doc, "function scHistory(")
    assert "commitEl(c, root, !count && !i)" in hist
    assert 'el("span", { class: "sc-graph", "aria-hidden": "true" })' in hist


def test_a_refused_commit_says_why_in_a_line(doc, tmp_path):
    """git's own words, two lines at most, the second its fatal line when it
    has one; a timeout warns about a hook."""
    out = _node_json(tmp_path, "commit_err.mjs", _js_chunk(doc, "function scCommitError(") + """
console.log(JSON.stringify([
  scCommitError({ status: 409, data: { error: "identity", detail: "*** Please tell me who you are.\\n\\nRun\\n\\n  git config --global user.email\\n\\nfatal: no email was given and auto-detection is disabled" } }),
  scCommitError({ status: 409, data: { error: "commit_failed", detail: "hook said no\\nsecond line\\nthird" } }),
  scCommitError({ status: 409, data: { error: "nothing_to_commit", detail: "" } }),
  scCommitError({ status: 409, data: { error: "timeout", detail: "x" } }),
  scCommitError({ status: 0, data: null }),
]));
""")
    assert out[0] == ("*** Please tell me who you are. "
                      "fatal: no email was given and auto-detection is disabled")
    assert out[1] == "hook said no second line"
    assert out[2] == "Nothing to commit"
    assert "hook may have half-run" in out[3]
    assert out[4] == "Could not reach the server"


def _explorer_load(doc):
    return "\n".join(_js_chunk(doc, h) for h in (
        "function filesStopLoad() {", "async function loadDir(path, primed) {"))


def test_the_newest_folder_load_wins(doc, tmp_path):
    """On the cluster mount a listing can take a minute. A second tap while the
    first is pending aborts it, and the older answer, landing late, never
    paints over the folder asked for last; the pane is marked loading until
    the latest lands. A primed listing is painted without asking again."""
    out = _node_json(tmp_path, "load.mjs", """
let filesLoadSeq = 0, filesLoadCtrl = null;
const cls = new Set();
const root = { classList: { add: (c) => cls.add(c), remove: (c) => cls.delete(c),
                            contains: (c) => cls.has(c) } };
const painted = [], errors = [], asked = [], aborted = [];
function fsList(path, signal) {
  asked.push(path);
  return new Promise((res, rej) => {
    // The first folder answers late and ignores the abort, as a server
    // mid-scan does; the listing must still be dropped.
    setTimeout(() => res({ path }), path === "/slow" ? 60 : 10);
    signal.addEventListener("abort", () => aborted.push(path));
  });
}
function applyListing(d) { painted.push(d.path); }
function showListError(e) { errors.push(String(e)); }
""" + _explorer_load(doc) + """
const first = loadDir("/slow");
const during = cls.has("files-loading");
const second = loadDir("/fast");
const results = await Promise.all([first, second]);
const after = cls.has("files-loading");
await new Promise((r) => setTimeout(r, 80));
const primed = await loadDir("/p", { path: "/p" });
console.log(JSON.stringify({ results, painted, errors, asked, aborted, during, after, primed }));
""")
    assert out == {"results": [False, True], "painted": ["/fast", "/p"], "errors": [],
                   "asked": ["/slow", "/fast"], "aborted": ["/slow"],
                   "during": True, "after": False, "primed": True}


def test_closing_the_explorer_drops_a_listing_still_on_its_way(doc):
    assert "  filesStopLoad();\n" in _js_chunk(doc, "function filesClearListing() {")


def _open_at_cwd_harness(doc, body):
    store_at = doc.index("\nconst FILES_LAST_KEY") + 1
    end = doc.index("\nfunction dropProfileFilesLast(", store_at)
    store = doc[store_at:doc.index("\n}\n", end) + 3]
    return """
const ls = {};
const localStorage = { getItem: (k) => (k in ls ? ls[k] : null), setItem: (k, v) => { ls[k] = v; } };
function unreadProfileKey() { return "p"; }
""" + store + """
let id = "files", currentSession = "", filesHeldAt = "", filesDocked = false;
let filesPath = "", filesSyncedCwd = "";
const cwds = {}, listed = [], opened = [];
let firstPane = { open: false, at: "" };
const filesPanes = { files: { isOpen: () => firstPane.open, path: () => firstPane.at } };
async function fetchPaneCwd() { return cwds[currentSession]; }
async function fsList(path) { listed.push(path); return { path, entries: [] }; }
async function openExplorer(path, opts, primed) {
  opened.push([currentSession, path, !!primed]);
  filesPath = path;
  return true;
}
""" + _js_chunk(doc, "async function filesOpenAtCwd(opts) {") + body


def test_the_reopen_lists_the_remembered_folder_once(doc, tmp_path):
    """The journal showed each reopen listing the remembered folder twice: the
    probe, then the open. The probe's listing is the one painted."""
    out = _node_json(tmp_path, "reopen.mjs", _open_at_cwd_harness(doc, """
keepFilesLast([{ name: "a", sid: 1, created: 5 }]);
currentSession = "a"; cwds.a = "/home/u";
rememberFilesDir("a", "/mnt/cifs/paper");
await filesOpenAtCwd();
console.log(JSON.stringify({ listed, opened }));
"""))
    assert out == {"listed": ["/mnt/cifs/paper"], "opened": [["a", "/mnt/cifs/paper", True]]}


def test_one_sessions_folder_never_opens_in_another(doc, tmp_path):
    """Founder rule: each session has one remembered folder of its own, and a
    session with nothing remembered opens at its terminal's cwd. Neither the
    store, nor a pane left closed at the other session's folder, nor an old
    server whose two sessions share a creation second may hand B what A left."""
    out = _node_json(tmp_path, "isolate.mjs", _open_at_cwd_harness(doc, """
const got = {};
keepFilesLast([{ name: "a", sid: 1, created: 5 }, { name: "b", sid: 2, created: 5 }]);
cwds.a = "/home/u/a"; cwds.b = "/home/u/b";
currentSession = "a";
rememberFilesDir("a", "/mnt/cifs/paper");
await filesOpenAtCwd();
// The first pane is closed, still holding A's folder, when B opens a copy.
firstPane = { open: false, at: "/mnt/cifs/paper" };
currentSession = "b";
await filesOpenAtCwd();
id = "files#2";
await filesOpenAtCwd();
id = "files";
got.b = filesLastDir("b");
// An old server sends no sid, and both sessions were made in the same second.
keepFilesLast([{ name: "a", created: 7 }, { name: "b", created: 7 }]);
rememberFilesDir("a", "/mnt/cifs/old");
got.oldA = filesLastDir("a");
got.oldB = filesLastDir("b");
console.log(JSON.stringify({ got, listed, opened }));
"""))
    assert out["opened"] == [["a", "/mnt/cifs/paper", True],
                             ["b", "/home/u/b", False],
                             ["b", "/home/u/b", False]]
    assert out["listed"] == ["/mnt/cifs/paper"]
    assert out["got"] == {"b": "", "oldA": "", "oldB": ""}


def test_the_branch_question_is_asked_once_per_repo_in_flight(doc, tmp_path):
    """The journal showed /api/git/branches twice for one folder, each a minute
    of git over the mount. Folders tapped through while it is pending wait for
    that answer, which holds for any folder inside the repo it names; a folder
    outside it is asked about when the answer lands."""
    out = _node_json(tmp_path, "repo.mjs", """
let filesPath = "/r/a", filesRepo = null, filesRepoAsked = "", filesRepoBusy = false;
let filesHome = "/home/u";
const asked = [], waiting = [];
function demoApiOn() { return false; }
function hasCap() { return true; }
function syncRefBar() {}
function rejectToken() {}
function authHeaders() { return {}; }
function apiURL(u) { return u; }
function fetch(u) {
  asked.push(decodeURIComponent(u.split("path=")[1]));
  return new Promise((res) => waiting.push((body) => res({ status: 200, ok: true,
                                                           json: async () => body })));
}
""" + _js_chunk(doc, "function insideRoot(path, root) {") + _js_chunk(doc, "async function syncRepo() {") + """
const tick = () => new Promise((r) => setTimeout(r, 5));
const p1 = syncRepo();
filesPath = "/r/a/b";
syncRepo();
waiting.shift()({ root: "/r", current: "main", branches: ["main"] });
await p1;
const inRepo = { asked: asked.slice(), root: filesRepo && filesRepo.root };
filesPath = "/s/x";
const p2 = syncRepo();
filesPath = "/t/y";
waiting.shift()({ root: "/s", current: "main", branches: [] });
await p2; await tick();
console.log(JSON.stringify({ inRepo, asked }));
""")
    assert out == {"inRepo": {"asked": ["/r/a"], "root": "/r"},
                   "asked": ["/r/a", "/s/x", "/t/y"]}


# ---- the anonymous usage summary (45-usage.js) ------------------------------

USAGE_HOOKS = (
    ("function countOpen(opts) {", "explorer"),
    ("function openBrowser(url, tabs, at, id, opts) {", "browser"),
    ("function toggleDiffPane() {", "diff"),
    ("function sideMenuPick(from, type) {", "diff"),
    ("function sideClaim(id, opts) {", "side2"),
    ("function startRecording() {", "voice"),
    ("function openSettings(firstRun, tab) {", "settings"),
    ("async function openReader(path) {", "reader"),
    ("async function openEditor(path, opts) {", "editor"),
    ("function showImage(path, pager = null) {", "viewer"),
    ("async function openPdf(path) {", "viewer"),
    ("function openSearch() {", "search"),
    ("async function createAndOpenSession(base, exact, start) {", "newsess"),
)


@pytest.mark.parametrize("head,key", USAGE_HOOKS, ids=[h[0] for h in USAGE_HOOKS])
def test_each_way_in_is_counted(doc, head, key):
    assert f'usageCount("{key}")' in _js_chunk(doc, head)


def _usage_counters(doc):
    at = doc.index("\nconst usageCounts") + 1
    return doc[at:doc.index("\n", doc.index("function usageCount(", at)) + 1]


def _pane_opens_harness(doc):
    """The real ways in to the explorer and the diff pane, over the real column
    (26-side-pane.js). Each factory keeps its own closure, as in the shell: the
    explorer's inner openExplorer has the name of the app-wide one. Only the
    listing, the layout and the network are stubs."""
    side = "\n".join(_js_chunk(doc, h) for h in (
        "function sideType(id) {", "function sideFreeId(type) {",
        "function sideCreate(type) {", "function sideFocusedOf(type) {",
        "function sideClaim(id, opts) {", "function sideDrop(id) {",
        "function sideBootOpen(id, rec) {", "function sideMenuPick(from, type) {"))
    files = "\n".join(_js_chunk(doc, h) for h in (
        "async function openBeside(path, opts) {", "function countOpen(opts) {",
        "function openExplorer(path, opts, primed) {",
        "function openDockedFiles(path, opts, primed) {",
        "function closeDockedFiles() {", "function followSession() {",
        "async function filesOpenAtCwd(opts) {", "async function openPath(path) {"))
    diff = _js_chunk(doc, "function diffSetOpen(open, rec, opts) {")
    ways = "\n".join(_js_chunk(doc, h) for h in (
        "function filesPaneAt(id) {", "function openExplorer(path, opts) {",
        "function openPathInExplorer(path) {", "function openFilesAtCwd() {",
        "function filesOpenAtCwd(id, opts) {", "function filesFollowSession(id) {",
        "function closeDockedFiles(id) {", "function diffPaneAt(id) {",
        "function diffSetOpen(open, id, rec, opts) {", "function toggleDiffPane() {"))
    return _usage_counters(doc) + """
const mkEl = () => { const c = new Set(); return { style: {}, classList: {
  add: (...n) => n.forEach((x) => c.add(x)), remove: (...n) => n.forEach((x) => c.delete(x)),
  contains: (n) => c.has(n), toggle: (n, v) => { if (v) c.add(n); else c.delete(n); } } }; };
const els = {};
const $ = (id) => els[id] || (els[id] = mkEl());
const nop = () => {};
let wide = true, currentSession = "s", cwdWait = null;
const isWideLayout = () => wide;
const cfg = {}, history = { pushState: nop }, location = { href: "" };
const dbg = nop, toast = nop, syncChrome = nop, refit = nop, wsTermSync = nop;
const sideRemember = nop, sideLayout = nop, applySideWidth = nop, applySideSplit = nop;
const sideMainW = () => 1000, sideSetExpanded = nop, openBrowser = nop;
const sideMakers = {}, sideInst = {}, sideFocus = {};
let sideRows = [], sideWidth = 0, sideFull = null;
async function fetchPaneCwd() { await cwdWait; return "/h"; }
async function resolveFsPath(p) {
  if (p === "/gone") throw new Error("not_found");
  return p.endsWith("/") ? { kind: "dir", path: p } : { kind: "file", dir: "/h", entry: {} };
}
const filesLastDir = () => "", forgetFilesDir = nop, fsList = nop;
const filesPanes = {}, diffPanes = {};
""" + side + """
function makeFilesPane(id) {
  const root = mkEl(), q = () => mkEl();
  let filesDocked = false, filesOrigin = null, filesStack = [], filesHeldAt = "";
  let filesSyncedCwd = "", filesPath = "", ws = null, codeRow = null;
  const syncFilesExpand = nop, filesHistoryEnd = nop, closeFilesMenus = nop, openEntry = nop;
  const closePathEdit = nop, clearRefState = nop, filesClearListing = nop, dropRow = nop;
  const loadDir = async (p) => { filesPath = p; return true; }, navigateDir = loadDir;
""" + files + """
  sideInst[id] = { close: () => closeDockedFiles(), setExpanded: nop };
  return filesPanes[id] = { open: openExplorer, openPath, openAtCwd: filesOpenAtCwd, followSession,
    openBeside, openTab: async () => ({}), closeDocked: closeDockedFiles, fileShown: () => "",
    isDocked: () => filesDocked, isOpen: () => root.classList.contains("active"),
    path: () => filesPath,
    leave: () => { root.classList.remove("active"); $("screen-term").classList.add("active"); } };
}
function makeDiffPane(id) {
  const root = mkEl();
  let diffOpen = false, diffTab = "tracked";
  const syncDiffOpen = nop, diffRememberTab = nop, diffPoll = nop, syncDiffTabs = nop;
""" + diff + """
  sideInst[id] = { close: () => diffSetOpen(false), setExpanded: nop };
  return diffPanes[id] = { setOpen: diffSetOpen, isOpen: () => diffOpen };
}
const filesMakeAt = makeFilesPane, diffMakeAt = makeDiffPane;
""" + ways + """
sideMakers.files = (id) => !!filesPaneAt(id);
sideMakers.diff = (id) => !!diffPaneAt(id);
makeFilesPane("files"); makeDiffPane("diff");
$("screen-term").classList.add("active");
// Let every open that is a cwd or a path lookup away land.
const settle = () => new Promise((r) => setTimeout(r, 5));
const clear = () => { for (const id of sideRows.slice()) sideInst[id].close(); };
const got = {};
async function step(name, act) {
  const e = usageCounts.explorer, d = usageCounts.diff;
  await act();
  await settle();
  got[name] = [usageCounts.explorer - e, usageCounts.diff - d, sideRows.join(" ")];
}
"""


def test_every_open_of_the_explorer_and_the_diff_pane_counts_once(doc, tmp_path):
    """The folder key, a path in the terminal and the split menu opened panes
    the summary never heard of (2 visits each in 90 days). One count per open
    the user asked for: none for a close, a restore, a pane already open or an
    open that did not happen."""
    out = _node_json(tmp_path, "opens.mjs", _pane_opens_harness(doc) + """
await step("key", () => openFilesAtCwd());
await step("key closes", () => openFilesAtCwd());
let land;
cwdWait = new Promise((r) => { land = r; });
await step("key twice while the cwd is asked", () => { openFilesAtCwd(); openFilesAtCwd(); land(); });
await step("path in an open pane", () => openPathInExplorer("/h/d/"));
clear();
await step("folder path", () => openPathInExplorer("/h/d/"));
clear();
await step("file path", () => openPathInExplorer("/h/a.py"));
clear();
await step("missing path", () => openPathInExplorer("/gone"));
await step("rail moved on", () => { openFilesAtCwd(); currentSession = "t"; });
await step("chord", () => toggleDiffPane());
await step("split files", () => sideMenuPick("diff", "files"));
await step("chord closes", () => toggleDiffPane());
await step("split diff", () => sideMenuPick("files", "diff"));
clear();
await step("split files twice", async () => {
  sideMenuPick("files", "files"); await settle(); sideMenuPick("files", "files"); });
clear();
await step("split diff twice", () => { sideMenuPick("", "diff"); sideMenuPick("diff", "diff"); });
// Both rows hold unsaved work, so the column turns the arrival away.
const shut = ["diff", "diff#2"].map((id) => [id, sideInst[id].close]);
for (const [id] of shut) sideInst[id].close = nop;
await step("refused files", () => openFilesAtCwd());
for (const [id, close] of shut) sideInst[id].close = close;
clear();
await step("boot files and diff", () => { sideBootOpen("files"); sideBootOpen("diff", null); });
clear();
await step("boot copies", () => { sideBootOpen("files#2"); sideBootOpen("diff#2", null); });
clear();
await step("switch back", () => { diffSetOpen(true, "diff"); });
clear();
sideBootOpen("files");
await settle();
await step("code beside a brief", () => filesPanes.files.openBeside("/h/a.py"));
clear();
wide = false;
await step("phone key", () => openFilesAtCwd());
filesPanes.files.leave();
await step("phone path", () => openPathInExplorer("/h/a.py"));
filesPanes.files.leave();
$("screen-term").classList.remove("active");
await step("session list folder", () => openExplorer(""));
console.log(JSON.stringify(got));
""")
    assert out == {
        "key": [1, 0, "files"],
        "key closes": [0, 0, ""],
        "key twice while the cwd is asked": [1, 0, "files"],
        "path in an open pane": [0, 0, "files"],
        "folder path": [1, 0, "files"],
        "file path": [1, 0, "files"],
        "missing path": [0, 0, ""],
        "rail moved on": [0, 0, ""],
        "chord": [0, 1, "diff"],
        "split files": [1, 0, "diff files"],
        "chord closes": [0, 0, "files"],
        "split diff": [0, 1, "files diff"],
        "split files twice": [2, 0, "files files#2"],
        "split diff twice": [0, 2, "diff diff#2"],
        "refused files": [0, 0, "diff diff#2"],
        "boot files and diff": [0, 0, "diff files"],
        "boot copies": [0, 0, "diff#2 files#2"],
        "switch back": [0, 0, "diff"],
        "code beside a brief": [0, 0, "files files#2"],
        "phone key": [1, 0, ""],
        "phone path": [1, 0, ""],
        "session list folder": [1, 0, ""],
    }


def test_sessions_seen_and_reconnects_are_counted(doc):
    opener = _js_chunk(doc, "function openTerminal(name, resumed) {")
    assert "if (!demoMode) usageSeen.add(name);" in opener
    retry = _js_chunk(doc, "function scheduleReconnect() {")
    # After both early returns: a hidden page and an offline one do not retry.
    assert retry.index("usageReconnects += 1;") > retry.index("if (netOffline()) {")
    assert _js_chunk(doc, "function sideClaim(id, opts) {").count('usageCount("side2")') == 1


# The consent wording's current version, read from the fragment so a bump that
# re-asks every device does not also rewrite these expectations.
TEXT_V = int(re.search(r"const USAGE_TEXT_VERSION = (\d+);",
                       (SRC / "js" / "45-usage.js").read_text(encoding="utf-8")).group(1))


def _usage_harness(doc, text_version=None):
    """The real usage code under node: the 01 counters, cfg's three usage keys,
    parseUA, and the whole 45 fragment, over stubbed browser globals. The DOM is
    a map of elements with a class list and click listeners, showSheet keeps
    the one shown, and the load-time timer is parked in `timers` rather than
    run. `text_version` rewrites the question's version constant, standing in
    for a later build that changed the wording."""
    counters = _usage_counters(doc)
    keys = doc[doc.index("  // The anonymous usage summary (45-usage.js)."):]
    keys = keys[:keys.index("\n};\n")]
    frag = (SRC / "js" / "45-usage.js").read_text(encoding="utf-8")
    assert frag in doc
    if text_version is not None:
        assert re.search(r"const USAGE_TEXT_VERSION = \d+;", frag)
        frag = re.sub(r"const USAGE_TEXT_VERSION = \d+;",
                      f"const USAGE_TEXT_VERSION = {text_version};", frag)
    gate = "\n".join(_js_chunk(doc, h) for h in (
        "function testGateActive(", "function testGateLocked("))
    return f"""
const els = {{}};
function $(id) {{
  if (!els[id]) {{
    const cls = new Set(), on = {{}};
    els[id] = {{ id, on, classList: {{ contains: (c) => cls.has(c),
      toggle: (c, v) => {{ if (v) cls.add(c); else cls.delete(c); }} }},
      addEventListener: (t, fn) => {{ on[t] = fn; }}, click() {{ if (on.click) on.click({{}}); }} }};
  }}
  return els[id];
}}
let shown = null, shows = 0;
function showSheet(v, id = "sheet-settings") {{
  shown = v ? id : null;
  if (v) shows += 1;
  $("sheet-scrim").classList.toggle("show", v);
}}
let setupMode = false, voiceStep = false, rowSyncs = 0;
function syncUsageRows() {{ rowSyncs += 1; }}
function dbg() {{}}
// The public build's gate (02-debug-log.js): empty, so never locked.
const TEST_GATE = "";
{gate}
const timers = [];
const setTimeout = (fn, ms) => {{ timers.push({{ fn, ms }}); }};
const ls = {{}};
const localStorage = {{ getItem: (k) => (k in ls ? ls[k] : null),
  setItem: (k, v) => {{ ls[k] = String(v); }}, removeItem: (k) => {{ delete ls[k]; }} }};
const listeners = {{}};
const on = (t, fn) => {{ (listeners[t] = listeners[t] || []).push(fn); }};
const fire = (t, e) => (listeners[t] || []).forEach((fn) => fn(e || {{}}));
const document = {{ visibilityState: "visible", addEventListener: on }};
const window = {{ addEventListener: on }};
const beacons = [];
const navigator = {{ userAgent: "", maxTouchPoints: 0,
  sendBeacon: (url, blob) => {{ beacons.push({{ url, blob }}); return true; }} }};
let location = {{ hostname: "pockettui.com" }};
let SAME_ORIGIN = false;
let demoMode = false;
let paired = true;
function needsSetup() {{ return !paired; }}
let currentSession = null;
let appV = "0.9.210", serverVersion = "0.9.209";
function appVersion() {{ return appV; }}
let wide = false;
function isWideLayout() {{ return wide; }}
let pwa = false;
function a2hsInstalled() {{ return pwa; }}
{counters}
const cfg = {{
{keys}
}};
{_js_chunk(doc, "const REPORT_BROWSERS")}
{_js_chunk(doc, "function parseUA(")}
{frag}
"""


UA_IPHONE = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 "
             "(KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1")
UA_ANDROID = ("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/129.0.0.0 Mobile Safari/537.36")
UA_MAC = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
          "(KHTML, like Gecko) Version/18.0 Safari/605.1.15")
UA_OLD_IPAD = ("Mozilla/5.0 (iPad; CPU OS 12_5 like Mac OS X) AppleWebKit/605.1.15 "
               "(KHTML, like Gecko) Version/12.1 Mobile/15E148 Safari/604.1")
UA_WIN = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/129.0 Safari/537.36"
UA_CROS = "Mozilla/5.0 (X11; CrOS x86_64 14541.0.0) AppleWebKit/537.36 Chrome/129.0 Safari/537.36"
UA_LINUX = "Mozilla/5.0 (X11; Linux x86_64; rv:130.0) Gecko/20100101 Firefox/130.0"


def test_usage_payload_carries_only_the_allowed_fields(doc, tmp_path):
    uas = {"iphone": [UA_IPHONE, 5], "android": [UA_ANDROID, 5], "mac": [UA_MAC, 0],
           "ipad": [UA_MAC, 5], "oldipad": [UA_OLD_IPAD, 5], "win": [UA_WIN, 0],
           "cros": [UA_CROS, 0], "linux": [UA_LINUX, 0], "odd": ["curl/8", 0]}
    out = _node_json(tmp_path, "payload.mjs", _usage_harness(doc) + f"""
const got = {{}};
usageCount("explorer"); usageCount("explorer"); usageCount("voice"); usageCount("nope");
usageSeen.add("a"); usageSeen.add("b"); usageSeen.add("a");
usageReconnects = 3;
got.plain = usagePayload(usageStart + 12900);
cfg.usageId = "0b8f5e1c-2d3a-4b5c-9d6e-7f8091a2b3c4";
got.withId = usagePayload(usageStart + 1000).id;
cfg.usageId = "";
got.shellHosted = usageShell();
location = {{ hostname: "example.net" }};
got.shellOther = usageShell();
SAME_ORIGIN = true;
got.shellSelf = usageShell();
got.os = {{}};
for (const [k, [ua, mtp]] of Object.entries({json.dumps(uas)})) {{
  navigator.userAgent = ua; navigator.maxTouchPoints = mtp;
  got.os[k] = usagePayload().os;
}}
appV = "0.9.1 <b>/x"; serverVersion = "a".repeat(40);
wide = true; pwa = true;
const p = usagePayload();
got.app = p.app; got.srv = p.srv; got.layout = p.layout; got.pwa = p.pwa;
console.log(JSON.stringify(got));
""")
    plain = out["plain"]
    assert sorted(plain) == sorted(["v", "app", "srv", "shell", "os", "layout", "pwa",
                                    "secs", "rc", "seen", "f"])
    assert plain["v"] == 1 and plain["app"] == "0.9.210" and plain["srv"] == "0.9.209"
    assert plain["shell"] == "hosted" and plain["layout"] == "phone" and plain["pwa"] == 0
    assert plain["secs"] == 12 and plain["rc"] == 3 and plain["seen"] == 2
    assert plain["f"] == {"explorer": 2, "browser": 0, "diff": 0, "side2": 0, "voice": 1,
                          "settings": 0, "reader": 0, "editor": 0, "viewer": 0,
                          "search": 0, "newsess": 0}
    assert out["withId"] == "0b8f5e1c-2d3a-4b5c-9d6e-7f8091a2b3c4"
    assert (out["shellHosted"], out["shellOther"], out["shellSelf"]) == ("hosted", "other", "self")
    assert out["os"] == {"iphone": "ios", "android": "android", "mac": "mac", "ipad": "ipados",
                         "oldipad": "ipados", "win": "windows", "cros": "chromeos",
                         "linux": "linux", "odd": "other"}
    assert out["app"] == "0.9.1bx" and out["srv"] == "a" * 20
    assert out["layout"] == "desktop" and out["pwa"] == 1


def test_usage_sends_once_per_stint_and_only_when_it_should(doc, tmp_path):
    out = _node_json(tmp_path, "stint.mjs", _usage_harness(doc) + """
const got = {};
const back = (s) => { usageStart = Date.now() - s * 1000; };
back(6);
got.first = usageFlush();
got.second = usageFlush();
got.afterTwo = beacons.length;
// Both backgrounding events on one hide: one beacon.
usageResume(); back(6);
document.visibilityState = "hidden"; fire("visibilitychange"); fire("pagehide");
got.afterHide = beacons.length;
// Coming back starts a new stint with zeroed counters.
usageCount("diff"); usageSeen.add("x"); usageReconnects = 4;
document.visibilityState = "visible"; fire("visibilitychange");
got.zeroed = usageCounts.diff === 0 && usageSeen.size === 0 && usageReconnects === 0 && !usageSent;
back(7);
fire("pagehide");
got.afterReturn = beacons.length;
// A bfcache restore is a new stint too, and the open session is part of it.
currentSession = "s1";
fire("pageshow", { persisted: true });
got.seenOnResume = usageSeen.size;
back(6);
cfg.usageOff = true; got.off = usageFlush(); cfg.usageOff = false;
demoMode = true; got.demo = usageFlush(); demoMode = false;
paired = false; got.unpaired = usageFlush(); paired = true;
back(4); got.short = usageFlush();
got.suppressed = beacons.length;
const b = beacons[0];
got.url = b.url; got.type = b.blob.type;
got.body = JSON.parse(await b.blob.text());
// No beacon: the no-cors text/plain fetch carries it.
const fetches = [];
globalThis.fetch = (u, o) => { fetches.push({ u, o }); return Promise.resolve(); };
navigator.sendBeacon = () => false;
usageResume(); back(6); usageFlush();
got.fetch = fetches.map((x) => ({ u: x.u, method: x.o.method, mode: x.o.mode,
  keepalive: x.o.keepalive, ct: x.o.headers["Content-Type"], v: JSON.parse(x.o.body).v }));
console.log(JSON.stringify(got));
""")
    assert out["first"] is True and out["second"] is False and out["afterTwo"] == 1
    assert out["afterHide"] == 2
    assert out["zeroed"] is True
    assert out["afterReturn"] == 3
    assert out["seenOnResume"] == 1
    assert not any(out[k] for k in ("off", "demo", "unpaired", "short"))
    assert out["suppressed"] == 3
    assert out["url"] == "https://pockettui.com/api/wave" and out["type"] == "text/plain"
    assert out["body"]["v"] == 1 and out["body"]["secs"] >= 5
    assert out["fetch"] == [{"u": "https://pockettui.com/api/wave", "method": "POST",
                             "mode": "no-cors", "keepalive": True, "ct": "text/plain", "v": 1}]


def test_usage_id_lifecycle_and_consent(doc, tmp_path):
    out = _node_json(tmp_path, "consent.mjs", _usage_harness(doc) + """
const got = {};
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
got.dueNone = usageConsentDue();
ls.pockettui_usage_consent = "{nope";
got.dueBad = usageConsentDue();
ls.pockettui_usage_consent = JSON.stringify({ consent: true, at: "x", v: 0 });
got.dueOld = usageConsentDue();
delete ls.pockettui_usage_consent;
usageGrant();
const id1 = ls.pockettui_usage_id;
const rec1 = JSON.parse(ls.pockettui_usage_consent);
got.grant = { uuid: UUID.test(id1), consent: rec1.consent, v: rec1.v,
  at: !isNaN(Date.parse(rec1.at)), due: usageConsentDue(), cfgId: cfg.usageId === id1 };
usageRevoke();
const rec2 = JSON.parse(ls.pockettui_usage_consent);
got.revoke = { gone: !("pockettui_usage_id" in ls), consent: rec2.consent, v: rec2.v,
  due: usageConsentDue() };
usageGrant();
got.regrant = UUID.test(ls.pockettui_usage_id) && ls.pockettui_usage_id !== id1;
usageSetOff(true);
got.offDeletes = !("pockettui_usage_id" in ls) && ls.pockettui_usage_off === "1" &&
  JSON.parse(ls.pockettui_usage_consent).consent === false;
usageSetOff(false);
got.onAgain = !("pockettui_usage_off" in ls) && !("pockettui_usage_id" in ls);
// The fallback for a plain-http LAN shell, where randomUUID does not exist.
const real = crypto.randomUUID;
Object.defineProperty(crypto, "randomUUID", { value: undefined, configurable: true });
const minted = new Set();
for (let i = 0; i < 50; i++) minted.add(usageMintId());
Object.defineProperty(crypto, "randomUUID", { value: real, configurable: true });
got.fallback = minted.size === 50 && [...minted].every((u) => UUID.test(u));
ls.pockettui_usage_id = "not-a-uuid";
got.badIdIgnored = cfg.usageId === "";
console.log(JSON.stringify(got));
""")
    assert out["dueNone"] is True and out["dueBad"] is True and out["dueOld"] is True
    assert out["grant"] == {"uuid": True, "consent": True, "v": TEXT_V, "at": True,
                            "due": False, "cfgId": True}
    assert out["revoke"] == {"gone": True, "consent": False, "v": TEXT_V, "due": False}
    assert out["regrant"] is True
    assert out["offDeletes"] is True and out["onAgain"] is True
    assert out["fallback"] is True and out["badIdIgnored"] is True


ASK_JS = """
const got = {};
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const fresh = () => { usageAsked = false; shown = null; shows = 0;
  $("sheet-scrim").classList.toggle("show", false); };
"""


def test_usage_question_shows_once_per_load_and_only_on_a_quiet_screen(doc, tmp_path):
    out = _node_json(tmp_path, "ask.mjs", _usage_harness(doc) + ASK_JS + """
got.timer = timers.map((t) => t.ms);
// Each guard on its own, from a fresh load where the question is due.
cfg.usageOff = true; got.off = usageAskIfDue("t"); cfg.usageOff = false;
demoMode = true; got.demo = usageAskIfDue("t"); demoMode = false;
paired = false; got.unpaired = usageAskIfDue("t"); paired = true;
setupMode = true; got.setup = usageAskIfDue("t"); setupMode = false;
voiceStep = true; got.voice = usageAskIfDue("t"); voiceStep = false;
showSheet(true, "sheet-settings"); got.overSheet = usageAskIfDue("t"); showSheet(false);
got.noneShown = shows === 1 && shown === null;
fresh();
// The boot timer, once nothing stands in the way.
timers[0].fn();
got.boot = { shown, shows };
got.second = usageAskIfDue("pairing");
got.stillOne = shows;
// The cross stores nothing.
$("btn-usage-close").click();
got.closed = { shown, consent: "pockettui_usage_consent" in ls, due: usageConsentDue() };
// Not due: nothing to ask.
fresh();
ls.pockettui_usage_consent = JSON.stringify({ consent: false, at: "x", v: USAGE_TEXT_VERSION });
got.notDue = usageAskIfDue("t");
console.log(JSON.stringify(got));
""")
    assert out["timer"] == [800]
    for k in ("off", "demo", "unpaired", "setup", "voice", "overSheet"):
        assert out[k] is False, k
    assert out["noneShown"] is True
    assert out["boot"] == {"shown": "sheet-usage", "shows": 1}
    assert out["second"] is False and out["stillOne"] == 1
    assert out["closed"] == {"shown": None, "consent": False, "due": True}
    assert out["notDue"] is False


def test_usage_question_answers(doc, tmp_path):
    out = _node_json(tmp_path, "answer.mjs", _usage_harness(doc) + ASK_JS + """
usageAskIfDue("t");
$("btn-usage-no").click();
const no = JSON.parse(ls.pockettui_usage_consent);
got.no = { shown, consent: no.consent, v: no.v, at: !isNaN(Date.parse(no.at)),
  id: "pockettui_usage_id" in ls, off: "pockettui_usage_off" in ls,
  due: usageConsentDue(), rows: rowSyncs };
fresh();
got.askedAgain = usageAskIfDue("t");
// A yes after an earlier no.
delete ls.pockettui_usage_consent;
fresh();
usageAskIfDue("t");
$("btn-usage-yes").click();
const yes = JSON.parse(ls.pockettui_usage_consent);
got.yes = { shown, consent: yes.consent, v: yes.v, uuid: UUID.test(ls.pockettui_usage_id),
  due: usageConsentDue(), rows: rowSyncs };
console.log(JSON.stringify(got));
""")
    assert out["no"] == {"shown": None, "consent": False, "v": TEXT_V, "at": True,
                         "id": False, "off": False, "due": False, "rows": 1}
    assert out["askedAgain"] is False
    assert out["yes"] == {"shown": None, "consent": True, "v": TEXT_V, "uuid": True,
                          "due": False, "rows": 2}


def test_usage_question_returns_when_the_wording_version_rises(doc, tmp_path):
    out = _node_json(tmp_path, "reask.mjs", _usage_harness(doc) + ASK_JS + """
// A yes to the old wording: the id it minted must not outlive a no to the new.
ls.pockettui_usage_consent = JSON.stringify({ consent: true, at: "x", v: USAGE_TEXT_VERSION - 1 });
ls.pockettui_usage_id = "0b8f5e1c-2d3a-4b5c-9d6e-7f8091a2b3c4";
got.due = usageConsentDue();
got.asked = usageAskIfDue("t");
$("btn-usage-no").click();
const rec = JSON.parse(ls.pockettui_usage_consent);
got.rec = { consent: rec.consent, v: rec.v };
got.idGone = !("pockettui_usage_id" in ls) && !("id" in usagePayload());
got.after = usageConsentDue();
console.log(JSON.stringify(got));
""")
    assert out == {"due": True, "asked": True, "rec": {"consent": False, "v": TEXT_V},
                   "idGone": True, "after": False}


# ---- the usage console (private/console/, not in the public repo) ------------

def test_console_is_built_beside_the_shell_but_not_into_the_runtime(tmp_path, doc, monkeypatch):
    build = tmp_path / "mobile_build"
    console = tmp_path / "console.html"
    console.write_text("<!doctype html><title>console</title>\n", encoding="utf-8")
    monkeypatch.setattr(build_mobile, "BUILD_DIR", build)
    monkeypatch.setattr(build_mobile, "CONSOLE_SRC", console)
    monkeypatch.setattr(sys, "argv", ["build_mobile.py", "--version", "0.9.999"])
    assert build_mobile.main() == 0
    assert (build / "console.html").read_bytes() == console.read_bytes()
    runtime = tmp_path / "runtime"
    # The runtime set is what install.sh and the tarball carry to a self-hosted
    # install; the console is the founder's page and stays out of it.
    build_mobile.emit_runtime(runtime, doc, "// sw")
    assert not any("console" in p.name for p in runtime.rglob("*"))


def test_a_public_clone_builds_without_the_console(tmp_path, monkeypatch):
    """private/ is not published, so a clone has no console page: the build goes
    on without it and drops a console.html an earlier build left behind."""
    build = tmp_path / "mobile_build"
    build.mkdir()
    (build / "console.html").write_text("stale", encoding="utf-8")
    monkeypatch.setattr(build_mobile, "BUILD_DIR", build)
    monkeypatch.setattr(build_mobile, "CONSOLE_SRC", tmp_path / "absent" / "index.html")
    monkeypatch.setattr(sys, "argv", ["build_mobile.py", "--version", "0.9.999"])
    assert build_mobile.main() == 0
    assert (build / "index.html").exists()
    assert not (build / "console.html").exists()


def test_console_row_shows_with_a_stored_url_or_the_test_gate(doc, tmp_path):
    """syncUsageRows (05) unhides the row exactly when the console's stored
    object carries a string url, or the test gate is active (then Open falls
    back to console.html beside the shell); Open is a synchronous anchor click
    and a stored url wins."""
    assert '\n$("btn-console").addEventListener("click", openUsageConsole);\n' in doc
    opener = (_js_chunk(doc, "function openUsageConsole(")
              + '\nbtn.on.click = openUsageConsole;\n')
    out = _node_json(tmp_path, "console-row.mjs", f"""
const els = {{}};
function $(id) {{
  if (!els[id]) els[id] = {{ id, hidden: true, checked: false, disabled: false, on: {{}},
    addEventListener(t, fn) {{ this.on[t] = fn; }} }};
  return els[id];
}}
const ls = {{}};
const localStorage = {{ getItem: (k) => (k in ls ? ls[k] : null) }};
const clicks = [];
const document = {{
  createElement: () => ({{ style: {{}}, click() {{ clicks.push({{ href: this.href, target: this.target, rel: this.rel }}); }}, remove() {{}} }}),
  body: {{ appendChild() {{}} }},
}};
const window = {{ open() {{ throw new Error("window.open used"); }} }};
const cfg = {{ usageOff: false, usageId: "" }};
let gate = false;
function testGateActive() {{ return gate; }}
const location = {{ href: "https://apps.example.net/ptui-test/index.html?x=1#y" }};
{_js_chunk(doc, "function syncUsageRows(")}
{_js_chunk(doc, "function usageConsoleUrl(")}
{_js_chunk(doc, "function syncConsoleRow(")}
const btn = $("btn-console");
{opener}
const got = {{}};
const cases = {{
  none: null,
  junk: "not json",
  nourl: JSON.stringify({{ key: "k" }}),
  numurl: JSON.stringify({{ key: "k", url: 5 }}),
  jsurl: JSON.stringify({{ key: "k", url: "javascript:alert(1)" }}),
  prod: JSON.stringify({{ key: "k", url: "https://pockettui.com/console/" }}),
  test: JSON.stringify({{ url: "https://test.example.net/pockettui/console.html" }}),
}};
for (const [name, v] of Object.entries(cases)) {{
  for (const k of Object.keys(ls)) delete ls[k];
  if (v !== null) ls.pockettui_console = v;
  $("console-row").hidden = name !== "none";
  syncUsageRows();
  got[name] = $("console-row").hidden;
}}
for (const g of [true, false]) {{
  for (const k of Object.keys(ls)) delete ls[k];
  gate = g;
  $("console-row").hidden = !g;
  syncUsageRows();
  got[g ? "gate_none" : "nogate_none"] = $("console-row").hidden;
}}
gate = true;
btn.on.click();
ls.pockettui_console = cases.prod;
btn.on.click();
gate = false;
btn.on.click();
got.clicks = clicks;
console.log(JSON.stringify(got));
""")
    prod = {"href": "https://pockettui.com/console/", "target": "_blank", "rel": "noopener"}
    gated = {"href": "https://apps.example.net/ptui-test/console.html",
             "target": "_blank", "rel": "noopener"}
    assert out.pop("clicks") == [gated, prod, prod]
    assert out == {"none": True, "junk": True, "nourl": True, "numurl": True,
                   "jsurl": True, "prod": False, "test": False,
                   "gate_none": False, "nogate_none": True}


def test_session_list_header_has_no_folder_key(doc):
    """The folder key leaves the session list on both layouts (the explorer
    is reached from inside a session); the rule sits outside every media
    query, and the usage key takes its place in the header."""
    css = (SRC / "styles.css").read_text(encoding="utf-8")
    rule = "\n#screen-list #btn-files { display: none; }\n"
    assert rule in css
    right = doc[doc.index('<div class="right">'):]
    right = right[:right.index("</div>\n  </div>")]
    assert right.index('id="btn-files"') < right.index('id="btn-usage"') < right.index('id="btn-reload"')


def test_usage_key_shows_and_wires_only_under_the_test_gate(doc, tmp_path):
    """syncUsageKey unhides the header key and wires it to openUsageConsole
    only when testGateActive(); the public build leaves it hidden with no
    listener. The key and the About row's Open share one opener."""
    assert '\nsyncUsageKey();\n' in doc
    out = _node_json(tmp_path, "usage-key.mjs", f"""
let els = {{}};
function $(id) {{
  if (!els[id]) els[id] = {{ id, hidden: true, on: {{}},
    addEventListener(t, fn) {{ this.on[t] = fn; }} }};
  return els[id];
}}
const localStorage = {{ getItem: () => null }};
const clicks = [];
const document = {{
  createElement: () => ({{ style: {{}}, click() {{ clicks.push(this.href); }}, remove() {{}} }}),
  body: {{ appendChild() {{}} }},
}};
const location = {{ href: "https://apps.example.net/ptui-test/index.html" }};
let gate = false;
function testGateActive() {{ return gate; }}
function syncConsoleRow() {{}}
{_js_chunk(doc, "function usageConsoleUrl(")}
{_js_chunk(doc, "function openUsageConsole(")}
{_js_chunk(doc, "function syncUsageKey(")}
const got = {{}};
for (const g of [false, true]) {{
  els = {{}};
  gate = g;
  syncUsageKey();
  const k = $("btn-usage");
  got[g ? "gate" : "public"] = {{ hidden: k.hidden, listeners: Object.keys(k.on),
                                  shared: k.on.click === openUsageConsole }};
  if (k.on.click) k.on.click();
}}
got.clicks = clicks;
console.log(JSON.stringify(got));
""")
    assert out == {"public": {"hidden": True, "listeners": [], "shared": False},
                   "gate": {"hidden": False, "listeners": ["click"], "shared": True},
                   "clicks": ["https://apps.example.net/ptui-test/console.html"]}


# ---- the test deployment's password gate ------------------------------------

def _build_with(tmp_path, monkeypatch, *args):
    build = tmp_path / "mobile_build"
    monkeypatch.setattr(build_mobile, "BUILD_DIR", build)
    monkeypatch.setattr(sys, "argv", ["build_mobile.py", *args])
    assert build_mobile.main() == 0
    return (build / "index.html").read_text(encoding="utf-8")


def test_a_build_without_a_gate_carries_an_empty_one(tmp_path, monkeypatch):
    """The public build: the placeholder becomes "" and never survives as-is."""
    html = _build_with(tmp_path, monkeypatch, "--version", "0.9.999")
    assert html.count('const TEST_GATE = "";') == 1
    assert "__TEST_GATE__" not in html


def test_a_gated_build_embeds_the_hash(tmp_path, monkeypatch):
    gate = "ab" * 32
    html = _build_with(tmp_path, monkeypatch, "--test-gate", gate)
    assert html.count(f'const TEST_GATE = "{gate}";') == 1
    assert 'const TEST_GATE = "";' not in html


def test_the_self_hosted_shell_substitutes_an_empty_gate():
    src = (REPO / "app.py").read_text(encoding="utf-8")
    assert 'html = html.replace("__TEST_GATE__", "")' in src


def test_the_gate_panel_is_hidden_markup(doc):
    assert doc.count('<div id="test-gate" hidden>') == 1
    panel = doc[doc.index('<div id="test-gate" hidden>'):]
    panel = panel[:panel.index("</form>")]
    assert '<label for="test-gate-input">Test build password</label>' in panel
    assert '<input type="password" id="test-gate-input"' in panel
    assert '<p id="test-gate-err" hidden></p>' in panel
    assert '<button type="submit" id="btn-test-gate">Continue</button>' in panel


def test_boot_waits_for_the_gate(doc):
    """Nothing boots before the gate: the demo, the pairing link, the first run
    and the list all live inside bootApp, and the gate decides when it runs."""
    boot = _js_chunk(doc, "function bootApp(")
    for part in ('openDemo();', 'location.hash.indexOf("#pair=") === 0',
                 'openSettings(true);', 'loadSessions().then('):
        assert part in boot
    assert "\nif (testGateLocked()) openTestGate(bootApp);\nelse bootApp();\n" in doc
    assert "  if (testGateLocked()) return false;" in _js_chunk(doc, "function usageAskIfDue(")


def _gate_code(doc):
    return "\n".join(_js_chunk(doc, h) for h in (
        "function testGateActive(", "async function testGateCheck("))


@pytest.mark.parametrize("value,active", [
    ("", False), ("__TEST_GATE__", False), ("ab" * 32, True),
    ("a" * 63, False), ("AB" * 32, False)])
def test_the_gate_is_active_only_for_a_hash(doc, tmp_path, value, active):
    out = _node_json(tmp_path, "active.mjs", f"""
const TEST_GATE = {json.dumps(value)};
{_gate_code(doc)}
console.log(JSON.stringify(testGateActive()));
""")
    assert out is active


def test_the_gate_checks_the_salted_sha256(doc, tmp_path):
    import hashlib
    gate = hashlib.sha256(b"pockettui-test-gate|right horse").hexdigest()
    out = _node_json(tmp_path, "check.mjs", f"""
const TEST_GATE = {json.dumps(gate)};
{_gate_code(doc)}
console.log(JSON.stringify([await testGateCheck("right horse"),
                            await testGateCheck("wrong horse"),
                            await testGateCheck("")]));
""")
    assert out == [True, False, False]


def test_a_profile_check_sends_each_code_only_to_its_own_address(doc, tmp_path):
    """The chooser's status line, run rather than read: each computer is asked
    with its own address and its own code (never cfg's, which is the active
    one's), redirects are not followed with the code on them, and the answer is
    sorted into reachable, code rejected, unreachable, blocked by the browser
    (https page, http address, except in the desktop app) and the timeout."""
    src = "\n".join(_js_chunk(doc, name) for name in (
        "function loopbackBackend", "function mixedContentBlocked", "function netOffline",
        "const PROFILE_CHECK_MS", "function profileApiURL",
        "function profileMixedContent", "async function checkProfile"))
    out = _node_json(tmp_path, "check.mjs", f"""
globalThis.location = {{ protocol: "https:" }};
globalThis.window = {{}};
Object.defineProperty(globalThis, "navigator", {{ value: {{ onLine: true }}, configurable: true }});
const DEFAULT_BACKEND = "";
const BASE = "/app/";
const cfg = {{ backend: "https://active.example.net", token: "ACTIVE" }};
const calls = [];
const answers = {{
  "https://ok.example.net/api/version": {{ ok: true, status: 200 }},
  "https://auth.example.net/api/version": {{ ok: false, status: 401,
    json: async () => ({{ hint: "wrong code" }}) }},
  "https://dead.example.net/api/version": {{ ok: false, status: 502 }},
}};
globalThis.fetch = (url, opts) => {{
  calls.push([url, opts.headers["X-PocketTUI-Token"], opts.redirect]);
  if (url.startsWith("https://slow.")) {{
    return new Promise((_, rej) => opts.signal.addEventListener("abort",
      () => rej(new Error("aborted"))));
  }}
  if (answers[url]) return Promise.resolve(answers[url]);
  return Promise.reject(new TypeError("Failed to fetch"));
}};
{src}
const got = {{}};
got.ok = (await checkProfile({{ backend: "https://ok.example.net/", token: "T-OK" }})).kind;
const a = await checkProfile({{ backend: "https://auth.example.net", token: "T-AUTH" }});
got.auth = [a.kind, a.hint];
got.dead = (await checkProfile({{ backend: "https://dead.example.net", token: "T-DEAD" }})).kind;
got.down = (await checkProfile({{ backend: "https://gone.example.net", token: "T-GONE" }})).kind;
got.mixed = (await checkProfile({{ backend: "http://lan.example.net:5560", token: "T-LAN" }})).kind;
window.pockettuiDesktop = {{ version: "0.2.0" }};
got.desktop = (await checkProfile({{ backend: "http://lan.example.net:5560", token: "T-LAN" }})).kind;
delete window.pockettuiDesktop;
got.slow = (await checkProfile({{ backend: "https://slow.example.net", token: "T-SLOW" }}, 50)).kind;
got.calls = calls;
console.log(JSON.stringify(got));
""")
    assert out["ok"] == "ok"
    assert out["auth"] == ["auth", "wrong code"]
    assert out["dead"] == "proxy_dead"
    assert out["down"] == "unreachable"
    assert out["mixed"] == "mixed_content"
    assert out["desktop"] == "unreachable"
    assert out["slow"] == "unreachable"
    for url, token, redirect in out["calls"]:
        host = url.split("/")[2].split(".")[0].split(":")[0]
        assert token == "T-" + host.upper(), (url, token)
        assert redirect == "manual"
    assert not any(t == "ACTIVE" for _, t, _ in out["calls"])


def test_the_desktop_app_notifies_from_the_session_list(doc, tmp_path):
    """The desktop app has no Web Push, so while its window is out of sight it
    polls the list and raises a notification for an opted-in session that has
    just started waiting or finished its turn: never on the first poll (the
    baseline), never while the window is in front, never for a bell that is
    off, and never across a switch to another computer. A click focuses the
    window and opens the session."""
    src = "\n".join(_js_chunk(doc, name) for name in (
        "const DESKTOP_NOTIFY_BODY", "async function desktopNotifyTick"))
    out = _node_json(tmp_path, "desk.mjs", f"""
const shown = [], calls = [];
let front = false, profileGen = 1, list = [], last = null;
globalThis.document = {{ get hidden() {{ return !front; }}, hasFocus: () => front }};
globalThis.window = {{ pockettuiDesktop: {{ focus: () => calls.push("focus") }} }};
globalThis.Notification = class {{
  constructor(title, o) {{ shown.push([title, o.body, o.tag, o.silent]); last = this; }}
  static permission = "granted";
}};
globalThis.fetch = async () => ({{ ok: true, json: async () => ({{ sessions: list }}) }});
const demoMode = false, needsSetup = () => false;
const apiURL = (p) => p, authHeaders = () => ({{}});
const openSessionByName = (n) => calls.push("open " + n);
let desktopStates = null;
{src}
const row = (name, state, notify = "on", alias = "") => ({{ name, state, notify, alias }});
list = [row("a", "active"), row("b", "active", "off"), row("c", "active", "quiet", "Cee")];
await desktopNotifyTick();
const afterBaseline = shown.length;
list = [row("a", "waiting"), row("b", "waiting", "off"), row("c", "ready", "quiet", "Cee")];
await desktopNotifyTick();
const second = shown.length;
await desktopNotifyTick();
const repeat = shown.length;
last.onclick();
list = [row("a", "active")];
await desktopNotifyTick();
profileGen = 2;
list = [row("a", "waiting")];
await desktopNotifyTick();
const switched = shown.length;
front = true;
await desktopNotifyTick();
const cleared = desktopStates;
console.log(JSON.stringify({{ afterBaseline, second, repeat, switched, cleared, shown, calls }}));
""")
    assert out["afterBaseline"] == 0
    assert out["shown"][:2] == [["a", "Needs input", "ptui-a", False],
                                ["Cee", "Done", "ptui-c", True]]
    assert out["second"] == 2 and out["repeat"] == 2
    assert out["switched"] == 2
    assert out["cleared"] is None
    assert out["calls"] == ["focus", "open c"]


def test_the_desktop_browser_is_only_there_inside_the_desktop_app(doc, tmp_path):
    """46-desktop-browser.js: outside the desktop app (a phone, a plain
    browser, or a desktop app older than 0.3.0 whose preload has no `browser`)
    there is no webview adapter and the pane keeps its frames. 42-browser.js
    asks desktopBrowserOn() while it loads, so that has to be a hoisted function
    that reads nothing a later fragment declares."""
    frag = (SRC / "js" / "46-desktop-browser.js").read_text(encoding="utf-8")
    at = build_mobile.JS_FRAGMENTS.index
    assert at("42-browser.js") < at("46-desktop-browser.js") < at("27-boot.js")
    assert "function desktopBrowserOn() {\n  return !!(window.pockettuiDesktop && window.pockettuiDesktop.browser);\n}" in frag
    # The fragment's own bindings are in their dead zone while earlier ones load.
    assert not re.search(r"\bdesktop(Browser|Views)\b", doc[:doc.index(frag)])
    out = _node_json(tmp_path, "desk-web.mjs", f"""
const results = {{}};
for (const [name, w] of [["plain", {{}}], ["old", {{ pockettuiDesktop: {{ focus() {{}} }} }}],
                         ["app", {{ pockettuiDesktop: {{ browser: {{
                           onOpenTab(cb) {{ results.hooked = typeof cb; }} }} }} }}]]) {{
  globalThis.window = w;
  const r = new Function({json.dumps(frag)} + "; return [desktopBrowser === null, desktopBrowserOn()];")();
  results[name] = r;
}}
console.log(JSON.stringify(results));
""")
    assert out["plain"] == [True, False]
    assert out["old"] == [True, False]
    assert out["app"] == [False, True]
    assert out["hooked"] == "function"


def test_change_badge_colours_are_shared_by_the_diff_pane_and_the_explorer(doc):
    """One colour per kind wherever a change is badged, so a modified file
    reads the same in the diff pane, the listing and the workspace tree."""
    for kind, ink in (("new", "--diff-add-ink"), ("mod", "--warn"),
                      ("del", "--diff-del-ink"), ("ren", "--diff-blue")):
        assert (f":is(.diff-file .badge, .git-badge, .ws-badge).{kind} "
                f"{{ color: var({ink}); }}") in doc
    assert ".diff-file .badge.new {" not in doc


def test_the_workspace_loads_before_boot():
    """47-workspace.js declares top-level consts, which must be initialised
    before boot runs anything that can reach them: a binding read in its
    temporal dead zone throws and nothing after it boots. Boot stays the
    program's last word."""
    frags = list(build_mobile.JS_FRAGMENTS)
    at = frags.index("47-workspace.js")
    assert at < frags.index("27-boot.js")
    assert frags[-1] == "27-boot.js"


def _ws_badges(doc):
    return "\n".join(_js_chunk(doc, h) for h in (
        "function diffBadge(", "const WS_RANK", "function wsAggregate(",
        "function wsMarkFor("))


def test_workspace_badges_mark_files_and_the_folders_above_them(doc, tmp_path):
    """Each file takes the diff pane's letter (unstaged first, a staged-only
    change its staged letter); every folder up to the repository's root takes
    the strongest kind beneath it, mod > del > ren > new; a "dir/" row marks
    that folder new as a whole, and the files inside it, which status does not
    list, are new too. diffBadge is the diff pane's, and it has to sit outside
    that pane's factory for the workspace to reach it at all."""
    assert doc.index("\nfunction diffBadge(") < doc.index("\nfunction makeDiffPane(")
    out = _node_json(tmp_path, "badges.mjs", _ws_badges(doc) + """
const files = [
  { path: "src/app.py", status: " M", staged: false, unstaged: true },
  { path: "src/new.py", status: "A ", staged: true, unstaged: false },
  { path: "docs/old.md", status: " D", staged: false, unstaged: true },
  { path: "docs/moved.md", status: "R ", staged: true, unstaged: false },
  { path: "notes.txt", status: "??", staged: false, unstaged: true },
  { path: "assets/", status: "??", staged: false, unstaged: true },
  { path: "lib/deep/a.js", status: "UU", staged: true, unstaged: true },
];
const m = wsAggregate(files, "/h/repo/");
const pick = (p) => { const x = m.get(p); return x ? [x.text, x.kind, x.dir, x.whole] : null; };
const mark = (p, d) => { const x = wsMarkFor(m, p, d); return x ? [x.text, x.kind] : null; };
console.log(JSON.stringify({
  app: pick("/h/repo/src/app.py"), add: pick("/h/repo/src/new.py"),
  src: pick("/h/repo/src"), docs: pick("/h/repo/docs"), root: pick("/h/repo"),
  assets: pick("/h/repo/assets"), notes: pick("/h/repo/notes.txt"),
  deep: pick("/h/repo/lib/deep/a.js"), lib: pick("/h/repo/lib"),
  above: pick("/h"), inside: mark("/h/repo/assets/logo.png", false),
  insideDir: mark("/h/repo/assets/icons", true), clean: mark("/h/repo/README.md", false),
}));
""")
    assert out["app"] == ["M", "mod", False, False]
    assert out["add"] == ["A", "new", False, False]
    assert out["src"] == ["", "mod", True, False]
    assert out["docs"] == ["", "del", True, False]
    assert out["root"][1] == "mod" and out["above"] is None
    assert out["assets"] == ["", "new", True, True]
    assert out["notes"] == ["U", "new", False, False]
    # A conflict has no kind in the diff pane and reads as an edit here.
    assert out["deep"] == ["U", "mod", False, False] and out["lib"][1] == "mod"
    assert out["inside"] == ["U", "new"] and out["insideDir"] == ["", "new"]
    assert out["clean"] is None


def test_the_workspace_badge_poll_keeps_one_timer_and_the_diff_panes_pace(doc, tmp_path):
    """The badges' poll on a fake clock: one timer at a time, the next question
    clamp(4 x elapsed_ms, 2 s, 60 s) after an answer, kicks made while a
    question is out folded into one more question, a kick made while an answer
    is painted asking nothing, and a 401 (false) stopping it until the next
    kick. A journal of /api/git/status every 1.2 s read as a runaway poll; it
    was each question's CORS preflight logged beside it, at the 2 s floor."""
    js = "\n".join(_js_chunk(doc, h) for h in (
        "const DIFF_POLL_MS", "const DIFF_POLL_FACTOR", "const DIFF_POLL_MAX_MS",
        "function wsPoller("))
    out = _node_json(tmp_path, "poll.mjs", "const dbg = () => {};\n" + js + """
let now = 0, nextId = 1;
const timers = new Map();
const clock = {
  set: (f, ms) => { const id = nextId++; timers.set(id, { at: now + ms, f }); return id; },
  clear: (id) => { timers.delete(id); },
};
const flush = async () => { for (let i = 0; i < 20; i++) await Promise.resolve(); };
async function advance(ms) {
  const end = now + ms;
  for (;;) {
    let due = null;
    for (const [id, t] of timers) if (t.at <= end && (!due || t.at < due[1].at)) due = [id, t];
    if (!due) break;
    timers.delete(due[0]);
    now = due[1].at;
    due[1].f();
    await flush();
  }
  now = end;
}
function rig(opts) {
  const r = { asks: [], maxTimers: 0, pending: null, elapsed: opts.elapsed || 5, answer: opts.answer };
  r.p = wsPoller(() => true, () => {
    r.asks.push(now);
    if (opts.hold) return new Promise((res) => { r.pending = res; });
    return Promise.resolve(r.answer === undefined ? { ms: r.elapsed, data: {} } : r.answer);
  }, () => { if (opts.kickOnPaint) r.p.kick(); }, clock);
  return r;
}
const res = {};
const track = async (r, ms) => {
  for (let t = 0; t < ms; t += 500) { await advance(500); r.maxTimers = Math.max(r.maxTimers, timers.size); }
};

// The floor: an answer in 5 ms is asked again every 2 s.
let r = rig({ elapsed: 5 });
r.p.kick(); await flush();
await track(r, 10000);
res.floor = { asks: r.asks, maxTimers: r.maxTimers, every: r.p.every };
r.p.stop(); timers.clear(); now = 0;

// Four times the answer's time, and the one-minute ceiling.
r = rig({ elapsed: 1000 });
r.p.kick(); await flush();
await advance(12000);
res.slow = { asks: r.asks, every: r.p.every };
r.p.stop(); timers.clear(); now = 0;
r = rig({ elapsed: 100000 });
r.p.kick(); await flush();
res.ceiling = r.p.every;
r.p.stop(); timers.clear(); now = 0;

// Kicks while a question is out: one more question, then the timer again.
r = rig({ hold: true });
r.p.kick(); await flush();
r.p.kick(); r.p.kick(); r.p.kick();
res.heldAsks = r.asks.length;
r.pending({ ms: 5, data: {} }); await flush();
res.afterFold = r.asks.length;
r.pending({ ms: 5, data: {} }); await flush();
res.afterSecond = r.asks.length;
res.timersAfterFold = timers.size;
r.p.stop(); timers.clear(); now = 0;

// A kick from the answer's own painting asks nothing.
r = rig({ kickOnPaint: true });
r.p.kick(); await flush();
res.paintKickAsks = r.asks.length;
await track(r, 4000);
res.paintKick = { asks: r.asks, maxTimers: r.maxTimers };
r.p.stop(); timers.clear(); now = 0;

// A kick between timers asks at once and takes the timer's place.
r = rig({});
r.p.kick(); await flush();
await advance(1000);
r.p.kick(); await flush();
res.kickNow = { asks: r.asks.slice(), timers: timers.size };
await advance(2000);
res.kickNext = r.asks.slice();
r.p.stop(); timers.clear(); now = 0;

// 401: nothing more until a kick.
r = rig({ answer: false });
r.p.kick(); await flush();
await advance(10000);
res.unauth = { asks: r.asks.length, timers: timers.size };
console.log(JSON.stringify(res));
""")
    assert out["floor"] == {"asks": [0, 2000, 4000, 6000, 8000, 10000], "maxTimers": 1, "every": 2000}
    assert out["slow"] == {"asks": [0, 4000, 8000, 12000], "every": 4000}
    assert out["ceiling"] == 60000
    assert out["heldAsks"] == 1 and out["afterFold"] == 2 and out["afterSecond"] == 2
    assert out["timersAfterFold"] == 1
    assert out["paintKickAsks"] == 1
    assert out["paintKick"] == {"asks": [0, 2000, 4000], "maxTimers": 1}
    assert out["kickNow"] == {"asks": [0, 1000], "timers": 1}
    assert out["kickNext"] == [0, 1000, 3000]
    assert out["unauth"] == {"asks": 1, "timers": 0}


def test_the_workspace_tree_never_roots_at_an_empty_path(doc):
    """Founder, 2026-10-25: tree folders under home did not open, and the
    journal showed /api/fs/list?path=/Downloads. The pane expanded before its
    first listing landed (expand remembered), so the tree was revealed at
    filesPath "": the root listed home under a path of "", every child became
    "/" + name, and every folder counted as inside "", so the listing could
    never re-root it. reveal now waits for a folder. A folder's name no longer
    lists the folder itself: the listing it navigates to fills and opens the
    node, so a click reads the folder once."""
    body = _js_chunk(doc, "function makeWorkspace(")
    assert "  async function reveal(path) {\n    if (!path) return;\n" in body
    click = body[body.index('treeBody.addEventListener("click"'):]
    click = click[:click.index("\n  });\n")]
    assert "expand(node);\n      }\n      ctx.navigate(node.path);" not in click
    assert ("} else if (keepShut === node.path) keepShut = null;\n"
            "      treeNav = node.path;\n      ctx.navigate(node.path);") in click


def test_the_workspace_tree_roots_at_the_address_bars_folder(doc):
    """Founder, 2026-11-06: the expanded explorer's root should be the folder in
    the address bar. Every move of the listing from outside the tree (crumb,
    path field, back, remembered folder, tapped path, terminal cwd) roots the
    tree there; a folder opened from the tree marks its own navigation
    (treeNav) and keeps the root, and a reload of the same folder is no move."""
    body = _js_chunk(doc, "function makeWorkspace(")
    moved = body[body.index("  function movedFromOutside(path) {"):]
    moved = moved[:moved.index("\n  }\n")]
    assert "if (!path || path === listedAt) return false;" in moved
    assert "const fromTree = treeNav === path;" in moved
    listing = body[body.index("  function onListing(data) {"):]
    assert ("    if (!on) return;\n"
            "    if (movedFromOutside(data.path)) rootAt(data.path);\n") in listing
    on = body[body.index("  function setOn(v) {"):]
    assert "if (movedFromOutside(ctx.path())) rootAt(ctx.path());\n      reveal(ctx.path());" in on


def test_the_workspace_tree_lists_folders_first_in_the_backends_order(doc, tmp_path):
    """The tree ignores the listing's sort: folders first, then everything else,
    each in the order the backend answered with."""
    chunk = _js_chunk(doc, "function wsTreeOrder(")
    out = _node_json(tmp_path, "order.mjs", chunk + """
const order = wsTreeOrder([
  { name: ".env", type: "file" }, { name: "b", type: "dir" }, { name: "a.py", type: "file" },
  { name: "a", type: "dir" }, { name: "dead", type: "link" },
]).map((e) => e.name);
console.log(JSON.stringify(order));
""")
    assert out == ["b", "a", ".env", "a.py", "dead"]


def test_a_dragged_workspace_tab_lands_by_band_slot_or_body_half(doc, tmp_path):
    """Over a tab band the slot is before the first chip whose middle is right
    of the pointer. Over a body, the right third of its column adds a column
    while there is one, the lower half of its column adds a group under it
    while that column holds one group, and anything else moves the tab into
    that group; in a full 2x2 every body drop moves. Outside, nothing."""
    chunk = _js_chunk(doc, "function wsDropTarget(")
    out = _node_json(tmp_path, "drop.mjs", chunk + """
const R = (left, top, right, bottom) => ({ left, top, right, bottom });
const L = R(0, 0, 396, 600), Rt = R(403, 0, 800, 600), W = R(0, 0, 800, 600);
const one = { cols: 1, groups: [
  { row: R(0, 0, 800, 28), body: R(0, 28, 800, 600), col: W, stack: 1, mids: [40, 120, 200] }] };
// One column of two groups.
const two = { cols: 1, groups: [
  { row: R(0, 0, 800, 28), body: R(0, 28, 800, 296), col: W, stack: 2, mids: [40, 120] },
  { row: R(0, 303, 800, 331), body: R(0, 331, 800, 600), col: W, stack: 2, mids: [50] }] };
// Two columns of one group each.
const side = { cols: 2, groups: [
  { row: R(0, 0, 396, 28), body: R(0, 28, 396, 600), col: L, stack: 1, mids: [40, 120] },
  { row: R(403, 0, 800, 28), body: R(403, 28, 800, 600), col: Rt, stack: 1, mids: [450] }] };
// The full 2x2.
const full = { cols: 2, groups: [
  { row: R(0, 0, 396, 28), body: R(0, 28, 396, 296), col: L, stack: 2, mids: [40] },
  { row: R(0, 303, 396, 331), body: R(0, 331, 396, 600), col: L, stack: 2, mids: [40] },
  { row: R(403, 0, 800, 28), body: R(403, 28, 800, 296), col: Rt, stack: 2, mids: [450] },
  { row: R(403, 303, 800, 331), body: R(403, 331, 800, 600), col: Rt, stack: 2, mids: [450] }] };
const at = (x, y, geo) => wsDropTarget({ x, y }, geo);
console.log(JSON.stringify({
  first: at(10, 10, one), between: at(100, 10, one), onMid: at(120, 10, one),
  end: at(700, 10, one), upper: at(400, 200, one), lower: at(400, 450, one),
  halfLine: at(400, 300, one), topBody: at(400, 200, two), lowBody: at(400, 450, two),
  lowBand: at(60, 310, two), seam: at(400, 299, two), outside: at(900, 10, one),
  rightTop: at(700, 100, one), rightLow: at(700, 500, one), thirdLine: at(534, 100, one),
  leftOfThird: at(532, 100, one),
  twoRightTop: at(700, 100, two), twoRightLow: at(700, 500, two),
  sideLeftLow: at(200, 500, side), sideRightLow: at(700, 500, side),
  sideLeftRight: at(380, 100, side), sideRightRight: at(790, 100, side),
  sideLeftUp: at(200, 100, side), sideBand: at(500, 10, side), sideSeam: at(398, 100, side),
  full: [[200, 100], [380, 280], [200, 500], [380, 590], [500, 100], [790, 290],
         [500, 500], [790, 590]].map(([x, y]) => at(x, y, full)),
  fullBand: at(500, 310, full),
}));
""")
    assert out["first"] == {"kind": "insert", "group": 0, "index": 0}
    assert out["between"] == {"kind": "insert", "group": 0, "index": 1}
    # A chip's middle itself is still before it: the slot moves once past it.
    assert out["onMid"] == {"kind": "insert", "group": 0, "index": 1}
    assert out["end"] == {"kind": "insert", "group": 0, "index": 3}
    # A lone group: both bands, as before.
    assert out["upper"] == {"kind": "append", "group": 0}
    assert out["lower"] == {"kind": "split", "dir": "down", "group": 0}
    assert out["halfLine"] == {"kind": "split", "dir": "down", "group": 0}
    # The right third is beside, top to bottom, the lower right corner too.
    assert out["rightTop"] == out["rightLow"] == {"kind": "split", "dir": "side", "group": 0}
    assert out["thirdLine"] == {"kind": "split", "dir": "side", "group": 0}
    assert out["leftOfThird"] == {"kind": "append", "group": 0}
    # One column of two: the right band of either group adds a column, the
    # lower halves move.
    assert out["twoRightTop"] == {"kind": "split", "dir": "side", "group": 0}
    assert out["twoRightLow"] == {"kind": "split", "dir": "side", "group": 1}
    assert out["topBody"] == {"kind": "append", "group": 0}
    assert out["lowBody"] == {"kind": "append", "group": 1}
    assert out["lowBand"] == {"kind": "insert", "group": 1, "index": 1}
    # Two columns of one: the lower half adds a row in that column, the right
    # bands move.
    assert out["sideLeftLow"] == {"kind": "split", "dir": "down", "group": 0}
    assert out["sideRightLow"] == {"kind": "split", "dir": "down", "group": 1}
    assert out["sideLeftRight"] == {"kind": "append", "group": 0}
    assert out["sideRightRight"] == {"kind": "append", "group": 1}
    assert out["sideLeftUp"] == {"kind": "append", "group": 0}
    assert out["sideBand"] == {"kind": "insert", "group": 1, "index": 1}
    assert out["sideSeam"] is None
    # The full 2x2: every body drop moves into the group under the pointer.
    assert out["full"] == [{"kind": "append", "group": g} for g in (0, 0, 1, 1, 2, 2, 3, 3)]
    assert out["fullBand"] == {"kind": "insert", "group": 3, "index": 1}
    assert out["seam"] is None and out["outside"] is None


def test_a_workspace_tab_kind_class_is_styled_only_through_ws_pane(doc):
    """A tab's pane carries "ws-" + its kind (addTab), so no rule may style a
    bare .ws-media, .ws-editor and so on: the media box once shared the media
    pane's class, and its display:flex drew every picture tab at once, stacked
    under the one in front."""
    css = (REPO / "src" / "mobile" / "styles.css").read_text(encoding="utf-8")
    assert 'tab.body = el("div", { class: "ws-pane ws-" + tab.kind });' in doc
    assert not re.search(r"\.ws-(editor|reader|mesh|pdf|media|html|gitdiff)(?![\w-])",
                         css.replace(".ws-pane.ws-gitdiff", ""))
    assert 'el("div", { class: "ws-media-box" }, media)' in doc


def test_moving_a_workspace_tab_says_what_emptied(doc, tmp_path):
    """wsMoveTab reorders within a group (slots counted with the tab still in
    place), moves between groups, and names the group a move left empty so
    that group can be taken away. There is no folder tab to keep first."""
    chunk = _js_chunk(doc, "function wsMoveTab(")
    out = _node_json(tmp_path, "move.mjs", chunk + """
const g0 = { tabs: [] }, g1 = { tabs: [] };
const mk = (g, name) => { const t = { name, group: g }; g.tabs.push(t); return t; };
const a = mk(g0, "a"), b = mk(g0, "b"), c = mk(g0, "c");
const names = (g) => g.tabs.map((t) => t.name).join(",");
const log = {};
log.right = wsMoveTab(a, g0, 2); log.rightOrder = names(g0);
log.front = wsMoveTab(c, g0, 0); log.frontOrder = names(g0);
log.down = wsMoveTab(b, g1, null); log.downOrder = [names(g0), names(g1)];
log.bGroup = b.group === g1;
const back = wsMoveTab(b, g0, 1);
log.back = { index: back.index, emptied: back.emptied === g1 };
log.backOrder = [names(g0), names(g1)];
const solo = { tabs: [] }, other = { tabs: [] };
const s1 = mk(solo, "s1");
const up = wsMoveTab(s1, other, null);
log.firstEmptied = up.emptied === solo;
console.log(JSON.stringify(log));
""")
    # Slot 2 is before c with a still counted: a lands between b and c.
    assert out["right"] == {"index": 1, "emptied": None}
    assert out["rightOrder"] == "b,a,c"
    assert out["front"] == {"index": 0, "emptied": None}
    assert out["frontOrder"] == "c,b,a"
    assert out["down"] == {"index": 0, "emptied": None}
    assert out["downOrder"] == ["c,a", "b"] and out["bGroup"]
    assert out["back"] == {"index": 1, "emptied": True}
    assert out["backOrder"] == ["c,b,a", ""]
    # The first group can empty too now; the caller takes it away.
    assert out["firstEmptied"]


def test_a_tree_file_dropped_on_the_workspace_opens_or_moves_its_tab(doc, tmp_path):
    """One drag controller carries a tab or a tree file. wsDropPlan opens a file
    with no tab at the target (a band slot, a group's body, a split), moves the
    tab of a file already open as a tab drag would, brings that tab forward
    when its file is dropped on its own group, keeps a tab dropped on its own
    body where it is, and opens into a group with no tabs rather than
    splitting it. The tree's file rows start that drag; its folders do not."""
    chunk = _js_chunk(doc, "function wsDropPlan(")
    out = _node_json(tmp_path, "plan.mjs", chunk + """
const g0 = { tabs: [] }, g1 = { tabs: [] }, lone = { tabs: [] };
const a = { path: "/w/a.py", group: g0 }; g0.tabs.push(a);
const b = { path: "/w/b.py", group: g1 }; g1.tabs.push(b);
const groups = [g0, g1];
const P = { kind: "path", path: "/w/new.py" };
const brief = (p) => p && { op: p.op, path: p.path, group: groups.indexOf(p.group),
                            split: p.split, index: p.index, tab: p.tab ? p.tab.path : null };
console.log(JSON.stringify({
  slot: brief(wsDropPlan(P, { kind: "insert", group: 1, index: 0 }, groups, null)),
  body: brief(wsDropPlan(P, { kind: "append", group: 0 }, groups, null)),
  band: brief(wsDropPlan(P, { kind: "split", dir: "down", group: 0 }, groups, null)),
  openMoves: brief(wsDropPlan({ kind: "path", path: a.path },
                              { kind: "insert", group: 1, index: 1 }, groups, a)),
  openSplits: brief(wsDropPlan({ kind: "path", path: a.path },
                               { kind: "split", dir: "side", group: 0 }, groups, a)),
  ownBody: brief(wsDropPlan({ kind: "path", path: a.path },
                            { kind: "append", group: 0 }, groups, a)),
  tabOwnBody: wsDropPlan({ kind: "tab", tab: a }, { kind: "append", group: 0 }, groups, null),
  tabOther: brief(wsDropPlan({ kind: "tab", tab: a }, { kind: "append", group: 1 }, groups, null)),
  nowhere: wsDropPlan(P, null, groups, null),
  emptySplit: wsDropPlan(P, { kind: "split", dir: "side", group: 0 }, [lone], null).split,
}));
""")
    assert out["slot"] == {"op": "open", "path": "/w/new.py", "group": 1,
                           "split": None, "index": 0, "tab": None}
    assert out["body"] == {"op": "open", "path": "/w/new.py", "group": 0,
                           "split": None, "index": None, "tab": None}
    assert out["band"] == {"op": "open", "path": "/w/new.py", "group": 0,
                           "split": "down", "index": None, "tab": None}
    assert out["openMoves"] == {"op": "move", "path": "/w/a.py", "group": 1,
                                "split": None, "index": 1, "tab": "/w/a.py"}
    assert out["openSplits"]["op"] == "move" and out["openSplits"]["split"] == "side"
    assert out["ownBody"]["op"] == "focus"
    assert out["tabOwnBody"] is None
    assert out["tabOther"]["op"] == "move" and out["tabOther"]["group"] == 1
    assert out["nowhere"] is None
    assert out["emptySplit"] is None
    assert 'closest(".ws-node.file")' in doc
    assert 'startDrag(e, { kind: "path", path: node.path }, row)' in doc
    assert 'startDrag(e, { kind: "tab", tab }, chip)' in doc


def test_workspace_groups_collapse_one_at_a_time(doc, tmp_path):
    """wsDropGroup takes an emptied group out of the grid: its column keeps the
    other group, a column left with none goes, a group holding tabs is never
    taken, and the only group stays, empty."""
    chunk = _js_chunk(doc, "function wsDropGroup(")
    out = _node_json(tmp_path, "collapse.mjs", chunk + """
const cols = [{ groups: [] }, { groups: [] }];
const mk = (c, name, tabs) => { const g = { name, tabs, col: c }; c.groups.push(g); return g; };
const a = mk(cols[0], "a", [1]), b = mk(cols[0], "b", [1]);
const c = mk(cols[1], "c", [1]), d = mk(cols[1], "d", [1]);
const shape = () => cols.map((x) => x.groups.map((g) => g.name).join("")).join("|");
const log = [];
log.push([wsDropGroup(cols, a), shape()]);       // still has a tab
a.tabs = []; log.push([wsDropGroup(cols, a), shape()]);
b.tabs = []; log.push([wsDropGroup(cols, b), shape()]);
c.tabs = []; log.push([wsDropGroup(cols, c), shape()]);
d.tabs = []; log.push([wsDropGroup(cols, d), shape()]);
console.log(JSON.stringify(log));
""")
    assert out == [[None, "ab|cd"], ["group", "b|cd"], ["col", "cd"],
                   ["group", "d"], [None, "d"]]


def test_the_workspace_split_is_remembered_and_tree_folders_take_row_drops(doc):
    """The columns' share is cfg.wsSplit and each column's own height share
    cfg.wsSplitL / wsSplitR (half by default), written only by the markup's
    own pane as the tree's width is; a tree folder is wired as a move target
    through the pane's own wireMoveTarget; a group goes when a close or a
    move leaves it empty."""
    assert 'localStorage.getItem("pockettui_ws_split")' in doc
    assert 'set wsSplit(v) { localStorage.setItem("pockettui_ws_split", String(v)); },' in doc
    assert 'set wsSplitL(v) { localStorage.setItem("pockettui_ws_split_l", String(v)); },' in doc
    assert 'set wsSplitR(v) { localStorage.setItem("pockettui_ws_split_r", String(v)); },' in doc
    make = _js_chunk(doc, "function makeWorkspace(")
    assert 'if (ctx.id === "files") keep();' in make
    assert "seamDrag(colSeam, true, groupsEl, applySplit, () => { cfg.wsSplit = splitShare; });" in make
    assert "if (sideOf(c) === \"l\") cfg.wsSplitL = rowShare.l;" in make
    assert "if (cols.length > 1 && !splitShare) applySplit(cfg.wsSplit);" in make
    assert "ctx.wireMoveTarget(node.el, path);" in make
    assert "    if (!g.tabs.length) unsplit();\n" in make
    assert "    if (moved.emptied) unsplit();\n" in make
    ctx = _js_chunk(doc, "function wsContext() {")
    assert "wireMoveTarget," in ctx


def test_a_copy_of_an_expanded_explorer_leaves_the_workspace_behind(doc):
    """filesMakeAt can copy the markup's pane while it is expanded: the copy's
    listing goes back where the markup has it and the copied workspace, its
    class and its tree width are dropped, so the copy builds its own."""
    make = _js_chunk(doc, "function filesMakeAt(")
    assert '"side-top", "side-bot", "side-hidden", "ws-on", "ws-file");' in make
    assert ('    cloneWs.before(clone.querySelector(".files-wrap"));\n'
            "    cloneWs.remove();") in make
    assert 'clone.style.removeProperty("--ws-tree-w");' in make
    assert make.index("cloneWs.remove()") < make.index("src.after(clone)")


def test_the_diff_pane_s_renderer_and_actions_sit_outside_its_factory(doc):
    """Founder, 2026-10-24: a modified file open in the workspace shows its
    changes as the diff pane's blocks, tick and cross included. The renderer
    and the action builders are the pane's own, hoisted out of makeDiffPane
    (as diffBadge was) so 47-workspace.js can reach them, and the pane now
    calls them with its own hooks instead of keeping a copy inside."""
    # The factory's body is not indented (see its comment), so it runs to the
    # first line after it rather than to a lone closing brace.
    at = doc.index("\nfunction makeDiffPane(")
    factory = doc[at:doc.index('\nmakeDiffPane("diff", $("diff-pane"));', at)]
    for name in ("diffActs", "diffNote", "diffFileActs", "diffBlockActs",
                 "diffRevertBlock", "diffDiscard", "diffLineEl", "diffRender",
                 "diffToastIn", "diffToastOff", "diffFetchJSON", "diffApplyTo"):
        head = ("\nasync function " if name in ("diffRevertBlock", "diffDiscard",
                                                "diffFetchJSON", "diffApplyTo")
                else "\nfunction ") + name + "("
        assert doc.index(head) < doc.index("\nfunction makeDiffPane("), name
        assert head.lstrip("\n") not in factory, name
    assert "const diffHooks = { apply: diffApply, toast: diffToast };" in factory
    assert 'diffRender(q("diff-body"), data, diffScope, diffSelected, diffHooks);' in factory
    assert "diffFileActs(scope, f, diffHooks)" in factory
    assert "return await diffApplyTo(diffRoot, payload, diffToast);" in factory
    # 37 loads before 47, so the workspace may call these; never the reverse.
    frags = list(build_mobile.JS_FRAGMENTS)
    assert frags.index("37-git-diff.js") < frags.index("47-workspace.js")


def test_block_actions_send_the_pane_s_patches_through_the_caller_s_hooks(doc, tmp_path):
    """The tick stages the one block, the cross reverts it and offers Undo
    (apply_hunk with the same patch) in the caller's toast, the staged side's
    arrow unstages, and the file's own actions are Stage/Discard or Unstage,
    whoever is asking: the diff pane or a workspace tab."""
    code = "\n".join(_js_chunk(doc, h) for h in (
        "function diffMark(", "function diffBlockPatch(", "function diffIsDir(",
        "function diffActs(", "function diffFileActs(", "function diffBlockActs(",
        "async function diffRevertBlock(", "async function diffDiscard("))
    out = _node_json(tmp_path, "acts.mjs", """
const el = (tag, attrs, ...kids) => ({ tag, attrs, kids, appendChild(k) { this.kids.push(k); } });
const svgIcon = (id) => id;
let confirmed = true;
const appConfirm = async () => confirmed;
""" + code + """
const sent = [], toasts = [];
const h = { apply: async (p) => { sent.push(p); return true; },
            toast: (text, label, run) => toasts.push({ text, label, run }) };
const hunk = { lines: ["@@ -1,3 +1,3 @@", " a", "-b", "+B", " c"] };
const header = ["diff --git a/x b/x", "--- a/x", "+++ b/x"];
const block = { from: 2, to: 3 };
const press = (box, i) => box.kids[i].attrs.onclick({ stopPropagation() {} });
const un = diffBlockActs("unstaged", "x", header, hunk, block, h);
const st = diffBlockActs("staged", "x", header, hunk, block, h);
press(un, 0);
await press(un, 1);
await toasts[0].run();
press(st, 0);
const fu = diffFileActs("unstaged", { path: "x", status: " M" }, h);
const fs = diffFileActs("staged", { path: "x", status: "M " }, h);
press(fu, 0); await press(fu, 1); press(fs, 0);
console.log(JSON.stringify({
  verbs: [un, st, fu, fs].map((b) => b.kids.map((k) => k.attrs.title + ":" + k.attrs.class)),
  sent: sent.map((p) => [p.action, p.path, p.patch ? p.patch.split("\\n").filter(Boolean).slice(3) : null]),
  toast: [toasts[0].text, toasts[0].label],
}));
""")
    assert out["verbs"] == [
        ["Stage:diff-act ok", "Revert:diff-act danger"], ["Unstage:diff-act undo"],
        ["Stage:diff-act ok", "Discard:diff-act danger"], ["Unstage:diff-act undo"]]
    patch = ["@@ -1,3 +1,3 @@", " a", "-b", "+B", " c"]
    assert out["sent"] == [
        ["stage_hunk", "x", patch], ["revert_hunk", "x", patch],
        ["apply_hunk", "x", patch], ["unstage_hunk", "x", patch],
        ["stage_file", "x", None], ["discard_file", "x", None],
        ["unstage_file", "x", None]]
    assert out["toast"] == ["Reverted 1 block", "Undo"]


def _ws_marks(doc):
    return "\n".join(_js_chunk(doc, h) for h in (
        "const WS_RANK", "const WS_DIFF_MAX_LINES", "const WS_DIFF_MAX_EDITS",
        "const WS_PATCH_CONTEXT", "function wsSplitLines(", "function wsLineKeys(",
        "function wsLineDiff(", "function wsHunkPatch(", "function wsRevertEdit(",
        "function wsMarksKeyState("))


# Base (the index) and buffer pairs the marks are drawn between, as text.
WS_DIFF_PAIRS = {
    "insert": ("a\nb\nc\n", "a\nb\nNEW\nc\n"),
    "delete": ("a\nb\nc\nd\n", "a\nd\n"),
    "modify": ("a\nb\nc\n", "a\nB\nc\n"),
    "leading": ("a\nb\n", "top\na\nb\n"),
    "trailing": ("a\nb\n", "a\nb\nend\n"),
    "identical": ("a\nb\n", "a\nb\n"),
    "empty_base": ("", "x\ny\n"),
    "emptied": ("x\ny\n", ""),
    "two_hunks": ("1\n2\n3\n4\n5\n6\n7\n8\n9\n10\n", "1\nTWO\n3\n4\n5\n6\n7\n8\n9\n10\neleven\n"),
    "near_hunks": ("1\n2\n3\n4\n5\n", "1\nB\n3\nD\n5\n"),
    "eol_added": ("a\nb", "a\nb\n"),
    "eol_lost": ("a\nb\n", "a\nb"),
    "no_eol_both": ("a\nb", "a\nB"),
    "end_delete": ("a\nb\nc\n", "a\n"),
}


def test_ws_line_diff_finds_each_kind_of_change(doc, tmp_path):
    """wsLineDiff turns the base's lines into the buffer's as hunks {a, al,
    b, bl}: an insertion has al 0, a deletion bl 0, a modified line both; a
    newline added or lost at the end is a change of the last line, as git sees
    it. A seeded fuzz checks that the hunks rebuild the buffer from the base
    and that the lines between them are equal."""
    out = _node_json(tmp_path, "linediff.mjs", _ws_marks(doc) + """
const pairs = %s;
const res = {};
for (const [name, [x, y]] of Object.entries(pairs)) {
  res[name] = wsLineDiff(wsLineKeys(wsSplitLines(x)), wsLineKeys(wsSplitLines(y)));
}
// Fuzz: random edits of a random file over a small alphabet, so equal lines
// recur and Myers has real choices to make.
let seed = 7;
const rnd = (n) => { seed = (seed * 1103515245 + 12345) %% 2147483648; return seed %% n; };
const bad = [];
for (let t = 0; t < 400; t++) {
  const a = Array.from({ length: rnd(30) }, () => "abcde"[rnd(5)]);
  const b = a.slice();
  for (let e = rnd(6); e > 0; e--) {
    const at = rnd(b.length + 1);
    if (rnd(2) && b.length) b.splice(at, 1); else b.splice(at, 0, "abcdefg"[rnd(7)]);
  }
  const hs = wsLineDiff(a, b);
  const out = [];
  let i = 0, j = 0;
  for (const h of hs) {
    if (h.a - i !== h.b - j) { bad.push(["offset", a, b, hs]); break; }
    for (; i < h.a; i++, j++) if (a[i] !== b[j]) bad.push(["equal", a, b, hs]);
    out.push(...b.slice(h.b, h.b + h.bl));
    i = h.a + h.al; j = h.b + h.bl;
    if (!h.al && !h.bl) bad.push(["empty", a, b, hs]);
  }
  const rebuilt = [];
  let k = 0;
  for (const h of hs) { rebuilt.push(...a.slice(k, h.a), ...b.slice(h.b, h.b + h.bl)); k = h.a + h.al; }
  rebuilt.push(...a.slice(k));
  if (rebuilt.join() !== b.join()) bad.push(["rebuild", a, b, hs]);
}
res.fuzzBad = bad.slice(0, 3);
console.log(JSON.stringify(res));
""" % json.dumps(WS_DIFF_PAIRS))
    H = lambda a, al, b, bl: {"a": a, "al": al, "b": b, "bl": bl}
    assert out["insert"] == [H(2, 0, 2, 1)]
    assert out["delete"] == [H(1, 2, 1, 0)]
    assert out["modify"] == [H(1, 1, 1, 1)]
    assert out["leading"] == [H(0, 0, 0, 1)]
    assert out["trailing"] == [H(2, 0, 2, 1)]
    assert out["identical"] == []
    assert out["empty_base"] == [H(0, 0, 0, 2)]
    assert out["emptied"] == [H(0, 2, 0, 0)]
    assert out["two_hunks"] == [H(1, 1, 1, 1), H(10, 0, 10, 1)]
    assert out["near_hunks"] == [H(1, 1, 1, 1), H(3, 1, 3, 1)]
    assert out["eol_added"] == [H(1, 1, 1, 1)]
    assert out["eol_lost"] == [H(1, 1, 1, 1)]
    assert out["no_eol_both"] == [H(1, 1, 1, 1)]
    assert out["end_delete"] == [H(1, 2, 1, 0)]
    assert out["fuzzBad"] == []


def test_word_diff_highlights_only_the_words_a_line_changed(doc, tmp_path):
    """A removed line paired with the added line that replaced it highlights
    only the words that differ (wsWordPairs), in both the diff pane's rows and
    the editor's marks. Tokens are words, whitespace runs and single other
    characters; changed tokens with whitespace between are one span; a pair
    sharing less than half its words, or a line past the token cap, keeps the
    whole-line colour; unequal runs pair by similarity, in order; the diff
    rows compare the text after the +/-."""
    heads = ("const WS_DIFF_MAX_EDITS", "function wsLineDiff(", "const WS_WORD_MAX_TOKENS",
             "const WS_WORD_MIN_SHARED", "const WS_WORD_MAX_PAIRS", "const WS_WORD_MEMO_MAX",
             "const wsWordMemo", "function wsWordTokens(", "function wsWordBag(",
             "function wsWordDice(", "function wsWordRanges(", "function wsWordRangesOf(",
             "function wsWordPairs(", "function diffLineClass(", "function diffWordMarks(")
    out = _node_json(tmp_path, "worddiff.js", "\n".join(_js_chunk(doc, h) for h in heads) + r"""
const said = (a, b) => {
  const r = wsWordRanges(a, b);
  return r && [r.a.map(([s, e]) => a.slice(s, e)), r.b.map(([s, e]) => b.slice(s, e))];
};
const para = "We train the model on real-world video with careful labels and report "
  + "results on three public benchmarks, where it improves accuracy over prior work.";
const long = Array.from({ length: 800 }, (_, i) => "w" + i).join(" ");
const m = diffWordMarks({ lines: ["@@ -1,3 +1,3 @@", " same", "-a red cat sat",
                                  "\\ No newline at end of file", "+a blue cat sat"] });
console.log(JSON.stringify({
  tokens: wsWordTokens("\\textcolor{red}{née x_1}  ok"),
  oneWord: said(para, para.replace("real-world", "everyday")),
  insert: said(para, para.replace("careful labels", "careful labels data")),
  both: said(para, para.replace("real-world", "everyday").replace("labels", "labels data")),
  indent: said("  x = 1", "    x = 1"),
  rewritten: said("the quick brown fox jumps", "a slow red dog naps today"),
  identical: said(para, para),
  tooLong: said(long, long.replace("w5 ", "v5 ")),
  pairs: wsWordPairs(
    ["first line about apples and pears", "second line about plums"],
    ["totally new line", "first line about apples and green pears", "another one",
     "second line about ripe plums"]),
  equal: wsWordPairs(["one two three four", "alpha beta"], ["one two 3 four", "gamma delta"]),
  rows: [...m].map(([k, r]) => [k, r]),
}));
""")
    assert out["tokens"] == ["\\", "textcolor", "{", "red", "}", "{", "née", " ",
                             "x_1", "}", "  ", "ok"]
    assert out["oneWord"] == [["real-world"], ["everyday"]]
    assert out["insert"] == [[], ["data"]]
    assert out["both"] == [["real-world"], ["everyday", "data"]]
    assert out["indent"] == [["  "], ["    "]]
    assert out["rewritten"] is None
    assert out["identical"] is None
    assert out["tooLong"] is None
    # Each removed line finds its look-alike past an unrelated added line; the
    # added lines with no partner keep the whole-line colour.
    pairs = out["pairs"]
    assert pairs["del"] == [[], []]
    assert pairs["add"] == [None, [[28, 33]], None, [[18, 22]]]
    eq = out["equal"]
    assert eq["del"] == [[[8, 13]], None] and eq["add"] == [[[8, 9]], None]
    # The mark is not part of the text: "red" sits at 2..5 after the "-".
    assert out["rows"] == [[2, [[2, 5]]], [4, [[2, 6]]]]


def _git(cwd, *args, stdin=None):
    return subprocess.run(["git", "-C", str(cwd), *args], input=stdin,
                          capture_output=True, check=False)


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_ws_hunk_patches_stage_one_change_with_real_git(doc, tmp_path):
    """The tick's patch, built in node from the index's text and the buffer,
    is what `git apply --cached` (the stage_hunk action) takes: for every hunk
    of every pair, the patch checks out against the index, and applying it
    leaves the index as the base with that one hunk taken from the buffer."""
    out = _node_json(tmp_path, "patches.mjs", _ws_marks(doc) + """
const pairs = %s;
const res = {};
for (const [name, [x, y]] of Object.entries(pairs)) {
  const base = wsSplitLines(x), buf = wsSplitLines(y);
  const hs = wsLineDiff(wsLineKeys(base), wsLineKeys(buf));
  res[name] = hs.map((h) => {
    // The base with only this hunk applied, as the patch should leave it.
    const lines = base.lines.slice(0, h.a).concat(buf.lines.slice(h.b, h.b + h.bl),
                                                   base.lines.slice(h.a + h.al));
    const lastFromBuf = h.b + h.bl === buf.lines.length && h.a + h.al === base.lines.length;
    const eol = lastFromBuf ? buf.eol : base.eol;
    const want = lines.length ? lines.join("\\n") + (eol ? "\\n" : "") : "";
    return { patch: wsHunkPatch("f.txt", base, buf, h), want };
  });
}
console.log(JSON.stringify(res));
""" % json.dumps(WS_DIFF_PAIRS))
    checked = 0
    for name, (base, _buf) in WS_DIFF_PAIRS.items():
        for i, case in enumerate(out[name]):
            repo = tmp_path / f"{name}-{i}"
            repo.mkdir()
            _git(repo, "init", "-q", ".")
            (repo / "f.txt").write_text(base, encoding="utf-8", newline="")
            assert _git(repo, "add", "f.txt").returncode == 0
            patch = case["patch"].encode()
            # The route's own call, less --recount, so the header's counts
            # are checked rather than repaired.
            chk = _git(repo, "apply", "--cached", "--check", "-", stdin=patch)
            assert chk.returncode == 0, (name, case["patch"], chk.stderr.decode())
            assert _git(repo, "apply", "--cached", "-", stdin=patch).returncode == 0
            staged = _git(repo, "show", ":f.txt").stdout.decode()
            assert staged == case["want"], (name, case["patch"])
            checked += 1
    assert checked == 15


def test_ws_revert_edit_puts_one_hunk_back_in_the_buffer(doc, tmp_path):
    """The cross's edit, as CodeMirror's {from, to, insert} in the buffer's
    offsets, turns exactly that hunk back into the base's lines and leaves the
    rest of the buffer, newline at the end included, as it was."""
    out = _node_json(tmp_path, "revert.mjs", _ws_marks(doc) + """
const pairs = %s;
const res = {};
for (const [name, [x, y]] of Object.entries(pairs)) {
  const base = wsSplitLines(x), buf = wsSplitLines(y);
  const hs = wsLineDiff(wsLineKeys(base), wsLineKeys(buf));
  res[name] = hs.map((h) => {
    const e = wsRevertEdit(base, buf, h);
    const got = y.slice(0, e.from) + e.insert + y.slice(e.to);
    // Reverting every hunk, last first, gives the base back.
    return got;
  });
  let all = y;
  for (const h of hs.slice().reverse()) {
    const e = wsRevertEdit(base, buf, h);
    all = all.slice(0, e.from) + e.insert + all.slice(e.to);
  }
  res[name + ":all"] = all;
}
console.log(JSON.stringify(res));
""" % json.dumps(WS_DIFF_PAIRS))
    for name, (base, buf) in WS_DIFF_PAIRS.items():
        assert out[name + ":all"] == base, name
    assert out["two_hunks"] == ["1\n2\n3\n4\n5\n6\n7\n8\n9\n10\neleven\n",
                                "1\nTWO\n3\n4\n5\n6\n7\n8\n9\n10\n"]
    assert out["near_hunks"] == ["1\n2\n3\nD\n5\n", "1\nB\n3\n4\n5\n"]


def test_the_marks_key_shows_on_a_changed_editor_tab_and_lights_while_on(doc, tmp_path):
    """The key on a workspace tab's chip is there for an editor tab whose file
    carries a mod, ren or new mark, or whose buffer already differs from the
    index, on a computer that reads the index; pressed while the marks are on.
    Never for a clean file, a deleted one, a non-editor tab or without git."""
    out = _node_json(tmp_path, "markskey.mjs", _ws_marks(doc) + """
const mod = { text: "M", kind: "mod", dir: false };
const ed = (on) => ({ kind: "editor", marksOn: on });
console.log(JSON.stringify({
  on: wsMarksKeyState(ed(true), mod, true, 0),
  off: wsMarksKeyState(ed(false), mod, true, 0),
  renamed: wsMarksKeyState(ed(true), { text: "R", kind: "ren", dir: false }, true, 0).show,
  added: wsMarksKeyState(ed(true), { text: "U", kind: "new", dir: false }, true, 0).show,
  typing: wsMarksKeyState(ed(true), null, true, 2).show,
  clean: wsMarksKeyState(ed(true), null, true, 0),
  deleted: wsMarksKeyState(ed(true), { text: "D", kind: "del", dir: false }, true, 0).show,
  folder: wsMarksKeyState(ed(true), { text: "", kind: "mod", dir: true }, true, 0).show,
  reader: wsMarksKeyState({ kind: "reader", marksOn: true }, mod, true, 0).show,
  media: wsMarksKeyState({ kind: "media" }, mod, true, 0).show,
  nogit: wsMarksKeyState(ed(true), mod, false, 3).show,
  none: wsMarksKeyState(null, mod, true, 0).show,
}));
""")
    assert out["on"] == {"show": True, "pressed": True, "title": "Hide the changes"}
    assert out["off"] == {"show": True, "pressed": False, "title": "Show the changes"}
    assert out["renamed"] and out["added"] and out["typing"]
    assert out["clean"] == {"show": False, "pressed": False, "title": "Show the changes"}
    for k in ("deleted", "folder", "reader", "media", "nogit", "none"):
        assert out[k] is False, k


def test_the_marks_default_is_the_last_key_press_and_starts_on(doc, tmp_path):
    """cfg.wsInlineDiff, key pockettui_ws_inline_diff: on before anyone has
    pressed the key, then whatever the last press left. A badge's click opens
    its file with marks on without changing it; a new editor tab otherwise
    takes it."""
    at = doc.index("  get wsInlineDiff()")
    getset = doc[at:doc.index("\n", doc.index("  set wsInlineDiff(", at))]
    out = _node_json(tmp_path, "marksdefault.mjs", """
const store = {};
const localStorage = { getItem: (k) => (k in store ? store[k] : null),
                       setItem: (k, v) => { store[k] = String(v); } };
const cfg = {
""" + getset + """
};
const seen = [cfg.wsInlineDiff];
cfg.wsInlineDiff = false; seen.push(cfg.wsInlineDiff, store.pockettui_ws_inline_diff);
cfg.wsInlineDiff = true; seen.push(cfg.wsInlineDiff, store.pockettui_ws_inline_diff);
console.log(JSON.stringify(seen));
""")
    assert out == [True, False, "0", True, "1"]
    ws = _js_chunk(doc, "function makeWorkspace(")
    assert ('marksOn: kind === "editor" && !atRef && (opts && opts.marks ? true : cfg.wsInlineDiff),'
            in ws)
    key = ws[ws.index('key.addEventListener("click"'):]
    assert "setMarks(tab, !tab.marksOn, true);" in key[:300]
    sm = ws[ws.index("function setMarks("):]
    assert sm.index("if (remember) cfg.wsInlineDiff = on;") < sm.index("\n  }\n")


def test_a_tree_badge_opens_its_file_with_marks_and_the_changes_mode_is_gone(doc):
    """Founder, 2026-10-24: a file's changes are shown in the file itself,
    toggled from a tiny key on its tab, not as a separate view. A click on a
    file's letter in the tree opens it with its marks on; the rest of the row
    opens it as the default says. The Changes mode's key and view are gone."""
    ws = _js_chunk(doc, "function makeWorkspace(")
    tree = ws[ws.index('treeBody.addEventListener("click"'):]
    assert (tree.index('ev.target.closest(".ws-badge.ws-marks-link")')
            < tree.index("open(node.path, undefined, { marks: true });")
            < tree.index('if (node.type === "file") open(node.path);'))
    for gone in ("ws-mode-key", "ws-changes", "wsModeKeyState", "openChanges",
                 "setMode(", "ws-diff-body", "ws-diff-toast"):
        assert gone not in doc, gone
    # The marks read the index through the fs route's reserved ref, and the
    # tick sends the diff pane's stage_hunk through its apply request.
    assert '"&ref=%3A&root=" + encodeURIComponent(gitRoot)' in ws
    assert 'action: "stage_hunk"' in ws and "wsHunkPatch(rel, m.base, m.buf, h)" in ws
    assert 'hasCapStrict("git") && hasCapStrict("git_index")' in ws
    # Only the workspace's editors carry them: the view factory takes a
    # caller's extensions, and nothing but the workspace passes any.
    assert "opts.extensions || []," in _js_chunk(doc, "function edMakeView(")
    assert doc.count("extensions: [tab.marks.comp.of(") == 1
    assert 'id="i-m-diff"' in doc


def test_the_codemirror_bundle_exports_what_the_marks_build_on():
    body = (REPO / "vendor" / "codemirror.js").read_text(encoding="utf-8")
    assert body.startswith("/*! PocketTUI CodeMirror 6 vendor bundle")
    assert "explore/build_codemirror_vendor.sh" in body[:1500]
    head = body[body.index("var CM6="):][:3000]
    for name in ("WidgetType", "StateField", "StateEffect", "gutter", "GutterMarker",
                 "Decoration", "RangeSetBuilder", "Compartment", "EditorView", "vim",
                 "ViewPlugin", "keymap"):
        assert re.search(r"[{,]" + name + r":\(\)=>", head), name


def test_a_marked_workspace_editor_has_an_overview_ruler_and_jump_keys(doc):
    """Founder, 2026-11-06: in the expanded view the editor's right edge shows
    where the changes are, to jump straight to one. The ruler is part of the
    marks' extension (so it goes with the +/- key and exists only where the
    workspace's marks do), ticks are the field's own hunks, a press jumps to the
    nearest tick, and Alt+F5 / Shift+Alt+F5 step through them, since Alt+Up and
    Alt+Down are the default keymap's move-line."""
    kit = _js_chunk(doc, "function wsMarksKit(")
    ext = kit[kit.index("const ext = (onDoc) => ["):]
    assert "ruler," in ext
    assert 'CM.EditorView.editorAttributes.of({ class: "cm-ws-ruled" }),' in ext
    assert '{ key: "Alt-F5", run: step(1), shift: step(-1), preventDefault: true }' in ext
    assert "hunks: v.hunks" in kit and "bars: gb.finish(), hunks };" in kit
    assert "for (const t of wsRulerTicks(this.hunks, this.lines))" in kit
    assert "if (best) jump(this.view, best._hunk);" in kit
    assert 'effects: CM.EditorView.scrollIntoView(pos, { y: "center" }) });' in kit
    assert ".ws-pane .cm-editor.cm-ws-ruled > .cm-scroller { margin-right: 12px; }" in doc
    assert ".ws-pane .cm-ws-tick.add { background: var(--diff-add-ink); }" in doc
    assert "wsMarksKit" not in _js_chunk(doc, "function edMakeView(")


def test_an_expanded_explorer_keeps_the_listing_out_of_view_and_says_how_to_open(doc):
    """Founder, 2026-10-24: the expanded explorer's file area must not show the
    folder, which was confusing; with nothing open it says to pick a file. The
    listing moves into a hidden holder (the same element, so the bar keeps
    driving it) and back after the bar on a collapse; a group with no tabs
    shows the hint under its band; whichever group empties goes, unless it is the only one."""
    ws = _js_chunk(doc, "function makeWorkspace(")
    assert "folderTab" not in ws and "pinned" not in ws
    assert 'const hold = el("div", { class: "ws-hold" });\n  hold.hidden = true;' in ws
    stow = _ws_inner(doc, "stow")
    assert "hold.appendChild(wrap);" in stow and "wsEl.before(wrap);" in stow
    assert "stow(true);" in _ws_inner(doc, "setOn")
    assert 'el("div", { class: "ws-empty" }, "Select a file in the tree to open it")' in ws
    assert '.ws-group.ws-none .ws-empty { display: flex; }' in doc
    un = ws[ws.index("function unsplit("):]
    un = un[:un.index("\n  }\n")]
    assert "const g = groups.find((x) => !x.tabs.length);" in un
    assert "const went = wsDropGroup(cols, g);" in un
    # A tree folder still takes the listing there, so the crumbs follow it.
    tree = ws[ws.index('treeBody.addEventListener("click"'):]
    assert "ctx.navigate(node.path);" in tree[:tree.index("\n  });\n")]


@pytest.mark.parametrize("answer", [True, False])
def test_closing_the_pane_asks_once_about_unsaved_tabs(doc, tmp_path, answer):
    """A pane with unsaved workspace tabs asks one question and closes nothing
    while it waits, so the column's row stays claimed and sideClaim refuses an
    arrival; a yes discards the workspace and closes the pane, a no leaves it."""
    close = _js_chunk(doc, "function closeDockedFiles() {")
    out = _node_json(tmp_path, "close.mjs", f"""
const calls = [];
let filesDocked = true, filesOrigin = "screen-term";
let filesStack = ["/h"], filesHeldAt = "";
const id = "files";
const root = {{ classList: {{ remove: (c) => calls.push("rm " + c) }} }};
let ws = {{
  dirtyCount: () => 2,
  askDiscardAll: async () => {{ calls.push("ask"); return {json.dumps(answer)}; }},
  destroy() {{ calls.push("destroy"); }},
}};
function filesHistoryEnd() {{}}
function closeFilesMenus() {{}}
function closePathEdit() {{}}
function clearRefState() {{}}
function filesClearListing() {{}}
function syncFilesExpand() {{}}
function sideDrop(x) {{ calls.push("drop " + x); }}
{close}
closeDockedFiles();
const before = calls.slice();
await new Promise((r) => setTimeout(r, 0));
console.log(JSON.stringify({{ before, calls, ws: ws === null, docked: filesDocked }}));
""")
    assert out["before"] == ["ask"]
    if answer:
        assert out["calls"] == ["ask", "destroy", "rm docked", "rm active", "drop files"]
        assert out["ws"] and out["docked"] is False
    else:
        assert out["calls"] == ["ask"] and not out["ws"] and out["docked"] is True


# ---- 3D viewer (48-mesh-viewer.js) ------------------------------------------

def test_meshes_open_in_the_viewer(doc):
    """Meshes and point clouds open from the explorer in the viewer, drawn into
    a host of their own beside the image, the video and the PDF frame. The
    extension table lives in 08-links.js so the viewer's kind and the
    explorer's open can read it; it is not in FILES_MEDIA_RE, which also
    decides grid thumbnails."""
    at = build_mobile.JS_FRAGMENTS.index
    assert at("46-desktop-browser.js") < at("48-mesh-viewer.js") < at("27-boot.js")
    assert ("const MESH_EXT_RE = /\\.(?:ply|obj|stl|glb|gltf|pcd|xyz|pts|off|npy|npz)$/i;"
            in doc)
    assert doc.index("const MESH_EXT_RE") < doc.index("\nfunction viewerKind(")
    assert 'if (MESH_EXT_RE.test(path)) return "mesh";' in _js_chunk(doc, "function viewerKind(")
    assert '<div id="viewer-mesh" class="viewer-mesh"></div>' in doc
    assert 'id="i-mesh"' in doc
    assert "mesh" not in _js_chunk(doc, "const FILES_MEDIA_RE")
    assert ("if (FILES_MEDIA_RE.test(e.name) || MESH_EXT_RE.test(e.name)) {"
            in _js_chunk(doc, "function openEntry("))
    # Closing tears the model down, and a drag on it is not a dismiss.
    assert "  dropMesh();\n" in _js_chunk(doc, "function hideImage(")
    assert 'if (e.target.closest("#viewer-mesh")) return;' in doc
    # The bundle comes in on first use, never at boot.
    assert 's.src = "vendor/three.js?v=" + buildVersion();' in _js_chunk(doc, "function ensureThree(")
    assert 'src="vendor/three.js' not in doc


def _npy(descr, shape, payload, version=1):
    import struct
    dims = f"{shape[0]}," if len(shape) == 1 else ", ".join(str(n) for n in shape)
    head = "{'descr': '%s', 'fortran_order': False, 'shape': (%s), }" % (descr, dims)
    pre = 10 if version == 1 else 12
    head += " " * (-(pre + len(head) + 1) % 64) + "\n"
    size = struct.pack("<H" if version == 1 else "<I", len(head))
    return b"\x93NUMPY" + bytes([version, 0]) + size + head.encode() + payload


def test_the_mesh_parsers(doc, tmp_path):
    """The formats three has no loader for, parsed by hand: OFF, .npy, .npz
    (a zip of .npy read through its central directory), the .pts columns, the
    Gaussian-splat PLY refusal, and how a sibling file named inside a model
    resolves against the model's folder."""
    import base64
    import io
    import struct
    import zipfile

    f4 = _npy("<f4", (2, 3), struct.pack("<6f", 1, 2, 3, 4, 5, 6))
    f8 = _npy("<f8", (2, 3, 3), struct.pack("<18d", *range(18)), version=2)
    u2 = _npy("<u2", (2, 3), b"\0" * 12)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("labels.npy", _npy("<i8", (4,), struct.pack("<4q", 1, 2, 3, 4)))
        z.writestr("points.npy", f4)
        # numpy's own way of writing an entry: zip64 placeholders up front.
        with z.open("seq.npy", "w", force_zip64=True) as fh:
            fh.write(f8)
    splat = (b"ply\nformat binary_little_endian 1.0\nelement vertex 1\nproperty float x\n"
             b"property float f_dc_0\nproperty float scale_0\nend_header\n\x00\x01")
    plain = b"ply\nformat ascii 1.0\nelement vertex 1\nproperty float x\nend_header\n0\n"
    b64 = {k: base64.b64encode(v).decode() for k, v in {
        "f4": f4, "f8": f8, "u2": u2, "npz": buf.getvalue(),
        "splat": splat, "plain": plain}.items()}

    names = ["function meshSibling(", "function meshIsSplatPly(", "function meshPtsToXyz(",
             "function meshParseOff(", "function meshParseNpyHeader(", "function meshParseNpy(",
             "function meshNpyCloud(", "function meshZipEntries(", "async function meshReadNpz("]
    src = "\n".join(_js_chunk(doc, n) for n in names)
    out = _node_json(tmp_path, "mesh.mjs", src + """
const b = (s) => { const u = Buffer.from(s, "base64"); return u.buffer.slice(u.byteOffset, u.byteOffset + u.length); };
const bufs = """ + json.dumps(b64) + r""";
const r = {};
const off = meshParseOff("COFF\n# a quad\n5 1 0\n0 0 0 255 0 0\n1 0 0 0 255 0\n" +
                         "1 1 0 0 0 255\n0 1 0 255 255 255\n2 2 2 0 0 0\n4 0 1 2 3\n");
r.off = [off.positions.length, Array.from(off.indices), Array.from(off.colors.slice(0, 6)), off.faces];
r.offPoints = meshParseOff("OFF 2 0 0\n0 0 0\n1 2 3\n").indices.length;
r.hdr = meshParseNpyHeader(new Uint8Array(b(bufs.f4)));
const a4 = meshParseNpy(b(bufs.f4));
r.f4 = [a4.shape, Array.from(a4.data)];
const a8 = meshParseNpy(b(bufs.f8));
r.f8 = [a8.shape, Array.from(a8.data.slice(0, 4))];
const c8 = meshNpyCloud(a8);
r.cloud8 = [c8.frames, c8.count];
try { meshParseNpy(b(bufs.u2)); r.u2 = "parsed"; } catch (e) { r.u2 = !!e.dtype; }
const z = await meshReadNpz(b(bufs.npz));
r.npz = z.map(e => [e.name, e.arr.shape, !!meshNpyCloud(e.arr)]);
r.npzSeq = Array.from(z[2].arr.data.slice(15, 18));
r.pts = meshPtsToXyz("3\n1 2 3 9 10 20 30\n4 5 6 7\n7 8 9\n");
r.splat = [meshIsSplatPly(new Uint8Array(b(bufs.splat))), meshIsSplatPly(new Uint8Array(b(bufs.plain)))];
r.sib = [meshSibling("/w/m/a.obj", "a.mtl"), meshSibling("/w/m/a.obj", "tex\\b.png"),
         meshSibling("/w/m/a.obj", "../t/./c.jpg"), meshSibling("/w/m/a.obj", "C:\\x\\d.png"),
         meshSibling("/w/m/a.obj", "/abs/e.png")];
console.log(JSON.stringify(r));
""")
    assert out["off"] == [15, [0, 1, 2, 0, 2, 3], [1, 0, 0, 0, 1, 0], 1]
    assert out["offPoints"] == 0
    assert out["hdr"]["descr"] == "<f4" and out["hdr"]["shape"] == [2, 3]
    assert out["hdr"]["offset"] % 64 == 0 and out["hdr"]["fortran"] is False
    assert out["f4"] == [[2, 3], [1, 2, 3, 4, 5, 6]]
    assert out["f8"] == [[2, 3, 3], [0, 1, 2, 3]]
    assert out["cloud8"] == [2, 3]
    assert out["u2"] is True
    assert out["npz"] == [["labels", [4], False], ["points", [2, 3], True],
                          ["seq", [2, 3, 3], True]]
    assert out["npzSeq"] == [15, 16, 17]
    assert out["pts"] == "1 2 3 10 20 30\n4 5 6\n7 8 9"
    assert out["splat"] == [True, False]
    assert out["sib"] == ["/w/m/a.mtl", "/w/m/tex/b.png", "/w/t/c.jpg", "/w/m/d.png", "/abs/e.png"]


def test_an_mtl_tr_1_material_is_drawn_opaque(doc, tmp_path):
    """Founder, 2026-10-24: a Magic123 mesh.obj showed its vertex count over a
    blank canvas. Its .mtl says `Tr 1`, which three's MTLLoader reads as fully
    transparent (opacity 0) while the exporter meant opaque. A material that
    would be invisible is drawn opaque; partial transparency is kept."""
    src = _js_chunk(doc, "function meshOpaqueRescue(")
    out = _node_json(tmp_path, "rescue.mjs", src + """
const mats = [{ opacity: 0, transparent: true }, { opacity: 0.005, transparent: true },
              { opacity: 0.5, transparent: true }, { opacity: 1, transparent: false }, null];
meshOpaqueRescue(mats);
console.log(JSON.stringify(mats.slice(0, 4).map(m => [m.opacity, m.transparent])));
""")
    assert out == [[1, False], [1, False], [0.5, True], [1, False]]
    obj = _js_chunk(doc, "async function meshMount(")
    assert "for (const m of mats) m.side = T.DoubleSide;\n        meshOpaqueRescue(mats);" in obj


def test_the_mesh_viewer_draws_a_ground_grid_and_axis_triad(doc, tmp_path):
    """Founder, 2026-10-25: a grid and a coordinate frame "like MeshLab" so a
    model reads as 3D and people turn it. The grid lies under the model's box
    with a power-of-ten cell (a scale, not a chessboard), is built after the
    camera is framed and outside the model so neither the framing nor the
    label's counts see it, is recoloured on a theme flip, and one key (kept
    in cfg, on by default) hides it together with the corner triad."""
    names = ["function meshGridPlan(", "function meshGridObject(", "function meshGridFollow(",
             "function meshGridTheme("]
    src = "\n".join(_js_chunk(doc, n) for n in names)
    at = doc.index("\n  get meshGrid()", doc.index("\nconst cfg = {"))
    getter = doc[at:doc.index("\n", doc.index("  set meshGrid(", at))]
    three = json.dumps(str(REPO / "vendor" / "three.js"))
    out = _node_json(tmp_path, "grid.mjs", f"""
import fs from "node:fs";
import vm from "node:vm";
const ctx = {{}}; ctx.window = ctx; ctx.self = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync({three}, "utf8"), ctx);
globalThis.THREE3D = ctx.THREE3D;
const store = new Map();
globalThis.localStorage = {{ getItem: (k) => store.has(k) ? store.get(k) : null,
                            setItem: (k, v) => store.set(k, String(v)) }};
const cfg = {{ {getter} }};
{src}
const r = {{ cfgDefault: cfg.meshGrid }};
cfg.meshGrid = false; r.cfgOff = [cfg.meshGrid, store.get("pockettui_mesh_grid")];
cfg.meshGrid = true; r.cfgOn = cfg.meshGrid;
const unit = meshGridPlan([-0.5, 0.2, -0.3], [0.5, 1.2, 0.3]);
r.unit = [unit.cell, unit.ox, unit.oz, unit.y];
r.big = meshGridPlan([100, 0, 100], [140, 10, 120]);
r.tiny = meshGridPlan([0, 0, 0], [0.003, 0.001, 0.002]).cell;
r.flat = meshGridPlan([1, 1, 1], [1, 1, 1]).cell;
const g = meshGridObject(unit);
const m = g.material;
r.obj = [g.isMesh, g.frustumCulled, m.transparent, m.depthWrite, m.depthTest, m.polygonOffset,
         m.uniforms.uCell.value, m.uniforms.uY.value === unit.y,
         /fwidth\(uv\)/.test(m.fragmentShader), /lod0 \* 100\.0/.test(m.fragmentShader)];
const cam = new THREE3D.PerspectiveCamera(45, 1, 0.01, 100);
cam.position.set(3, 4, 0);
meshGridFollow(g, cam, new THREE3D.Vector3(0, 0, 0));
r.follow = [m.uniforms.uEye.value.toArray(), m.uniforms.uReach.value];
cam.far = 20; meshGridFollow(g, cam, new THREE3D.Vector3(0, 0, 0));
r.followFar = m.uniforms.uReach.value;
meshGridTheme(g, {{ hair: "#DDD4BE", secondary: "#6b6357" }});
const light = m.uniforms.uMinor.value.getHexString();
meshGridTheme(g, {{ hair: "#3b362a", secondary: "#a89e8c" }});
r.theme = [light, m.uniforms.uMinor.value.getHexString()];
console.log(JSON.stringify(r));
""")
    assert out["cfgDefault"] is True
    assert out["cfgOff"] == [False, "0"] and out["cfgOn"] is True
    # A 1-unit model: 0.1 cells, the origin at zero, under the bottom.
    assert out["unit"][:3] == [0.1, 0, 0] and out["unit"][3] < 0.2
    assert out["big"]["cell"] == 1 and out["big"]["ox"] == 0 and out["big"]["oz"] == 0
    assert out["tiny"] == 0.0001 and out["flat"] == 0.1
    # One camera-following quad, shaded per pixel, depth-tested but not written.
    assert out["obj"] == [True, False, True, False, True, True, 0.1, True, True, True]
    # Centred on the eye, ten view distances out, but never past the far plane.
    assert out["follow"] == [[3, 4, 0], 50] and out["followFar"] == 18
    assert out["theme"][0] != out["theme"][1]

    mount = _js_chunk(doc, "async function meshMount(")
    # The grid is made from the model's box after the framing, beside the model.
    show = mount[mount.index("  function show("):]
    assert show.index("controls.update();") < show.index("grid = meshGridObject(")
    assert "grid = meshGridObject(meshGridPlan(box.min.toArray(), box.max.toArray()));" in show
    assert "scene.add(grid);" in show and "current.add(grid)" not in mount
    assert "if (grid) meshGridTheme(grid, t);" in _js_chunk(doc, "async function meshMount(")
    # The triad is a second pass inside the on-demand frame, in a corner viewport.
    frame = mount[mount.index("  function frame() {"):mount.index("  function resize() {")]
    assert "renderer.render(scene, controls.object);\n    if (gridOn && triad) drawTriad(controls.object);" in frame
    assert "controls.update();\n    if (grid) meshGridFollow(grid, controls.object, controls.target);" in frame
    assert "renderer.setScissor(x, y, size, size);" in frame and "renderer.autoClear = false;" in frame
    assert "const size = touchOnly() ? 48 : 64;" in frame
    assert "requestAnimationFrame" not in frame
    # One key, kept in cfg, hides both; the hint is a once-per-visit flag.
    assert "let gridOn = cfg.meshGrid;" in mount and "cfg.meshGrid = gridOn;" in mount
    assert "let meshHintSeen = false;" in doc
    assert "if (!meshHintSeen) showHint();" in mount

def test_the_workspace_terminal_height_defaults_and_clamps(doc, tmp_path):
    """The expanded explorer's terminal panel (26-side-pane.js): 30% of the
    window until the seam is dragged, never under 120px or over 70%."""
    clamp = _js_chunk(doc, "function wsTermClamp(")
    out = _node_json(tmp_path, "clamp.mjs", f"""
{clamp}
console.log(JSON.stringify({{
  unset: wsTermClamp(NaN, 800), zero: wsTermClamp(0, 800), kept: wsTermClamp(300, 800),
  low: wsTermClamp(50, 800), high: wsTermClamp(700, 800), tiny: wsTermClamp(NaN, 300),
}}));
""")
    assert out == {"unset": 240, "zero": 240, "kept": 300, "low": 120,
                   "high": 560, "tiny": 120}
    assert 'wsTermClamp(parseInt(localStorage.getItem("pockettui_ws_term_h"), 10),' in doc
    assert 'localStorage.getItem("pockettui_ws_term_hidden") === "1"' in doc


def test_the_workspace_terminal_fits_once_and_hiding_never_fits(doc):
    """Founder, 2026-10-24: expanding the explorer puts the terminal along the
    bottom. The host runs agents, so the panel's box moves (one fit) only on
    expand, collapse and a seam released; hiding is visibility over the same
    box and fits nothing; the drag moves only the seam's variable."""
    full = _js_chunk(doc, "function sideSetFull(")
    assert "wsTermSync();" in full
    drop = _js_chunk(doc, "function sideDrop(")
    assert "wsTermSync();" in drop
    sync = _js_chunk(doc, "function wsTermSync(")
    assert 'sideType(sideFull) === "files"' in sync
    assert sync.count("refit(") == 1 and "if (on !== was) refit(0);" in sync
    hide = _js_chunk(doc, "function wsTermSetHidden(")
    assert "refit" not in hide and "fitAddon" not in hide
    keys = _js_chunk(doc, "function wsTermKeys(")
    assert "refit" not in keys
    drag = doc[doc.index("(function wsTermResize() {"):]
    drag = drag[:drag.index("\n})();\n")]
    move = drag[drag.index('"pointermove"'):drag.index("const finish")]
    assert "refit" not in move and '"--ws-term-seam"' in move
    finish = drag[drag.index("const finish"):]
    assert "cfg.wsTermH = h;" in finish and finish.count("refit(0)") == 1
    css = (SRC / "styles.css").read_text(encoding="utf-8")
    assert "#screen-term.ws-term.ws-term-hidden { visibility: hidden; }" in css
    assert ("#screen-term.side-open.ws-term { top: calc(100% - var(--ws-term-h)); right: 0; }"
            in css)
    # Ctrl+` toggles it only while there is a panel, and claims nothing else.
    key = doc[doc.index('if ((e.code || "") !== "Backquote" && e.key !== "`") return;'):]
    key = key[:key.index("}, true);")]
    assert 'scr.classList.contains("ws-term")' in key
    assert "wsTermSetHidden(!cfg.wsTermHidden)" in key


def test_the_docked_explorer_says_its_mode(doc):
    """Founder, 2026-10-24: the docked pane's bar says its mode in words at its
    left end; since 2026-11-06 it is a segmented control with both modes on it,
    "Files" (docked) and "Workspace" (expanded), each setting its own. One
    writer marks the selected segment beside the right key's glyph, docked
    only (so never on the phone). The terminal-panel key shows only while the
    workspace is up."""
    nav = doc[doc.index('<span class="files-nav">'):]
    nav = nav[:nav.index("</span>\n")]
    assert 'class="files-mode-key dock-only" id="btn-files-mode" role="tablist"' in nav
    assert ('role="tab" class="files-mode-seg on" data-expanded="0" aria-selected="true" '
            'aria-label="Files: the file list beside the terminal" '
            'title="Files">Files</button>') in nav
    assert ('role="tab" class="files-mode-seg" data-expanded="1" aria-selected="false" '
            'aria-label="Workspace: tree, tabs and splits" '
            'title="Workspace">Workspace</button>') in nav
    assert 'querySelectorAll(".dock-expand")) {' in doc
    assert 'querySelectorAll(".files-mode-seg")) {\n  seg.addEventListener("click"' in doc
    sync = _js_chunk(doc, "function syncFilesExpand(")
    assert 'const sel = (seg.dataset.expanded === "1") === on;' in sync
    assert 'seg.setAttribute("aria-selected", sel ? "true" : "false");' in sync
    css = (SRC / "styles.css").read_text(encoding="utf-8")
    assert ":is(#screen-files, #screen-files-2) :is(.dock-term, .dock-wrap) { display: none; }" in css
    assert (":is(#screen-files, #screen-files-2).ws-on .dock-term,\n"
            "  :is(#screen-files, #screen-files-2):is(.ws-on, .ws-file) .dock-wrap { display: inline-flex; }") in css
    assert 'id="btn-files-term-panel"' in doc and 'querySelectorAll(".dock-term")' in doc
    # The workspace's Wrap key runs the editor header's own handler.
    assert 'class="icon-btn dock-wrap" aria-pressed="false"' in doc
    assert 'querySelectorAll(".dock-wrap")) {\n  btn.addEventListener("click", () => edToggleWrap());' in doc
    assert '$("btn-editor-wrap").addEventListener("click", edToggleWrap);' in doc
    # And its Vim key, the editor header's Vim handler, behind the same
    # hardware-keyboard gate.
    assert 'class="icon-btn dock-vim" aria-pressed="false"' in doc
    assert 'querySelectorAll(".dock-vim")) {\n  btn.addEventListener("click", () => edToggleVim());' in doc
    assert '$("btn-editor-vim").addEventListener("click", edToggleVim);' in doc
    assert ":is(#screen-files, #screen-files-2) .dock-vim { display: none; }" in css

# ---- a file docked (47-workspace.js) ----------------------------------------
# Founder, 2026-12-28: a file opened from the docked explorer is in the same
# frame as in the expanded one. It is a tab of the pane's workspace, drawn alone.
_WS_SOLO_HARNESS = """
const log = [];
const cls = (name) => ({ set: new Set(), toggle(c, v) { v ? this.set.add(c) : this.set.delete(c); },
  add(c) { this.set.add(c); }, remove(c) { this.set.delete(c); }, contains(c) { return this.set.has(c); } });
const root = { classList: cls() };
const hold = { kids: [], appendChild(n) { this.kids.push(n); n.parentNode = hold; } };
const wrap = { parentNode: null, scrollTop: 300 };
const wsEl = { before(n) { hold.kids.pop(); n.parentNode = null; n.scrollTop = 0; } };
const cfg = {}, WS_TREE_W = 240;
const ctx = { path: () => "/h", relist: () => log.push("relist") };
const poller = { stop() {} };
let on = false, attached = true, solo = null, listAt = null, wrote = false, treeW = 1, scp = null;
let focusGroup = null, answer = true;
const groups = [], cols = [], byPath = new Map();
const mkGroup = () => {
  const c = { el: { classList: cls() }, groups: [] };
  const g = { el: { classList: cls() }, tabs: [], active: null, col: c };
  c.groups.push(g); cols.push(c); groups.push(g); return g;
};
const mkTab = (g, path, extra) => {
  const t = Object.assign({ path, key: path, group: g, closed: false, dirty: false, kept: on,
                            over: null, ready: true }, extra);
  g.tabs.push(t); g.active = t; byPath.set(path, t); return t;
};
function fileTabs() { return groups.flatMap((g) => g.tabs); }
function activate(t) { t.group.active = t; focusGroup = t.group; }
async function close(t) {
  log.push("close " + t.path);
  if (t.dirty && !answer) return;
  t.closed = true; byPath.delete(t.key);
  t.group.tabs.splice(t.group.tabs.indexOf(t), 1); t.group.active = t.group.tabs[0] || null;
  if (t === solo) showSolo(t.over && !t.over.closed ? t.over : null);
}
function briefKeep() {} function briefBack() {} function pauseMedia(t) { log.push("pause " + t.path); }
function paintListing() {} function syncWrap() {} function syncVim() {} function relayout() {}
function movedFromOutside() { return false; } function rootAt() {} function reveal() {}
function kickStatus() {} function endDrag() {} function applyTreeW() {}
const view = () => ({ on, solo: solo && solo.path, file: root.classList.contains("ws-file"),
  hidden: wrap.parentNode === hold, y: wrap.scrollTop, tabs: fileTabs().map((t) => t.path),
  front: groups.map((g) => g.el.classList.contains("ws-front")) });
"""


def _ws_solo(doc, tmp_path, body):
    fns = "\n".join(_ws_inner(doc, n) for n in (
        "frontTab", "stow", "showSolo", "drawSolo", "back", "leaveSolo", "setOn"))
    return _node_json(tmp_path, "wssolo.mjs", _WS_SOLO_HARNESS + fns + "\nconst out = {};\n"
                      + body + "\nconsole.log(JSON.stringify(out));\n")


def test_a_docked_file_is_the_workspace_s_tab_and_goes_back_to_the_listing(doc, tmp_path):
    """Shown, the listing waits in the holder; back closes a tab that has only
    ever been docked and leaves the listing at its scroll. An expand takes the
    tab along, and once it has been there back only puts it out of view."""
    out = _ws_solo(doc, tmp_path, """
const g = mkGroup();
showSolo(mkTab(g, "/a")); out.shown = view();
out.went = await back(); out.back = view();
showSolo(mkTab(g, "/b")); setOn(true); out.on = view();
setOn(false); out.shrunk = view();
await back(); out.kept = view();
out.closes = log.filter((l) => l.startsWith("close"));
""")
    assert out["shown"] == {"on": False, "solo": "/a", "file": True, "hidden": True, "y": 300,
                            "tabs": ["/a"], "front": [True]}
    assert out["went"] is True
    assert out["back"] == {"on": False, "solo": None, "file": False, "hidden": False, "y": 300,
                           "tabs": [], "front": [False]}
    assert out["on"]["solo"] is None and not out["on"]["file"] and out["on"]["hidden"]
    assert out["shrunk"]["solo"] == "/b" and out["shrunk"]["file"] and out["shrunk"]["hidden"]
    assert out["kept"]["tabs"] == ["/b"] and out["kept"]["solo"] is None
    assert not out["kept"]["hidden"]
    assert out["closes"] == ["close /a"]


def test_a_shrink_keeps_the_group_last_pressed_in_and_a_stay_keeps_the_file(doc, tmp_path):
    """With a split, the front tab of the group last pressed in is the one that
    stays; with no tab the listing shows. A stay at the unsaved question leaves
    the file up, and a file over a brief leads back to the brief."""
    out = _ws_solo(doc, tmp_path, """
const g = mkGroup(), h = mkGroup();
setOn(true); setOn(false); out.empty = view();
setOn(true); mkTab(g, "/a"); mkTab(h, "/b"); focusGroup = g;
setOn(false); out.split = view();
out.media = log.filter((l) => l.startsWith("pause"));
await back();
answer = false;
showSolo(mkTab(g, "/c", { dirty: true }));
out.stay = [await leaveSolo(null), solo.path];
answer = true;
out.left = [await leaveSolo(null), solo];
const brief = mkTab(g, "/r.humancode"); showSolo(brief);
showSolo(mkTab(g, "/r/x.py", { over: brief }));
await back(); out.brief = solo.path;
""")
    assert out["empty"]["solo"] is None and not out["empty"]["hidden"]
    assert out["split"]["solo"] == "/a" and out["split"]["front"] == [True, False]
    assert out["media"] == ["pause /b"]
    assert out["stay"] == [False, "/c"] and out["left"] == [True, None]
    assert out["brief"] == "/r.humancode"


def test_the_docked_file_is_the_workspace_with_its_tree_and_other_tabs_hidden(doc):
    """The same band and body, never a restyled copy: the compact state only
    hides (tree, seams, the other columns, groups and chips), and the docked
    singletons' shape is gone from the stylesheet and the page. Every way in
    asks the pane first (filesTabPane)."""
    css = (SRC / "styles.css").read_text(encoding="utf-8")
    assert ":is(#screen-files, #screen-files-2):is(.ws-on, .ws-file) > .ws {" in css
    assert ("  .ws-file :is(.ws-tree, .ws-seam, .ws-col:not(.ws-front), .ws-group:not(.ws-front),\n"
            "               .ws-tabs .tab-chip:not(.on)) { display: none; }") in css
    for sel in ("#screen-editor.docked", "#screen-reader.docked", "#screen-humancode.docked",
                "#viewer.docked"):
        assert sel not in css, sel
    for head in ("async function openEditor(", "function showImage("):
        assert "filesTabPane(" in _js_chunk(doc, head), head
    entry = _js_chunk(doc, "function openEntry(")
    assert entry.index("if (filesDocked) { openTab(full); return; }") < entry.index("showImage(full)")


def test_the_tab_band_has_the_front_file_s_keys(doc, tmp_path):
    """Save for a file that can be written, armed while it is dirty; Edit for a
    Markdown page; Download for a file on the disk, so not at a ref, for a diff
    or for a new file never saved."""
    out = _node_json(tmp_path, "wskeys.mjs", _ws_inner(doc, "syncKeys") + """
const show = (t) => {
  const k = { save: {}, edit: {}, download: {} };
  syncKeys({ active: t, keys: k });
  return [!k.save.hidden, !k.save.disabled, !k.edit.hidden, !k.download.hidden];
};
const ed = { kind: "editor", path: "/a", rec: {}, ready: true };
console.log(JSON.stringify([
  show(null), show(ed), show({ ...ed, dirty: true }), show({ ...ed, dirty: true, saving: {} }),
  show({ ...ed, rec: { readOnly: true }, ref: "abc" }), show({ ...ed, rec: { readOnly: true }, atRef: true }),
  show({ ...ed, dirty: true, unborn: true }), show({ kind: "reader", path: "/a.md", ready: true }),
  show({ kind: "media", path: "/a.png", ready: true }), show({ kind: "gitdiff", path: "/a", ready: true }),
]));
""")
    assert out == [
        [False, False, False, False], [True, False, False, True], [True, True, False, True],
        [True, False, False, True], [False, False, False, False], [False, False, False, False],
        [True, True, False, False], [False, False, True, True], [False, False, False, True],
        [False, False, False, False]]


# ---- the human-code brief (49-human-code.js, vendor/human-code.js) ----------
# The viewer is the human-code skill's assets/viewer.js, copied in with a pin
# header. Updating it is a cp and a new hash here; nothing in this file reads the
# skill's own copy, so the suite runs on a machine without it.
HUMAN_CODE_SHA256 = "d4a2503778a8eacf7e9c52fe26477899dc921c02e168960dab11680794a709fe"
HUMAN_CODE_HEADER = ("/*! human-code viewer 17 — copied from the human-code skill's "
                     "assets/viewer.js; to update: cp, then put the new sha256 in "
                     "tests/test_build.py */\n")


def test_the_human_code_viewer_is_pinned():
    import hashlib
    data = (REPO / "vendor" / "human-code.js").read_bytes()
    assert data.decode("utf-8").startswith(HUMAN_CODE_HEADER)
    assert hashlib.sha256(data).hexdigest() == HUMAN_CODE_SHA256


def test_the_human_code_viewer_loads_on_first_use(doc):
    """A fragment of its own, after the explorer and editor it calls into and
    before boot; the viewer is a vendor file fetched on the first brief opened,
    never a tag in the shell."""
    at = build_mobile.JS_FRAGMENTS.index
    assert at("28-file-explorer.js") < at("29-editor.js") < at("49-human-code.js") < at("27-boot.js")
    assert at("48-mesh-viewer.js") < at("49-human-code.js")
    load = _js_chunk(doc, "function ensureHumanCode(")
    assert 's.src = "vendor/human-code.js?v=" + buildVersion();' in load
    assert doc.count('"vendor/human-code.js?v="') == 1
    assert 'src="vendor/human-code.js' not in doc
    assert "HumanCode." not in doc[:doc.index("\nfunction ensureHumanCode(")]


def test_the_human_code_fragment_does_nothing_at_load(doc):
    """Every statement at the fragment's top level is a declaration: the keys
    are wired on the first open (hcWire), so the load order cannot reach a
    later fragment's binding."""
    src = (SRC / "js" / "49-human-code.js").read_text(encoding="utf-8")
    for line in src.splitlines():
        if not line or line[0] in " /}":
            continue
        assert re.match(r"(?:async )?function |const |let ", line), line


def test_a_brief_is_recognised_by_its_extension(doc, tmp_path):
    """A .humancode file in any folder, any case; the old fixed path is not."""
    rx = _js_chunk(doc, "const HC_BRIEF_RE")
    out = _node_json(tmp_path, "hcre.mjs", rx + """
console.log(JSON.stringify(["/x/human_code/LISA.humancode", "/x/LISA.humancode",
  "/x/LISA.HUMANCODE", "LISA.humancode", "/x/human_code/brief.json",
  "/x/LISA.humancode.bak", "/x/LISA.humancode/a.py", "/x/humancode"].map((p) => HC_BRIEF_RE.test(p))));
""")
    assert out == [True, True, True, True, False, False, False, False]


def test_a_brief_reads_as_text_in_the_listing_and_as_json_in_the_editor(doc, tmp_path):
    """The file row's icon is the page the tree's brief folder uses (i-text),
    and the editor opening a brief raw (at a ref, or a brief it cannot draw)
    highlights it as JSON."""
    kinds = doc[doc.index("\nconst FILE_KIND_EXT") + 1:doc.index("\nfunction kindIcon(")]
    out = _node_json(tmp_path, "hckind.mjs", kinds + "\n".join(_js_chunk(doc, h) for h in (
        "function kindIcon(", "function edLanguage(")) + """
globalThis.window = { CM6: { json: () => "json" } };
console.log(JSON.stringify({
  icon: ["LISA.humancode", "LISA.HumanCode"].map((n) => kindIcon(fileKind(n))),
  lang: ["LISA.humancode", "LISA.HUMANCODE", "a.json"].map(edLanguage),
}));
""")
    assert out == {"icon": ["i-text", "i-text"], "lang": ["json", "json", "json"]}


def test_a_brief_opens_after_the_html_rule_and_before_the_editor(doc):
    """At a ref it falls through to the editor as JSON, the html rule's way."""
    body = _js_chunk(doc, "function openEntry(")
    html = body.index("if (FILES_HTML_RE.test(e.name) && !filesRef)")
    brief = body.index("if (HC_BRIEF_RE.test(full) && !filesRef) { openHumanCode(full); return; }")
    editor = body.index("openEditor(full);")
    assert html < brief < editor


def test_every_reader_hook_has_a_human_code_twin(doc):
    """The brief's screen is hosted the way the reader's is: every stylesheet
    selector naming #screen-reader has the same selector for #screen-humancode,
    and every line of the explorer and the rail stash that names the reader's
    screen has the brief's within three lines of it."""
    css = (SRC / "styles.css").read_text(encoding="utf-8")
    sels = set(re.findall(r"[^,{}\n]*#screen-reader\b[^,{}\n]*", css))
    assert sels
    missing = sorted(s.strip() for s in sels
                     if s.replace("#screen-reader", "#screen-humancode") not in css)
    assert not missing, missing
    for frag in ("09-image-viewer.js", "28-file-explorer.js"):
        lines = (SRC / "js" / frag).read_text(encoding="utf-8").splitlines()
        hooks = [i for i, l in enumerate(lines) if '"screen-reader"' in l]
        assert hooks, frag
        for i in hooks:
            near = "\n".join(lines[max(0, i - 3):i + 4])
            assert '"screen-humancode"' in near, (frag, i + 1, lines[i])
    bar = doc[doc.index('id="screen-humancode"'):doc.index('id="hc-host"')]
    for key in ('id="btn-hc-back"', 'id="hc-at"', 'data-at="pinned"', 'data-at="now"',
                'id="hc-more-refresh"'):
        assert key in bar, key
    # The more menu's refresh row for a brief in the pane, and the edge swipe.
    assert 'class="icon-btn dock-hc-cmd"' in doc
    assert 'querySelectorAll(".dock-hc-cmd")) {\n  btn.addEventListener("click", () => hcAskRefreshCmd());' in doc
    assert 'attachEdgeSwipe($("screen-humancode"), () => history.back());' in doc
    assert 'if ($("screen-humancode").classList.contains("active")) return "humancode";' in _js_chunk(doc, "function fileViewKind(")
    # The page and its faces are the app's; the code's colours and the accent
    # are the viewer's own light or dark set, as on the skill's page.
    assert "#screen-humancode .hc {" in css and "--hc-bg: var(--paper);" in css
    for token in ("--hc-tk-", "--hc-accent:", "--hc-warn:", "--hc-comp-"):
        assert token not in css, token
    assert ':root[data-theme="dark"] #screen-humancode .hc {' in css
    # The viewer's leading-space span shares its class with the workspace's
    # hidden .ws holder; both hosts show it again or every indent is lost.
    assert ".ws-hc-host .hc .ln .tx .ws,\n#screen-humancode .hc .ln .tx .ws { display: inline; }" in css


def _human_code_vm():
    return f"""
import fs from "node:fs";
import vm from "node:vm";
const ctx = {{}};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(REPO / "vendor" / "human-code.js"))}, "utf8"), ctx);
const HC = ctx.HumanCode;
"""


# The skill's own stale cases (its tests/test_viewer.py), against the vendored
# copy: a copy that has drifted from the skill's rule fails here.
_HC_BRIEF = {
    "commit": "cb139d1",
    "components": [{"id": "a", "units": [
        {"id": "u", "src": {"file": "f.py", "start": 10, "end": 30}, "lines": [
            {"text": "x = load()", "src": {"file": "f.py", "start": 12, "end": 14}},
            {"text": "y = blur(x)", "src": {"file": "f.py", "start": 20, "end": 22}},
            {"text": "# no flip", "kind": "gap"},
        ]},
        {"id": "w", "src": {"file": "g.py", "start": 1, "end": 5}, "lines": [
            {"text": "z = 1", "src": {"file": "g.py", "start": 2, "end": 2}},
        ]},
    ]}],
}
_HC_STALE_CASES = [
    ({"f.py": {"hunks": [[13, 13, 13, 13]]}}, ["a/u"], {"a/u": [0]}, [], {}),
    ({"f.py": {"hunks": [[40, 45, 40, 41]]}}, [], {}, [], {}),
    ({"f.py": {"hunks": [[17, 18, 17, 17]]}}, ["a/u"], {}, [], {}),
    ({"f.py": {"hunks": [[21, 20, 21, 23]]}}, ["a/u"], {"a/u": [1]}, [], {}),
    ({"f.py": {"hunks": [[20, 19, 20, 21]]}}, ["a/u"], {}, [], {}),
    ({"f.py": {"hunks": [[23, 22, 23, 24]]}}, ["a/u"], {}, [], {}),
    ({"f.py": {"hunks": [[10, 9, 10, 12]]}}, [], {}, [], {}),
    ({"g.py": {"gone": True}}, ["a/w"], {"a/w": [0]}, ["a/w"], {}),
    ({"f.py": {"to": "src/f.py", "hunks": [[21, 21, 21, 21]]}}, ["a/u"], {"a/u": [1]}, [],
     {"f.py": "src/f.py"}),
    ({"f.py": {"to": "src/f.py"}, "src/f.py": {"hunks": [[12, 12, 12, 12]]}}, ["a/u"],
     {"a/u": [0]}, [], {"f.py": "src/f.py"}),
    ({"f.py": {"to": "src/f.py", "hunks": []}}, [], {}, [], {"f.py": "src/f.py"}),
]


def test_the_vendored_viewer_marks_what_the_skill_marks(tmp_path):
    out = _node_json(tmp_path, "hcvm.mjs", _human_code_vm() + f"""
const brief = {json.dumps(_HC_BRIEF)};
const cases = {json.dumps([c[0] for c in _HC_STALE_CASES])};
const res = cases.map((files) => {{
  const r = HC.stale(brief, files);
  const lines = {{}};
  for (const [k, v] of r.lines) lines[k] = [...v].sort();
  return [[...r.units].sort(), lines, [...r.gone].sort(), Object.fromEntries(r.moved)];
}});
const h = [[5, 5, 5, 7], [8, 7, 10, 11], [12, 14, 16, 15]];
console.log(JSON.stringify({{ res, remap: [1, 4, 5, 6, 7, 8, 9, 12, 13, 15, 20].map((l) => HC.remap(h, l)),
  version: [HC.VERSION, HC.SCHEMA, typeof HC.mount] }}));
""")
    assert out["res"] == [[u, l, g, m] for _, u, l, g, m in _HC_STALE_CASES]
    assert out["remap"] == [1, 4, 5, 8, 9, 12, 13, 16, 16, 16, 21]
    assert out["version"] == ["17", 1, "function"]


def test_the_brief_screen_answers(doc, tmp_path):
    """The pure halves of the screen: the pill's words, the refresh line and
    when it goes to the repo first, the question a line starts, where
    Pinned/Now starts, and the range a pointer opens at."""
    chunks = "\n".join(_js_chunk(doc, h) for h in (
        "const HC_REFRESH_DEFAULT", "function hcPillText(", "function hcRefreshCommand(",
        "function hcAskText(", "function hcDefaultAt(", "function hcRange(",
        "function hcRootOf(", "function hcFiles("))
    out = _node_json(tmp_path, "hcpure.mjs", _human_code_vm() + chunks + f"""
const pill = [
  hcPillText(null, "cb139d1"),
  hcPillText({{ error: "not a repo" }}, "cb139d1"),
  hcPillText({{ base_found: true, behind: 0, head: "cb139d1" }}, "cb139d1"),
  hcPillText({{ base_found: true, behind: 1, head: "aaaaaaa" }}, "cb139d1"),
  hcPillText({{ base_found: true, behind: 12, head: "aaaaaaa" }}, "cb139d1"),
  hcPillText({{ base_found: false, files: {{}} }}, "cb139d1e2f3a4b5c"),
];
const refresh = [
  hcRefreshCommand("/r/lisa", "/r/lisa", {{}}),
  hcRefreshCommand("/r/lisa/model", "/r/lisa/", {{}}),
  hcRefreshCommand("/r/lisa2", "/r/lisa", {{}}),
  hcRefreshCommand("", "/r/lisa", {{ hcRefreshCmd: "codex /human-code" }}),
  hcRefreshCommand("/home", "/r/my repo's", {{}}),
];
const ask = [
  hcAskText("  y = blur(x) ", {{ file: "f.py", start: 20, end: 22 }}),
  hcAskText("z = 1", {{ file: "g.py", start: 2, end: 2 }}),
  hcAskText("def train()", null),
];
const clean = {{ head: "cb139d1", base_found: true, behind: 0,
  files: {{ "f.py": {{ hunks: [] }}, "g.py": {{ hunks: [] }} }} }};
const at = [
  hcDefaultAt("cb139d1", clean),
  hcDefaultAt("cb139d1e2f3a4b5c6d7e8f90a1b2c3d4e5f60718", clean),
  hcDefaultAt("cb139d1", {{ ...clean, head: "aaaaaaa" }}),
  hcDefaultAt("cb139d1", {{ ...clean, files: {{ "f.py": {{ hunks: [[3, 3, 3, 3]] }} }} }}),
  hcDefaultAt("cb139d1", {{ ...clean, files: {{ "f.py": {{ hunks: [], to: "src/f.py" }} }} }}),
  hcDefaultAt("cb139d1", {{ ...clean, truncated: true }}),
  hcDefaultAt("cb139d1", {{ ...clean, base_found: false }}),
  hcDefaultAt("cb139d1", null),
];
const data = {{ files: {{
  "f.py": {{ hunks: [[5, 5, 5, 7], [8, 7, 10, 11]] }},
  "g.py": {{ gone: true, hunks: [[1, 9, 0, -1]] }},
  "h.py": {{ to: "src/h.py", hunks: [] }} }} }};
const range = [
  hcRange({{ file: "f.py", start: 12, end: 14 }}, "pinned", data, HC.remap),
  hcRange({{ file: "f.py", start: 12, end: 14 }}, "now", data, HC.remap),
  hcRange({{ file: "f.py", start: 5, end: 5 }}, "now", data, HC.remap),
  hcRange({{ file: "g.py", start: 2, end: 3 }}, "now", data, HC.remap),
  hcRange({{ file: "h.py", start: 2, end: 3 }}, "now", data, HC.remap),
  hcRange({{ file: "f.py", start: 12, end: 14 }}, "now", null, HC.remap),
];
const brief = {json.dumps(_HC_BRIEF)};
console.log(JSON.stringify({{ pill, refresh, ask, at, range,
  root: [hcRootOf("/r/lisa/human_code/lisa.humancode"), hcRootOf("/human_code/lisa.humancode"),
         hcRootOf("/r/lisa/lisa.humancode"), hcRootOf("/r/lisa/docs/lisa.humancode"),
         hcRootOf("/lisa.humancode"), hcRootOf("/r/my_human_code/lisa.humancode")],
  files: hcFiles(brief) }}));
""")
    assert out["pill"] == [None, None, None, "1 commit behind · Refresh",
                           "12 commits behind · Refresh",
                           "cb139d1 is not in this repo · Refresh"]
    assert out["refresh"] == [
        'claude "/human-code"',
        'claude "/human-code"',
        'cd /r/lisa && claude "/human-code"',
        "cd /r/lisa && codex /human-code",
        """cd '/r/my repo'\\''s' && claude "/human-code\"""",
    ]
    assert out["ask"] == ["`y = blur(x)` (f.py:20-22): ", "`z = 1` (g.py:2): ", "`def train()`: "]
    assert out["at"] == ["now", "now", "pinned", "pinned", "pinned", "pinned", "pinned", "pinned"]
    assert out["range"] == [
        {"file": "f.py", "line": 12, "lineEnd": 14},
        {"file": "f.py", "line": 16, "lineEnd": 18},
        {"file": "f.py", "line": 5, "lineEnd": 5},
        None,
        {"file": "src/h.py", "line": 2, "lineEnd": 3},
        {"file": "f.py", "line": 12, "lineEnd": 14},
    ]
    assert out["root"] == ["/r/lisa", "/", "/r/lisa", "/r/lisa/docs", "/", "/r/my_human_code"]
    assert out["files"] == ["f.py", "g.py"]


def test_a_brief_s_root_is_the_repo_it_sits_in(doc, tmp_path):
    """The root is the git top level the brief is in, wherever in the repo it
    sits: a pane's own answer first, else /api/git/branches about the brief's
    folder, else hcRootOf's guess. Asked once per record, and the poll waits
    for it before asking about hunks."""
    chunks = "\n".join(_js_chunk(doc, h) for h in (
        "function hcRootOf(", "function hcRecord(", "function hcRooted(", "async function hcFindRoot("))
    out = _node_json(tmp_path, "hcroot.mjs", chunks + """
const asked = [];
let known = "", answer = null;
const filesPanes = { files: { repoRootOf: (p) => known } };
function demoApiOn() { return false; }
function hasCap(c) { return c === "git_ref"; }
function apiURL(u) { return u; }
function authHeaders() { return {}; }
function rejectToken() {}
async function fetch(u) { asked.push(u); return { status: 200, ok: true, json: async () => answer }; }
const run = async (path) => { const b = hcRecord(path, {}); await hcRooted(b); await hcRooted(b); return b.root; };
known = "/r/lisa";
const fromPane = await run("/r/lisa/docs/lisa.humancode");
known = ""; answer = { root: "/r/lisa", current: "main", branches: [] };
const fromRoute = await run("/r/lisa/docs/lisa.humancode");
answer = { root: null, current: null, branches: [] };
const outside = await run("/r/x/human_code/x.humancode");
console.log(JSON.stringify({ fromPane, fromRoute, outside, asked }));
""")
    assert out == {"fromPane": "/r/lisa", "fromRoute": "/r/lisa", "outside": "/r/x",
                   "asked": ["api/git/branches?path=%2Fr%2Flisa%2Fdocs",
                             "api/git/branches?path=%2Fr%2Fx%2Fhuman_code"]}
    ask = _js_chunk(doc, "async function hcAskHunks(")
    assert ask.index("await hcRooted(b);") < ask.index('fetch(apiURL("api/git/hunks")')
    assert 'hcRooted(rec).then(' in _js_chunk(doc, "async function openHumanCode(")


@pytest.mark.parametrize("at", ["pinned", "now"])
def test_a_tap_on_a_brief_line_opens_the_editor_there(doc, tmp_path, at):
    """Pinned opens the file at the brief's commit, read-only, at the line's own
    range; Now opens the file on the disk with the range carried through the
    hunks the route answered. A file deleted since opens pinned, with a toast.
    The screen's tap goes through hcTarget, which the workspace's tab shares."""
    chunk = "\n".join(_js_chunk(doc, h) for h in (
        "function hcOpenSource(", "function hcTarget(", "function hcRange(",
        "function hcRecord(", "function hcRootOf("))
    out = _node_json(tmp_path, "hctap.mjs", _human_code_vm() + chunk + f"""
const HumanCode = HC;
const calls = [];
const hcCur = hcRecord("/r/lisa/human_code/lisa.humancode", {{ commit: "cb139d1", components: [] }});
hcCur.at = {json.dumps(at)};
hcCur.stale = {{ files: {{ "f.py": {{ hunks: [[5, 5, 5, 7]] }}, "g.py": {{ gone: true }} }} }};
function joinPath(d, n) {{ return d + "/" + n; }}
function baseName(p) {{ return p.split("/").pop(); }}
function toast(t) {{ calls.push("toast " + t); }}
function hcOpenEditor(path, opts) {{ calls.push([path, opts]); }}
hcOpenSource({{ file: "f.py", start: 12, end: 14 }});
hcOpenSource({{ file: "g.py", start: 2, end: 2 }});
hcOpenSource(null);
console.log(JSON.stringify(calls));
""")
    pinned = {"ref": "cb139d1", "root": "/r/lisa"}
    gone = ["toast g.py has been deleted since cb139d1",
            ["/r/lisa/g.py", {"line": 2, "lineEnd": 2, **pinned}]]
    if at == "pinned":
        assert out == [["/r/lisa/f.py", {"line": 12, "lineEnd": 14, **pinned}],
                       ["/r/lisa/g.py", {"line": 2, "lineEnd": 2, **pinned}]]
    else:
        assert out == [["/r/lisa/f.py", {"line": 14, "lineEnd": 16}]] + gone


# ---- a brief as a tab of the explorer workspace (47-workspace.js) ----------

def _ws_inner(doc, name):
    """One function nested in makeWorkspace, by its two-space indent."""
    make = _js_chunk(doc, "function makeWorkspace(")
    for head in ("\n  async function " + name + "(", "\n  function " + name + "("):
        if head in make:
            at = make.index(head) + 1
            return make[at:make.index("\n  }\n", at) + 4]
    raise AssertionError(name)


def test_the_workspace_opens_a_brief_as_a_tab_of_its_own(doc, tmp_path):
    """wsKindOf says "humancode" for a .humancode file and nothing else;
    at a ref it is the JSON in the editor, the explorer's rule; the tab is
    filled by fillBrief; a file read at a commit is a tab of its own and
    carries no change-marks key."""
    chunks = "\n".join(_js_chunk(doc, h) for h in (
        "const FILES_MEDIA_RE", "const FILES_PDF_RE", "const FILES_MD_RE",
        "const FILES_HTML_RE", "const HC_BRIEF_RE", "function wsKindOf(",
        "function wsTabKey(", "const WS_RANK", "function wsMarksKeyState("))
    out = _node_json(tmp_path, "wskind.mjs", chunks + """
console.log(JSON.stringify({
  kinds: ["/r/human_code/r.humancode", "/r/r.HumanCode", "/r/human_code/brief.json",
          "/r/human_code/index.html", "/r/human_code/units/a.json", "/r/a.py"].map(wsKindOf),
  keys: [wsTabKey("/r/a.py", ""), wsTabKey("/r/a.py", undefined), wsTabKey("/r/a.py", "cb139d1")],
  refKey: wsMarksKeyState({ kind: "editor", marksOn: true, ref: "cb139d1" },
                          { text: "M", kind: "mod", dir: false }, true, 2).show,
}));
""")
    assert out["kinds"] == ["humancode", "humancode", "editor", "html", "editor", "editor"]
    assert out["keys"] == ["/r/a.py", "/r/a.py", "/r/a.py@cb139d1"]
    assert out["refKey"] is False
    op = _ws_inner(doc, "open")
    assert 'if (kind === "humancode" && ref) kind = "editor";' in op
    assert "const have = byPath.get(wsTabKey(path, opts && opts.ref));" in op
    assert "if (!ok && tab.fallback) return open(path, tab.fallback, opts);" in op
    assert 'if (tab.kind === "humancode") return fillBrief(tab);' in _ws_inner(doc, "fillTab")


def test_a_brief_tab_is_the_screen_s_viewer_with_the_screen_s_hooks(doc):
    """One copy of the brief's side of the app: 49-human-code.js defines the
    record, the mount options, the reads, the taps, the poll and the paint
    once, the screen calls them with its record, and the workspace's tab calls
    the same ones with its own and asks no route itself."""
    hc = (SRC / "js" / "49-human-code.js").read_text(encoding="utf-8")
    ws = (SRC / "js" / "47-workspace.js").read_text(encoding="utf-8")
    shared = ("hcIsBrief", "hcTooNew", "hcRecord", "hcMountIn", "hcViewOpts", "hcReadSource",
              "hcCommitMissing", "hcTarget", "hcAskHunks", "hcPaintInto", "hcSyncAt",
              "hcPickAt", "hcAtPair", "hcAsk", "hcRefresh")
    for name in shared:
        defs = len(re.findall(r"^(?:async )?function " + name + r"\(", doc, re.M))
        assert defs == 1, name
        assert re.search(r"^(?:async )?function " + name + r"\(", hc, re.M), name
    assert not re.search(r"^\s*(?:async )?function hc\w*\(", ws, re.M)
    for call in ("hcIsBrief(brief)", "hcTooNew(brief)", "hcRecord(tab.path, brief)",
                 "hcMountIn(host, b, (src) => briefOpen(tab, src), () => !on)",
                 "hcTarget(tab.hc.b, src)", "hcAskHunks(hc.b)", "hcPaintInto(hc.b, hc.view, hc.note)",
                 "hcAtPair(b)", 'host.querySelector(".hc header")',
                 "setInterval(() => briefPoll(tab), HC_POLL_MS)"):
        assert call in ws, call
    assert "api/git/hunks" not in ws and "HumanCode." not in ws
    for call in ("hcIsBrief(brief)", "hcTooNew(brief)", "hcRecord(path, brief)",
                 'hcMountIn($("hc-host"), hcCur, hcOpenSource,',
                 "hcTarget(hcCur, src)", "hcAskHunks(hcCur)", 'hcPaintInto(hcCur, hcView, $("hc-note"))',
                 'hcSyncAt($("hc-at"), hcCur)', "hcPickAt(hcCur, e)"):
        assert call in hc, call
    opts = _js_chunk(doc, "function hcViewOpts(")
    for key in ('theme: "host"', 'route: "state"', "refresh: () => hcRefresh(b.root)",
                "ask: (text, src) => hcAsk(text, src, beside())"):
        assert key in opts, key
    assert "footer" not in opts
    # A tap on a line opens the viewer's own source panel; the editor is the
    # panel's pencil (hcEditKey), through the host's open.
    assert "open:" not in opts
    assert 'svgIcon("i-m-pencil")' in _js_chunk(doc, "function hcEditKey(")
    # The poll is the screen's: strict capability, paced by the answer.
    poll = _js_chunk(doc, "async function hcAskHunks(")
    assert 'hasCapStrict("git_hunks")' in poll and "data.elapsed_ms" in poll
    assert ("return attached && !tab.closed && (on ? tab.group.active === tab : tab === solo);"
            in _ws_inner(doc, "briefShown"))
    # Its place is taken while it shows: before another tab covers it, before
    # a move, and before the pane narrows on a collapse (the browser's scroll
    # anchoring has moved it by then).
    act = _ws_inner(doc, "activate")
    assert act.index("if (was && was !== tab) briefKeep(was);") < act.index("g.active = tab;")
    expand = _js_chunk(doc, "function syncFilesExpand(")
    assert expand.index("if (!on && ws) ws.setOn(false);") < expand.index("sideSetFull(id, on);")
    css = (SRC / "styles.css").read_text(encoding="utf-8")
    assert ".ws-body .ws-pane .ws-hc-host > .hc,\n#screen-humancode .hc {" in css
    assert ':root[data-theme="dark"] .ws-body .ws-pane .ws-hc-host > .hc,' in css
    assert ".ws-pane .ws-hc-host > .hc { position: absolute; inset: 0; height: auto; }" in css


def test_a_tap_in_a_brief_tab_opens_beside_it(doc, tmp_path):
    """The file goes to the other group (the one the last tap used while it
    lasts); with only the brief's group, a group is made beside it first and
    taken away when the file does not become a tab there; a file already open
    elsewhere is brought forward there; one open in the brief's own group is
    moved over rather than covering the brief. Pinned's ref and the range ride
    through to the editor tab, which tints and scrolls through the editor's
    own range helpers."""
    brief_open = _ws_inner(doc, "briefOpen")
    out = _node_json(tmp_path, "wsbrief.mjs", _js_chunk(doc, "function wsBriefGroup(")
                     + _js_chunk(doc, "function wsTabKey(") + """
const log = [];
let on = true, solo = null, besides = false;
const ctx = { openBeside: async (path, opts) => { log.push(["beside", path, opts]); return besides; } };
function draftOwner() { return "o"; }
function draftAway() { return false; }
let groups, byPath, focusGroup = null, splitMakes, opened;
const mkG = (name) => ({ name, tabs: [] });
function makeSplit(dir, at) {
  log.push("split " + dir + " " + at.name);
  if (!splitMakes) return null;
  const g = mkG("new"); groups.push(g); return g;
}
function moveTab(t, g) {
  log.push("move " + t.path + " " + g.name);
  t.group.tabs.splice(t.group.tabs.indexOf(t), 1);
  t.group = g; g.tabs.push(t);
}
async function open(path, kind, opts) {
  log.push(["open", path, kind, Object.assign({}, opts, opts.group ? { group: opts.group.name } : {})]);
  if (opened && opts.group) opts.group.tabs.push({ path });
}
function unsplit() { log.push("unsplit"); groups = groups.filter((g) => g.tabs.length); }
function hcTarget(b, src) {
  return src ? { path: "/r/" + src.file, opts: src.pinned
    ? { line: 3, lineEnd: 4, ref: "cb139d1", root: "/r" } : { line: 5, lineEnd: 6 } } : null;
}
""" + brief_open + """
const res = {};
async function run(name, setup, src) {
  log.length = 0;
  const own = mkG("own"); const tab = { group: own, hc: { b: {}, edGroup: null } };
  own.tabs.push(tab);
  groups = [own]; byPath = new Map(); splitMakes = true; opened = true; focusGroup = null;
  setup(tab, own);
  await briefOpen(tab, src);
  res[name] = { log: log.slice(), edGroup: tab.hc.edGroup && tab.hc.edGroup.name,
                focus: focusGroup && focusGroup.name, groups: groups.map((g) => g.name) };
}
const have = (g, key) => { const t = { path: "/r/a.py", group: g }; g.tabs.push(t); byPath.set(key, t); };
await run("other", () => { groups.push(mkG("b")); }, { file: "a.py" });
await run("last", (t) => { const c = mkG("c"); groups.push(mkG("b"), c); t.hc.edGroup = c; }, { file: "a.py" });
await run("lastGone", (t) => { groups.push(mkG("b")); t.hc.edGroup = mkG("gone"); }, { file: "a.py" });
await run("split", () => {}, { file: "a.py", pinned: true });
await run("splitNoTab", () => { opened = false; }, { file: "a.py" });
await run("noRoom", () => { splitMakes = false; }, { file: "a.py" });
await run("openElsewhere", () => { const c = mkG("c"); groups.push(mkG("b"), c); have(c, "/r/a.py"); },
          { file: "a.py" });
await run("openHere", (t, own) => { groups.push(mkG("b")); have(own, "/r/a.py"); }, { file: "a.py" });
await run("pinnedIsItsOwnTab", () => { const c = mkG("c"); groups.push(mkG("b"), c); have(c, "/r/a.py"); },
          { file: "a.py", pinned: true });
await run("nothing", () => {}, null);
on = false;
await run("dockedOver", (t) => { solo = t; }, { file: "a.py" });
res.dockedOver.over = res.dockedOver.log[1][3].over === solo;
delete res.dockedOver.log[1][3].over;
besides = true;
await run("dockedBeside", (t) => { solo = t; }, { file: "a.py" });
console.log(JSON.stringify(res));
""")
    now = {"line": 5, "lineEnd": 6}
    pinned = {"line": 3, "lineEnd": 4, "ref": "cb139d1", "root": "/r"}
    assert out["other"]["log"] == [["open", "/r/a.py", "editor", {"group": "b", **now}]]
    assert out["other"]["edGroup"] == "b" and out["other"]["focus"] == "b"
    assert out["last"]["log"] == [["open", "/r/a.py", "editor", {"group": "c", **now}]]
    assert out["lastGone"]["log"][0][3]["group"] == "b"
    assert out["split"]["log"] == ["split side own",
                                   ["open", "/r/a.py", "editor", {"group": "new", **pinned}]]
    assert out["split"]["groups"] == ["own", "new"]
    assert out["splitNoTab"]["log"][-1] == "unsplit" and out["splitNoTab"]["groups"] == ["own"]
    assert out["noRoom"]["log"] == ["split side own"]
    assert out["openElsewhere"]["log"] == [["open", "/r/a.py", "editor", now]]
    assert out["openElsewhere"]["focus"] == "c" and out["openElsewhere"]["edGroup"] == "c"
    assert out["openHere"]["log"] == ["move /r/a.py b",
                                      ["open", "/r/a.py", "editor", {"group": "b", **now}]]
    assert out["pinnedIsItsOwnTab"]["log"] == [
        ["open", "/r/a.py", "editor", {"group": "b", **pinned}]]
    assert out["nothing"]["log"] == []
    # Docked: the column's other row, or with none over the brief.
    assert out["dockedOver"]["log"] == [["beside", "/r/a.py", now],
                                        ["open", "/r/a.py", "editor", now]]
    assert out["dockedOver"]["over"] is True
    assert out["dockedBeside"]["log"] == [["beside", "/r/a.py", now]]
    fill = _ws_inner(doc, "fillTab")
    assert 'tab.ref ? await fsReadTextAt(path, tab.ref, opts.root || "")' in fill
    assert "edRangeExt(opts.line ? { line: opts.line, lineEnd: opts.lineEnd } : null)]," in fill
    assert "edShowLine(opts.line, tab.rec.view);" in fill
    show = _ws_inner(doc, "showRange")
    assert "edRangeComp.reconfigure(edRangeField(r))" in show and "edShowLine(r.line, view);" in show
    assert "if (opts && opts.line && have.rec) showRange(have, opts);" in _ws_inner(doc, "open")


@pytest.mark.parametrize("discard", [True, False])
def test_a_brief_tab_survives_closing_a_dirty_editor_s_group_beside_it(doc, tmp_path, discard):
    """The brief in one group, a file with unsaved edits in the group beside
    it. Closing that file asks first; a yes drops the file and its group goes
    (unsplit), and the brief stays mounted and in front of its own group; a no
    changes nothing. Closing the brief afterwards stops its poll, lets its
    record go and destroys its viewer, once."""
    harness = _js_chunk(doc, "function wsDropGroup(") + """
const log = [];
const fake = (name) => ({ name, remove() { log.push("rm " + name); },
  classList: { remove() {}, add() {}, toggle() {} } });
const groupsEl = fake("groupsEl"), colSeam = fake("colSeam");
let focusGroup = null, solo = null;
function syncKeys() {}
const byPath = new Map();
const mkCol = (n) => ({ el: fake("colEl" + n), seam: fake("seam" + n), groups: [] });
const cols = [mkCol(0), mkCol(1)];
const mkGroup = (c, name) => {
  const g = { name, el: fake("gEl " + name), tabs: [], active: null, col: c };
  c.groups.push(g); return g;
};
const gB = mkGroup(cols[0], "brief"), gE = mkGroup(cols[1], "edit");
const groups = [gB, gE];
function syncGrid() { groups.length = 0; for (const c of cols) for (const g of c.groups) groups.push(g); }
function relayout() {}
function syncEmpty() {}
function syncWrap() {}
function activate(t) { t.group.active = t; }
function edDropView() { log.push("edDropView"); }
let destroyed = 0;
const intervals = [];
function clearInterval(t) { intervals.push(t); }
const mkTab = (g, path, extra) => {
  const t = Object.assign({ path, key: path, title: path, closed: false, group: g,
    chip: fake("chip " + path), body: Object.assign(fake("body " + path), { querySelector: () => null }),
    rec: null, mesh: null, marks: null, hc: null, dirty: false }, extra);
  g.tabs.push(t); g.active = t; byPath.set(t.key, t); return t;
};
const rec = { b: { dead: false }, view: { destroy() { destroyed++; } }, timer: 42 };
const brief = mkTab(gB, "/r/human_code/r.humancode", { kind: "humancode", hc: rec });
const ed = mkTab(gE, "/r/a.py", { kind: "editor", dirty: true, rec: {} });
async function appConfirm(text, o) { log.push("ask " + o.title); return ANSWER; }
function draftDiscard() { log.push("draftDiscard"); }
function draftIsQueued() { return false; }
async function draftKeep() { return false; }
function draftKept() { return false; }
""".replace("ANSWER", "true" if discard else "false") + "\n".join(
        _ws_inner(doc, n) for n in ("close", "drop", "unsplit")) + """
await close(ed);
const mid = { groups: groups.map((g) => g.name), briefClosed: brief.closed, destroyed,
              briefActive: gB.active === brief, briefHc: !!brief.hc, edClosed: ed.closed,
              log: log.slice() };
await close(brief);
console.log(JSON.stringify({ mid, end: { destroyed, intervals, dead: rec.b.dead, hc: brief.hc,
  byPath: [...byPath.keys()], groups: groups.map((g) => g.name) } }));
"""
    out = _node_json(tmp_path, "wssurvive.mjs", harness)
    mid = out["mid"]
    assert mid["log"][0] == "ask Discard your unsaved changes to /r/a.py?"
    assert mid["briefClosed"] is False and mid["destroyed"] == 0
    assert mid["briefActive"] and mid["briefHc"]
    if discard:
        assert mid["edClosed"] is True and mid["groups"] == ["brief"]
        assert "edDropView" in mid["log"] and "rm gEl edit" in mid["log"]
        # The yes is an explicit discard, so the file's draft goes with it.
        assert "draftDiscard" in mid["log"]
    else:
        assert mid["edClosed"] is False and mid["groups"] == ["brief", "edit"]
    end = out["end"]
    assert end["destroyed"] == 1 and end["intervals"] == [42] and end["dead"] is True
    assert end["hc"] is None and "/r/human_code/r.humancode" not in end["byPath"]


def test_a_human_code_folder_in_the_tree_is_named_for_its_brief(doc, tmp_path):
    """A human_code/ folder holding a .humancode file reads "Human code" with a
    page for its icon, and its name opens the brief as a tab (the first by name
    when there are several); the chevron still opens the folder, the folder
    keeps its path, and its menu is the folder's. Any other folder holding one
    keeps its name and its expand (the file row opens the brief), and a
    human_code/ folder with no brief in it, an old brief.json among them, is
    left as it is."""
    out = _node_json(tmp_path, "wsbriefin.mjs", """
function joinPath(d, n) { return d === "/" ? "/" + n : d + "/" + n; }
""" + _js_chunk(doc, "const HC_BRIEF_RE") + _js_chunk(doc, "function wsBriefIn(") + """
const B = [{ name: "lisa.humancode", type: "file" }, { name: "index.html", type: "file" }];
console.log(JSON.stringify([
  wsBriefIn("/r/human_code", B), wsBriefIn("/human_code", B),
  wsBriefIn("/r/human_code", [{ name: "z.humancode", type: "file" }, { name: "A.HUMANCODE", type: "file" }]),
  wsBriefIn("/r/docs", B), wsBriefIn("/r/my_human_code", B), wsBriefIn("/r/human_code/sub", B),
  wsBriefIn("/r/human_code", [{ name: "index.html", type: "file" }]),
  wsBriefIn("/r/human_code", [{ name: "brief.json", type: "file" }]),
  wsBriefIn("/r/human_code", [{ name: "lisa.humancode", type: "dir" }]),
  wsBriefIn("/r/human_code", null),
]));
""")
    assert out == ["/r/human_code/lisa.humancode", "/human_code/lisa.humancode",
                   "/r/human_code/A.HUMANCODE", "", "", "", "", "", "", ""]
    assert 'if (name === "human_code") findBrief(node);' in _ws_inner(doc, "makeNode")
    mark = _ws_inner(doc, "markBrief")
    assert 'node.brief ? "Human code" : node.name' in mark
    assert 'svgIcon(node.brief ? "i-text" : "i-folder")' in mark
    assert "data-path" not in mark and "node.path =" not in mark
    find = _ws_inner(doc, "findBrief")
    assert find.index("ctx.cachedListing(node.path)") < find.index("ctx.fsList(node.path)")
    assert ('if (node.el && node.name === "human_code") markBrief(node, data.entries);'
            in _ws_inner(doc, "fill"))
    ws = _js_chunk(doc, "function makeWorkspace(")
    tree = ws[ws.index('treeBody.addEventListener("click"'):]
    tree = tree[:tree.index("\n  });\n")]
    assert (tree.index('ev.target.closest(".ws-twisty")')
            < tree.index("if (node.brief) { open(node.brief); return; }")
            < tree.index("ctx.navigate(node.path);"))


def test_the_restore_card_sits_above_the_rows_outside_the_rebuilt_list(doc):
    """Above the eyebrow and #list, which every poll empties, so a box the
    user unticked stays unticked; title, note, rows, then Restore filled and
    Dismiss plain."""
    wrap = doc[doc.index('<div class="list-wrap" id="list-wrap">'):]
    assert (wrap.index('<div id="restore-card" hidden>')
            < wrap.index('<div class="eyebrow" id="list-eyebrow">Sessions</div>')
            < wrap.index('<div id="list"></div>'))
    assert ('<div class="rs-title">Restore sessions</div>\n'
            '      <div class="rs-note" id="restore-note"></div>\n'
            '      <div id="restore-rows"></div>\n'
            '      <div class="rs-keys"><button type="button" id="btn-restore">Restore</button>'
            '<button type="button" id="btn-restore-dismiss">Dismiss</button></div>') in doc
    css = (SRC / "styles.css").read_text(encoding="utf-8")
    assert "#restore-card[hidden] { display: none; }" in css
    assert "  min-height: 44px;\n" in css[css.index("#restore-card .rs-row {"):]


def test_the_restore_card_follows_the_count_on_a_strict_cap(doc):
    """The list's count drives it, the capability map's arrival re-checks it,
    a profile switch clears it, and only a server that says it has the routes
    is asked."""
    load = _js_chunk(doc, "async function loadSessions(")
    assert "    renderSessions(data.sessions || []);\n    noteRestorable(data.restorable);\n" in load
    assert "  syncPairCard();\n  syncRestoreCard();\n}" in doc
    assert "  restoreReset();\n}" in _js_chunk(doc, "function sessionsResetForProfile() {")
    sync = _js_chunk(doc, "function syncRestoreCard() {")
    assert 'needsSetup() || demoMode || !hasCapStrict("restore") ? 0 : restorableSeen' in sync
    assert "if (n === restoreShownFor) return;" in sync
    assert 'apiURL("api/restore")' in _js_chunk(doc, "async function loadRestoreCard() {")
    assert 'restorePost("api/restore", { names })' in _js_chunk(doc, "async function restoreTicked() {")
    assert 'restorePost("api/restore/dismiss", { all: true })' in _js_chunk(
        doc, "async function dismissRestore() {")


def test_hiding_the_rail_is_painted_before_the_first_frame(doc):
    """The pre-paint script and cfg read one key, and the class only acts
    inside the wide layout's query, so the phone never sees the seam or its
    tab. Hidden, only the rail's width goes: the seam keeps its gutter."""
    boot = (SRC / "boot-theme.js").read_text(encoding="utf-8")
    assert 'localStorage.getItem("pockettui_rail_hidden") === "1"' in boot
    assert 'document.documentElement.classList.add("rail-hidden");' in boot
    assert ('get railHidden() { return localStorage.getItem("pockettui_rail_hidden") === "1"; }'
            in doc)
    css = (SRC / "styles.css").read_text(encoding="utf-8")
    wide = css.index("@media (min-width: 768px) and (min-height: 500px) {\n  /* --rail-title")
    assert css.index("#rail-resize { display: none; }") < wide
    assert wide < css.index(":root.rail-hidden.main-open { --sidebar-w: 0px !important; }")
    assert wide < css.index(":root.rail-hidden.main-open #screen-list { display: none; }")
    assert "--rail-gutter: 0px" not in css
    # Nothing else puts the list away: the full-window viewer is seated past the
    # rail at the editor's level, the seam and its tab stay above both, and the
    # viewer goes with the session it was opened in.
    assert wide < css.index("#screen-term, #screen-editor, #screen-reader, #screen-humancode, #viewer {\n"
                            "    left: calc(var(--sidebar-w) + var(--rail-gutter));")
    assert "  #screen-editor, #screen-reader, #screen-humancode, #viewer { z-index: 65; }" in css
    seam = css[css.index("  #rail-resize {\n    display: block;"):]
    assert "    z-index: 66;\n" in seam[:seam.index("}")]
    assert 'if ($("viewer").classList.contains("show")) return "viewer";' in _js_chunk(doc, "function fileViewKind(")



def test_a_hidden_rail_comes_back_whenever_nothing_is_open(doc):
    """One definition of "nothing open" serves the hint and the rail: every
    rail-hidden rule needs main-open, the hint goes only with main-open, and
    the tab is not offered without it. The script keeps the class from the
    same screens the hint used to list, and the tab, its labels and the
    drag-to-reveal read the effective state rather than the stored one."""
    css = (SRC / "styles.css").read_text(encoding="utf-8")
    wide = css[css.index("@media (min-width: 768px) and (min-height: 500px) {\n  /* --rail-title"):]
    assert re.findall(r":root\.rail-hidden(?!\.main-open)", css) == []
    assert "  :root.main-open #wide-empty { display: none; }" in wide
    assert "~ #wide-empty" not in css
    assert "  :root:not(.main-open) #rail-tab { display: none; }" in wide
    sync = _js_chunk(doc, "function syncMainOpen() {")
    assert 'document.documentElement.classList.toggle("main-open", open);' in sync
    assert "syncRailTab();" in sync
    for sid in ("screen-term", "screen-files", "screen-files-2", "screen-browser", "screen-browser-2",
                "screen-editor", "screen-reader", "screen-humancode"):
        assert f'"#{sid}"' in doc[doc.index("const MAIN_OPEN = ["):doc.index("function syncMainOpen() {")]
    assert '  return cfg.railHidden && document.documentElement.classList.contains("main-open");' in doc
    assert "hidden = railAway();" in _js_chunk(doc, "function syncRailTab() {")
    assert "revealFrom = railAway() ? e.clientX : -1;" in doc
    assert "cfg.railHidden ?" not in doc

def test_the_rail_tab_on_the_seam_toggles_one_state_and_refit(doc):
    """The tab is a button inside the seam; a press on it never starts a
    resize, and its click lands in setRailHidden, which keeps cfg, the class
    and the grid in step and leaves the remembered width alone."""
    assert '<div id="rail-resize"><button id="rail-tab" type="button" aria-label="Hide the session list"' in doc
    assert "btn-rail-hide" not in doc and "btn-rail-show" not in doc and "i-m-sidebar" not in doc
    down = doc.index('const handle = $("rail-resize");')
    guard = doc.index('    if (e.target.closest("#rail-tab")) return;\n', down)
    assert guard < doc.index("    dragging = true;\n", down)
    assert 'tab.addEventListener("click", () => setRailHidden(!cfg.railHidden));' in doc
    body = _js_chunk(doc, "function setRailHidden(on) {")
    assert "  cfg.railHidden = on;\n" in body
    assert '  document.documentElement.classList.toggle("rail-hidden", on);\n' in body
    assert "  refit(0);\n" in body
    assert "railW" not in body and "pockettui_sidebar_w" not in body
    tab = _js_chunk(doc, "function syncRailTab() {")
    assert '.item[data-name]:not(.selected) .state.waiting' in tab
    assert '"Show the session list, a session needs input"' in tab
