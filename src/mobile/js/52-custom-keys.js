// ============================================================
// Custom key editor
// ============================================================
// The sheet a custom slot opens on a hold, or on a tap while it is empty
// (customSlotButton, 17-key-bar.js). One slot at a time, addressed by row and
// index; nothing is stored until Save or Clear.

// The Claude Code chords the action list offers: full name, steps, the label
// a pick fills in. Background is ctrl+b twice because tmux, whose prefix is
// ctrl+b, takes the first and passes the second through.
const CK_ACTIONS = [
  ["Send now", [{ k: "x", ctrl: true }, { k: "s", ctrl: true }], "Send"],
  ["Background", [{ k: "b", ctrl: true }, { k: "b", ctrl: true }], "Bkgd"],
  ["Mode", [{ k: "tab", shift: true }], "Mode"],
  ["Transcript", [{ k: "o", ctrl: true }], "Trans"],
  ["Tasks", [{ k: "t", ctrl: true }], "Tasks"],
  ["Rewind", [{ k: "esc" }, { k: "esc" }], "Rwnd"],
  ["Model", [{ k: "p", alt: true }], "Model"],
  ["Thinking", [{ k: "t", alt: true }], "Think"],
  ["Stash draft", [{ k: "s", ctrl: true }], "Stash"],
  ["Stop agents", [{ k: "x", ctrl: true }, { k: "k", ctrl: true }], "Stop"],
  ["External editor", [{ k: "g", ctrl: true }], "Edit"],
];

let ckRow = 0, ckIdx = 0;
let ckSteps = [];
const ckMods = { ctrl: false, alt: false, shift: false };

function ckPickOpen() { return !$("ck-pick").hidden; }
function ckShowPick(on) {
  $("ck-form").hidden = on;
  $("ck-pick").hidden = !on;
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
}

function ckSetTextMode(on) {
  $("ck-text-toggle").checked = on;
  $("ck-keys-block").hidden = on;
  $("ck-text-block").hidden = !on;
}

function openCustomKeyEditor(r, j) {
  ckRow = r; ckIdx = j;
  const s = cfg.customKeys[r][j];
  $("ck-label").value = s ? s.label : "";
  ckSteps = s && s.steps ? s.steps.map(t => ({ ...t })) : [];
  $("ck-text").value = s && s.text ? s.text : "";
  $("ck-enter-toggle").checked = s && s.text ? s.enter : true;
  ckSetTextMode(!!(s && s.text));
  ckSetMods({});
  ckRenderSteps();
  ckShowPick(false);
  showSheet(true, "sheet-custom-key");
}

function ckSave() {
  const label = $("ck-label").value.trim();
  if (!label) { toast("Give the key a label"); return; }
  if (label.length > CUSTOM_LABEL_MAX) { toast("Label: " + CUSTOM_LABEL_MAX + " characters at most"); return; }
  let slot;
  if ($("ck-text-toggle").checked) {
    const text = $("ck-text").value;
    if (!text) { toast("Type the text to send"); return; }
    slot = { label, text, enter: $("ck-enter-toggle").checked };
  } else {
    if (!ckSteps.length) { toast("Add a key to send"); return; }
    slot = { label, steps: ckSteps };
  }
  ckStore(slot);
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
$("ck-text-toggle").addEventListener("change", (e) => ckSetTextMode(e.target.checked));

for (const [name, steps, label] of CK_ACTIONS) {
  const row = el("button", { type: "button", class: "list-row" },
    el("span", {}, name), el("span", { class: "ck-chord" }, steps.map(customStepName).join(" ")));
  row.addEventListener("click", () => {
    $("ck-label").value = label;
    ckSteps = steps.map(t => ({ k: t.k, ctrl: !!t.ctrl, alt: !!t.alt, shift: !!t.shift }));
    ckSetTextMode(false);
    ckSetMods({});
    ckRenderSteps();
    ckShowPick(false);
  });
  $("ck-actions").appendChild(row);
}
$("btn-ck-pick").addEventListener("click", () => {
  if (document.activeElement) document.activeElement.blur();
  ckShowPick(true);
});
$("btn-ck-pick-cancel").addEventListener("click", () => ckShowPick(false));
$("btn-ck-save").addEventListener("click", ckSave);
$("btn-ck-clear").addEventListener("click", () => ckStore(null));
