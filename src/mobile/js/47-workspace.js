// ============================================================
// Explorer workspace: the expanded pane as a folder tree and file tabs
// ============================================================
// When the docked explorer fills the main area (filesSetExpanded,
// 28-file-explorer.js) it lays itself out the way a code editor does: the
// folder tree on the left at a width the user drags, and the files on the right
// as tabs. The tree carries the working tree's git status as the diff pane
// draws it, and an editor tab can mark its file's changes in the text (the
// inline change marks below). The folder listing is not one of the tabs: it
// stays alive out of view, so the bar above keeps driving it. Nothing here
// exists until the first expand: a phone, the pane at its docked width and the
// full-screen explorer are the listing they always were.
//
// One workspace per explorer pane, made by that pane (workspace() in
// makeFilesPane) and handed the pane's own surface as `ctx`, so a tree and its
// tabs always act on the listing they sit in. The pane loads before this
// fragment, so it reaches makeWorkspace only from a press, never while it loads.
//
// The tabs are in groups, at most four in a 2x2 grid: one or two columns, each
// one group or two stacked, made by dragging a tab to the right of a group or
// below it, VS Code's split beside and split down. A group whose last tab
// leaves goes, and a column with none left goes, unless that group is the only
// one: then it stays, empty, and says how to open a file.

// The tree's width, in pixels, before the user has dragged it, and the bounds
// the drag is held to: wide enough for a name, never more than most of the pane.
const WS_TREE_W = 220;
const WS_TREE_MIN = 140;
const WS_TREE_MAX = 0.6;

// The least height (or width) either side of a seam between groups is held
// to: a band of tabs and a few lines of what they show.
const WS_GROUP_MIN = 120;

// A tab's press becomes a drag after this much travel, the session list's
// mouse slop, so a click still picks a tab and its cross still closes it; a
// finger has to hold still this long first, since the band also scrolls.
const WS_DRAG_SLOP = 6;
const WS_TOUCH_SLOP = 8;
const WS_LIFT_MS = 250;

// The badges' order of importance when one folder holds several kinds of
// change: an edit outranks a deletion, which outranks a rename, which outranks
// a new file. A folder shows the strongest thing inside it.
const WS_RANK = { new: 1, ren: 2, del: 3, mod: 4 };

// Every live workspace, for the one Ctrl+S listener below to find the editor a
// press was made in.
const wsLive = new Set();

// /api/git/status's rows as badges by absolute path: each file its own letter
// and kind (the unstaged side first, a change that is only staged falling back
// to the staged letter, diffBadge's reading of both), and each folder on the way
// up to the repository's root the strongest kind beneath it. A row ending in "/"
// is a folder git has never seen, which is new as a whole; `whole` says so, so
// the files inside it, which status does not list, can be marked new too.
function wsAggregate(files, root) {
  const base = String(root || "").replace(/\/+$/, "");
  const marks = new Map();
  const bump = (dir, kind, whole) => {
    const had = marks.get(dir);
    if (!had || WS_RANK[kind] > WS_RANK[had.kind]) {
      marks.set(dir, { text: "", kind, dir: true, whole: !!(whole || (had && had.whole)) });
    } else if (whole) had.whole = true;
  };
  for (const f of files || []) {
    const rel = String(f.path || "");
    if (!rel) continue;
    const b = diffBadge(f.unstaged === false ? "staged" : "unstaged", f.status || "");
    // A conflict has no kind of its own in the diff pane; it is an edit here.
    const kind = b.kind || "mod";
    const isDir = rel.endsWith("/");
    const abs = base + "/" + rel.replace(/\/+$/, "");
    if (isDir) bump(abs, kind, true);
    else marks.set(abs, { text: b.text, kind, dir: false, whole: false });
    for (let d = abs; ;) {
      const i = d.lastIndexOf("/");
      if (i < 0) break;
      d = d.slice(0, i);
      if (d.length < base.length) break;
      bump(d || "/", kind, false);
      if (d === base) break;
    }
  }
  return marks;
}

// The badge for one path out of wsAggregate's map, or null: its own mark, or
// for anything inside a folder git has never seen, that folder's "new".
function wsMarkFor(marks, path, isDir) {
  const own = marks.get(path);
  if (own) return own;
  for (let d = path; ;) {
    const i = d.lastIndexOf("/");
    if (i <= 0) return null;
    d = d.slice(0, i);
    const m = marks.get(d);
    if (m && m.whole) return isDir ? { text: "", kind: "new", dir: true }
                                   : { text: "U", kind: "new", dir: false };
  }
}

// A folder's children in the tree: folders first, then the backend's own name
// order. The listing's sort (cfg.filesSort) is how one folder is read; a tree
// sorted by date would reshuffle under the user every time a file was saved.
function wsTreeOrder(entries) {
  const dirs = [], rest = [];
  for (const e of entries || []) (e.type === "dir" ? dirs : rest).push(e);
  return dirs.concat(rest);
}

// What a tab of `path` shows, by the explorer's own rules for a tap (openEntry,
// 28-file-explorer.js). A mesh is the 3D viewer's, where that viewer is in the
// bundle; a .humancode file is the brief (49-human-code.js); anything
// else that is not a picture, a PDF, Markdown or a page is text for the editor.
function wsKindOf(path) {
  if (typeof MESH_EXT_RE !== "undefined" && MESH_EXT_RE.test(path)
      && typeof meshMount === "function") return "mesh";
  if (FILES_MEDIA_RE.test(path)) return "media";
  if (FILES_PDF_RE.test(path)) return "pdf";
  if (FILES_MD_RE.test(path)) return "reader";
  if (FILES_HTML_RE.test(path)) return "html";
  if (HC_BRIEF_RE.test(path)) return "humancode";
  return "editor";
}

// Which group a brief's pencil opens its file in: the group the last
// press used while it is still there and is not the brief's own, else the first
// other group in reading order, else null, for a group made beside the brief.
function wsBriefGroup(groups, own, last) {
  if (last && last !== own && groups.includes(last)) return last;
  return groups.find((g) => g !== own) || null;
}

// The key a tab is found by: its path, or for a file read at a commit (a
// brief's Pinned), the path at that commit, which is a tab of its own beside
// the file on the disk.
function wsTabKey(path, ref) {
  return ref ? path + "@" + ref : path;
}

// The folder a tree row is, when it is a human_code/ folder holding a brief (a
// .humancode file): the brief's path, which the row opens instead of the
// folder. With more than one, the first by name. A brief in any other folder
// leaves the folder as it is; its own file row opens it.
function wsBriefIn(path, entries) {
  if (!/(?:^|\/)human_code$/.test(path)) return "";
  const names = (entries || []).filter((e) => e.type === "file" && HC_BRIEF_RE.test(e.name))
    .map((e) => e.name).sort();
  return names.length ? joinPath(path, names[0]) : "";
}

// Where a dragged tab would land, worked out from plain numbers so it reads
// without a page: `pt` is the pointer, `geo.cols` how many columns there are,
// and each of `geo.groups` its tab band's box (`row`), its body's box (`body`),
// its column's box (`col`), how many groups that column holds (`stack`) and
// the middles of its chips in strip order (`mids`). Over a band, the slot
// before the first chip whose middle is right of the pointer. Over a body, the
// right third of its column is a new column beside it while there is only one
// column; the rest of the column's lower half is a new group under it while
// the column holds only that group; and what is left that group, the tab
// added at the end. The zones are the column's, not the body's, so a lone
// group's are the files' as a whole. Anywhere else, nothing.
function wsDropTarget(pt, geo) {
  const inside = (r) => !!r && pt.x >= r.left && pt.x < r.right
                        && pt.y >= r.top && pt.y < r.bottom;
  for (let g = 0; g < geo.groups.length; g++) {
    const G = geo.groups[g];
    if (inside(G.row)) {
      let index = 0;
      while (index < G.mids.length && G.mids[index] < pt.x) index++;
      return { kind: "insert", group: g, index };
    }
    if (inside(G.body)) {
      const c = G.col;
      if (geo.cols === 1 && pt.x >= c.left + (c.right - c.left) * 2 / 3) {
        return { kind: "split", dir: "side", group: g };
      }
      if (G.stack === 1 && pt.y >= c.top + (c.bottom - c.top) / 2) {
        return { kind: "split", dir: "down", group: g };
      }
      return { kind: "append", group: g };
    }
  }
  return null;
}

// A tab's move in the model alone: out of its group's list, into `to`'s at
// `index` (a slot counted with the tab still where it was, as the drop target
// counts it; null for the end). Says where it went and, when the move left the
// group it came from with no tabs, that group, for the caller to take away.
function wsMoveTab(tab, to, index) {
  const from = tab.group;
  const at = from.tabs.indexOf(tab);
  from.tabs.splice(at, 1);
  if (index == null) index = to.tabs.length;
  else if (from === to && index > at) index--;
  index = Math.max(0, Math.min(index, to.tabs.length));
  to.tabs.splice(index, 0, tab);
  tab.group = to;
  return { index, emptied: from !== to && !from.tabs.length ? from : null };
}

// What a drop does, in the model alone, for either thing the drag carries: a
// tab (`{ kind: "tab", tab }`) or a file from the tree (`{ kind: "path",
// path }`), with `have` the tab that file already has, if any. `t` is
// wsDropTarget's answer and `groups` the groups it counts. A file that is
// open is its tab, so it moves, as a tab drag would, and one path keeps one
// tab; one that is not opens at the target ("open"). A tab dropped on its
// own group's body stays put (null), and a tree file dropped there is only
// brought to the front ("focus"). A split of a group with no tabs, which is
// the files' only group, would leave an empty group beside the new one, so a
// file dropped on such a group's split zone opens in it instead. Says the op,
// the tab or path, the group, `split` (the direction, or null) and `index`
// (a band slot, or null for the end).
function wsDropPlan(payload, t, groups, have) {
  if (!t) return null;
  const tab = payload.kind === "tab" ? payload.tab : have || null;
  const g = groups[t.group];
  if (t.kind === "append" && tab && tab.group === g) {
    return payload.kind === "tab" ? null
      : { op: "focus", tab, path: tab.path, group: g, split: null, index: null };
  }
  const split = t.kind === "split" && (tab || g.tabs.length) ? t.dir : null;
  return { op: tab ? "move" : "open", tab, path: tab ? tab.path : payload.path,
           group: g, split, index: t.kind === "insert" ? t.index : null };
}

// A group with no tabs out of the grid in the model alone: `cols` the columns,
// each with its `groups`, and each group knowing its `col`. The only group in
// the grid stays, and a group still holding tabs is never taken, so no tab is
// lost. Says what went: "group" (its column keeps the other), "col" (the
// column went with it, and the other column is the files' whole width), or
// null for nothing.
function wsDropGroup(cols, g) {
  const total = cols.reduce((n, c) => n + c.groups.length, 0);
  if (total < 2 || g.tabs.length) return null;
  const c = g.col;
  c.groups.splice(c.groups.indexOf(g), 1);
  if (c.groups.length) return "group";
  cols.splice(cols.indexOf(c), 1);
  return "col";
}

// The name a folder goes by in the tree's head: ~ for home, as the crumbs say.
function wsFolderLabel(path, home) {
  if (home && path === home) return "~";
  return baseName(path) || "/";
}

// ---- inline change marks -----------------------------------------------------
// A changed file's editor tab shows its git changes inside the text, VS Code's
// way: added lines tinted, removed lines as a block where they were, a bar in
// the gutter, and a tick and a cross on each change to stage or revert it.
// The base is the index's copy of the file (/api/fs/read with ref ":"), which
// is what `git diff` compares the working tree with, so a staged change drops
// out of the marks; the other side is the buffer, so the marks follow typing.
// The functions here are plain arithmetic on lines, for node to test.

// Past this many lines on either side the marks are off: the diff below is
// Myers', whose cost grows with the product of the length and the changes.
const WS_DIFF_MAX_LINES = 20000;
// Edits past which Myers' trace (its memory is the square of this) is not
// worth keeping; the changed middle is then one change, which is still true.
const WS_DIFF_MAX_EDITS = 1000;
// The unchanged lines a staged change carries on each side, as `git diff`.
const WS_PATCH_CONTEXT = 3;

// A text as its lines and whether it ends in a newline. "" is no lines at all,
// and "a\n" one line, as git counts them.
function wsSplitLines(text) {
  const lines = String(text).split("\n");
  const eol = lines[lines.length - 1] === "";
  if (eol) lines.pop();
  return { lines, eol };
}

// What the diff compares: the lines, the last one marked when the file has no
// newline after it, so that adding or losing that newline is a change of the
// last line rather than nothing at all (git's "\ No newline at end of file").
function wsLineKeys(t) {
  if (t.eol || !t.lines.length) return t.lines;
  const keys = t.lines.slice();
  keys[keys.length - 1] += "\u0000";
  return keys;
}

// The changes that turn line list `a` (the base) into `b` (the buffer), as
// hunks {a, al, b, bl}: `al` lines of `a` from index `a` replaced by `bl`
// lines of `b` from index `b`. A run of removed lines next to a run of added
// ones is one hunk, a modified line; al 0 is a pure addition and bl 0 a pure
// deletion. The common head and tail are trimmed before Myers' O(ND) walk.
function wsLineDiff(a, b) {
  let s = 0;
  while (s < a.length && s < b.length && a[s] === b[s]) s++;
  let ea = a.length, eb = b.length;
  while (ea > s && eb > s && a[ea - 1] === b[eb - 1]) { ea--; eb--; }
  const A = a.slice(s, ea), B = b.slice(s, eb);
  const N = A.length, M = B.length;
  if (!N && !M) return [];
  if (!N || !M) return [{ a: s, al: N, b: s, bl: M }];
  // Each step's furthest x on every diagonal, kept from -d to d for the walk
  // back; a diff with more edits than the cap is the one change it trims to.
  const max = N + M, off = max;
  const v = new Int32Array(2 * max + 2);
  const trace = [];
  let found = -1;
  for (let d = 0; d <= Math.min(max, WS_DIFF_MAX_EDITS) && found < 0; d++) {
    trace.push(v.slice(off - d, off + d + 2));
    for (let k = -d; k <= d; k += 2) {
      let x = k === -d || (k !== d && v[off + k - 1] < v[off + k + 1])
        ? v[off + k + 1] : v[off + k - 1] + 1;
      let y = x - k;
      while (x < N && y < M && A[x] === B[y]) { x++; y++; }
      v[off + k] = x;
      if (x >= N && y >= M) { found = d; break; }
    }
  }
  if (found < 0) return [{ a: s, al: N, b: s, bl: M }];
  // Back from the end: each step was one deletion or one insertion after a
  // run of equal lines; collected in reverse, then read forwards as hunks.
  const ops = [];
  let x = N, y = M;
  for (let d = found; d > 0; d--) {
    const V = trace[d], at = (k) => V[k + d];   // V holds diagonals -d..d+1
    const k = x - y;
    const down = k === -d || (k !== d && at(k - 1) < at(k + 1));
    const pk = down ? k + 1 : k - 1;
    const px = at(pk), py = px - pk;
    while (x > (down ? px : px + 1) && y > (down ? py + 1 : py)) { ops.push("="); x--; y--; }
    if (down) { ops.push("+"); y--; } else { ops.push("-"); x--; }
  }
  while (x > 0 && y > 0) { ops.push("="); x--; y--; }
  ops.reverse();
  const hunks = [];
  let i = s, j = s, h = null;
  for (const op of ops) {
    if (op === "=") { h = null; i++; j++; continue; }
    if (!h) { h = { a: i, al: 0, b: j, bl: 0 }; hunks.push(h); }
    if (op === "-") { h.al++; i++; } else { h.bl++; j++; }
  }
  return hunks;
}

