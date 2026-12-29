// The invented Claude Code session behind the "Media by agents" screenshots of
// feature_shots.mjs and landing_shots.mjs: what its terminal shows, the pictures
// it sent (drawn here, so neither script carries a binary asset), and the
// "sent" frame and endpoint answers a server would give for them.

import fs from "node:fs";
import path from "node:path";

// ------------------------------------------------------------- the pictures
const FONT = "font-family:system-ui,sans-serif";
const svg = (w, h, body, bg = "#fff") =>
  `<svg xmlns="http://www.w3.org/2000/svg" width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" style="display:block;background:${bg};${FONT}">${body}</svg>`;
const text = (x, y, size, s, more = "") => `<text x="${x}" y="${y}" font-size="${size}" fill="#2b2f36" ${more}>${s}</text>`;

const ROUTES = [250, 500, 1000, 2000];
const PLAIN = [5.2, 10, 19.2, 38];
const CACHED = [4, 4, 4, 4];
const BLUE = "#2563eb", ORANGE = "#ea7a2f";

// Two panels over one another: the times, and how many times faster that is.
function lookupTime() {
  const x = (i) => 92 + i * 116, y = (v) => 330 - v * 5.6;
  const line = (vals, col) =>
    `<polyline points="${vals.map((v, i) => x(i) + "," + y(v)).join(" ")}" fill="none" stroke="${col}" stroke-width="5" stroke-linejoin="round" stroke-linecap="round"/>` +
    vals.map((v, i) => `<circle cx="${x(i)}" cy="${y(v)}" r="7" fill="${col}"/>`).join("");
  const bar = (v) => v * 13;
  return svg(500, 625,
    text(28, 44, 24, "Route lookup time", 'font-weight="700"') +
    text(28, 70, 15, "median of 200 runs, in µs", 'fill-opacity="0.65"') +
    [0, 10, 20, 30, 40].map((v) => `<line x1="62" x2="470" y1="${y(v)}" y2="${y(v)}" stroke="#e3e6ea" stroke-width="1.5"/>` +
      text(52, y(v) + 5, 15, v, 'text-anchor="end" fill-opacity="0.7"')).join("") +
    line(PLAIN, ORANGE) + line(CACHED, BLUE) +
    text(x(3) - 14, y(38) + 1, 17, "no cache", `text-anchor="end" style="fill:${ORANGE}" font-weight="700"`) +
    text(x(3) + 8, y(4) - 16, 17, "with cache", `text-anchor="end" style="fill:${BLUE}" font-weight="700"`) +
    text(28, 400, 18, "Times faster with the cache", 'font-weight="700"') +
    PLAIN.map((v, i) => { const k = v / CACHED[i], h = bar(k);
      return `<rect x="${x(i) - 36}" y="${556 - h}" width="72" height="${h}" rx="4" fill="${BLUE}" fill-opacity="${0.45 + i * 0.18}"/>` +
        text(x(i), 548 - h, 16, k.toFixed(1) + "×", 'text-anchor="middle" font-weight="700"') +
        text(x(i), 580, 15, ROUTES[i], 'text-anchor="middle" fill-opacity="0.7"'); }).join("") +
    `<line x1="50" x2="476" y1="556" y2="556" stroke="#9aa1ab" stroke-width="1.5"/>` +
    text(264, 608, 15, "routes in the table", 'text-anchor="middle" fill-opacity="0.7"'));
}

// Hit rate by weekday and hour, from pale to dark.
function hitRate() {
  const days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
  const from = [254, 240, 200], mid = [243, 130, 82], to = [90, 24, 90];
  const mix = (a, b, t) => a.map((v, i) => Math.round(v + (b[i] - v) * t));
  let cells = "";
  days.forEach((d, r) => {
    cells += text(58, 128 + r * 46, 16, d, 'text-anchor="end" fill-opacity="0.75"');
    for (let h = 0; h < 12; h++) {
      const work = Math.exp(-(((h - 6.4) / 2.7) ** 2)) * (r > 4 ? 0.45 : 1);
      const t = Math.min(1, 0.08 + 0.88 * work + 0.05 * Math.sin(r * 5 + h * 3));
      const col = t < 0.5 ? mix(from, mid, t * 2) : mix(mid, to, t * 2 - 1);
      cells += `<rect x="${70 + h * 46}" y="${100 + r * 46}" width="43" height="43" rx="3" fill="rgb(${col})"/>`;
    }
  });
  return svg(650, 460, text(28, 44, 24, "Cache hit rate", 'font-weight="700"') +
    text(28, 70, 15, "by weekday and hour, darker is higher", 'fill-opacity="0.65"') + cells +
    [0, 6, 12, 18].map((h) => text(70 + h * 23, 444, 15, String(h).padStart(2, "0") + ":00", 'fill-opacity="0.7"')).join(""));
}

