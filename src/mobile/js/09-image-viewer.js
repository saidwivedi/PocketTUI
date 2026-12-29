// ============================================================
// Image viewer zoom / pan
// ============================================================
// The page viewport is locked, so pinch-zoom is implemented here: the image
// carries transform: translate(x, y) scale(s) about its own centre, and every
// gesture is expressed as "keep the point under the fingers under the fingers".
// One call per <img>, the overlay's and each picture tab's of the workspace
// (47-workspace.js), each with a zoom of its own. Answers reset(), back to the
// fit size, zoomed(), and endedAt(), when its last gesture ended.
function bindZoom(img, doubleTap = true) {
  const MIN_SCALE = 1, MAX_SCALE = 6, TAP_SCALE = 2.5;
  let zoomScale = 1, zoomX = 0, zoomY = 0;
  // A pinch, a pan or a double-tap can end with a click the browser synthesizes
  // on the overlay, which would otherwise read as a dismiss. A latch would be
  // wrong: a multi-touch gesture emits no click at all, so the latch would
  // survive to eat the next real one. Stamping the gesture's end and ignoring
  // clicks just after it suppresses exactly the synthesized click and nothing
  // else.
  let gestureEndedAt = 0;
  let start = null;          // gesture anchor: scale/translate and touch geometry at touchstart
  let moved = false;         // any travel at all disqualifies this touch from being a tap
  let lastTapAt = 0, lastTapX = 0, lastTapY = 0;

  function apply() {
    img.style.transform = `translate(${zoomX}px, ${zoomY}px) scale(${zoomScale})`;
  }

  // At rest the image is letterboxed inside the overlay; panning is bounded by
  // how much of it actually overflows the box, so an edge always stays in view.
  function clamp() {
    // offsetWidth/Height are the layout (untransformed) box, so they stay put
    // while the transform is mid-gesture.
    const baseW = img.offsetWidth, baseH = img.offsetHeight;
    const maxX = Math.max(0, baseW * (zoomScale - 1) / 2);
    const maxY = Math.max(0, baseH * (zoomScale - 1) / 2);
    zoomX = Math.min(maxX, Math.max(-maxX, zoomX));
    zoomY = Math.min(maxY, Math.max(-maxY, zoomY));
  }

  // The image's centre with the current transform undone. Scaling happens about
  // the centre, so the painted rect's centre is just the rest centre plus the
  // translate; this is the fixed frame every gesture is measured against.
  function restCentre() {
    const r = img.getBoundingClientRect();
    return { x: r.left + r.width / 2 - zoomX, y: r.top + r.height / 2 - zoomY };
  }

  // Point under (cx, cy) expressed in the image's own unscaled coordinates:
  // a point p is painted at restCentre + translate + p * scale.
  function localPoint(cx, cy) {
    const c = restCentre();
    return { x: (cx - c.x - zoomX) / zoomScale, y: (cy - c.y - zoomY) / zoomScale };
  }

  function zoomAbout(cx, cy, scale) {
    const next = Math.min(MAX_SCALE, Math.max(MIN_SCALE, scale));
    const c = restCentre();
    const p = localPoint(cx, cy);
    // Solve translate so that p maps back to (cx, cy) at the new scale.
    zoomX = cx - c.x - p.x * next;
    zoomY = cy - c.y - p.y * next;
    zoomScale = next;
    clamp();
    apply();
  }

  function midpoint(touches) {
    return {
      x: (touches[0].clientX + touches[1].clientX) / 2,
      y: (touches[0].clientY + touches[1].clientY) / 2,
      d: Math.hypot(touches[0].clientX - touches[1].clientX,
                    touches[0].clientY - touches[1].clientY),
    };
  }

  img.addEventListener("touchstart", (e) => {
    img.style.transition = "";
    if (e.touches.length === 2) {
      const m = midpoint(e.touches);
      // Anchor in local space once, at gesture start: re-reading it every move
      // would chase the transform the pinch itself is producing.
      const p = localPoint(m.x, m.y);
      start = { kind: "pinch", d: m.d, mx: m.x, my: m.y, px: p.x, py: p.y,
                s: zoomScale, x: zoomX, y: zoomY };
      moved = true;
      gestureEndedAt = Date.now();
      e.preventDefault();
    } else if (e.touches.length === 1) {
      const t = e.touches[0];
      start = { kind: "pan", cx: t.clientX, cy: t.clientY, x: zoomX, y: zoomY };
      moved = false;
    }
  }, { passive: false });

  img.addEventListener("touchmove", (e) => {
    if (!start) return;
    if (start.kind === "pinch" && e.touches.length === 2) {
      const m = midpoint(e.touches);
      const next = Math.min(MAX_SCALE, Math.max(MIN_SCALE, start.s * (m.d / start.d)));
      // Put the anchor back under the (possibly drifted) finger midpoint, so a
      // pinch that also slides pans along with it.
      const c = restCentre();
      zoomX = m.x - c.x - start.px * next;
      zoomY = m.y - c.y - start.py * next;
      zoomScale = next;
      clamp();
      apply();
      e.preventDefault();
    } else if (start.kind === "pan" && e.touches.length === 1) {
      const t = e.touches[0];
      const dx = t.clientX - start.cx, dy = t.clientY - start.cy;
      if (!moved && Math.hypot(dx, dy) > 8) moved = true;
      // At fit size there is nothing to pan, and swallowing the drag would make
      // tap-outside-to-dismiss feel sticky.
      if (zoomScale <= MIN_SCALE) return;
      zoomX = start.x + dx;
      zoomY = start.y + dy;
      clamp();
      apply();
      if (moved) { gestureEndedAt = Date.now(); e.preventDefault(); }
    }
  }, { passive: false });

  // Fit <-> TAP_SCALE about the point double tapped (`doubleTap`) or double
  // clicked. This is the one transition worth
  // easing; every other change tracks a finger and must be immediate.
  function toggleZoom(cx, cy) {
    gestureEndedAt = Date.now();
    img.style.transition = "transform 180ms ease-out";
    if (zoomScale > MIN_SCALE) {
      zoomScale = 1; zoomX = 0; zoomY = 0;
      apply();
    } else {
      zoomAbout(cx, cy, TAP_SCALE);
    }
  }

  img.addEventListener("touchend", (e) => {
    if (start && start.kind === "pan" && !moved && e.changedTouches.length === 1) {
      const t = e.changedTouches[0];
      const now = Date.now();
      if (doubleTap && now - lastTapAt < 300 && Math.hypot(t.clientX - lastTapX, t.clientY - lastTapY) < 40) {
        lastTapAt = 0;
        toggleZoom(t.clientX, t.clientY);
      } else {
        lastTapAt = now; lastTapX = t.clientX; lastTapY = t.clientY;
      }
    }
    // A finger lifting out of a pinch leaves the other one down; treat what
    // remains as a fresh gesture rather than resuming the stale anchor.
    if (e.touches.length === 1) {
      const t = e.touches[0];
      start = { kind: "pan", cx: t.clientX, cy: t.clientY, x: zoomX, y: zoomY };
      moved = true;
    } else if (e.touches.length === 0) {
      if (moved) gestureEndedAt = Date.now();
      start = null;
    }
  }, { passive: false });

  img.addEventListener("touchcancel", () => { start = null; }, { passive: true });

  // Desktop equivalent of the double-tap. A touch double-tap also synthesizes a
  // dblclick, which would undo the toggle the touch handler just did or do what
  // it is not to, so only act on a genuine mouse one (a synthesized dblclick
  // lands within the suppression window the touch toggle or the tap stamped).
  img.addEventListener("dblclick", (e) => {
    if (Date.now() - gestureEndedAt < 350) return;
    if (!doubleTap && Date.now() - lastTapAt < 350) return;
    toggleZoom(e.clientX, e.clientY);
  });

  return {
    reset() {
      zoomScale = 1; zoomX = 0; zoomY = 0;
      img.style.transition = "";
      img.style.transform = "";
    },
    // A pinch out that ends just short of the fit counts as there.
    zoomed: () => zoomScale > 1.05,
    endedAt: () => gestureEndedAt,
  };
}
// The viewer's: a double tap is two taps there, which page (54-sent-paging.js),
// and that paging also brings the element along, so each is bound as it comes.
const viewerZoom = (() => {
  const now = () => {
    const img = $("viewer-img");
    return img.zoom || (img.zoom = bindZoom(img, false));
  };
  return { reset: () => now().reset(), zoomed: () => now().zoomed(), endedAt: () => now().endedAt() };
})();

