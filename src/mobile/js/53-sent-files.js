// ============================================================
// Files the agent sends
// ============================================================
// Claude Code can send the user files (its SendUserFile tool), and all its
// terminal shows of one is a card of text. The server reads the sends out of
// the conversation's log and pushes them down the attach socket as "sent"
// frames (sent_loop, app.py): all of the session's on every attach, then each
// as it is made. What came since the user's last message is one group, which
// the server names on every send. They are all in a bar between the terminal
// and the composer, which each send and the "Media by agents" sheet's minimize
// key bring up and the cross puts away; where the explorer is docked beside the
// terminal, a tab there takes a new file first. They are in that sheet too, and
// are what a tap on a card is matched against (sentLinksOn, 08-links.js). The
// server keeps a copy of each and says which file to open (sentWhere). A server
// too old to push them leaves all of this empty.

// How old a send may be and still raise the bar on a device seeing it first.
const SENT_FRESH_MS = 24 * 3600 * 1000;

// Every session's sends, oldest first, and the key of the one on screen. By
// the session's own identity rather than its name, for sessionKey()'s reason
// (06-session-list.js), and fixed for the visit: a session opened before the
// list has named it is under its name until it is opened again.
const sentSends = new Map();
let sentKey = "";

function sentOpened(name) {
  sentShut();
  sentAsked = false;
  sentKey = demoMode ? "" : unreadProfileKey() + " " + (sessionKey(name) || name);
  sentSync();
  sentRecheck();
}

function sentFrame(sends) {
  if (!sentKey || !Array.isArray(sends)) return;
  const list = sentSends.get(sentKey) || [];
  for (const s of sends) if (!list.some((h) => h.id === s.id)) list.push(s);
  list.sort((a, b) => a.ts - b.ts);
  sentSends.set(sentKey, list);
  sentSync();
}

// Every file of `sends`, in the order sent, as {s, i, f}: its send and its place
// there. One sent again in the same group with the same content is its newer
// send; with other content both stay, each with its own copy.
function sentFiles(sends) {
  const by = new Map();
  for (const s of sends) {
    s.files.forEach((f, i) => {
      const id = JSON.stringify([s.group, f.path, f.sha || f.size]);
      by.delete(id);
      by.set(id, { s, i, f });
    });
  }
  return [...by.values()];
}

// ---- the sends that leave the bar down ---------------------------------------
// By id, newest last, on this device: the newest one there was when the cross
// was pressed, and one whose only file went to a tab while the bar was down.
const SENT_QUIET_KEY = "pockettui_sent_quiet";
const SENT_QUIET_MAX = 200;
function sentQuiet() {
  let v = null;
  try { v = JSON.parse(localStorage.getItem(SENT_QUIET_KEY)); } catch (e) {}
  return Array.isArray(v) ? v : [];
}
function sentHush(s) {
  try {
    localStorage.setItem(SENT_QUIET_KEY,
                         JSON.stringify(sentQuiet().concat(s.id).slice(-SENT_QUIET_MAX)));
  } catch (e) {}
}
function sentUnhush(s) {
  try {
    localStorage.setItem(SENT_QUIET_KEY, JSON.stringify(sentQuiet().filter((id) => id !== s.id)));
  } catch (e) {}
}

// ---- opening one -------------------------------------------------------------

// What a tap does with a file: the workspace's kinds (wsKindOf), less the
// editor. Whatever nothing here draws is downloaded.
function sentKind(path) {
  const kind = wsKindOf(path);
  return kind === "editor" ? "file" : kind;
}

// Where each file is now, one request for all of them: {path, state}, the path
// that of the server's copy of what was sent or, without one, the original's,
// which is then "ok", "changed" since or "gone" (sent_now, app.py). `kind`, for
// one about to be opened, is what opens it: whatever may refer to the files
// next to it is better off beside them. No answer reads as nothing being
// wrong, which leaves the failure to the opener to report.
async function sentWhere(files, kind) {
  const beside = !!kind && !["media", "pdf", "file"].includes(kind);
  try {
    const r = await fetch(apiURL("api/sent/files"), {
      method: "POST", headers: authHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({ files: files.map((x) =>
        ({ id: x.s.id, i: x.i, path: x.f.path, beside })) }) });
    if (r.ok) return (await r.json()).files;
  } catch (e) {}
  return files.map((x) => ({ path: x.f.path, state: "ok" }));
}

