// ============================================================
// Paging through the sent files
// ============================================================
// The pictures and videos Claude sent are looked through in the viewer: one
// opened from the bar or from its sheet has the others before and after it, in
// the bar's order. A swipe, a tap on an outer third, the arrow keys and, beside
// a real pointer, the two chevrons go to the next. It is one opening however
// many were looked at: nothing here touches the history, and the viewer closes
// to where it was opened.
//
// viewerPager (08-links.js) is the set on show: the files, `at`, the place of
// the one on screen, and `side`, by direction, what is known of its two
// neighbours. Those are asked about as a tap asks (sentWhere), and loaded once
// the one on screen is. A file from elsewhere has no pager and none of this.
const PAGER_MS = 220;
const PAGER_TAP_MS = 300;     // bindZoom's double tap, which a tap on a picture waits out
const PAGER_CONTROLS = 72;    // px along a video's bottom edge where its timeline is dragged

// The set `x` is opened in. A model is turned by dragging, so it is alone.
function sentPager(x) {
  let items = sentKind(x.f.path) !== "media" ? [x]
    : sentStripFiles(sentList()).filter((y) => sentKind(y.f.path) === "media");
  let at = items.findIndex((y) => sentId(y) === sentId(x));
  if (at === -1) { items = [x]; at = 0; }
  return { items, at };
}

function pagerStart(p) {
  viewerPager = p;
  Object.assign(p, { side: {}, loads: new Map(), run: 0, dx: 0, shown: false, swiped: 0,
                     anims: [], done: null, cover: null, tap: null, found: null });
  pagerLook(p);
  pagerSync();
}

function pagerStop() {
  const p = viewerPager;
  if (!p) return;
  viewerPager = null;
  p.run++;
  p.done = null;
  clearTimeout(p.tap);
  for (const a of p.anims) a.cancel();
  for (const dir of [1, -1]) pagerDropSide(p, dir);
  pagerUncover(p);
  for (const l of p.loads.values()) pagerUnload(l);
  p.loads.clear();
  pagerRest();
  pagerSync();
}

function pagerSync() {
  const p = viewerPager, n = p ? p.items.length : 0;
  $("viewer").classList.toggle("paged", n > 1);
  if (n < 2) return;
  $("viewer-count").textContent = (p.at + 1) + " / " + n;
  $("btn-viewer-prev").disabled = p.at === 0;
  $("btn-viewer-next").disabled = p.at === n - 1;
}

// ---- the neighbours ------------------------------------------------------------

function pagerLook(p) {
  const run = ++p.run;
  p.found = pagerFind(p, run).then(() => pagerFill(p));
}

// Where the file on each side is. One that is gone leaves the set, and the one
// behind it is asked about.
async function pagerFind(p, run) {
  for (;;) {
    const want = [1, -1].filter((dir) => !p.side[dir] && p.items[p.at + dir]);
    if (!want.length) return;
    const files = want.map((dir) => p.items[p.at + dir]);
    const at = await sentWhere(files, "media");
    if (p !== viewerPager || run !== p.run) return;
    want.forEach((dir, n) => {
      if (at[n].state !== "gone") { p.side[dir] = { path: at[n].path }; return; }
      const i = p.items.indexOf(files[n]);
      p.items.splice(i, 1);
      if (i < p.at) p.at--;
      sentAt.set(sentId(files[n]), at[n]);
    });
    if (at.some((a) => a.state === "gone")) { sentSync(); pagerSync(); }
  }
}

// The one on screen has loaded: the picture that slid in may go from over it,
// and its neighbours' turn has come.
function pagerShown() {
  const p = viewerPager;
  if (!p) return;
  p.shown = true;
  const over = p.cover;
  if (over) {
    const off = () => { if (p.cover === over) pagerUncover(p); };
    if (viewerKind(viewerPath) === "image") $("viewer-img").decode().then(off, off);
    else off();
  }
  pagerFill(p);
}

