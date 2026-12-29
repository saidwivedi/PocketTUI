#!/usr/bin/env node
// Regenerate the landing page's app screenshots.
//
//   node landing_shots.mjs [--out DIR] [--only name,name] [--media DIR]
//
// The shots are the built shell (mobile_build/index.html) driven by headless
// Chrome as a PAIRED client: real UI, real xterm, real key bar — only the
// machine behind it is invented, a stub backend in this file whose attach
// socket prints a canned transcript instead of tmux. Run
// `python3 build_mobile.py` first; this script does not build, because building
// also rewrites the tracked mobile_app.html at the repo root.
//
// Every shot is taken twice, dark and light, at identical pixel sizes, because
// the landing page swaps `src` by theme and its width/height attributes are
// hard-coded (assets/landing.html). Do not change the sizes below without
// changing those attributes too.
//
// Two shots need files that are not in the repo, and are taken only when --media
// names the folder holding them:
//   viewer / viewer-video — the pictures the media viewer has open:
//   interactvlm_result.png (the InteractVLM teaser figure, on white) and
//   interactvlm_result.mp4 (seconds 11.94 to 17.94 of the project's joint
//   reconstruction video).
// And keybar copies the phone's keyboard, which the app does not draw, out of the
// picture it replaces in assets/landing_assets/. The copy carries it over
// unchanged, so the output serves as the source of the next run.
//
// A run of the full set ends with make_readme_images.py, which rounds and shades
// some of the shots for the README.