const sentAt = new Map();   // its answers by sentId, null for one being asked
function sentId(x) { return x.s.id + "/" + x.i; }

async function sentAsk(files) {
  for (const x of files) if (!sentAt.has(sentId(x))) sentAt.set(sentId(x), null);
  const at = await sentWhere(files);
  files.forEach((x, n) => sentAt.set(sentId(x), at[n]));
}

// All of the session's asked about again: one may have gone, or been copied.
async function sentRecheck() {
  const key = sentKey, files = sentFiles(sentList());
  if (!files.length) return;
  const known = () => JSON.stringify(files.map((x) => sentAt.get(sentId(x))));
  const was = known();
  await sentAsk(files);
  if (key === sentKey && known() !== was) sentSync();
}

// The question every tap waits on: the path to open, or "" for a file that is
// gone. A session left while it was asked takes the tap with it.
async function sentReady(x, kind, quiet) {
  const key = sentKey, name = currentSession;
  const [at] = await sentWhere([x], kind);
  if (key !== sentKey || name !== currentSession) return "";
  if (at.state !== "gone") return at.path;
  sentAt.set(sentId(x), at);
  if (quiet) sentSync(); else sentGone(x);
  return "";
}

function sentGone(x) {
  toast(baseName(x.f.path) + " no longer exists");
  sentSync();
}

// Whether the server is known to have a copy of it, which stays what was sent.
function sentCopied(x) {
  const at = sentAt.get(sentId(x));
  return !!at && at.state !== "gone" && at.path !== x.f.path;
}

async function sentOpen(x) {
  const kind = sentKind(x.f.path);
  // A copy in the viewer is asked about while it loads (pagerCheck).
  const path = kind === "media" && sentCopied(x) && !filesTabPane() ? sentAt.get(sentId(x)).path
                                                                   : await sentReady(x, kind);
  if (!path) return;
  const at = filesTabPane();
  // The viewer comes up over the sheet and leaves it there; a screen or a pane
  // would open behind it.
  if (sentSheetOn() && kind !== "file" && (at || kind === "reader")) showSheet(false);
  if (kind === "file") downloadFile(path, baseName(path), x.f.size);
  else if (at) at.openTab(path);
  else if (kind === "media" || kind === "mesh") showImage(path, sentPager(x));
  else if (kind === "pdf") filesActive().openPdf(path);
  else if (kind === "html") filesActive().openRendered(path);
  else openPathInExplorer(path);
}

// A send made while this client was attached (`live`), with the explorer
// docked: its first file that opens in a tab does so, unasked, which is why one
// heard of on attach only gets the bar, why a pane showing anything but its
// listing is left alone, and why a page, whose tab is the browser's, does not
// count.
function sentDockable(s) {
  if (!s.live) return -1;
  const at = filesTabPane();
  if (!at || at.isBusy()) return -1;
  return s.files.findIndex((f) => at.canDownload(f.path)
    && ["media", "mesh", "pdf", "reader"].includes(sentKind(f.path)));
}

let sentDocking = "";     // the send being opened there
async function sentDock(s, i) {
  const down = !sentUp;
  sentDocking = s.id;
  const f = s.files[i], path = await sentReady({ s, i, f }, sentKind(f.path), true);
  // The pane may have gone, or been taken up, while that was asked.
  const ok = path && sentDockable(s) === i && !!(await filesTabPane().openTab(path));
  if (sentDocking === s.id) sentDocking = "";
  if (ok && down && s.files.length === 1) sentHush(s);
  sentSync();
}

// ---- the bar -----------------------------------------------------------------

let sentUp = false;            // whether it is up, room allowing (sentRoom)
let sentAsked = false;         // it was asked for by hand, until the cross or another session
const sentTried = new Set();   // sends the docked pane has been offered

function sentList() { return sentSends.get(sentKey) || []; }

function sentNewest(files) { return Math.max(...files.map((x) => x.s.ts)); }