function pagerFill(p) {
  if (p !== viewerPager || !p.shown) return;
  for (const dir of [1, -1]) {
    const side = p.side[dir];
    if (!side || side.asked) continue;
    side.asked = true;
    pagerLoad(p, side.path).then((url) => {
      if (url && p === viewerPager && p.side[dir] === side) pagerMount(p, dir, side, url);
    });
  }
}

function pagerMount(p, dir, side, url) {
  const video = viewerKind(side.path) === "video";
  const media = video ? el("video", { playsinline: "", preload: "metadata" }) : el("img", { alt: "" });
  media.muted = true;
  media.addEventListener(video ? "loadedmetadata" : "load", () => { side.ready = true; }, { once: true });
  media.src = url;
  side.box = el("div", { class: "viewer-side" }, media);
  side.box.style.translate = pagerAt(dir, p.dx);
  $("viewer").insertBefore(side.box, $("viewer").firstChild);
}

// The file's address, once: a picture's bytes in memory, since a second <img>
// would otherwise fetch them again (they are served no-store), and for a video
// a signed link. "" when it could not be had, which leaves it to the viewer.
function pagerLoad(p, path) {
  let l = p.loads.get(path);
  if (l) return l.got;
  l = { ctrl: new AbortController(), url: "" };
  p.loads.set(path, l);
  l.got = (async () => {
    try {
      if (viewerKind(path) === "video") {
        const h = { path };
        if (await pdfMint(h) === "ok") l.url = h.url;
      } else {
        const r = await fetch(apiURL("api/file?path=" + encodeURIComponent(path)),
                              { cache: "no-store", headers: authHeaders(), signal: l.ctrl.signal });
        const b = r.ok ? await r.blob() : null;
        if (b && !l.ctrl.signal.aborted) l.url = URL.createObjectURL(b);
      }
    } catch (e) {}
    if (!l.url && p.loads.get(path) === l) p.loads.delete(path);
    return l.url;
  })();
  return l.got;
}

function pagerUnload(l) {
  l.ctrl.abort();
  if (l.url.startsWith("blob:")) URL.revokeObjectURL(l.url);
}

// All but the one on screen and its neighbours let go of.
function pagerTrim(p) {
  const keep = [viewerPath, ...[1, -1].map((dir) => p.side[dir] && p.side[dir].path)];
  for (const [path, l] of p.loads) {
    if (!keep.includes(path)) { pagerUnload(l); p.loads.delete(path); }
  }
}

function pagerDropBox(box) {
  if (!box) return;
  dropSrc(box.firstChild);
  box.remove();
}
function pagerDropSide(p, dir) {
  if (p.side[dir]) pagerDropBox(p.side[dir].box);
  p.side[dir] = null;
}
function pagerUncover(p) {
  pagerDropBox(p.cover);
  p.cover = null;
}

// ---- moving --------------------------------------------------------------------
// By the translate property, which leaves `transform` to the zoom (bindZoom).

function pagerAt(dir, dx) { return "calc(" + dir * 100 + "% + " + dx + "px)"; }

// What moves together: the one on screen and the neighbours there are.
function pagerParts(p) {
  const main = $(viewerKind(viewerPath) === "video" ? "viewer-video" : "viewer-img");
  const parts = [{ node: main, dir: 0 }];
  for (const dir of [1, -1]) {
    if (p.side[dir] && p.side[dir].box) parts.push({ node: p.side[dir].box, dir });
  }
  return parts;
}

function pagerRest() {
  for (const id of ["viewer-img", "viewer-video"]) $(id).style.translate = "";
}

function pagerPut(p, dx) {
  p.dx = dx;
  for (const { node, dir } of pagerParts(p)) node.style.translate = pagerAt(dir, dx);
}

