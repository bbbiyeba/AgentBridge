const turnBadge = document.getElementById("turn-badge");
const taskRow = document.getElementById("task-row");
const taskText = document.getElementById("task-text");
const editTaskBtn = document.getElementById("edit-task");
const taskEdit = document.getElementById("task-edit");
const taskInput = document.getElementById("task-input");
const cancelTaskBtn = document.getElementById("cancel-task");
const saveTaskBtn = document.getElementById("save-task");
const taskSavedNote = document.getElementById("task-saved");
const timeline = document.getElementById("timeline");
const threadScroll = document.getElementById("thread-scroll");
const turnStatus = document.getElementById("turn-status");

let turnInFlight = false;
let pollFailed = false;

// Every API call goes through here so failures are reported the same way:
// a non-2xx status, an {ok:false} body, a network error, or a non-JSON
// reply (e.g. the platform's HTML 504 page when a request runs too long)
// all come back as {ok:false, error}, never as a thrown SyntaxError or a
// silently ignored response.
async function api(url, options = {}) {
  let res;
  try {
    res = await fetch(url, options);
  } catch (e) {
    return { ok: false, error: "couldn't reach the server" };
  }
  let data = null;
  try {
    data = await res.json();
  } catch (e) {
    const hint = res.status === 504 ? " (the request took too long)" : "";
    return { ok: false, error: `server returned HTTP ${res.status} instead of data${hint}` };
  }
  if (!res.ok || !data || data.ok === false) {
    return { ok: false, error: (data && data.error) || `server returned HTTP ${res.status}` };
  }
  return { ok: true, ...data };
}

function postJson(url, body) {
  return api(url, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body) });
}

function flash(el, text, isError = false, ms = 2200) {
  el.textContent = text;
  el.classList.toggle("err", isError);
  el.classList.add("show");
  setTimeout(() => el.classList.remove("show"), isError ? ms * 3 : ms);
}

function escapeHtml(s) {
  // String(): ledger fields come from AI output, so never assume their type.
  const text = s !== null && typeof s === "object" ? JSON.stringify(s) : String(s ?? "");
  return text
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

// ---- side panels ----
const scrim = document.getElementById("scrim");
const filesDrawer = document.getElementById("files-drawer");
const keysDrawer = document.getElementById("keys-drawer");

function openDrawer(drawer) {
  if (!drawer) return;
  [filesDrawer, keysDrawer].forEach((d) => d && d.classList.remove("open"));
  drawer.classList.add("open");
  scrim.classList.add("open");
}
function closeDrawers() {
  [filesDrawer, keysDrawer].forEach((d) => d && d.classList.remove("open"));
  scrim.classList.remove("open");
}
document.getElementById("open-files").addEventListener("click", () => openDrawer(filesDrawer));
document.getElementById("close-files").addEventListener("click", closeDrawers);
const openKeysBtn = document.getElementById("open-keys");
if (openKeysBtn) openKeysBtn.addEventListener("click", () => openDrawer(keysDrawer));
const closeKeysBtn = document.getElementById("close-keys");
if (closeKeysBtn) closeKeysBtn.addEventListener("click", closeDrawers);
scrim.addEventListener("click", closeDrawers);
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeDrawers(); });

// ---- task ----
let taskEditing = false;

editTaskBtn.addEventListener("click", () => {
  taskInput.value = taskText.dataset.raw || "";
  taskEditing = true;
  taskRow.hidden = true;
  taskEdit.hidden = false;
  taskInput.focus();
});
cancelTaskBtn.addEventListener("click", () => {
  taskEditing = false;
  taskEdit.hidden = true;
  taskRow.hidden = false;
});
saveTaskBtn.addEventListener("click", async () => {
  const value = taskInput.value;
  const result = await postJson("/api/task", { task: value });
  if (result.ok) {
    taskEditing = false;
    taskEdit.hidden = true;
    taskRow.hidden = false;
    renderTask(value); // don't wait for the next poll to show the saved text
    flash(taskSavedNote, "saved.", false, 1500);
  } else {
    flash(taskSavedNote, `not saved: ${result.error}`, true);
  }
});

function renderTask(task) {
  if (taskEditing) return;
  const trimmed = (task || "").trim();
  taskText.dataset.raw = trimmed;
  if (trimmed) {
    taskText.textContent = trimmed;
    taskText.classList.remove("empty");
  } else {
    taskText.textContent = "No task set yet.";
    taskText.classList.add("empty");
  }
}