// The demo project's own page, as a browser would show it.
function itemsPage(dark) {
  const p = dark ? { bg: "#0f172a", card: "#1e293b", ink: "#e2e8f0", line: "#334155", head: "#1d4ed8" }
                 : { bg: "#f8fafc", card: "#ffffff", ink: "#1f2937", line: "#e2e8f0", head: "#2563eb" };
  const rows = [["Onboarding checklist", 1], ["Billing export", 1], ["Search filters", 0], ["Dark mode", 0], ["Invite links", 1]];
  return `<body style="margin:0;width:620px;height:620px;background:${p.bg};color:${p.ink};font:20px/1.4 system-ui,sans-serif">
<div style="background:${p.head};color:#fff;padding:22px 30px;font-size:24px;font-weight:700">webapp</div>
<div style="padding:26px 30px"><div style="font-size:30px;font-weight:700;margin-bottom:18px">Items</div>
<div style="background:${p.card};border:1px solid ${p.line};border-radius:12px">${rows.map(([n, live], i) =>
    `<div style="display:flex;justify-content:space-between;align-items:center;padding:17px 20px;${i ? "border-top:1px solid " + p.line : ""}"><span>${n}</span>
<span style="font-size:16px;padding:2px 14px;border-radius:99px;${live ? "background:#16a34a;color:#fff" : `background:${p.line};color:${p.ink}`}">${live ? "live" : "draft"}</span></div>`).join("")}</div></div></body>`;
}

function requestPath() {
  const box = (x, y, w, s, sub, fill, edge) => `<rect x="${x}" y="${y}" width="${w}" height="92" rx="14" fill="${fill}" stroke="${edge}" stroke-width="3"/>` +
    text(x + w / 2, y + 42, 22, s, 'text-anchor="middle" font-weight="700"') + text(x + w / 2, y + 68, 16, sub, 'text-anchor="middle" fill-opacity="0.7"');
  const arrow = (d) => `<path d="${d}" fill="none" stroke="#59616d" stroke-width="4" marker-end="url(#a)"/>`;
  return svg(620, 560, `<defs><marker id="a" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="5" markerHeight="5" orient="auto"><path d="M0 0L10 5L0 10z" fill="#59616d"/></marker></defs>` +
    box(200, 40, 220, "Browser", "asks for /items", "#fff3cf", "#d9a514") +
    box(200, 230, 220, "Router", "looks in the cache", "#dbe8ff", BLUE) +
    box(40, 420, 220, "Cached view", "known path", "#d9f5e3", "#1f9d55") +
    box(360, 420, 220, "Route table", "new path", "#ffe1d6", ORANGE) +
    arrow("M310 134V224") + arrow("M260 324L170 414") + arrow("M360 324L450 414"));
}

function emptyState() {
  return svg(640, 640,
    `<defs><linearGradient id="s" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#1f5f7a"/><stop offset="0.6" stop-color="#f2a65a"/><stop offset="1" stop-color="#f7d59c"/></linearGradient></defs>
<rect width="640" height="640" fill="url(#s)"/><circle cx="430" cy="250" r="78" fill="#fff1c9"/>
<path d="M0 400L150 230L270 370L380 270L640 470V640H0z" fill="#3d6b72"/>
<path d="M0 480C140 400 260 440 360 480S560 520 640 450V640H0z" fill="#234a50"/>
<path d="M0 560C160 500 330 560 640 530V640H0z" fill="#132f35"/>
<g fill="#132f35"><path d="M150 540L196 400L242 540z"/><path d="M218 550L252 446L286 550z"/><path d="M96 548L126 458L156 548z"/></g>`);
}

const PICTURES = {
  "hit-rate.png": [650, 460, hitRate()],
  "lookup-time.png": [500, 625, lookupTime()],
  "items-light.png": [620, 620, itemsPage(false)],
  "items-dark.png": [620, 620, itemsPage(true)],
  "request-path.png": [620, 560, requestPath()],
  "empty-state.png": [640, 640, emptyState()],
};