function pagerGlide(p, to, ms, done) {
  const from = p.dx;
  for (const a of p.anims) a.cancel();
  pagerPut(p, to);
  p.done = done;
  if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) { pagerSettle(p); return; }
  p.anims = pagerParts(p).map(({ node, dir }) => node.animate(
    [{ translate: pagerAt(dir, from) }, { translate: pagerAt(dir, to) }],
    { duration: ms, easing: "cubic-bezier(0.2, 0.7, 0.3, 1)" }));
  p.anims[0].onfinish = () => pagerSettle(p);
}

// Whatever is moving is there now.
function pagerSettle(p) {
  for (const a of p.anims) a.cancel();
  p.anims = [];
  const done = p.done;
  p.done = null;
  if (done) done();
}

// To the next (1) or the previous (-1) from wherever the finger left it. Asked
// for faster than the files are found, each waits for the one before it.
async function pagerStep(dir) {
  const p = viewerPager;
  if (!p || p.items.length < 2) return;
  clearTimeout(p.tap);
  for (;;) {
    pagerSettle(p);
    if (p.side[dir]) break;
    if (!p.items[p.at + dir]) { pagerSpring(p, dir); return; }
    await p.found;
    if (p !== viewerPager) return;
  }
  pagerGlide(p, -dir * $("viewer").clientWidth, PAGER_MS, () => pagerLand(p, dir));
}

// No more that way.
function pagerSpring(p, dir) {
  const back = () => pagerGlide(p, 0, PAGER_MS, null);
  if (p.dx) back(); else pagerGlide(p, -dir * 24, 110, back);
}

function pagerLand(p, dir) {
  const next = p.side[dir], left = viewerPath;
  pagerUncover(p);
  pagerDropSide(p, -dir);
  p.side = { [-dir]: { path: left } };
  p.at += dir;
  p.dx = 0;
  p.shown = false;
  pagerRest();
  // It stays over the viewer's own element until that has the picture too.
  if (next.ready) { next.box.style.translate = ""; p.cover = next.box; }
  else pagerDropBox(next.box);
  showImage(next.path, p);
  if (left === next.path) pagerShown();   // sent again unchanged: nothing loads
  pagerTrim(p);
  pagerLook(p);
  pagerSync();
}

// ---- the ways to ask for it ----------------------------------------------------

// A click on the viewer that is the pager's. On a touch screen the outer thirds
// page, while a picture is not zoomed in; the middle, and a mouse, keep what a
// click has always done. A video keeps every tap on itself, for its controls.
function pagerTapped(e) {
  const p = viewerPager;
  if (!p) return false;
  if (Date.now() - p.swiped < 350) return true;
  if (p.items.length < 2 || !touchOnly() || viewerZoom.zoomed() || e.target === $("viewer-video")) return false;
  const r = $("viewer").getBoundingClientRect(), third = (e.clientX - r.left) / r.width * 3;
  const dir = third < 1 ? -1 : third > 2 ? 1 : 0;
  if (!dir) return false;
  if (e.target !== $("viewer-img")) { pagerStep(dir); return true; }
  // On the picture it may be the first half of a double tap.
  const at = Date.now();
  clearTimeout(p.tap);
  p.tap = setTimeout(() => {
    if (p === viewerPager && viewerZoom.endedAt() < at) pagerStep(dir);
  }, PAGER_TAP_MS);
  return true;
}

// What a touch that has just moved is: "back" from the screen's left edge, a
// "page", or null, which leaves it to whatever else has it.
function pagerDrag(g, dx, dy) {
  if (Math.abs(dx) <= Math.abs(dy)) return null;
  if (g.edge) return dx > 0 ? "back" : null;
  return g.pages ? "page" : null;
}

// Whether a drag let go at `dx`, moving at `v` px/ms, goes to the next one.
function pagerFar(dx, v, width) {
  return Math.abs(dx) > width * 0.2 || (Math.abs(dx) > 24 && Math.abs(v) > 0.4 && v * dx > 0);
}