// A hardware keyboard's Escape puts the overlay away, and it does it by calling
// hideImage() — which is the close button's own handler, not a second teardown
// beside it. The overlay pushes no history entry (its back is whatever screen it
// opened over), so there is nothing here to unwind: one function is the whole
// close, and the key and the button share it rather than drift apart. It stands
// aside whenever something sits above the overlay — a sheet or a confirm is the
// top thing to dismiss and answers Escape itself, and a focused field is owed the
// key too. The terminal's own textarea is the one exception: the viewer opens
// over a live terminal with it still focused, which is exactly the case this is
// for. No media query and no pointer-type gate, for the reason the explorer's
// Escape gives: a phone keyboard never sends the key at all, and an iPad with one
// is who this is for.
// On capture, and stopping the event there: xterm reads keydown off its textarea
// and never consults defaultPrevented, so letting this one bubble would close the
// overlay and send an ESC into the shell underneath it in the same press.
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  if (!$("viewer").classList.contains("show")) return;
  if ($("sheet-scrim").classList.contains("show")) return;
  if (document.activeElement !== termInput() && typingFocus()) return;
  e.preventDefault();
  e.stopPropagation();
  hideImage();
}, true);

// The single choke point for every source of input — xterm's onData, the key bar
// and the physical-keyboard handler all arrive here, so the demo only has to
// intercept this one function to receive all of them.
function send(data) {
  // Enter is a moment the shell's cwd can move, so the docked explorer asks
  // just after one rather than waiting for its tick (28-file-explorer.js).
  if (typeof data === "string" && data.indexOf("\r") !== -1) scheduleCwdAfterEnter();
  if (demoMode) { demoInput(data); return; }
  if (sock && sock.readyState === WebSocket.OPEN) sock.send(data);
}
// The size the server was last told about, which now gates the frame itself as
// well as the probe: refit() runs on every viewport tick and on every keystroke
// that grows the compose box, and a resize frame carrying the size tmux is
// already at is work for both ends and news for neither. Zeroed wherever a
// socket is built, so a reconnect at the same size still states it. Separate
// from rzLastRows, which only moves while the debug log is on.
let rzSentRows = 0, rzSentCols = 0;
// `force` is the new socket's case: a connection that has just opened has been
// told nothing, whatever the one before it heard.
function sendResize(force) {
  if (!term || !sock || sock.readyState !== WebSocket.OPEN) return;
  const moved = term.rows !== rzSentRows || term.cols !== rzSentCols;
  // Nothing said means nothing to watch for either: the watchdog below is
  // waiting on tmux's answer to a frame that was never sent.
  if (!force && !moved) return;
  sock.send(JSON.stringify({ type: "resize", cols: term.cols, rows: term.rows, token: cfg.token, dev: cfg.devname }));
  // A size tmux has not seen before always makes it repaint, so a socket that
  // answers a real resize with nothing at all is the half-dead one.
  if (moved) {
    rzSentRows = term.rows;
    rzSentCols = term.cols;
    probeSocket("resize");
  }
  rzWatchStart();
}
// Debug only: what tmux sends back in the seconds after a resize. A grid that
// grew and shows stale rows at the bottom is either a repaint that never came
// or one the renderer dropped, and the byte count with the deepest row the
// repaint addressed tells those apart.
let rzWatch = null;
let rzLastRows = 0;
function rzWatchStart() {
  if (!dbgOn) return;
  if (term.rows === rzLastRows) return;
  rzLastRows = term.rows;
  rzWatch = { rows: term.rows, bytes: 0, maxrow: 0, chunks: 0 };
  setTimeout(() => {
    if (!rzWatch) return;
    dbg("post-resize", "rows=" + rzWatch.rows, "chunks=" + rzWatch.chunks,
        "bytes=" + rzWatch.bytes, "maxrow=" + rzWatch.maxrow);
    rzWatch = null;
  }, 2500);
}
function rzWatchFeed(bytes) {
  if (!rzWatch) return;
  rzWatch.chunks++;
  rzWatch.bytes += bytes.length;
  try {
    const text = new TextDecoder().decode(bytes);
    const re = /\x1b\[(\d+);\d*H/g;
    let m;
    while ((m = re.exec(text)) !== null) {
      const row = parseInt(m[1], 10);
      if (row > rzWatch.maxrow) rzWatch.maxrow = row;
    }
  } catch (e) {}
}
// Set when a hidden report could not be sent; cleared once one has been.
let missedHidden = false;
// Whether this client is on screen. The server holds this device's Web Push
// (and the ntfy topic) while it is — the badges are the in-app
// signal — and resumes the moment hidden arrives or the socket dies.
function sendVisibility(visible) {
  if (!sock || sock.readyState !== WebSocket.OPEN) {
    // The report never reached the server. A *hidden* that goes missing is the
    // one that matters: the server keeps this device's last known visibility
    // across the linger, so without it the reconnect's visible=true is
    // true→true, no edge, and the window is never claimed back — the phone
    // comes out of a pocket to a laptop-sized screen. Remember the miss and
    // replay it on the next open (see onopen).
    if (!visible) missedHidden = true;
    return;
  }
  sock.send(JSON.stringify({ type: "visibility", visible: !!visible }));
  if (!visible) missedHidden = false;
}

// What the row count the terminal just fitted itself to was measured against.
// A fit that comes out short — the bottom rows missing after the iOS keyboard
// is dismissed — is only diagnosable from the numbers the phone itself saw, so
// they go out through dbg(), which costs nothing while debug is off.
function dbgFit() {
  const host = $("term-host");
  const scr = $("screen-term");
  let cell = "-";
  try {
    const h = term._core && term._core._renderService &&
              term._core._renderService.dimensions.css.cell.height;
    if (h) cell = Math.round(h * 10) / 10;
  } catch (e) {}
  const vv = window.visualViewport
    ? Math.round(window.visualViewport.height) : "-";
  dbg("fit", "rows=" + term.rows, "cols=" + term.cols,
      "host=" + Math.round(host.clientHeight), "cell=" + cell,
      "inner=" + window.innerHeight, "vv=" + vv,
      "scr=" + (scr.style.height || "auto"), "top=" + (scr.style.top || "0"));
  // Where the grid actually sits on screen, not just how tall it was told to
  // be: a fit can be right while the page is panned or the fixed layer is
  // misplaced, and only the rects say so. Emitted only while debugging.
  try {
    const r = el => { const b = el.getBoundingClientRect();
                      return Math.round(b.top) + ".." + Math.round(b.bottom); };
    const screen = host.querySelector(".xterm-screen");
    const bar = $("keybar");
    dbg("geom", "scr=" + r(scr), "host=" + r(host),
        "grid=" + (screen ? r(screen) : "-"), "bar=" + (bar ? r(bar) : "-"),
        "scrollY=" + Math.round(window.scrollY),
        "vvtop=" + (window.visualViewport ? Math.round(window.visualViewport.offsetTop) : "-"),
        "vvpage=" + (window.visualViewport ? Math.round(window.visualViewport.pageTop) : "-"));
    // What xterm holds in its bottom rows, against what the screen shows and
    // what tmux's pane holds: three views that agree when nothing is wrong.
    const buf = term.buffer.active;
    const tail = [];
    for (let i = Math.max(0, term.rows - 4); i < term.rows; i++) {
      const line = buf.getLine(buf.viewportY + i);
      tail.push(i + ":" + (line ? line.translateToString(true).slice(0, 28) : "?"));
    }
    dbg("tail", "ybase=" + buf.viewportY + "/" + buf.baseY, tail.join(" | "));
  } catch (e) {}
}

let fitTimer = null;
function refit(delay=60) {
  clearTimeout(fitTimer);
  fitTimer = setTimeout(() => {
    if (!term || !$("screen-term").classList.contains("active")) return;
    sentRoom();
    try { fitAddon.fit(); } catch (e) {}
    dbgFit();
    sendResize();
  }, delay);
}

// The demo rides the normal terminal path — same xterm, same key bar, same back
// gesture — with the socket swapped out for the fake shell below.
const DEMO_SESSION = "__demo__";
// Set when the app is opened at ?demo=1; see the boot block for why the intent
// outlives the URL. Cleared on the way out of the demo.
const DEMO_INTENT = "pockettui_demo_intent";

// `name` is one of the unpaired list's invented sessions (renderDemoSessions,
// 06-session-list.js); /demo opens the demo's own.
function openDemo(name) {
  demoMode = true;
  syncReportEntry();
  // The globe key is offered in the demo, whose browser pane is its own.
  syncBrowseCap();
  syncFilesKey();
  openTerminal(name || DEMO_SESSION);
}

// ============================================================
// Per-session file views
// ============================================================
// A reader or an editor opened from a terminal belongs to that terminal's
// session, and so does the pane beside it — the docked explorer or the git
// changes, whichever holds the slot (26-side-pane.js). Switching sessions from
// the rail puts the whole lot away — buffer, caret, undo history, the folder it
// was opened from, the pane itself — and brings back whatever the session that
// was tapped had put away itself. A session that put away nothing comes up full
// width: a pane opened in one session is open in that session and nowhere else.
// Held in memory only, bar the one line a reload restores (cfg.sidePane, read
// at the bottom of 37-git-diff.js): a reload drops a stashed view exactly as it
// drops an open one.
//
// A view is two things, and both have to be put away together: the screens'
// own state (edStash / readerStash / filesStash own their halves) and the
// history entries it pushed. The entries are spent before the switch, in the
// one coalesced go(-n) btn-files-term already relies on, and pushed again on
// the way back — so back unwinds a restored view exactly as it would have
// unwound one that never left.
//
// The map only ever holds sessions that are *off* screen: an entry is made
// when the rail leaves a session, and dropped the moment that session is
// opened again. So a view can never be closed normally while it is also
// stashed, and nothing has to clean up after closeEditor or closeReader.
const fileViews = new Map();

// The switch waiting on the go(-n) above: the single popstate it lands as is
// what resumes it (see the popstate handler below).
let pendingSwitch = null;

// The key is a session name, and a name outlives the session that wore it: a
// killed one is free for the next `tmux new`, and a rename hands it over on the
// spot. Either way the view has to move with the session rather than stay with
// the name, or a brand-new session opens onto a dead one's buffer. The list is
// where both are known, so it says so through these three (06-session-list.js)
// rather than reaching into the map.
function dropFileView(name) {
  releaseFileView(fileViews.get(name));
  fileViews.delete(name);
}

// What a view holds beyond its record: the browser's frames stay parked in the
// document with their pages running (browserStash, 42-browser.js), and so do the
// viewer's PDF (viewerStash) and the workspace's (its detach), so a view that
// is dropped rather than restored lets them go.
function releaseFileView(view) {
  if (!view) return;
  if (view.editor) draftReleaseParked(view.editor.rec);
  browserRelease(view.browser);
  browserRelease(view.browser2);
  viewerRelease(view.viewer);
  for (const f of [view.files, view.files2]) if (f && f.ws) f.ws.destroy();
}

function renameFileView(from, to) {
  if (!fileViews.has(from)) return;
  fileViews.set(to, fileViews.get(from));
  fileViews.delete(from);
}

// Sessions the server no longer lists are gone however they went — killed from
// another device, or from tmux itself — so their views go too. Called from the
// list's own prune of per-session state, off the same fresh payload: only a
// listing that actually arrived is allowed to declare anything missing.
function keepFileViews(names) {
  for (const name of fileViews.keys()) {
    if (!names.has(name)) dropFileView(name);
  }
}

// Every stash at once, for a switch to another computer: the sessions they were
// put away for are on the machine being left, and a name that happens to repeat
// over there is a different session entirely.
function dropAllFileViews() {
  for (const view of fileViews.values()) releaseFileView(view);
  fileViews.clear();
}

// Which file view is holding the pane, or null for none. The explorer on its
// own is not one — it carries nothing the user would lose, and it closes.
function fileViewKind() {
  if ($("screen-editor").classList.contains("active")) return "editor";
  if ($("screen-reader").classList.contains("active")) return "reader";
  if ($("screen-humancode").classList.contains("active")) return "humancode";
  // The overlay in either shape: full window on the wide layout it sits beside
  // the rail like the editor does, so a rail tap can leave it on screen and it
  // has to go with the session it was opened in. A phone switching sessions
  // never has one up at all.
  if ($("viewer").classList.contains("show")) return "viewer";
  return null;
}

function stashFileView(session, kind) {
  // The browsing underneath is read before the screen above it is taken down,
  // and goes into the same entry: coming back to a file view that had lost its
  // folder would be half a restore. A null kind is the pane on its own — there
  // the folder is the whole view, and it is worth keeping because the pane
  // comes back with the session. With no explorer in any shape there is no
  // folder to keep, and an entry with one would restore a pane nobody opened.
  const view = {};
  // Which rows the column held and which way up, read before any of them is
  // given back: each pane below stashes its own half, and the order they are
  // stacked in is the column's own and would otherwise be gone with them
  // (sideOrder, 26-side-pane.js).
  if (sideRows.length) view.side = sideRows.slice();
  if (kind || filesAnyOpen()) {
    // Both listings, each under its own name, with the files docked in them
    // (28-file-explorer.js).
    view.files = filesStash("files");
    view.files2 = filesStash("files#2");
  }
  if (kind === "editor") view.editor = edStash();
  else if (kind === "reader") view.reader = readerStash();
  else if (kind === "viewer") view.viewer = viewerStash();
  // The brief whatever the kind: under an editor opened over it
  // (49-human-code.js) it is not on screen, and it goes rather than being kept.
  const brief = hcStash();
  if (brief) view.humancode = brief;
  // The pane goes down with the session it belongs to, both halves of it: the
  // slot is given back here (diffSetOpen, and filesTeardown's own sideDrop) and
  // the record above is the whole of what puts it up again. Which of the two
  // diff panes were up goes in by name, since the column can hold both and
  // putting one back in the other's place is not the column that was left.
  const diffs = diffOpenIds();
  if (diffs.length) {
    view.diffs = diffs;
    for (const id of diffs) diffSetOpen(false, id);
  }
  // The third thing that can hold it, and the only one that carries state
  // worth more than a re-fetch: the page on screen and the way back through
  // the ones before it. Both strips, each under its own name, since the column
  // can hold two of them and a restore that did not know which was which would
  // put one back in the other's row (42-browser.js). A closed strip that still
  // holds pages goes in too, as a record that restores without opening.
  if (browserAnyOpen() || browserAnyHeld()) {
    view.browser = browserStash("browser");
    view.browser2 = browserStash("browser#2");
    // Both strips are in the entry by now, so both panes can let their tabs go:
    // what is left is one empty tab each, and the next session's globe opens on
    // that rather than on this session's pages. Their frames stay in the
    // document, hidden, for the entry to take back.
    browserTeardown(true);
  }
  filesTeardown();
  fileViews.set(session, view);
}

function restoreFileView(session) {
  const view = fileViews.get(session);
  fileViews.delete(session);
  // A record a reload left behind names the rows rather than carrying them:
  // nothing was ever stashed, so each pane opens the way opening it by hand
  // does — the changes of this session's repo, the explorer at its cwd, the
  // browser on the tabs that record does carry, each off its own half of it
  // (sideBootOpen, 26-side-pane.js). Which way up they end is not decided here:
  // the explorer's open is a round trip away and hands that promise back, so the
  // column is put in the recorded order once whatever was asked for is in it.
  if (view.boot) {
    if (!isWideLayout()) return;
    const pending = [];
    for (const id of view.boot) {
      pending.push(sideBootOpen(id, view.bootPanes ? view.bootPanes[id] : null));
    }
    Promise.all(pending).then(() => sideOrder(view.boot));
    return;
  }
  if (view.files || view.files2) {
    filesRestore(view.files, view.files2);
    // Every entry the view owned, in the order it was pushed and in the shape
    // its own push site uses: openExplorer's, one per level navigated into
    // (navigateDir's), then the single one the reader and the editor share.
    // Nothing reads these back — the unwind goes by filesStack and the screen
    // classes — but the count is what back spends, and it has to be exact. A
    // docked pane pushed none of its own, so it gets none back, and a copy is
    // always docked.
    if (view.files && !view.files.docked) {
      history.pushState({ files: true }, "", location.href);
      for (const path of view.files.stack.slice(1)) {
        history.pushState({ files: true, path: path }, "", location.href);
      }
    }
  }
  // The other thing that can hold a row, back in it against this session's
  // repo — diffSetOpen's own poll asks for it. Each pane that was up, under the
  // name it was up as; what each was showing is its own and never left it.
  if (view.diffs) for (const id of view.diffs) diffSetOpen(true, id);
  if (view.browser || view.browser2) browserRestore(view.browser, view.browser2);
  // Every row that was put away is back by now, stacked in the order the
  // restores above happen to run in rather than the order it was left in.
  if (view.side) sideOrder(view.side);
  if (view.humancode) {
    history.pushState({ humancode: true }, "", location.href);
    hcRestore(view.humancode);
  }
  if (view.viewer) { viewerRestore(view.viewer); return; }
  if (!view.editor && !view.reader) return;
  history.pushState(view.editor ? { editor: true } : { reader: true }, "", location.href);
  if (view.editor) edRestore(view.editor);
  else readerRestore(view.reader);
}

// The session whose tmux client initialised the terminal now on screen, or
// null when the terminal carries nothing — it has just been reset, or it is a
// brand-new xterm from a page load. Only a terminal that still holds what tmux
// set on this client (alternate screen, mouse tracking, bracketed paste,
// application cursor keys) may adopt that client back, so this is what connect()
// declares to the server: equal to the session being connected to means adopting
// is valid, anything else asks for a fresh attach and tmux initialises us again.
let termCarries = null;

// Every reset goes through here: the modes tmux believes it set on this client
// are gone with it, so the terminal no longer carries that client.
function resetTerm() {
  term.reset();
  termCarries = null;
}

// `resumed` marks the second half of a switch that had a file view to put away
// first: its entries are spent and history already sits on the terminal's own.
function openTerminal(name, resumed) {
  // Only the set's size is ever sent; the names stay on this device.
  if (!demoMode) usageSeen.add(name);
  // A rail tap while a switch is still spending entries retargets that switch
  // rather than starting a second one on top of it.
  if (pendingSwitch && !resumed) { pendingSwitch.name = name; return; }
  // Wide layouts reach here from the always-visible rail, possibly with the
  // explorer, reader or editor holding the main pane. Phone flows never arrive
  // with any of them up (the list is hidden behind them), so the isWideLayout()
  // gate keeps the deep-link edge cases exactly as they were.
  if (isWideLayout() && !resumed) {
    const kind = fileViewKind();
    // A full-screen view opened from a terminal is that session's own: put it
    // away rather than tearing it down, spend the entries it owns, and finish
    // the switch when their pop lands. Nothing is discarded, so nothing is
    // asked.
    if (kind && filesFullOrigin() === "screen-term" && currentSession) {
      // Tapping the row that is already open: the pane is this session's, and
      // so is the view on it. There is nothing to switch away from — and a
      // stash made here would be one for a session that is on screen, which
      // is the one thing the map must never hold.
      if (name === currentSession) return;
      pendingSwitch = { name: name, from: currentSession };
      // One more where the editor is over the brief, each on an entry of its own.
      // The viewer is an overlay over the listing and owns none: only the
      // listing's are spent.
      history.go(-(filesEntryCount() + (kind === "viewer" ? 0 : 1) + hcCoveredEntries()));
      return;
    }
    // The viewer full window over the terminal, from a tapped link, is that
    // terminal's view too, and is put away under the rule above. It owns no
    // entry, so there is nothing to spend and no pop to wait for: it goes into
    // the stash here, the docked pane's way, and the switch carries on.
    if (kind === "viewer" && currentSession
        && $("screen-term").classList.contains("active")) {
      if (name === currentSession) return;
      stashFileView(currentSession, kind);
    }
    // A full-screen view opened from the session list belongs to no session —
    // there is no terminal under it to come back to — so it closes on the
    // spot, with a dirty buffer getting the same say its own back gives it.
    if (kind === "reader") closeReader();
    // Still up only when no stash above took it.
    if ($("viewer").classList.contains("show")) hideImage();
    if ($("screen-editor").classList.contains("active")) {
      // A waiting save still going into the store: the switch is made
      // again once the editor may go (edMayLeave).
      const ok = edMayLeave((yes) => {
        if (!yes || !$("screen-editor").classList.contains("active")) return;
        closeEditor();
        openTerminal(name, resumed);
      });
      if (!ok) return;
      closeEditor();
    }
    // After the editor, which brings back a brief it was opened over.
    if ($("screen-humancode").classList.contains("active")) closeHumanCode();
    // The docked explorer is the terminal's own pane rather than a screen over
    // it, and the pane is the leaving session's: the folder and the claim on
    // the slot both go into that session's stash, and the tapped session
    // arrives to whatever it had itself — its own pane, restored at the end of
    // this function, or none and a full-width terminal. With no session to keep
    // it for, the folder is simply dropped.
    if (filesAnyDocked()) {
      if (name !== currentSession) {
        closePathEdit();
        // The file the pane is showing goes into the record with the folder
        // (filesStash): both are this session's view of it.
        if (currentSession) stashFileView(currentSession, kind);
        // No session to keep it for, so it is dropped rather than stashed.
        else filesTeardown();
      }
    } else if (filesFullScreen()) {
      // Not arriving via back — no pop happened — so the address field (if
      // open) just closes and the screen follows.
      closePathEdit();
      closeExplorer();
    }
    // The diff pane holds the same slot under the same rule, and reaches here
    // with no screen of its own to have been dealt with above — the branches
    // that stash it have already closed it, so this is the case where it was
    // the only thing the leaving session had open.
    if (diffAnyOpen() && name !== currentSession) {
      if (currentSession) stashFileView(currentSession, null);
      else for (const id of diffOpenIds()) diffSetOpen(false, id);
    }
    // The browser pane is the third thing that can hold that slot, and docked
    // it reaches here under the diff's rule. Full screen it is over the rail
    // rather than beside it, and closes where the full-screen explorer above
    // closes — there is no terminal under it that the page belongs to.
    // Closed, it still holds the session's last pages, and those are stashed
    // the same way, so the tapped session does not open on them.
    if (browserAnyOpen() && name !== currentSession) {
      if (browserAnyDocked() && currentSession) stashFileView(currentSession, null);
      else browserTeardown();
    } else if (browserAnyHeld() && name !== currentSession && currentSession) {
      stashFileView(currentSession, null);
    }
    // Every pane is down by now, but one the leaving session closed while it
    // filled the main area kept that expand, and the tapped session's first
    // dock would open filling it. The tapped session's own records put theirs
    // back (restoreFileView).
    if (currentSession && name !== currentSession) {
      for (const id of Object.keys(sideInst)) sideSetExpanded(id, false);
    }
  }
  // Whether this open is a switch inside an already-open terminal pane —
  // only the rail makes that possible; read before the classes move below.
  const wasOpen = $("screen-term").classList.contains("active");
  // Retire anything still open from a previous session, so socketLive() below
  // can never see a stale socket and skip the connect for this one.
  clearTimeout(retryTimer);
  // Leaving this view on purpose, so the server hears it the way it hears a
  // lock: the PTY lingers either way, and only a recorded hidden makes the
  // reopen's visible read as an edge and claim the window back. Without it,
  // switching away and straight back inside the linger window is true→true and
  // the terminal comes up at whatever size the other client left it.
  sendVisibility(false);
  sockGen++;
  cancelCoast();
  cancelTermSelection();
  // A find is a find in this session's buffer, and the buffer is about to be
  // reset out from under it.
  closeSearch();
  if (sock) { sock.onclose = null; try { sock.close(); } catch (e) {} sock = null; }
  currentSession = name;
  retries = 0;
  hideConnBanner();  // a banner left up by the previous session is stale here
  // The pane comes forward for every switch that reaches here — whatever was
  // over it has been put away or closed above. A view this session put away
  // itself takes it back at the end, once the terminal underneath is its own.
  $("screen-list").classList.remove("active");
  $("screen-term").classList.add("active");
  syncChrome();
  ensureTerm();
  // On touch the composer is furniture rather than a mode, so it is up before
  // the first fit rather than after the first tap: xterm counts its rows against
  // a box the strip is already taking its share of. Quiet — opening a session
  // must not raise a keyboard.
  if (touchOnly()) setCompose(true, true);
  // The sent-file bar is the session's own, and takes rows too.
  sentOpened(name);
  // The screen comes on view here, so its keyboard geometry is decided now
  // rather than at the next viewport event: a keyboard already up, or a pin
  // left over from a previous visit, must not wait for one.
  applyViewport();
  // A reset terminal holds none of the modes tmux set on the client it last
  // showed, so the connect below asks for a fresh attach rather than adopting
  // a PTY still lingering from a moment ago — tmux initialises this terminal
  // from scratch, alternate screen and all.
  resetTerm();
  $("demo-badge").classList.toggle("show", demoMode);
  // Whether the strip's mic is offered depends on this session: the demo has no
  // backend to transcribe against.
  recSyncMic();
  // One history entry per terminal visit, not per session viewed: a rail
  // switch replaces the entry, so back still means "close the pane" however
  // many sessions were clicked through. A resumed switch replaces too, and for
  // the same reason read from the other end: spending the view's entries has
  // just travelled back onto the pane's own, which is exactly the entry a rail
  // switch is entitled to overwrite. wasOpen is never true on the phone
  // outside the deep-link edge, and the gate keeps that edge on the old push.
  if (resumed || (wasOpen && isWideLayout())) {
    history.replaceState({ term: name }, "", location.href);
  } else {
    history.pushState({ term: name }, "", location.href);
  }
  markSelectedSession();
  clearUnread(name);   // opening is what marks a session read
  // Whatever this session had put away when the rail last left it — the pane
  // beside the terminal, and any view on top of that — back over the terminal
  // it was opened over, which is live again underneath it. A session with
  // nothing put away opens full width: the pane that was on screen a moment ago
  // was the other session's, and went away with it.
  if (fileViews.has(name)) restoreFileView(name);
  requestAnimationFrame(() => {
    if (demoMode) {
      // Fit before the banner is written: demoStart() wraps its prose to
      // term.cols, and refit()'s timer would otherwise land after it, leaving
      // the text broken for the pre-fit width and re-wrapped by xterm.
      try { fitAddon.fit(); } catch (e) {}
      demoStart();
      term.focus();
    } else {
      refit(0);
      connect();
    }
  });
}

function closeTerminal(skipReload) {
  clearTimeout(retryTimer);
  let fromURL = false;
  try {
    fromURL = sessionStorage.getItem(DEMO_INTENT) === "1";
    sessionStorage.removeItem(DEMO_INTENT);
  } catch (e) {}
  // A demo opened from /demo has no app behind it — the setup sheet would be a
  // dead end for someone who only came to look. Leave for the landing page
  // instead, replacing the current entry so back from there exits the site
  // rather than bouncing into the demo again. Both exits land here with the
  // terminal's pushed entry already resolved: popstate has popped it, the edge
  // swipe never pushed a second one, so there is nothing left to unwind first.
  if (fromURL) { location.replace("/"); return; }
  demoStop();
  // The pane beside the terminal is this session's own, and the session list is
  // not it: the slot goes back here, into the session's own record, so the list
  // is never left holding a pane and reopening this session — and only this
  // session — brings it up again.
  if (currentSession && (filesAnyDocked() || diffAnyOpen())) {
    // Nothing is discarded by a stash, so nothing is asked.
    stashFileView(currentSession, null);
  }
  currentSession = null;
  sentShut();
  // Same as the session switch above: an intentional close is a hidden, or
  // reopening within the linger window claims nothing.
  sendVisibility(false);
  // Bump the generation so any close still in flight is treated as superseded.
  sockGen++;
  cancelCoast();
  cancelTermSelection();
  if (sock) { sock.onclose = null; sock.close(); sock = null; }
  $("screen-term").classList.remove("active");
  $("screen-list").classList.add("active");
  syncChrome();
  markSelectedSession();
  releaseMods();
  // Leaving with the strip open would carry its keyboard onto the session list.
  setCompose(false);
  closeSearch();
  // A rejected pairing code reloads into the same 401; the caller shows the
  // setup sheet itself, so skip the doomed round-trip.
  if (skipReload) return;
  // A shell update that arrived mid-session reloads now, back on the list —
  // the reload refetches everything, so the list request would be wasted.
  if (applyPendingSwReload()) return;
  loadSessions();
}

// Single-flight: the server's attach uses `tmux attach -d`, which detaches
// whoever is already there. So a second socket for the same session does not
// just duplicate work — it kicks the first one, whose close handler reconnects
// and kicks the second, and the terminal flaps until the timing happens to
// settle. Exactly one socket may be in flight per session, and only the newest
// generation is allowed to react to a close.
let sockGen = 0;

function socketLive() {
  return sock && (sock.readyState === WebSocket.CONNECTING ||
                  sock.readyState === WebSocket.OPEN);
}

// The forced drop, the way a session switch forces one: retire the generation
// so the zombie's late events are ignored, close it without letting its close
// schedule a backoff, and open a fresh socket now. While the server's PTY is
// still lingering this comes back through the adopt path — screen, scrollback
// and terminal modes all kept. A socket that has already gone is nothing to
// close, so this is also the plain "connect now" path.
function dropSocket(why) {
  const ws = sock;
  dbg("ws dead", why, "gen=" + sockGen);
  sockGen++;
  if (ws) {
    ws.onclose = null;
    try { ws.close(); } catch (e) {}
  }
  sock = null;
  retries = 0;
  connect();
}

// Liveness the readyState cannot speak for. iOS hands a resumed PWA back a
// socket that still reads OPEN over a connection that is dead or half-dead:
// the resize this client sends on resume even reaches the server, but tmux's
// repaint never comes back, so the rows the terminal just grew by stay blank
// until the socket admits it is closed half a minute later. So ask the server
// to say something, and if nothing at all arrives, reconnect on our own terms.
let probeTimer = null;
function probeSocket(why) {
  // Only where the server has said it knows the frame. One that has not would
  // type it into the shell — token and all — instead of answering it, and
  // probing is a pure gain that every server before it did without.
  if (!hasCapStrict("ping")) return;
  if (!sock || sock.readyState !== WebSocket.OPEN) return;
  if (probeTimer) return;   // one already in flight answers for this socket
  const ws = sock, gen = sockGen;
  try {
    ws.send(JSON.stringify({ type: "ping", token: cfg.token, dev: cfg.devname }));
  } catch (e) { return; }
  probeTimer = setTimeout(() => {
    probeTimer = null;
    if (ws !== sock || gen !== sockGen) return;   // superseded meanwhile
    // Off screen this client holds its reconnects on purpose (see
    // scheduleReconnect); the resume probes again on the way back.
    if (document.hidden) return;
    dropSocket(why);
  }, 2500);
}
// Any traffic at all proves the socket carries, so a probe never outlives the
// frame that answers it — nor the socket it was sent on.
function probeCancel() { clearTimeout(probeTimer); probeTimer = null; }

function connect() {
  if (!currentSession || demoMode) return;   // the demo has no machine to reach
  // Already connecting or connected to this session — nothing to do.
  if (socketLive()) return;
  clearTimeout(retryTimer);
  probeCancel();
  const gen = ++sockGen;
  // Whether this terminal still carries the tmux client the server may be
  // holding for us: only then is adopting it right, and the server adopts
  // nothing without hearing so.
  const fresh = termCarries !== currentSession;
  const ws = new WebSocket(wsURL("ws/attach/" + encodeURIComponent(currentSession)
                                 + (fresh ? "?fresh=1" : "")));
  ws.binaryType = "arraybuffer";
  sock = ws;
  // This connection has heard no geometry, whatever the last one was told, so
  // the size onopen states below is a change again.
  rzSentRows = rzSentCols = 0;
  // Whether this connection has painted its first screenful. The old screen is
  // kept up during the connect (no blind reset — see scheduleReconnect), so the
  // first frame of the new connection is what wipes it: a replay control frame
  // when the server sends one, otherwise the first binary attach output. An
  // "adopted" frame says the wipe must not happen at all.
  let painted = false;
  // Whether the server handed this connection the tmux client the terminal
  // already carries. A connection that attached instead is about to be
  // initialised by tmux, and its first output is what makes the terminal carry
  // that client — see the binary path below.
  let adoptedConn = false;

  ws.onopen = () => {
    dbg("ws open", "gen=" + gen, fresh ? "fresh" : "carrying");
    if (gen !== sockGen) { try { ws.close(); } catch (e) {} return; }
    retries = 0;
    hideConnBanner();
    noteActiveVerdict(null);
    // Size first, so tmux paints straight into the phone's geometry. Forced:
    // a new socket knows nothing about what the terminal measures.
    sendResize(true);
    // A hidden that never made it out (the socket was already gone when the
    // screen locked) is replayed here, immediately ahead of the current state:
    // the server needs the False to be on record for the True to read as the
    // hidden→visible edge that claims the window back.
    if (missedHidden && document.visibilityState === "visible") sendVisibility(false);
    sendVisibility(document.visibilityState === "visible");
    term.focus();
    // The computer answers again: saves that were waiting for it go out.
    draftKick();
  };
  ws.onmessage = (ev) => {
    if (gen !== sockGen) return;
    // Liveness is proven by traffic, not by pong in particular: a repaint is
    // just as good an answer, and it is the one that arrives first when the
    // socket was carrying all along.
    probeCancel();
    if (typeof ev.data === "string") {
      // Server→client text frames are JSON control messages; binary frames
      // stay raw PTY bytes. Anything unparseable falls through to the
      // terminal, which is what every text frame used to do.
      if (ev.data.startsWith("{")) {
        let ctl = null;
        try { ctl = JSON.parse(ev.data); } catch (e) {}
        // The probe's own answer, and nothing more: the cancel above has
        // already taken what it was worth.
        if (ctl && ctl.type === "pong") return;
        // This reconnect took over the tmux client the dropped socket left
        // behind — which the server only does for a terminal that said it
        // still carries that client. tmux saw no detach and will not
        // re-initialise us: the modes it turned on once — alternate screen,
        // mouse tracking, bracketed paste, application cursor keys — exist
        // only in this terminal, and a reset would drop them while tmux went
        // on believing they were set (dead scroll until the next fresh
        // attach). Keep the screen exactly as it is; the server's
        // refresh-client repaint is on its way to bring the visible rows up to
        // date.
        if (ctl && ctl.type === "adopted") {
          dbg("ws adopted");
          adoptedConn = true;
          painted = true;
          return;
        }
        if (ctl && ctl.type === "replay") {
          dbg("ws replay", "lines=" + String(ctl.data || "").split("\n").length);
          // Scrollback from before the disconnect (and what arrived during
          // it). Paint it from the top, then park the cursor on the bottom row
          // and push the replayed tail up out of the viewport — tmux's repaint
          // addresses the screen absolutely, so it must land on blank rows
          // rather than over the history tail.
          resetTerm();
          let data = ctl.data || "";
          if (!data.endsWith("\r\n")) data += "\r\n";
          term.write(data);
          const n = Math.min(data.split("\n").length, term.rows);
          term.write("\x1b[" + term.rows + ";1H" + "\r\n".repeat(n));
          painted = true;
          return;
        }
        // The pane watcher saying this session is waiting on a prompt (or that
        // it stopped waiting). Nothing here renders it any more: the session
        // row's badge and the notification are the signal, so it drops like
        // an unknown frame.
        if (ctl && ctl.type === "prompt") return;
        // Files Claude Code sent in this session (53-sent-files.js).
        if (ctl && ctl.type === "sent") { sentFrame(ctl.sends); return; }
        // A control frame this build does not know — a newer server's. Writing
        // raw JSON into the grid helps nobody; drop it.
        if (ctl) return;
      }
      term.write(ev.data);
      return;
    }
    // First attach output with no replay before it (fresh session, alt-screen
    // TUI, old server): the reset that used to happen before the connect
    // happens here instead, so the stale screen survives the retry wait.
    if (!painted) { resetTerm(); painted = true; }
    // Output from a client tmux initialised for this terminal: from here on the
    // terminal holds that client's modes, so an in-page reconnect with no reset
    // in between (the iOS zombie socket) may adopt it back.
    if (!adoptedConn) termCarries = currentSession;
    const bytes = new Uint8Array(ev.data);
    rzWatchFeed(bytes);
    term.write(bytes);
  };
  ws.onerror = () => { dbg("ws error", "gen=" + gen); };
  ws.onclose = (ev) => {
    dbg("ws close", "code=" + ev.code, "gen=" + gen);
    // A superseded socket's close must never trigger a reconnect.
    if (gen !== sockGen) return;
    sock = null;
    probeCancel();
    // Nothing is listening for wheel reports until the reattach repaints, and a
    // coast still running would resume scrolling a screen the user never flicked.
    cancelCoast();
    if (!currentSession) return;
    if (ev.code === 4401) {
      closeTerminal(true);
      rejectToken();
      return;
    }
    // Any other application close code is the server refusing this session for
    // good — 4404 means the tmux session no longer exists. Reconnecting would
    // retry forever against an answer that will not change, so leave for the
    // list the same way the back gesture does.
    if (ev.code >= 4000 && ev.code < 5000) {
      toast(ev.code === 4404 ? "Session no longer exists" : "Session closed by the server");
      closeTerminal();
      return;
    }
    scheduleReconnect();
  };
}

// Persistent cousin of the "Reconnecting…" toast, for when the backend looks
// genuinely unreachable rather than momentarily away. The retry loop keeps
// running underneath it; it comes down on the first successful open.
function showConnBanner() { $("conn-banner").classList.add("show"); }
function hideConnBanner() { $("conn-banner").classList.remove("show"); }

// The same banner with a verdict in it: the title on the first line, the why
// underneath. No command here — the banner belongs to a screen the user is
// reading output on, and the list card is where a command to type is offered.
function renderConnBanner(v) {
  noteActiveVerdict(v.kind);
  $("conn-banner").querySelector(".msg").textContent = v.title;
  $("conn-banner-hint").textContent = v.hint || "";
  showConnBanner();
}

$("btn-conn-retry").addEventListener("click", () => {
  // Impatience resets the backoff, so the follow-up attempts come fast again.
  retries = 0;
  clearTimeout(retryTimer);
  connect();
});
$("btn-conn-sessions").addEventListener("click", () => closeTerminal());

// The device's own network dropping and coming back. Offline is a verdict no
// retry improves on, so the loop stops and says so; online restarts it at once
// rather than sitting out a five-second backoff that was set while it was down.
window.addEventListener("offline", () => {
  if (demoMode) return;   // the demo has no machine to reach
  clearTimeout(retryTimer);
  const v = classifyFailure(null, null, null);
  if (currentSession) renderConnBanner(v);
  else { renderListError(v); $("list-error").style.display = "block"; }
});
window.addEventListener("online", () => {
  if (demoMode) return;
  retries = 0;
  if (currentSession) connect();
  else loadSessions(false, true);
});

function scheduleReconnect() {
  // Nothing to reconnect *to* while the app is off screen: the socket would be
  // killed again within seconds, and every attempt that did land is churn the
  // server has to absorb. The visibilitychange handler below kicks connect()
  // on the way back, which puts the reconnect and this device's visible report
  // in the same moment — which is what claims the window for the phone the
  // user has just picked up.
  if (document.hidden) return;
  // Off the network entirely: retrying cannot help, and the loop would burn
  // the backoff out to its cap before the device is back. The "online"
  // listener below restarts it the moment it is.
  if (netOffline()) {
    clearTimeout(retryTimer);
    renderConnBanner(classifyFailure(null, null, null));
    return;
  }
  usageReconnects += 1;
  retries += 1;
  // 0.5s → 5s, capped; only nag once it's clearly not transient.
  const delay = Math.min(500 * Math.pow(1.7, retries - 1), 5000);
  // From the third straight failure, ask the computer which way it is failing
  // and say so (classifyDrop, 40-profiles.js): the "Reconnecting…" toast when
  // it answers fine, the banner with the reason when it does not, the banner
  // regardless from six on. Fire and forget: the retry below is not waiting on
  // the answer, and the happy path never gets this far.
  if (retries === 3 || retries >= 6) classifyDrop(retries);
  clearTimeout(retryTimer);
  // No term.reset() here: the new connection's first frame (replay or attach
  // repaint) does the wiping, so the screen stays readable through the wait.
  retryTimer = setTimeout(() => {
    if (!currentSession) return;
    connect();
  }, delay);
}

window.addEventListener("popstate", (e) => {
  // The pop a rail switch was waiting on: the file view's entries are spent, so
  // history now sits on the terminal's own and the switch can finish.
  //
  // That pop is wholly the switch's, and saying so is load-bearing rather than
  // tidy. The switch can end with the tapped session's own view restored — the
  // very screens the explorer's handler answers for, back up before it runs
  // (this file's listener is registered first, so it is still ahead of it) —
  // and it would read this pop as a back out of the editor it has just been
  // handed, confirm over an unsaved buffer and close it again. Nothing else
  // listens for popstate, so cutting the rest of them off costs nothing.
  if (pendingSwitch) {
    e.stopImmediatePropagation();
    const p = pendingSwitch;
    pendingSwitch = null;
    stashFileView(p.from, fileViewKind());
    openTerminal(p.name, true);
    return;
  }
  // The sent files' sheet and pop-up pushed nothing, so the pop spent the
  // terminal's entry, which goes back.
  if (sentBack()) {
    e.stopImmediatePropagation();
    history.pushState({ term: currentSession }, "", location.href);
    return;
  }
  // A full-screen editor or reader leaves the terminal .active underneath, so
  // "a terminal is on screen" no longer means "this pop is the terminal's":
  // those two answer their own pop, in the explorer's handler. A docked file
  // owns no entry at all, so the pop is the terminal's after all and the pane
  // goes down with the session, file and folder together.
  if ($("screen-editor").classList.contains("active")) return;
  if ($("screen-reader").classList.contains("active")) return;
  if ($("screen-humancode").classList.contains("active")) return;
  if ($("screen-term").classList.contains("active")) closeTerminal();
});

// The badge is the demo's own way out; the back gesture and popstate reach the
// same closeTerminal(), which is what clears demoMode.
$("demo-badge").addEventListener("click", () => history.back());

// When the app went off screen, so the return can tell a glance at another app
// from a real background stint. Both the visibility report below and pagehide
// set it, because a standalone PWA on iOS backgrounds through either one.
let hiddenAt = 0;
// The stint past which the connection is presumed gone rather than probed.
const RESUME_DROP_MS = 5000;

// A backgrounded PWA gets its socket killed; wake it back up on return.
// iOS fires this on launch and on every return to the foreground, so it must not
// open a second socket alongside a healthy one — CONNECTING counts as healthy.
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState !== "visible") return;
  // Spent on the way back in: iOS also fires this visible→visible on launch,
  // and that must not be charged the last stint's time off screen.
  const hiddenFor = hiddenAt ? Date.now() - hiddenAt : 0;
  hiddenAt = 0;
  if (!currentSession) return;
  // The demo's screen is ours, not a repaint from tmux: resetting it would wipe
  // the transcript, and there is nothing to reconnect to.
  if (demoMode) { refit(); return; }
  // readyState is not evidence here — this is exactly where iOS hands back a
  // socket that reads open over a connection that no longer carries.
  if (socketLive()) {
    // Past a few seconds off screen iOS has killed the connection essentially
    // every time, so probing it first only holds the stale pre-background
    // screen up for the probe's timeout before the very same reconnect runs.
    // Guessing wrong costs one redundant trip down the adopt path ending in
    // the repaint the probe would have produced anyway, so the guess is worth
    // making. Longer than the server's linger and there is no session left to
    // adopt: that comes back as a fresh attach with a replay frame, which is
    // what a resume did before any of this. A socket still CONNECTING is a
    // reconnect already in flight with nothing to drop, so it keeps the probe.
    if (hiddenFor >= RESUME_DROP_MS && sock.readyState === WebSocket.OPEN) {
      dropSocket("resume");
      refit();
      return;
    }
    probeSocket("resume");
    refit();
    return;
  }
  retries = 0;
  // No reset — the reconnect's first frame replaces the screen; see connect().
  connect();
});

// The push gate's other half: every foreground/background flip goes to the
// server (a fresh connection reports in its onopen instead). pagehide fires
// where a backgrounding standalone PWA's visibilitychange does not on iOS —
// see the voice-capture note — and forcing hidden there is safe: a wrong
// "hidden" costs one redundant notification, a wrong "visible" swallows
// real ones.
document.addEventListener("visibilitychange", () => {
  const visible = document.visibilityState === "visible";
  if (!visible) hiddenAt = Date.now();
  sendVisibility(visible);
});
window.addEventListener("pagehide", () => {
  hiddenAt = Date.now();
  sendVisibility(false);
});

