// ============================================================
// Session list
// ============================================================
// Both kill entry points — a row's trash button and the session sheet's kill
// row — ask the same question through the same themed dialog.
function confirmKill(name) {
  return appConfirm("Programs running in it are terminated.",
                    { title: "Kill '" + name + "'?", confirmLabel: "Kill" });
}

function trashBtn(s) {
  return el("button", {
    class: "icon-btn btn-trash", type: "button",
    "aria-label": "Kill session " + s.name,
    onclick: async (e) => {
      e.stopPropagation();
      if (await confirmKill(s.name)) killSession(s.name);
    },
  }, svgIcon("i-trash"));
}

// The bell's three faces — off dim, "on" lit, "quiet" lit but slashed — set
// in one place so the first render and every later tap agree on glyph, class,
// and spoken label alike.
function setBellState(btn, mode, name) {
  btn.classList.toggle("on", mode === "on");
  btn.classList.toggle("quiet", mode === "quiet");
  const icon = mode === "quiet" ? "#i-bell-off" : "#i-bell";
  const use = btn.querySelector("use");
  use.setAttributeNS("http://www.w3.org/1999/xlink", "xlink:href", icon);
  use.setAttribute("href", icon);
  btn.setAttribute("aria-label",
    mode === "on" ? "Notifications with sound for " + name :
    mode === "quiet" ? "Silent notifications for " + name :
    "Notifications off for " + name);
}

// ---- unread marks -----------------------------------------------------------
// A session whose watcher flipped to "waiting" while it was not the one on
// screen is marked unread until it is opened. Detection is the transition, not
// the state: successive /api/sessions payloads are diffed here, because this
// is the only place another session's state ever reaches this client — the
// terminal's own control frames are always the open session's (seen by
// definition), and a Web Push never hands the page a payload, only the
// notification tap that opens the session anyway. Marks persist so a reload
// keeps them; the in-memory baseline does not, so the first list after a
// reload can never re-mark what is merely still waiting.
const UNREAD_KEY = "pockettui_unread";
// One map per profile, not one map: two computers can each have a session
// called "work", and a mark left on one of them says nothing about the other.
// The profile's own id is the key, and "-" stands for the device that has no
// profile at all — nothing can be marked there, but nothing has to special-case
// it either.
function unreadProfileKey() { return activeProfileId() || "-"; }
// Every profile's marks. Before profiles there was one flat map, session name
// to when — that map was this device's one computer's, so it becomes that
// profile's rather than being thrown away. The values tell the two shapes
// apart: a timestamp, or a map of them.
function unreadAll() {
  let m = null;
  try { m = JSON.parse(localStorage.getItem(UNREAD_KEY)); } catch (e) {}
  if (!m || typeof m !== "object") return {};
  const flat = Object.keys(m).some((k) => !m[k] || typeof m[k] !== "object");
  if (!flat) return m;
  const nested = {};
  nested[unreadProfileKey()] = m;
  return nested;
}
function unreadMap() {
  const m = unreadAll()[unreadProfileKey()];
  return m && typeof m === "object" ? m : {};
}
function saveUnread(m) {
  const all = unreadAll();
  all[unreadProfileKey()] = m;
  try { localStorage.setItem(UNREAD_KEY, JSON.stringify(all)); } catch (e) {}
}
// A forgotten computer takes its marks with it (removeProfile, 02-debug-log.js).
function dropProfileUnread(id) {
  const all = unreadAll();
  if (!(id in all)) return;
  delete all[id];
  try { localStorage.setItem(UNREAD_KEY, JSON.stringify(all)); } catch (e) {}
}
// Opening the session is what marks it read — openTerminal calls this. The
// row's class comes off in place too, so the clear never waits on a reload.
function clearUnread(name) {
  const m = unreadMap();
  if (name in m) { delete m[name]; saveUnread(m); }
  const row = $("list").querySelector('.item[data-name="' + CSS.escape(name) + '"]');
  if (row) row.classList.remove("unread");
}
// ---- the explorer's last folder, per session --------------------------------
// Opening the explorer again in a session it was open in lands where it was
// left, rather than on the terminal's cwd (filesOpenAtCwd, 28-file-explorer.js).
// Keyed by what tmux calls the session for its whole life — its id and its
// creation time, both in every /api/sessions row — so a rename keeps the folder,
// and a tmux server restart, which hands the ids out again from $0, does not
// give a new session an old one's folder. One map per profile, the unread
// marks' rule: two computers can each have a session called "work".
const FILES_LAST_KEY = "pockettui_files_last";
// Session name to key, from the latest payload. A session the list has not yet
// named has no key, and no folder is remembered for it or read back.
let sessionKeys = new Map();
function sessionKey(name) { return sessionKeys.get(name) || ""; }
function filesLastAll() {
  let m = null;
  try { m = JSON.parse(localStorage.getItem(FILES_LAST_KEY)); } catch (e) {}
  return m && typeof m === "object" ? m : {};
}
function filesLastMap() {
  const m = filesLastAll()[unreadProfileKey()];
  return m && typeof m === "object" ? m : {};
}
function saveFilesLast(m) {
  const all = filesLastAll();
  all[unreadProfileKey()] = m;
  try { localStorage.setItem(FILES_LAST_KEY, JSON.stringify(all)); } catch (e) {}
}
function filesLastDir(name) {
  const key = sessionKey(name);
  return key ? (filesLastMap()[key] || "") : "";
}
function rememberFilesDir(name, path) {
  const key = sessionKey(name);
  if (!key || !path) return;
  const m = filesLastMap();
  if (m[key] === path) return;
  m[key] = path;
  saveFilesLast(m);
}
function forgetFilesDir(name) {
  const key = sessionKey(name);
  const m = filesLastMap();
  if (!key || !(key in m)) return;
  delete m[key];
  saveFilesLast(m);
}
// Every payload re-keys the names and drops the folders of sessions that are
// gone, however they went.
// A server before 0.9.193 sends no sid, and the creation time alone stands in.
// It is whole seconds, so two sessions made in the same second would read as
// one; a time the payload holds twice keys neither of them, and those sessions
// open at the terminal's cwd rather than at each other's folder.
function filesLastKey(s) {
  if (typeof s.sid === "number") return s.sid + "@" + (s.created || 0);
  return s.created ? "t" + s.created : "";
}
function keepFilesLast(sessions) {
  sessionKeys = new Map();
  const seen = new Map();
  for (const s of sessions) {
    const key = filesLastKey(s);
    if (key) seen.set(key, (seen.get(key) || 0) + 1);
  }
  for (const s of sessions) {
    const key = filesLastKey(s);
    if (key && seen.get(key) === 1) sessionKeys.set(s.name, key);
  }
  const keys = new Set(sessionKeys.values());
  const m = filesLastMap();
  const stale = Object.keys(m).filter((k) => !keys.has(k));
  if (!stale.length) return;
  for (const k of stale) delete m[k];
  saveFilesLast(m);
}
function dropProfileFilesLast(id) {
  const all = filesLastAll();
  if (!(id in all)) return;
  delete all[id];
  try { localStorage.setItem(FILES_LAST_KEY, JSON.stringify(all)); } catch (e) {}
}

// Watcher states as of the previous payload; null until one has arrived.
let lastStates = null;
// Diffs a fresh payload against the baseline: prunes marks for sessions that
// no longer exist, marks new arrivals into "waiting" — never the session on
// screen, whose state changes are seen as they happen — and returns the map
// for renderSessions to paint from.
function noteUnread(sessions) {
  const m = unreadMap();
  let changed = false;
  const names = new Set(sessions.map(s => s.name));
  for (const n of Object.keys(m)) {
    if (!names.has(n)) { delete m[n]; changed = true; }
  }
  // The other per-session thing this client holds: a stashed reader or editor
  // (fileViews, 09-image-viewer.js). Pruned against the same payload and for
  // the same reason — a session that is gone takes its marks and its file view
  // with it, however it went.
  keepFileViews(names);
  keepFilesLast(sessions);
  if (lastStates) {
    for (const s of sessions) {
      if (s.state === "waiting" && lastStates.get(s.name) !== "waiting"
          && s.name !== currentSession && !(s.name in m)) {
        m[s.name] = Date.now();
        changed = true;
      }
    }
  }
  lastStates = new Map(sessions.map(s => [s.name, s.state || ""]));
  if (changed) saveUnread(m);
  return m;
}

