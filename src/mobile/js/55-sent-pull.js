// ============================================================
// Pulling up the sent files' sheet
// ============================================================
// The bar and its sheet (53-sent-files.js) are one thing at two sizes: a swipe
// up that starts anywhere on the bar brings the sheet up under the finger, and
// one down on the sheet, on its head or on its list while that is at the top,
// puts it back into the bar. Sideways stays the scrolling of whatever is there.
// The terminal keeps its size until the finger is gone.

// The touch that is a pull, or may turn out to be one: `up` its way, `by` how
// far along it, of `h`, the sheet's height.
let sentPull = null;

// Whether a touch that has moved so far is a pull, null while it is too early
// to say.
function sentPulls(up, dx, dy) {
  if (Math.hypot(dx, dy) < 8) return null;
  return Math.abs(dy) > Math.abs(dx) && (dy < 0) === up;
}

// Whether one let go there, moving at `v` px/ms its way, goes through: a flick
// does, and one that got `far`.
function sentPulled(by, v, far) {
  return v > 0.4 ? by > 24 : by > far && v > -0.4;
}

function sentPullBegin(g) {
  if (g.up) {
    sentSheetFill();
    $("sent-list").scrollTop = 0;
    sentPlace();
  }
  g.on = true;
  g.h = $("sheet-sent").offsetHeight;
  // The wide layout's is a dialog in the middle, which does not slide.
  g.follow = !isWideLayout();
  if (!g.follow) return;
  $("sheet-sent").classList.add("pull");
  $("sheet-scrim").classList.add("pull");
  $("sheet-scrim").classList.toggle("over-bar", filesKeyAsking);
}

function sentPullTo(g) {
  if (!g.follow) return;
  const left = g.up ? g.h - g.by : g.by;
  $("sheet-sent").style.setProperty("--pull", left + "px");
  $("sheet-scrim").style.setProperty("--pull", 1 - left / g.h);
}

// Off the finger: from where it was left the two go to whichever state comes
// next by their own transitions.
function sentPullEnd() {
  const g = sentPull;
  sentPull = null;
  // What came while the finger was down (sentSync), once its click is over too.
  if (g && g.stale) setTimeout(() => { if (sentSheetOn() && !sentPull) sentSheetFill(); }, 350);
  if (!g || !g.on) return null;
  for (const id of ["sheet-sent", "sheet-scrim"]) $(id).classList.remove("pull");
  return g;
}

(function bindSentPull() {
  const move = (e) => {
    const g = sentPull;
    if (!g) return;
    const t = e.touches[0], dx = t.clientX - g.x, dy = t.clientY - g.y;
    if (!g.on) {
      const is = sentPulls(g.up, dx, dy);
      if (is === null) return;
      if (!is) { sentPullEnd(); return; }
      sentPullBegin(g);
    }
    // From the first move on, or the list under the finger would scroll too.
    if (e.cancelable) e.preventDefault();
    const by = Math.min(g.h, Math.max(0, g.up ? -dy : dy)), now = Date.now();
    if (now > g.at) { g.v = (by - g.by) / (now - g.at); g.at = now; }
    g.by = by;
    sentPullTo(g);
  };
  const end = (e) => {
    const g = sentPullEnd();
    if (!g) return;
    // A finger that stopped before it was lifted has no speed left.
    const v = Date.now() - g.at > 80 ? 0 : g.v;
    if (e.type === "touchend" && sentPulled(g.by, v, g.h / 3)) {
      if (g.up) sentSheetOpen(true); else sentSheetMin();
    }
  };
  for (const [node, up] of [[$("sent-bar"), true], [$("sheet-sent"), false]]) {
    node.addEventListener("touchstart", (e) => {
      if (sentPull) { end(e); return; }   // a second finger: back to where it was
      const list = $("sent-list");
      if (e.touches.length !== 1 || sentSheetOn() === up) return;
      if (!up && list.contains(e.target) && list.scrollTop > 0) return;
      const t = e.touches[0];
      sentPull = { up, x: t.clientX, y: t.clientY, on: false, by: 0, v: 0, at: Date.now() };
    }, { passive: true });
    node.addEventListener("touchmove", move, { passive: false });
    node.addEventListener("touchend", end, { passive: true });
    node.addEventListener("touchcancel", end, { passive: true });
  }
})();
