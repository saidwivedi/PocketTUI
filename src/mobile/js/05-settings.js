// ============================================================
// Settings
// ============================================================
// One scrim serves every sheet, so closing means closing whichever is open.
const SHEET_IDS = ["sheet-settings", "sheet-new", "sheet-session",
                   "sheet-file-actions", "sheet-files-add", "sheet-confirm",
                   "sheet-prompt", "sheet-report", "sheet-usage", "sheet-conflict",
                   "sheet-custom-key", "sheet-sent"];
function showSheet(on, id="sheet-settings") {
  // The session list's computer switcher is a dropdown under this layer: a
  // sheet coming up over it has to take it down, or closing the sheet uncovers
  // a menu — and its scrim — that nobody left open on purpose. The chooser
  // inside the sheet goes the same way, so the sheet never comes back with a
  // panel hanging open over its fields.
  showProfileMenu(false);
  showProfilePick(false);
  // Closing the settings sheet ends the first-run voice step however it was
  // closed — Confirm, Cancel or the scrim. The device is paired by then, so
  // dismissing it is a real answer: keep the resolved engine unstored and let
  // it keep tracking the backend, which is what unset has always meant.
  if (voiceStep && !(on && id === "sheet-settings")) showVoiceStep(false);
  // Every transition but an asking sheet's own opening hides it, and a question
  // dismissed without an answer — the scrim tap, another sheet taking over — is
  // answered "no", or for the prompt, nothing typed. Both settle functions clear
  // their resolver before calling back in here, so this cannot loop.
  if (!(on && id === "sheet-confirm")) settleConfirm(false);
  if (!(on && id === "sheet-prompt")) settlePrompt(null);
  // The same rule for a debug log the turn-off question handed to the report
  // sheet: Send is the one way to keep it, and every other way out drops it.
  if (dbgRecHeld && !(on && id === "sheet-report")) dbgRecDiscard();
  for (const s of SHEET_IDS) $(s).classList.toggle("show", on && id === s);
  $("sheet-scrim").classList.toggle("show", on);
  syncFilesKeyOn();
}

// A hardware keyboard's Escape puts away whichever sheet is open, and it does
// it through showSheet(false) — the same one close the scrim tap uses, so a
// dismissed Settings saves nothing and an unanswered question still answers no
// rather than needing a teardown of its own. The scrim is the "a sheet is open"
// test because it is the one every sheet shares. A field inside the sheet
// holding focus is no reason to decline: the settings sheet is mostly fields,
// and putting the dialog away is what the key means in any of them.
// This claims the key ahead of the image viewer's and the file explorer's
// handlers — a sheet floats over both, and both already stand aside while the
// scrim is up — and with no sheet open it does nothing at all, because the
// terminal underneath is owed its Escape.
// On capture, and stopping the event there: xterm reads keydown off its hidden
// textarea and never consults defaultPrevented, so letting this one bubble
// would close the sheet and send an ESC into the shell in the same press.
// Immediate, unlike the viewer's: the other two Escape handlers are capture
// listeners on this same document, and stopPropagation() only keeps an event
// from the next node, not from the listeners beside it. Both of them stand
// aside while the scrim is up — but the scrim is down by the time they are
// asked, because the line above is what took it down, so the same press would
// close the sheet and jump out of the file explorer.
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  if (!$("sheet-scrim").classList.contains("show")) return;
  e.preventDefault();
  e.stopImmediatePropagation();
  // The first run's Escape is its cross: put away into the demo, not onto an
  // empty list.
  if (firstRunOpen()) closeFirstRun();
  // The new-session sheet's folder picker is a step inside it: Escape steps
  // back to the form. Its path field is a step inside that: Escape closes the
  // field first.
  else if ($("sheet-new").classList.contains("show") && newPickOpen() && newPathEditing()) {
    closeNewPathEdit(true);
  } else if ($("sheet-new").classList.contains("show") && newPickOpen()) closeNewPick();
  // The custom key sheet's action list steps back to its editor the same way.
  else if ($("sheet-custom-key").classList.contains("show") && ckPickOpen()) ckShowPick(false);
  // A file opened from the sent files is over their sheet, and goes first.
  else if (sentBack()) return;
  else showSheet(false);
}, true);