// Several things ask for the list at once — the wide layout's 15s poll runs
// against whatever a create, kill or rename asks for the moment it lands — and
// a poll fired before that change can resolve after it, painting the list back
// to how it was until the next tick. Only the newest request may reach the DOM.
let sessListGen = 0;

// quiet suppresses the failure toast: the wide layout's periodic refresh
// reloads a list nobody asked about, and a backend that has gone away already
// reports through the terminal's own banner rather than a toast per tick.
async function loadSessions(spin=false, quiet=false) {
  // Nothing to query yet — prompt instead of failing against the static host,
  // or, once the prompt has been closed, show the demo's list instead.
  if (needsSetup()) {
    if (setupDismissed) renderDemoSessions();
    else openSettings(true);
    return;
  }
  const gen = ++sessListGen;
  // Which computer this list was asked of. A switch retires the generation, and
  // an answer from the machine that was left may not paint over the one that
  // replaced it — nor send its 401 to a Settings sheet now about someone else.
  const pgen = profileGen;
  const btn = $("btn-reload");
  if (spin) btn.classList.add("spin");
  // Out here so the catch can see what the server answered, if anything.
  let r = null;
  try {
    r = await fetch(apiURL("api/sessions"), { cache: "no-store", headers: authHeaders() });
    if (pgen !== profileGen) return;
    if (r.status === 401) {
      // The server says why it refused; pass that through rather than guessing.
      let hint = "";
      try { hint = (await r.json()).hint || ""; } catch (e) {}
      if (pgen !== profileGen) return;
      rejectToken(hint);
      return;
    }
    if (!r.ok) throw new Error("HTTP " + r.status);
    const data = await r.json();
    if (gen !== sessListGen || pgen !== profileGen) return;
    renderSessions(data.sessions || []);
    noteRestorable(data.restorable);
    $("list-error").style.display = "none";
    sessionsEverLoaded = true;
    noteActiveVerdict(null);
    syncReportEntry();
    featuresFirstListHint();
    // The computer just answered, so a version ask that failed at launch can
    // be put to it again (36-server-version.js).
    askVersionIfUnknown();
    // The fetched list rides back to callers with a session to verify
    // (openSessionByName); everyone else ignores it.
    return data.sessions || [];
  } catch (e) {
    if (gen !== sessListGen || pgen !== profileGen) return;
    // A poll that fails mid-drag says so on the next one; the row in hand stays.
    if (sessDrag) return;
    $("list").innerHTML = "";
    if (needsSetup()) $("list").appendChild(demoCard());
    $("list-empty").style.display = "none";
    // Ask the health descriptor what is actually wrong, unless the device
    // itself is off the network and the answer is already known.
    const probe = netOffline() ? null : await probeServer();
    if (gen !== sessListGen || pgen !== profileGen) return;
    const v = classifyFailure(e, r, probe);
    renderListError(v);
    $("list-error").style.display = "block";
    if (!quiet) toast(v.title);
  } finally {
    btn.classList.remove("spin");
  }
}

// The failure card, in three parts: what happened, why, and the one command to
// type on the computer. The command is text to read; nothing here runs it.
function renderListError(v) {
  noteActiveVerdict(v.kind);
  const box = $("list-error");
  box.querySelector(".title").textContent = v.title;
  box.querySelector(".hint").textContent = v.hint || "";
  const cmd = box.querySelector(".command");
  cmd.textContent = v.command || "";
  cmd.hidden = !v.command;
  // The shortcut past retyping the command on a phone keyboard, offered only
  // where the server that would type it is the one still answering: these two
  // verdicts are the ones where the computer is up and PocketTUI is reachable,
  // and the path in front of it is what broke.
  const type = $("btn-list-type");
  const offer = !!v.command && hasCapStrict("type") &&
    (v.kind === "not_published" || v.kind === "server_error");
  type.hidden = !offer;
  type.onclick = offer ? () => stageCommand(v.command) : null;
}

// For the paths where the address itself has just changed or come back: probe
// before spending the pairing code, so a wrong address gets its own verdict
// instead of the generic couldn't-load card an authenticated call would earn.
// The periodic poll does it the other way round, and only probes once the
// authenticated call has already failed.
async function loadSessionsAfterProbe() {
  if (needsSetup()) { loadSessions(true); return; }
  const stop = (v) => {
    renderListError(v);
    $("list-empty").style.display = "none";
    $("list-error").style.display = "block";
    toast(v.title, 3500);
  };
  if (netOffline()) { stop(classifyFailure(null, null, null)); return; }
  const p = await probeServer();
  if (p.kind !== "ok" && p.kind !== "old_server") { stop(classifyFailure(null, null, p)); return; }
  loadSessions(true);
}

// Always last in the list while unpaired: an offline terminal to look around
// in before there is a real backend to reach. Once paired it has a machine of
// its own to show instead, so the demo row drops out — needsSetup() is the
// same paired/configured check the rest of the app uses, so this tracks a
// Forget exactly like every other paired-only surface does.
function demoCard() {
  return el("div", { class: "item demo", onclick: () => openDemo() },
    el("div", { class: "item-head" },
      el("div", { class: "title" }, "Try demo"),
    ),
    el("div", { class: "item-meta" }, el("span", {}, "offline · nothing here is real")),
  );
}

// The demo's sessions, the ones its `tmux ls` prints, for a device that is
// unpaired and has closed the first run to look around. Drawn in the real rows'
// markup so the list reads as it will with a computer behind it, minus the
// per-row controls, which would all be asking a computer; each opens the demo
// terminal (openDemo, 09-image-viewer.js). data-name is what lets the rail mark
// the one on screen.
const DEMO_SESSIONS = [
  { name: "iphone-webapp", command: "claude", where: "webapp", ago: 2 * 86400,
    state: "waiting", attached: true },
  { name: "laptop-api", command: "python", where: "api-service", ago: 30 * 3600,
    state: "active" },
  { name: "scratch", command: "", where: "~", ago: 12 * 3600, state: "" },
];
const DEMO_STATE_WORDS = { waiting: "Needs input", active: "Running", ready: "Done" };

function renderDemoSessions() {
  const list = $("list");
  list.innerHTML = "";
  $("list-empty").style.display = "none";
  $("list-error").style.display = "none";
  $("demo-banner").hidden = false;
  const now = Math.floor(Date.now() / 1000);
  for (const s of DEMO_SESSIONS) {
    const meta = el("div", { class: "item-meta" },
      el("span", { class: "cmd" }, s.command));
    if (s.command) meta.appendChild(el("span", { class: "sep" }, "·"));
    meta.appendChild(el("span", { class: "where" }, s.where));
    meta.appendChild(el("span", { class: "sep" }, "·"));
    meta.appendChild(el("span", {}, relTime(now - s.ago)));
    if (s.state) meta.appendChild(el("span", { class: "sep" }, "·"));
    meta.appendChild(el("span", { class: "state" + (s.state ? " " + s.state : "") },
                        DEMO_STATE_WORDS[s.state] || ""));
    list.appendChild(el("div", {
      class: "item" + (s.name === currentSession ? " selected" : ""),
      "data-name": s.name,
      onclick: () => openDemo(s.name),
    },
      el("div", { class: "item-head" },
        el("div", { class: "item-dot" + (s.attached ? " live" : "") }),
        el("div", { class: "title" }, s.name),
      ),
      meta,
    ));
  }
}

$("demo-banner").addEventListener("click", () => openSettings(true));

// Everything the list holds about the computer it was showing, dropped for the
// one it is about to show: the painted rows, the unread baseline (whose states
// belong to another machine's sessions and must never be diffed against this
// one's), and the error card a failed load may have left standing.
function sessionsResetForProfile() {
  $("list").innerHTML = "";
  $("demo-banner").hidden = true;
  $("list-empty").style.display = "none";
  $("list-error").style.display = "none";
  lastStates = null;
  sessionsEverLoaded = false;
  restoreReset();
}