// The files by group, the newest group first, each in the order it was sent.
function sentReplies(files) {
  const groups = new Map();
  for (const x of files) {
    if (!groups.has(x.s.group)) groups.set(x.s.group, []);
    groups.get(x.s.group).push(x);
  }
  return [...groups.values()].sort((a, b) => sentNewest(b) - sentNewest(a));
}

// What the strip holds, in its order: all of them but those that are gone.
function sentStripFiles(list) {
  return sentReplies(sentFiles(list).filter((x) => {
    const at = sentAt.get(sentId(x));
    return !at || at.state !== "gone";
  })).flat();
}

// Whether the bar is to be up, for the newest send and the strip's files. One
// not yet known to be there raises it only if it was sent just now.
function sentWanted(last, files) {
  if (sentAsked) return files.length > 0;
  return !!last && Date.now() - last.ts * 1000 < SENT_FRESH_MS && !sentQuiet().includes(last.id)
    && files.some((x) => x.s.live || sentAt.get(sentId(x)));
}

// The bar brought in line with the session on screen. Rows leave or come back
// to the terminal only when it appears or goes: its height is fixed, so other
// files or a thumbnail landing in it move nothing.
function sentSync() {
  const list = sentList(), last = list[list.length - 1], key = sentKey;
  // A card does not say which send of a path it is: a tap opens the newest.
  const said = new Map();
  for (const s of list) s.files.forEach((f, i) => {
    for (const text of [f.path].concat(f.also || [])) said.set(text, { text, path: f.path, x: { s, i, f } });
  });
  sentSpellings = [...said.values()];
  for (const k of document.querySelectorAll(".dock-sent")) k.hidden = !list.length;
  if (sentPull) sentPull.stale = true;   // the finger is on what is in it
  else if (sentSheetOn()) sentSheetFill();
  if (sentPopOn()) sentPopFill();

  if (last && !sentTried.has(last.id)) {
    sentTried.add(last.id);
    const i = sentDockable(last);
    if (i !== -1) sentDock(last, i);
  }
  const files = sentStripFiles(list);
  const ask = files.filter((x) => !sentAt.has(sentId(x)));
  if (ask.length) sentAsk(ask).then(() => { if (key === sentKey) sentSync(); });
  // While the pane is taking the newest one, the bar stays as it is.
  if (!last || sentDocking !== last.id) sentUp = sentWanted(last, files);
  // A flex sibling of the terminal, like the strip below it.
  if (sentRoom()) refit(0);
  sentFill(files);
}

// With fewer rows than this left to the terminal, a phone on its side with the
// keyboard up for one, the bar stays away until there is room again.
const SENT_MIN_ROWS = 8;

// Shows or hides the bar, and says whether that changed. Asked before every fit
// (refit, 09-image-viewer.js, and the pinch), so that a screen that changes
// size and the bar with it are one resize; and of the rows there would be with
// the bar, on screen or not, so that its own height never decides against it.
function sentRoom() {
  const on = $("sent-bar").classList, was = on.contains("show");
  on.toggle("show", sentUp);
  const fit = sentUp && term && fitAddon ? fitAddon.proposeDimensions() : null;
  if (fit && fit.rows < SENT_MIN_ROWS) on.remove("show");
  return on.contains("show") !== was;
}

const sentTiles = new Map();   // the strip's tiles by sentId, their thumbnails with them
let sentTilesOf = "";          // the sentKey they are of
let sentThumbs = null;         // loads those (sentLazy)
let sentHeldTill = 0;          // until when the strip counts as being scrolled
let sentLeft = 0;              // where we last scrolled it to ourselves

function sentScroll(left) {
  const strip = $("sent-strip");
  strip.scrollLeft = left;
  sentLeft = strip.scrollLeft;
}