// The words that differ inside a changed line, VS Code's and GitHub's inline
// diff: a removed line paired with the added line that replaced it keeps its
// faint tint, and only what differs between the two gets the stronger one.
// The diff pane's rows (diffRender, 37-git-diff.js) and the editor's marks
// (build, below) both draw from these.
//
// Past this many tokens on either line the pair keeps its whole-line colour.
// A paragraph of prose, one source line in LaTeX or Markdown, is a few hundred.
const WS_WORD_MAX_TOKENS = 1500;
// The share of words two lines must have in common (2 * shared / both counts,
// whitespace not counted) before they are read as one line edited rather than
// one line replaced by another. Below it, highlighting the "differences" would
// paint most of both lines in scattered pieces, which says less than the
// whole-line colour already does.
const WS_WORD_MIN_SHARED = 0.5;
// A block with unequal runs pairs its lines by similarity, which compares
// every removed line with every added one; past this many comparisons none of
// its lines are paired.
const WS_WORD_MAX_PAIRS = 2500;
// The last pairs worked out, by their two texts: build runs as the user
// types, and every pair but the one being typed in comes out the same.
const WS_WORD_MEMO_MAX = 500;
const wsWordMemo = new Map();

// A line as tokens: a run of letters, digits and underscores is one, a run of
// whitespace is one, and every other character is one on its own, so a
// `\macro{arg}` changes by its name or its argument rather than as a whole.
function wsWordTokens(s) {
  return String(s).match(/[\p{L}\p{M}\p{N}_]+|\s+|[^]/gu) || [];
}

// Tokens that are not whitespace, counted by text.
function wsWordBag(toks) {
  const bag = new Map();
  for (const t of toks) if (!/^\s/.test(t)) bag.set(t, (bag.get(t) || 0) + 1);
  return bag;
}

// How much of two bags is shared, as 2 * shared / both sizes: 1 for the same
// words in any order, 0 for none in common. It ignores order, so it is never
// below what the in-order diff then finds, which makes it the cheap test that
// rules a pair out before the diff is run.
function wsWordDice(p, q) {
  let n = 0, m = 0, both = 0;
  for (const v of p.values()) n += v;
  for (const [t, v] of q) { m += v; both += Math.min(v, p.get(t) || 0); }
  return n + m ? 2 * both / (n + m) : 0;
}

// The spans of removed line `a` and added line `b` that differ, as
// {a: [[from, to], ...], b: [...]} in characters; null when the pair is
// identical, too long, or too different to be one line edited. Changed tokens
// with only whitespace between them are one span, and a span does not start or
// end on whitespace unless whitespace is all it is (an indent that changed).
function wsWordRanges(a, b) {
  if (a === b) return null;
  const key = a + "\u0000" + b;
  if (wsWordMemo.has(key)) return wsWordMemo.get(key);
  const res = wsWordRangesOf(a, b);
  if (wsWordMemo.size >= WS_WORD_MEMO_MAX) wsWordMemo.clear();
  wsWordMemo.set(key, res);
  return res;
}

function wsWordRangesOf(a, b) {
  const ta = wsWordTokens(a), tb = wsWordTokens(b);
  if (ta.length > WS_WORD_MAX_TOKENS || tb.length > WS_WORD_MAX_TOKENS) return null;
  const ba = wsWordBag(ta), bb = wsWordBag(tb);
  if (wsWordDice(ba, bb) < WS_WORD_MIN_SHARED) return null;
  const ws = (t) => /^\s/.test(t);
  const hunks = wsLineDiff(ta, tb);
  // The in-order share: every word outside the changed tokens is shared.
  let n = 0, m = 0, gone = 0, come = 0;
  for (const t of ta) if (!ws(t)) n++;
  for (const t of tb) if (!ws(t)) m++;
  for (const h of hunks) {
    for (let i = h.a; i < h.a + h.al; i++) if (!ws(ta[i])) gone++;
    for (let i = h.b; i < h.b + h.bl; i++) if (!ws(tb[i])) come++;
  }
  if (!(n + m) || 2 * (n - gone) / (n + m) < WS_WORD_MIN_SHARED) return null;
  const merged = [];
  for (const h of hunks) {
    const last = merged[merged.length - 1];
    let gap = !!last;
    if (last) for (let i = last.a + last.al; i < h.a && gap; i++) gap = ws(ta[i]);
    if (gap) { last.al = h.a + h.al - last.a; last.bl = h.b + h.bl - last.b; }
    else merged.push({ a: h.a, al: h.al, b: h.b, bl: h.bl });
  }
  const spans = (toks, from, len, out) => {
    let s = from, e = from + len;
    if (toks.slice(s, e).some((t) => !ws(t))) {
      while (ws(toks[s])) s++;
      while (ws(toks[e - 1])) e--;
    }
    if (s >= e) return;
    let at = 0;
    for (let i = 0; i < s; i++) at += toks[i].length;
    let to = at;
    for (let i = s; i < e; i++) to += toks[i].length;
    out.push([at, to]);
  };
  const out = { a: [], b: [] };
  for (const h of merged) { spans(ta, h.a, h.al, out.a); spans(tb, h.b, h.bl, out.b); }
  return out.a.length || out.b.length ? out : null;
}

// One block's removed lines `dels` against its added lines `adds`: the spans
// each line highlights, as {del, add} with one entry per line, null for a line
// that keeps its whole-line colour. Runs of equal length pair in order; others
// pair by similarity, in order, each line at most once, picking the pairs whose
// shares add up to the most.
function wsWordPairs(dels, adds) {
  const del = dels.map(() => null), add = adds.map(() => null);
  const pair = (i, j) => {
    const r = wsWordRanges(dels[i], adds[j]);
    if (r) { del[i] = r.a; add[j] = r.b; }
  };
  const R = dels.length, A = adds.length;
  if (R === A) {
    for (let i = 0; i < R; i++) pair(i, i);
    return { del, add };
  }
  if (!R || !A || R * A > WS_WORD_MAX_PAIRS) return { del, add };
  const bDel = dels.map((l) => wsWordBag(wsWordTokens(l)));
  const bAdd = adds.map((l) => wsWordBag(wsWordTokens(l)));
  // best[i][j]: the most share the first i removed and first j added lines
  // can pair for; then back from the end to the pairs that made it.
  const best = Array.from({ length: R + 1 }, () => new Float64Array(A + 1));
  const sim = Array.from({ length: R }, () => new Float64Array(A));
  for (let i = 1; i <= R; i++) {
    for (let j = 1; j <= A; j++) {
      const d = wsWordDice(bDel[i - 1], bAdd[j - 1]);
      sim[i - 1][j - 1] = d >= WS_WORD_MIN_SHARED ? d : 0;
      best[i][j] = Math.max(best[i - 1][j], best[i][j - 1],
                            sim[i - 1][j - 1] ? best[i - 1][j - 1] + sim[i - 1][j - 1] : 0);
    }
  }
  for (let i = R, j = A; i && j;) {
    if (best[i][j] === best[i - 1][j]) i--;
    else if (best[i][j] === best[i][j - 1]) j--;
    else { pair(i - 1, j - 1); i--; j--; }
  }
  return { del, add };
}

// One hunk as the patch /api/git/apply stages with `git apply --cached`:
// the base's lines with WS_PATCH_CONTEXT of context, in diffBlockPatch's
// header and layout (37-git-diff.js). It applies to the base alone, which is
// the index, so its new side starts where its old side does.
function wsHunkPatch(path, base, buf, h) {
  const pre = Math.max(0, h.a - WS_PATCH_CONTEXT);
  const post = Math.min(base.lines.length, h.a + h.al + WS_PATCH_CONTEXT);
  const lastA = base.lines.length - 1, lastB = buf.lines.length - 1;
  const noEol = "\\ No newline at end of file";
  const out = [];
  const ctx = (i) => {
    out.push(" " + base.lines[i]);
    if (i === lastA && !base.eol) out.push(noEol);
  };
  for (let i = pre; i < h.a; i++) ctx(i);
  for (let i = h.a; i < h.a + h.al; i++) {
    out.push("-" + base.lines[i]);
    if (i === lastA && !base.eol) out.push(noEol);
  }
  for (let i = h.b; i < h.b + h.bl; i++) {
    out.push("+" + buf.lines[i]);
    if (i === lastB && !buf.eol) out.push(noEol);
  }
  for (let i = h.a + h.al; i < post; i++) ctx(i);
  const olds = (h.a - pre) + h.al + (post - h.a - h.al);
  const news = (h.a - pre) + h.bl + (post - h.a - h.al);
  // A side with no lines names the line before it, 0 for an empty file.
  const at = (n) => (n ? pre + 1 : pre) + "," + n;
  return ["diff --git a/" + path + " b/" + path, "--- a/" + path, "+++ b/" + path,
          "@@ -" + at(olds) + " +" + at(news) + " @@"].concat(out).join("\n") + "\n";
}

// The buffer edit that puts one hunk back the way the base has it, as
// CodeMirror's change {from, to, insert} in offsets of the buffer's text.
function wsRevertEdit(base, buf, h) {
  const starts = [0];
  for (const line of buf.lines) starts.push(starts[starts.length - 1] + line.length + 1);
  const end = buf.lines.length ? starts[buf.lines.length] - (buf.eol ? 0 : 1) : 0;
  const pos = (i) => (i >= buf.lines.length ? end : starts[i]);
  let insert = "";
  for (let i = h.a; i < h.a + h.al; i++) {
    insert += base.lines[i];
    if (i < base.lines.length - 1 || base.eol) insert += "\n";
  }
  return { from: pos(h.b), to: pos(h.b + h.bl), insert };
}

// The tiny key on an editor tab's chip that shows and hides its marks. Shown
// for a file with a mark of its own (an edit, a new file, a rename; a deleted
// file has no text to mark) or with changes in the buffer the badges have not
// caught up with yet, on a computer that can answer both the index read and
// the apply route; lit in the accent while the marks are on.
function wsMarksKeyState(tab, mark, git, hunks) {
  // A file read at a commit has no changes of its own to mark.
  const editor = !!tab && tab.kind === "editor" && !tab.ref;
  const marked = !!mark && !mark.dir && WS_RANK[mark.kind] !== undefined
                 && mark.kind !== "del";
  const show = editor && !!git && (marked || hunks > 0);
  const on = show && !!tab.marksOn;
  return { show, pressed: on, title: on ? "Hide the changes" : "Show the changes" };
}

// A hunk's first line in the buffer, 0-based: its first added line, or for a
// pure deletion the line that now follows the removed ones (the last line when
// they were at the end).
function wsHunkLine(h, lines) {
  return Math.max(0, Math.min(h.b, lines - 1));
}

// The overview ruler's ticks for `hunks` in a buffer of `lines` lines: where
// each sits as a fraction of the file (`top`), how much of it its added lines
// take (`size`, 0 for a deletion, which the ruler draws at its 2px minimum),
// and its kind in the gutter bars' terms.
function wsRulerTicks(hunks, lines) {
  const n = Math.max(1, lines);
  return hunks.map((h) => ({
    hunk: h, top: wsHunkLine(h, lines) / n, size: h.bl / n,
    kind: h.al && h.bl ? "mod" : h.bl ? "add" : "del",
  }));
}

// The hunk after (dir 1) or before (dir -1) line `cur` (0-based), wrapping
// round the file; null when there are none.
function wsNextHunk(hunks, lines, cur, dir) {
  if (!hunks.length) return null;
  if (dir > 0) return hunks.find((h) => wsHunkLine(h, lines) > cur) || hunks[0];
  for (let i = hunks.length - 1; i >= 0; i--) if (wsHunkLine(hunks[i], lines) < cur) return hunks[i];
  return hunks[hunks.length - 1];
}