import http from "node:http";
import fs from "node:fs";
import fsp from "node:fs/promises";
import path from "node:path";
import os from "node:os";
import { execFileSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import puppeteer from "puppeteer-core";
import { WebSocketServer } from "ws";
import { agentScreen, drawPictures, picture, sentFrame, sentWhere } from "./demo_media.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const BUILD_DIR = path.join(HERE, "mobile_build");
const SRC_DIR = path.join(HERE, "src", "mobile");
const DEFAULT_OUT = path.join(HERE, "assets", "landing_assets");

// The pairing code shape the app validates (isValidToken): 10 chars of A-Z2-7.
const FAKE_TOKEN = "ABCDE23456";

// The two results the viewer shots open: what the terminal prints, and (by file
// name) what --media holds.
const FIGURE = "~/results/interactvlm_result.png";
const CLIP = "~/results/interactvlm_result.mp4";

// ---------------------------------------------------------------- shot specs
//
// `width`/`height` are CSS pixels; every shot is captured at deviceScaleFactor
// 2, so the file is twice that. `phone` picks the touch emulation that decides
// which of the two key-bar layouts the stylesheet uses: a docked bar on a
// phone, the floating key pill beside a pointer (see KEY PILL in styles.css).
//
// `open` names the session a shot opens from the list, `screen` what that
// session's terminal shows (see the transcripts below).
//
// `tmux ls` is deliberately in no transcript: it would have to repeat the rail
// standing beside it in the same picture. `git log` is typed bare rather than
// as `git log --oneline -4`, because what it prints is full commit blocks — a
// flag the output visibly does not obey is worse in a screenshot than no flag.
const SHOTS = {
  "hero-desktop": {
    width: 1160, height: 620, phone: false,
    open: "webapp", screen: () => [...GIT_LOG, ...GIT_STATUS, ...GIT_BRANCH, PROMPT],
  },
  "hero-phone": {
    width: 390, height: 844, phone: true,
    open: "webapp", screen: () => [...GIT_LOG, ...GIT_STATUS, PROMPT],
  },
  "sessions": {
    width: 390, height: 844, phone: true,
  },
  // The keys above the phone's keyboard, with the arrow row open. No software
  // keyboard exists in headless Chrome, but nothing of the app is drawn on one
  // either: the viewport ends where it starts, as the visible part of a phone's
  // screen does, and the keyboard itself is copied in below.
  "keybar": {
    width: 390, height: 607, phone: true, font: 13, cols: 47, arrows: true,
    out: [780, 1688], strips: [[0, 1214, 780, 1688]],
    open: "webapp", screen: () => [...GIT_LOG, ...GIT_STATUS, ...GIT_BRANCH, PROMPT],
  },
  "voice": {
    width: 390, height: 844, phone: true, voice: true,
    open: "webapp", screen: () => [...GIT_LOG, ...GIT_STATUS, PROMPT],
  },
  // hero-desktop with the microphone running: same pane, same rail, same
  // commands, so the pair reads as one machine doing two things.
  "voice-desktop": {
    width: 1160, height: 620, phone: false, voice: true,
    open: "webapp", screen: () => [...GIT_LOG, ...GIT_STATUS, ...GIT_BRANCH, PROMPT],
  },
  // The file screens are reached the way a user reaches them: the folder key of
  // an open session, then the rows named in `files`.
  "explorer": {
    width: 390, height: 844, phone: true,
    open: "webapp", files: [],
  },
  "editor-desktop": {
    width: 1160, height: 620, phone: false,
    open: "webapp", screen: () => [...GIT_LOG, ...GIT_STATUS, ...GIT_BRANCH, PROMPT],
    files: ["src", "router.js"],
  },
  "editor": {
    width: 390, height: 844, phone: true,
    open: "webapp", files: ["src", "router.js"],
  },
  // The docked explorer switched to its Workspace mode: tree, tabs, and the
  // terminal in the panel below. `tree` names the rows clicked there.
  "workspace": {
    width: 1160, height: 620, phone: false, font: 13,
    open: "webapp", screen: () => [...GIT_STATUS, ...GIT_BRANCH, PROMPT],
    files: [], tree: ["src", "utils.js", "router.js"],
  },
  // The two paths the terminal prints, each tapped where it is printed.
  "viewer": {
    width: 390, height: 844, phone: true, font: 13, cols: 47, media: true,
    open: "webapp", screen: viewerScreen, tapPath: FIGURE,
  },
  "viewer-video": {
    width: 390, height: 844, phone: true, font: 13, cols: 47, media: true,
    open: "webapp", screen: viewerScreen, tapPath: CLIP, pausedAt: 2.2,
  },
  // A Claude Code session with the files it sent in the strip above the message
  // box, and the one named by `tapSent` opened from there.
  "sent": {
    width: 390, height: 844, phone: true, font: 13, sent: true,
    open: "webapp", screen: agentScreen,
  },
  "sent-open": {
    width: 390, height: 844, phone: true, font: 13, sent: true,
    open: "webapp", screen: agentScreen, tapSent: "lookup-time.png",
  },
};

const SCALE = 2;

// The terminal font, per shot class. Both are above the app's own default of
// 13, which is a size for reading a terminal at arm's length rather than for a
// landing page thumbnail. The numbers are chosen by the column count they land
// on, which is what actually decides whether a line of git output wraps. At 16
// the 390px phone is 39 columns — the density of the previous phone shots, where
// "api: 1 windows (created Mon Aug 31 12:" sat on one line — and the desktop's
// 833px pane is 86. Two constants for one number because the two panes are
// unrelated: changing the phone's density must not silently reflow the desktop.
const PHONE_FONT = 16;
const DESKTOP_FONT = 16;

// The rows the rail shows. Invented, and generic on purpose — these are the
// names a stranger sees on the landing page.
function fakeSessions() {
  const now = Math.floor(Date.now() / 1000);
  return [
    { name: "webapp", command: "bash", cwd: DEMO_HOME + "/projects/webapp", windows: 3,
      created: now - 4 * 60, attached: true, state: "", notify: "off" },
    { name: "api", command: "python3", cwd: DEMO_HOME + "/projects/api-service", windows: 1,
      created: now - 7 * 60, attached: false, state: "", notify: "off" },
    { name: "train", alias: "model run", command: "nvtop", cwd: DEMO_HOME + "/projects/train",
      windows: 2, created: now - 22 * 60, attached: false, state: "active", notify: "off" },
    { name: "notes", command: "nvim", cwd: DEMO_HOME + "/notes", windows: 1,
      created: now - 22 * 60, attached: false, state: "", notify: "off" },
  ];
}

// What app.py advertises, with everything optional installed. The shell hides a
// control its server cannot serve, so a name missing here is a button missing
// from the pictures — which is why the names are read out of the server rather
// than copied.
function serverCapabilities() {
  const src = fs.readFileSync(path.join(HERE, "app.py"), "utf8");
  const start = src.indexOf("def server_capabilities()");
  const body = src.slice(start, src.indexOf("\n    }\n", start));
  const names = [...body.matchAll(/^ {8}"(\w+)":/gm)].map((m) => m[1]);
  if (start < 0 || !names.length) throw new Error("could not find server_capabilities() in app.py");
  return Object.fromEntries(names.map((n) => [n, true]));
}

// --------------------------------------------------------- the transcripts
//
// The text of the terminal, line by line, as the attach socket sends it. The
// git ones are the demo shell's own output (js/demo/14-commands.js).
const sgr = (code, text) => `\x1b[${code}m${text}\x1b[0m`;
const rgb = (hex) => "38;2;" + [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16)).join(";");

const PROMPT = `${sgr("32;1", "demo@workstation")}:${sgr("34;1", "~/projects/webapp")}$ `;

const GIT_LOG = [
  PROMPT + "git log",
  ...[["4f2a1c8", "cache resolved routes for repeat lookups", "2 hours ago"],
    ["9b7e330", "add tests for the router fallback", "yesterday"],
    ["c14d095", "drop the unused query parser", "2 days ago"],
    ["81ff6a2", "bump vite to 5.1", "4 days ago"],
  ].flatMap(([sha, msg, when]) => [
    sgr("33", "commit " + sha),
    "Author: demo <demo@example.com>",
    "Date:   " + when,
    "",
    "    " + msg,
    "",
  ]),
];
const GIT_STATUS = [
  PROMPT + "git status",
  "On branch " + sgr("32", "feature/router-cache"),
  "Your branch is up to date with 'origin/feature/router-cache'.",
  "",
  "Changes not staged for commit:",
  '  (use "git add <file>..." to update what will be committed)',
  "        " + sgr("31", "modified:   src/router.js"),
  "        " + sgr("31", "modified:   src/utils.js"),
  "",
  "Untracked files:",
  "        " + sgr("31", "docs/caching.md"),
  "",
  'no changes added to commit (use "git add" and/or "git commit -a")',
];
const GIT_BRANCH = [
  PROMPT + "git branch",
  "  develop",
  "* " + sgr("32", "feature/router-cache"),
  "  main",
];