// The one useful thing a row can say about what a session is holding. An agent
// keeps its conversation's summary in the pane title ("✳ Notification and
// running logic analysis"), which beats anything else this list could show; the
// glyph in front of it is the agent's own decoration and goes. A plain shell
// leaves either nothing or the `user@host: /path` it writes itself — neither
// says a word the row does not already — so those fall back to the folder the
// pane is in. (tmux's other default, the bare hostname, is dropped server-side,
// where the hostname is known.)
function paneLabel(s) {
  const title = (s.title || "").replace(/^[^\p{L}\p{N}/~]+/u, "").trim();
  if (title && !/^[\w.-]+@[\w.-]+:\s/.test(title)) return title;
  const cwd = (s.cwd || "").replace(/\/+$/, "");
  return cwd ? (cwd.slice(cwd.lastIndexOf("/") + 1) || "/") : "";
}

// The row being pressed or dragged into a new place (sessionReorder below), or
// null. While there is one the list is not rebuilt — every poll would wipe the
// row out from under the finger — and the newest payload waits here for the
// drop instead.
let sessDrag = null;
let sessDragPending = null;

function renderSessions(sessions) {
  if (sessDrag) { sessDragPending = sessions; return; }
  const list = $("list");
  const unread = noteUnread(sessions);
  list.innerHTML = "";
  $("demo-banner").hidden = true;
  $("list-empty").style.display = sessions.length ? "none" : "block";
  for (const s of sessions) {
    const meta = el("div", { class: "item-meta" });
    // The byline is three fixed slots, so the command's span is always there
    // to hold its own — empty on a session that is sitting at a shell.
    meta.appendChild(el("span", { class: "cmd" }, s.command || ""));
    if (s.command) meta.appendChild(el("span", { class: "sep" }, "·"));
    const where = paneLabel(s);
    if (where) {
      meta.appendChild(el("span", { class: "where" }, where));
      meta.appendChild(el("span", { class: "sep" }, "·"));
    }
    // A window count is only worth the width when there is more than one.
    if (s.windows > 1) {
      meta.appendChild(el("span", {}, s.windows + " windows"));
      meta.appendChild(el("span", { class: "sep" }, "·"));
    }
    meta.appendChild(el("span", {}, relTime(s.created)));
    // The pane watcher's verdict: amber says the session is waiting on its
    // human, green that it is producing output right now, and a quiet "done"
    // that an agent has finished its turn — news, but nothing to answer.
    // Idle earns nothing.
    if (s.state === "waiting") {
      meta.appendChild(el("span", { class: "sep" }, "·"));
      meta.appendChild(el("span", { class: "state waiting" }, "Needs input"));
    } else if (s.state === "active") {
      meta.appendChild(el("span", { class: "sep" }, "·"));
      meta.appendChild(el("span", { class: "state active" }, "Running"));
    } else if (s.state === "ready") {
      meta.appendChild(el("span", { class: "sep" }, "·"));
      meta.appendChild(el("span", { class: "state ready" }, "Done"));
    } else {
      // Idle says nothing, but the slot is still spoken for: without it the
      // pane label on this row would run past where every other row's stops.
      meta.appendChild(el("span", { class: "state" }));
    }

    // With an alias set it becomes the row's title and the real tmux name moves
    // to a quiet second line — the name their tooling uses is still visible.
    const title = el("div", { class: "title" }, s.alias || s.name);
    if (s.alias) title.appendChild(el("div", { class: "realname" }, s.name));

    const edit = el("button", {
      class: "icon-btn btn-alias", type: "button",
      "aria-label": "Rename or kill " + s.name,
      onclick: (e) => { e.stopPropagation(); openSessionSheet(s); },
    }, svgIcon("i-pencil"));

    // Per-session notification mode, cycled off → with sound → silent. The
    // tap is the user gesture the permission and push-subscription asks need,
    // so both live in the handler.
    const bell = el("button", {
      class: "icon-btn btn-bell", type: "button",
      onclick: (e) => { e.stopPropagation(); toggleNotify(s, e.currentTarget); },
    }, svgIcon("i-bell"));
    setBellState(bell, s.notify, s.name);

    // data-name lets the wide layout's rail mark the open session's row
    // without a rebuild (markSelectedSession below); .selected only renders
    // there — the phone never shows the list and a terminal together.
    const card = el("div", {
      class: "item" + (s.name === currentSession ? " selected" : "")
                    + (unread[s.name] ? " unread" : ""),
      "data-name": s.name,
      onclick: () => openTerminal(s.name),
    },
      el("div", { class: "item-head" },
        el("div", { class: "item-dot" + (s.attached ? " live" : "") }),
        title,
        bell,
        edit,
        trashBtn(s),
      ),
      meta,
    );
    list.appendChild(card);
  }
  if (needsSetup()) list.appendChild(demoCard());
}

// Repaints the rail's selected row in place — openTerminal and closeTerminal
// call it so a switch never waits on a list rebuild. The demo card carries no
// data-name, so it can never read as selected.
function markSelectedSession() {
  for (const row of $("list").children) {
    row.classList.toggle("selected",
      !!currentSession && row.dataset.name === currentSession);
  }
}

// ---- restore card -----------------------------------------------------------
// After a reboot, or anything else that takes the tmux server down, the server
// offers back the sessions that were open (app.py, "Session restore"), and the
// list shows them in a card above its rows: tick the ones to bring back, then
// Restore, or Dismiss them all. /api/sessions carries only the count; the
// offers themselves are asked for once per change of it, and the card stays as
// built between polls so a box the user unticked stays unticked.
let restorableSeen = 0;
// The count the card was built for; 0 while it is hidden.
let restoreShownFor = 0;
// name -> why its last restore failed, drawn under its row until it goes.
let restoreErrors = {};

function noteRestorable(n) {
  restorableSeen = Number.isInteger(n) && n > 0 ? n : 0;
  syncRestoreCard();
}

// Also called once the capability map arrives, which can be after the first
// list: the count is held until the server is known to have the routes.
function syncRestoreCard() {
  const n = needsSetup() || demoMode || !hasCapStrict("restore") ? 0 : restorableSeen;
  if (n === restoreShownFor) return;
  restoreShownFor = n;
  if (!n) { $("restore-card").hidden = true; return; }
  loadRestoreCard();
}

function restoreReset() {
  restorableSeen = 0;
  restoreShownFor = 0;
  restoreErrors = {};
  $("restore-card").hidden = true;
  $("restore-rows").innerHTML = "";
}

async function loadRestoreCard() {
  const pgen = profileGen;
  try {
    const r = await fetch(apiURL("api/restore"), { cache: "no-store", headers: authHeaders() });
    if (!r.ok) throw new Error("HTTP " + r.status);
    const data = await r.json();
    if (pgen !== profileGen) return;
    renderRestoreCard(data.sessions || []);
  } catch (e) {
    dbg("restore list failed:", e);
    // Asked again on the next poll rather than left hidden for good.
    if (pgen === profileGen) restoreShownFor = 0;
  }
}

// "Fri 6 Nov, 14:02" in the device's own locale and clock.
function restoreWhen(epoch) {
  return new Date(epoch * 1000).toLocaleString([], {
    weekday: "short", day: "numeric", month: "short",
    hour: "2-digit", minute: "2-digit",
  });
}

// Folder, last command, saved output, and a missing folder said outright:
// the session then starts in the home folder instead.
function restoreByline(s) {
  const parts = [];
  const cwd = (s.cwd || "").replace(/\/+$/, "");
  if (cwd) parts.push(["where", cwd.slice(cwd.lastIndexOf("/") + 1) || "/"]);
  // A program the restore resumes is named for what will happen to it.
  if (s.resumes) parts.push(["cmd", "resumes " + s.resumes]);
  // Any other program's command line is typed back, not run.
  else if (s.last_cmd) {
    parts.push(["cmd", "types " + (s.last_cmd.length > 40
      ? s.last_cmd.slice(0, 39) + "…" : s.last_cmd)]);
  } else if (s.command) parts.push(["cmd", s.command]);
  if (s.lines > 0) parts.push(["", s.lines + (s.lines === 1 ? " line" : " lines") + " of output"]);
  if (!s.cwd_exists) parts.push(["missing", "folder missing"]);
  return parts;
}