// The strip brought in line with `files`, only what changed being touched.
function sentFill(files) {
  const strip = $("sent-strip"), other = sentTilesOf !== sentKey, wide = strip.scrollWidth;
  if (other) {
    if (sentThumbs) sentThumbs.stop();
    sentThumbs = sentLazy(strip);
    sentTiles.clear();
    sentPics.clear();
    strip.textContent = "";
    sentTilesOf = sentKey;
  }
  const keep = new Set(files.map(sentId));
  for (const [id, tile] of sentTiles) if (!keep.has(id)) { tile.remove(); sentTiles.delete(id); }
  let next = strip.firstChild, added = null;
  files.forEach((x, n) => {
    const id = sentId(x), at = sentAt.get(id);
    let tile = sentTiles.get(id);
    if (!tile) {
      sentTiles.set(id, tile = sentTile(x));
      added = added || tile;
    }
    tile.classList.toggle("older", n > 0 && files[n - 1].s.group !== x.s.group);
    if (tile === next) next = next.nextSibling;
    else strip.insertBefore(tile, next);
    if (at) sentThumbs.watch(tile.firstChild, at.path);
  });
  const lone = files.length === 1 && sentKind(files[0].f.path) === "file" ? files[0] : null;
  const get = $("sent-get");
  get.hidden = !lone;
  if (lone) {
    get.setAttribute("aria-label", "Download " + baseName(lone.f.path));
    get.onclick = () => sentOpen(lone);
  }
  if (other) sentScroll(0);
  else if (added && Date.now() < sentHeldTill) {
    // Not while the strip is being scrolled: what is in view stays there.
    sentScroll(strip.scrollLeft + strip.scrollWidth - wide);
  } else if (added) {
    // The start, or for a file at the end of a long reply as far as it takes.
    sentScroll(0);
    const over = added.getBoundingClientRect().right - strip.getBoundingClientRect().right;
    if (over > -36) sentScroll(over + 36);
  }
  sentMore();
}

function sentTile(x) {
  const name = baseName(x.f.path), get = sentKind(x.f.path) === "file", slot = sentSlot(x.f);
  if (get) slot.appendChild(el("span", { class: "sent-mark" }, svgIcon("i-download")));
  return el("button", { type: "button", class: "sent-tile", title: name,
                        "aria-label": (get ? "Download " : "Open ") + name,
                        onclick: () => sentOpen(x) }, slot,
            // Seen only alone and beside an icon, which does not say what it is.
            el("span", { class: "sent-name" }, name));
}

function sentMore() {
  const strip = $("sent-strip");
  strip.classList.toggle("more", strip.scrollWidth - strip.clientWidth - strip.scrollLeft > 2);
}

// Thumbnails for the slots given to watch(), each once it is near the view of
// `root`, a few at a time.
const SENT_THUMBS_MAX = 4;
function sentLazy(root) {
  const ctrl = new AbortController(), paths = new Map(), near = new Set();
  let busy = 0;
  const load = () => {
    for (const slot of near) {
      if (busy >= SENT_THUMBS_MAX) return;
      near.delete(slot);
      obs.unobserve(slot);
      busy++;
      sentThumb(slot, paths.get(slot), ctrl.signal).finally(() => { busy--; load(); });
    }
  };
  const obs = new IntersectionObserver((seen) => {
    for (const e of seen) { if (e.isIntersecting) near.add(e.target); else near.delete(e.target); }
    load();
  }, { root, rootMargin: "200px" });
  return {
    watch(slot, path) {
      if (paths.has(slot) || !sentPictured(path)) return;
      paths.set(slot, path);
      obs.observe(slot);
    },
    stop() { near.clear(); obs.disconnect(); ctrl.abort(); },
  };
}

// The thumbnails there are, by the path each is of: the viewer shows one until
// the picture itself has come (pagerDress, 54-sent-paging.js).
const sentPics = new Map();

// The explorer's tile square (entryRow, 28-file-explorer.js): the type's icon
// and extension until the picture is there, and for good ("no-thumb") when there
// is none to be had.
function sentPictured(path) { return ["image", "video", "pdf"].includes(fileKind(baseName(path))); }

function sentSlot(f) {
  const name = baseName(f.path), badge = fileBadge(name);
  return el("span", { class: "file-slot" + (sentPictured(f.path) ? "" : " no-thumb") },
            el("span", { class: "file-ic" }, svgIcon(kindIcon(fileKind(name)))),
            badge ? el("span", { class: "file-badge" }, badge) : null);
}