// ---- API keys ----
const KEYS_STORAGE_KEY = "agentbridge:keys";

function loadStoredKeys() {
  try {
    return JSON.parse(localStorage.getItem(KEYS_STORAGE_KEY) || "{}");
  } catch (e) {
    return {};
  }
}
function saveStoredKeys(keys) {
  try {
    localStorage.setItem(KEYS_STORAGE_KEY, JSON.stringify(keys));
  } catch (e) {
    // localStorage unavailable (private mode, etc.) - keys just won't persist across reloads
  }
}

const keyAnthropic = document.getElementById("key-anthropic");
const keyOpenai = document.getElementById("key-openai");
const saveKeysBtn = document.getElementById("save-keys");
const keysSavedNote = document.getElementById("keys-saved");
const authRow = document.getElementById("auth-row");
const authStatus = document.getElementById("auth-status");
const authLoginLink = document.getElementById("auth-login-link");
const authLogoutLink = document.getElementById("auth-logout-link");

let isSignedIn = false;
let keysLoadedFromServer = false;

if (authLogoutLink) {
  // Sign-out is a POST (so other sites can't trigger it with a plain link);
  // the link keeps its href for semantics, and this does the actual request.
  authLogoutLink.addEventListener("click", async (e) => {
    e.preventDefault();
    const result = await postJson("/auth/logout", {});
    if (result.ok) window.location.reload();
    else authStatus.textContent = `Couldn't sign out: ${result.error}`;
  });
}

if (keyAnthropic && keyOpenai) {
  const stored = loadStoredKeys();
  keyAnthropic.value = stored.anthropic || "";
  keyOpenai.value = stored.openai || "";

  saveKeysBtn.addEventListener("click", async () => {
    const keys = { anthropic: keyAnthropic.value.trim(), openai: keyOpenai.value.trim() };
    saveStoredKeys(keys);
    if (!isSignedIn) return flash(keysSavedNote, "saved in this browser only.");
    const result = await postJson("/api/keys", { keys });
    if (result.ok) {
      flash(keysSavedNote, "saved to your account — synced across devices.");
    } else {
      flash(keysSavedNote, `saved in this browser only — your account wasn't updated: ${result.error}`, true);
    }
  });
}

async function refreshAuthUI(state) {
  if (!authRow) return;
  if (!state.google_login_available) {
    authRow.hidden = true;
    return;
  }
  authRow.hidden = false;

  if (state.user) {
    isSignedIn = true;
    authStatus.textContent = `Signed in as ${state.user.email}.`;
    authLoginLink.hidden = true;
    authLogoutLink.hidden = false;

    if (!keysLoadedFromServer && keyAnthropic && keyOpenai) {
      keysLoadedFromServer = true;
      const result = await api("/api/keys");
      if (result.ok) {
        if (result.keys.anthropic) keyAnthropic.value = result.keys.anthropic;
        if (result.keys.openai) keyOpenai.value = result.keys.openai;
      } else {
        // Say so, and try again on the next refresh, rather than leaving the
        // fields blank as if no keys were ever saved.
        keysLoadedFromServer = false;
        authStatus.textContent = `Signed in as ${state.user.email}. Couldn't load your saved keys: ${result.error}`;
      }
    }
  } else {
    isSignedIn = false;
    keysLoadedFromServer = false;
    authStatus.textContent = "";
    authLoginLink.hidden = false;
    authLogoutLink.hidden = true;
  }
}

function currentCredentials() {
  if (keyAnthropic && keyOpenai) {
    return { anthropic: keyAnthropic.value.trim(), openai: keyOpenai.value.trim() };
  }
  return {};
}