function renderRestoreCard(rows) {
  const card = $("restore-card");
  const box = $("restore-rows");
  box.innerHTML = "";
  if (!rows.length) { card.hidden = true; return; }
  const newest = Math.max(...rows.map((s) => s.lost || 0));
  $("restore-note").textContent = "The computer restarted on " + restoreWhen(newest) +
    ". These sessions were open.";
  for (const s of rows) {
    const meta = el("div", { class: "rs-meta" });
    // Each part carries the dot before it, so a wrapped byline never ends
    // a line on a dot.
    for (const [cls, text] of restoreByline(s)) {
      meta.appendChild(el("span", { class: "rs-part" },
        meta.childNodes.length ? el("span", { class: "sep" }, "·") : null,
        el("span", cls ? { class: cls } : {}, text)));
    }
    const name = el("div", { class: "rs-name" }, s.alias || s.name);
    if (s.alias) name.appendChild(el("div", { class: "realname" }, s.name));
    const tick = el("input", { type: "checkbox", "data-name": s.name });
    tick.checked = true;
    box.appendChild(el("label", { class: "rs-row" },
      tick,
      el("div", { class: "rs-text" }, name, meta,
        restoreErrors[s.name] ? el("div", { class: "rs-error" }, restoreErrors[s.name]) : null),
    ));
  }
  card.hidden = false;
}

async function restorePost(path, body) {
  const r = await fetch(apiURL(path), {
    method: "POST",
    headers: authHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify(body),
  });
  const data = await r.json().catch(() => null);
  if (!r.ok) throw new Error(data && data.error ? data.error : "HTTP " + r.status);
  return data;
}

async function restoreTicked() {
  const names = [...$("restore-rows").querySelectorAll("input[type=checkbox]")]
    .filter((b) => b.checked).map((b) => b.dataset.name);
  if (!names.length) { toast("Tick a session to restore"); return; }
  const btn = $("btn-restore");
  btn.disabled = true;
  try {
    const data = await restorePost("api/restore", { names });
    restoreErrors = {};
    for (const e of data.errors || []) restoreErrors[e.name] = e.error;
    if ((data.errors || []).length) toast("Some sessions could not be restored");
    // Rebuilt from the server's answer on the next list, errors included.
    restoreShownFor = -1;
    loadSessions();
  } catch (e) {
    toast("Couldn't restore: " + e.message);
  } finally {
    btn.disabled = false;
  }
}

async function dismissRestore() {
  try {
    await restorePost("api/restore/dismiss", { all: true });
    restoreErrors = {};
    restorableSeen = 0;
    syncRestoreCard();
    loadSessions();
  } catch (e) {
    toast("Couldn't dismiss: " + e.message);
  }
}

$("btn-restore").addEventListener("click", restoreTicked);
$("btn-restore-dismiss").addEventListener("click", dismissRestore);

// ---- drag to reorder --------------------------------------------------------
// Rows are dragged into the order the user wants, and the order is the
// server's (@ptui_order on each session, /api/session/order), so every device
// shows the same list. A finger has to hold still first — before the hold the
// list scrolls as it always has — where a mouse lifts the row as soon as it
// moves, having no scroll to confuse it with. The row's buttons never start a
// drag, and a drag never ends as a tap on the row.
(function sessionReorder() {
  const list = $("list");
  const LIFT_MS = 350;
  const TOUCH_SLOP = 8;
  const MOUSE_SLOP = 6;
  // How close to the list's visible edge the pointer has to be before the list
  // scrolls under it, and the fastest it scrolls, per frame.
  const EDGE = 56;
  const MAX_STEP = 14;
  const ROW = ".item[data-name]:not(.demo)";
  // The click a release produces belongs to the drop, not to the row. Cleared
  // by the next press, since not every browser sends a click after a hold.
  let swallowClick = false;

  const order = () => [...list.querySelectorAll(":scope > " + ROW)].map(r => r.dataset.name);
  function sibling(row, dir) {
    let n = dir > 0 ? row.nextElementSibling : row.previousElementSibling;
    while (n && !n.matches(ROW)) n = dir > 0 ? n.nextElementSibling : n.previousElementSibling;
    return n;
  }

  // The phone's list scrolls with the page, under a sticky topbar; the rail's
  // scrolls inside its own column.
  function scroller() {
    return isWideLayout() ? $("list-wrap") : (document.scrollingElement || document.documentElement);
  }
  function edges() {
    if (isWideLayout()) {
      const r = $("list-wrap").getBoundingClientRect();
      return [r.top, r.bottom];
    }
    const bar = $("screen-list").querySelector(".topbar");
    return [bar ? bar.getBoundingClientRect().bottom : 0, window.innerHeight];
  }

  list.addEventListener("pointerdown", (e) => {
    swallowClick = false;
    if (sessDrag || !e.isPrimary) return;
    if (e.pointerType === "mouse" && e.button !== 0) return;
    const row = e.target.closest(ROW);
    if (!row || e.target.closest("button")) return;
    if (needsSetup() || !hasCapStrict("session_order")) return;
    const touch = e.pointerType !== "mouse";
    sessDrag = { row, id: e.pointerId, touch, x: e.clientX, y: e.clientY,
                 lastY: e.clientY, lifted: false, before: order(),
                 grab: 0, timer: 0, raf: 0 };
    if (touch) {
      // Pressed, not yet lifted: the class takes the iOS callout and text
      // selection off the row before the system's own long press can claim it.
      row.classList.add("drag-press");
      sessDrag.timer = setTimeout(lift, LIFT_MS);
    }
  });

  function lift() {
    const d = sessDrag;
    d.timer = 0;
    d.lifted = true;
    try { d.row.setPointerCapture(d.id); } catch (e) {}
    // Where on the row it was grabbed, in the list's own coordinates, which a
    // scroll moves together with every row in it.
    d.grab = d.y - list.getBoundingClientRect().top - d.row.offsetTop;
    d.row.classList.remove("drag-press");
    d.row.classList.add("drag-lifted");
    document.body.classList.add("sess-dragging");
    const sel = window.getSelection();
    if (sel) sel.removeAllRanges();
    if (d.touch && navigator.vibrate) navigator.vibrate(10);
    follow();
    d.raf = requestAnimationFrame(autoScroll);
  }

  // The row trails the pointer by transform, and swaps places in the DOM with
  // a neighbour once its middle crosses the neighbour's. The neighbour is the
  // node that moves, never the dragged row: a captured element taken out of
  // the document loses its capture. The neighbour slides to its new place from
  // the old one on .item's own transform transition.
  function follow() {
    const d = sessDrag, row = d.row;
    const top = d.lastY - list.getBoundingClientRect().top - d.grab;
    const mid = top + row.offsetHeight / 2;
    for (;;) {
      const next = sibling(row, 1), prev = sibling(row, -1);
      if (next && mid > next.offsetTop + next.offsetHeight / 2) {
        shift(next, () => list.insertBefore(next, row));
      } else if (prev && mid < prev.offsetTop + prev.offsetHeight / 2) {
        shift(prev, () => row.after(prev));
      } else break;
    }
    row.style.transform = "translateY(" + (top - row.offsetTop) + "px) scale(1.02)";
  }
  function shift(other, move) {
    const was = other.offsetTop;
    move();
    other.style.transition = "none";
    other.style.transform = "translateY(" + (was - other.offsetTop) + "px)";
    void other.offsetWidth;
    other.style.transition = "";
    other.style.transform = "";
  }

  function autoScroll() {
    const d = sessDrag;
    if (!d || !d.lifted) return;
    const [top, bottom] = edges();
    let step = 0;
    if (d.lastY < top + EDGE) step = -Math.min(1, (top + EDGE - d.lastY) / EDGE);
    else if (d.lastY > bottom - EDGE) step = Math.min(1, (d.lastY - bottom + EDGE) / EDGE);
    if (step) {
      const sc = scroller(), was = sc.scrollTop;
      sc.scrollTop = was + (Math.round(step * MAX_STEP) || Math.sign(step));
      if (sc.scrollTop !== was) follow();
    }
    d.raf = requestAnimationFrame(autoScroll);
  }

  // Before the lift, a finger that moves is scrolling, and the press is let go
  // for the browser to have; a mouse that moves is dragging.
  window.addEventListener("pointermove", (e) => {
    const d = sessDrag;
    if (!d || e.pointerId !== d.id) return;
    d.lastY = e.clientY;
    if (d.lifted) { follow(); return; }
    const far = Math.hypot(e.clientX - d.x, e.clientY - d.y);
    if (d.touch ? far > TOUCH_SLOP : far > MOUSE_SLOP) {
      if (d.touch) release(); else lift();
    }
  });

  // A pointercancel on a lifted row drops it where it is, as a release would.
  function end(e) {
    const d = sessDrag;
    if (!d || e.pointerId !== d.id) return;
    if (d.lifted) drop(d); else release();
  }
  window.addEventListener("pointerup", end);
  window.addEventListener("pointercancel", end);
  // A press whose release never arrives — the window lost focus under it —
  // must not hold the list's repaints back for good.
  window.addEventListener("blur", () => {
    if (sessDrag) { if (sessDrag.lifted) drop(sessDrag); else release(); }
  });

  // Ends a press that never lifted, and paints whatever arrived during it.
  function release() {
    const d = sessDrag;
    clearTimeout(d.timer);
    d.row.classList.remove("drag-press");
    sessDrag = null;
    flushPending();
  }
  function flushPending() {
    const pending = sessDragPending;
    sessDragPending = null;
    if (pending) renderSessions(pending);
  }

  function drop(d) {
    cancelAnimationFrame(d.raf);
    sessDrag = null;
    swallowClick = true;
    document.body.classList.remove("sess-dragging");
    d.row.classList.remove("drag-lifted");
    d.row.style.transform = "";
    const after = order();
    if (after.join("\n") === d.before.join("\n")) { flushPending(); return; }
    // The rows are already where the user left them; the server's answer only
    // repaints them. A payload that came in during the drag is older than the
    // order it would paint over.
    sessDragPending = null;
    saveOrder(after);
  }

  async function saveOrder(names) {
    // Retires any poll already in flight: it was asked before the new order
    // existed, and would put the rows back where they were.
    const gen = ++sessListGen;
    const pgen = profileGen;
    try {
      const r = await fetch(apiURL("api/session/order"), {
        method: "POST",
        headers: authHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify({ sessions: names }),
      });
      if (!r.ok) throw new Error("HTTP " + r.status);
      const data = await r.json();
      if (gen !== sessListGen || pgen !== profileGen) return;
      renderSessions(data.sessions || []);
    } catch (e) {
      if (pgen !== profileGen) return;
      toast("Couldn't save the order");
      loadSessions(false, true);
    }
  }

  // Once a row is lifted the finger belongs to it, and the page must not
  // scroll under the drag. Non-passive so the preventDefault is honoured; a
  // no-op for every touch that is not holding a row.
  list.addEventListener("touchmove", (e) => {
    if (sessDrag && sessDrag.lifted) e.preventDefault();
  }, { passive: false });
  // Android's long press opens a context menu on the same hold that lifts.
  list.addEventListener("contextmenu", (e) => {
    if (sessDrag && sessDrag.touch) e.preventDefault();
  });
  list.addEventListener("click", (e) => {
    if (!swallowClick) return;
    swallowClick = false;
    e.stopPropagation();
    e.preventDefault();
  }, true);
})();