async function sentThumb(slot, path, signal) {
  try {
    const r = await fetch(apiURL("api/fs/thumb?path=" + encodeURIComponent(path)),
                          { headers: authHeaders(), signal });
    if (!r.ok) { slot.classList.add("no-thumb"); return; }
    const url = URL.createObjectURL(await r.blob());
    const img = el("img", { class: "file-thumb on", alt: "", draggable: "false" });
    img.src = url;
    await img.decode().finally(() => URL.revokeObjectURL(url));
    slot.classList.add("has-thumb");
    slot.replaceChildren(img);
    sentPics.set(path, img);
    if (fileKind(baseName(path)) === "video") slot.appendChild(el("span", { class: "file-play" }, svgIcon("i-play")));
  } catch (e) { slot.classList.add("no-thumb"); }
}

// Set by the first x ever pressed on this device, which is told where they went.
const SENT_HINT_KEY = "pockettui_sent_hint_seen";

(function bindSentBar() {
  const bar = $("sent-bar");
  // The key bar's rule: a press here must not take the focus from the terminal
  // or the composer, and the keyboard down with it.
  for (const ev of ["pointerdown", "mousedown"]) {
    bar.addEventListener(ev, (e) => e.preventDefault());
  }
  const strip = $("sent-strip");
  // A finger resting on it holds it too, for a while: its end can get lost.
  const held = (ms) => () => { sentHeldTill = Date.now() + ms; };
  for (const ev of ["touchstart", "touchmove"]) strip.addEventListener(ev, held(5000), { passive: true });
  for (const ev of ["touchend", "touchcancel"]) strip.addEventListener(ev, held(500), { passive: true });
  strip.addEventListener("scroll", () => {
    if (Math.abs(strip.scrollLeft - sentLeft) > 1) sentHeldTill = Math.max(sentHeldTill, Date.now() + 500);
    sentMore();
  }, { passive: true });
  // A mouse wheel turns one way only, and in Firefox by lines.
  strip.addEventListener("wheel", (e) => {
    if (!e.deltaX) strip.scrollLeft += e.deltaY * (e.deltaMode ? 20 : 1);
  }, { passive: true });
  if (typeof ResizeObserver !== "undefined") new ResizeObserver(sentMore).observe(strip);
  $("sent-max").addEventListener("click", () => sentSheetOpen());
  $("sent-dismiss").addEventListener("click", () => {
    const list = sentList();
    sentAsked = false;
    sentHush(list[list.length - 1]);
    sentSync();
    try {
      if (localStorage.getItem(SENT_HINT_KEY)) return;
      localStorage.setItem(SENT_HINT_KEY, "1");
    } catch (e) { return; }
    toast("Still in Media by agents, under the picture key", 4000);
  });
})();

// ---- everything sent in the session ------------------------------------------
// Opened from the bar, by its maximize key or a swipe up (55-sent-pull.js), and
// where that is no way to it by "Media by agents".

let sentSheetThumbs = null;    // those of the fill on screen (sentLazy)
function sentSheetOn() { return $("sheet-sent").classList.contains("show"); }

// "Media by agents", in the files key's pop-up below, on the pill's media key and
// in the docked explorer's more menu: the bar, and the sheet if that is up
// already or has no room.
function sentMediaOpen() {
  if (!$("sent-bar").classList.contains("show")) {
    const was = sentAsked;
    if (sentBring()) return;
    sentAsked = was;
    sentSync();
  }
  sentSheetOpen();
}

// The bar asked for by hand. True once it is there.
function sentBring() {
  const list = sentList();
  sentAsked = true;
  sentSync();
  if (!$("sent-bar").classList.contains("show")) return false;
  sentUnhush(list[list.length - 1]);
  return true;
}

// `filled`: a swipe has brought it up already.
function sentSheetOpen(filled) {
  // The list wants the keyboard's room; a draft stays in its box.
  if (touchOnly() && document.activeElement) document.activeElement.blur();
  if (!filled) {
    sentSheetFill();
    $("sent-list").scrollTop = 0;
  }
  sentPlace();
  showSheet(true, "sheet-sent");
  sentRecheck();
}

// The sheet put away into the bar, whatever had taken that down.
function sentSheetMin() {
  showSheet(false);
  if (sentBring()) return;
  toast(sentUp ? "No room for the pictures here. They show once there is."
               : "None of these files is there any more", 3200);
}

