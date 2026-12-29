// ============================================================
// Files the agent sends
// ============================================================
// Claude Code can send the user files (its SendUserFile tool), and all its
// terminal shows of one is a card of text. The server reads the sends out of
// the conversation's log and pushes them down the attach socket as "sent"
// frames (sent_loop, app.py): all of the session's on every attach, then each
// as it is made. The newest gets a bar between the terminal and the composer,
// until it is dismissed or something newer is sent, or a tab of the explorer
// where that is docked beside the terminal. All of them are what a tap on a
// card is matched against (sentLinksOn, 08-links.js). A server too old to push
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

// ---- what this device did with a send ----------------------------------------
// By the send's id, newest last: "bar" for one the bar has shown, "x" for one
// dismissed, and a number for one whose file at that place opened in the
// explorer, which leaves the bar the others.
const SENT_SEEN_KEY = "pockettui_sent_seen";
const SENT_SEEN_MAX = 200;
function sentSeenAll() {
  let v = null;
  try { v = JSON.parse(localStorage.getItem(SENT_SEEN_KEY)); } catch (e) {}
  return Array.isArray(v) ? v.filter(Array.isArray) : [];
}
function sentSeen(id) {
  const hit = sentSeenAll().find((m) => m[0] === id);
  return hit ? hit[1] : null;
}
function sentMark(id, what) {
  const all = sentSeenAll().filter((m) => m[0] !== id);
  all.push([id, what]);
  try { localStorage.setItem(SENT_SEEN_KEY, JSON.stringify(all.slice(-SENT_SEEN_MAX))); } catch (e) {}
}

// ---- opening one -------------------------------------------------------------

// What a tap does with a file: the workspace's kinds (wsKindOf), less the
// editor. Whatever nothing here draws is downloaded.
function sentKind(path) {
  const kind = wsKindOf(path);
  return kind === "editor" ? "file" : kind;
}

// Sent files are often scratch files, gone by the time an old card is tapped.
// Only a plain "not there" counts: any other failure is the opener's to report.
async function sentExists(path, quiet) {
  let r;
  try {
    r = await fetch(apiURL("api/fs/download_link?path=" + encodeURIComponent(path)),
                    { cache: "no-store", headers: authHeaders() });
  } catch (e) { return true; }
  if (r.status !== 404) return true;
  if (!quiet) toast(baseName(path) + " no longer exists");
  return false;
}

async function sentOpen(f) {
  if (!(await sentExists(f.path))) return;
  const kind = sentKind(f.path), at = filesTabPane();
  if (kind === "file") downloadFile(f.path, baseName(f.path), f.size);
  else if (at) at.openTab(f.path);
  else if (kind === "media" || kind === "mesh") showImage(f.path);
  else if (kind === "pdf") filesActive().openPdf(f.path);
  else if (kind === "html") filesActive().openRendered(f.path);
  else openPathInExplorer(f.path);
}

// A new send with the explorer docked: its first file that opens in a tab does
// so, unasked, which is why a pane somebody is working in is left alone, and
// why a page, whose tab is the browser's, does not count.
function sentDockable(s) {
  const at = filesTabPane();
  if (!at || at.isBusy()) return -1;
  return s.files.findIndex((f) => at.canDownload(f.path)
    && ["media", "mesh", "pdf", "reader"].includes(sentKind(f.path)));
}

let sentDocking = "";     // the send being opened there
async function sentDock(s, i) {
  const key = sentKey;
  sentDocking = s.id;
  let ok = await sentExists(s.files[i].path, true);
  // The pane may have gone, or been taken up, while that was asked.
  ok = ok && key === sentKey && sentDockable(s) === i
    && !!(await filesTabPane().openTab(s.files[i].path));
  sentDocking = "";
  sentMark(s.id, !ok ? "bar" : s.files.length > 1 ? i : "x");
  sentSync();
}

// ---- the bar -----------------------------------------------------------------

let sentShown = "";       // what the bar holds, as a key
let sentThumbs = null;    // aborts the thumbnails of the row it holds