// The session sheet edits both names at once and carries the kill row. The
// alias is a display name held on the tmux session itself (it follows the
// session to every device); the tmux name is the real one the user's own
// tooling addresses — renaming changes it everywhere, and the alias survives.
let sheetSession = null;

function openSessionSheet(s) {
  sheetSession = s;
  $("session-title").textContent = s.name;
  $("session-alias").value = s.alias || "";
  $("session-name").value = s.name;
  showSheet(true, "sheet-session");
}

async function saveSessionSheet() {
  const s = sheetSession;
  if (!s) return;
  const alias = $("session-alias").value.trim();
  const name = $("session-name").value.trim();
  // Rename first: if the alias also changed it must be set against the name
  // the session is about to have, not the one it is leaving behind.
  let target = s.name;
  try {
    if (name && name !== s.name) {
      const r = await fetch(apiURL("api/session/rename"), {
        method: "POST",
        headers: authHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify({ session: s.name, name: name }),
      });
      const data = await r.json().catch(() => null);
      if (!r.ok) { toast(data && data.error ? data.error : "Couldn't rename the session"); return; }
      target = data.session;
      // The session is the same one, under a new name: its stashed file view
      // moves with it. Before the reload below, whose prune would otherwise
      // read the old name's disappearance as the session being gone and throw
      // an unsaved buffer away.
      renameFileView(s.name, target);
    }
    if (alias !== (s.alias || "")) {
      const r = await fetch(apiURL("api/alias"), {
        method: "POST",
        headers: authHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify({ session: target, alias: alias }),
      });
      const data = await r.json().catch(() => null);
      if (!r.ok) { toast(data && data.error ? data.error : "Couldn't set the name"); return; }
    }
    showSheet(false);
    loadSessions();
  } catch (e) {
    toast("Couldn't save");
  }
}

// The actual kill, shared by the sheet's own button and each row's trash
// button. Confirmation is each caller's own concern (both ask through
// confirmKill()) — by the time this runs the user has already said yes.
// Returns whether it succeeded, so a caller with its own UI to close (the
// sheet) only closes it once the kill actually lands.
async function killSession(name) {
  try {
    const r = await fetch(apiURL("api/session/kill"), {
      method: "POST",
      headers: authHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({ session: name }),
    });
    const data = await r.json().catch(() => null);
    if (!r.ok) { toast(data && data.error ? data.error : "Couldn't kill the session"); return false; }
    // The name is free again the moment the kill lands, so a stashed file view
    // for it is dropped here rather than left to the refresh below: the next
    // session created under this name must not open onto this one's buffer.
    dropFileView(name);
    forgetFilesDir(name);
    loadSessions();
    return true;
  } catch (e) {
    toast("Couldn't kill the session");
    return false;
  }
}

async function killSheetSession() {
  const s = sheetSession;
  if (!s) return;
  if (!(await confirmKill(s.name))) return;
  if (await killSession(s.name)) showSheet(false);
}

$("btn-session-cancel").addEventListener("click", () => showSheet(false));
$("btn-session-save").addEventListener("click", saveSessionSheet);
$("btn-session-kill").addEventListener("click", killSheetSession);

// "sess-0831-2143" — no "." or ":" so it clears the tmux separator rule below.
function defaultSessionName() {
  const d = new Date();
  const p = (n) => String(n).padStart(2, "0");
  return "sess-" + p(d.getMonth() + 1) + p(d.getDate()) + "-" +
         p(d.getHours()) + p(d.getMinutes());
}

function openNewSession() {
  $("new-name").value = "";
  // Every sheet starts in home with the remembered Start with; the folder of
  // the last one is a recent away, not a default to notice and undo.
  newDir = "";
  newAgent = cfg.newAgent;
  $("new-skip").checked = cfg.newSkip;
  showNewPick(false);
  // Show the name an empty field will produce, not a made-up example.
  syncNewStart();
  showSheet(true, "sheet-new");
  $("new-name").focus();
  if (newStartOn()) loadNewOpts();
  // Not known yet: the answer, when it lands, adds the rows and loads their
  // options (fetchServerVersion).
  else askVersionIfUnknown();
}

