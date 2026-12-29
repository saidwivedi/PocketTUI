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
// the one on screen, `cur`, that one, and `side`, its two neighbours by
// direction. Each has the element it is drawn by, and going on hands that over
// to the viewer: nothing is fetched or decoded a second time. A file from
// elsewhere has no pager and none of this.
//
// One file is loaded at a time: the one on screen, the next one the way the
// last step went, the one on the other side. What a step leaves further behind
// than that, or before it was whole, is given up. Until a picture is there its
// thumbnail from the bar or the sheet stands in its place.
const PAGER_MS = 220;
const PAGER_CONTROLS = 72;    // px along a video's bottom edge where its timeline is dragged

// The set `x` is opened in. A model is turned by dragging, so it is alone.
function sentPager(x) {
  let items = sentKind(x.f.path) !== "media" ? [x]
    : sentStripFiles(sentList()).filter((y) => sentKind(y.f.path) === "media");
  let at = items.findIndex((y) => sentId(y) === sentId(x));
  if (at === -1) { items = [x]; at = 0; }
  return { items, at };
}

// After the viewer has its elements ready for viewerPath and before it loads it.
function pagerStart(p) {
  viewerPager = p;
  const kind = viewerKind(viewerPath), x = p.items[p.at];
  Object.assign(p, { side: {}, dir: 1, dx: 0, swiped: 0, anims: [], done: null, held: false, bin: [],
                     cur: { path: viewerPath, media: $(kind === "video" ? "viewer-video" : "viewer-img") } });
  if (kind === "image") pagerDress(p.cur.media, viewerPath, x.f.size);
  pagerLook(p);
  p.found = pagerCheck(p);
  pagerSync();
}