// The bar brought in line with the session on screen. Rows leave or come back
// to the terminal only when it appears or goes: its height is fixed, so other
// files or a thumbnail landing in it move nothing.
function sentSync() {
  const list = sentSends.get(sentKey) || [];
  sentSpellings = list.flatMap((s) => s.files.flatMap((f) =>
    [f.path].concat(f.also || []).map((text) => ({ text, path: f.path }))));
  let s = list[list.length - 1] || null;
  if (s && Date.now() - s.ts * 1000 > SENT_FRESH_MS) s = null;
  let seen = s ? sentSeen(s.id) : null;
  if (s && seen === null) {
    if (sentDocking === s.id) return;
    const i = sentDockable(s);
    if (i !== -1) { sentDock(s, i); return; }
    seen = "bar";
    sentMark(s.id, seen);
  }
  const files = !s || seen === "x" ? [] : s.files.filter((f, i) => i !== seen);
  const key = files.length ? s.id + " " + files.length : "";
  if (key && key !== sentShown) sentBuild(s, files);
  if (key) sentShown = key;
  const bar = $("sent-bar");
  if (bar.classList.contains("show") === !!key) return;
  bar.classList.toggle("show", !!key);
  // A flex sibling of the terminal, like the strip below it.
  refit(0);
}

function sentBuild(s, files) {
  if (sentThumbs) sentThumbs.abort();
  sentThumbs = new AbortController();
  const one = files.length === 1, f = files[0];
  const sizes = files.map((x) => x.size);
  const size = sizes.every((n) => typeof n === "number") ? fmtSize(sizes.reduce((a, b) => a + b, 0)) : "";
  const caption = s.caption.trim(), names = files.map((x) => baseName(x.path)).join(", ");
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
  const box = $("sent-bar").querySelector(".sent-files");
  box.textContent = "";
  if (one) {
    box.appendChild(el("button", { type: "button", class: "sent-open", onclick: open(f) },
                       sentSlot(f, false), text));
    if (sentKind(f.path) === "file") {
      box.appendChild(el("button", { type: "button", class: "sent-get",
                                     "aria-label": "Download " + names, onclick: open(f) },
                         svgIcon("i-download")));
    }
    return;
  }
  // A mouse wheel turns one way only.
  const strip = el("div", { class: "sent-strip",
                            onwheel: (e) => { if (!e.deltaX) strip.scrollLeft += e.deltaY; } });
  for (const x of files) {
    const name = baseName(x.path), get = sentKind(x.path) === "file";
    strip.appendChild(el("button", { type: "button", class: "sent-tile", title: name,
                                     "aria-label": (get ? "Download " : "Open ") + name,
                                     onclick: open(x) }, sentSlot(x, get)));
  }
  box.appendChild(strip);
  box.appendChild(el("button", { type: "button", class: "sent-open", onclick: open(f) }, text));
}

// The explorer's tile square (entryRow, 28-file-explorer.js): the type's icon
// and extension until the picture is there, and for good when there is none to
// be had. `get` marks one a tap downloads.
function sentSlot(f, get) {
  const name = baseName(f.path), kind = fileKind(name), badge = fileBadge(name);
  const slot = el("span", { class: "file-slot" },
                  el("span", { class: "file-ic" }, svgIcon(kindIcon(kind))),
                  badge ? el("span", { class: "file-badge" }, badge) : null,
                  get ? el("span", { class: "sent-mark" }, svgIcon("i-download")) : null);
  if (["image", "video", "pdf"].includes(kind)) sentThumb(slot, f.path, kind, sentThumbs.signal);
  return slot;
}

async function sentThumb(slot, path, kind, signal) {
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

(function bindSentBar() {
  const bar = $("sent-bar");
  // The key bar's rule: a press here must not take the focus from the terminal
  // or the composer, and the keyboard down with it.
  for (const ev of ["pointerdown", "mousedown"]) {
    bar.addEventListener(ev, (e) => e.preventDefault());
  }
  $("sent-dismiss").addEventListener("click", () => {
    const list = sentSends.get(sentKey) || [];
    if (list.length) sentMark(list[list.length - 1].id, "x");
    sentSync();
  });
})();