// ---- the sheet's Folder and Start with rows ---------------------------------
// The folder is picked from a second view of the same sheet, which lists the
// server's folders (/api/fs/list, folders only) under a breadcrumb, with the
// recent ones on top, or typed into that view's path field. Start with is a shell or one of the agents the server
// says it can run there. Both need a server with session_start; against any
// other the sheet is the name field alone, as it always was.
let newDir = "";            // the picked folder; "" is home
let newAgent = "";          // the wanted Start with; "" is a shell
let newOpts = null;         // /api/session/options, for the server at newOptsAt
let newOptsAt = "";
let newOptsSeq = 0;
let newPickPath = "";       // the folder the picker shows
let newPickDirs = null;     // its folders once listed
let newPickState = "loading";
let newPickSeq = 0;
let newPickCtrl = null;
let newPathBefore = "";     // the folder shown when the path field opened
let newPathFresh = false;   // nothing typed in it yet: the list is still that folder's
let newPathTimer = null;

function newStartOn() { return !demoApiOn() && hasCapStrict("session_start"); }

// The options answer only stands for the computer it came from.
function newOptsNow() { return newOpts && newOptsAt === apiURL("") ? newOpts : null; }

function newHome() {
  const o = newOptsNow();
  return (o && o.home) || "";
}

async function loadNewOpts() {
  const seq = ++newOptsSeq;
  const at = apiURL("");
  try {
    const r = await fetch(apiURL("api/session/options"),
                          { cache: "no-store", headers: authHeaders() });
    const data = r.ok ? await r.json().catch(() => null) : null;
    if (seq !== newOptsSeq || !data) return;
    newOpts = data;
    newOptsAt = at;
    syncNewStart();
    if (newPickOpen()) renderNewPick();
  } catch (e) {
    dbg("session options failed:", e);
  }
}

// The agents to offer, as [{id, label}]; none at all hides the row.
function newAgentsOffered() {
  const o = newOptsNow();
  return o && Array.isArray(o.agents)
    ? o.agents.filter((a) => a && a.available && a.id && a.label) : [];
}

// The Start with a Create now would use: the wanted one where it is on offer.
function newAgentChosen() {
  return newAgentsOffered().some((a) => a.id === newAgent) ? newAgent : "";
}

// Whether the chosen agent can be started with its permission prompts off. A
// server that lacks the field would ignore the tick, so there it is not shown.
function newSkipOffered() {
  return newAgentsOffered().some((a) => a.id === newAgent && a.skip === true);
}

// "~" for home and "~/..." under it, the way the explorer's crumbs say it.
function tildePath(p) {
  const home = newHome();
  if (!p || p === "~" || (home && p === home)) return "~";
  if (home && p.startsWith(home + "/")) return "~" + p.slice(home.length);
  return p;
}

// A path in one line that keeps its last folder whole: what gives way to a
// narrow row is the middle of the path, not the name the user picked.
function fillPathLabel(node, path) {
  const shown = tildePath(path);
  node.textContent = "";
  node.title = shown;
  const cut = shown.length > 1 ? shown.lastIndexOf("/", shown.length - 2) : -1;
  if (cut < 0) { node.appendChild(el("span", { class: "tail" }, shown)); return; }
  const head = shown.slice(0, cut + 1);
  node.appendChild(el("span", { class: head.length > 3 ? "head long" : "head" }, head));
  node.appendChild(el("span", { class: "tail" }, shown.slice(cut + 1)));
}

// A folder's name as a session name validate_session_name accepts: tmux's
// separators become dashes and anything unprintable goes. Short enough that
// createSessionNamed's -2..-5 still fits under the server's 60.
function folderSessionName(path) {
  const n = baseName(path)
    .replace(/[.:]/g, "-")
    .replace(/[\p{C}\p{Z}]/gu, (c) => (c === " " ? " " : ""))
    .replace(/-+/g, "-").replace(/^[-\s]+|[-\s]+$/g, "")
    .slice(0, 56).replace(/[-\s]+$/, "");
  return n || defaultSessionName();
}

function newDefaultName() {
  return newDir ? folderSessionName(newDir) : defaultSessionName();
}

function syncNewStart() {
  const on = newStartOn();
  $("new-start").hidden = !on;
  $("new-name").placeholder = on ? newDefaultName() : defaultSessionName();
  if (!on) return;
  fillPathLabel($("new-dir-path"), newDir || "~");
  const offered = newAgentsOffered();
  $("new-agent-wrap").hidden = offered.length === 0;
  const seg = $("new-agent");
  seg.textContent = "";
  const chosen = newAgentChosen();
  for (const a of [{ id: "", label: "Shell" }, ...offered]) {
    const b = el("button", { type: "button", role: "radio",
                             "aria-checked": String(a.id === chosen) }, a.label);
    b.addEventListener("click", () => { newAgent = a.id; syncNewStart(); });
    seg.appendChild(b);
  }
  $("new-skip-row").hidden = !newSkipOffered();
}

function newPickOpen() { return !$("new-pick").hidden; }

function showNewPick(on) {
  if (!on) {
    newPickSeq++;
    if (newPickCtrl) newPickCtrl.abort();
    newPickCtrl = null;
  }
  clearTimeout(newPathTimer);
  newPathTimer = null;
  $("new-pick").classList.remove("editing");
  $("new-form").hidden = on;
  $("new-pick").hidden = !on;
  $("sheet-new").classList.toggle("picking", on);
}

function openNewPick() {
  if (document.activeElement) document.activeElement.blur();
  showNewPick(true);
  loadNewPick(newDir || newHome() || "~");
  // Not on a phone: the keyboard would come up over the list being browsed.
  if (!touchOnly()) $("new-pick-filter").focus();
}

// Escape and Back: to the form, never out of the whole flow.
function closeNewPick() {
  showNewPick(false);
  syncNewStart();
  if (!touchOnly()) $("btn-new-dir").focus();
}

function pickNewDir(path) {
  const home = newHome();
  newDir = !path || path === "~" || (home && path === home) ? "" : path;
  closeNewPick();
}

// The newest load wins, as in the explorer's loadDir: a folder on a slow mount
// can take a minute to list, and the one tapped after it must not be painted
// over by it.
// `strict` is a typed path: it is gone to only if it lists, a failure leaves
// the list as it was, and the caller paints. Returns {ok, error}, or null when
// a newer load took over.
async function loadNewPick(path, strict) {
  if (newPickCtrl) newPickCtrl.abort();
  const seq = ++newPickSeq;
  const ctrl = newPickCtrl = new AbortController();
  if (!strict) {
    newPickPath = path;
    newPickDirs = null;
    newPickState = "loading";
    $("new-pick-filter").value = "";
    renderNewPick();
  }
  let error = "";
  try {
    const r = await fetch(apiURL("api/fs/list?path=" + encodeURIComponent(path)),
                          { cache: "no-store", headers: authHeaders(), signal: ctrl.signal });
    if (r.status === 401) { rejectToken(); throw new Error("unauthorized"); }
    const data = await r.json().catch(() => null);
    if (seq !== newPickSeq) return null;
    if (!r.ok || !data) throw new Error((data && data.error) || "HTTP " + r.status);
    newPickPath = data.path;
    newPickDirs = (data.entries || []).filter((e) => e.type === "dir");
    newPickState = "ok";
  } catch (e) {
    if (seq !== newPickSeq) return null;
    dbg("folder picker list failed:", e);
    error = e.message || "failed";
    if (!strict) newPickState = "error";
  } finally {
    if (seq === newPickSeq) newPickCtrl = null;
  }
  if (!strict) renderNewPick();
  return { ok: !error, error: error };
}

function renderNewPickCrumbs() {
  const wrap = $("new-pick-crumbs");
  wrap.textContent = "";
  const home = newHome();
  const path = newPickPath === "~" ? home || "~" : newPickPath;
  let parts, prefix;
  const underHome = path === "~" || (home && (path === home || path.startsWith(home + "/")));
  if (underHome) {
    parts = path === "~" ? [] : path.slice(home.length).split("/").filter(Boolean);
    prefix = path === "~" ? "~" : home;
  } else {
    parts = path.split("/").filter(Boolean);
    prefix = "";
  }
  const crumb = (label, target, current) => {
    const b = el("button", { type: "button", class: "crumb" + (current ? " current" : "") }, label);
    if (current) b.setAttribute("aria-current", "location");
    else b.addEventListener("click", () => loadNewPick(target));
    return b;
  };
  const root = crumb(underHome ? svgIcon("i-m-home") : "/", prefix || "/", parts.length === 0);
  if (underHome) root.setAttribute("aria-label", "Home");
  wrap.appendChild(root);
  parts.forEach((seg, i) => {
    prefix += "/" + seg;
    wrap.appendChild(el("span", { class: "crumb-sep" }, svgIcon("i-m-chev-right")));
    wrap.appendChild(crumb(seg, prefix, i === parts.length - 1));
  });
  wrap.scrollLeft = wrap.scrollWidth;
}