// tmux's own status row, on the last row of the screen whatever is above it.
const statusRow = (rows, text) => `\x1b[${rows};1H` + sgr("30;42", text);

function viewerScreen(rows) {
  const at = "demo@workstation:~/ivlm$ ";
  return [
    at + `echo 'saved figure: ${FIGURE}'`,
    "saved figure: " + FIGURE,
    at + `echo 'saved render: ${CLIP}'`,
    "saved render: " + CLIP,
    // Saved and restored around the status row, so the cursor stays here.
    at + "\x1b7" + statusRow(rows, '[phone-dem0:sh*   "workstation" 00:54 16-Aug-26') + "\x1b8",
  ];
}

// ------------------------------------------------------- the demo filesystem
//
// /api/fs/list and /api/fs/read answer out of the demo's own invented tree, the
// project the transcripts above are about.
//
// The tree is read out of the fragment rather than copied, so it cannot drift
// from what `ls` in the demo shows.
function loadDemoFs() {
  const src = fs.readFileSync(path.join(SRC_DIR, "js", "demo", "11-fake-fs.js"), "utf8");
  const start = src.indexOf("const DEMO_FS = ");
  const end = src.indexOf("\n};", start);
  if (start < 0 || end < 0) throw new Error("could not find DEMO_FS in 11-fake-fs.js");
  const literal = src.slice(start + "const DEMO_FS = ".length, end + 2);
  const tree = new Function("return " + literal)();
  // The demo's README has since grown a math section to show off in the reader;
  // the listing keeps the size it had.
  const web = tree.home.projects.webapp;
  web["README.md"] = web["README.md"].replace(/## Budget\n\n.*?\n\n/s, "");
  return tree;
}

// DEMO_FS's root key is "home", which the demo shell prints as ~. The server
// side of the app deals in absolute paths and hands back `home` so the client
// can shorten them again, so the tree is mounted at one:
const DEMO_HOME = "/home/demo";

// Directories are objects, files are strings — the fragment's own convention.
function demoFsNode(tree, abs) {
  const rel = abs === DEMO_HOME ? "" : abs.slice(DEMO_HOME.length + 1);
  let node = tree.home;
  for (const seg of rel.split("/").filter(Boolean)) {
    if (!node || typeof node !== "object" || !(seg in node)) return undefined;
    node = node[seg];
  }
  return node;
}

// "~", "~/x", "" and absolute forms all resolve here, and "." / ".." are
// collapsed, so a crumb or a typed address behaves as it does against the real
// backend.
function demoFsResolve(p) {
  let s = (p || "~").trim();
  if (s === "~" || s === "") s = DEMO_HOME;
  else if (s.startsWith("~/")) s = DEMO_HOME + "/" + s.slice(2);
  const out = [];
  for (const seg of s.split("/").filter(Boolean)) {
    if (seg === ".") continue;
    if (seg === "..") { out.pop(); continue; }
    out.push(seg);
  }
  return "/" + out.join("/");
}

// Counted back from now, because the explorer prints "3d ago" beside every row
// and a fixed date would age between runs. The offset is the age the captions
// had in the first set of these shots. Spread by name so the column is not one
// repeated value.
function demoFsMtime(name) {
  let h = 0;
  for (let i = 0; i < name.length; i++) h = (h * 31 + name.charCodeAt(i)) >>> 0;
  return Math.floor(Date.now() / 1000) - 60 - (48 + h % 72) * 3600;
}

// The shape app.py's /api/fs/list returns, ordering included: directories
// first, then case-insensitive by name.
function demoFsList(tree, reqPath) {
  const abs = demoFsResolve(reqPath);
  const node = demoFsNode(tree, abs);
  if (node === undefined) return { code: 404, body: { error: "not_found" } };
  if (typeof node !== "object") return { code: 400, body: { error: "not_a_directory" } };
  const entries = Object.entries(node).map(([name, v]) => ({
    name,
    type: typeof v === "object" ? "dir" : "file",
    size: typeof v === "object" ? 0 : Buffer.byteLength(v, "utf8"),
    mtime: demoFsMtime(name),
  }));
  entries.sort((a, b) => (a.type !== "dir") - (b.type !== "dir") ||
                         a.name.toLowerCase().localeCompare(b.name.toLowerCase()) ||
                         a.name.localeCompare(b.name));
  return { code: 200, body: { path: abs, home: DEMO_HOME, entries } };
}

function demoFsRead(tree, reqPath) {
  const abs = demoFsResolve(reqPath);
  const node = demoFsNode(tree, abs);
  if (typeof node !== "string") return { code: 404, body: { error: "not_found" } };
  return { code: 200, body: {
    path: abs, content: node, hash: "demo", size: Buffer.byteLength(node, "utf8"),
    mtime: demoFsMtime(abs), lossy: false,
  } };
}

// ------------------------------------------------------------- static server
const MIME = {
  ".html": "text/html; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".png": "image/png",
  ".svg": "image/svg+xml",
  ".woff2": "font/woff2",
  ".woff": "font/woff",
  ".ico": "image/x-icon",
  ".mp4": "video/mp4",
};

function sendJSON(res, code, body) {
  const s = JSON.stringify(body);
  res.writeHead(code, {
    "Content-Type": "application/json; charset=utf-8",
    "Cache-Control": "no-store",
  });
  res.end(s);
}

// Media with byte ranges: a video that cannot be sought cannot be paused at the
// second the shot wants.
function sendMedia(req, res, file) {
  const buf = fs.readFileSync(file);
  const m = /^bytes=(\d+)-(\d*)$/.exec(req.headers.range || "");
  const from = m ? Number(m[1]) : 0;
  const to = m && m[2] ? Math.min(Number(m[2]), buf.length - 1) : buf.length - 1;
  res.writeHead(m ? 206 : 200, {
    "Content-Type": MIME[path.extname(file)],
    "Accept-Ranges": "bytes",
    "Content-Length": to - from + 1,
    ...(m ? { "Content-Range": `bytes ${from}-${to}/${buf.length}` } : {}),
  });
  res.end(buf.subarray(from, to + 1));
}

// Serves the built shell plus the endpoints the shots make the shell ask about.
// Everything else 404s, which the app already treats as "that server cannot do
// this" rather than as an error worth showing.
//
// `state.screen` is the transcript the attach socket prints, set per shot: the
// lines for a screen of that many rows. `state.sent` has it tell of the files in
// `sentDir` too.
function startServer(root, mediaDir, sentDir) {
  const demoFs = loadDemoFs();
  const capabilities = serverCapabilities();
  const state = { screen: null, sent: false };
  const server = http.createServer((req, res) => {
    const url = new URL(req.url, "http://127.0.0.1");
    const p = url.pathname;
    if (p === "/api/sessions") return sendJSON(res, 200, { sessions: fakeSessions() });
    if (p === "/api/version") return sendJSON(res, 200, { version: "0.9.362", host: "workstation", capabilities });
    if (p === "/api/voice_status") {
      return sendJSON(res, 200, { engines: { parakeet: true, whisper: true }, active: "parakeet" });
    }
    // The mic's pre-flight: anything but a 503 means "voice is set up".
    if (p === "/api/transcribe") return sendJSON(res, 200, { text: "" });
    if (p === "/api/push/status") return sendJSON(res, 200, { push: true, subscribed: false });
    if (p === "/api/session_cwd") {
      const s = fakeSessions().find((x) => x.name === url.searchParams.get("session"));
      return sendJSON(res, 200, { cwd: s ? s.cwd : DEMO_HOME });
    }
    // The branches `git branch` prints in the transcript.
    if (p === "/api/git/branches") {
      return sendJSON(res, 200, { root: DEMO_HOME + "/projects/webapp",
        current: "feature/router-cache", branches: ["develop", "feature/router-cache", "main"] });
    }
    if (p === "/api/file_link") {
      const name = path.basename(url.searchParams.get("path") || "");
      return sendJSON(res, 200, { url: "api/signed_file?name=" + encodeURIComponent(name), expires_in: 300 });
    }
    if (p === "/api/signed_file") {
      const name = path.basename(url.searchParams.get("name"));
      return sendMedia(req, res, picture(sentDir, name) || path.join(mediaDir, name));
    }
    if (p === "/api/fs/thumb" && picture(sentDir, url.searchParams.get("path"))) {
      return sendMedia(req, res, picture(sentDir, url.searchParams.get("path")));
    }
    if (p === "/api/sent/files") {
      let body = "";
      req.on("data", (d) => (body += d));
      return req.on("end", () => sendJSON(res, 200, sentWhere(body)));
    }
    if (p === "/api/fs/list") {
      const r = demoFsList(demoFs, url.searchParams.get("path") || "");
      return sendJSON(res, r.code, r.body);
    }
    if (p === "/api/fs/read") {
      const r = demoFsRead(demoFs, url.searchParams.get("path") || "");
      return sendJSON(res, r.code, r.body);
    }
    if (p.startsWith("/api/")) return sendJSON(res, 404, { error: "not_found" });

    const rel = p === "/" ? "index.html" : decodeURIComponent(p).replace(/^\/+/, "");
    const file = path.join(root, rel);
    if (!file.startsWith(root)) { res.writeHead(403); return res.end(); }
    fs.readFile(file, (err, buf) => {
      if (err) { res.writeHead(404); return res.end("not found"); }
      res.writeHead(200, {
        "Content-Type": MIME[path.extname(file)] || "application/octet-stream",
        "Cache-Control": "no-store",
      });
      res.end(buf);
    });
  });

  // The attach socket. Like tmux it repaints whenever the client says how many
  // rows it has. Input is dropped: nothing runs.
  const wss = new WebSocketServer({ server });
  wss.on("connection", (ws) => {
    ws.on("message", (data) => {
      let msg = null;
      try { msg = JSON.parse(data.toString()); } catch (e) { return; }
      if (msg.type === "ping") ws.send(JSON.stringify({ type: "pong" }));
      if (msg.type === "resize" && state.screen) {
        ws.send(Buffer.from("\x1b[H\x1b[2J\x1b[3J" + state.screen(msg.rows, msg.cols).join("\r\n"), "utf8"));
      }
      if (msg.type === "resize" && state.sent) ws.send(sentFrame(sentDir, DEMO_HOME + "/projects/webapp"));
    });
  });
  return new Promise((resolve) => {
    server.listen(0, "127.0.0.1", () => {
      resolve({ server, state, url: `http://127.0.0.1:${server.address().port}` });
    });
  });
}

// ---------------------------------------------------------------- fake audio
// Chrome's built-in fake capture device feeds silence, and the app is watching:
// a take with no signal escalates to "No signal — mic muted?" after 1.5s, which
// is a failure state, not a screenshot. So the fake device is pointed at a file
// instead — a plain 16-bit PCM tone, written here so the script carries no
// binary asset. Chrome loops it for as long as the capture runs.
function writeToneWav() {
  const rate = 48000, secs = 4, n = rate * secs;
  const data = Buffer.alloc(n * 2);
  for (let i = 0; i < n; i++) {
    const t = i / rate;
    // A carrier under a slow swell, so the level meter reads a moving mid-level
    // rather than pinning at one value.
    const a = 0.22 * (0.55 + 0.45 * Math.sin(2 * Math.PI * 0.7 * t));
    data.writeInt16LE(Math.round(a * 32767 * Math.sin(2 * Math.PI * 220 * t)), i * 2);
  }
  const head = Buffer.alloc(44);
  head.write("RIFF", 0);
  head.writeUInt32LE(36 + data.length, 4);
  head.write("WAVE", 8);
  head.write("fmt ", 12);
  head.writeUInt32LE(16, 16);            // PCM fmt chunk size
  head.writeUInt16LE(1, 20);             // PCM
  head.writeUInt16LE(1, 22);             // mono
  head.writeUInt32LE(rate, 24);
  head.writeUInt32LE(rate * 2, 28);      // byte rate
  head.writeUInt16LE(2, 32);             // block align
  head.writeUInt16LE(16, 34);            // bits per sample
  head.write("data", 36);
  head.writeUInt32LE(data.length, 40);
  const file = path.join(os.tmpdir(), "pockettui-landing-tone.wav");
  fs.writeFileSync(file, Buffer.concat([head, data]));
  return file;
}

// -------------------------------------------------------------- chrome paths
// Explicit, because puppeteer-core resolves nothing on its own. Newest
// Chrome-for-Testing wins; the system Chrome is the fallback.
function findChrome() {
  const cache = path.join(os.homedir(), ".cache", "puppeteer", "chrome");
  let dirs = [];
  try { dirs = fs.readdirSync(cache); } catch (e) {}
  const versioned = dirs
    .map((d) => {
      const m = /^linux-(\d+)\.(\d+)\.(\d+)\.(\d+)$/.exec(d);
      if (!m) return null;
      const bin = path.join(cache, d, "chrome-linux64", "chrome");
      if (!fs.existsSync(bin)) return null;
      return { bin, key: m.slice(1).map(Number) };
    })
    .filter(Boolean)
    .sort((a, b) => {
      for (let i = 0; i < 4; i++) if (a.key[i] !== b.key[i]) return b.key[i] - a.key[i];
      return 0;
    });
  if (versioned.length) return versioned[0].bin;
  for (const p of ["/usr/bin/google-chrome", "/usr/bin/google-chrome-stable", "/usr/bin/chromium"]) {
    if (fs.existsSync(p)) return p;
  }
  throw new Error("no Chrome found in ~/.cache/puppeteer/chrome or /usr/bin");
}

// ------------------------------------------------------------------ settling
// Waits on real signals rather than a sleep: web fonts resolved, xterm's own
// write queue drained (its callback fires once the data has been parsed and
// handed to the renderer), then two frames so the compositor has painted.
async function settle(page) {
  await page.evaluate(async () => {
    await document.fonts.ready;
    if (typeof term !== "undefined" && term) {
      await new Promise((r) => term.write("", r));
    }
    await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
  });
}

// xterm measures its cell against the device pixel ratio when it opens, and in
// a page whose ratio was overridden by the emulator it lands on the wrong one:
// the core sizes the grid for a 1x cell while the renderer paints a 2x one, so
// every glyph comes out double width. Touching fontSize is what makes xterm
// re-measure and re-size the canvas backing store; a blinking cursor is a coin
// flip at screenshot time, so it goes off in the same pass.
//
// A shot whose lines have to break where they broke on another screen names its
// `cols`.
async function remeasureTerm(page, { cols }) {
  await page.evaluate((cols) => {
    term.options.cursorBlink = false;
    if (cols && !fitAddon.proposed) {
      fitAddon.proposed = fitAddon.proposeDimensions.bind(fitAddon);
      fitAddon.proposeDimensions = () => ({ ...fitAddon.proposed(), cols });
    }
    const f = term.options.fontSize;
    term.options.fontSize = f + 1;
    term.options.fontSize = f;
    refit(0);
  }, cols);
  await page.waitForFunction(() => {
    const c = $("term-host").querySelector(".xterm-screen canvas");
    return c && Math.abs(c.width - c.clientWidth * devicePixelRatio) < 2;
  }, { timeout: 10000, polling: 100 });
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// A press where a user would press: a tap on a phone, a click beside a mouse.
async function press(page, spec, x, y) {
  if (spec.phone) await page.touchscreen.tap(x, y);
  else await page.mouse.click(x, y);
}
async function pressOn(page, spec, sel, text) {
  const at = await page.waitForFunction((sel, text) => {
    const e = [...document.querySelectorAll(sel)]
      .find((e) => e.getBoundingClientRect().width && (!text || e.textContent.trim() === text));
    if (!e) return null;
    const r = e.getBoundingClientRect();
    return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
  }, { timeout: 10000, polling: 100 }, sel, text || "");
  const { x, y } = await at.jsonValue();
  await press(page, spec, x, y);
}

// --------------------------------------------------------------- one capture
async function capture(browser, srv, name, spec, theme, outDir) {
  const base = srv.url;
  srv.state.screen = spec.screen || (() => [PROMPT]);
  srv.state.sent = !!spec.sent;
  // A context of its own, so no shot opens on the panes and folders the last one
  // left in localStorage.
  const ctx = await browser.createBrowserContext();
  await ctx.overridePermissions(base, ["microphone"]);
  const page = await ctx.newPage();
  const errors = [];
  page.on("pageerror", (e) => errors.push(String(e)));

  // Nothing but our own origin: the shell carries a Cloudflare analytics beacon
  // that would otherwise hang every load on a DNS timeout.
  await page.setRequestInterception(true);
  page.on("request", (req) => {
    if (req.url().startsWith(base)) req.continue();
    else req.abort();
  });

  await page.setViewport({
    width: spec.width,
    height: spec.height,
    deviceScaleFactor: SCALE,
    isMobile: !!spec.phone,
    hasTouch: !!spec.phone,
  });
  // The recording dot and the stop button pulse; still, they are drawn at full
  // strength whenever the picture is taken.
  await page.emulateMediaFeatures([{ name: "prefers-reduced-motion", value: "reduce" }]);

  // Seeded before any page script runs, so the pre-paint theme resolver in
  // <head> already reads the right value and nothing flashes.
  await page.evaluateOnNewDocument((seed) => {
    for (const [k, v] of Object.entries(seed)) localStorage.setItem(k, v);
  }, {
    pockettui_theme: theme,
    pockettui_backend: base,
    pockettui_token: FAKE_TOKEN,
    pockettui_fontsize: String(spec.font || (spec.phone ? PHONE_FONT : DESKTOP_FONT)),
    // First-visit nudges, none of them part of the UI: the install hint, the
    // features guide's toast, the custom keys' callout and dot, and the usage
    // statistics question (never asked with the statistics off).
    pockettui_a2hs_dismissed: "1",
    pockettui_features_hint_seen: "1",
    pockettui_custom_keys_announced: "1",
    pockettui_custom_keys_seen: "1",
    pockettui_usage_off: "1",
    // Open, the rail's Shortcuts card covers the fourth session at this height.
    pockettui_rail_keys: "closed",
  });

  await page.goto(base + "/", { waitUntil: "load" });
  await page.waitForFunction(() => $("list").children.length > 0, { timeout: 10000 });

  // Every state below is reached by pressing what a user presses.
  if (spec.open) {
    await pressOn(page, spec, `#list .item[data-name="${spec.open}"] .title`);
    await page.waitForFunction(() => typeof term !== "undefined" && term && termCarries,
                               { timeout: 10000 });
    await remeasureTerm(page, spec);
  }
  await settle(page);

  if (spec.files) {
    await pressOn(page, spec, "#keybar .k-files");
    // On the phone the key asks which files.
    if (spec.phone) await pressOn(page, spec, "#btn-pop-files");
    await page.waitForFunction(() => $("files-list").children.length > 0, { timeout: 10000 });
    for (const row of spec.files) {
      await sleep(400);
      await pressOn(page, spec, ".file-row .file-name", row);
    }
  }
  if (spec.tree) {
    await pressOn(page, spec, '#screen-files .files-mode-seg[data-expanded="1"]');
    for (const row of spec.tree) {
      await sleep(700);
      await pressOn(page, spec, "#screen-files .ws-tree .ws-node", row);
    }
  }
  if ((spec.files && spec.files.length) || spec.tree) {
    // CodeMirror is fetched from vendor/ on first use, so wait for the view.
    await page.waitForFunction(() => document.querySelector(".cm-content"), { timeout: 20000 });
  }

  if (spec.arrows) await pressOn(page, spec, "#keybar .k-arrows");
  if (spec.voice) await startVoiceState(page, spec);
  if (spec.tapPath) await openMedia(page, spec);
  if (spec.sent) {
    await page.waitForFunction(() => {
      const tiles = [...document.querySelectorAll("#sent-strip .file-slot")];
      return tiles.length && tiles.every((t) => t.classList.contains("has-thumb"));
    }, { timeout: 10000 });
  }
  if (spec.tapSent) {
    await pressOn(page, spec, `#sent-strip .sent-tile[title="${spec.tapSent}"]`);
    await page.waitForFunction(() => {
      const img = $("viewer-img");
      return img.naturalWidth > 0 && !img.classList.contains("early") && !img.style.background;
    }, { timeout: 10000 });
  }

  // Nothing is hovered, and whatever the last press set moving has come to rest.
  if (!spec.phone) await page.mouse.move(1, 1);
  await sleep(400);
  // Again, and last: opening the arrow row or the recording strip re-fits the
  // terminal, and the re-fit lands back on the emulator's wrong pixel ratio. A
  // phone's file screens cover the terminal, so there is nothing to measure.
  if (spec.open && !(spec.phone && spec.files)) await remeasureTerm(page, spec);
  await settle(page);

  // The grid the shot actually landed on. Reported because the column count is
  // what decides whether a line of git output wraps, and it is the number to
  // reach for when a font size needs changing.
  const grid = await page.evaluate(
    () => (typeof term !== "undefined" && term ? term.cols + "x" + term.rows : ""));

  const file = path.join(outDir, name + (theme === "light" ? "-light" : "") + ".png");
  const png = await page.screenshot({ captureBeyondViewport: false });
  await ctx.close();
  if (spec.strips) composePhone(png, spec, file);
  else fs.writeFileSync(file, png);

  if (errors.length) console.warn(`  ! ${name} ${theme}: page errors: ${errors.join(" | ")}`);
  return { file, grid };
}

// Starts a live take with the mic a user has: the key pill's on a desktop, the
// message strip's own button on a phone. Chrome is launched with a fake capture
// device, so everything below the press is the app's own recording path —
// getUserMedia, MediaRecorder, the RMS analyser that moves the level meter —
// rather than hand-set classes. The take is never stopped, so no audio is ever
// uploaded.
async function startVoiceState(page, spec) {
  await pressOn(page, spec, spec.phone ? "#compose-send" : "#keybar .k-compose");
  await page.waitForFunction(() => $("compose").classList.contains("recording"),
                             { timeout: 15000 });
  // Caught at 0:00 the strip reads as a dead control: wait for the counter and
  // the level meter to have taken real readings.
  await page.waitForFunction(
    () => {
      const m = /^(\d+):(\d\d)$/.exec($("compose-rec").querySelector(".elapsed").textContent.trim());
      return !!m && Number(m[1]) * 60 + Number(m[2]) >= 3;
    },
    { timeout: 10000, polling: 200 },
  );
}

// Taps the path on the line that printed it, not in the command above it, and
// waits for the viewer to have the picture.
async function openMedia(page, spec) {
  const at = await page.evaluate((p) => {
    const buf = term.buffer.active;
    for (let y = 0; y < term.rows; y++) {
      const i = buf.getLine(buf.viewportY + y).translateToString(true).indexOf(": " + p);
      if (i < 0) continue;
      const box = $("term-host").querySelector(".xterm-screen").getBoundingClientRect();
      return { x: box.left + (i + 6) * box.width / term.cols, y: box.top + (y + 0.5) * box.height / term.rows };
    }
    return null;
  }, spec.tapPath);
  if (!at) throw new Error("not on screen: " + spec.tapPath);
  await press(page, spec, at.x, at.y);
  if (spec.pausedAt === undefined) {
    await page.waitForFunction(() => $("viewer-img").naturalWidth > 0, { timeout: 10000 });
    return;
  }
  await page.waitForFunction(() => $("viewer-video").readyState >= 1, { timeout: 10000 });
  // Played until the whole clip is in, or the controls draw a spinner over it.
  await page.evaluate(() => $("viewer-video").play());
  await page.waitForFunction(() => {
    const v = $("viewer-video");
    return v.buffered.length && v.buffered.end(v.buffered.length - 1) >= v.duration - 0.1;
  }, { timeout: 10000 });
  await page.evaluate((t) => new Promise((r) => {
    const v = $("viewer-video");
    v.pause();
    v.addEventListener("seeked", r, { once: true });
    v.currentTime = t;
  }), spec.pausedAt);
  await sleep(1000);
}

// The page's own pixels at the width the landing page wants, with the parts of a
// phone screenshot that the phone draws copied from the picture this one replaces: the
// boxes in `strips`.
function composePhone(png, spec, file) {
  execFileSync("python3", ["-c", `
import io, json, sys
from PIL import Image
src, out, size, boxes = sys.argv[1], sys.argv[2], json.loads(sys.argv[3]), json.loads(sys.argv[4])
app = Image.open(io.BytesIO(sys.stdin.buffer.read())).convert("RGB")
app = app.resize((size[0], round(app.height * size[0] / app.width)), Image.LANCZOS)
im = Image.new("RGB", size)
im.paste(app, (0, 0))
old = Image.open(src).convert("RGB")
for box in boxes:
    im.paste(old.crop(box), box[:2])
im.save(out, optimize=True)
`, path.join(DEFAULT_OUT, path.basename(file)), file, JSON.stringify(spec.out),
  JSON.stringify(spec.strips)], { input: png });
}

// ---------------------------------------------------------------------- main
function parseArgs(argv) {
  const out = { outDir: DEFAULT_OUT, only: null, media: null };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === "--out") out.outDir = path.resolve(argv[++i]);
    else if (a === "--only") out.only = argv[++i].split(",").map((s) => s.trim()).filter(Boolean);
    else if (a === "--media") out.media = path.resolve(argv[++i]);
    else if (a === "-h" || a === "--help") { out.help = true; }
    else throw new Error("unknown argument: " + a);
  }
  return out;
}