// Newest group first. Thumbnails are asked for as they come into view, and not
// before it is known where the files are.
function sentSheetFill() {
  if (sentSheetThumbs) sentSheetThumbs.stop();
  const box = $("sent-list"), thumbs = sentSheetThumbs = sentLazy(box);
  if (sentSaidWidths) sentSaidWidths.disconnect();
  const top = box.scrollTop;
  box.textContent = "";
  for (const files of sentReplies(sentFiles(sentList()))) {
    const said = [...new Set(files.map((x) => x.s.caption.trim()).filter(Boolean))].join(" · ")
      .replace(/\s+/g, " ");
    const ts = sentNewest(files), grid = el("div", { class: "sent-grid" });
    for (const x of files) {
      const f = x.f, name = baseName(f.path), slot = sentSlot(f), get = sentKind(f.path) === "file";
      const at = sentAt.get(sentId(x));
      const gone = !!at && at.state === "gone", changed = !!at && at.state === "changed";
      if (get && !gone) slot.appendChild(el("span", { class: "sent-mark" }, svgIcon("i-download")));
      const tile = el("button", { type: "button", class: "file-tile" + (gone ? " gone" : ""),
                                  title: name, "aria-label": (gone ? "Deleted: " : get ? "Download " : "Open ") + name
                                    + (changed ? ", changed since" : ""),
                                  onclick: () => sentOpen(x) },
                      slot, el("span", { class: "file-name" }, name),
                      gone || changed ? el("span", { class: "sent-state" }, gone ? "deleted" : "changed since") : null);
      tile.disabled = gone;
      grid.appendChild(tile);
      if (at && !gone) thumbs.watch(slot, at.path);
    }
    const line = said ? el("div", { class: "sent-said" }, said) : null;
    box.appendChild(el("section", {},
      ts ? el("div", { class: "sent-when" }, draftWhen(ts * 1000)) : null, grid, line));
    if (line) sentSaid(line);
  }
  box.scrollTop = top;
}

// A caption is one line, read on by moving it sideways, where there is more of
// it than fits: faded at that end then, and in reach of the keyboard.
const sentSaidWidths = typeof ResizeObserver === "undefined" ? null
  : new ResizeObserver((all) => { for (const e of all) sentSaidMore(e.target); });
function sentSaid(line) {
  line.addEventListener("scroll", () => sentSaidMore(line), { passive: true });
  if (sentSaidWidths) sentSaidWidths.observe(line);
}
function sentSaidMore(line) {
  const over = line.scrollWidth - line.clientWidth;
  line.classList.toggle("more", over - line.scrollLeft > 2);
  if (over > 2) line.tabIndex = 0; else line.removeAttribute("tabindex");
}

// ---- the files key's pop-up ----------------------------------------------------
// The docked key bar's files key, a picture there, asks which files: the ones
// Claude sent, or the explorer. The pill, beside a real pointer, has a key for
// each: its files key opens the explorer as it always has, and so does the bar's
// where there is no answer to be had from the server. Both of those keep the
// folder.

function sentOffered() { return !demoMode && hasCapStrict("sent_files"); }
function filesKeyAsks() { return !pillQuery.matches && sentOffered(); }
// Both keys; that the media key is the pill's alone is the stylesheet's doing.
function syncFilesKey() {
  const media = $("keybar").querySelector(".k-media");
  mediaKeyOn = sentOffered();
  if (media) media.classList.toggle("show", mediaKeyOn);
  if (filesKeyAsking === filesKeyAsks()) return;
  filesKeyAsking = !filesKeyAsking;
  const b = $("keybar").querySelector(".k-files");
  if (b) dressFilesKey(b);
  syncFilesKeyOn();
}
pillQuery.addEventListener("change", syncFilesKey);

function sentPopOn() { return $("files-pop").classList.contains("show"); }

function filesKeyPressed() {
  if (!filesKeyAsks()) { openFilesAtCwd(); return; }
  if (sentSheetOn()) { showSheet(false); return; }
  if (sentPopOn()) { sentPopShow(false); return; }
  sentPopFill();
  sentPopShow(true);
  sentPlace();
}