// Draws them into `dir`, which picture() then reads.
export async function drawPictures(browser, dir) {
  const page = await browser.newPage();
  for (const [name, [width, height, html]] of Object.entries(PICTURES)) {
    await page.setViewport({ width, height, deviceScaleFactor: 2 });
    await page.setContent('<!doctype html><meta charset="utf-8"><style>body{margin:0}</style>' + html);
    await page.screenshot({ path: path.join(dir, name) });
  }
  await page.close();
}

// The file a request for `p` is after, or null when it is none of these.
export function picture(dir, p) {
  const name = path.basename(p || "");
  return dir && Object.hasOwn(PICTURES, name) ? path.join(dir, name) : null;
}

// --------------------------------------------------------- what the server says
// The attach socket's "sent" frame for a session working in `cwd`: four replies,
// oldest first, the newest with the two plots.
export function sentFrame(dir, cwd) {
  const now = Date.now() / 1000;
  const send = (n, minutesAgo, caption, files) => ({
    id: "demo-" + n, agent: "claude", group: "reply-" + n, ts: now - minutesAgo * 60, caption,
    files: files.map((f) => ({ path: cwd + "/out/" + f, size: fs.statSync(path.join(dir, f)).size, sha: "", also: ["out/" + f] })),
  });
  return JSON.stringify({ type: "sent", sends: [
    send(1, 94, "A picture for the empty list", ["empty-state.png"]),
    send(2, 61, "How a request finds its view", ["request-path.png"]),
    send(3, 23, "The items page in both modes", ["items-light.png", "items-dark.png"]),
    send(4, 1, "Hit rate by hour, and lookup time with and without the cache", ["hit-rate.png", "lookup-time.png"]),
  ] });
}

// POST /api/sent/files: every file is where it was.
export function sentWhere(body) {
  return { files: JSON.parse(body || "{}").files.map((f) => ({ path: f.path, state: "ok" })) };
}

// ------------------------------------------------------------- the terminal
// The last `rows` lines of the conversation, wrapped for a phone's 47 columns or
// more, as Claude Code lays it out: the user's words on a band, tool calls with
// a green dot, sent files as cards, its own input box at the bottom.
export function agentScreen(rows, cols) {
  const s = (code, t) => `\x1b[${code}m${t}\x1b[0m`;
  const tool = (name, arg) => `${s("32", "●")} ${s("1", name)}(${arg})`;
  const out = (t, first) => s("2", (first ? "  ⎿  " : "     ") + t);
  const rule = s("2", "─".repeat(cols));
  const all = [
    "● How a request finds its view",
    "  › [image] out/request-path.png " + s("2", "(51.9KB)"),
    "",
    s("2", "❯ ") + "Take screenshots of the items page in light",
    "  and dark mode.",
    "",
    tool("Bash", "node scripts/snapshot.js items"),
    out("out/items-light.png", true),
    out("out/items-dark.png"),
    "",
    "● The items page in both modes",
    "  › [image] out/items-light.png " + s("2", "(55.4KB)"),
    "  › [image] out/items-dark.png " + s("2", "(56.3KB)"),
    "",
    "● Both pages render correctly.",
    "",
    s("2", "❯ ") + "Now measure what the route cache does for",
    "  lookups and send me the plots.",
    "",
    tool("Bash", "node bench/routes.js > out/bench.json"),
    out("4 table sizes, 200 runs each", true),
    "",
    tool("Write", "bench/plot.py"),
    out("Wrote 58 lines to bench/plot.py", true),
    "",
    tool("Bash", "python3 bench/plot.py"),
    out("out/hit-rate.png", true),
    out("out/lookup-time.png"),
    "",
    "● Hit rate by hour, and lookup time with and",
    "  without the cache",
    "  › [image] out/hit-rate.png " + s("2", "(47.4KB)"),
    "  › [image] out/lookup-time.png " + s("2", "(62.4KB)"),
    "",
    "● With 2,000 routes a lookup takes 4 µs with",
    "  the cache and 38 µs without it. The hit rate",
    "  is highest on weekdays around noon.",
    "",
    rule,
    "❯ \x1b7",
    rule,
    s("2", "  ? for shortcuts") + "\x1b8",
  ];
  return all.slice(-rows);
}