// ---- diffs ----
// Parses the unified diff text the backend builds with difflib.unified_diff:
// "--- a/path" / "+++ b/path" file headers (skipped, the path is already
// shown above), then one or more "@@ -oldStart,oldCount +newStart,newCount @@"
// hunks of " " context / "-" removed / "+" added lines.
function parseUnifiedDiff(diffText) {
  const hunks = [];
  let added = 0;
  let removed = 0;
  if (!diffText) return { hunks, added, removed };
  let current = null;
  let oldLine = 0;
  let newLine = 0;
  for (const line of diffText.split("\n")) {
    if (line.startsWith("--- ") || line.startsWith("+++ ")) continue;
    const hunk = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@/.exec(line);
    if (hunk) {
      oldLine = parseInt(hunk[1], 10);
      newLine = parseInt(hunk[3], 10);
      current = { rows: [] };
      hunks.push(current);
      continue;
    }
    if (!current) continue;
    if (line.startsWith("+")) {
      current.rows.push({ cls: "add", mk: "+", ln: newLine, code: line.slice(1) });
      newLine += 1;
      added += 1;
    } else if (line.startsWith("-")) {
      current.rows.push({ cls: "del", mk: "-", ln: oldLine, code: line.slice(1) });
      oldLine += 1;
      removed += 1;
    } else if (line.startsWith(" ")) {
      current.rows.push({ cls: "ctx", mk: "", ln: newLine, code: line.slice(1) });
      oldLine += 1;
      newLine += 1;
    } else if (line.startsWith("\\")) {
      current.rows.push({ cls: "ctx", mk: "", ln: null, code: line });
    }
  }
  return { hunks, added, removed };
}

let diffCounter = 0;

function renderDiffFile(file) {
  const { hunks, added, removed } = parseUnifiedDiff(file.diff);
  diffCounter += 1;
  const tableId = `diff-${diffCounter}`;

  let rows = "";
  if (hunks.length === 0) {
    rows = `<tr><td class="ln"></td><td class="mk"></td><td class="code empty-state">(no textual diff)</td></tr>`;
  } else {
    hunks.forEach((hunk, hi) => {
      if (hi > 0) rows += `<tr class="hunk-sep"><td colspan="3">&#8943;</td></tr>`;
      hunk.rows.forEach((r) => {
        rows += `<tr class="${r.cls}"><td class="ln">${r.ln ?? ""}</td><td class="mk">${r.mk}</td><td class="code">${escapeHtml(r.code)}</td></tr>`;
      });
    });
  }

  const newTag = file.action === "created" ? `<span class="new-tag">new</span>` : "";
  return `
    <div class="diff-file">
      <div class="diff-head" data-target="${tableId}">
        <span class="path">${escapeHtml(file.path)}${newTag}</span>
        <span class="diff-stat"><span class="add">+${added}</span> <span class="del">-${removed}</span></span>
      </div>
      <div class="diff-scroll"><table class="diff-table" id="${tableId}"><tbody>${rows}</tbody></table></div>
    </div>
  `;
}

function wireDiffHeads(scope) {
  scope.querySelectorAll(".diff-head").forEach((head) => {
    head.addEventListener("click", () => {
      const scrollWrap = document.getElementById(head.dataset.target).closest(".diff-scroll");
      scrollWrap.style.display = scrollWrap.style.display === "none" ? "" : "none";
    });
  });
}

// ---- timeline (ledger) ----
function renderEntries(entries) {
  if (entries.length === 0) {
    timeline.innerHTML = `<div class="empty-state">No turns yet. Set a task above and give an agent the mic.</div>`;
    return;
  }

  timeline.innerHTML = entries
    .map((entry) => {
      const files = entry.files || [];
      const filesHtml = files.length
        ? files.map(renderDiffFile).join("")
        : `<p class="no-files empty-state">No files touched.</p>`;

      const eventHtml = entry.handoff
        ? `<div class="event-line">
             <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12h14M13 6l6 6-6 6"/></svg>
             requested review from <b>${escapeHtml(entry.handoff)}</b>
           </div>`
        : `<div class="event-line done">
             <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M20 6 9 17l-5-5"/></svg>
             run complete, nothing queued
           </div>`;

      return `
        <article class="turn${entry.handoff ? "" : " done"}">
          <span class="node"></span>
          <div class="turn-meta">
            <b>${escapeHtml(entry.agent)}</b><span class="sep">&middot;</span><span class="model">${escapeHtml(entry.provider)} / ${escapeHtml(entry.model)}</span>
            <span class="id">#${escapeHtml(entry.id)} &middot; ${escapeHtml(entry.timestamp)}</span>
          </div>
          <div class="turn-body">
            <p class="turn-message">${escapeHtml(entry.message)}</p>
            ${filesHtml}
          </div>
          ${eventHtml}
        </article>
      `;
    })
    .join("");

  wireDiffHeads(timeline);
  if (!sampleOpen) threadScroll.scrollTo({ top: threadScroll.scrollHeight, behavior: "auto" });
}