(function bindPager() {
  const viewer = $("viewer");
  let g = null;   // the touch that may be a drag of ours

  // Capture: a second finger has to find the picture at rest before bindZoom
  // measures it.
  viewer.addEventListener("touchstart", (e) => {
    const p = viewerPager;
    if (g && g.kind === "page") { pagerSettle(p); pagerPut(p, 0); p.swiped = Date.now(); }
    g = null;
    // Fullscreen is the video's own.
    if (!p || e.touches.length !== 1 || document.fullscreenElement || viewerZoom.zoomed()) return;
    if (e.target.closest("button")) return;
    const t = e.touches[0], r = viewer.getBoundingClientRect();
    // Both edges are the system's: back, and on Android that from either side.
    const edge = t.clientX <= EDGE_ZONE;
    const pages = p.items.length > 1 && t.clientX < window.innerWidth - EDGE_ZONE
      && !(e.target === $("viewer-video")
           && t.clientY > e.target.getBoundingClientRect().bottom - PAGER_CONTROLS);
    if (edge || pages) {
      g = { p, edge, pages, kind: "", x: t.clientX, y: t.clientY, dx: 0, v: 0, at: Date.now(), w: r.width };
    }
  }, { passive: true, capture: true });

  viewer.addEventListener("touchmove", (e) => {
    if (!g || g.p !== viewerPager) return;
    const t = e.touches[0], dx = t.clientX - g.x, dy = t.clientY - g.y;
    if (!g.kind) {
      if (Math.hypot(dx, dy) < 8) return;
      g.kind = pagerDrag(g, dx, dy);
      if (!g.kind) { g = null; return; }
      if (g.kind === "page") {
        clearTimeout(g.p.tap);
        pagerSettle(g.p);
        pagerUncover(g.p);
      }
    }
    // The system's own back swipe would leave as well (attachEdgeSwipe).
    if (e.cancelable) e.preventDefault();
    const now = Date.now();
    if (now > g.at) { g.v = (dx - g.dx) / (now - g.at); g.at = now; }
    g.dx = dx;
    if (g.kind === "page") pagerPut(g.p, g.p.items[g.p.at + (dx < 0 ? 1 : -1)] ? dx : dx * 0.3);
  }, { passive: false });

  const end = (e) => {
    const was = g;
    g = null;
    if (!was || !was.kind || was.p !== viewerPager) return;
    was.p.swiped = Date.now();
    const kept = e.type === "touchend";
    if (was.kind === "back") { if (kept && was.dx >= EDGE_TRIGGER) hideImage(); return; }
    // A finger that stopped before it was lifted has no speed left.
    const v = Date.now() - was.at > 80 ? 0 : was.v;
    if (kept && pagerFar(was.dx, v, was.w)) pagerStep(was.dx < 0 ? 1 : -1);
    else pagerGlide(was.p, 0, PAGER_MS, null);
  };
  viewer.addEventListener("touchend", end, { passive: true });
  viewer.addEventListener("touchcancel", end, { passive: true });

  $("btn-viewer-prev").addEventListener("click", () => pagerStep(-1));
  $("btn-viewer-next").addEventListener("click", () => pagerStep(1));

  // On capture and stopped there, for the viewer's Escape's reason: the
  // terminal underneath may still have the focus. A video that has it seeks.
  document.addEventListener("keydown", (e) => {
    const dir = { ArrowRight: 1, ArrowLeft: -1 }[e.key];
    if (!dir || e.altKey || e.ctrlKey || e.metaKey || e.shiftKey) return;
    if (!viewerPager || viewerPager.items.length < 2) return;
    if ($("sheet-scrim").classList.contains("show") && !sentSheetOn()) return;
    if (document.activeElement === $("viewer-video")) return;
    if (document.activeElement !== termInput() && typingFocus()) return;
    e.preventDefault();
    e.stopPropagation();
    pagerStep(dir);
  }, true);
})();