// The CodeMirror half of the marks, made once on first use: the editor bundle
// loads lazily (ensureCM, 29-editor.js), and these classes extend its own.
// `set` replaces a view's marks; between two counts the field moves them with
// the edits, so they stay on their lines while the next count is pending.
let wsMarksKitMemo = null;
function wsMarksKit() {
  if (wsMarksKitMemo) return wsMarksKitMemo;
  const CM = window.CM6;
  const set = CM.StateEffect.define();
  const none = () => ({ deco: CM.Decoration.none, bars: new CM.RangeSetBuilder().finish(),
                        hunks: [] });
  // The hunks ride along for the ruler and the jump keys; between two counts
  // they keep the last count's lines, which the next count 150 ms on corrects.
  const field = CM.StateField.define({
    create: none,
    update(v, tr) {
      for (const e of tr.effects) if (e.is(set)) return e.value;
      return tr.docChanged
        ? { deco: v.deco.map(tr.changes), bars: v.bars.map(tr.changes), hunks: v.hunks } : v;
    },
    provide: (f) => CM.EditorView.decorations.from(f, (v) => v.deco),
  });
  // The gutter's bar: an added line, a modified one, or where lines went.
  class Bar extends CM.GutterMarker {
    constructor(kind) { super(); this.kind = kind; }
    eq(o) { return o.kind === this.kind; }
    toDOM() { return el("span", { class: "cm-ws-bar " + this.kind }); }
  }
  const bars = { add: new Bar("add"), mod: new Bar("mod"), del: new Bar("del") };
  // Removed lines, as a block where they were: read, not edited. `acts` makes
  // the hunk's tick and cross, or is null on a read-only view. `words` holds
  // each line's changed spans (wsWordPairs), null for a line that has none.
  class Gone extends CM.WidgetType {
    constructor(lines, acts, words) {
      super(); this.lines = lines; this.acts = acts; this.words = words;
      this.wordsKey = JSON.stringify(words);
    }
    eq(o) {
      return o.acts === this.acts && o.lines.length === this.lines.length
             && o.lines.every((l, i) => l === this.lines[i]) && o.wordsKey === this.wordsKey;
    }
    toDOM() {
      const box = el("div", { class: "cm-ws-del" });
      this.lines.forEach((l, i) => box.appendChild(
        diffWordSpans(el("div", { class: "cm-ws-del-line" }), l, this.words[i], 0)));
      if (this.acts) box.appendChild(this.acts());
      return box;
    }
    ignoreEvent() { return true; }
  }
  // The tick and cross alone, for a hunk that only adds: on its first line.
  class Acts extends CM.WidgetType {
    constructor(acts) { super(); this.acts = acts; }
    eq(o) { return o.acts === this.acts; }
    toDOM() { return this.acts(); }
    ignoreEvent() { return true; }
  }
  // A view's marks for `hunks` of `base` against its text: the added lines'
  // tint, the removed lines' block, the bars, and `acts` on each hunk's first
  // line, which is the removed block when there is one.
  function build(doc, hunks, base, acts) {
    const ranges = [];
    const gb = new CM.RangeSetBuilder();
    for (const h of hunks) {
      const gone = base.lines.slice(h.a, h.a + h.al);
      const words = h.al && h.bl
        ? wsWordPairs(gone, Array.from({ length: h.bl }, (_, i) => doc.line(h.b + i + 1).text))
        : { del: gone.map(() => null), add: [] };
      if (h.al) {
        // Above the line that now follows the removed ones; past the last line
        // of a file with no newline after it, under that line.
        const above = h.b < doc.lines;
        ranges.push(CM.Decoration.widget({
          widget: new Gone(gone, acts, words.del),
          block: true, side: above ? -1 : 1,
        }).range(above ? doc.line(h.b + 1).from : doc.length));
      }
      const kind = h.al && h.bl ? "mod" : h.bl ? "add" : "del";
      for (let i = h.b; i < h.b + h.bl; i++) {
        const from = doc.line(i + 1).from;
        const head = i === h.b && !h.al && !!acts;
        ranges.push(CM.Decoration.line({ class: "cm-ws-add" + (head ? " cm-ws-head" : "") })
                      .range(from));
        for (const [s, e] of words.add[i - h.b] || []) {
          ranges.push(CM.Decoration.mark({ class: "cm-ws-word" }).range(from + s, from + e));
        }
        if (head) ranges.push(CM.Decoration.widget({ widget: new Acts(acts), side: 1 }).range(from));
        gb.add(from, from, bars[kind]);
      }
      if (!h.bl) {
        const from = doc.line(Math.min(h.b + 1, doc.lines)).from;
        gb.add(from, from, bars.del);
      }
    }
    return { deco: CM.Decoration.set(ranges, true), bars: gb.finish(), hunks };
  }
  // Put the caret on a hunk's first line, that line in the middle of the
  // scroller, and the keyboard in the editor.
  function jump(view, h) {
    const doc = view.state.doc;
    const pos = doc.line(wsHunkLine(h, doc.lines) + 1).from;
    view.dispatch({ selection: { anchor: pos },
                    effects: CM.EditorView.scrollIntoView(pos, { y: "center" }) });
    view.focus();
  }
  // The next (dir 1) or previous (-1) hunk from the caret's line, wrapping.
  // No hunks leaves the key to whatever else wants it.
  const step = (dir) => (view) => {
    const { doc, selection } = view.state;
    const h = wsNextHunk(view.state.field(field).hunks, doc.lines,
                         doc.lineAt(selection.main.head).number - 1, dir);
    if (!h) return false;
    jump(view, h);
    return true;
  };
  // The overview ruler, VS Code's: a strip at the editor's right edge, beside
  // the scroller's own scrollbar (the scroller gives up its width in CSS, so
  // the native bar keeps all of its hit area), with a tick per hunk where its
  // lines sit in the file and a faint band for what is on screen. A press near
  // a tick jumps to that hunk. It lives in the marks' compartment, so it goes
  // when they go, and only the workspace's editors have the marks.
  const ruler = CM.ViewPlugin.fromClass(class {
    constructor(view) {
      this.view = view;
      this.hunks = null;
      this.lines = 0;
      this.band = el("div", { class: "cm-ws-ruler-band" });
      this.ticks = el("div", { class: "cm-ws-ruler-ticks" });
      this.dom = el("div", { class: "cm-ws-ruler", "aria-hidden": "true" }, this.band, this.ticks);
      this.dom.addEventListener("mousedown", (e) => this.press(e));
      this.onScroll = () => this.paintBand();
      view.scrollDOM.addEventListener("scroll", this.onScroll, { passive: true });
      view.dom.appendChild(this.dom);
      this.paint();
    }
    update(u) {
      const hunks = u.state.field(field).hunks;
      if (hunks !== this.hunks || u.state.doc.lines !== this.lines) this.paint();
      else if (u.geometryChanged || u.viewportChanged) this.paintBand();
    }
    // Ticks are placed in percent of the strip, so a resize needs no repaint.
    paint() {
      this.hunks = this.view.state.field(field).hunks;
      this.lines = this.view.state.doc.lines;
      this.ticks.textContent = "";
      for (const t of wsRulerTicks(this.hunks, this.lines)) {
        const tick = el("div", { class: "cm-ws-tick " + t.kind });
        tick.style.top = "min(" + (t.top * 100) + "%, calc(100% - 2px))";
        tick.style.height = "max(2px, " + (t.size * 100) + "%)";
        tick._hunk = t.hunk;
        this.ticks.appendChild(tick);
      }
      this.paintBand();
    }
    paintBand() {
      const s = this.view.scrollDOM;
      const over = s.scrollHeight > s.clientHeight + 1;
      this.band.hidden = !over;
      if (!over) return;
      this.band.style.top = (s.scrollTop / s.scrollHeight * 100) + "%";
      this.band.style.height = (s.clientHeight / s.scrollHeight * 100) + "%";
    }
    // The nearest tick within 6px of the press, so a 2px tick is still a
    // target a pointer can hit.
    press(e) {
      if (e.button !== 0) return;
      e.preventDefault();
      e.stopPropagation();
      let best = null, gap = 7;
      for (const tick of this.ticks.children) {
        const r = tick.getBoundingClientRect();
        const d = e.clientY < r.top ? r.top - e.clientY
                : e.clientY > r.bottom ? e.clientY - r.bottom : 0;
        if (d < gap) { gap = d; best = tick; }
      }
      if (best) jump(this.view, best._hunk);
    }
    destroy() {
      this.view.scrollDOM.removeEventListener("scroll", this.onScroll);
      this.dom.remove();
    }
  });
  // The added lines' tint and their changed words', drawn as boxes in a layer
  // under the one drawSelection paints a selection in, as VS Code lays its
  // selection over a diff's tints: a background on the line or the word
  // itself would sit over that layer and hide a selection there. The boxes
  // are read off the decorated elements, a wrapped word's one per row.
  const tints = CM.ViewPlugin.fromClass(class {
    constructor(view) {
      this.view = view;
      this.dom = el("div", { class: "cm-ws-tints", "aria-hidden": "true" });
      view.scrollDOM.appendChild(this.dom);
      this.measure = { read: () => this.read(), write: (boxes) => this.write(boxes) };
      view.requestMeasure(this.measure);
    }
    update(u) {
      if (u.docChanged || u.viewportChanged || u.geometryChanged
          || u.state.field(field) !== u.startState.field(field)) {
        u.view.requestMeasure(this.measure);
      }
    }
    read() {
      const s = this.view.scrollDOM, o = s.getBoundingClientRect();
      const x0 = o.left + s.clientLeft - s.scrollLeft, y0 = o.top + s.clientTop - s.scrollTop;
      const boxes = [];
      const add = (kind, r) => boxes.push({ kind, x: r.left - x0, y: r.top - y0,
                                            w: r.width, h: r.height });
      const content = this.view.contentDOM;
      for (const n of content.querySelectorAll(".cm-ws-add")) add("", n.getBoundingClientRect());
      for (const n of content.querySelectorAll(".cm-ws-word")) {
        for (const r of n.getClientRects()) add("word", r);
      }
      return boxes;
    }
    write(boxes) {
      this.dom.textContent = "";
      for (const b of boxes) {
        const n = el("div", { class: "cm-ws-tint" + (b.kind ? " " + b.kind : "") });
        n.style.cssText = "left:" + b.x + "px;top:" + b.y + "px;width:" + b.w + "px;height:"
                          + b.h + "px";
        this.dom.appendChild(n);
      }
    }
    destroy() { this.dom.remove(); }
  });
  // A view's extension: the field, its gutter, the ruler and the jump keys,
  // and `onDoc` told of each edit. The keys are VS Code's Alt+F5 and
  // Shift+Alt+F5: Alt+Up and Alt+Down are the default keymap's move-line.
  const ext = (onDoc) => [
    field,
    CM.gutter({ class: "cm-ws-gutter", markers: (view) => view.state.field(field).bars }),
    CM.EditorView.updateListener.of((u) => { if (u.docChanged) onDoc(); }),
    CM.EditorView.editorAttributes.of({ class: "cm-ws-ruled" }),
    ruler,
    tints,
    CM.keymap.of([{ key: "Alt-F5", run: step(1), shift: step(-1), preventDefault: true }]),
  ];
  wsMarksKitMemo = { set, build, ext };
  return wsMarksKitMemo;
}

// The badges' poll: one timer, and one question in flight at a time. `ask`
// puts one status question and answers { ms, data } (ms: how long the backend
// took), false for "ask nothing more until kicked", or null for an answer with
// nothing in it; `paint` draws an answer's data. The next question waits
// clamp(4 x ms, 2 s, 60 s), the diff pane's pace. A kick (a save, an upload, a
// rename, a delete, a new folder, a move, a new root) asks at once in place of
// the timer, and kicks that land while a question is out fold into one more
// question after it, however many there were. A kick made while an answer is
// being painted is that answer's own consequence and asks nothing: it would
// otherwise turn every answer into the next question. `clock` is the timer
// pair, for a test to stand in.
function wsPoller(wanted, ask, paint, clock) {
  const set = clock ? clock.set : (f, ms) => setTimeout(f, ms);
  const clear = clock ? clock.clear : (t) => clearTimeout(t);
  let timer = null, busy = false, again = false, painting = false, every = DIFF_POLL_MS;
  function stop() {
    if (timer !== null) clear(timer);
    timer = null;
  }
  async function run() {
    stop();
    if (!wanted()) return;
    if (busy) { again = true; return; }
    busy = true;
    let r = null;
    try { r = await ask(); } catch (e) { r = null; }
    if (r) {
      every = Math.min(DIFF_POLL_MAX_MS,
                       Math.max(DIFF_POLL_MS, Math.round((Number(r.ms) || 0) * DIFF_POLL_FACTOR)));
      painting = true;
      try { paint(r.data); } catch (e) { dbg("ws git status paint failed:", e); }
      painting = false;
    }
    busy = false;
    if (r === false) { again = false; return; }
    if (again) { again = false; run(); return; }
    stop();
    if (wanted()) timer = set(run, every);
  }
  function kick() {
    if (!painting) run();
  }
  return { kick, stop, get every() { return every; } };
}

