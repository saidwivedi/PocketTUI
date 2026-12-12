// ============================================================
// Custom key editor
// ============================================================
// The sheet a custom slot opens on a hold, or on a tap while it is empty
// (customSlotButton, 17-key-bar.js). One slot at a time, addressed by row and
// index; nothing is stored until Save or Clear.

// The action list, one heading per tool. A row is { name, label } plus either
// steps (filling the well) or text and enter (filling the text field); what it
// sends is shown at the right. ctrl+b goes twice because tmux, whose prefix is
// ctrl+b, takes the first and passes the second through.
const ckStep = (k, m) => ({ k, ...m });
const ckText = (name, text, label) => ({ name, label, text, enter: true });
const CK_SECTIONS = [
  { title: "Claude Code", rows: [
    { name: "Send now", label: "Send now", steps: [ckStep("x", { ctrl: true }), ckStep("s", { ctrl: true })] },
    { name: "Background", label: "Bg task", steps: [ckStep("b", { ctrl: true }), ckStep("b", { ctrl: true })] },
    { name: "Mode", label: "Mode", steps: [ckStep("tab", { shift: true })] },
    { name: "Transcript", label: "Log", steps: [ckStep("o", { ctrl: true })] },
    { name: "Tasks", label: "Tasks", steps: [ckStep("t", { ctrl: true })] },
    { name: "Rewind", label: "Rewind", steps: [ckStep("esc"), ckStep("esc")] },
    { name: "Model", label: "Model", steps: [ckStep("p", { alt: true })] },
    { name: "Thinking", label: "Think", steps: [ckStep("t", { alt: true })] },
    { name: "Stash draft", label: "Stash", steps: [ckStep("s", { ctrl: true })] },
    { name: "Stop agents", label: "Stop", steps: [ckStep("x", { ctrl: true }), ckStep("k", { ctrl: true })] },
    { name: "External editor", label: "Editor", steps: [ckStep("g", { ctrl: true })] },
    ckText("Compact", "/compact", "Compact"),
    ckText("Clear", "/clear", "Clear"),
  ] },
  { title: "Codex", rows: [
    { name: "Edit previous", label: "Edit prev", steps: [ckStep("esc"), ckStep("esc")] },
    { name: "Mode", label: "Mode", steps: [ckStep("tab", { shift: true })] },
    { name: "Transcript", label: "Log", steps: [ckStep("t", { ctrl: true })] },
    { name: "External editor", label: "Editor", steps: [ckStep("g", { ctrl: true })] },
    { name: "Copy last reply", label: "Copy", steps: [ckStep("o", { ctrl: true })] },
    { name: "More reasoning", label: "Effort+", steps: [ckStep(".", { alt: true })] },
    { name: "Less reasoning", label: "Effort-", steps: [ckStep(",", { alt: true })] },
    ckText("Compact", "/compact", "Compact"),
    ckText("New chat", "/new", "New"),
    ckText("Status", "/status", "Status"),
    ckText("Diff", "/diff", "Diff"),
    ckText("Review", "/review", "Review"),
  ] },
  { title: "Gemini", rows: [
    { name: "Rewind", label: "Rewind", steps: [ckStep("esc"), ckStep("esc")] },
    { name: "Mode", label: "Mode", steps: [ckStep("tab", { shift: true })] },
    { name: "YOLO", label: "YOLO", steps: [ckStep("y", { ctrl: true })] },
    { name: "Todos", label: "Todos", steps: [ckStep("t", { ctrl: true })] },
    { name: "External editor", label: "Editor", steps: [ckStep("g", { ctrl: true })] },
    { name: "Background shell", label: "Shell", steps: [ckStep("b", { ctrl: true }), ckStep("b", { ctrl: true })] },
    { name: "Expand output", label: "Expand", steps: [ckStep("o", { ctrl: true })] },
    ckText("Compress", "/compress", "Compress"),
    ckText("Clear", "/clear", "Clear"),
    ckText("Stats", "/stats", "Stats"),
    ckText("Model", "/model", "Model"),
  ] },
];

let ckRow = 0, ckIdx = 0;
let ckSteps = [];
const ckMods = { ctrl: false, alt: false, shift: false };

function ckPickOpen() { return !$("ck-pick").hidden; }
function ckShowPick(on) {
  $("ck-form").hidden = on;
  $("ck-pick").hidden = !on;
  $("sheet-custom-key").classList.toggle("picking", on);
}

function ckSetMods(m) {
  for (const b of $("ck-builder").querySelectorAll("[data-mod]")) {
    ckMods[b.dataset.mod] = !!m[b.dataset.mod];
    b.classList.toggle("armed", ckMods[b.dataset.mod]);
  }
}

function ckRenderSteps() {
  const chips = $("ck-chips");
  chips.textContent = "";
  for (const t of ckSteps) chips.appendChild(el("kbd", {}, customStepName(t)));
  $("btn-ck-clear-steps").hidden = !ckSteps.length;
}

