// ============================================================
// Local paths and URLs as links
// ============================================================
// Any absolute or tilde-rooted path printed in a pane, not just the media ones:
// anchored at / or ~/ so a bare "logo.png" in prose is not a link, and stopped
// by whitespace and the punctuation that usually brackets a path in output.
//
// The leading group is what keeps a slash inside a word out of it — and/or,
// TCP/IP, 09/05/2026 — and it is a group rather than a lookbehind because an
// unsupported lookbehind is a parse error, not a failed match, and older
// WebKit would drop the whole script over it. Its width is subtracted back out
// in matchesOn, so the underline still covers the path alone.
const LOCAL_PATH_RE = /(?:^|[\s"'`(\[{<=:,])((?:~\/|\/)[^\s"'`()\[\]{}<>:;,]+)/g;

// http(s) only. Everything up to whitespace or a quote/angle is taken, and the
// trailing junk a terminal wraps around a URL is trimmed off afterwards by
// trimUrl(), which needs to see the closers to balance them.
const URL_RE = /https?:\/\/[^\s"'`<>]+/gi;

// How far logicalLine() will walk in each direction, to bound the cost of the
// hit-test that runs on every hover and every tap.
const LOGICAL_MAX_ROWS = 8;

// True when a row fills its width edge to edge, which is how tmux's repaint looks
// for a wrapped line: it emits continuation rows as hard newlines, so isWrapped is
// false on them and fullness is the only signal left that the text runs on.
function rowIsFull(line, cols) {
  return !!line && line.translateToString(false, 0, cols).trimEnd().length === cols;
}

// A path printed at 45 columns almost always wraps, so matching one buffer row at
// a time would only ever see fragments. Walk out to the whole logical line and
// match that; the pieces are joined without trimming, so every row contributes
// exactly `cols` characters and an offset into the joined string maps back to a
// cell by division. Returns null when the run is not in the buffer (a row can be
// scrolled out between the hover and this call).
//
// Two rows join when the next one's isWrapped is set (a soft wrap, which is what
// locally-typed input produces), when this one is full (tmux's hard-newline
// repaint), or when the pair has the shape of a program's own wrap that stops
// short of the edge (stitchAt). Joining too eagerly is harmless: the regex still
// needs a real /path.ext to produce a link, and it is anchored at / or ~ so a
// seam between two unrelated rows cannot invent one.
function rowsJoin(line, next, cols) {
  return next.isWrapped || rowIsFull(line, cols)
    || !!stitchAt(line.translateToString(false, 0, cols),
                  next.translateToString(false, 0, cols), cols);
}

function logicalLine(buf, y, cols) {
  let first = y;
  for (let n = 0; n < LOGICAL_MAX_ROWS && first > 1; n++) {
    const prev = buf.getLine(first - 2), cur = buf.getLine(first - 1);
    if (!prev || !cur || !rowsJoin(prev, cur, cols)) break;
    first--;
  }
  let text = "", last = first;
  for (;;) {
    const line = buf.getLine(last - 1);
    if (!line) return null;
    text += line.translateToString(false, 0, cols);
    const next = buf.getLine(last);
    if (!next || !rowsJoin(line, next, cols)) break;
    if (last - first >= LOGICAL_MAX_ROWS) break;
    last++;
  }
  return { text, first, last };
}

// Offset in the joined string -> 1-based buffer cell. Exact because every row
// was translated untrimmed to the full column count.
function cellAt(offset, first, cols) {
  return { x: (offset % cols) + 1, y: first + Math.floor(offset / cols) };
}

// How many leading spaces a continuation row may always hide at a seam. A program
// that wraps its own output (Claude Code's markdown, at pane width) indents the
// continuation by a couple of spaces, which lands mid-path and stops the regex.
// A deeper indent is hidden too when it is no deeper than where the wrapped text
// started on the row above: a numbered item's continuation sits 5 columns in, a
// nested bullet's 6, both under the path they continue. An indent deeper than
// that is a new block, not the rest of this one.
const MAX_STITCH_INDENT = 4;

// A bar a program repeats down the left of a block it wraps (Claude Code's
// blockquote draws "  ▎ " on every row). Hidden like an indent, but only where
// the row above has the same bar in the same column.
const STITCH_GUTTERS = "▎▍▌▏│┃";

// Where a path crosses from `row` into `next` (both untrimmed, `cols` wide), or
// null: {end} is how much of `row` the path runs through, {skip} how much of the
// front of `next` sits in front of its continuation.
//
// A full row that does not end in a space is the shape of a wrap, never of a
// sentence that merely filled the row. A row that stops short of the edge is a
// wrap only in one shape: Codex breaks a long path after a "/" or a "-" and
// starts the rest on the next row, so the row ends in one of those and the next
// row's first word is longer than the room left on this one; a wrapper only
// breaks what did not fit. A next row starting with "/" or "~" is a new path,
// not the rest of this one ("…/run_a/" over "/…/run_b/" in a listing).
function stitchAt(row, next, cols) {
  const end = row.trimEnd().length;
  if (!end) return null;
  let skip = 0;
  while (skip < cols && (next[skip] === " "
    || (STITCH_GUTTERS.indexOf(next[skip]) !== -1 && row[skip] === next[skip]))) skip++;
  // All-space continuation rows are not indents; leave them alone.
  if (skip >= cols) return null;
  const from = row.lastIndexOf(" ", end - 1) + 1;
  const aligned = skip <= Math.max(MAX_STITCH_INDENT, from);
  if (end === cols) return { end, skip: aligned ? skip : 0 };
  if (!aligned) return null;
  const last = row[end - 1], head = next[skip];
  if ((last !== "/" && last !== "-") || head === "/" || head === "~") return null;
  let word = next.indexOf(" ", skip);
  if (word === -1) word = cols;
  return word - skip > cols - end ? { end, skip } : null;
}

// The logical line rewritten for matching, with a map back to joined offsets.
// At each seam stitchAt accepts, the continuation's indent (and, for a row that
// stopped short, the padding after it) is dropped, so the two halves of a path
// meet. `map[i]` is the joined offset of stitched character i; the elided cells
// are exactly those the map skips, and the ranges built from it still cover them
// because they sit between two kept offsets. `cuts` is where each row ends in
// the stitched text, for matchesOn's row-boundary passes.
function stitchedText(text, cols) {
  let out = "", map = [], cuts = [], skip = 0;
  for (let at = 0; at < text.length; at += cols) {
    const row = text.slice(at, at + cols), next = text.slice(at + cols, at + 2 * cols);
    const seam = next ? stitchAt(row, next, cols) : null;
    const end = seam ? seam.end : cols;
    for (let i = skip; i < end; i++) {
      out += row[i];
      map.push(at + i);
    }
    cuts.push(out.length);
    skip = seam ? seam.skip : 0;
  }
  return { text: out, map, cuts };
}

// Every image path on the logical line through buffer row y, as {path, start, end}
// in 1-based buffer cells (end inclusive). Empty when the row is out of buffer.
//
// Matched over the joined text, then over the text cut back to each row boundary.
// The extra passes are what a wrong join costs: a path that ends exactly at a row
// edge is glued to whatever the next row starts with, and the trailing \b then
// rejects it ("…/plot.png" + "and then" reads as "…/plot.pnga"). Cutting at the
// boundary recovers that path, and a match the join found survives too, so a real
// wrapped path and a coincidentally-full row both come out right.
//
// The same passes run again over the stitched text, which is the only way an
// indent-wrapped path is ever whole. Matches from both come back as joined-offset
// ranges and compete: overlapping ones collapse to the longest, so the stitched
// full path swallows the bare "/000000.mp4" fragment its last row would match on
// its own, while a row that genuinely holds two paths keeps both.
//
// `trim` shortens a raw match to the link text; `prefer`, when given, breaks
// the overlap in favour of a match it accepts however short (see localPathsOn).
function matchesOn(y, re, trim, prefer) {
  const buf = term.buffer.active, cols = term.cols;
  const logical = logicalLine(buf, y, cols);
  if (!logical) return [];

  const stitched = stitchedText(logical.text, cols);
  const found = [];
  const rows = logical.last - logical.first + 1;
  for (const src of [{ text: logical.text, map: null }, stitched]) {
    for (let r = rows; r >= 1; r--) {
      const text = src.text.slice(0, src.cuts ? src.cuts[r - 1] : r * cols);
      re.lastIndex = 0;
      let m;
      while ((m = re.exec(text)) !== null) {
        // A regex that captures puts the link text in group 1 and only the
        // leading boundary ahead of it, so the group's own start is the match's
        // start less whatever preceded it.
        const raw = m.length > 1 ? m[1] : m[0];
        const at = m.index + m[0].length - raw.length;
        const path = trim ? trim(raw) : raw;
        if (!path) continue;
        const last = at + path.length - 1;
        found.push({
          path: path,
          from: src.map ? src.map[at] : at,
          to: src.map ? src.map[last] : last,
          prefer: prefer && prefer(path) ? 1 : 0,
        });
      }
    }
  }

  // Preferred first, then longest (by the cells it covers), then keep a match
  // only where it does not overlap one already kept.
  found.sort((a, b) => (b.prefer - a.prefer)
    || (b.to - b.from) - (a.to - a.from) || a.from - b.from);
  const kept = [];
  for (const f of found) {
    if (kept.some(k => f.from <= k.to && k.from <= f.to)) continue;
    kept.push(f);
  }

  return kept
    .sort((a, b) => a.from - b.from)
    .map(f => ({
      path: f.path,
      from: f.from,
      to: f.to,
      start: cellAt(f.from, logical.first, cols),
      // `to` is the last cell of the match, so the range is inclusive already.
      end: cellAt(f.to, logical.first, cols),
    }));
}

// Media outranks the longer match a coincidentally-full row can glue onto it.
// The old image-only regex ended in \b, which rejected "/x/plot.png" + the next
// row's first word outright and left the row-boundary pass to find the real
// path; nothing in a general path regex says where a path stops, so the
// preference says it instead — and a genuinely wrapped media path is still the
// longer of the two matches that both end in the extension.
function localPathsOn(y) {
  return matchesOn(y, LOCAL_PATH_RE, trimPath, isMediaPath);
}

function urlsOn(y) {
  return matchesOn(y, URL_RE, trimUrl);
}

function isMediaPath(path) {
  return FILES_MEDIA_RE.test(path);
}

// Closers and sentence punctuation the terminal wrapped around the link rather
// than the link carrying them. Trailing punctuation goes unconditionally; a
// closing bracket goes only when the text has no matching opener, so a wiki
// link like /wiki/Foo_(bar) keeps its paren.
const URL_TRAIL_RE = /[.,;:!?'"]+$/;
// A path's own character class already keeps , ; : and the quotes out of the
// match, so what is left to shed is sentence punctuation and the glyph a shell
// prints right after the directory it is sitting in ("~/work/proj$ ").
const PATH_TRAIL_RE = /[.!?'"$%#]+$/;
const URL_CLOSERS = { ")": "(", "]": "[", "}": "{" };

function trimTrailing(raw, trailRe) {
  let text = raw;
  for (;;) {
    const trimmed = text.replace(trailRe, "");
    const closer = URL_CLOSERS[trimmed.slice(-1)];
    if (closer) {
      const open = trimmed.split(closer).length - 1;
      const close = trimmed.split(trimmed.slice(-1)).length - 1;
      if (close > open) { text = trimmed.slice(0, -1); continue; }
    }
    if (trimmed === text) break;
    text = trimmed;
  }
  return text;
}

function trimUrl(raw) {
  const url = trimTrailing(raw, URL_TRAIL_RE);
  // Nothing past the scheme is not a link.
  return /^https?:\/\/[^\/]/i.test(url) ? url : "";
}

// Trimming can eat a match back to its anchor ("/." -> "/"), and a bare root is
// not something anyone printed to be opened.
function trimPath(raw) {
  const path = trimTrailing(raw, PATH_TRAIL_RE);
  return /^(?:~\/|\/)./.test(path) ? path : "";
}

// Both kinds of link on a row, URLs first. A URL holds slash-anchored
// substrings that LOCAL_PATH_RE also matches (https://x.com/a.png), so a path
// inside a URL's cells is dropped and the whole URL wins; a real local path
// (~/ or /) never overlaps one.
function linksOn(y) {
  const urls = urlsOn(y).map(f => ({ ...f, url: f.path }));
  const paths = localPathsOn(y).filter(p => !urls.some(u => p.from <= u.to && u.from <= p.to));
  return urls.concat(paths).sort((a, b) => a.from - b.from);
}

// ---- files the agent sent ---------------------------------------------------
// Claude Code prints a sent file as a table, the path in a column of its own:
// too long for the column, it goes on in the same column of the next row, with
// the next column's text in between. No rule about wrapped lines puts that
// back together, but the paths themselves are known (53-sent-files.js), so
// they are looked for instead: a known path laid out as pieces that start in
// one column on rows that follow each other, and used up to its last character.

// {text, path, x}: every way a sent file's path may be printed, the path, and
// the send it is from (sentFiles, 53-sent-files.js).
let sentSpellings = [];
// The most rows one path is followed over.
const SENT_MAX_ROWS = 16;

// A row's text, with the cell each character sits in: a wide character is two
// cells and one character, a combining mark none of its own.
function sentRow(y) {
  const cols = term.cols, line = y > 0 ? term.buffer.active.getLine(y - 1) : null;
  if (!line) return null;
  let text = line.translateToString(false, 0, cols), cells = null;
  if (text.length !== cols) {
    text = ""; cells = [];
    for (let x = 0; x < cols; x++) {
      const c = line.getCell(x);
      const s = !c || c.getWidth() === 0 ? "" : c.getChars() || " ";
      for (let i = 0; i < s.length; i++) cells.push(x);
      text += s;
    }
  }
  return { text, cell: (i) => (cells ? cells[i] : i),
           at: (x) => (cells ? cells.indexOf(x) : x) };
}

// The pieces of `text` from character `i` of row `y` on, one per row as
// 0-based cells, or null when it is not the whole of it that is printed there.
function sentPieces(rowAt, text, y, i) {
  const col = rowAt(y).cell(i), out = [];
  for (let used = 0, r = rowAt(y); r; r = rowAt(++y), i = r ? r.at(col) : -1) {
    let n = 0;
    while (i >= 0 && used + n < text.length && r.text[i + n] === text[used + n]) n++;
    if (!n || out.length === SENT_MAX_ROWS) return null;
    out.push({ y, from: r.cell(i), to: r.cell(i + n - 1) });
    used += n;
    const rest = r.text.slice(i + n, i + n + 2);
    // Not the start of a longer path or name.
    if (used === text.length) return /^(?:[\w\/~-]|\.\w)/.test(rest) ? null : out;
    // A piece ends where its column does.
    if (rest && rest[0] !== " ") return null;
    // A break at a space takes the space with it.
    if (!rest && text[used] === " ") used++;
  }
  return null;
}

// The sent files printed through row y, a link for each row's piece.
function sentLinksOn(y) {
  const rows = new Map(), out = [];
  const rowAt = (n) => {
    if (!rows.has(n)) rows.set(n, sentRow(n));
    return rows.get(n);
  };
  for (let top = y; sentSpellings.length && top > y - SENT_MAX_ROWS && rowAt(top); top--) {
    const text = rowAt(top).text;
    for (const s of sentSpellings) {
      for (let i = text.indexOf(s.text[0]); i !== -1; i = text.indexOf(s.text[0], i + 1)) {
        if (i && /[\w\/.~-]/.test(text[i - 1])) continue;
        const got = sentPieces(rowAt, s.text, top, i);
        if (!got || got[got.length - 1].y < y) continue;
        for (const p of got) {
          out.push({ path: s.path, sent: s.x || true, start: { x: p.from + 1, y: p.y },
                     end: { x: p.to + 1, y: p.y } });
        }
      }
    }
  }
  return out;
}

// Every link a row has: a sent file takes the place of whatever the rules
// above made of the same cells.
function linksAt(y) {
  const sent = sentLinksOn(y), links = linksOn(y);
  if (!sent.length) return links;
  const pos = (p) => p.y * term.cols + p.x;
  return sent.concat(links.filter((f) => !sent.some((s) =>
    pos(f.start) <= pos(s.end) && pos(s.start) <= pos(f.end))));
}

// The one place both ways of tapping a link end up: xterm resolves the link
// under the pointer itself, while a touch never delivers the mousemove it wants
// and 22-drag-scroll.js hit-tests the tap's own cell instead. Two call sites,
// one meaning.
function activateLink(link) {
  if (link.sent) {
    sentReady(link.sent, wsKindOf(link.path)).then((path) => { if (path) activateLink({ path }); });
    return;
  }
  if (link.url) {
    if (browsePaneWanted(link.url)) openBrowser(link.url);
    else openUrl(link.url);
    return;
  }
  // Media keeps the viewer it has always opened: the picture is what the tap
  // was for, not the folder it happens to live in.
  if (isMediaPath(link.path)) { showImage(link.path); return; }
  openPathInExplorer(link.path);
}

function provideTermLinks(y, callback) {
  const links = linksAt(y)
    // xterm asks per row and drops what does not cover the row it asked about.
    .filter(f => f.start.y <= y && f.end.y >= y)
    .map(f => ({
      text: f.path,
      range: { start: f.start, end: f.end },
      activate: () => activateLink(f),
    }));
  callback(links.length ? links : undefined);
}

// The link at a 1-based cell, or null. A wrapped match spans rows, so the cell
// is compared as a linear position rather than per-row.
function linkAt(x, y) {
  const cols = term.cols;
  const pos = y * cols + x;
  return linksAt(y).find(f =>
    f.start.y * cols + f.start.x <= pos && pos <= f.end.y * cols + f.end.x) || null;
}

// Which of the two things a tapped URL can do. A host only the workstation can
// reach — its own localhost, a box on its LAN, an intranet name — is what the
// in-app browser exists for: the phone cannot open it at all, and the pane
// reaches it through the proxy on the backend (42-browser.js). A public URL
// keeps the new tab it has always opened, which is a better browser than a
// sandboxed frame.
//
// Suffixes rather than a registry: these four are the names a LAN hands out,
// and nothing on the public internet answers to them.
const PRIVATE_HOST_SUFFIXES = [".local", ".internal", ".lan", ".home.arpa"];

// The computer this app is already talking to. Whatever it serves is as
// reachable from the pane as its own loopback is, and a tailnet name is not
// something the phone's browser would resolve on another network.
function backendHost() {
  try { return new URL(apiURL(""), location.href).hostname.toLowerCase(); }
  catch (e) { return ""; }
}

// One pure test, on the hostname the URL parser handed over — brackets and all
// for an IPv6 literal, which is the form it keeps.
function isPrivateHost(host) {
  const h = (host || "").toLowerCase().replace(/\.$/, "");
  if (!h) return false;
  if (h === "localhost" || h.endsWith(".localhost") || h === "0.0.0.0") return true;
  if (h.charAt(0) === "[") {
    const ip = h.slice(1, -1);
    // Loopback and the unspecified address, then ULA (fc00::/7) and
    // link-local (fe80::/10) — the v6 halves of the v4 ranges below.
    if (ip === "::1" || ip === "::") return true;
    return /^f[cd][0-9a-f]{0,2}:/.test(ip) || /^fe[89ab][0-9a-f]?:/.test(ip);
  }
  const m = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(h);
  if (m) {
    const a = +m[1], b = +m[2];
    return a === 127                              // loopback
        || a === 10                               // 10/8
        || (a === 172 && b >= 16 && b <= 31)      // 172.16/12
        || (a === 192 && b === 168)               // 192.168/16
        || (a === 169 && b === 254);              // link-local
  }
  // A name with no dot in it is a LAN name: the public DNS root has none.
  if (h.indexOf(".") === -1) return true;
  return PRIVATE_HOST_SUFFIXES.some((sfx) => h.endsWith(sfx)) || h === backendHost();
}

// Whether this tap belongs to the pane rather than to a new tab. On a two-pane
// layout every http(s) URL does: a link printed in the terminal is on the
// computer, and the founder's rule is that it opens there rather than in the
// browser of whatever device is holding the app. Public sites are proxied the
// same way, and the pane's "Open in tab" button is the way out to the device's
// own browser. Strictly gated on the capability for the reason the relay is:
// a server too old for api/browse would 404 the mint and leave the tap doing
// nothing at all. (isPrivateHost is still the list browserNormalize picks a
// typed address's scheme from, 42-browser.js.)
function browsePaneWanted(raw) {
  // Two-pane layouts only: the phone has no way into the pane at all
  // (founder, 2026-09-21), so a tap there keeps the new-tab relay it had.
  if (!isWideLayout()) return false;
  if (demoMode || needsSetup() || !hasCapStrict("browse")) return false;
  let u;
  try { u = new URL(raw); } catch (e) { return false; }
  return u.protocol === "http:" || u.protocol === "https:";
}

// A URL printed by a program running on the workstation names a host this phone
// cannot reach. cfg.backend, when set, is the phone's actual route to that
// workstation (e.g. a tailscale hostname), so it takes priority over the page's
// own host; loc is only the fallback for a same-origin deploy. The scheme is
// left alone: a dev server on cfg.backend may speak plain http while the page
// itself is https, and a top-level navigation to http is not blocked the way a
// subresource fetch would be. Port, path and query are the URL's own.
const LOCAL_HOSTS = ["localhost", "127.0.0.1", "[::1]", "::1", "0.0.0.0"];

function localizeUrl(raw, loc) {
  let u;
  try { u = new URL(raw); } catch (e) { return raw; }
  if (LOCAL_HOSTS.indexOf(u.hostname.toLowerCase()) === -1) return raw;
  let targetHost = loc.hostname;
  if (cfg.backend) {
    try { targetHost = new URL(cfg.backend).hostname; } catch (e) { targetHost = loc.hostname; }
  }
  if (!targetHost || LOCAL_HOSTS.indexOf(targetHost.toLowerCase()) !== -1) return raw;
  u.hostname = targetHost;
  return u.href;
}

// Rewriting the host is only half of it: the dev server that printed the URL
// has most likely bound 127.0.0.1 (Vite, Flask, uvicorn, Gradio, Jupyter and
// TensorBoard all do), so the rewritten link is refused. This asks the computer
// to bind the same port number on the address the link now names and relay it
// to that loopback listener — the URL itself stays exactly as rewritten.
//
// Fired and not awaited: the anchor click below has to happen inside this tap's
// own gesture or iOS Safari swallows the new tab. keepalive so the request
// survives the page going to the background behind the tab that just opened.
// Nothing is shown either way — the answer arrives after the link has opened,
// and a failed relay leaves the tap doing exactly what it did before.
// hasCapStrict, not hasCap: a server too old for the map 404s this POST.
function requestRelay(url) {
  if (demoMode || needsSetup() || !hasCapStrict("relay")) return;
  let u;
  try { u = new URL(url); } catch (e) { return; }
  const port = u.port ? parseInt(u.port, 10) : (u.protocol === "https:" ? 443 : 80);
  try {
    fetch(apiURL("api/relay"), {
      method: "POST", cache: "no-store", keepalive: true,
      headers: authHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({ host: u.hostname, port: port }),
    }).catch(() => {});
  } catch (e) {
    // An unreachable backend is the terminal banner's news, not this tap's.
  }
}

// Opens in the phone's browser. Not window.open: Safari's noopener path opens
// a blank tab and returns null, so we go straight for a synchronous anchor
// click, which iOS still counts as a user gesture from this handler.
function openUrl(raw) {
  const url = localizeUrl(raw, location);
  // Only when the host actually moved. A same-origin desktop tapping its own
  // localhost link reaches the dev server directly, and there is nothing to relay.
  if (url !== raw) requestRelay(url);
  const a = document.createElement("a");
  a.href = url;
  a.target = "_blank";
  a.rel = "noopener";
  a.style.display = "none";
  document.body.appendChild(a);
  a.click();
  a.remove();
}

// The overlay opens under the finger, so the click the browser synthesizes for
// the opening tap lands on it. Clicks up to this timestamp belong to that tap
// and must not be read as a dismiss.
let viewerOpenedAt = 0;

const VIDEO_EXT_RE = /\.(?:mp4|webm|mov)$/i;
// The viewer's third tenant, and the only one it does not render itself: a
// PDF goes into a frame and the browser's own reader draws it. Only ever on a
// two-pane layout — see openPdf (28-file-explorer.js) for what a phone does
// instead.
const PDF_EXT_RE = /\.pdf$/i;
// The fourth: meshes and point clouds, drawn by 48-mesh-viewer.js into a
// canvas of its own. Here rather than there so the kind below, and the
// explorer's open, can read it whichever fragment comes first.
const MESH_EXT_RE = /\.(?:ply|obj|stl|glb|gltf|pcd|xyz|pts|off|npy|npz)$/i;

// Which of the four the overlay is showing. The name alone says it: the path
// is all a tap carries, and it is what the tile, the row and the terminal link
// all agree on.
function viewerKind(path) {
  if (VIDEO_EXT_RE.test(path)) return "video";
  if (MESH_EXT_RE.test(path)) return "mesh";
  return PDF_EXT_RE.test(path) ? "pdf" : "image";
}

// What the overlay is showing, and which fill is allowed to land in it. The
// path rather than the src is the identity: every open mints its own signed
// URL, so two views of one file never carry the same string.
let viewerPath = "";
// The set the file is one of, when there is one to page through
// (54-sent-paging.js).
let viewerPager = null;
let viewerFill = 0;
// The model on show (meshMount's handle) and the open still loading one,
// which putting the overlay away abandons.
let viewerMesh = null;
let viewerMeshLoad = null;
// The PDF in the frame (pdfFrameOpen's handle), which dropFrame lets go of.
let viewerPdf = null;

// A model holds a WebGL context, its buffers and its textures, none of which
// the page gets back until they are handed back, so leaving one is a teardown
// rather than a hide.
function dropMesh() {
  if (viewerMeshLoad) viewerMeshLoad.abort();
  viewerMeshLoad = null;
  if (viewerMesh) viewerMesh.destroy();
  viewerMesh = null;
  $("viewer-mesh").style.display = "none";
}

// Dropping the bytes takes the failure handler with it: the handler belongs to
// the load it was attached for, and left behind it can read a clear as that
// load failing — closing the overlay the next tap just opened.
function dropSrc(el) {
  el.onerror = el.onload = el.onloadedmetadata = null;
  el.removeAttribute("src");
}

// The frame is a browsing context of its own, and a browsing context's
// navigations land on this document's history: dropping its src navigates it
// to about:blank and loading the next PDF into it navigates it again, so a
// file looked at and closed would leave two back presses that go nowhere.
// Replacing the element takes the context away instead — the document goes,
// and the entries it owned go with it — and a frame that has never navigated
// spends nothing on its first load. Measured in Chrome: emptying the frame in
// place cost one entry per open and one per close.
function dropFrame() {
  if (viewerPdf) { viewerPdf.drop(); viewerPdf = null; }
  const frame = $("viewer-frame");
  const fresh = frame.cloneNode(false);
  fresh.removeAttribute("src");
  frame.replaceWith(fresh);
}

// ---- a PDF in a frame ---------------------------------------------------------
// The viewer's and the workspace's alike. A signed link (api/file_link) is
// checked on every request and runs out after an hour, and a frame fetches
// its document again whenever it is put back into the page (a tab moved to
// another group) or the browser reloads it by
// itself after a sleep: an hour on, that fetch is answered 403 "expired" and
// the frame shows the answer instead of the PDF. So where it can, the frame
// is given a copy of the file in memory: the bytes come once over the
// header-authenticated route meshMount uses, and a blob: address of them is
// something the backend can never expire. Two cases keep the link: a file
// past PDF_MEMORY_MAX, which is not worth holding in the page, and WebKit,
// where a PDF from memory in a frame has never been tried and the link is
// what works today. A link frame heals instead (pdfHeal).
const PDF_MEMORY_MAX = 100 * 1024 * 1024;

// Safari, and every browser on iOS and iPadOS, which are all WebKit inside.
function pdfFrameWebKit() {
  return a2hsPlatform() === "ios"
    || /^Safari /.test(parseUA(navigator.userAgent, navigator.maxTouchPoints).browser);
}

// A signed link for the handle's file. Its age counts from the moment the
// request leaves, so the expiry read from it is never later than the server's.
async function pdfMint(h) {
  const at = Date.now();
  try {
    const r = await fetch(apiURL("api/file_link?path=" + encodeURIComponent(h.path)),
                          { cache: "no-store", headers: authHeaders() });
    if (r.status === 401) return "auth";
    if (!r.ok) return "fail";
    const d = await r.json();
    h.url = apiURL(d.url);
    h.minted = at;
    h.ttl = d.expires_in * 1000;
    return "ok";
  } catch (e) {
    return "fail";
  }
}

// A new frame for the handle, its src set before it is in the page: a frame's
// first load spends no history entry, every later navigation of it does
// (dropFrame), so a frame is never pointed somewhere a second time — a
// changed address is a frame of its own. Every load after a link frame's
// first is a fetch the link has to answer again, and the one sign a frame
// gives from outside: the shell may be on another origin than the backend,
// so what the frame is showing cannot be read.
function pdfFrameMake(h) {
  const f = h.make(h.frame);
  f.src = h.blob || h.url;
  if (!h.blob) {
    let loads = 0;
    f.addEventListener("load", () => { if (++loads > 1 && f === h.frame) pdfHeal(h); });
  }
  h.frame = f;
  return f;
}

// A link frame whose link has run out gets a new link in a new frame. Only
// then: a frame still on a good link is never reloaded, and nothing reloads
// on a timer, either of which would lose the page being read. One new link
// per lapse, so a frame that keeps loading cannot keep the mint busy.
async function pdfHeal(h) {
  if (h.dead || h.blob || Date.now() < h.minted + h.ttl || h.healed === h.minted) return;
  h.healed = h.minted;
  const got = await pdfMint(h);
  if (got === "auth") { rejectToken(); return; }
  if (got !== "ok" || h.dead) return;
  const old = h.frame;
  old.replaceWith(pdfFrameMake(h));
}

// The PDF at `path` in a frame: `make` builds an empty frame, not yet in the
// page, given the frame it is to replace (none for the first), and `put` puts the first one where it belongs; `live` says whether
// the open is still wanted, asked after every wait. Answers {h} — the handle,
// whose attached() a caller runs after putting the frame back into the page
// and whose drop() lets go of it — or {auth} when the pairing was refused, or
// {gone} when the open was given up, or {} when the file could not be had.
async function pdfFrameOpen(path, make, put, live) {
  const h = { path, make, frame: null, blob: "", url: "", minted: 0, ttl: 0,
              healed: -1, dead: false };
  h.attached = () => pdfHeal(h);
  h.drop = () => {
    h.dead = true;
    if (h.blob) URL.revokeObjectURL(h.blob);
  };
  if (!pdfFrameWebKit()) {
    // The size from the answer's head, before the body is read: too large,
    // or not said, and the body is left unread for the link. Any failure but
    // the pairing's tries the link as well.
    const stop = new AbortController();
    let r = null;
    try {
      r = await fetch(apiURL("api/fs/download?path=" + encodeURIComponent(path)),
                      { cache: "no-store", headers: authHeaders(), signal: stop.signal });
    } catch (e) {}
    if (r && r.status === 401) return { auth: true };
    const len = r && r.ok ? r.headers.get("Content-Length") : null;
    if (len !== null && Number(len) <= PDF_MEMORY_MAX) {
      try {
        const b = await r.blob();
        h.blob = URL.createObjectURL(b.slice(0, b.size, "application/pdf"));
      } catch (e) {}
    } else {
      stop.abort();
    }
    if (!live()) { h.drop(); return { gone: true }; }
  }
  if (!h.blob) {
    const got = await pdfMint(h);
    if (got === "auth") return { auth: true };
    if (!live()) { h.drop(); return { gone: true }; }
    if (got !== "ok") return {};
  }
  put(pdfFrameMake(h));
  return { h };
}

function showImage(path, pager = null) {
  // Going on to the next of a set is not another opening.
  const paged = !!pager && pager === viewerPager;
  // Beside a terminal the docked explorer has it, as a tab of its workspace
  // (filesTabPane, 28-file-explorer.js).
  const at = paged ? null : filesTabPane();
  if (at) { at.openTab(path); return; }
  if (!paged) {
    usageCount("viewer");
    viewerOpenedAt = Date.now();
    pagerStop();
  }
  const kind = viewerKind(path);
  // Re-opening the same path (mouse users get both the link and the tap path)
  // would otherwise reload and re-decode it.
  const fresh = viewerPath !== path;
  // Before anything reads the elements: whenever the frame is not going on
  // showing what it already holds, it is replaced rather than emptied, and
  // every reference below has to be to the element that survives.
  if (fresh || kind !== "pdf") dropFrame();
  if (fresh || kind !== "mesh") dropMesh();
  const img = $("viewer-img"), video = $("viewer-video"), frame = $("viewer-frame");
  viewerPath = path;
  viewerZoom.reset();
  const on = kind === "video" ? video : kind === "pdf" ? frame : kind === "mesh" ? null : img;
  // The two that are not showing go away empty: a video left with a src keeps
  // its decoder running off-screen, and a frame left with one keeps a whole
  // document alive behind the picture that replaced it.
  for (const el of [img, video, frame]) {
    if (el === on) continue;
    el.style.display = "none";
    if (el === video) video.pause();
    dropSrc(el);
  }
  if (on) on.style.display = on === img ? "" : "block";
  else $("viewer-mesh").style.display = "block";
  if (fresh && on) {
    if (on === video) video.pause();
    dropSrc(on);
  }
  $("btn-viewer-download").style.display = canDownload(path) ? "" : "none";
  // The PDF's own toolbar is what this class is for (styles.css).
  $("viewer").classList.toggle("pdf", kind === "pdf");
  $("viewer-name").textContent = kind === "pdf" ? baseName(path) : "";
  $("viewer").classList.add("show");
  if (pager && !paged) pagerStart(pager);
  if (fresh) fillViewer(path, kind);
}

// The tag fetches the bytes itself and a tag carries no pairing header, so the
// src is a signed URL an authenticated mint hands back — the explorer's
// download takes the same route, for the same reason. Started rather than
// awaited so showImage() stays the synchronous call its callers make; opening
// something else while a mint is in flight wins, and the late answer is
// dropped instead of overwriting what is now on screen.
async function fillViewer(path, kind) {
  const fill = ++viewerFill;
  // A model is parsed here rather than handed to a tag, so it takes the
  // header-authenticated route and needs no link; meshMount says its own
  // failures.
  if (kind === "mesh") {
    const load = viewerMeshLoad = new AbortController();
    const h = await meshMount($("viewer-mesh"), path, { signal: load.signal });
    if (load.signal.aborted || fill !== viewerFill) { if (h) h.destroy(); return; }
    viewerMeshLoad = null;
    if (!h) { hideImage(); return; }
    viewerMesh = h;
    return;
  }
  const fail = () => {
    // One of a set that will not load is no reason to put the others away.
    if (viewerPager && viewerPager.items.length > 1) {
      viewerPager.cur.failed = true;
      pagerFill(viewerPager);
    } else hideImage();
    toast(kind === "video" ? "Couldn't load video"
          : kind === "pdf" ? "Couldn't load PDF" : "Couldn't load image");
  };
  // A PDF in memory where it can be, else on a link that heals (pdfFrameOpen);
  // the frame showImage left in place is the one it takes over.
  if (kind === "pdf") {
    // A heal while the frame is parked (viewerStash) clones the parked one, so
    // the new frame is parked too.
    const got = await pdfFrameOpen(path, (old) => (old || $("viewer-frame")).cloneNode(false),
                                   (f) => $("viewer-frame").replaceWith(f),
                                   () => fill === viewerFill);
    if (got.auth) { if (fill === viewerFill) hideImage(); rejectToken(); return; }
    if (got.gone) return;
    if (!got.h) { fail(); return; }
    viewerPdf = got.h;
    return;
  }
  // One of a set may have its link already.
  let url = viewerPager ? await pagerLink(viewerPager) : "";
  if (fill !== viewerFill) return;
  if (!url) try {
    const r = await fetch(apiURL("api/file_link?path=" + encodeURIComponent(path)),
                          { cache: "no-store", headers: authHeaders() });
    // rejectToken() says what happened and asks for the code, so no toast here.
    if (r.status === 401) { if (fill === viewerFill) hideImage(); rejectToken(); return; }
    if (!r.ok) throw new Error("HTTP " + r.status);
    url = apiURL((await r.json()).url);
  } catch (e) {
    if (fill === viewerFill) fail();
    return;
  }
  if (fill !== viewerFill) return;
  const el = kind === "video" ? $("viewer-video") : $("viewer-img");
  el.onerror = fail;
  if (viewerPager) {
    const p = viewerPager, s = p.cur;
    el[kind === "video" ? "onloadedmetadata" : "onload"] = () => pagerReady(p, s);
  }
  el.src = url;
}

function hideImage() {
  $("viewer").classList.remove("show");
  viewerPath = "";
  dropRest();
  pagerStop();
  // Anything still on its way to the overlay is no longer wanted.
  viewerFill++;
  viewerZoom.reset();
  // Drop the decoded image rather than hold a screenshot's worth of memory for
  // the rest of the session.
  dropSrc($("viewer-img"));
  // Pause and release the video decoder too, or it keeps running off-screen.
  const video = $("viewer-video");
  video.pause();
  dropSrc(video);
  // And the document the frame was holding, for the same reason — plus the
  // history entries it would otherwise leave behind.
  dropFrame();
  dropMesh();
  $("viewer").classList.remove("pdf");
}

// ---- putting the overlay away (see fileViews in 09-image-viewer.js) --------
// The path is the whole of the state: the media itself is a signed link the
// restore mints again, and the zoom is at rest by the time a rail switch can
// happen. Same shape as the editor's and the reader's, so stashFileView can
// treat the three alike. A PDF that has landed is the exception: its frame
// stays in the overlay, hidden and without the id, and goes into the record
// with its handle, since a frame taken out of the document loads again and the
// reader would be back on the first page. An empty frame takes the id for
// whatever the overlay shows next.
function viewerStash() {
  const s = { path: viewerPath, pager: viewerPager };
  if (viewerPdf) {
    const frame = viewerPdf.frame;
    const fresh = frame.cloneNode(false);
    fresh.removeAttribute("src");
    frame.removeAttribute("id");
    frame.style.display = "none";
    frame.before(fresh);
    s.pdf = viewerPdf;
    viewerPdf = null;
  }
  hideImage();
  return s;
}

function viewerRestore(s) {
  // The parked frame takes the id back from the empty one, and showImage, on
  // the path it is already showing, shows it as it is.
  if (s.pdf) {
    hideImage();
    $("viewer-frame").remove();
    s.pdf.frame.id = "viewer-frame";
    viewerPdf = s.pdf;
    viewerPath = s.path;
  }
  showImage(s.path, s.pager);
}

// A record that will never be restored lets its parked frame go.
function viewerRelease(s) {
  if (!s || !s.pdf) return;
  s.pdf.drop();
  s.pdf.frame.remove();
}

$("btn-viewer-close").addEventListener("click", hideImage);
// The PDF bar's arrow, the same close.
$("btn-viewer-back").addEventListener("click", hideImage);
// The media as a file. stopPropagation because the overlay below reads any
// click off the image or the video as a dismiss, and saving it is not leaving
// it; the size is not known here, so downloadFile() takes the browser's route.
$("btn-viewer-download").addEventListener("click", (e) => {
  e.stopPropagation();
  if (viewerPath) downloadFile(viewerPath, baseName(viewerPath));
});
// Anywhere off the image/video itself closes; the media keeps its own taps (and
// the video its native controls) so interacting with it is not read as a dismiss.
// A frame is in the list for the same reason, though a click inside one is the
// reader's own and never reaches this document at all.
$("viewer").addEventListener("click", (e) => {
  if (Date.now() - viewerOpenedAt < 500) return;
  if (Date.now() - viewerZoom.endedAt() < 350) return;
  // The row of buttons is not "off the media" either: each of them has its own
  // answer to the press, and dismissing as well would undo the one that was
  // asked for.
  if (e.target.closest(".viewer-actions")) return;
  // A model is turned by dragging it, and a drag ends in a click; its stage
  // covers the overlay, so the buttons are its way out.
  if (e.target.closest("#viewer-mesh")) return;
  if (e.target.closest(".viewer-step") || pagerTapped(e)) return;
  if (e.target !== $("viewer-img") && e.target !== $("viewer-video")
      && e.target !== $("viewer-frame")) hideImage();
});