// ---- replay ----
const replayBar = document.getElementById("replay-bar");
const replayToggle = document.getElementById("replay-toggle");
const replayControls = document.getElementById("replay-controls");
const replayPrev = document.getElementById("replay-prev");
const replayPlay = document.getElementById("replay-play");
const replayNext = document.getElementById("replay-next");
const replaySlider = document.getElementById("replay-slider");
const replayLabel = document.getElementById("replay-label");
const replayPlayIcon = document.getElementById("replay-play-icon");

const PLAY_ICON = '<path d="M8 5v14l11-7z"></path>';
const PAUSE_ICON = '<path d="M7 5h4v14H7zM13 5h4v14h-4z"></path>';

let allEntries = [];
let replaying = false;
let replayIndex = 0;
let playTimer = null;
let lastDisplayKey = null;

function setComposerEnabled() {
  const disabled = turnInFlight || replaying;
  document.querySelectorAll(".pick").forEach((b) => { b.disabled = disabled; });
  updateDemo();
}

// The sample session fills an empty dashboard, and covers the real turns
// while someone asked to watch it. It makes way as soon as a turn starts.
const sampleBtn = document.getElementById("sample-btn");
let sampleOpen = false;

function updateDemo() {
  const empty = allEntries.length === 0 && !replaying;
  if (empty || turnInFlight) sampleOpen = false;
  demo.show(sampleOpen || (empty && !turnInFlight));
  sampleBtn.textContent = sampleOpen ? "Back to the session" : "Watch the sample";
  sampleBtn.disabled = turnInFlight;
  // Not hidden in replay mode, or there'd be no way out if the ledger is reset.
  replayBar.hidden = empty || sampleOpen;
}

sampleBtn.addEventListener("click", () => {
  sampleOpen = !sampleOpen;
  if (sampleOpen) stopPlayback();
  updateDemo();
  if (demo.isShown()) demo.restart();
  threadScroll.scrollTo({ top: demo.isShown() ? 0 : threadScroll.scrollHeight, behavior: "auto" });
});

function stopPlayback() {
  if (!playTimer) return;
  clearInterval(playTimer);
  playTimer = null;
  replayPlayIcon.innerHTML = PLAY_ICON;
  replayPlay.setAttribute("aria-label", "Play");
  replayPlay.setAttribute("title", "Play");
}

// Live mode always shows every entry; replay mode freezes the view to a
// scrub position so a poll picking up a new turn elsewhere can't yank the
// view out from under whoever is scrubbing. lastDisplayKey skips rebuilding
// the DOM when neither the scrub position nor the entry count actually moved.
function renderDisplayed() {
  const shown = replaying ? allEntries.slice(0, replayIndex) : allEntries;
  const key = `${replaying}:${shown.length}:${allEntries.length}`;
  if (key !== lastDisplayKey) {
    renderEntries(shown);
    lastDisplayKey = key;
  }

  replaySlider.max = String(allEntries.length);
  replaySlider.value = String(shown.length);
  replayLabel.textContent = replaying ? `Turn ${shown.length} of ${allEntries.length}` : "";
  updateDemo();
}

function setReplayIndex(n) {
  replayIndex = Math.max(0, Math.min(allEntries.length, n));
  if (replayIndex >= allEntries.length) stopPlayback();
  renderDisplayed();
}

replayToggle.addEventListener("click", () => {
  replaying = !replaying;
  replayToggle.textContent = replaying ? "Exit replay" : "Replay";
  replayControls.hidden = !replaying;
  if (replaying) {
    replayIndex = allEntries.length;
  } else {
    stopPlayback();
  }
  setComposerEnabled();
  renderDisplayed();
});

replayPrev.addEventListener("click", () => { stopPlayback(); setReplayIndex(replayIndex - 1); });
replayNext.addEventListener("click", () => { stopPlayback(); setReplayIndex(replayIndex + 1); });
replaySlider.addEventListener("input", () => { stopPlayback(); setReplayIndex(parseInt(replaySlider.value, 10)); });