// Turn what someone actually types ("my-host", "my-host:5560/pockettui",
// "https://my-host/pockettui/") into a URL the app can use.
function normalizeBackend(url, port) {
  let u = (url || "").trim();
  if (!u) return "";
  if (!/^https?:\/\//i.test(u)) u = "https://" + u;
  u = u.replace(/\/+$/, "");
  const p = (port || "").trim();
  if (p) {
    // Only add a port if the authority does not already carry one AND the
    // address has no path. A path like /pockettui is a reverse-proxy route on
    // 443; gluing a leftover backend port onto it builds a URL nothing answers
    // on — the port field is for bare hosts only.
    const m = u.match(/^(https?:\/\/)([^/]+)(.*)$/i);
    if (m && !/:\d+$/.test(m[2]) && !m[3]) u = m[1] + m[2] + ":" + p;
  }
  return u;
}

// Split a stored URL back into the two fields for editing.
function backendParts(v) {
  const m = (v || "").match(/^(https?:\/\/)([^/]+?)(?::(\d+))?(\/.*)?$/i);
  if (!m) return { url: v || "", port: "" };
  return { url: m[1] + m[2] + (m[4] || ""), port: m[3] || "" };
}

// Accepts the code typed with or without the dash, any case, with stray
// whitespace — normalizes down to the bare 10-char canonical form. 0 and 1 are
// mapped to O and I: the alphabet excludes them for being look-alikes, so a
// typed 0 can only ever mean the letter O read off a screen.
function normalizeToken(v) {
  return (v || "").toUpperCase().replace(/[\s-]/g, "")
    .replace(/0/g, "O").replace(/1/g, "I");
}

// True for exactly 10 base32 chars — the alphabet excludes 0/1/8/9 so those
// never pass even if someone's autocorrect or a look-alike keyboard slips one in.
function isValidToken(v) {
  return /^[A-Z2-7]{10}$/.test(v);
}

// Re-groups a canonical 10-char token as XXXXX-XXXXX for display in the field.
function formatTokenDisplay(v) {
  const t = normalizeToken(v);
  return t.length > 5 ? t.slice(0, 5) + "-" + t.slice(5) : t;
}

let setupMode = false;
// Set once the first run has been closed from its cross: the device is still
// unpaired, and until it is paired the list is the demo's rather than the sheet
// again. In memory only, so a reload with no pairing asks again.
let setupDismissed = false;

// The first run on screen, either of its steps, and not yet its voice step —
// the device is paired by then and the cross has gone with the setup class.
function firstRunOpen() {
  return setupMode && $("sheet-settings").classList.contains("show")
    && $("sheet-settings").classList.contains("setup");
}

// Puts the first run away without storing anything, and shows the demo's list
// in its place (renderDemoSessions, 06-session-list.js).
function closeFirstRun() {
  setupMode = false;
  setupDismissed = true;
  showSheet(false);
  loadSessions();
}
// True between a first-run save and its Confirm: the sheet is still open, but
// on the voice step rather than the address one.
let voiceStep = false;

// Which section the sheet comes back to. Held for the session rather than
// stored: a tab is where the user was a moment ago, not a preference, and a
// fresh load has no reason to open anywhere but the connection.
const SETTINGS_TABS = ["connection", "dictation", "appearance", "keys", "about"];
let settingsTab = "connection";

function selectSettingsTab(name) {
  if (SETTINGS_TABS.indexOf(name) < 0) name = "connection";
  settingsTab = name;
  for (const t of SETTINGS_TABS) {
    const on = t === name;
    $("tab-" + t).setAttribute("aria-selected", on ? "true" : "false");
    $("panel-" + t).hidden = !on;
  }
  // The Keys panel's two steppers show live sizes — a pinch on the terminal
  // moves one of them — so they are painted as the panel is shown. Here rather
  // than beside the other paints in openSettings(): a tab is also switched to
  // with the sheet already up.
  if (name === "keys") syncShortcuts();
  // Same reason: the header's theme button can have moved the chrome since the
  // last look, and the Paper row previews whatever it resolves to now.
  if (name === "appearance") syncAppearance();
  // And the same again for the browser group: what the computer has to stream a
  // tab from is asked when the section is looked at rather than at boot
  // (browserSyncSetting, 42-browser.js).
  if (name === "connection") browserSyncSetting();
}
$("settings-tabs").addEventListener("click", (e) => {
  const tab = e.target && e.target.closest("[role=tab]");
  if (!tab) return;
  selectSettingsTab(tab.dataset.tab);
});

// Which half of the first run is showing: 1 is the command to run on the
// computer, 2 the address and code that command printed. Nothing is stored, the
// same way the tab above is not: a step is where someone is in this visit, and
// a reload has no reason to resume half-way through a setup.
// Called on every open, including the ordinary ones, because step 2 with no
// first run is exactly what a normal Settings sheet is.
function showSetupStep(step) {
  const onRun = setupMode && step === 1;
  $("sheet-settings").classList.toggle("setup-run", onRun);
  // Each step is one question, so the title asks it. Past the first run the
  // sheet is named for what it is.
  $("sheet-title").textContent = !setupMode ? "Settings"
    : onRun ? "Run this on your computer" : "Enter what the installer printed";
  $("sheet-install").classList.toggle("show", onRun);
  $("sheet-faq").classList.toggle("show", onRun);
  // The reminder rides step two of a first run only, and only where it is
  // actionable: a phone browser tab that is not already the installed app.
  const plat = setupMode && step === 2 ? a2hsPlatform() : null;
  const showA2hs = !!plat && !a2hsInstalled();
  if (showA2hs) {
    $("sheet-a2hs-text").textContent = plat === "ios"
      ? "Reminder: add PocketTUI to your Home Screen for full screen. Tap Share, then Add to Home Screen."
      : "Reminder: add PocketTUI to your home screen for full screen. Tap the browser menu, then Add to Home screen.";
  }
  $("sheet-a2hs").hidden = !showA2hs;
}

function openSettings(firstRun, tab) {
  if (!firstRun) usageCount("settings");
  setupMode = !!firstRun;
  // The Connection tab edits one computer, and opening the sheet is always
  // about the one the app is talking to — the blank fields are a row in the
  // chooser above them ("Add another computer…"), not a state the sheet can
  // open in.
  addingProfile = false;
  fillConnectionFields(activeProfile());
  syncProfilePick();
  $("backend-devname").value = cfg.devname;
  syncVoicePicker();
  // Lazy, like the mic key's own use of it: the sheet is the other place the
  // answer matters, and asking on open is what makes a fresh setup_voice.sh run
  // show up without a reload.
  fetchVoiceStatus(true).then(syncVoicePicker);
  refreshLearned();
  $("dbg-toggle").checked = cfg.debug;
  syncUsageRows();
  syncReportEntry();
  // Same lazy reason as voice status above: an update run on the computer while
  // this app sat in the background should show up the next time the sheet is
  // opened, without a reload.
  syncVersionRow();
  fetchServerVersion();
  $("alt-toggle").checked = cfg.altKeyOn;
  // First run has nothing to go back to, so there is no cancelling out of it.
  $("btn-settings-cancel").style.display = firstRun ? "none" : "";
  // Nothing to forget on a first run, and nothing to forget if the backend was
  // baked in at build time and no code has been entered yet.
  $("btn-settings-forget").classList.toggle("show", !firstRun && !!(cfg.backend || cfg.token));
  $("sheet-settings").classList.toggle("setup", !!firstRun);
  // A same-origin shell was served by the backend it is about to talk to, so
  // the address fields have nothing to ask: the first run is the pairing code
  // and nothing else.
  $("sheet-settings").classList.toggle("setup-same-origin", !!firstRun && SAME_ORIGIN);
  // Where the first run starts. The install command is only worth a screen of
  // its own to someone who has nothing: a scanned pairing link arrives with both
  // halves, and an address baked in at build time could only have come off a
  // computer already running the backend, a same-origin shell most of all since
  // that backend is what served this page. Any of those and the install has
  // evidently happened, so the sheet opens on what is still missing.
  const installEvident = SAME_ORIGIN || !!cfg.backend || !!cfg.token;
  showSetupStep(firstRun && !installEvident ? 1 : 2);
  // One QR per visit to the sheet: it is drawn from things that only change
  // while the sheet is closed.
  pairQrAsked = false;
  // A first run is one question — which computer — and the step after it is the
  // dictation one, so those are the only two tabs offered. The rest are about a
  // session there is not one of yet.
  $("tab-appearance").hidden = !!firstRun;
  $("tab-keys").hidden = !!firstRun;
  $("tab-about").hidden = !!firstRun;
  // A caller may name the tab it is sending the user to (the rail's Update
  // pill wants the version block on About); a first run always starts where
  // its only unanswered question is.
  selectSettingsTab(firstRun ? "connection" : (tab || settingsTab));
  // The voice step is something a save opens, never something the sheet opens
  // with: until the code is entered there is nothing to confirm.
  showVoiceStep(false);
  showSheet(true);
  // After the sheet is up, since the QR is only drawn for a sheet someone is
  // actually looking at.
  syncPairCard();
}

// The blob: URL the QR image is showing, kept only so the previous one can be
// released before the next is made.
let pairQrURL = null;
let pairQrAsked = false;

// Pairing a second device from a device that is already paired. This one holds
// the code, so the computer can draw the same QR the installer printed and
// nobody has to walk back to it. Shown only on a shell that has something to
// hand on — not the demo, not a first run, and not against a server too old to
// draw one, which is why the strict form of the capability question is the
// right one here.
function syncPairCard() {
  const card = $("sheet-pair");
  const on = !setupMode && !demoMode && !needsSetup() && hasCapStrict("pair_qr");
  card.hidden = !on;
  // Drawn once per open, and only for a sheet that is up: a QR nobody has asked
  // to see is a round trip and a copy of the pairing code for nothing.
  if (!on || pairQrAsked || !$("sheet-settings").classList.contains("show")) return;
  pairQrAsked = true;
  $("pair-code").textContent = formatTokenDisplay(cfg.token);
  $("pair-address").textContent = cfg.backend || (location.origin + BASE);
  // The address the other device will type. https is what the sheet's field
  // assumes, so it comes off; a plain-http backend is the case that has to keep
  // its scheme. A shell the backend serves itself passes no address at all —
  // the scanned page is already the right origin.
  const a = cfg.backend
    ? cfg.backend.replace(/^https:\/\//i, "").replace(/\/+$/, "")
    : "";
  // The code is not in this URL: the server puts its own token into the payload
  // it draws, so nothing secret rides in a query string.
  let url = apiURL("api/pair_qr.svg?base="
    + encodeURIComponent(location.origin + location.pathname));
  if (a) url += "&a=" + encodeURIComponent(a);
  fetch(url, { cache: "no-store", headers: authHeaders() })
    .then((r) => {
      if (!r.ok) throw new Error("pair_qr " + r.status);
      return r.blob();
    })
    .then((b) => {
      if (pairQrURL) URL.revokeObjectURL(pairQrURL);
      pairQrURL = URL.createObjectURL(b);
      $("pair-qr").src = pairQrURL;
      $("pair-qr").hidden = false;
    })
    .catch((e) => {
      // No QR means no card: the code and address are already in the fields
      // above, so a half-drawn block would only be something else to explain.
      dbg("pair qr failed:", e);
      card.hidden = true;
    });
}

// The QR on screen is one computer's pairing code drawn by that computer, so a
// switch to another one drops it rather than leaving the wrong machine's code
// up until the card is next opened.
function pairResetForProfile() {
  pairQrAsked = false;
  if (pairQrURL) { URL.revokeObjectURL(pairQrURL); pairQrURL = null; }
  $("pair-qr").hidden = true;
  $("sheet-pair").hidden = true;
}

// The first-run voice step: on or off. Off is also what every ordinary visit to
// Settings looks like, so this is what returns the sheet to normal.
function showVoiceStep(on) {
  voiceStep = on;
  // Confirm stands where Save was: the address is stored by the time this step
  // opens, so leaving both would offer a button with nothing left to commit.
  $("btn-settings-save").hidden = on;
  $("btn-voice-confirm").hidden = !on;
  $("btn-voice-confirm").classList.toggle("primary", on);
  if (on) syncVoiceConfirm();
}

// Puts the step in front of the user: its own tab, from the top. The sheet was
// left scrolled down the connection fields, and a panel swapped in under a
// scrolled sheet starts part-way through itself.
function revealVoiceStep() {
  selectSettingsTab("dictation");
  $("sheet-settings").scrollTop = 0;
}

// Confirm commits whatever the picker is showing, so it is only inert while the
// picker is showing nothing — which the auto-resolved pre-selection means is
// nearly never. It stays a real tap rather than a formality: the engine it
// confirms is one the user has now actually seen.
function syncVoiceConfirm() {
  const sel = $("voice-engine").querySelector("input:checked");
  $("btn-voice-confirm").disabled = !sel;
}

// The address was reachable but the code was wrong — send them straight back
// to re-enter it rather than showing the generic can't-connect toast.
function rejectToken(hint) {
  noteActiveVerdict("auth");
  // With the sheet already open the user is where a rejection would send them,
  // and re-opening would rewrite every field from stored cfg — wiping a code
  // they are part-way through typing over a stale token's 401. Leave it alone.
  // The voice step is the exception: a Save just sent the code, so its 401 is
  // an answer about what was entered and has to reach the user.
  if ($("sheet-settings").classList.contains("show") && !voiceStep) return;
  openSettings(needsSetup());
  selectSettingsTab("connection");
  $("backend-token").value = "";
  $("backend-token").focus();
  // The server's own reason when it sent one: which code it wanted, or that
  // this device has simply guessed too often. Given longer to read.
  toast(hint || "Pairing code rejected", hint ? 3500 : 1800);
}

$("btn-settings").addEventListener("click", () => openSettings(false));
// "I ran it" is the user's answer, not a check: nothing on this device can see
// the computer yet, and the address they are about to type is what will prove
// it either way. Back for the case that answer was optimistic.
$("btn-setup-ran").addEventListener("click", () => showSetupStep(2));
$("btn-setup-back").addEventListener("click", () => showSetupStep(1));
$("btn-setup-close").addEventListener("click", closeFirstRun);
// Step one is three commands now, and each Copy takes the one beside it: the
// button names its own code rather than the handler knowing the list.
$("sheet-install").addEventListener("click", (e) => {
  const btn = e.target && e.target.closest("button[data-copy]");
  if (!btn) return;
  const cmd = $(btn.dataset.copy).textContent;
  if (!navigator.clipboard || !navigator.clipboard.writeText) {
    toast("Clipboard unavailable");
    return;
  }
  navigator.clipboard.writeText(cmd)
    .then(() => toast("Command copied"))
    .catch(() => toast("Clipboard blocked"));
});
// Drops the stored address and pairing code, so this device is no longer paired
// with that computer. The device name stays: it names this device, not the
// computer, and keeping it means re-pairing lands on the same view session.
// This one forgets the computer the sheet is about; a chooser row's trash does
// the same to any of them, through the same function (40-profiles.js).
$("btn-settings-forget").addEventListener("click", () => forgetProfile(activeProfileId()));
$("btn-settings-cancel").addEventListener("click", () => showSheet(false));
$("sheet-scrim").addEventListener("click", () => {
  if (!setupMode) showSheet(false);   // the setup sheet is not dismissible
});
$("btn-settings-save").addEventListener("click", () => {
  const v = normalizeBackend($("backend-url").value, $("backend-port").value);
  // A computer being added is a pairing like the first one, so it is held to
  // the same two answers: an address with nothing at it, or no code, would save
  // a machine this device could never reach. The exception is a first run on a
  // shell the backend served itself, where the address is known by being this
  // origin and an empty field is the right answer — a second computer added
  // from that same shell is still somewhere else, so it is asked for as usual.
  if (((setupMode && !SAME_ORIGIN) || addingProfile) && !v) {
    toast("Enter your computer address"); return;
  }
  const tok = normalizeToken($("backend-token").value);
  if ((setupMode || addingProfile) && !isValidToken(tok)) {
    toast("Enter the 10-character pairing code"); return;
  }
  const name = profileNameField();
  // Asked before the write, because the write is what makes it false.
  const wasUnpaired = needsSetup();
  // Also asked before the write: a re-pair onto a different backend/token needs
  // the same voice step as a first pairing, even though wasUnpaired is false.
  // A computer being added is a new pairing by definition.
  const adding = addingProfile;
  const backendChanged = cfg.backend !== v;
  const credsChanged = adding || backendChanged || cfg.token !== tok;
  // The name the field was showing when this Save started — which for a
  // computer nobody has renamed is one the app worked out for itself, from the
  // server's hostname or from the address. Only a value the user actually
  // changed is stored as a rename; leaving the field alone stores nothing, so a
  // computer still named after its address can take its own name the moment an
  // older server is updated and starts reporting one.
  const nameWas = profileLabel(activeProfile());
  if (adding) {
    // The computer just added is the one the app talks to from here: saving it
    // is the switch, which is what makes its sessions the list underneath, and
    // the switch is also what loads them — so the reload at the foot of this
    // handler is the other path's.
    addingProfile = false;
    switchProfile(addProfile({ name: name, backend: v, token: tok }).id, true);
  } else {
    cfg.backend = v;
    cfg.token = tok;
    // The active profile is whatever the two writes above landed in — on a
    // first run that is the profile they just created.
    if (activeProfileId()) {
      const patch = {};
      if (name !== nameWas) patch.name = name;
      // A profile pointed at a different address is pointed at a different
      // computer: the name the last one gave is not this one's, and the fetch
      // below is what asks the new one for its own.
      if (backendChanged) patch.host = "";
      updateProfile(activeProfileId(), patch);
    }
    syncProfileUI();
    // A computer that was just paired, or re-pointed somewhere else, is one
    // this app has never asked anything of — and its answer carries the name
    // an unnamed profile takes (learnProfileHost, 36-server-version.js).
    if (credsChanged) fetchServerVersion();
  }
  // Cleaning can empty the field outright ("!!!"), which would leave this device
  // unnamed — keep the previous name in that case rather than writing a blank.
  const dev = cleanDevName($("backend-devname").value);
  if (dev) cfg.devname = dev;
  setupMode = false;
  // A save that paired this device, or re-paired it onto a different backend or
  // token, stays open on the voice step. A new backend's engines are unknown
  // even if this device was already paired to some other install, so the choice
  // is re-asked; everything the picker knows was learned before there were
  // credentials to ask with, so the status is re-fetched from scratch rather
  // than reused.
  const pairing = (wasUnpaired || credsChanged) && !needsSetup();
  if (pairing) {
    $("sheet-settings").classList.remove("setup");
    // The tab strip names the step now, so the title goes back to naming the
    // sheet.
    $("sheet-title").textContent = "Settings";
    $("btn-settings-cancel").style.display = "";
    showVoiceStep(true);
    syncVoicePicker();
    revealVoiceStep();
    fetchVoiceStatus(true).then(() => {
      syncVoicePicker();
      syncVoiceConfirm();
      // Again once the answer is in: the notes that appear and disappear with it
      // change the section's height, and the first scroll aimed at the old one.
      revealVoiceStep();
    });
  } else {
    showSheet(false);
  }
  // The first pairing ends the demo: whatever it had open was invented, and the
  // list loaded below is this computer's. It also settles the theme the first
  // run was shown in (keepLightAfterPairing, 04-theme.js).
  if (wasUnpaired && !needsSetup()) {
    leaveDemo();
    keepLightAfterPairing();
  }
  // Reload against the new backend so a bad URL surfaces straight away. Not
  // awaited either way: the list is being built behind the voice step, and is
  // there the moment it closes. Probe first: an address that was typed a
  // moment ago is exactly the one worth naming the failure of.
  if (!adding) loadSessionsAfterProbe();
});
// Ends the first-run voice step. The tap is the choice — including the one the
// picker had already resolved on the user's behalf, which is written here so an
// engine confirmed during setup is stored exactly like one picked later from
// Settings, rather than left unset and re-resolved on every reload.
$("btn-voice-confirm").addEventListener("click", () => {
  const sel = $("voice-engine").querySelector("input:checked");
  if (!sel) return;
  if (cfg.voiceEngine !== sel.value) cfg.voiceEngine = sel.value;
  showVoiceStep(false);
  showSheet(false);
  // The device has just been paired: the one moment worth asking, with nothing
  // else on screen.
  usageAskIfDue("pairing");
});
// Paints the picker from the stored choice and whatever the backend last said.
// Called twice per open — once from what is already known so the sheet is never
// blank, once when the status fetch lands.
function syncVoicePicker() {
  const rows = {
    parakeet: $("voice-row-parakeet"),
    whisper: $("voice-row-whisper"),
  };
  // No status is not the same as "not installed": an unreachable computer has
  // told us nothing. Both read as unavailable either way — there is nothing to
  // send audio to — but the note says which it is.
  const reachable = !!voiceStatus && !demoMode;
  // And "not paired yet" is a third thing again. On a first run there is no
  // computer to have been asked, so "not installed" and "unreachable" are both
  // claims about a machine we have never spoken to — and the user, reading
  // them, concludes their setup is broken before it has begun. The demo is left
  // on the unreachable wording: it genuinely has a backend it cannot use.
  const unpaired = !demoMode && needsSetup();
  for (const name of ["parakeet", "whisper"]) {
    const row = rows[name];
    const input = row.querySelector("input");
    const ok = reachable && voiceStatus.engines[name];
    row.classList.toggle("off", !ok);
    // Disabled rather than merely dimmed, except where it is the current choice:
    // an engine the user picked and the computer has since lost still has to
    // show as picked, or the sheet reads as having silently changed the setting
    // — which is exactly what the session fallback deliberately does not do.
    input.disabled = !ok && cfg.voiceEngine !== name;
    row.querySelector(".note").textContent = ok ? ""
      : unpaired ? "pair with your computer first"
      : reachable ? "not installed — run setup_voice.sh"
      : "computer unreachable";
  }
  // The stored choice when there is one, resolved otherwise: an unset device
  // shows the answer it is actually using rather than nothing selected at all.
  // Said out loud on the row too, because a selected radio with no explanation
  // reads as something the user chose and forgot rather than something the
  // computer answered — and the whole point of the unset state is that it
  // tracks the backend.
  const auto = !cfg.voiceEngine;
  const sel = cfg.voiceEngine || settledVoiceEngine();
  // Which row, if any, the session has given up on. The engine is still the
  // user's choice and still shows as picked — the fallback deliberately does not
  // write itself back — so without a word here the sheet agrees with a setting
  // the session is quietly ignoring. Named on its own row rather than announced
  // at the top, because the row is where the retry is: picking it again is what
  // clears the latch, which is why the note says to tap rather than to reload.
  const latched = voiceLatchVisible() ? configuredVoiceEngine() : "";
  for (const input of $("voice-engine").querySelectorAll("input")) {
    const on = input.value === sel;
    input.checked = on;
    const note = input.parentNode.querySelector(".note");
    const hint = input.value === "phone" ? "the keyboard's own mic" : note.textContent;
    note.textContent = on && auto ? (hint ? hint + " · auto" : "auto") : hint;
    // Outranks the hint it replaces: "not installed" and the rest describe the
    // engine at rest, and this one describes what is happening to it right now.
    const failed = input.value === latched;
    if (failed) note.textContent = "failed this session — using phone dictation; tap to retry";
    input.parentNode.classList.toggle("failed", failed);
  }
}

// Applies on the tap rather than on Save, for the same reason as the debug
// switch below: it is reached for when the current voice path is getting in the
// way, and Cancel must not put it back. Changing it mid-capture stops the
// recording outright — a microphone still running for the engine just switched
// away from would be the choice not having taken.
//
// Shared by both listeners below so they can never drift: a click and a change
// on the same tap must resolve to exactly the same state.
function applyVoicePick(v) {
  if (v !== "phone" && v !== "parakeet" && v !== "whisper") return;
  cfg.voiceEngine = v;
  // An explicit choice clears the session's fallback: the user is answering the
  // failure that set it, and the next tap must honour what they picked rather
  // than the verdict it replaced. Same for the not-installed cache, which the
  // next tap's probe re-establishes if it was right.
  voiceForcedPhone = false;
  recVoiceChecked = false;
  recVoiceNotSetup = false;
  stopListening();
  cancelRecording();
  // cancelRecording() already resyncs through recClearUI(); a change made with
  // nothing running is the case that needs telling.
  recSyncMic();
  // The picked row is now the stored one, so the auto hint has to come off it.
  syncVoicePicker();
  if (voiceStep) syncVoiceConfirm();
}
// click always fires on a tap; change only fires when the tap actually
// changed which radio is checked. A tap on a radio not already checked
// therefore fires both, in that order — the flag lets change recognize its
// own click and skip re-applying what click just applied.
let voicePickerClickedValue = null;
$("voice-engine").addEventListener("click", (e) => {
  const input = e.target && e.target.closest("input");
  if (!input || !$("voice-engine").contains(input)) return;
  voicePickerClickedValue = input.value;
  applyVoicePick(input.value);
});
$("voice-engine").addEventListener("change", (e) => {
  const v = e.target && e.target.value;
  if (v === voicePickerClickedValue) { voicePickerClickedValue = null; return; }
  applyVoicePick(v);
});
// Applies on the tap rather than on Save: the reason to reach for it is that
// something is already going wrong, and Cancel must not be able to lose it.
// Turning it off is also where the recording is offered to support, since the
// log is only worth anything to someone who is not holding the phone.
$("dbg-toggle").addEventListener("change", (e) => {
  cfg.debug = e.target.checked;
  setDebug(e.target.checked, true);
  if (!e.target.checked) offerDebugLog();
});
// The usage switches apply on the tap too: an off that waited for Save could
// still send the summary of the visit it was turned off in. The returning-user
// box only means something while statistics are on, so it follows the first.
function syncUsageRows() {
  $("usage-toggle").checked = !cfg.usageOff;
  $("usage-id-toggle").checked = !!cfg.usageId;
  $("usage-id-toggle").disabled = cfg.usageOff;
  syncConsoleRow();
}
$("usage-toggle").addEventListener("change", (e) => {
  usageSetOff(!e.target.checked);
  syncUsageRows();
});
$("usage-id-toggle").addEventListener("change", (e) => {
  if (e.target.checked) usageGrant(); else usageRevoke();
  syncUsageRows();
});
// Applies on the tap, same as the switches above: the key it adds or drops is
// this sheet's scrim sitting over the key bar, so nothing can be mid-press
// underneath when the rebuild lands.
$("alt-toggle").addEventListener("change", (e) => {
  cfg.altKeyOn = e.target.checked;
  buildKeybar();
});
// Applies on the tap like the two above, and reaches only the tabs opened after
// it: a page being read is not something a preference should re-fetch under the
// reader, and the key on the address row is how a tab already open changes mode
// (42-browser.js).
$("browser-stream-toggle").addEventListener("change", (e) => {
  cfg.browserStreamAll = e.target.checked;
});
// The destructive one in that group: the streamed browser's profile on the
// computer, deleted. Asked first, because every login in it goes — and the panes
// have to give up their pages before the computer will do it, which is what
// browserClearProfile (42-browser.js) arranges.
$("btn-browser-clear").addEventListener("click", async () => {
  const yes = await appConfirm(desktopBrowserOn()
    ? "Every cookie and login this app's browser is holding is deleted."
    : "Every cookie and login the computer's browser is holding is deleted.",
    { title: "Clear browser logins?", confirmLabel: "Clear" });
  if (yes) browserClearProfile();
});
// Fetches and paints the learned-corrections list. Hidden outright rather than
// shown empty on a demo/unpaired session or a failed fetch, since none of those
// says anything true about a store on a real machine — an empty list there
// would read as "nothing learned" when the honest answer is "couldn't ask."
async function refreshLearned() {
  const section = $("learned-section");
  if (demoMode || needsSetup()) { section.classList.remove("show"); return; }
  let entries;
  try {
    const r = await fetch(apiURL("api/learned"), { cache: "no-store", headers: authHeaders() });
    if (!r.ok) throw new Error("HTTP " + r.status);
    entries = (await r.json()).entries || [];
  } catch (e) {
    section.classList.remove("show");
    return;
  }
  section.classList.add("show");
  renderLearned(entries);
}

function renderLearned(entries) {
  const rows = $("learned-rows");
  rows.innerHTML = "";
  $("learned-empty").classList.toggle("show", entries.length === 0);
  $("btn-learned-clear").classList.toggle("show", entries.length > 0);
  for (const e of entries) {
    const row = document.createElement("div");
    row.className = "list-row" + (e.promoted ? "" : " dim");
    const text = document.createElement("span");
    text.className = "list-row-text";
    text.textContent = e.wrong + " → " + e.right + " ×" + e.count;
    const del = document.createElement("button");
    del.type = "button";
    del.className = "list-row-del";
    del.setAttribute("aria-label", "Remove");
    del.textContent = "✕";
    del.addEventListener("click", () => deleteLearned(e.wrong, e.right));
    row.appendChild(text);
    row.appendChild(del);
    rows.appendChild(row);
  }
}

async function deleteLearned(wrong, right) {
  try {
    await fetch(apiURL("api/learned_delete"), {
      method: "POST",
      headers: authHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({ wrong: wrong, right: right }),
    });
  } catch (e) { /* the row is refetched either way; a stale one just persists */ }
  refreshLearned();
}

$("btn-learned-clear").addEventListener("click", async () => {
  if (!confirm("Clear every learned correction?")) return;
  try {
    await fetch(apiURL("api/learned_delete"), {
      method: "POST",
      headers: authHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({ all: true }),
    });
  } catch (e) { /* the row is refetched either way; a stale one just persists */ }
  refreshLearned();
});
// A pasted whole code replaces the field rather than merging with it: the input
// handler below appends and truncates to 10, so pasting over a couple of typed
// characters would keep those and lose the tail of the real code.
$("backend-token").addEventListener("paste", (e) => {
  const pasted = (e.clipboardData || window.clipboardData);
  if (!pasted) return;
  const raw = normalizeToken(pasted.getData("text"));
  if (!isValidToken(raw)) return;   // partial or junk: let the input handler have it
  e.preventDefault();
  const input = e.target;
  input.value = formatTokenDisplay(raw);
  input.setSelectionRange(input.value.length, input.value.length);
});
$("backend-token").addEventListener("input", (e) => {
  const input = e.target;
  // 0→O and 1→I before filtering: the code on screen has no zeros or ones, so
  // typing one means the user read a look-alike letter — swallowing it made the
  // field appear stuck. One mapper for both counts keeps the caret math honest.
  const keep = (s) => s.toUpperCase().replace(/0/g, "O").replace(/1/g, "I")
    .replace(/[^A-Z2-7]/g, "");
  const rawBefore = keep(input.value.slice(0, input.selectionStart)).length;
  const raw = keep(input.value).slice(0, 10);
  const formatted = raw.length > 5 ? raw.slice(0, 5) + "-" + raw.slice(5) : raw;
  input.value = formatted;
  let pos = rawBefore;
  if (rawBefore > 5) pos += 1;   // account for the dash now sitting before the caret
  input.setSelectionRange(pos, pos);
});