// The pill's media key. A click while the sheet is up lands on its scrim, which
// closes it: what gets here then is a press from the keyboard.
function mediaKeyPressed() {
  if (sentSheetOn()) { showSheet(false); return; }
  if (!sentFiles(sentList()).length) { toast("Nothing sent yet"); return; }
  sentMediaOpen();
}

function sentPopShow(on) {
  $("files-pop").classList.toggle("show", on);
  $("files-pop-scrim").classList.toggle("show", on);
  syncFilesKeyOn();
}

// The key is lit for as long as something it opened is up, the row or the
// sheet, and a tap on it then puts that away. For the sheet it is the scrim
// that takes the tap, as it does over the whole bar: it is only clear there,
// and stays so while it fades.
function syncFilesKeyOn() {
  const sheet = sentSheetOn() && filesKeyAsking, on = sentPopOn() || sheet;
  const scrim = $("sheet-scrim").classList;
  if (scrim.contains("show")) scrim.toggle("over-bar", sheet);
  const k = $("keybar").querySelector(".k-files");
  if (!k || !filesKeyAsking) return;
  k.classList.toggle("on", on);
  k.setAttribute("aria-expanded", String(on));
}

function sentPopFill() {
  const n = sentFiles(sentList()).length, btn = $("btn-pop-sent");
  btn.setAttribute("aria-disabled", String(!n));
  btn.querySelector(".pop-label").textContent = n ? "Media by agents" : "Nothing sent yet";
  btn.querySelector(".pop-count").textContent = n || "";
}

// Both stand on the docked key bar's top edge, measured each time, so a
// keyboard under the bar is already counted: the sheet the screen's width and
// three quarters of the room there is (the wide layout's is a dialog, which
// takes neither), and the pop-up the bar's own, over its hairline.
function sentPlace() {
  const scr = $("screen-term").getBoundingClientRect(), bar = $("keybar").getBoundingClientRect();
  if (!scr.height) return;
  for (const id of ["sheet-sent", "sheet-scrim"]) $(id).style.setProperty("--bar-top", bar.top + "px");
  $("sheet-sent").style.setProperty("--sent-max", Math.round((bar.top - scr.top) * 0.75) + "px");
  const pop = $("files-pop");
  pop.style.left = (bar.left - scr.left) + "px";
  pop.style.width = bar.width + "px";
  pop.style.bottom = (scr.bottom - bar.top - 1) + "px";
}

(function bindSentPop() {
  const pop = $("files-pop"), scrim = $("files-pop-scrim");
  for (const node of [pop, scrim]) {
    for (const ev of ["pointerdown", "mousedown"]) node.addEventListener(ev, (e) => e.preventDefault());
  }
  scrim.addEventListener("click", () => sentPopShow(false));
  $("btn-pop-sent").addEventListener("click", () => {
    if ($("btn-pop-sent").getAttribute("aria-disabled") === "true") return;
    sentMediaOpen();
    sentPopShow(false);
  });
  $("btn-pop-files").addEventListener("click", () => { sentPopShow(false); openFilesAtCwd(); });
  if (typeof ResizeObserver !== "undefined") new ResizeObserver(sentPlace).observe($("term-host"));
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || !sentPopOn()) return;
    e.preventDefault();
    e.stopImmediatePropagation();
    sentPopShow(false);
  }, true);
  $("btn-sent-min").addEventListener("click", sentSheetMin);
  $("btn-sent-close").addEventListener("click", () => showSheet(false));
})();

// The session on screen is going: nothing of its files stays up over the next.
function sentShut() {
  if (sentPopOn()) sentPopShow(false);
  sentPullEnd();
  if (sentSheetOn()) showSheet(false);
}

// A back while the pop-up, the sheet or a file opened from here is up is
// theirs, not the terminal's under them. True when it was, one layer a time: a
// file opened from the sheet closes back to it.
function sentBack() {
  if (sentPopOn()) { sentPopShow(false); return true; }
  if (viewerPager) { hideImage(); return true; }
  if (!sentSheetOn()) return false;
  if ($("viewer").classList.contains("show")) hideImage();
  else showSheet(false);
  return true;
}