replayPlay.addEventListener("click", () => {
  if (playTimer) { stopPlayback(); return; }
  if (replayIndex >= allEntries.length) replayIndex = 0;
  replayPlayIcon.innerHTML = PAUSE_ICON;
  replayPlay.setAttribute("aria-label", "Pause");
  replayPlay.setAttribute("title", "Pause");
  playTimer = setInterval(() => {
    if (replayIndex >= allEntries.length) { stopPlayback(); return; }
    setReplayIndex(replayIndex + 1);
  }, 1100);
});

// ---- polling ----
// One refresh at a time, since each adds to the entries the previous one left.
let refreshing = Promise.resolve();
let refreshesPending = 0;
let request = new AbortController();

function refresh() {
  refreshesPending += 1;
  refreshing = refreshing.then(refreshNow).then(() => { refreshesPending -= 1; });
  return refreshing;
}

// Gives up eventually, so that one lost request can't stop all later ones.
// The full state gets longer, since it holds the whole ledger.
async function fetchState(query = "") {
  const thisRequest = request = new AbortController();
  const timer = setTimeout(() => thisRequest.abort(), query ? 15000 : 60000);
  try {
    return await api(`/api/state${query}`, { signal: thisRequest.signal });
  } finally {
    clearTimeout(timer);
  }
}

async function refreshNow() {
  try {
    // Only the entries after the last one here. If the server's entry with
    // that id isn't the same one, or the numbers don't add up, its ledger was
    // reset or edited (or, on Vercel, this is another instance with its own),
    // so start again from the full state. Also do that if the last entry
    // can't be asked about, because it was written by hand without an id.
    const last = allEntries[allEntries.length - 1];
    const askSince = Boolean(last) && Number.isInteger(last.id) && Boolean(last.timestamp);
    let state = await fetchState(askSince ? `?since=${last.id}` : "");
    const sameLedger = askSince && state.ok && state.since_timestamp === last.timestamp
      && state.entry_count === allEntries.length + state.entries.length;
    if (state.ok && askSince && !sameLedger) state = await fetchState();
    if (!state.ok) throw new Error(state.error);
    if (pollFailed) {
      pollFailed = false;
      turnBadge.classList.remove("err");
    }
    const banner = document.getElementById("ephemeral-banner");
    if (banner) banner.hidden = !state.ephemeral_storage;

    renderTask(state.task);
    document.getElementById("file-tree").textContent = state.file_tree || "(workspace is an empty canvas, or just empty)";
    const entries = sameLedger ? allEntries.concat(state.entries) : state.entries || [];
    // Redraw if they're other entries, even if there are just as many.
    if (!sameLedger && JSON.stringify(entries) !== JSON.stringify(allEntries)) lastDisplayKey = null;
    allEntries = entries;
    turnBadge.textContent = `${allEntries.length} turn${allEntries.length === 1 ? "" : "s"}`;
    renderDisplayed();
    refreshAuthUI(state); // not awaited: it may load saved keys, and polling goes on meanwhile
  } catch (e) {
    if (!turnInFlight) {
      pollFailed = true;
      turnBadge.textContent = "offline";
      turnBadge.classList.add("err");
    }
  }
}

// ---- taking a turn ----
document.querySelectorAll(".pick").forEach((btn) => {
  btn.addEventListener("click", async () => {
    if (turnInFlight || replaying) return;
    const agent = btn.dataset.agent || null;
    turnInFlight = true;

    setComposerEnabled();
    const label = agent || "the next agent";
    turnStatus.className = "composer-status";
    turnStatus.textContent = `${label} is working...`;

    try {
      const data = await postJson("/api/turn", { agent, keys: currentCredentials() });
      if (!data.ok) {
        turnStatus.textContent = `Not run: ${data.error}`;
        turnStatus.className = "composer-status err";
      } else {
        turnStatus.textContent = `Turn #${data.entry.id} done — ${data.entry.agent} wrapped up.`;
        turnStatus.className = "composer-status ok";
        request.abort(); // it may be stuck, or from before this turn
        await refresh();
      }
    } catch (e) {
      turnStatus.textContent = `Something broke: ${e}`;
      turnStatus.className = "composer-status err";
    } finally {
      turnInFlight = false;
      setComposerEnabled();
    }
  });
});

refresh();
setInterval(() => { if (!refreshesPending) refresh(); }, 2000);