function ckAddStep(k) {
  if (ckSteps.length >= CUSTOM_STEPS_MAX) { toast(CUSTOM_STEPS_MAX + " keys at most"); return; }
  ckSteps.push({ k, ctrl: ckMods.ctrl, alt: ckMods.alt, shift: ckMods.shift });
  ckSetMods({});
  ckRenderSteps();
  ckSetText("");
}

// A slot is keys or text, never both: filling one empties the other.
function ckSetText(t) {
  $("ck-text").value = t;
  $("ck-enter-row").hidden = !t;
}

function openCustomKeyEditor(r, j) {
  ckRow = r; ckIdx = j;
  const s = cfg.customKeys[r][j];
  $("ck-label").value = s ? s.label : "";
  ckSteps = s && s.steps ? s.steps.map(t => ({ ...t })) : [];
  ckSetText(s && s.text ? s.text : "");
  $("ck-enter-toggle").checked = s && s.text ? s.enter : true;
  ckSetMods({});
  ckRenderSteps();
  ckShowPick(false);
  $("sheet-custom-key").scrollTop = 0;
  showSheet(true, "sheet-custom-key");
}

function ckSave() {
  const label = $("ck-label").value.trim().slice(0, CUSTOM_LABEL_MAX);
  if (!label) { toast("Give the key a label"); return; }
  const text = $("ck-text").value;
  if (ckSteps.length) ckStore({ label, steps: ckSteps });
  else if (text) ckStore({ label, text, enter: $("ck-enter-toggle").checked });
  else toast("Add keys or type text to send");
}

function ckStore(slot) {
  const rows = cfg.customKeys;
  rows[ckRow][ckIdx] = slot;
  cfg.customKeys = rows;
  buildCustomSlots($("keybar"));
  showSheet(false);
}

// Typed characters are read from the field's input, not from keydown: Android
// Chrome reports keyCode 229 for soft-keyboard keys. A composing keyboard is
// left to finish its composition first.
function ckTakeTyped() {
  const f = $("ck-type");
  const chars = [...f.value];
  f.value = "";
  for (const c of chars) {
    if (c === "\n" || c === "\r") continue;
    ckAddStep(c);
  }
}
$("ck-type").addEventListener("input", (e) => { if (!e.isComposing) ckTakeTyped(); });
$("ck-type").addEventListener("compositionend", ckTakeTyped);
// Enter on the soft keyboard means done typing, not a step: the ⏎ chip is that.
$("ck-type").addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); $("ck-type").blur(); }
});
// A tap anywhere in the well puts the caret in the field after the chips.
$("ck-sends").addEventListener("click", (e) => {
  if (!e.target.closest(".ck-x")) $("ck-type").focus();
});

for (const b of $("ck-builder").querySelectorAll("button")) {
  // The chips must not take focus from the field, or arming ctrl would drop
  // the keyboard the next letter is typed on.
  b.addEventListener("pointerdown", e => e.preventDefault());
  b.addEventListener("mousedown", e => e.preventDefault());
  b.addEventListener("click", () => {
    if (b.dataset.mod) {
      const m = { ...ckMods };
      m[b.dataset.mod] = !m[b.dataset.mod];
      ckSetMods(m);
    } else ckAddStep(b.dataset.key);
  });
}
$("btn-ck-clear-steps").addEventListener("click", () => {
  ckSteps = [];
  ckSetMods({});
  ckRenderSteps();
});
$("ck-text").addEventListener("input", () => {
  const t = $("ck-text").value;
  $("ck-enter-row").hidden = !t;
  if (t && ckSteps.length) { ckSteps = []; ckSetMods({}); ckRenderSteps(); }
  ckKeepInView();
});
$("ck-text").addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); $("ck-text").blur(); }
});

function ckPickRow(row) {
  $("ck-label").value = row.label;
  if (row.steps) {
    ckSteps = row.steps.map(t => ({ k: t.k, ctrl: !!t.ctrl, alt: !!t.alt, shift: !!t.shift }));
    ckSetText("");
  } else {
    ckSteps = [];
    ckSetText(row.text);
    $("ck-enter-toggle").checked = row.enter;
  }
  ckSetMods({});
  ckRenderSteps();
  ckShowPick(false);
}
for (const sect of CK_SECTIONS) {
  $("ck-actions").appendChild(el("h3", { class: "ck-sect" }, sect.title));
  for (const row of sect.rows) {
    const shown = row.steps ? row.steps.map(customStepName).join(" ") : row.text + (row.enter ? " ⏎" : "");
    const b = el("button", { type: "button", class: "list-row" },
      el("span", {}, row.name), el("span", { class: "ck-chord" }, shown));
    b.addEventListener("click", () => ckPickRow(row));
    $("ck-actions").appendChild(b);
  }
}
$("ck-actions").appendChild(el("p", { class: "row-hint" }, "ctrl+b is sent twice because tmux takes the first."));