function newPickRow(label, onClick, icon) {
  const name = el("span", { class: "new-pick-name" });
  if (typeof label === "string") name.textContent = label;
  else name.appendChild(label);
  const row = el("button", { type: "button", class: "new-pick-row" },
    el("span", { class: "file-ic dir" }, svgIcon("i-folder")), name,
    icon ? el("span", { class: "new-dir-chev" }, svgIcon(icon)) : null);
  row.addEventListener("click", onClick);
  return row;
}

function newPickMatches() {
  if (newPathEditing()) return newPathFresh ? newPickDirs || [] : newPathMatches(newPathSplit()[1]);
  const f = $("new-pick-filter").value.trim().toLowerCase();
  const dirs = newPickDirs || [];
  return f ? dirs.filter((d) => d.name.toLowerCase().includes(f)) : dirs;
}

function renderNewPick() {
  renderNewPickCrumbs();
  const list = $("new-pick-list");
  list.textContent = "";
  const editing = newPathEditing();
  const filtering = editing ? !newPathFresh && !!newPathSplit()[1]
    : !!$("new-pick-filter").value.trim();
  const o = newOptsNow();
  const recent = !filtering && !editing && o && Array.isArray(o.recent)
    ? o.recent.filter(Boolean) : [];
  const cap = (text) => el("div", { class: "new-pick-cap" }, text);
  const note = (text) => el("div", { class: "new-pick-note" }, text);
  if (recent.length) {
    list.appendChild(cap("Recent"));
    for (const p of recent) {
      const label = el("span", { class: "new-dir-path" });
      fillPathLabel(label, p);
      list.appendChild(newPickRow(label, () => pickNewDir(p)));
    }
    list.appendChild(cap("Folders"));
  }
  if (newPickState === "loading") { list.appendChild(note("Loading\u2026")); }
  else if (newPickState === "error") {
    list.appendChild(note(editing ? "No such folder" : "Couldn\u2019t read this folder"));
  } else {
    const dirs = newPickMatches();
    if (!dirs.length) list.appendChild(note(filtering ? "No folders match" : "No folders here"));
    for (const d of dirs) {
      list.appendChild(newPickRow(d.name, editing ? () => newPathTake(d.name)
                                  : () => loadNewPick(joinPath(newPickPath, d.name)),
                                  "i-m-chev-right"));
    }
  }
  // A typed path is checked when it is used, whatever the list shows.
  $("btn-new-pick-use").disabled = !editing && newPickState === "error";
}

// ---- the picker's path field ------------------------------------------------
// The edit key (or Ctrl+L, "/" or "~" from a keyboard) swaps the breadcrumb for
// a field holding the shown folder's path, like a desktop file dialog's
// location field. While it is open it drives the list: the folders of what is
// typed up to its last "/", narrowed to the name after it. Enter, or Use this
// folder, goes to the typed path only if the server lists it as a folder.
function newPathEditing() { return $("new-pick").classList.contains("editing"); }

// The line under the field: what the keys do, or why the typed path was refused.
function newPathNote(error) {
  const line = $("new-pick-hint");
  line.textContent = error || (touchOnly() ? "Type or paste a path"
    : "Enter goes there \u00b7 Tab completes \u00b7 Esc cancels");
  line.classList.toggle("err", !!error);
}

function openNewPathEdit() {
  if (!newPickOpen() || newPathEditing()) return;
  newPathBefore = newPickPath;
  newPathFresh = true;
  $("new-pick").classList.add("editing");
  $("new-pick-filter").value = "";
  newPathNote("");
  const input = $("new-pick-path");
  input.value = tildePath(newPickPath);
  input.focus();
  input.setSelectionRange(input.value.length, input.value.length);
  renderNewPick();
}

// `restore` is Escape: back to the folder the field opened on.
function closeNewPathEdit(restore) {
  if (!newPathEditing()) return;
  clearTimeout(newPathTimer);
  newPathTimer = null;
  $("new-pick").classList.remove("editing");
  if (restore) {
    newPickSeq++;
    if (newPickCtrl) newPickCtrl.abort();
    newPickCtrl = null;
  }
  if (restore && (newPickPath !== newPathBefore || newPickState === "loading")) {
    loadNewPick(newPathBefore);
  } else renderNewPick();
  if (touchOnly()) $("new-pick-path").blur();
  else $("new-pick-filter").focus();
}

// A typed path as the folder it names. "~" is home and a path with neither a
// leading "/" nor "~" is under the folder the field opened on; "." and ".." are
// walked here, since the listing route takes a path as it is given.
function newPathResolve(text) {
  let t = text.trim();
  if (t === "~" || t.startsWith("~/")) t = (newHome() || "~") + t.slice(1);
  else if (!t.startsWith("/")) t = newPathBefore + "/" + t;
  // Home not known yet: the "~" stays for the server to expand.
  const tilde = t.startsWith("~");
  const parts = [];
  for (const seg of t.split("/")) {
    if (!seg || seg === ".") continue;
    if (seg !== "..") parts.push(seg);
    else if (parts.length > (tilde ? 1 : 0)) parts.pop();
  }
  return (tilde ? "" : "/") + parts.join("/");
}

// The field as [folder to list, name being typed]: "~/pro" is [home, "pro"].
function newPathSplit() {
  const v = $("new-pick-path").value.trim();
  if (v === "~") return [newPathResolve("~"), ""];
  const i = v.lastIndexOf("/");
  return [newPathResolve(v.slice(0, i + 1)), v.slice(i + 1)];
}

// Names that start with what is typed, or failing any, that contain it.
function newPathMatches(partial) {
  const dirs = newPickDirs || [];
  const p = partial.toLowerCase();
  if (!p) return dirs;
  const starts = dirs.filter((d) => d.name.toLowerCase().startsWith(p));
  return starts.length ? starts : dirs.filter((d) => d.name.toLowerCase().includes(p));
}

// Narrowing within the listed folder is immediate; a new folder to list waits
// for a pause in the typing.
function newPathSync(now) {
  clearTimeout(newPathTimer);
  newPathTimer = null;
  const dir = newPathSplit()[0];
  renderNewPick();
  if (dir === newPickPath) return null;
  if (now) return loadNewPick(dir);
  newPathTimer = setTimeout(() => { newPathTimer = null; loadNewPick(dir); }, 150);
  return null;
}

function newPathSet(value) {
  const input = $("new-pick-path");
  newPathFresh = false;
  newPathNote("");
  input.value = value;
  input.focus();
  input.setSelectionRange(value.length, value.length);
}

// A tapped row goes into the field, ready for the next name.
function newPathTake(name) {
  newPathSet(tildePath(joinPath(newPickPath, name)) + "/");
  newPathSync(true);
}

// Tab: the one folder the typed name starts, or as much as all of them share.
async function newPathComplete() {
  newPathFresh = false;
  const input = $("new-pick-path");
  const typed = input.value;
  const [dir, partial] = newPathSplit();
  if (dir !== newPickPath || newPickState === "loading") {
    clearTimeout(newPathTimer);
    newPathTimer = null;
    await loadNewPick(dir);
  }
  if (input.value !== typed || !newPathEditing() || newPickState !== "ok") return;
  const p = partial.toLowerCase();
  const names = (newPickDirs || []).map((d) => d.name)
    .filter((n) => n.toLowerCase().startsWith(p));
  if (!names.length) { renderNewPick(); return; }
  let done = names[0] + "/";
  if (names.length > 1) {
    let n = names[0].length;
    for (const s of names) {
      while (n && s.slice(0, n).toLowerCase() !== names[0].slice(0, n).toLowerCase()) n--;
    }
    done = names[0].slice(0, n);
  }
  if (done.length <= partial.length) { renderNewPick(); return; }
  const v = typed.trim();
  newPathSet((v === "~" ? "~/" : v.slice(0, v.lastIndexOf("/") + 1)) + done);
  newPathSync(true);
}