// The build is not run from here (it also rewrites the tracked mobile_app.html),
// but a shell older than its own source would silently produce stale shots.
function checkBuildFresh() {
  const index = path.join(BUILD_DIR, "index.html");
  if (!fs.existsSync(index)) {
    throw new Error(`${index} is missing — run: python3 build_mobile.py`);
  }
  const built = fs.statSync(index).mtimeMs;
  let newest = 0, newestFile = "";
  const walk = (dir) => {
    for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
      const f = path.join(dir, e.name);
      if (e.isDirectory()) walk(f);
      else {
        const m = fs.statSync(f).mtimeMs;
        if (m > newest) { newest = m; newestFile = f; }
      }
    }
  };
  walk(SRC_DIR);
  if (newest > built) {
    console.warn(`! mobile_build/index.html is older than ${path.relative(HERE, newestFile)}`);
    console.warn("  run `python3 build_mobile.py` first, or these shots will be stale.");
  }
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  if (args.help) {
    console.log("usage: node landing_shots.mjs [--out DIR] [--only name,name] [--media DIR]");
    console.log("shots: " + Object.keys(SHOTS).join(", "));
    return;
  }

  const names = args.only || Object.keys(SHOTS).filter((n) => args.media || !SHOTS[n].media);
  for (const n of names) {
    if (!(n in SHOTS)) throw new Error(`unknown shot: ${n} (have: ${Object.keys(SHOTS).join(", ")})`);
    if (SHOTS[n].media && !args.media) throw new Error(n + " needs --media DIR (see the header)");
  }

  await fsp.mkdir(args.outDir, { recursive: true });

  checkBuildFresh();
  const sentDir = fs.mkdtempSync(path.join(os.tmpdir(), "landing-sent-"));
  const srv = await startServer(BUILD_DIR, args.media, sentDir);

  const executablePath = findChrome();
  console.log("chrome:  " + executablePath);
  console.log("serving: " + srv.url + ` (${path.relative(HERE, BUILD_DIR)})`);
  console.log("out:     " + args.outDir);

  const browser = await puppeteer.launch({
    executablePath,
    headless: true,
    args: [
      "--no-sandbox",
      // A synthetic capture device, so the voice shot exercises the real
      // getUserMedia/MediaRecorder path with no microphone and no permission
      // prompt.
      "--use-fake-device-for-media-stream",
      "--use-fake-ui-for-media-stream",
      "--use-file-for-fake-audio-capture=" + writeToneWav(),
      "--autoplay-policy=no-user-gesture-required",
      // Deterministic rasterisation across runs.
      "--force-color-profile=srgb",
      "--font-render-hinting=none",
      "--hide-scrollbars",
      // xterm's WebGL renderer, without a GPU.
      "--enable-unsafe-swiftshader",
      // Headless Chrome reports no input device at all, so `(hover: hover) and
      // (pointer: fine)` is false and the desktop shots would come out with the
      // phone's docked key bar instead of the key pill. These are Blink's
      // pointer/hover enums (fine = 4, hover = 2). Device emulation overrides
      // them per page, which is exactly what the phone shots want — their
      // isMobile viewport puts hover/pointer back to none.
      "--blink-settings=primaryPointerType=4,availablePointerTypes=4," +
        "primaryHoverType=2,availableHoverTypes=2",
    ],
  });

  const made = [];
  try {
    if (names.some((n) => SHOTS[n].sent)) await drawPictures(browser, sentDir);
    for (const name of names) {
      const { width, height, out } = SHOTS[name];
      for (const theme of ["dark", "light"]) {
        const { file, grid } = await capture(browser, srv, name, SHOTS[name], theme, args.outDir);
        console.log(`  ${path.basename(file)}  ${(out || [width * SCALE, height * SCALE]).join("x")}` +
                    (grid ? `  term ${grid}` : ""));
        made.push(file);
      }
    }
  } finally {
    await browser.close();
    srv.server.close();
    fs.rmSync(sentDir, { recursive: true, force: true });
  }
  console.log(`\n${made.length} files written to ${args.outDir}`);
  if (!args.only) {
    execFileSync("python3", [path.join(HERE, "make_readme_images.py"),
                             "--shots", args.outDir, "--out", args.outDir], { stdio: "inherit" });
  }
}

main().catch((e) => { console.error(e); process.exit(1); });
