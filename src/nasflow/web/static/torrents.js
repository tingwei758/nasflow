// The Torrents table: everything nasflow knows, searchable and bulk-triaged.
// No interval poll here — re-rendering under a half-made selection would wipe
// checkboxes out from under the owner's hand mid-sweep, so this page only
// reloads on an explicit cause (load, tab, filter, action, Refresh).

import { getCounts, getTorrents, sendTorrents, skipTorrents } from "./api.js";
import { el, formatBytes } from "./dom.js";

const FILTER_DEBOUNCE_MS = 300;

const tabsNode = document.getElementById("tabs");
const filterNode = document.getElementById("filter");
const refreshNode = document.getElementById("refresh");
const bulkbarNode = document.getElementById("bulkbar");
const rowsNode = document.getElementById("rows");
const statusNode = document.getElementById("status");

let activeTab = "pending";
let filterText = "";
let selected = new Set();
let lastRows = [];
let lastCounts = [];
let filterTimer = null;
let opening = true;

function setStatus(text, isError = false) {
  statusNode.textContent = text;
  statusNode.classList.toggle("error", isError);
}

function renderTabs(counts) {
  tabsNode.replaceChildren(
    ...counts.map(({ key, label, count }) =>
      el(
        "button",
        {
          type: "button",
          class: `tab${key === activeTab ? " active" : ""}`,
          role: "tab",
          "aria-selected": key === activeTab ? "true" : "false",
          onclick: () => {
            if (key === activeTab) return;
            activeTab = key;
            selected.clear(); // a different tab is a different set of rows
            load();
          },
        },
        `${label} · ${count}`,
      ),
    ),
  );
}

function toggleSelection(hash, isSelected) {
  if (isSelected) selected.add(hash);
  else selected.delete(hash);
  renderRows(); // a local selection change, not a reason to re-fetch
}

function renderRow(row) {
  const unscanned = row.video_count === null; // never scanned: an .iso, or a path that's gone
  return el(
    "tr",
    {},
    el(
      "td",
      {},
      el("input", {
        type: "checkbox",
        checked: selected.has(row.hash) || undefined,
        "aria-label": `Select ${row.name}`,
        onchange: (event) => toggleSelection(row.hash, event.target.checked),
      }),
    ),
    el(
      "td",
      { class: "name-cell" },
      el("div", { class: "name" }, row.name),
      // `dest_root` outlives staging: a row is settled precisely because its
      // folder left, so only a Ready row still has one there to talk about.
      row.dest_root &&
        el(
          "div",
          { class: "note" },
          row.status === "ready"
            ? "already linked in staging; if you pick a different title, the old folder stays for you to delete"
            : "the copy you moved out of staging stays wherever you put it; if you pick a different title, it's yours to delete — nasflow can't see your library",
        ),
    ),
    el("td", {}, unscanned ? "—" : row.kind ?? "—"),
    el("td", {}, unscanned ? "—" : formatBytes(row.total_bytes)),
    el("td", {}, unscanned ? "—" : row.video_count),
    // No finish time — none was reported, or the row predates the column —
    // reads as unknown rather than as 1/1/1970.
    el("td", {}, row.completed_on ? new Date(row.completed_on * 1000).toLocaleDateString() : "—"),
    el("td", { title: row.reason || undefined }, row.status_label),
    el(
      "td",
      { class: "row-actions" },
      el(
        "button",
        { class: "btn", type: "button", disabled: !row.can_send, onclick: () => act([row.hash], sendTorrents) },
        "Send",
      ),
      el(
        "button",
        { class: "btn", type: "button", disabled: !row.can_skip, onclick: () => act([row.hash], skipTorrents) },
        "Skip",
      ),
    ),
  );
}

function renderBulkBar() {
  const hashes = lastRows.map((row) => row.hash);
  const allSelected = hashes.length > 0 && hashes.every((hash) => selected.has(hash));
  bulkbarNode.replaceChildren(
    el(
      "label",
      { class: "select-all" },
      el("input", {
        type: "checkbox",
        checked: allSelected || undefined,
        onchange: (event) => {
          if (event.target.checked) hashes.forEach((hash) => selected.add(hash));
          else hashes.forEach((hash) => selected.delete(hash));
          renderRows();
        },
      }),
      `Select all ${hashes.length} matching`,
    ),
    el("span", { class: "sel-count" }, `${selected.size} selected`),
    el(
      "button",
      { class: "btn primary", type: "button", disabled: !selected.size, onclick: () => act([...selected], sendTorrents) },
      "Send",
    ),
    el(
      "button",
      { class: "btn", type: "button", disabled: !selected.size, onclick: () => act([...selected], skipTorrents) },
      "Skip",
    ),
  );
}

function renderRows() {
  if (lastRows.length) {
    rowsNode.replaceChildren(...lastRows.map(renderRow));
  } else {
    // Distinguish a settled tab (the good outcome) from a filter that matched nothing.
    const text = filterText.trim() ? "No rows match your filter." : "Nothing here.";
    rowsNode.replaceChildren(el("tr", {}, el("td", { class: "empty", colspan: 8 }, text)));
  }
  renderBulkBar();
}

// Reasons are human sentences from the server ("unknown item", "is being
// identified"); reading one back verbatim is more useful than a generic
// failure, so this only summarises counts and groups identical reasons.
function rejectionMessage(rejected) {
  const counts = new Map();
  for (const { reason } of rejected) counts.set(reason, (counts.get(reason) ?? 0) + 1);
  const parts = [...counts].map(([reason, n]) => (n > 1 ? `${reason} (×${n})` : reason));
  return `${rejected.length} not applied — ${parts.join(", ")}`;
}

async function act(hashes, fn) {
  try {
    const { applied, rejected } = await fn(hashes);
    applied.forEach((hash) => selected.delete(hash));
    await load();
    // A 200 with a non-empty `rejected` is not success: a poll can move a row
    // out from under a stale fetch between the click and the request landing.
    if (rejected.length) setStatus(rejectionMessage(rejected), true);
  } catch (error) {
    // Keep the selection intact; the owner shouldn't have to re-pick a sweep.
    setStatus(`can't reach nasflow: ${error.message}`, true);
  }
}

async function load() {
  try {
    const [rows, counts] = await Promise.all([getTorrents(activeTab, filterText), getCounts()]);
    if (opening) {
      opening = false;
      // On a settled install nothing is awaiting a decision and every row sits
      // under All, so opening on an empty tab is a poor welcome. Only here, on
      // the first load: skipping the last pending row must not yank the owner
      // across tabs halfway through a sweep.
      if (counts.some(({ key, count }) => key === activeTab && count === 0)) {
        activeTab = "all";
        return load();
      }
    }
    lastRows = rows;
    lastCounts = counts;
    renderTabs(counts);
    renderRows();
    setStatus(`updated ${new Date().toLocaleTimeString()}`);
  } catch (error) {
    // Keep showing the last good rows rather than blanking the table.
    if (lastCounts.length) renderTabs(lastCounts);
    renderRows();
    setStatus(`can't reach nasflow: ${error.message}`, true);
  }
}

filterNode.addEventListener("input", () => {
  clearTimeout(filterTimer);
  filterTimer = setTimeout(() => {
    filterText = filterNode.value;
    load();
  }, FILTER_DEBOUNCE_MS);
});

refreshNode.addEventListener("click", () => load());

load();