// Enter, and Use this folder with the field open (`use`).
async function newPathGo(use) {
  clearTimeout(newPathTimer);
  newPathTimer = null;
  const res = await loadNewPick(newPathResolve($("new-pick-path").value), true);
  if (!res || !newPathEditing()) return;
  if (res.ok) {
    if (use) pickNewDir(newPickPath);
    else closeNewPathEdit(false);
    return;
  }
  newPathNote(res.error === "not_readable" ? "Couldn\u2019t read this folder" : "No such folder");
  // The typed path's load replaced any listing still on its way.
  if (newPickState === "loading") loadNewPick(newPickPath);
}

$("btn-new-dir").addEventListener("click", openNewPick);
$("btn-new-pick-back").addEventListener("click", closeNewPick);
$("btn-new-pick-use").addEventListener("click", () => {
  if (newPathEditing()) newPathGo(true);
  else pickNewDir(newPickPath);
});
$("btn-new-pick-edit").addEventListener("click", openNewPathEdit);
$("new-pick-path").addEventListener("input", () => {
  newPathFresh = false;
  newPathNote("");
  newPathSync(false);
});
$("new-pick-path").addEventListener("keydown", (e) => {
  if (e.isComposing) return;
  if (e.key === "Enter") { e.preventDefault(); newPathGo(false); }
  else if (e.key === "Tab" && !e.shiftKey && !e.ctrlKey && !e.altKey && !e.metaKey) {
    e.preventDefault();
    newPathComplete();
  }
});
// A row tapped while typing must not take the focus, or the phone's keyboard
// drops between two names of the same path.
$("new-pick-list").addEventListener("mousedown", (e) => {
  if (newPathEditing() && e.target.closest(".new-pick-row")) e.preventDefault();
});
// From a keyboard, as in a file dialog: Ctrl+L anywhere in the picker, "/" and
// "~" where they would not be typed into something (an empty Filter box counts
// as nothing, since the picker focuses it on opening).
document.addEventListener("keydown", (e) => {
  if (!$("sheet-new").classList.contains("show") || !newPickOpen() || newPathEditing()) return;
  if (e.isComposing || e.altKey) return;
  const a = document.activeElement;
  const typing = !!a && (a.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName));
  const inFilter = !!a && a.id === "new-pick-filter";
  const chord = (e.ctrlKey || e.metaKey) && !e.shiftKey && e.key.toLowerCase() === "l"
    && (!typing || inFilter);
  const glyph = !e.ctrlKey && !e.metaKey && (e.key === "/" || e.key === "~")
    && (!typing || (inFilter && !a.value));
  if (!chord && !glyph) return;
  e.preventDefault();
  openNewPathEdit();
});
$("new-pick-filter").addEventListener("input", renderNewPick);
// Enter goes into the first folder the filter leaves, the way a shell's
// completion takes the only candidate.
$("new-pick-filter").addEventListener("keydown", (e) => {
  if (e.key !== "Enter" || e.isComposing || newPickState !== "ok") return;
  const first = newPickMatches()[0];
  if (!first) return;
  e.preventDefault();
  loadNewPick(joinPath(newPickPath, first.name));
});

// The create call on its own, without the form around it: the new-session sheet
// reads a name from its field, and a staged command has no field to read, but
// both need a session that exists first. Returns what the server answered, so
// the caller can name its own failure. `exact` means the name came from the
// user and is not the shell's to suffix.
// `start` is the sheet's {dir, agent, skip}; without it the session is a shell
// in home, which is all every other caller asks for.
async function createSessionNamed(base, exact, start) {
  let data = null, r = null;
  // Two auto-named sessions in the same minute collide; suffix past it rather
  // than blaming the user for a name they never chose.
  for (let attempt = 1; attempt <= 5; attempt++) {
    const name = attempt === 1 ? base : base + "-" + attempt;
    r = await fetch(apiURL("api/session"), {
      method: "POST",
      headers: authHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify(Object.assign({ name: name, dir: (start && start.dir) || "" },
                                         start && start.agent ? { agent: start.agent } : {},
                                         start && start.skip ? { skip: true } : {})),
    });
    data = await r.json().catch(() => null);
    const dup = data && data.error && data.error.includes("already exists");
    if (r.ok || exact || !dup) break;
  }
  return { session: r && r.ok && data ? data.session : "",
           error: data && data.error ? data.error : "" };
}

// Held while a create is in flight, so the second of two presses in the same
// breath is dropped rather than answered with a second session — the sheet's
// Create button can be double-tapped and the Ctrl+Shift+L chord pressed twice
// just as fast, and the suffixing above means neither collides loudly enough
// for the user to notice what happened.
let creatingSession = false;

// Making a session and landing in it, with no form around it: the sheet reads
// a name from its field and the chord has none to read, but both end the same
// way — the session on screen and the rail already showing it. `exact` means
// the name came from the user and is not the shell's to suffix.
async function createAndOpenSession(base, exact, start) {
  if (creatingSession) return;
  usageCount("newsess");
  creatingSession = true;
  try {
    const made = await createSessionNamed(base, exact, start);
    if (!made.session) { toast(made.error || "Couldn't create the session"); return; }
    // Harmless with nothing open — every sheet is already not showing — and
    // the one path that does have a sheet up needs it gone.
    showSheet(false);
    $("new-name").value = "";
    openTerminal(made.session);
    // The new session has to show up in the wide layout's rail now, not on the
    // next 15s poll — quiet like that poll, since the user is looking at the
    // terminal and a refresh hiccup shouldn't toast over it.
    loadSessions(false, true);
  } catch (e) {
    toast("Couldn't create the session");
  } finally {
    creatingSession = false;
  }
}

async function createSession() {
  const typed = $("new-name").value.trim();
  // tmux reads these as window/pane separators, so a name carrying one never
  // addresses the session it looks like. The server rejects them too.
  for (const c of [".", ":"]) {
    if (typed.includes(c)) { toast("Names can't contain " + c); return; }
  }
  if (!newStartOn()) {
    await createAndOpenSession(typed || defaultSessionName(), !!typed);
    return;
  }
  const agent = newAgentChosen();
  // Remembered only from a row the user could see: a sheet sent before the
  // server said what it offers has not chosen anything.
  if (!$("new-agent-wrap").hidden) cfg.newAgent = agent;
  const skip = newSkipOffered() && $("new-skip").checked;
  if (newSkipOffered()) cfg.newSkip = skip;
  await createAndOpenSession(typed || newDefaultName(), !!typed,
                             { dir: newDir, agent: agent, skip: skip });
}

$("btn-new").addEventListener("click", openNewSession);
$("btn-new-cancel").addEventListener("click", () => showSheet(false));
$("btn-new-create").addEventListener("click", createSession);

$("btn-reload").addEventListener("click", () => loadSessions(true));

// Pull-down to refresh — only when already scrolled to the top of the list.
(function() {
  let startY = null;
  const scr = $("screen-list");
  const wrap = $("list-wrap");
  scr.addEventListener("touchstart", (e) => {
    // In the wide layout the list scrolls inside the rail rather than the page
    // — the rail itself is a fixed column with the shortcuts card pinned under
    // the scrolling part, so it has no scrollTop of its own.
    const top = isWideLayout() ? wrap.scrollTop : window.scrollY;
    startY = top <= 0 ? e.touches[0].clientY : null;
  }, { passive: true });
  // A row lifted and dragged down from the top is not a pull.
  scr.addEventListener("touchmove", () => {
    if (sessDrag && sessDrag.lifted) startY = null;
  }, { passive: true });
  scr.addEventListener("touchend", (e) => {
    if (startY !== null && e.changedTouches[0].clientY - startY > 70) loadSessions(true);
    startY = null;
  }, { passive: true });
})();