function pagerStop() {
  const p = viewerPager;
  if (!p) return;
  viewerPager = null;
  p.done = null;
  for (const a of p.anims) a.cancel();
  for (const dir of [1, -1]) pagerDropSide(p, dir);
  pagerEmpty(p);
  pagerUndress(p.cur.media);
  p.cur.media.style.translate = "";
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

// All of the set asked about, once, behind the viewer. One that is gone leaves
// it; if that is the one on screen, there is nothing to look at.
async function pagerCheck(p) {
  const asked = p.items.slice(), at = await sentWhere(asked, "media");
  if (p !== viewerPager) return;
  pagerSettle(p);
  if (p !== viewerPager) return;
  const cur = p.items[p.at], gone = new Set(asked.filter((x, n) => at[n].state === "gone"));
  asked.forEach((x, n) => { if (gone.has(x) || !sentCopied(x)) sentAt.set(sentId(x), at[n]); });
  if (gone.has(cur)) { hideImage(); sentGone(cur); return; }
  for (const dir of [1, -1]) if (gone.has(p.items[p.at + dir])) pagerDropSide(p, dir);
  p.items = p.items.filter((x) => !gone.has(x));
  p.at = p.items.indexOf(cur);
  p.checked = true;
  if (gone.size) sentSync();
  pagerSync();
  pagerLook(p);
}

// The neighbours there are, each in a box beside the one on screen. Before the
// check is back only those the server has a copy of, which does not change.
function pagerLook(p) {
  for (const dir of [1, -1]) {
    const x = p.items[p.at + dir];
    if (p.side[dir] || !x || !(p.checked || sentCopied(x))) continue;
    const path = sentAt.get(sentId(x)).path, video = viewerKind(path) === "video";
    const media = video ? el("video", { controls: "", playsinline: "", preload: "metadata" })
                        : el("img", { alt: "" });
    const side = p.side[dir] = { path, media, link: { path } };
    if (!video) pagerDress(media, path, x.f.size);
    // Asked for ahead of the file itself, which then waits for nothing else.
    side.minted = pdfMint(side.link);
    pagerBox(p, dir, side);
  }
  pagerFill(p);
}

function pagerBox(p, dir, side) {
  side.box = el("div", { class: "viewer-side" }, side.media);
  side.box.style.translate = pagerAt(dir, p.dx);
  $("viewer").insertBefore(side.box, $("viewer").firstChild);
}

// The next file in turn, unless one is still on its way.
function pagerFill(p) {
  if (p !== viewerPager) return;
  for (const s of [p.cur, p.side[p.dir], p.side[-p.dir]]) {
    if (!s || s.ready || s.failed) continue;
    if (s !== p.cur && !s.begun) pagerLoad(p, s);
    return;
  }
}

async function pagerLoad(p, s) {
  s.begun = true;
  const ok = await s.minted === "ok";
  if (s.gone) return;
  const failed = () => {
    s.failed = true;
    // It has slid in since: the viewer's own way to load it says what is wrong.
    if (s === p.cur) fillViewer(s.path, viewerKind(s.path)); else pagerFill(p);
  };
  if (!ok) { failed(); return; }
  s.media.onerror = failed;
  s.media[s.media.tagName === "VIDEO" ? "onloadedmetadata" : "onload"] = () => pagerReady(p, s);
  s.media.src = s.link.url;
}

function pagerReady(p, s) {
  s.ready = true;
  // Decoded first, or the thumbnail would leave an empty frame behind it.
  if (s.media.tagName !== "VIDEO") {
    const undress = () => pagerUndress(s.media);
    s.media.decode().then(undress, undress);
  }
  pagerFill(p);
}

// The link fillViewer is to use, when there is one already.
async function pagerLink(p) {
  return p.cur.minted && await p.cur.minted === "ok" ? p.cur.link.url : "";
}

// The thumbnail behind the picture until that has come: it shows wherever the
// rows are not there yet. Without the picture's own size to go by, it takes the
// place the picture will have only when that surely fills it, which so many
// bytes do not fit into fewer pixels to do; else it waits for the first bytes,
// which give the size.
function pagerDress(img, path, bytes) {
  const thumb = sentPics.get(path), view = $("viewer");
  if (!thumb) return;
  const w = thumb.naturalWidth, h = thumb.naturalHeight;
  const c = el("canvas", { width: w, height: h });
  c.getContext("2d").drawImage(thumb, 0, 0);
  const url = c.toDataURL();
  img.style.background = "url(" + url + ") center / contain no-repeat";
  const k = Math.min(view.clientWidth / w, view.clientHeight / h);
  if (bytes / (/\.jpe?g$/i.test(path) ? 2 : 4) < w * k * h * k) return;
  img.classList.add("early");
  img.src = url;
}

function pagerUndress(media) {
  media.style.background = "";
  media.classList.remove("early");
}

// Given up: a load that is not over ends here. While a finger is down its box
// stays, unseen, since the finger may have landed on it and its moves would no
// longer arrive.
function pagerDrop(p, s) {
  s.gone = true;
  dropSrc(s.media);
  if (!s.box) return;
  if (!p.held) { s.box.remove(); return; }
  s.box.style.visibility = "hidden";
  p.bin.push(s.box);
}
function pagerEmpty(p) {
  for (const box of p.bin.splice(0)) box.remove();
}
function pagerDropSide(p, dir) {
  if (p.side[dir]) pagerDrop(p, p.side[dir]);
  p.side[dir] = null;
}

// ---- moving --------------------------------------------------------------------
// By the translate property, which leaves `transform` to the zoom (bindZoom).

function pagerAt(dir, dx) { return "calc(" + dir * 100 + "% + " + dx + "px)"; }

// What moves together: the one on screen and the neighbours there are.
function pagerParts(p) {
  const parts = [{ node: p.cur.media, dir: 0 }];
  for (const dir of [1, -1]) if (p.side[dir]) parts.push({ node: p.side[dir].box, dir });
  return parts;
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

// To the next (1) or the previous (-1) from wherever the finger left it.
async function pagerStep(dir) {
  const p = viewerPager;
  if (!p || p.items.length < 2) return;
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
  const next = p.side[dir], left = p.cur;
  pagerDropSide(p, -dir);
  p.at += dir;
  p.dir = dir;
  p.dx = 0;
  p.cur = next;
  p.side = {};
  // An empty element takes the id of the one that leaves, for whatever the
  // viewer shows next, and the one that came takes its own kind's.
  const out = left.media, blank = out.cloneNode(false);
  for (const at of ["src", "style", "class"]) blank.removeAttribute(at);
  out.replaceWith(blank);
  out.removeAttribute("id");
  out.removeAttribute("style");
  left.box = null;
  pagerBox(p, -dir, left);
  if (left.ready) {
    if (out.tagName === "VIDEO") out.pause();
    p.side[-dir] = left;
  } else pagerDrop(p, left);
  const id = next.media.tagName === "VIDEO" ? "viewer-video" : "viewer-img";
  $(id).replaceWith(next.media);
  next.media.id = id;
  next.box.remove();
  viewerFill++;          // a load for the one that left has nowhere to go
  viewerPath = next.path;
  showImage(next.path, p);
  if (!next.begun || next.failed) fillViewer(next.path, viewerKind(next.path));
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
  if (third >= 1 && third <= 2) return false;
  pagerStep(third < 1 ? -1 : 1);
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
    if (p) { pagerEmpty(p); p.held = true; }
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
        pagerSettle(g.p);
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
    if (viewerPager && !e.touches.length) { viewerPager.held = false; pagerEmpty(viewerPager); }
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