// The soft keyboard lifts the sheet (its CSS reads --kb-inset); this scrolls
// the focused field's group into what is left above it: the well with the
// chip row, or the text field with its Enter after switch. On iOS the bar
// above the keys covers the sheet's last 50px, so the group clears that too.
function ckKeepInView() {
  const sheet = $("sheet-custom-key");
  const kb = parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--kb-inset")) || 0;
  const acc = kb > 0 && a2hsPlatform() === "ios";
  sheet.classList.toggle("kb-acc", acc);
  if (!sheet.classList.contains("show") || ckPickOpen()) return;
  const a = document.activeElement;
  const group = a === $("ck-type") ? [$("ck-sends-label"), $("ck-builder")]
    : a === $("ck-text") ? [$("ck-text").previousElementSibling, $("ck-enter-row").hidden ? $("ck-text") : $("ck-enter-row")]
    : a === $("ck-label") ? [$("ck-label").previousElementSibling, $("ck-label")]
    : null;
  if (!group || !kb) return;
  const s = sheet.getBoundingClientRect();
  const vv = window.visualViewport;
  const visBottom = Math.min(s.bottom, vv ? vv.offsetTop + vv.height : window.innerHeight) - (acc ? 50 : 0) - 8;
  const top = group[0].getBoundingClientRect().top;
  const bottom = group[1].getBoundingClientRect().bottom;
  let d = 0;
  if (bottom > visBottom) d = bottom - visBottom;
  if (top - d < s.top + 12) d = top - s.top - 12;
  if (d) sheet.scrollTop += d;
}
// After 25-keyboard-geometry.js has published the inset for the same event.
const ckKeepSoon = () => requestAnimationFrame(ckKeepInView);
if (window.visualViewport) {
  window.visualViewport.addEventListener("resize", ckKeepSoon);
  window.visualViewport.addEventListener("scroll", ckKeepSoon);
}
$("sheet-custom-key").addEventListener("focusin", () => { ckKeepSoon(); setTimeout(ckKeepInView, 350); });
$("sheet-custom-key").addEventListener("focusout", () => setTimeout(ckKeepInView, 350));
$("btn-ck-pick").addEventListener("click", () => {
  if (document.activeElement) document.activeElement.blur();
  ckShowPick(true);
});
$("btn-ck-pick-cancel").addEventListener("click", () => ckShowPick(false));
$("btn-ck-save").addEventListener("click", ckSave);
$("btn-ck-clear").addEventListener("click", () => ckStore(null));

// Once per device, the first time the terminal and its key bar are on screen
// for someone who has never opened the custom row: the bolt is ringed and a
// bubble over the terminal's bottom-right corner points down at it. Ends on
// the bolt (setCustomPanel), on the bubble, or after CK_CALLOUT_MS. It waits
// out an open sheet, and the wide layout has no bolt.
const CK_CALLOUT_MS = 10000;
function ckCalloutMaybe() {
  if (cfg.customKeysSeen || cfg.customKeysAnnounced || $("ck-callout")) return;
  if (!touchOnly() || isWideLayout()) return;
  const scr = $("screen-term");
  if (!scr.classList.contains("active") || $("sheet-scrim").classList.contains("show")) return;
  const bolt = $("keybar").querySelector(".k-custom");
  if (!bolt || !bolt.offsetWidth) return;
  cfg.customKeysAnnounced = true;
  const c = el("button", { type: "button", id: "ck-callout", "aria-label": "New: custom keys. Tap the bolt key to add your own." });
  c.innerHTML = 'New: custom keys. Tap <svg aria-hidden="true"><use href="#i-bolt"/></svg> to add your own.';
  c.addEventListener("click", ckCalloutEnd);
  scr.appendChild(c);
  bolt.classList.add("announce");
  ckCalloutPlace();
  c._timer = setTimeout(ckCalloutEnd, CK_CALLOUT_MS);
}
// Sits on the bottom edge of the terminal area, so it rides above whatever is
// between the terminal and the key bar (the composer strip, or the bar itself)
// as the keyboard moves them; the tail is over the bolt's centre.
function ckCalloutPlace() {
  const c = $("ck-callout"), bolt = $("keybar").querySelector(".k-custom");
  if (!c || !bolt) return;
  const s = $("screen-term").getBoundingClientRect();
  const h = $("term-host").getBoundingClientRect(), b = bolt.getBoundingClientRect();
  c.style.bottom = (s.bottom - h.bottom + 10) + "px";
  c.style.setProperty("--tail-r", Math.max(8, s.right - 8 - (b.left + b.width / 2) - 6) + "px");
}
function ckCalloutEnd() {
  const c = $("ck-callout");
  if (!c) return;
  clearTimeout(c._timer);
  c.remove();
  for (const b of document.querySelectorAll(".k-custom.announce")) b.classList.remove("announce");
}
new MutationObserver(ckCalloutMaybe).observe($("screen-term"), { attributes: true, attributeFilter: ["class"] });
new MutationObserver(ckCalloutMaybe).observe($("sheet-scrim"), { attributes: true, attributeFilter: ["class"] });
if (typeof ResizeObserver !== "undefined") new ResizeObserver(ckCalloutPlace).observe($("term-host"));
ckCalloutMaybe();