function makeWorkspace(ctx) {
  const root = ctx.root;
  const wrap = root.querySelector(".files-wrap");

  // The column's head: the folder the tree is drawn from, then the folder tree
  // or Source control at the right end, where the founder placed it: VS Code's
  // activity bar folded into the column it switches. Words rather than glyphs,
  // short enough for the narrowest column.
  const segFiles = el("button", { type: "button", class: "ws-seg-tab on", role: "tab",
                                  "aria-selected": "true", title: "Folder tree",
                                  "aria-label": "Folder tree" }, "Folder");
  const segSc = el("button", { type: "button", class: "ws-seg-tab", role: "tab",
                               "aria-selected": "false",
                               title: "Git: changes, commit and history",
                               "aria-label": "Git: changes, commit and history" }, "Git");
  const treeLabel = el("span", { class: "ws-tree-label" });
  const treeHead = el("div", { class: "ws-tree-head" },
    treeLabel,
    el("div", { class: "ws-seg", role: "tablist", "aria-label": "Explorer view" },
       segFiles, segSc));
  const treeBody = el("div", { class: "ws-tree-body", role: "tree" });
  // The Source control view (scPanel, 50-source-control.js), made on the first
  // switch to it. The view is closure state, so a rail switch, which stashes
  // this workspace whole, comes back to the view it left.
  const scBox = el("div", { class: "ws-sc" });
  scBox.hidden = true;
  let wsView = "files";
  let scp = null;
  const seam = el("div", { class: "ws-seam ws-tree-seam", role: "separator",
                           "aria-orientation": "vertical",
                           "aria-label": "Resize the folder tree" });
  const groupsEl = el("div", { class: "ws-groups" });
  // Focusable as a whole, so a click on a tree row or the listing puts the
  // keyboard inside the pane and its Escape reaches the pane's handler.
  // Where the listing waits while the workspace is on: the same element, kept
  // in the document out of view, so the bar's crumbs, path field, view menu
  // and actions, and the listing's own listeners, keep working on it.
  const hold = el("div", { class: "ws-hold" });
  hold.hidden = true;
  const wsEl = el("div", { class: "ws", tabindex: "-1" },
    el("aside", { class: "ws-tree" }, treeHead, treeBody, scBox), seam, groupsEl, hold);
  root.appendChild(wsEl);

  let on = false;
  let attached = true;
  let treeW = 0;
  // The tab on screen while the pane is docked: a file opened from the listing,
  // or the tab a shrink left in front. The pane then draws that one tab alone,
  // with no tree and no other tab, in the same band and body it has expanded;
  // null while the listing shows, and while the pane is expanded (`on`).
  let solo = null;
  // The listing's scroll while it waits in the holder, and the folder it was
  // on: an element put back into the page starts at the top.
  let listAt = null;
  // Whether a save here has made the waiting listing out of date (a size, a
  // file born on its first save).
  let wrote = false;

  // ---- the tree ----------------------------------------------------------
  // One node per path the tree has drawn, so a listing landing for any folder
  // can find its row and a refresh can keep what was open.
  const nodes = new Map();
  let treeRoot = null;       // the node the tree is drawn from
  let selected = null;
  // A folder closed by a click on its name while the listing goes there: the
  // listing's answer (onListing -> reveal) would otherwise open it again.
  // Kept while the listing stays on it, for its partial answers on a slow
  // mount, and dropped once it moves elsewhere or the folder is opened.
  let keepShut = null;
  // The tree is rooted at the folder the address bar shows whenever the
  // listing got there from outside the tree: a crumb, the path field, the back
  // key, a remembered folder, a tapped path, the terminal's cwd. A folder
  // opened from the tree itself keeps the root, or every click would fold the
  // tree down to one level. listedAt is the folder of the last listing the tree
  // saw, so a reload of the same folder (a write, a slow mount's partial
  // answers) is no move at all; treeNav is the folder a click in the tree sent
  // the listing to, which its answer consumes.
  let listedAt = null;
  let treeNav = null;

  function makeNode(path, name, type, depth, entry) {
    const node = { path, name, type, depth, entry, expanded: false, loaded: false,
                   children: [], el: null, kidsEl: null, badgeEl: null };
    if (depth < 0) {
      // The root draws no row of its own: its name is the head, and its
      // children are the body.
      node.kidsEl = treeBody;
      nodes.set(path, node);
      return node;
    }
    const dir = type === "dir";
    node.badgeEl = el("span", { class: "ws-badge" });
    node.el = el("div", { class: "ws-node " + type, "data-path": path, title: path,
                          role: "treeitem", style: "--depth:" + depth },
      el("span", { class: "ws-twisty" }, dir ? svgIcon("i-m-chev-right") : null),
      el("span", { class: "file-ic " + type },
         svgIcon(dir ? "i-folder" : kindIcon(fileKind(name)))),
      el("span", { class: "ws-name" }, name),
      node.badgeEl);
    if (dir) {
      node.el.setAttribute("aria-expanded", "false");
      node.kidsEl = el("div", { class: "ws-kids", role: "group" });
      node.kidsEl.hidden = true;
      // A listing row dragged onto a folder of the tree moves into it, as it
      // does onto a folder row of the listing.
      ctx.wireMoveTarget(node.el, path);
      if (name === "human_code") findBrief(node);
    }
    nodes.set(path, node);
    paintNode(node);
    return node;
  }

  // A human_code/ folder is looked into as soon as its row is drawn, out of
  // the explorer's cache when it can be: holding a brief, the row is named
  // "Human code" with a page for its icon, and its name opens the brief as a
  // tab. The chevron still opens the folder, and its right-click menu is the
  // folder's, as any row's is.
  async function findBrief(node) {
    let data = ctx.cachedListing(node.path);
    if (!data) {
      try { data = await ctx.fsList(node.path); } catch (e) { return; }
    }
    if (data && nodes.get(node.path) === node) markBrief(node, data.entries);
  }

  function markBrief(node, entries) {
    node.brief = wsBriefIn(node.path, entries);
    node.el.classList.toggle("ws-brief", !!node.brief);
    node.el.querySelector(".ws-name").textContent = node.brief ? "Human code" : node.name;
    node.el.querySelector(".file-ic").replaceChildren(svgIcon(node.brief ? "i-text" : "i-folder"));
  }

  // A node and everything under it leave the map, so a folder deleted and made
  // again starts closed rather than as a row that remembers a dead subtree.
  function forget(node) {
    for (const p of node.children) {
      const kid = nodes.get(p);
      if (kid) forget(kid);
    }
    nodes.delete(node.path);
    if (selected === node) selected = null;
  }

  function reRoot(path) {
    for (const n of nodes.values()) if (n.el) n.el.remove();
    nodes.clear();
    treeBody.textContent = "";
    selected = null;
    treeRoot = makeNode(path, baseName(path) || "/", "dir", -1, null);
    treeRoot.expanded = true;
    treeLabel.textContent = wsFolderLabel(path, ctx.home());
    treeLabel.title = path;
    kickStatus();
  }

  // A folder's listing into its node: rows matched by name keep their node,
  // and with it whether they are open and what they hold; rows that are gone
  // go; new ones are made. Then every row is put in order, which moves the ones
  // already there rather than redrawing them.
  function fill(node, data) {
    const was = new Map(node.children.map((p) => [p, nodes.get(p)]));
    const kids = [];
    for (const e of wsTreeOrder(data.entries)) {
      const path = joinPath(node.path, e.name);
      let kid = was.get(path);
      if (kid && kid.type !== e.type) { forget(kid); kid.el.remove(); if (kid.kidsEl) kid.kidsEl.remove(); kid = null; }
      if (kid) { kid.entry = e; was.delete(path); }
      else kid = makeNode(path, e.name, e.type, node.depth + 1, e);
      kids.push(kid);
    }
    for (const gone of was.values()) {
      if (!gone) continue;
      forget(gone);
      gone.el.remove();
      if (gone.kidsEl) gone.kidsEl.remove();
    }
    node.children = kids.map((k) => k.path);
    node.loaded = true;
    if (node.el && node.name === "human_code") markBrief(node, data.entries);
    for (const kid of kids) {
      node.kidsEl.appendChild(kid.el);
      if (kid.kidsEl) node.kidsEl.appendChild(kid.kidsEl);
    }
  }

  function setExpanded(node, open) {
    node.expanded = open;
    if (!node.el) return;
    node.el.classList.toggle("open", open);
    node.el.setAttribute("aria-expanded", open ? "true" : "false");
    node.kidsEl.hidden = !open;
  }

  // A folder's listing, out of the explorer's cache when it has one and asked
  // for otherwise; the row breathes while it is on its way. Null on a failure,
  // which leaves the row closed rather than saying anything: the tree is a
  // view of folders the listing can still open and explain.
  async function list(node) {
    const hit = ctx.cachedListing(node.path);
    if (hit) return hit;
    if (node.el) node.el.classList.add("pending");
    try {
      return await ctx.fsList(node.path);
    } catch (e) {
      dbg("ws tree list failed:", e);
      return null;
    } finally {
      if (node.el) node.el.classList.remove("pending");
    }
  }

  async function expand(node) {
    if (!node.loaded) {
      const data = await list(node);
      if (!data || !nodes.has(node.path)) return false;
      fill(node, data);
    }
    setExpanded(node, true);
    return true;
  }

  function select(path) {
    const node = nodes.get(path) || null;
    if (selected && selected.el) selected.el.classList.remove("sel");
    selected = node;
    if (node && node.el) {
      node.el.classList.add("sel");
      node.el.scrollIntoView({ block: "nearest" });
    }
  }

  // The folder the listing is on, found in the tree: every folder from the
  // tree's root down to it opened (and listed, where it never was), then it
  // is the selected row unless a file's tab is in front, whose row that is. A
  // folder outside the tree's root is a new root (a move from outside the tree
  // has already rooted it there: movedFromOutside). No folder yet (the pane
  // expanded before its first listing landed, filesPath still "") is nothing
  // to root at: a root of "" lists the backend's default folder, home, under
  // a path of "", so every child would be "/" + name, and every folder
  // counts as inside it, so the listing's own answer could never re-root it.
  // The first listing's onListing reveals it instead.
  async function reveal(path) {
    if (!path) return;
    if (keepShut !== path) keepShut = null;
    if (!treeRoot || !insideDir(path, treeRoot.path)) reRoot(path);
    const parts = path.slice(treeRoot.path.length).split("/").filter(Boolean);
    let node = treeRoot, at = treeRoot.path;
    if (!node.loaded && !(await expand(node))) return;
    for (const seg of parts) {
      at = joinPath(at, seg);
      node = nodes.get(at);
      if (!node || node.type !== "dir") return;
      if (at === keepShut) break;
      if (!(await expand(node))) return;
    }
    if (on && !frontTab()) select(path);
  }

  // Whether the listing's move to `path` came from outside the tree, and so
  // roots the tree there. No folder yet ("") is no move: see reveal.
  function movedFromOutside(path) {
    if (!path || path === listedAt) return false;
    listedAt = path;
    const fromTree = treeNav === path;
    treeNav = null;
    return !fromTree;
  }

  function rootAt(path) {
    if (!treeRoot || treeRoot.path !== path) reRoot(path);
  }

  function insideDir(path, dir) {
    return path === dir || path.startsWith(dir === "/" ? "/" : dir + "/");
  }

  treeBody.addEventListener("click", (ev) => {
    const row = ev.target.closest(".ws-node");
    if (!row) return;
    const node = nodes.get(row.dataset.path);
    if (!node) return;
    if (node.type === "dir") {
      // The chevron only opens or closes the branch. The name also takes the
      // listing there, out of view, so the bar's crumbs say where it is, and
      // toggles the branch as the chevron does: a second click on an open
      // folder closes it.
      if (ev.target.closest(".ws-twisty")) {
        if (node.expanded) setExpanded(node, false);
        else { if (keepShut === node.path) keepShut = null; expand(node); }
        return;
      }
      // A brief's folder opens the brief by its name (findBrief).
      if (node.brief) { open(node.brief); return; }
      // A closed folder is opened by the listing's answer (onListing fills
      // the node and reveal opens it), not by a list of its own: asking here
      // as well read every folder twice, and a folder that fails failed twice.
      select(node.path);
      if (node.expanded) {
        keepShut = node.path;
        setExpanded(node, false);
      } else if (keepShut === node.path) keepShut = null;
      treeNav = node.path;
      ctx.navigate(node.path);
      return;
    }
    // The file's letter opens it with its changes marked, whatever the
    // tabs' default; the rest of the row opens it as the default says.
    if (node.type === "file" && ev.target.closest(".ws-badge.ws-marks-link")) {
      open(node.path, undefined, { marks: true });
      return;
    }
    if (node.type === "file") open(node.path);
    else if (node.entry) ctx.openFileActions(Object.assign({}, node.entry, { dir: parentOf(node.path) }));
  });

  // A file row pressed and dragged goes into the file area as a tab would
  // (the drag below); a folder has no tab to become, and stays a row the
  // listing's own drag can drop files onto.
  treeBody.addEventListener("pointerdown", (e) => {
    const row = e.target.closest(".ws-node.file");
    const node = row && nodes.get(row.dataset.path);
    if (node && node.type === "file") startDrag(e, { kind: "path", path: node.path }, row);
  });
  treeBody.addEventListener("click", swallowDragClick, true);
  treeBody.addEventListener("touchmove", (e) => {
    if (drag && drag.lifted && treeBody.contains(drag.src)) e.preventDefault();
  }, { passive: false });

  // The listing's right-click menu, over a row of the tree: the entry carries
  // the folder it is in, which is not the folder the listing is showing.
  treeBody.addEventListener("contextmenu", (ev) => {
    const row = ev.target.closest(".ws-node");
    const node = row && nodes.get(row.dataset.path);
    if (!node || !node.entry) return;
    // Android's long press is this menu as well as the drag's lift: a finger
    // that has carried the row somewhere is dragging, and one still held
    // where it lifted wants the menu, so the drag gives way.
    if (drag && drag.touch && treeBody.contains(drag.src)) {
      if (drag.moved) { ev.preventDefault(); return; }
      endDrag(false);
    }
    ev.preventDefault();
    ctx.openFileActions(Object.assign({}, node.entry, { dir: parentOf(node.path) }),
                        { x: ev.clientX, y: ev.clientY, pane: root });
  });

  function parentOf(path) {
    const i = path.lastIndexOf("/");
    return i > 0 ? path.slice(0, i) : "/";
  }

  // A folder written to (a rename, a delete, a new folder, an upload, a move)
  // read again where the tree has it open. The folder on screen is left to the
  // listing's own reload, whose answer arrives through onListing.
  async function refreshDir(path) {
    const node = nodes.get(path);
    if (!node || !node.loaded || path === ctx.path()) return;
    try {
      const data = await ctx.fsList(path);
      if (nodes.get(path) === node) fill(node, data);
    } catch (e) { dbg("ws tree refresh failed:", e); }
  }

  // ---- the tree's width ----------------------------------------------------
  // On the pane's root, so two panes keep two widths; only the markup's own
  // pane remembers its width, as only it remembers being expanded.
  function applyTreeW(px) {
    const max = root.clientWidth ? root.clientWidth * WS_TREE_MAX : px;
    treeW = Math.round(Math.max(WS_TREE_MIN, Math.min(px, max)));
    root.style.setProperty("--ws-tree-w", treeW + "px");
  }

  // The column seam's drag (sideResize, 26-side-pane.js) moving the other way:
  // the tree is anchored at the left, so rightward travel is a wider tree.
  (function treeResize() {
    let dragging = false, dragOff = 0;
    seam.addEventListener("pointerdown", (e) => {
      if (e.button !== 0) return;
      dragging = true;
      dragOff = treeW - e.clientX;
      seam.classList.add("dragging");
      seam.setPointerCapture(e.pointerId);
      e.preventDefault();
    });
    seam.addEventListener("pointermove", (e) => {
      if (dragging) applyTreeW(dragOff + e.clientX);
    });
    const finish = () => {
      if (!dragging) return;
      dragging = false;
      seam.classList.remove("dragging");
      if (ctx.id === "files") cfg.wsTreeW = treeW;
      relayout();
    };
    seam.addEventListener("pointerup", finish);
    seam.addEventListener("pointercancel", finish);
  })();

  // ---- the tabs --------------------------------------------------------------

  const groups = [];
  const byPath = new Map();   // one tab per file across every group
  let tabSeq = 0;
  // Where open() puts a new tab: the group last pressed in, VS Code's way;
  // null for the first.
  let focusGroup = null;

  function makeGroup() {
    const rowEl = el("div", { class: "ws-tab-row", role: "tablist" });
    // What a group with no tabs says, under a band that stays, so the band's
    // height and its drop slots do not move when the first file opens.
    const bodyEl = el("div", { class: "ws-body" },
      el("div", { class: "ws-empty" }, "Select a file in the tree to open it"));
    const keysEl = el("div", { class: "ws-keys" });
    const g = { el: el("div", { class: "ws-group" }, el("div", { class: "ws-tabs" }, rowEl, keysEl), bodyEl),
                rowEl, bodyEl, keysEl, tabs: [], active: null, col: null };
    const key = (cls, icon, label, run) => {
      const b = el("button", { type: "button", class: "ws-key " + cls, title: label,
                               "aria-label": label }, svgIcon(icon));
      b.addEventListener("click", () => { if (g.active) run(g.active); });
      keysEl.appendChild(b);
      return b;
    };
    g.keys = {
      save: key("ws-save", "i-m-save", "Save", (t) => save(t)),
      edit: key("ws-edit", "i-m-pencil", "Edit", (t) => toEditor(t, {})),
      download: key("ws-download", "i-m-download", "Download",
                    (t) => downloadFile(t.path, baseName(t.path))),
    };
    syncEmpty(g);
    syncKeys(g);
    return g;
  }

  // The keys at the band's right end are the front tab's: Save for a file that
  // can be written, armed while it has unsaved edits, Edit for a Markdown page,
  // and Download for anything that is on the disk, which a file read at a
  // commit or a branch, a diff and a new file never saved are not.
  function syncKeys(g) {
    const t = g.active, k = g.keys;
    k.save.hidden = !(t && t.rec && !t.rec.readOnly);
    k.save.disabled = k.save.hidden || !t.dirty || !!t.saving;
    k.edit.hidden = !(t && t.kind === "reader" && t.ready);
    k.download.hidden = !(t && t.path && t.kind !== "gitdiff" && !t.ref && !t.atRef && !t.unborn);
  }

  function syncEmpty(g) { g.el.classList.toggle("ws-none", !g.tabs.length); }

  // The chip is made once and repainted in place, the browser strip's way
  // (renderBrowserTabs, 42-browser.js): the name, a dot while the file has
  // unsaved edits (the cross takes its place under the pointer), and the cross.
  // An editor's chip also carries the key that shows and hides its file's
  // change marks, after the name (wsMarksKeyState says when it is there).
  function makeChip(tab) {
    const name = el("button", { type: "button", class: "tab-name", role: "tab",
                                title: tab.path || "" },
      el("span", { class: "tab-word" }, tab.title));
    // A diff tab says which diff after the name: "staged", or the commit's
    // short sha, smaller and dim, so two of one file tell apart.
    if (tab.suffix) name.appendChild(el("span", { class: "tab-suffix" }, tab.suffix));
    name.addEventListener("click", () => activate(tab));
    const chip = el("div", { class: "tab-chip" }, name);
    if (tab.kind === "editor") {
      const key = el("button", { type: "button", class: "ws-marks-key",
                                 "aria-pressed": "false" }, svgIcon("i-m-diff"));
      key.hidden = true;
      key.addEventListener("click", (e) => {
        e.stopPropagation();
        activate(tab);
        setMarks(tab, !tab.marksOn, true);
      });
      chip.appendChild(key);
    }
    chip.appendChild(el("span", { class: "ws-dirty", "aria-hidden": "true" }));
    chip.appendChild(el("button", {
      type: "button", class: "tab-del", "aria-label": "Close " + tab.title,
      onclick: (e) => { e.stopPropagation(); close(tab); },
    }, svgIcon("i-m-x")));
    // The middle button closes a tab, as in every browser and editor; its
    // press is kept from starting the browser's autoscroll.
    chip.addEventListener("mousedown", (e) => { if (e.button === 1) e.preventDefault(); });
    chip.addEventListener("auxclick", (e) => {
      if (e.button !== 1) return;
      e.preventDefault();
      close(tab);
    });
    tab.chip = chip;
    wireTabDrag(tab);
  }

  function paintChip(tab) {
    const word = tab.chip.querySelector(".tab-word");
    if (word.textContent !== tab.title) word.textContent = tab.title;
    tab.chip.classList.toggle("on", tab.group.active === tab);
    tab.chip.classList.toggle("dirty", !!tab.dirty);
    // A save waiting for the computer, or refused by it (51-drafts.js).
    const st = tab.rec ? tab.rec.state : null;
    tab.chip.classList.toggle("queued", st === "queued" || st === "recheck");
    tab.chip.classList.toggle("conflict", st === "conflict");
    tab.chip.firstElementChild.title = st === "queued" ? tab.path + " (will save when your computer is back)"
      : st === "recheck" ? tab.path + " (refused by your computer: checked when it is back)"
      : st === "conflict" ? tab.path + " (changed on your computer: not saved)" : tab.path || "";
    tab.chip.firstElementChild.setAttribute("aria-selected",
                                             tab.group.active === tab ? "true" : "false");
    const key = tab.chip.querySelector(".ws-marks-key");
    if (key) {
      const k = wsMarksKeyState(tab, markOf(tab.path, false), marksWanted(tab.path),
                                tab.marks ? tab.marks.hunks.length : 0);
      key.hidden = !k.show;
      key.title = k.title;
      key.setAttribute("aria-label", k.title);
      key.setAttribute("aria-pressed", k.pressed ? "true" : "false");
      tab.chip.classList.toggle("ws-keyed", k.show);
    }
    if (tab.group.active === tab) syncKeys(tab.group);
  }

  function addTab(g, props) {
    // `marksOn` is whether an editor shows its change marks, `marks` what
    // they are drawn from (the inline change marks below). `ref` is the
    // commit an editor's file was read at (a brief's Pinned), `hc` a brief's
    // viewer and what it knows (fillBrief). `kept` is a tab that has been in
    // the expanded pane, which the docked back arrow puts out of view rather
    // than closes (back); `over` the brief a docked file was opened over.
    const tab = Object.assign({ id: ++tabSeq, path: "", kind: "editor", title: "",
                                dirty: false, chip: null, body: null,
                                rec: null, mesh: null, closed: false, group: g,
                                marksOn: false, marks: null, ref: "", hc: null,
                                kept: on, over: null, ready: false, atRef: false, unborn: false }, props);
    // A diff tab (openGitDiff) brings a key of its own, which is never a
    // path, so open() of the same file still finds only its editor.
    tab.key = props.key || wsTabKey(tab.path, tab.ref);
    tab.body = el("div", { class: "ws-pane ws-" + tab.kind });
    makeChip(tab);
    g.tabs.push(tab);
    g.rowEl.appendChild(tab.chip);
    g.bodyEl.appendChild(tab.body);
    if (tab.path) byPath.set(tab.key, tab);
    paintChip(tab);
    syncEmpty(g);
    return tab;
  }

  // The tab in front of the group a file would open into; docked, the one tab
  // on screen.
  function frontTab() {
    if (solo) return solo;
    const g = focusGroup || groups[0];
    return g ? g.active : null;
  }

  function activate(tab) {
    const g = tab.group;
    const was = g.active;
    // A brief's place is taken while it still shows, since a hidden box has
    // no scroll to read.
    if (was && was !== tab) briefKeep(was);
    g.active = tab;
    for (const t of g.tabs) {
      t.body.classList.toggle("on", t === tab);
      paintChip(t);
    }
    // A film left playing in a tab nobody is looking at is sound from nowhere.
    if (was && was !== tab) pauseMedia(was);
    if (tab.rec) tab.rec.view.requestMeasure();
    if (tab.hc) briefBack(tab);
    if (tab.mesh) tab.mesh.resize();
    select(tab.path);
    // The index can have moved while the tab was behind another.
    if (tab.marksOn && tab.marks) loadBase(tab);
    syncWrap();
    // A strip wider than the group can leave the tab being switched to off its
    // end; scrolled to only then.
    requestAnimationFrame(() => {
      const r = tab.chip.getBoundingClientRect(), b = g.rowEl.getBoundingClientRect();
      if (r.left < b.left || r.right > b.right) {
        tab.chip.scrollIntoView({ block: "nearest", inline: "nearest" });
      }
    });
  }

  // The head's Wrap key reads as the editor's does (edSyncWrapButton), for
  // the tab in front of the group last pressed in: on for the setting, or for
  // a prose file, which wraps either way. Painted a tick late, so a caller that
  // activates a tab and then moves focusGroup is read after both. The more
  // menu's row for a brief goes by the same tab.
  let wrapQueued = false;
  function syncWrap() {
    if (wrapQueued) return;
    wrapQueued = true;
    queueMicrotask(() => {
      wrapQueued = false;
      const key = root.querySelector(".dock-wrap");
      if (!attached || !key) return;
      const t = on || solo ? frontTab() : null;
      root.querySelector(".dock-hc-cmd").hidden = !(t && t.kind === "humancode");
      const prose = !!t && (t.kind === "editor" || t.kind === "reader") && edWraps(t.path);
      key.setAttribute("aria-pressed", prose || cfg.editorWrapOn ? "true" : "false");
    });
  }

  // The head's Vim key reads as the editor's does (edSyncVimButton): one
  // setting for every tab, so nothing about the tab in front.
  function syncVim() {
    const key = root.querySelector(".dock-vim");
    if (key) key.setAttribute("aria-pressed", cfg.editorVimOn ? "true" : "false");
  }

  function pauseMedia(tab) {
    const v = tab.body.querySelector("video");
    if (v) v.pause();
  }

  // A file in a tab: the one already open if it is, otherwise a new tab at the
  // end of the strip, filled once what it shows has been read. `kind` is a
  // caller's say over the tap rules (the action sheet's Edit on a page), and
  // `opts.create` a file the first save will make, and `opts.marks` an editor
  // that shows its change marks whatever the tabs' default (a badge's click).
  // `opts.group` and `opts.index` put a new tab in that group at that slot of
  // its band (a tree row's drop), rather than at the end of the last group
  // pressed in. A tap on a brief's line also gives openEditor's `line`,
  // `lineEnd`, `ref` and `root` (29-editor.js): the file at that commit,
  // read-only, in a tab of its own, and the lines to show and tint, which a
  // tab already open is scrolled to as well. `opts.draftKey` names one of the
  // file's drafts (the unsaved list's row), and `opts.onGone` is told when the
  // tab closes. A Markdown page asked for as an editor becomes one where it is.
  // Docked, the tab opened is the one shown (solo), in place of the file that
  // was: that one may ask about unsaved edits, and a stay opens nothing.
  // `opts.over` is a brief the file covers instead, to go back to.
  async function open(path, kind, opts) {
    const have = byPath.get(wsTabKey(path, opts && opts.ref));
    const over = (opts && opts.over) || null;
    const covering = () => !on && attached && !over && solo && solo !== have;
    if (have) {
      if (covering() && !(await leaveSolo(have))) return null;
      activate(have);
      if (!on) { have.over = over; showSolo(have); }
      if (kind === "editor" && have.kind === "reader") await toEditor(have, opts || {});
      if (opts && opts.marks && have.kind === "editor" && !have.marksOn) setMarks(have, true);
      if (opts && opts.line && have.rec) showRange(have, opts);
      return have;
    }
    kind = kind || wsKindOf(path);
    const ref = ctx.refFor(path);
    // A page renders in a tab of the browser's (openRendered): it is served
    // sandboxed into an origin of its own, which a frame in this document would
    // undo. At a ref there is no page on the disk, so it opens as its source;
    // a brief at a ref is its JSON too, the explorer's rule (openEntry).
    if (kind === "html") {
      if (!ref) { ctx.openRendered(path); return null; }
      kind = "editor";
    }
    if (kind === "humancode" && ref) kind = "editor";
    if (ref && (kind === "media" || kind === "pdf" || kind === "mesh")) {
      toast("Can't preview " + (kind === "pdf" ? "PDFs" : kind === "mesh" ? "3D files"
                                                          : "images") + " from " + ref);
      return null;
    }
    if (kind === "pdf" && demoApiOn()) { toast("Not in the demo"); return null; }
    if (covering()) {
      if (!(await leaveSolo(null))) return null;
      // A second press on the same file while that one asked.
      if (byPath.has(wsTabKey(path, opts && opts.ref))) return open(path, kind, opts);
    }
    const into = (opts && opts.group) || focusGroup || groups[0];
    const atRef = (opts && opts.ref) || "";
    const tab = addTab(into, {
      path, kind, ref: atRef,
      // A brief is named as its folder's row is (markBrief).
      title: atRef ? baseName(path) + " @ " + edShortRef(atRef)
           : kind === "humancode" ? "Human code" : baseName(path),
      marksOn: kind === "editor" && !atRef && (opts && opts.marks ? true : cfg.wsInlineDiff),
      over, unborn: !!(opts && opts.create), onGone: (opts && opts.onGone) || null,
    });
    if (opts && opts.index != null) moveTab(tab, into, opts.index);
    activate(tab);
    if (!on) showSolo(tab);
    const ok = await fillTab(tab, opts || {}).catch((e) => { dbg("ws tab failed:", e); return false; });
    tab.ready = ok;
    if (ok && !tab.closed) paintChip(tab);
    if (!ok && !tab.closed) drop(tab);
    // Not a brief after all, or one this app cannot draw: the file as it is.
    if (!ok && tab.fallback) return open(path, tab.fallback, opts);
    return ok ? tab : null;
  }

  // A Markdown page's tab turned into its editor, in its place in the strip:
  // the page stays until the editor is there, and for good when the file could
  // not be read.
  async function toEditor(tab, opts) {
    if (tab.kind !== "reader" || !tab.ready) return;
    const page = tab.body.firstElementChild;
    tab.kind = "editor";
    tab.marksOn = opts.marks ? true : cfg.wsInlineDiff;
    syncKeys(tab.group);
    const ok = await fillTab(tab, opts).catch((e) => { dbg("ws edit failed:", e); return false; });
    if (tab.closed) return;
    if (!ok) {
      tab.kind = "reader";
      tab.marksOn = false;
      paintChip(tab);
      return;
    }
    page.remove();
    tab.body.classList.replace("ws-reader", "ws-editor");
    const chip = tab.chip;
    makeChip(tab);
    chip.replaceWith(tab.chip);
    paintChip(tab);
    tab.rec.view.requestMeasure();
    if (opts.line) edShowLine(opts.line, tab.rec.view);
    syncWrap();
  }

  // The lines a brief's tap points at, in a tab already open: the tint moved
  // to them, and the caret and the view after it.
  function showRange(tab, r) {
    const view = tab.rec.view;
    view.dispatch({ effects: edRangeComp.reconfigure(edRangeField(r)) });
    edShowLine(r.line, view);
  }

  // ---- a git diff in a tab -------------------------------------------------------
  // One file's diff from the Source control view: what is staged of it, with
  // the Staged list's Unstage on each block, or what a commit did to it, read
  // only. `info` is {scope: "staged"|"commit", rel, root, status, and for a
  // commit sha, short, subject, old}. Keyed by scope, commit and path rather
  // than by path, so the file's own editor is another tab beside it.
  function openGitDiff(info) {
    const key = "gitdiff:" + info.scope + ":" + (info.sha || "") + ":" + info.rel;
    const have = byPath.get(key);
    if (have) { activate(have); return have; }
    const into = focusGroup || groups[0];
    const tab = addTab(into, {
      key, kind: "gitdiff", path: info.root + "/" + info.rel, title: baseName(info.rel),
      suffix: info.scope === "staged" ? "staged" : (info.short || String(info.sha).slice(0, 7)),
      git: info,
    });
    activate(tab);
    fillTab(tab, {});
    return tab;
  }

  function fillGitDiff(tab) {
    const info = tab.git;
    const staged = info.scope === "staged";
    const view = scCommitDiffView({
      root: () => info.root,
      // An unstage lands, then the diff is read again: what is left staged.
      h: staged ? {
        apply: (p) => scApply(p).then((ok) => { if (!tab.closed) view.load(true); return ok; }),
        toast: (text) => toast(text),
      } : null,
    }, { scope: info.scope, path: info.rel, sha: info.sha, short: info.short,
         subject: info.subject, old: info.old || "", status: info.status });
    tab.gitView = view;
    tab.gitSig = staged ? JSON.stringify(gitFiles.get(info.rel) || null) : "";
    tab.body.appendChild(el("div", { class: "ws-scroll" }, view.el));
    view.load();
    return true;
  }

  // ---- a human-code brief in a tab --------------------------------------------
  // The brief screen's viewer and its side of the app (49-human-code.js), in a
  // tab: one tab per brief, its units reached through the viewer's own nav.
  // A tap on a line shows the file in the viewer's own source panel; the
  // panel's pencil opens it in the group beside the brief (briefOpen),
  // the Pinned/Now pair sits in the viewer's own head, by its search, since a
  // tab has no bar of its own, and what changed since the brief's commit is
  // asked on open and every HC_POLL_MS while the tab is in front.

  async function fillBrief(tab) {
    const data = await ctx.readText(tab.path);
    if (!data || tab.closed) return !!data;
    let brief = null;
    try { brief = JSON.parse(data.content); } catch (e) {}
    if (!hcIsBrief(brief)) { tab.fallback = "editor"; return false; }
    try { await ensureHumanCode(); } catch (e) {
      toast("Couldn't load the brief viewer");
      tab.fallback = "editor";
      return false;
    }
    if (tab.closed) return true;
    if (hcTooNew(brief)) {
      toast("This brief needs a newer PocketTUI");
      tab.fallback = "editor";
      return false;
    }
    const b = hcRecord(tab.path, brief);
    const note = el("div", { class: "ws-hc-note" });
    note.hidden = true;
    const host = el("div", { class: "ws-hc-host" });
    tab.body.append(note, host);
    const view = hcMountIn(host, b, (src) => briefOpen(tab, src), () => !on);
    const head = host.querySelector(".hc header");
    head.insertBefore(hcAtPair(b), head.querySelector(".hc-search"));
    tab.hc = { b, view, note, timer: setInterval(() => briefPoll(tab), HC_POLL_MS),
               state: null, edGroup: null };
    hcPaintInto(b, view, note);
    briefPoll(tab);
    return true;
  }

  function briefShown(tab) {
    return attached && !tab.closed && (on ? tab.group.active === tab : tab === solo);
  }

  async function briefPoll(tab) {
    const hc = tab.hc;
    if (!hc || !briefShown(tab)) return;
    if (await hcAskHunks(hc.b) && tab.hc === hc) hcPaintInto(hc.b, hc.view, hc.note);
  }

  // Where the viewer was, taken while it still shows (a hidden box has no
  // scroll to read) and put back when it shows again: behind another tab,
  // moved to another group, collapsed, or away with its session. The first
  // take stands until then.
  function briefKeep(tab) {
    if (tab.hc && !tab.hc.state && (on || tab === solo) && tab.body.classList.contains("on")) {
      tab.hc.state = tab.hc.view.state();
    }
  }

  function briefBack(tab) {
    const hc = tab.hc;
    if (hc && hc.state) { hc.view.restore(hc.state); hc.state = null; }
    if (hc) briefPoll(tab);
  }

  // The pencil of a brief's source panel: the file in the group beside the
  // brief's, the one the last press used while it lasts (wsBriefGroup), else a group made
  // beside it as a drop's split makes one, taken away again if the file does
  // not become a tab there. A file already open elsewhere is brought forward
  // where it is; one open in the brief's own group moves over rather than
  // covering the brief. Docked there is one tab to a pane, so the file goes
  // into the column's other explorer row (ctx.openBeside), or with no row for
  // it over the brief, whose back arrow then leads to the brief again.
  async function briefOpen(tab, src) {
    const t = tab.hc && hcTarget(tab.hc.b, src);
    if (!t) return;
    if (!on) {
      const owner = draftOwner();
      if (await ctx.openBeside(t.path, t.opts)) return;
      if (tab.closed || tab !== solo || draftAway(owner)) return;
      open(t.path, "editor", Object.assign({ over: tab }, t.opts));
      return;
    }
    const have = byPath.get(wsTabKey(t.path, t.opts.ref));
    if (have && have.group !== tab.group) {
      focusGroup = have.group;
      tab.hc.edGroup = have.group;
      open(t.path, "editor", t.opts);
      return;
    }
    let g = wsBriefGroup(groups, tab.group, tab.hc.edGroup);
    const made = !g;
    if (made) g = makeSplit("side", tab.group);
    if (!g) return;
    tab.hc.edGroup = g;
    if (have) moveTab(have, g, null);
    focusGroup = g;
    await open(t.path, "editor", Object.assign({ group: g }, t.opts));
    if (made && !g.tabs.length && groups.includes(g)) unsplit();
  }

  async function fillTab(tab, opts) {
    const path = tab.path;
    tab.atRef = !!ctx.refFor(path);
    if (tab.kind === "editor") {
      // The computer the open is for, as openEditor's (29-editor.js).
      const owner = draftOwner();
      let content = "", hash = "", readOnly = false, lossy = false;
      if (!opts.create) {
        let data = tab.ref ? await fsReadTextAt(path, tab.ref, opts.root || "")
                           : await ctx.readText(path);
        // Another computer came into force while the ref was read: no tab
        // state changes, and no fallback read goes out on its address.
        if (draftAway(owner)) return false;
        // The commit has gone from the repo since the brief was read: the
        // file on the disk instead, which is a tab of its own already if it
        // is open.
        if (data && data.error) {
          toast(edShortRef(tab.ref) + " is not in this repo, so this is the file as it is now");
          if (byPath.has(path)) { activate(byPath.get(path)); return false; }
          byPath.delete(tab.key);
          tab.ref = "";
          tab.key = path;
          tab.title = baseName(path);
          byPath.set(path, tab);
          paintChip(tab);
          data = await ctx.readText(path);
        }
        if (!data || draftAway(owner)) return false;
        content = data.content; hash = data.hash;
        lossy = !!data.lossy;
        readOnly = lossy || !!data.readonly;
      }
      // This device's unsaved text for the file (51-drafts.js), before the
      // view exists.
      const draft = readOnly ? null : await draftLookup(path, owner, opts.draftKey);
      try { await ensureCM(); } catch (e) { toast("Couldn't load the editor"); return false; }
      if (tab.closed) return true;
      if (draftAway(owner)) return false;
      // The marks live in a compartment of their own, so the chip's key adds
      // and removes them without touching the theme, Wrap or Vim.
      tab.marks = { comp: new window.CM6.Compartment(), ext: null, acts: null,
                    base: null, buf: null, hunks: [], timer: 0, seq: 0, sig: null };
      tab.rec = edMakeView({
        host: tab.body, path, content, readOnly,
        onDirty: (rec, dirty) => { tab.dirty = dirty; paintChip(tab); },
        onMark: () => paintChip(tab),
        onSave: () => save(tab),
        onQuit: (rec, bang) => close(tab, bang),
        extensions: [tab.marks.comp.of(tab.marksOn ? marksExt(tab) : []),
                     edRangeExt(opts.line ? { line: opts.line, lineEnd: opts.lineEnd } : null)],
      });
      tab.rec.hash = hash;
      draftApply(tab.rec, { content, hash }, draft);
      if (opts.line && tab.body.classList.contains("on")) edShowLine(opts.line, tab.rec.view);
      if (tab.marksOn) loadBase(tab);
      if (cfg.editorVimOn) { edDefineVimEx(); edLoadVimrc(); }
      if (lossy) toast("Not valid UTF-8 — opened read-only");
      return true;
    }
    if (tab.kind === "humancode") return fillBrief(tab);
    if (tab.kind === "gitdiff") return fillGitDiff(tab);
    if (tab.kind === "reader") {
      const data = await ctx.readText(path);
      if (!data || tab.closed) return !!data;
      const page = el("article", { class: "md-body" });
      // A relative image in the document is resolved against readerPath while
      // the document is built (mdSignImage, 33-md-reader.js), and the reader's
      // own file is not this one.
      const keep = readerPath;
      readerPath = path;
      try { page.appendChild(mdRender(data.content)); } finally { readerPath = keep; }
      tab.body.appendChild(el("div", { class: "ws-scroll" }, page));
      mdTypeset(page);
      if (data.lossy) toast("Not valid UTF-8 — some characters are missing");
      return true;
    }
    if (tab.kind === "mesh") {
      tab.mesh = await meshMount(tab.body, path, {});
      if (tab.closed && tab.mesh) { tab.mesh.destroy(); tab.mesh = null; }
      return true;
    }
    // A PDF the viewer's way (pdfFrameOpen, 08-links.js): in memory where it
    // can be, else on a link that heals.
    if (tab.kind === "pdf") {
      const got = await pdfFrameOpen(path,
                                     () => el("iframe", { class: "ws-frame", title: baseName(path) }),
                                     (f) => tab.body.appendChild(f), () => !tab.closed);
      if (got.auth) { rejectToken(); return false; }
      if (got.gone) return true;
      if (!got.h) { toast("Couldn't open " + baseName(path)); return false; }
      tab.pdf = got.h;
      return true;
    }
    // A picture or a film: the tag fetches the bytes itself and carries no
    // pairing header, so it is given the signed link the viewer is given
    // (fillViewer, 08-links.js).
    let url;
    try {
      const r = await fetch(apiURL("api/file_link?path=" + encodeURIComponent(path)),
                            { cache: "no-store", headers: authHeaders() });
      if (r.status === 401) { rejectToken(); return false; }
      if (!r.ok) throw new Error("HTTP " + r.status);
      url = apiURL((await r.json()).url);
    } catch (e) {
      toast("Couldn't open " + baseName(path));
      return false;
    }
    if (tab.closed) return true;
    let media;
    if (VIDEO_EXT_RE.test(path)) {
      media = el("video", { controls: "", playsinline: "", preload: "metadata" });
    } else {
      media = el("img", { alt: baseName(path) });
      bindZoom(media);
    }
    media.src = url;
    // Not "ws-media": that is the class of a media tab's own pane (addTab's
    // "ws-" + kind), and the box's display:flex on it would draw every
    // picture's pane at once, stacked, whichever tab is in front.
    tab.body.appendChild(el("div", { class: "ws-media-box" }, media));
    media.onerror = () => toast("Couldn't load " + baseName(path));
    return true;
  }

  // Ctrl+S, the save button nobody has to find, and vim's :w.
  async function save(tab) {
    if (!tab.rec || tab.rec.readOnly || tab.saving) return;
    tab.saving = true;
    paintChip(tab);
    try {
      if (await edViewSave(tab.rec)) { tab.unborn = false; wrote = true; kickStatus(); }
    } finally {
      tab.saving = false;
      if (!tab.closed) paintChip(tab);
    }
  }

  // A tab's own close. A file with unsaved edits asks first, in the app's own
  // dialog, unless its save waits for the computer and the store holds its
  // current text (51-drafts.js: kept and sent when it is back; draftKeep
  // writes it first); `force` is vim's :q!, which has already said discard.
  async function close(tab, force) {
    if (tab.closed) return;
    if (tab.dirty && !force && !(tab.rec && await draftKeep(tab.rec))) {
      if (tab.closed) return;
      const ok = await appConfirm("The edits since the last save will be lost.",
        { title: "Discard your unsaved changes to " + tab.title + "?",
          confirmLabel: "Discard" });
      if (!ok || tab.closed) return;
      if (tab.rec) draftDiscard(tab.rec);
    }
    drop(tab);
  }

  // Everything a tab holds goes with it: the editor's view out of the live set
  // the theme and the toggles walk, the 3D scene's GPU context, the film's
  // decoder. The neighbour to the right takes over, else the one to the left.
  function drop(tab) {
    if (tab.closed) return;
    tab.closed = true;
    if (tab.marks) clearTimeout(tab.marks.timer);
    if (tab.rec) { edDropView(tab.rec); tab.rec = null; }
    if (tab.mesh) { tab.mesh.destroy(); tab.mesh = null; }
    if (tab.gitView) tab.gitView.stop();
    if (tab.pdf) { tab.pdf.drop(); tab.pdf = null; }
    if (tab.hc) {
      clearInterval(tab.hc.timer);
      tab.hc.b.dead = true;
      tab.hc.view.destroy();
      tab.hc = null;
    }
    const v = tab.body.querySelector("video");
    if (v) { v.pause(); v.removeAttribute("src"); }
    const g = tab.group;
    const at = g.tabs.indexOf(tab);
    g.tabs.splice(at, 1);
    if (byPath.get(tab.key) === tab) byPath.delete(tab.key);
    tab.chip.remove();
    tab.body.remove();
    if (g.active === tab) {
      g.active = null;
      const next = g.tabs[at] || g.tabs[at - 1];
      if (next) activate(next);
    }
    syncEmpty(g);
    syncKeys(g);
    if (!g.tabs.length) unsplit();
    if (tab === solo) showSolo(tab.over && !tab.over.closed ? tab.over : null);
    syncWrap();
    if (tab.onGone) tab.onGone();
  }

  // ---- the grid of groups ------------------------------------------------------
  // One or two columns, each one group or two stacked (`cols`, each with its
  // `groups`; `groups` is every group in reading order, left column first). A
  // column of one group is its full height. A tab dropped on the right third
  // of a column, while there is only one, makes a column beside it; on the
  // lower half of a column holding one group, a group under that one (the drop
  // target above). The columns share the width by --ws-split, and a column of
  // two shares its height by --ws-split-l or --ws-split-r, as the left or the
  // right column it stands now; all three on the pane's root, remembered as
  // cfg.wsSplit, wsSplitL and wsSplitR by the markup's own pane, as the tree's
  // width is. A seam is in the document only while it has a group either side.

  const cols = [];
  const colSeam = el("div", { class: "ws-seam ws-group-seam ws-col-seam", role: "separator",
                              "aria-orientation": "vertical",
                              "aria-label": "Resize the file columns" });
  let splitShare = 0;
  const rowShare = { l: 0, r: 0 };

  function applySplit(share) {
    splitShare = share;
    root.style.setProperty("--ws-split", String(share));
  }

  function applyRowSplit(side, share) {
    rowShare[side] = share;
    root.style.setProperty("--ws-split-" + side, String(share));
  }

  const sideOf = (c) => (cols.indexOf(c) === 0 ? "l" : "r");

  // The tree seam's drag, turned for groups: the first group (or column) is
  // anchored at the top (or the left), so downward (rightward) travel is a
  // bigger first one. `area` is what the two share, `set` takes the share and
  // `keep` remembers it, for the markup's own pane only.
  function seamDrag(s, across, area, set, keep) {
    let dragging = false, grab = 0;
    s.addEventListener("pointerdown", (e) => {
      if (e.button !== 0) return;
      dragging = true;
      const b = s.getBoundingClientRect();
      grab = across ? e.clientX - b.left : e.clientY - b.top;
      s.classList.add("dragging");
      s.setPointerCapture(e.pointerId);
      e.preventDefault();
    });
    s.addEventListener("pointermove", (e) => {
      if (!dragging) return;
      const r = area.getBoundingClientRect();
      const avail = across ? r.width - s.offsetWidth : r.height - s.offsetHeight;
      if (avail < 2 * WS_GROUP_MIN) return;
      const at = across ? e.clientX - grab - r.left : e.clientY - grab - r.top;
      const first = Math.max(WS_GROUP_MIN, Math.min(at, avail - WS_GROUP_MIN));
      set(Math.round(first / avail * 10000) / 10000);
    });
    const finish = () => {
      if (!dragging) return;
      dragging = false;
      s.classList.remove("dragging");
      if (ctx.id === "files") keep();
      relayout();
    };
    s.addEventListener("pointerup", finish);
    s.addEventListener("pointercancel", finish);
  }

  seamDrag(colSeam, true, groupsEl, applySplit, () => { cfg.wsSplit = splitShare; });

  // A column's seam is its own, and which share it moves is read at the drag:
  // the right column becomes the left one when the left one goes.
  function makeCol() {
    const c = { el: el("div", { class: "ws-col" }), groups: [],
                seam: el("div", { class: "ws-seam ws-group-seam", role: "separator",
                                  "aria-orientation": "horizontal",
                                  "aria-label": "Resize the file groups" }) };
    seamDrag(c.seam, false, c.el, (v) => applyRowSplit(sideOf(c), v), () => {
      if (sideOf(c) === "l") cfg.wsSplitL = rowShare.l;
      else cfg.wsSplitR = rowShare.r;
    });
    return c;
  }

  // After the grid changed: `groups` in reading order again, and a seam that
  // has come into the document at the share last remembered for it.
  function syncGrid() {
    groups.length = 0;
    for (const c of cols) for (const g of c.groups) groups.push(g);
    groups.forEach((g, i) => g.el.setAttribute("data-group", String(i)));
    if (cols.length > 1 && !splitShare) applySplit(cfg.wsSplit);
    for (const c of cols) {
      const side = sideOf(c);
      if (c.groups.length > 1 && !rowShare[side]) {
        applyRowSplit(side, side === "l" ? cfg.wsSplitL : cfg.wsSplitR);
      }
    }
  }

  // A new group beside the grid's one column, or under `at` in its column, and
  // the tab into it. Only what is new is put into the document, so no other
  // group's body moves (a PDF's frame would load again if it did).
  function splitOff(tab, dir, at) {
    const g = makeSplit(dir, at);
    if (g) moveTab(tab, g, null);
  }

  // The new group alone, empty, for a tab to be moved or a file opened into;
  // null when the grid has no room that way.
  function makeSplit(dir, at) {
    if (dir === "side" ? cols.length > 1 : at.col.groups.length > 1) return null;
    const g = makeGroup();
    if (dir === "side") {
      const c = makeCol();
      c.groups.push(g);
      g.col = c;
      c.el.appendChild(g.el);
      cols[0].el.after(colSeam, c.el);
      cols.push(c);
      groupsEl.classList.add("ws-two");
    } else {
      const c = at.col;
      c.groups.push(g);
      g.col = c;
      at.el.after(c.seam, g.el);
      c.el.classList.add("ws-two");
    }
    syncGrid();
    return g;
  }

  // The group nothing is left in goes, and its column with it when that was
  // the column's last; the only group in the grid stays, empty or not.
  function unsplit() {
    const g = groups.find((x) => !x.tabs.length);
    if (!g) return;
    const c = g.col;
    const went = wsDropGroup(cols, g);
    if (!went) return;
    g.el.remove();
    if (went === "col") {
      c.el.remove();
      colSeam.remove();
      groupsEl.classList.remove("ws-two");
    } else {
      c.seam.remove();
      c.el.classList.remove("ws-two");
    }
    if (focusGroup === g) focusGroup = null;
    syncGrid();
    relayout();
  }

  (function firstGroup() {
    const c = makeCol(), g = makeGroup();
    c.groups.push(g);
    g.col = c;
    c.el.appendChild(g.el);
    cols.push(c);
    groupsEl.appendChild(c.el);
    syncGrid();
  })();

  // A tab to `index` of `g` (null for the end), within its group or out of it.
  // It moves rather than being copied, so one tab per path holds by itself;
  // the group it left shows its neighbour, as a close would leave it.
  function moveTab(tab, g, index) {
    const from = tab.group;
    const at = from.tabs.indexOf(tab);
    const moved = wsMoveTab(tab, g, index);
    if (!moved) return;
    const next = g.tabs[moved.index + 1];
    g.rowEl.insertBefore(tab.chip, next ? next.chip : null);
    if (from !== g) {
      briefKeep(tab);
      g.bodyEl.appendChild(tab.body);
      // Put back into the page, a PDF's frame fetches its file again.
      if (tab.pdf) tab.pdf.attached();
      if (from.active === tab) {
        from.active = null;
        const n = from.tabs[at] || from.tabs[at - 1];
        if (n) activate(n);
      }
    }
    activate(tab);
    focusGroup = g;
    syncEmpty(from);
    syncEmpty(g);
    if (moved.emptied) unsplit();
    relayout();
  }

  // On capture, so a press on an editor, a chip or a listing row counts
  // before whatever it does next opens a file.
  groupsEl.addEventListener("pointerdown", (e) => {
    const at = e.target.closest(".ws-group");
    const g = groups.find((x) => x.el === at);
    if (g) focusGroup = g;
    syncWrap();
  }, true);

  // ---- dragging a tab, or a file from the tree -------------------------------------
  // By pointer events rather than the HTML5 drag the listing's rows move files
  // with: that drag would offer a tab to every folder row as a file to move.
  // One controller carries either a tab or a tree file (the payload, which
  // wsDropPlan reads). A copy of the chip, or for a file its icon and name,
  // follows the pointer and the source stays in its place, dimmed, until the
  // release says where it goes: a slot in a band (a bar between two chips),
  // the right third or the lower half of a column while the grid has room
  // that way (a split beside or below), or another group's body. Escape, or a
  // cancelled pointer, puts it down where it was; a tree file let go outside
  // the file area does nothing.
  let drag = null;
  let swallowClick = false;
  const insBar = el("div", { class: "ws-drop-ins", "aria-hidden": "true" });
  const hint = el("div", { class: "ws-drop-hint", "aria-hidden": "true" });

  // A press on `src` that may become a drag of `payload`: a mouse after the
  // slop, a finger only after holding still WS_LIFT_MS, since the band and
  // the tree both scroll under a finger.
  function startDrag(e, payload, src) {
    if (drag || !on || !e.isPrimary) return;
    if (e.pointerType === "mouse" && e.button !== 0) return;
    const touch = e.pointerType !== "mouse";
    drag = { payload, src, id: e.pointerId, touch, x: e.clientX, y: e.clientY,
             lastX: e.clientX, lastY: e.clientY, lifted: false, moved: false,
             timer: 0, ghost: null, target: null, plan: null };
    window.addEventListener("pointermove", onDragMove);
    window.addEventListener("pointerup", onDragUp);
    window.addEventListener("pointercancel", onDragCancel);
    window.addEventListener("blur", onDragBlur);
    if (touch) drag.timer = setTimeout(lift, WS_LIFT_MS);
  }

  // The click a drag's release makes is not a press on the tab or the row.
  function swallowDragClick(e) {
    if (!swallowClick) return;
    swallowClick = false;
    e.preventDefault();
    e.stopPropagation();
  }

  function wireTabDrag(tab) {
    const chip = tab.chip;
    chip.addEventListener("pointerdown", (e) => {
      if (e.target.closest(".tab-del, .ws-marks-key")) return;
      startDrag(e, { kind: "tab", tab }, chip);
    });
    chip.addEventListener("click", swallowDragClick, true);
    // Once lifted the finger belongs to the tab, and the band must not scroll
    // under it; Android's long press would also open a menu on the same hold.
    chip.addEventListener("touchmove", (e) => {
      if (drag && drag.src === chip && drag.lifted) e.preventDefault();
    }, { passive: false });
    chip.addEventListener("contextmenu", (e) => {
      if (drag && drag.src === chip && drag.touch) e.preventDefault();
    });
  }

  function lift() {
    const d = drag;
    clearTimeout(d.timer);
    d.timer = 0;
    d.lifted = true;
    const src = d.src;
    try { src.setPointerCapture(d.id); } catch (e) {}
    const r = src.getBoundingClientRect();
    let copy, box;
    if (d.payload.kind === "tab") {
      copy = src.cloneNode(true);
      copy.classList.remove("on");
      box = "left:" + r.left + "px;top:" + r.top + "px;width:" + r.width + "px;height:"
            + r.height + "px";
    } else {
      // A tree row is the tree's width; its ghost is a chip of the file's
      // icon and name, set beside the press so it does not jump.
      const name = baseName(d.payload.path);
      copy = el("div", { class: "tab-chip ws-path-ghost" },
        el("span", { class: "file-ic file" }, svgIcon(kindIcon(fileKind(name)))),
        el("span", { class: "tab-name" }, el("span", { class: "tab-word" }, name)));
      box = "left:" + (d.x + 8) + "px;top:" + (d.y - r.height / 2) + "px;height:"
            + r.height + "px";
    }
    d.ghost = el("div", { class: "ws-tab-ghost", "aria-hidden": "true", style: box }, copy);
    document.body.appendChild(d.ghost);
    src.classList.add("dragging");
    document.body.classList.add("ws-tab-dragging");
    window.addEventListener("keydown", onDragKey, true);
    if (d.touch && navigator.vibrate) navigator.vibrate(10);
    follow();
  }

  function follow() {
    const d = drag;
    d.ghost.style.transform = "translate(" + (d.lastX - d.x) + "px," + (d.lastY - d.y) + "px)";
    const t = dropAt(d.lastX, d.lastY);
    d.plan = wsDropPlan(d.payload, t, groups,
                        d.payload.kind === "path" ? byPath.get(d.payload.path) : null);
    showTarget(d.plan ? t : null);
  }

  // The drop target under the pointer, from the boxes on screen now (a band
  // scrolls, and the seam moves). Only inside this workspace's groups: the
  // ghost takes no pointer, so what is under it is what it is over.
  function dropAt(x, y) {
    const hit = document.elementFromPoint(x, y);
    if (!hit || !groupsEl.contains(hit) || hit.closest(".ws-group-seam")) return null;
    const box = (n) => n.getBoundingClientRect();
    const geo = { cols: cols.length, groups: groups.map((g) => ({
      row: box(g.rowEl.parentNode), body: box(g.bodyEl),
      col: box(g.col.el), stack: g.col.groups.length,
      mids: g.tabs.map((t) => { const r = box(t.chip); return r.left + r.width / 2; }),
    })) };
    return wsDropTarget({ x, y }, geo);
  }

  function showTarget(t) {
    if (!t || t.kind !== "insert") insBar.remove();
    if (!t || t.kind === "insert") hint.remove();
    if (!t) return;
    if (t.kind === "insert") {
      const g = groups[t.group];
      const band = g.rowEl.parentNode;
      const tabs = g.tabs;
      const x = t.index < tabs.length ? tabs[t.index].chip.getBoundingClientRect().left
              : tabs.length ? tabs[tabs.length - 1].chip.getBoundingClientRect().right
              : g.rowEl.getBoundingClientRect().left + 2;
      insBar.style.left = Math.round(x - band.getBoundingClientRect().left - 1) + "px";
      if (insBar.parentNode !== band) band.appendChild(insBar);
      return;
    }
    const body = groups[t.group].bodyEl;
    hint.classList.toggle("bot", t.kind === "split" && t.dir === "down");
    hint.classList.toggle("side", t.kind === "split" && t.dir === "side");
    // The split's tint covers what the new group would take: below, from the
    // middle of the column's height rather than of the body under the band;
    // beside, the right half, whose middle is the body's own.
    if (t.kind === "split" && t.dir === "down") {
      const a = groups[t.group].col.el.getBoundingClientRect();
      hint.style.top = Math.round(a.top + a.height / 2 - body.getBoundingClientRect().top) + "px";
    } else hint.style.top = "";
    if (hint.parentNode !== body) body.appendChild(hint);
  }

  function onDragMove(e) {
    const d = drag;
    if (!d || e.pointerId !== d.id) return;
    d.lastX = e.clientX;
    d.lastY = e.clientY;
    const far = Math.hypot(e.clientX - d.x, e.clientY - d.y);
    if (d.lifted) {
      if (far > WS_TOUCH_SLOP) d.moved = true;
      follow();
      return;
    }
    // Before the lift, a finger that moves is scrolling the band or the tree
    // and the press is let go; a mouse that moves is dragging.
    if (d.touch ? far > WS_TOUCH_SLOP : far > WS_DRAG_SLOP) {
      if (d.touch) endDrag(false); else lift();
    }
  }
  function onDragUp(e) { if (drag && e.pointerId === drag.id) endDrag(true); }
  function onDragCancel(e) { if (drag && e.pointerId === drag.id) endDrag(false); }
  function onDragBlur() { endDrag(false); }
  // Escape puts the tab down where it was, and is not also the pane's Escape.
  function onDragKey(e) {
    if (e.key !== "Escape") return;
    e.preventDefault();
    e.stopPropagation();
    endDrag(false);
  }

  function endDrag(commit) {
    const d = drag;
    if (!d) return;
    drag = null;
    clearTimeout(d.timer);
    window.removeEventListener("pointermove", onDragMove);
    window.removeEventListener("pointerup", onDragUp);
    window.removeEventListener("pointercancel", onDragCancel);
    window.removeEventListener("blur", onDragBlur);
    window.removeEventListener("keydown", onDragKey, true);
    if (!d.lifted) return;
    swallowClick = true;
    setTimeout(() => { swallowClick = false; }, 0);
    d.ghost.remove();
    d.src.classList.remove("dragging");
    document.body.classList.remove("ws-tab-dragging");
    showTarget(null);
    const p = commit ? d.plan : null;
    if (!p || (p.tab && p.tab.closed) || !groups.includes(p.group)) return;
    if (p.op === "focus") { activate(p.tab); focusGroup = p.group; return; }
    if (p.op === "move") {
      if (p.split) splitOff(p.tab, p.split, p.group);
      else moveTab(p.tab, p.group, p.index);
      return;
    }
    dropOpen(p);
  }

  // A tree file opened where it was dropped. A split's new group is made
  // first; when the file does not become a tab there (a page opens in the
  // browser, a preview the ref cannot give), that group goes again.
  async function dropOpen(p) {
    const g = p.split ? makeSplit(p.split, p.group) : p.group;
    if (!g) return;
    focusGroup = g;
    await open(p.path, undefined, { group: g, index: p.index });
    if (p.split && !g.tabs.length && groups.includes(g)) unsplit();
  }

  function fileTabs() {
    const out = [];
    for (const g of groups) for (const t of g.tabs) out.push(t);
    return out;
  }

  // Unsaved tabs whose closing would lose text: one whose save waits for the
  // computer, with its current text in the store, keeps it (51-drafts.js).
  function dirtyCount() { return fileTabs().filter((t) => t.dirty && !draftKept(t.rec)).length; }

  // Waiting saves' text goes into the store first; only the tabs still at
  // risk after that are counted and asked about, and none asks nothing.
  async function askDiscardAll() {
    for (const t of fileTabs()) if (t.dirty && t.rec) await draftKeep(t.rec);
    const n = dirtyCount();
    if (!n) return true;
    const ok = await appConfirm(n === 1 ? "1 unsaved file will be discarded."
                                        : n + " unsaved files will be discarded.",
                                { title: "Close the file pane?", confirmLabel: "Discard" });
    if (ok) {
      for (const t of fileTabs()) if (t.dirty && t.rec && !draftKept(t.rec)) draftDiscard(t.rec);
    }
    return ok;
  }

  // Whatever lays itself out from its box is told the box moved: CodeMirror
  // measures its viewport, and the 3D scene sizes its canvas.
  function relayout() {
    for (const t of fileTabs()) {
      if (t.rec) t.rec.view.requestMeasure();
      if (t.mesh) t.mesh.resize();
    }
  }

  // ---- git badges ----------------------------------------------------------
  // The working tree's status for the repository the tree's root is in, asked
  // again while the workspace is on screen, at the diff pane's pace: never
  // more often than every 2 s, and four times as long as the last answer took,
  // up to a minute. A write made here asks at once.

  let marks = new Map();
  // The repository the badges are about, as status named it, and its rows by
  // repo-relative path: what an editor's change marks are read and staged by.
  let gitRoot = "";
  let gitFiles = new Map();
  // Whether any answer has landed: until one has, "" is "not asked yet" rather
  // than "not a repository".
  let statusSeen = false;

  function pollWanted() {
    return on && attached && !document.hidden && !!treeRoot && !demoApiOn()
           && hasCapStrict("git_status") && !ctx.refFor(treeRoot.path);
  }

  // One status question for the tree's root: wsPoller's { ms, data }, false
  // on a 401, null on anything else (a failure, or a root that moved on while
  // it was out).
  async function askStatus() {
    const at = treeRoot.path;
    try {
      const r = await fetch(apiURL("api/git/status?path=" + encodeURIComponent(at)),
                            { cache: "no-store", headers: authHeaders() });
      // The pairing code is being asked for; nothing more is asked until the
      // workspace is shown again.
      if (r.status === 401) { rejectToken(); return false; }
      const data = r.ok ? await r.json().catch(() => null) : null;
      if (!data || !treeRoot || treeRoot.path !== at) return null;
      return { ms: data.elapsed_ms, data };
    } catch (e) {
      dbg("ws git status failed:", e);
      return null;
    }
  }

  function paintStatus(data) {
    marks = data.root ? wsAggregate(data.files, data.root) : new Map();
    gitRoot = String(data.root || "").replace(/\/+$/, "");
    gitFiles = new Map((data.files || []).map((f) => [f.path, f]));
    statusSeen = true;
    paintAll();
    if (scp) scp.paint(gitFiles, gitRoot);
    // A staged diff whose file's row moved (staged more, unstaged, committed)
    // reads its diff again.
    for (const t of fileTabs()) {
      if (t.kind !== "gitdiff" || t.git.scope !== "staged" || !t.gitView) continue;
      const sig = JSON.stringify(gitFiles.get(t.git.rel) || null);
      if (sig !== t.gitSig) { t.gitSig = sig; t.gitView.load(true); }
    }
  }

  const poller = wsPoller(pollWanted, askStatus, paintStatus);
  const kickStatus = poller.kick;

  const onVisibility = () => {
    if (document.hidden) poller.stop();
    else kickStatus();
  };
  document.addEventListener("visibilitychange", onVisibility);

  // ---- the Source control view ---------------------------------------------
  // The column shows the tree or scPanel, never both. Its lists are the poll's
  // rows above, painted on every answer; its writes go through the diff pane's
  // apply request and ask the poll at once, so a ticked file moves list
  // within the one answer that follows.

  // The ref the tree is read at, which is the view's too: at a branch there is
  // no working tree to stage in, and the poll is off.
  function scRef() { return treeRoot ? ctx.refFor(treeRoot.path) : ""; }

  function scApply(payload) {
    return diffApplyTo(gitRoot, payload, toast).finally(kickStatus);
  }

  function scRoot() { return scRef() ? ctx.refRoot() : gitRoot; }

  function scContext() {
    return {
      root: scRoot,
      ref: scRef,
      branch: ctx.branch,
      apply: scApply,
      toast: (text, ms) => toast(text, ms),
      kickStatus,
      openFile: (rel, opts) => open(gitRoot + "/" + rel, "editor", opts),
      openStagedDiff: (f) => openGitDiff({ scope: "staged", rel: f.path, root: gitRoot,
                                           status: f.status[0] }),
      // An untracked folder is a place, not a diff: the tree goes there.
      openFolder: (rel) => {
        setView("files");
        ctx.navigate(gitRoot + "/" + rel.replace(/\/$/, ""));
      },
      // A commit's file from the History section: read only, at that commit.
      openCommitDiff: (info) => openGitDiff({
        scope: "commit", rel: info.path, root: scRoot(), sha: info.sha, short: info.short,
        subject: info.subject, old: info.old, status: info.status,
      }),
      commit: (message) => scPost("api/git/commit", { root: gitRoot, message: message }),
    };
  }

  function setView(v) {
    if (v === "sc" && !hasCapStrict("git_log")) v = "files";
    wsView = v;
    const sc = v === "sc";
    if (sc && !scp) {
      scp = scPanel(scContext());
      scBox.appendChild(scp.el);
      if (statusSeen) scp.paint(gitFiles, gitRoot);
    }
    treeBody.hidden = sc;
    scBox.hidden = !sc;
    segFiles.classList.toggle("on", !sc);
    segSc.classList.toggle("on", sc);
    segFiles.setAttribute("aria-selected", sc ? "false" : "true");
    segSc.setAttribute("aria-selected", sc ? "true" : "false");
    if (sc) kickStatus();
  }
  segFiles.addEventListener("click", () => setView("files"));
  segSc.addEventListener("click", () => setView("sc"));

  // The server's say (syncScCap, 50-source-control.js): no git_log, no tab.
  function syncCaps() {
    segSc.hidden = !hasCapStrict("git_log");
    if (segSc.hidden && wsView === "sc") setView("files");
    if (scp) scp.syncCaps();
  }
  syncCaps();

  // The branch picker moved (syncRefBar, 28-file-explorer.js). Back on the
  // working tree the poll has to be asked again: it stopped itself at the ref.
  let lastRef = "";
  function syncRef() {
    const ref = scRef();
    if (ref === lastRef) return;
    lastRef = ref;
    if (scp) scp.setRef(ref);
    if (!ref) kickStatus();
  }

  function markOf(path, isDir) {
    if (!(on || solo) || ctx.refFor(path)) return null;
    return wsMarkFor(marks, path, isDir);
  }

  function paintNode(node) {
    if (!node.badgeEl) return;
    const isDir = node.type === "dir";
    const m = markOf(node.path, isDir);
    node.badgeEl.className = "ws-badge" + (m ? " " + m.kind + (isDir ? " dot" : "") : "");
    node.badgeEl.textContent = m && !isDir ? m.text : "";
    // A file's letter is also the way to it with its changes marked, and says
    // so under the pointer.
    const live = !!m && !isDir && m.kind !== "del" && wsKindOf(node.path) === "editor"
                 && marksWanted(node.path);
    node.badgeEl.classList.toggle("ws-marks-link", live);
    if (live) node.badgeEl.title = "Open with its changes marked";
    else node.badgeEl.removeAttribute("title");
  }

  // The listing's rows and tiles, by the name fileRow and fileTile stamp on
  // them. A row with nothing to say has no badge at all.
  function paintListing() {
    const dir = ctx.path();
    for (const row of ctx.q("files-list").querySelectorAll("[data-name]")) {
      const isDir = !!row.querySelector(".file-ic.dir");
      const m = markOf(joinPath(dir, row.dataset.name), isDir);
      let b = row.querySelector(".git-badge");
      if (!m) { if (b) b.remove(); continue; }
      if (!b) {
        b = el("span", { class: "git-badge" });
        if (row.classList.contains("file-tile")) row.querySelector(".file-slot").appendChild(b);
        else row.insertBefore(b, row.querySelector(".file-meta"));
      }
      b.className = "git-badge " + m.kind + (isDir ? " dot" : "");
      b.textContent = isDir ? "" : m.text;
    }
  }

  function paintAll() {
    for (const n of nodes.values()) paintNode(n);
    paintListing();
    // An editor's marks compare with the index, which the poll has just seen
    // through status: a file whose row changed (staged from the terminal,
    // committed, new) reads its base again.
    for (const t of fileTabs()) {
      if (t.marksOn && t.marks && t.rec && t.marks.sig !== marksSig(t.path)) loadBase(t);
      else if (t.kind === "editor") paintChip(t);
    }
  }

  // ---- inline change marks -------------------------------------------------
  // An editor tab's own (wsLineDiff and the rest above): tab.marksOn says
  // whether it shows them, tab.marks holds their compartment, the base they
  // compare with (the index's copy, empty for a file git has never seen) and
  // the hunks last counted, recounted 150 ms after the typing stops.

  // The path git knows `path` by, or "" for one outside the repository.
  function relPath(path) {
    return gitRoot && path.startsWith(gitRoot + "/") ? path.slice(gitRoot.length + 1) : "";
  }

  // Whether `path` can have marks here: inside the repository the badges are
  // about, not a ref's read-only copy, on a computer that reads the index and
  // takes a staged hunk.
  function marksWanted(path) {
    return !!relPath(path) && !ctx.refFor(path)
           && hasCapStrict("git") && hasCapStrict("git_index");
  }

  // What says a base read is out of date: the repository and the file's row
  // in the last status answer.
  function marksSig(path) {
    const rel = relPath(path);
    return gitRoot + "\n" + JSON.stringify((rel && gitFiles.get(rel)) || null);
  }

  function marksExt(tab) {
    const m = tab.marks;
    if (!m.ext) m.ext = wsMarksKit().ext(() => {
      clearTimeout(m.timer);
      m.timer = setTimeout(() => drawMarks(tab), 150);
    });
    return m.ext;
  }

  // The chip's key, or a badge's click: marks on or off for this tab, and with
  // `remember` the default for the next changed file opened.
  function setMarks(tab, on, remember) {
    if (remember) cfg.wsInlineDiff = on;
    tab.marksOn = on;
    const m = tab.marks;
    if (m && tab.rec && !tab.closed) {
      clearTimeout(m.timer);
      m.hunks = [];
      tab.rec.view.dispatch({ effects: m.comp.reconfigure(on ? marksExt(tab) : []) });
      if (on) loadBase(tab);
    }
    paintChip(tab);
  }

  // The index's copy of the file. Not in the index: a file git has never seen
  // (badged new) is all added; anything else not there (ignored, or a read
  // that failed) has no marks rather than a wrong whole-file green.
  async function loadBase(tab) {
    const m = tab.marks;
    if (!m || tab.closed || !tab.marksOn) return;
    const seq = ++m.seq;
    m.sig = marksSig(tab.path);
    let base = null;
    if (marksWanted(tab.path)) {
      try {
        const r = await fetch(apiURL("api/fs/read?path=" + encodeURIComponent(tab.path)
          + "&ref=%3A&root=" + encodeURIComponent(gitRoot)),
          { cache: "no-store", headers: authHeaders() });
        if (r.status === 401) { rejectToken(); return; }
        if (r.ok) {
          const data = await r.json();
          base = Object.assign(wsSplitLines(data.content), { tracked: true });
        } else if (r.status === 404) {
          const mk = markOf(tab.path, false);
          if (mk && mk.kind === "new") base = { lines: [], eol: true, tracked: false };
        }
      } catch (e) {
        dbg("ws marks base failed:", e);
      }
    }
    if (seq !== m.seq || tab.closed || !tab.marksOn) return;
    m.base = base;
    drawMarks(tab);
  }

  // Count the hunks between the base and the buffer and draw them.
  function drawMarks(tab) {
    const m = tab.marks;
    if (!m || !tab.rec || tab.closed) return;
    clearTimeout(m.timer);
    m.timer = 0;
    if (!tab.marksOn) return;
    const view = tab.rec.view;
    let hunks = [];
    if (m.base) {
      const buf = wsSplitLines(view.state.doc.toString());
      if (Math.max(buf.lines.length, m.base.lines.length) > WS_DIFF_MAX_LINES) {
        toast("Too long to mark its changes");
        setMarks(tab, false);
        return;
      }
      hunks = wsLineDiff(wsLineKeys(m.base), wsLineKeys(buf));
      m.buf = buf;
    }
    m.hunks = hunks;
    if (!tab.rec.readOnly && !m.acts) m.acts = () => hunkActs(tab);
    view.dispatch({ effects: wsMarksKit().set.of(
      wsMarksKit().build(view.state.doc, hunks, m.base, tab.rec.readOnly ? null : m.acts)) });
    paintChip(tab);
  }

  // A hunk's tick and cross, the diff pane's (diffActs, 37-git-diff.js). Which
  // hunk they act on is read from where they sit when pressed, so a box kept
  // across a recount still acts on its own lines.
  function hunkActs(tab) {
    const box = diffActs([
      ["Stage this change", "i-check", "ok", () => hunkAct(tab, box, "stage")],
      ["Revert this change", "i-x", "danger", () => hunkAct(tab, box, "revert")],
    ]);
    box.classList.add("cm-ws-acts");
    // The press stays off the editor, which would otherwise move its caret.
    box.addEventListener("mousedown", (e) => e.preventDefault());
    return box;
  }

  // The hunk whose first line `line` (1-based) is: its removed block's line,
  // or its first added line.
  function hunkAt(doc, hunks, line) {
    return hunks.find((h) => (h.al ? Math.min(h.b + 1, doc.lines) : h.b + 1) === line) || null;
  }

  async function hunkAct(tab, node, what) {
    const m = tab.marks, view = tab.rec && tab.rec.view;
    if (!m || !view || !m.base) return;
    let pos;
    try { pos = view.posAtDOM(node); } catch (e) { return; }
    // A recount still pending first, so the hunks are the text's.
    if (m.timer) drawMarks(tab);
    const h = hunkAt(view.state.doc, m.hunks, view.state.doc.lineAt(pos).number);
    if (!h) return;
    if (what === "revert") {
      // The buffer, not the disk: a clean editor writes at once, as the diff
      // pane's revert writes the file; with unsaved edits it stays unsaved.
      const clean = !tab.dirty;
      view.dispatch({ changes: wsRevertEdit(m.base, m.buf, h) });
      if (clean) await save(tab);
      return;
    }
    const rel = relPath(tab.path);
    if (m.base.tracked) {
      await diffApplyTo(gitRoot, { path: rel, action: "stage_hunk",
                                   patch: wsHunkPatch(rel, m.base, m.buf, h) }, toast);
    } else if (tab.dirty) {
      // A new file is staged whole, from the disk.
      toast("Save the file to stage it");
      return;
    } else {
      await diffApplyTo(gitRoot, { path: rel, action: "stage_file" }, toast);
    }
    kickStatus();
    loadBase(tab);
  }

  // ---- on and off ------------------------------------------------------------

  // The listing out of view into the holder and back: the same element, so its
  // listeners and the bar above it keep working. It comes back at the scroll it
  // left with, while it is still on that folder.
  function stow(away) {
    if (away === (wrap.parentNode === hold)) return;
    if (away) {
      listAt = { path: ctx.path(), y: wrap.scrollTop };
      hold.appendChild(wrap);
      return;
    }
    wsEl.before(wrap);
    if (listAt && listAt.path === ctx.path()) wrap.scrollTop = listAt.y;
    // Off, this takes the listing's badges away with the poll that kept them.
    paintListing();
  }

  // The docked pane's one tab, or with null its listing again. The tab, its
  // group and its column are marked and the stylesheet hides the rest, so
  // nothing moves in the page: a PDF's frame put back into it would load again.
  function showSolo(tab) {
    if (solo && solo !== tab && !solo.closed) { briefKeep(solo); pauseMedia(solo); }
    solo = tab;
    if (tab) {
      focusGroup = tab.group;
      if (tab.group.active !== tab) activate(tab);
    }
    drawSolo();
    syncWrap();
    if (!attached) return;
    if (!tab) {
      if (wrote) { wrote = false; ctx.relist(); }
      return;
    }
    if (tab.hc) briefBack(tab);
    syncVim();
  }

  // Only on the pane: in a session's record the root is another workspace's.
  function drawSolo() {
    if (!attached) return;
    const t = solo;
    root.classList.toggle("ws-file", !!t);
    for (const g of groups) g.el.classList.toggle("ws-front", !!t && t.group === g);
    for (const c of cols) c.el.classList.toggle("ws-front", !!t && t.group.col === c);
    if (!on) stow(!!t);
  }

  // The docked file's way back: a tab that has been in the expanded pane goes
  // out of view, its place there kept; one that never was closes, with its
  // question about unsaved edits. A file over a brief leads back to the brief.
  // False when a stay left it where it was.
  async function back() {
    const t = solo;
    if (!t) return true;
    if (t.kept) showSolo(t.over && !t.over.closed ? t.over : null);
    else await close(t);
    return solo !== t;
  }

  // Every docked file out of the way, for `next` (a tab, or nothing) to show.
  async function leaveSolo(next) {
    while (solo && solo !== next && !on) if (!(await back())) return false;
    return true;
  }

  // On: the tree catches up with the folder the listing is on, and the tab the
  // pane showed docked is where it was in its group. Off keeps the front tab
  // of the group last pressed in on screen (solo), or puts the listing back
  // when there is none, and leaves every tab, saved or not, mounted: a collapse
  // discards nothing. Called before the pane narrows and after it widens
  // (syncFilesExpand, 28-file-explorer.js).
  function setOn(v) {
    if (v === on) return;
    if (!v) for (const g of groups) if (g.active) briefKeep(g.active);
    const front = frontTab() || (groups.find((g) => g.active) || {}).active || null;
    on = v;
    root.classList.toggle("ws-on", v);
    if (v) {
      solo = null;
      drawSolo();
      for (const t of fileTabs()) { t.kept = true; t.over = null; }
      if (!treeW) applyTreeW(cfg.wsTreeW || WS_TREE_W);
      stow(true);
      // A folder the listing moved to while the pane was collapsed is one the
      // tree never saw, so the address bar's folder is the root again.
      if (movedFromOutside(ctx.path())) rootAt(ctx.path());
      reveal(ctx.path());
      relayout();
      kickStatus();
      for (const g of groups) if (g.active && g.active.hc) briefBack(g.active);
      syncWrap();
      syncVim();
      paintListing();
    } else {
      endDrag(false);
      poller.stop();
      for (const t of fileTabs()) if (t !== front) pauseMedia(t);
      solo = front;
      if (front) focusGroup = front.group;
      drawSolo();
    }
  }

  // Around a change of the docked pane's width: a brief's place is taken at
  // the width it was read at, and put back once the new one is in force.
  function beforeResize() { if (solo) briefKeep(solo); }
  function afterResize() {
    if (solo && solo.hc) briefBack(solo);
    relayout();
  }

  // Off the pane for a rail switch (filesStash, 28-file-explorer.js): the
  // workspace goes into the leaving session's record whole, views and all, and
  // comes back with it, on the file it was showing. Hidden where it is rather
  // than taken out of the page: a frame out of the document loads again on its
  // way back in, and a PDF would come back on its first page.
  function detach() {
    setOn(false);
    if (solo) { briefKeep(solo); pauseMedia(solo); }
    root.classList.remove("ws-file");
    stow(false);
    attached = false;
    wsEl.style.display = "none";
    root.style.removeProperty("--ws-tree-w");
    root.style.removeProperty("--ws-split");
    root.style.removeProperty("--ws-split-l");
    root.style.removeProperty("--ws-split-r");
  }

  function attach() {
    if (attached) return;
    attached = true;
    wsEl.style.display = "";
    if (treeW) root.style.setProperty("--ws-tree-w", treeW + "px");
    if (splitShare) root.style.setProperty("--ws-split", String(splitShare));
    for (const side of ["l", "r"]) {
      if (rowShare[side]) root.style.setProperty("--ws-split-" + side, String(rowShare[side]));
    }
    drawSolo();
    syncWrap();
    syncVim();
  }

  // The end of it: the pane closed, the computer it was reading switched, or
  // the session whose record held it gone (releaseFileView). Nothing is asked
  // here; the callers that need an answer ask first, and text the store will
  // not hold is kept in memory (edDropView). One in a record is off
  // the pane already, and the pane's settings are another workspace's by now.
  function destroy() {
    endDrag(false);
    for (const t of fileTabs()) drop(t);
    if (scp) { scp.destroy(); scp = null; }
    if (attached) detach();
    wsEl.remove();
    document.removeEventListener("visibilitychange", onVisibility);
    wsLive.delete(api);
  }

  // A listing landed in the pane: the tree shows where it is, and the rows
  // get their badges.
  function onListing(data) {
    if (!on) return;
    if (movedFromOutside(data.path)) rootAt(data.path);
    if (treeRoot && insideDir(data.path, treeRoot.path)) {
      const node = nodes.get(data.path);
      if (node) fill(node, data);
    }
    reveal(data.path);
    paintListing();
  }

  // The tab whose editor holds `host` saves, if this workspace has it.
  function saveAt(host) {
    for (const t of fileTabs()) {
      if (t.rec && t.rec.view.dom === host) { save(t); return true; }
    }
    return false;
  }

  // A file deleted from under its tab takes the tab with it; one holding
  // unsaved edits asks first (close). A tab of it at a commit stays.
  function closePath(path) {
    const tab = byPath.get(path);
    if (tab) close(tab);
  }

  const api = {
    get on() { return on; },
    get attached() { return attached; },
    // The file the docked pane is showing over its listing, or null.
    get solo() { return solo; },
    back, leaveSolo, beforeResize, afterResize,
    groups,
    setOn, onListing, refreshDir, kickStatus, open, close, closePath,
    attach, detach, destroy, dirtyCount, askDiscardAll, saveAt, relayout,
    syncCaps, syncRef, syncWrap, syncVim,
    get view() { return wsView; },
  };
  wsLive.add(api);
  return api;
}

// Ctrl+S (Cmd+S) saves the file being typed in, when that is a workspace tab:
// the terminal and the editor screen keep the key as they had it. On capture,
// so the browser's own Save Page never sees it.
document.addEventListener("keydown", (e) => {
  if (!(e.ctrlKey || e.metaKey) || e.shiftKey || e.altKey) return;
  if (String(e.key).toLowerCase() !== "s") return;
  const host = e.target && e.target.closest && e.target.closest(".ws-body .cm-editor");
  if (!host) return;
  for (const ws of wsLive) {
    if (ws.saveAt(host)) {
      e.preventDefault();
      e.stopPropagation();
      return;
    }
  }
}, true);
