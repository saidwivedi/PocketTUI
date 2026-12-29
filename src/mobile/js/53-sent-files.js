// ============================================================
// Files the agent sends
// ============================================================
// Claude Code can send the user files (its SendUserFile tool), and all its
// terminal shows of one is a card of text. The server reads the sends out of
// the conversation's log and pushes them down the attach socket as "sent"
// frames (sent_loop, app.py): all of the session's on every attach, then each
// as it is made. What came since the user's last message is one group, which
// the server names on every send. The newest group gets a bar between the
// terminal and the composer, until it is dismissed or the next group starts;
// where the explorer is docked beside the terminal, a tab there takes a file
// first. All of them are in the "Sent by Claude" sheet, and are what a tap on
// a card is matched against (sentLinksOn, 08-links.js). The server keeps a copy
// of each and says which file to open (sentWhere). A server too old to push
// them leaves all of this empty.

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
  sentKey = demoMode ? "" : unreadProfileKey() + " " + (sessionKey(name) || name);
  sentSync();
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

// ---- what this device did with a send ----------------------------------------
// By the send's id, newest last: "bar" for one the bar has taken up, "x" for
// one dismissed, and a number for one whose file at that place is on view in
// the docked explorer, which leaves the bar the others.
const SENT_SEEN_KEY = "pockettui_sent_seen";
const SENT_SEEN_MAX = 200;
function sentSeen() {
  let v = null;
  try { v = JSON.parse(localStorage.getItem(SENT_SEEN_KEY)); } catch (e) {}
  return new Map(Array.isArray(v) ? v.filter(Array.isArray) : []);
}
function sentMark(sends, what) {
  const all = sentSeen();
  for (const s of sends) { all.delete(s.id); all.set(s.id, what); }
  try {
    localStorage.setItem(SENT_SEEN_KEY, JSON.stringify([...all].slice(-SENT_SEEN_MAX)));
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

// The question every tap waits on: the path to open, or "" for a file that is
// gone. A session left while it was asked takes the tap with it.
async function sentReady(x, kind, quiet) {
  const key = sentKey, name = currentSession;
  const [at] = await sentWhere([x], kind);
  if (key !== sentKey || name !== currentSession) return "";
  if (at.state !== "gone") return at.path;
  if (!quiet) toast(baseName(x.f.path) + " no longer exists");
  return "";
}

async function sentOpen(x) {
  const kind = sentKind(x.f.path), path = await sentReady(x, kind);
  if (!path) return;
  const at = filesTabPane();
  // The viewer comes up over the sheet and leaves it there; a screen or a pane
  // would open behind it.
  if (sentSheetOn() && kind !== "file" && (at || kind === "reader")) showSheet(false);
  if (kind === "file") downloadFile(path, baseName(path), x.f.size);
  else if (at) at.openTab(path);
  else if (kind === "media" || kind === "mesh") showImage(path);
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
  sentDocking = s.id;
  const f = s.files[i], path = await sentReady({ s, i, f }, sentKind(f.path), true);
  // The pane may have gone, or been taken up, while that was asked.
  const ok = path && sentDockable(s) === i && !!(await filesTabPane().openTab(path));
  if (sentDocking === s.id) sentDocking = "";
  sentMark([s], ok ? i : "bar");
  sentSync();
}

// ---- the bar -----------------------------------------------------------------

let sentShown = null;     // what it holds: {key, group, ids}
let sentThumbs = null;    // aborts the thumbnails of its group
const sentSlots = new Map();   // that group's squares by sentId, for the next build
function sentId(x) { return x.s.id + "/" + x.i; }

function sentList() { return sentSends.get(sentKey) || []; }

// The newest group, while its newest send is recent enough.
function sentGroup() {
  const list = sentList(), last = list[list.length - 1];
  if (!last || Date.now() - last.ts * 1000 > SENT_FRESH_MS) return [];
  return list.filter((s) => s.group === last.group);
}

// The bar brought in line with the session on screen. Rows leave or come back
// to the terminal only when it appears or goes: its height is fixed, so other
// files or a thumbnail landing in it move nothing.
function sentSync() {
  const list = sentList(), total = sentFiles(list).length;
  // A card does not say which send of a path it is: a tap opens the newest.
  const said = new Map();
  for (const s of list) s.files.forEach((f, i) => {
    for (const text of [f.path].concat(f.also || [])) said.set(text, { text, path: f.path, x: { s, i, f } });
  });
  sentSpellings = [...said.values()];
  for (const k of document.querySelectorAll(".dock-sent")) k.hidden = !total;
  if (sentSheetOn()) sentSheetFill();
  if (sentPopOn()) sentPopFill();

  const group = sentGroup(), last = group[group.length - 1];
  let seen = sentSeen();
  const fresh = group.filter((s) => !seen.has(s.id));
  if (fresh.length) {
    // Of several at once, the newest has the pane.
    if (fresh.includes(last)) {
      if (sentDocking === last.id) return;
      const i = sentDockable(last);
      if (i !== -1) { sentDock(last, i); return; }
    }
    sentMark(fresh, "bar");
    seen = sentSeen();
  }
  const files = sentFiles(group).filter((x) => {
    const mark = seen.get(x.s.id);
    return mark !== "x" && mark !== x.i;
  });

  const all = $("sent-all");
  all.hidden = total <= files.length;
  all.querySelector("span").textContent = "All " + total;
  all.setAttribute("aria-label", "All " + total + " files sent by Claude");
  const key = files.map(sentId).join(" ");
  const added = key && (!sentShown || key !== sentShown.key) ? sentBuild(files) : null;
  if (!key) sentShown = null;
  const bar = $("sent-bar");
  if (bar.classList.contains("show") !== !!key) {
    bar.classList.toggle("show", !!key);
    // A flex sibling of the terminal, like the strip below it.
    refit(0);
  }
  if (!added) return;
  // Shown first, or there is nothing to scroll. The sliver of the tile before
  // it says the row goes on that way.
  const strip = added.parentNode;
  strip.scrollLeft += added.getBoundingClientRect().left - strip.getBoundingClientRect().left - 18;
}

// Fills the bar. Returns the first tile that was not in it before, when it was
// up with others of the same group.
function sentBuild(files) {
  const group = files[0].s.group, was = sentShown && sentShown.group === group ? sentShown : null;
  if (!was) {
    if (sentThumbs) sentThumbs.abort();
    sentThumbs = new AbortController();
    sentSlots.clear();
  }
  const ids = files.map(sentId);
  sentShown = { key: ids.join(" "), group, ids: new Set(ids) };
  const one = files.length === 1;
  const sizes = files.map((x) => x.f.size);
  const size = sizes.every((n) => typeof n === "number") ? fmtSize(sizes.reduce((a, b) => a + b, 0)) : "";
  const told = files.filter((x) => x.s.caption.trim()).pop(), at = files[0];   // the newest caption
  const caption = told ? told.s.caption.trim() : "";
  const names = files.map((x) => baseName(x.f.path)).join(", ");
  const count = files.length + " files";
  // Without a caption the line it would have had goes to the name.
  const top = caption || (one ? names : count);
  const sub = caption ? (one ? names : count) : one ? "" : names;
  const text = el("span", { class: "sent-text" },
    el("span", { class: "sent-caption" }, top),
    el("span", { class: "sent-meta" },
      sub ? el("span", { class: "sent-name" }, sub) : null,
      size ? el("span", { class: "sent-size" }, (sub ? " · " : "") + size) : null));
  const open = (x) => () => sentOpen(x);
  const news = files.filter((x) => !sentSlots.has(sentId(x))), signal = sentThumbs.signal;
  for (const x of news) sentSlots.set(sentId(x), sentSlot(x.f));
  if (news.length) {
    sentWhere(news).then((at) => news.forEach((x, n) => {
      if (at[n].state !== "gone") sentThumb(sentSlots.get(sentId(x)), at[n].path, signal);
    }));
  }
  const slot = (x, get) => {
    const had = sentSlots.get(sentId(x));
    const mark = had.querySelector(".sent-mark");
    if (mark && !get) mark.remove();
    if (!mark && get) had.appendChild(el("span", { class: "sent-mark" }, svgIcon("i-download")));
    return had;
  };
  const box = $("sent-bar").querySelector(".sent-files");
  const old = box.querySelector(".sent-strip"), left = was && old ? old.scrollLeft : 0;
  box.textContent = "";
  if (one) {
    box.appendChild(el("button", { type: "button", class: "sent-open", onclick: open(at) },
                       slot(at, false), text));
    if (sentKind(at.f.path) === "file") {
      box.appendChild(el("button", { type: "button", class: "sent-get",
                                     "aria-label": "Download " + names, onclick: open(at) },
                         svgIcon("i-download")));
    }
    return null;
  }
  // A mouse wheel turns one way only.
  const strip = el("div", { class: "sent-strip",
                            onwheel: (e) => { if (!e.deltaX) strip.scrollLeft += e.deltaY; } });
  let added = null;
  for (const x of files) {
    const name = baseName(x.f.path), get = sentKind(x.f.path) === "file";
    const tile = el("button", { type: "button", class: "sent-tile", title: name,
                                "aria-label": (get ? "Download " : "Open ") + name,
                                onclick: open(x) }, slot(x, get));
    strip.appendChild(tile);
    if (was && !added && !was.ids.has(sentId(x))) added = tile;
  }
  box.appendChild(strip);
  // The bar's group is the sheet's first.
  box.appendChild(el("button", { type: "button", class: "sent-open", onclick: sentSheetOpen }, text));
  strip.scrollLeft = left;
  return added;
}

// The explorer's tile square (entryRow, 28-file-explorer.js): the type's icon
// and extension until the picture is there, and for good when there is none to
// be had.
function sentSlot(f) {
  const name = baseName(f.path), badge = fileBadge(name);
  return el("span", { class: "file-slot" },
            el("span", { class: "file-ic" }, svgIcon(kindIcon(fileKind(name)))),
            badge ? el("span", { class: "file-badge" }, badge) : null);
}

async function sentThumb(slot, path, signal) {
  if (!slot || signal.aborted) return;
  const kind = fileKind(baseName(path));
  if (!["image", "video", "pdf"].includes(kind)) return;
  try {
    const r = await fetch(apiURL("api/fs/thumb?path=" + encodeURIComponent(path)),
                          { headers: authHeaders(), signal });
    if (!r.ok) return;
    const url = URL.createObjectURL(await r.blob());
    const img = el("img", { class: "file-thumb on", alt: "", draggable: "false" });
    img.src = url;
    await img.decode().finally(() => URL.revokeObjectURL(url));
    slot.classList.add("has-thumb");
    slot.replaceChildren(img);
    if (kind === "video") slot.appendChild(el("span", { class: "file-play" }, svgIcon("i-play")));
  } catch (e) {}   // replaced meanwhile, or no picture to be had: the icon stays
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
  $("sent-dismiss").addEventListener("click", () => {
    sentMark(sentGroup(), "x");
    sentSync();
    try {
      if (localStorage.getItem(SENT_HINT_KEY)) return;
      localStorage.setItem(SENT_HINT_KEY, "1");
    } catch (e) { return; }
    toast(pillQuery.matches ? "Still in Sent by Claude, in the explorer's menu"
                            : "Still in Sent by Claude, under the folder key", 4000);
  });
  $("sent-all").addEventListener("click", sentSheetOpen);
})();

// ---- everything sent in the session ------------------------------------------
// Opened by the bar's "All" key, the folder key's pop-up below, and the docked
// explorer's more menu.

let sentPlaces = null;      // sentWhere's answers by sentId, once the sheet has them
let sentSheetRun = null;    // the fill on screen: {obs, ctrl}
function sentSheetOn() { return $("sheet-sent").classList.contains("show"); }

async function sentSheetOpen() {
  // The list wants the keyboard's room; a draft stays in its box.
  if (touchOnly() && document.activeElement) document.activeElement.blur();
  sentPlaces = null;
  sentSheetFill();
  $("sent-list").scrollTop = 0;
  sentPlace();
  showSheet(true, "sheet-sent");
  const key = sentKey, files = sentFiles(sentList()), at = await sentWhere(files);
  if (key !== sentKey || !sentSheetOn()) return;
  sentPlaces = new Map(files.map((x, n) => [sentId(x), at[n]]));
  sentSheetFill();
}

// Newest group first. Thumbnails are asked for as they come into view, and not
// before it is known where the files are.
function sentSheetFill() {
  if (sentSheetRun) { sentSheetRun.obs.disconnect(); sentSheetRun.ctrl.abort(); }
  const box = $("sent-list"), ctrl = new AbortController(), slots = new Map();
  const obs = new IntersectionObserver((seen) => {
    for (const e of seen) {
      if (!e.isIntersecting) continue;
      obs.unobserve(e.target);
      sentThumb(e.target, slots.get(e.target), ctrl.signal);
    }
  }, { root: box, rootMargin: "200px" });
  sentSheetRun = { obs, ctrl };
  const groups = new Map();
  for (const x of sentFiles(sentList())) {
    if (!groups.has(x.s.group)) groups.set(x.s.group, []);
    groups.get(x.s.group).push(x);
  }
  const newest = (files) => Math.max(...files.map((x) => x.s.ts));
  const top = box.scrollTop;
  box.textContent = "";
  for (const files of [...groups.values()].sort((a, b) => newest(b) - newest(a))) {
    const said = [...new Set(files.map((x) => x.s.caption.trim()).filter(Boolean))].join(" · ");
    const ts = newest(files), grid = el("div", { class: "sent-grid" });
    for (const x of files) {
      const f = x.f, name = baseName(f.path), slot = sentSlot(f), get = sentKind(f.path) === "file";
      // One sent since the sheet was opened is where it was sent from.
      const at = sentPlaces && (sentPlaces.get(sentId(x)) || { path: f.path, state: "ok" });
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
      if (at && !gone) { slots.set(slot, at.path); obs.observe(slot); }
    }
    box.appendChild(el("section", {},
      el("div", { class: "sent-head" },
         el("span", { class: "sent-when" }, ts ? draftWhen(ts * 1000) : ""),
         el("span", { class: "sent-said" }, said)), grid));
  }
  box.scrollTop = top;
}

// ---- the folder key's pop-up ---------------------------------------------------
// The docked key bar's folder key asks which files: the ones Claude sent, or
// the explorer. The pill's key, beside a real pointer, opens the explorer as it
// always has (that pane's more menu has the sheet), and so does the bar's where
// there is no answer to be had from the server.

function sentPopOn() { return $("files-pop").classList.contains("show"); }

function filesKeyPressed() {
  if (pillQuery.matches || demoMode || !hasCapStrict("sent_files")) { openFilesAtCwd(); return; }
  if (sentPopOn()) { sentPopShow(false); return; }
  sentPopFill();
  sentPopShow(true);
  sentPlace();
}

function sentPopShow(on) {
  $("files-pop").classList.toggle("show", on);
  $("files-pop-scrim").classList.toggle("show", on);
  for (const k of $("keybar").querySelectorAll(".k-files")) k.setAttribute("aria-expanded", String(on));
}

function sentPopFill() {
  const n = sentFiles(sentList()).length, btn = $("btn-pop-sent");
  btn.setAttribute("aria-disabled", String(!n));
  btn.querySelector(".pop-label").textContent = n ? "Sent by Claude" : "Nothing sent yet";
  btn.querySelector(".pop-count").textContent = n || "";
}

// Both stand on the docked key bar's top edge, measured each time, so a
// keyboard under the bar is already counted: the sheet the screen's width and
// three quarters of the room there is (the wide layout's is a dialog, which
// takes neither), and the pop-up centred on its key as far as the screen's
// edges let it.
function sentPlace() {
  const scr = $("screen-term").getBoundingClientRect(), bar = $("keybar").getBoundingClientRect();
  if (!scr.height) return;
  $("sheet-sent").style.setProperty("--bar-top", bar.top + "px");
  $("sheet-sent").style.setProperty("--sent-max", Math.round((bar.top - scr.top) * 0.75) + "px");
  const pop = $("files-pop"), key = $("keybar").querySelector(".k-files");
  if (!sentPopOn() || !key) return;
  const k = key.getBoundingClientRect(), w = pop.offsetWidth;
  const left = k.left + k.width / 2 - w / 2 - scr.left;
  pop.style.left = Math.max(8, Math.min(left, scr.width - w - 8)) + "px";
  pop.style.bottom = (scr.bottom - bar.top + 6) + "px";
}

(function bindSentPop() {
  const pop = $("files-pop"), scrim = $("files-pop-scrim");
  for (const node of [pop, scrim]) {
    for (const ev of ["pointerdown", "mousedown"]) node.addEventListener(ev, (e) => e.preventDefault());
  }
  scrim.addEventListener("click", () => sentPopShow(false));
  $("btn-pop-sent").addEventListener("click", () => {
    if ($("btn-pop-sent").getAttribute("aria-disabled") === "true") return;
    sentPopShow(false);
    sentSheetOpen();
  });
  $("btn-pop-files").addEventListener("click", () => { sentPopShow(false); openFilesAtCwd(); });
  if (typeof ResizeObserver !== "undefined") new ResizeObserver(sentPlace).observe($("term-host"));
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || !sentPopOn()) return;
    e.preventDefault();
    e.stopImmediatePropagation();
    sentPopShow(false);
  }, true);
  $("btn-sent-close").addEventListener("click", () => showSheet(false));
})();

// The session on screen is going: nothing of its files stays up over the next.
function sentShut() {
  if (sentPopOn()) sentPopShow(false);
  if (sentSheetOn()) showSheet(false);
}

// A back while the pop-up or the sheet is up is theirs, not the terminal's
// under them. True when it was, one layer a time: a file opened from the sheet
// closes back to it.
function sentBack() {
  if (sentPopOn()) { sentPopShow(false); return true; }
  if (!sentSheetOn()) return false;
  if ($("viewer").classList.contains("show")) hideImage();
  else showSheet(false);
  return true;
}
