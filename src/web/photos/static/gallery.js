import { showError, clearError, showFatalError, showWarning } from "/static/banners.js";
import { formatBytes, formatDate } from "/static/format.js";
import { fetchJson } from "/static/http.js";

const PRUNE_POLL_MS = 2000;

const form = document.getElementById("filters");
const grid = document.getElementById("grid");
const resultCount = document.getElementById("result-count");
const librarySummary = document.getElementById("library-summary");
const loadMore = document.getElementById("load-more");
const gridEmpty = document.getElementById("grid-empty");
const detail = document.getElementById("detail");
const stateBadges = {
  icloud: document.getElementById("state-badge-icloud"),
  local: document.getElementById("state-badge-local"),
};
const pruneButton = document.getElementById("prune");
const pruneConfirm = document.getElementById("prune-confirm");
const pruneGo = document.getElementById("prune-go");
const queue = document.getElementById("prune-queue");
const queueEmpty = document.getElementById("prune-queue-empty");
const detailMarks = detail.querySelector(".detail-marks");

const MARK_TARGETS = { icloud: ["icloud"], drive: ["drive"], everywhere: ["icloud", "drive"] };

let nextOffset = null;
let inFlight = null;
let queued = null;
let lastTotals = { marked: 0, marked_bytes: 0 };
let pruneRunning = false;

function reportError(message) {
  const dialog = [pruneConfirm, detail].find((item) => item.open);
  if (!dialog) {
    showError(message);
    return;
  }
  const slot = dialog.querySelector(".dialog-error");
  slot.textContent = message;
  slot.hidden = false;
}

function clearDialogError(dialog) {
  dialog.querySelector(".dialog-error").hidden = true;
}

function formatDuration(seconds) {
  if (!seconds) return null;
  const whole = Math.round(seconds);
  const minutes = Math.floor(whole / 60);
  return minutes ? `${minutes}:${String(whole % 60).padStart(2, "0")}` : `${whole}s`;
}

function currentQuery() {
  const params = new URLSearchParams();
  for (const [key, value] of new FormData(form)) {
    if (value) params.set(key, value);
  }
  return params;
}

function isNarrowed() {
  return [...currentQuery().keys()].some((key) => key !== "sort");
}

function canRender(asset) {
  return Boolean(asset.relative_path);
}

function placeholder(text) {
  const span = document.createElement("span");
  span.className = "photo-placeholder";
  span.textContent = text;
  return span;
}

function thumbnail(asset) {
  const frame = document.createElement("span");
  frame.className = "photo-frame";
  const image = document.createElement("img");
  image.className = "photo-thumb";
  image.loading = "lazy";
  image.decoding = "async";
  image.alt = asset.filename;
  image.addEventListener("load", () => image.classList.add("is-loaded"), { once: true });
  image.addEventListener("error", () => frame.replaceChildren(placeholder("Cannot be rendered")), { once: true });
  image.src = `/api/photos/assets/${encodeURIComponent(asset.id)}/image?size=grid`;
  frame.append(image);
  return frame;
}

function stateBadge(copy, present) {
  const badge = stateBadges[copy].content.firstElementChild.cloneNode(true);
  badge.classList.toggle("is-absent", !present);
  return badge;
}

function badges(asset) {
  const row = document.createElement("span");
  row.className = "photo-badges";
  row.append(
    stateBadge("icloud", Boolean(asset.in_icloud)),
    stateBadge("local", Boolean(asset.relative_path)),
  );
  return row;
}

function card(asset) {
  const item = document.createElement("li");
  item.className = "photo-card";
  item.dataset.id = asset.id;
  if (asset.mark) item.dataset.mark = asset.mark;

  const button = document.createElement("button");
  button.type = "button";
  button.className = "photo-button";

  const frame = canRender(asset) ? thumbnail(asset) : placeholder("Not on the drive");
  frame.append(badges(asset));
  button.append(frame);

  const caption = document.createElement("span");
  caption.className = "photo-caption";
  caption.textContent = [
    formatDate(asset.asset_date),
    formatBytes(asset.original_bytes),
    formatDuration(asset.duration_seconds),
  ]
    .filter(Boolean)
    .join(" · ");
  button.append(caption);

  button.addEventListener("click", () => openDetail(asset.id));
  item.append(button);
  return item;
}

function startLoading(append) {
  grid.setAttribute("aria-busy", "true");
  loadMore.hidden = true;
  gridEmpty.hidden = true;
  if (append) {
    loadMore.disabled = true;
    return;
  }
  resultCount.hidden = !isNarrowed();
  resultCount.replaceChildren("Loading…");
}

function stopLoading() {
  grid.setAttribute("aria-busy", "false");
  loadMore.disabled = false;
}

async function loadPage({ append = false } = {}) {
  const params = currentQuery();
  params.set("offset", String(append ? nextOffset ?? 0 : 0));

  // Abort the older request, or its late answer would overwrite the newer one.
  inFlight?.abort();
  const request = new AbortController();
  inFlight = request;
  startLoading(append);

  try {
    const page = await fetchJson(`/api/photos/assets?${params}`, { signal: request.signal });
    clearError();
    if (!append) grid.replaceChildren();
    grid.append(...page.assets.map(card));
    nextOffset = page.next_offset;
    loadMore.hidden = nextOffset === null;
    gridEmpty.hidden = page.total > 0;
    showMatching(page);
  } catch (error) {
    if (error.name === "AbortError") return;
    resultCount.hidden = true;
    showError(error.message);
  } finally {
    if (inFlight === request) {
      inFlight = null;
      stopLoading();
    }
  }
}

function formatValue(key, value) {
  if (value === null || value === undefined || value === "") return null;
  if (typeof value === "object") return null;
  if (key.endsWith("_bytes")) return formatBytes(value);
  return String(value);
}

function renderMeta(asset) {
  const facts = document.createElement("dl");
  facts.className = "detail-facts";
  for (const [key, raw] of Object.entries(asset)) {
    const value = formatValue(key, raw);
    if (value === null) continue;
    const term = document.createElement("dt");
    term.textContent = key;
    const description = document.createElement("dd");
    description.textContent = value;
    facts.append(term, description);
  }
  const sections = [facts];
  if (asset.exif) {
    const exif = document.createElement("pre");
    exif.className = "detail-exif";
    exif.textContent = JSON.stringify(asset.exif, null, 2);
    sections.push(exif);
  }
  document.getElementById("detail-meta").replaceChildren(...sections);
}

function showDetailImage(asset) {
  const image = document.getElementById("detail-image");
  const showImage = canRender(asset) && !asset.playable;
  image.classList.remove("is-loaded");
  image.hidden = !showImage;
  image.alt = asset.filename;
  image.onload = () => image.classList.add("is-loaded");
  image.src = showImage ? `/api/photos/assets/${encodeURIComponent(asset.id)}/image?size=detail` : "";
}

function showDetailVideo(asset) {
  const video = document.getElementById("detail-video");
  const failed = document.getElementById("detail-video-error");
  const playing = canRender(asset) && Boolean(asset.playable);
  // Without pausing and clearing, the previous clip keeps playing and the
  // browser keeps requesting its bytes while the next one loads.
  video.pause();
  video.hidden = !playing;
  video.removeAttribute("src");
  video.removeAttribute("poster");
  failed.hidden = true;
  if (!playing) {
    video.load();
    return;
  }
  video.onerror = () => {
    video.hidden = true;
    failed.hidden = false;
  };
  const assetUrl = `/api/photos/assets/${encodeURIComponent(asset.id)}`;
  video.poster = `${assetUrl}/image?size=detail`;
  video.src = `${assetUrl}/video`;
  video.load();
}

async function openDetail(assetId) {
  try {
    const asset = await fetchJson(`/api/photos/assets/${encodeURIComponent(assetId)}`);
    showDetailImage(asset);
    showDetailVideo(asset);
    document.getElementById("detail-title").textContent = asset.filename;
    renderMeta(asset);
    showMarks(detailMarks, asset.id, asset.mark, asset.original_bytes);
    clearDialogError(detail);
    detail.showModal();
    document.getElementById("detail-meta").scrollTop = 0;
  } catch (error) {
    showError(error.message);
  }
}

function markGroups(assetId) {
  return [...document.querySelectorAll(`.detail-marks[data-id="${CSS.escape(assetId)}"]`)];
}

function showMarks(group, assetId, mark, bytes) {
  const on = MARK_TARGETS[mark] ?? [];
  group.dataset.id = assetId;
  group.dataset.mark = mark ?? "";
  group.dataset.bytes = String(bytes ?? 0);
  for (const button of group.querySelectorAll(".detail-mark")) {
    button.setAttribute("aria-pressed", String(on.includes(button.dataset.target)));
  }
}

function nextMark(mark, target) {
  const wanted = new Set(MARK_TARGETS[mark] ?? []);
  if (wanted.has(target)) wanted.delete(target);
  else wanted.add(target);
  if (wanted.size === 2) return "everywhere";
  return [...wanted][0] ?? null;
}

async function setMark(button) {
  const group = button.closest(".detail-marks");
  const assetId = group.dataset.id;
  const bytes = Number(group.dataset.bytes);
  const was = group.dataset.mark || null;
  const mark = nextMark(was, button.dataset.target);
  const buttons = [...document.querySelectorAll(".detail-mark")];
  buttons.forEach((item) => { item.disabled = true; });
  try {
    await fetchJson(`/api/photos/assets/${encodeURIComponent(assetId)}/mark`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mark }),
    });
    clearError();
    markGroups(assetId).forEach((item) => showMarks(item, assetId, mark, bytes));
    const tile = grid.querySelector(`[data-id="${CSS.escape(assetId)}"]`);
    // An empty attribute would still match `[data-mark]`, so remove it instead.
    if (mark) tile?.setAttribute("data-mark", mark);
    else tile?.removeAttribute("data-mark");
    countMark(was, mark, bytes);
    requeue(assetId, mark);
  } catch (error) {
    reportError(error.message);
  } finally {
    buttons.forEach((item) => { item.disabled = false; });
  }
}

function countMark(was, now, bytes) {
  const totals = { ...lastTotals };
  if (was) {
    totals.marked -= 1;
    totals.marked_bytes -= bytes;
  }
  if (now) {
    totals.marked += 1;
    totals.marked_bytes += bytes;
  }
  showTotals(totals);
}

function countGroup(value, label, bytes) {
  const group = document.createElement("span");
  group.className = "photos-count";
  const number = document.createElement("strong");
  number.textContent = value.toLocaleString();
  group.append(number, ` ${label}`);
  if (bytes) group.append(` · ${formatBytes(bytes)}`);
  return group;
}

function showMatching(page) {
  resultCount.hidden = !isNarrowed();
  resultCount.replaceChildren(countGroup(page.total, "matching", page.total_bytes));
}

function showTotals(totals) {
  const groups = [countGroup(totals.assets, "assets", totals.bytes)];
  if (totals.in_icloud) groups.push(countGroup(totals.in_icloud, "in iCloud", totals.in_icloud_bytes));
  if (totals.on_disk) groups.push(countGroup(totals.on_disk, "on this drive", totals.on_disk_bytes));
  if (totals.marked) groups.push(countGroup(totals.marked, "marked to delete", totals.marked_bytes));
  librarySummary.replaceChildren(...groups);
  librarySummary.hidden = false;
  lastTotals = totals;
  if (!pruneRunning) {
    pruneButton.hidden = !totals.marked;
    pruneButton.textContent = `Queued ${totals.marked.toLocaleString()}`;
  }
}

async function askToPrune() {
  queued = null;
  queue.replaceChildren();
  queueEmpty.hidden = true;
  showDeleteButton();
  clearDialogError(pruneConfirm);
  pruneConfirm.showModal();
  try {
    const { marks } = await fetchJson("/api/photos/marks");
    queued = marks;
    queue.replaceChildren(...marks.map(queueRow));
    queueEmpty.hidden = marks.length > 0;
    showDeleteButton();
  } catch (error) {
    reportError(error.message);
  }
}

function showDeleteButton() {
  const count = queued?.length ?? 0;
  pruneGo.disabled = !count;
  pruneGo.textContent = count ? `Delete ${count.toLocaleString()}` : "Delete";
}

function requeue(assetId, mark) {
  if (queued === null) return;
  if (mark) {
    queued = queued.map((item) => (item.asset_id === assetId ? { ...item, mark } : item));
  } else {
    queued = queued.filter((item) => item.asset_id !== assetId);
    queue.querySelector(`.prune-queue-row[data-id="${CSS.escape(assetId)}"]`)?.remove();
    queueEmpty.hidden = queued.length > 0;
  }
  showDeleteButton();
}

function queueRow(mark) {
  const row = document.getElementById("prune-queue-row").content.firstElementChild.cloneNode(true);
  row.dataset.id = mark.asset_id;
  const thumb = row.querySelector(".prune-queue-thumb");
  thumb.src = `/api/photos/assets/${encodeURIComponent(mark.asset_id)}/image?size=grid`;
  thumb.addEventListener("error", () => { thumb.hidden = true; }, { once: true });
  row.querySelector(".prune-queue-name").textContent = mark.filename;
  row.querySelector(".prune-queue-facts").textContent = [
    formatBytes(mark.original_bytes),
    mark.in_icloud ? null : "not in iCloud",
    `queued ${formatDate(mark.marked_at)}`,
  ]
    .filter(Boolean)
    .join(" · ");
  showMarks(row.querySelector(".detail-marks"), mark.asset_id, mark.mark, mark.original_bytes);
  return row;
}

function fillOptions(name, values) {
  const select = form.elements[name];
  const chosen = select.value;
  while (select.options.length > 1) select.remove(1);
  select.append(
    ...values.map((item) => {
      const option = document.createElement("option");
      option.value = item.value;
      option.textContent = `${item.value} (${item.count.toLocaleString()})`;
      return option;
    }),
  );
  select.value = chosen;
}

async function loadFacets() {
  const { facets, totals } = await fetchJson("/api/photos/facets");
  fillOptions("camera", facets.cameras);
  fillOptions("year", facets.years);
  fillOptions("album", facets.albums);
  fillOptions("type", facets.types);
  showTotals(totals);
}

async function reloadLibrary() {
  try {
    await loadFacets();
  } catch (error) {
    showError(error.message);
    return;
  }
  await loadPage();
}

function showPrune(state) {
  pruneRunning = state.status === "running";
  pruneButton.disabled = pruneRunning;
  pruneButton.setAttribute("aria-busy", String(pruneRunning));
  if (pruneRunning) {
    pruneButton.hidden = false;
    pruneButton.textContent = state.phase ? `${state.phase}…` : "Deleting…";
  }
}

async function pollPrune({ watched = false } = {}) {
  let state;
  try {
    state = await fetchJson("/api/photos/prune");
  } catch (error) {
    showError(error.message);
    setTimeout(() => pollPrune({ watched }), PRUNE_POLL_MS);
    return;
  }
  showPrune(state);
  if (state.status === "running") {
    setTimeout(() => pollPrune({ watched: true }), PRUNE_POLL_MS);
    return;
  }
  if (!watched) {
    showTotals(lastTotals);
    return;
  }
  if (state.status === "error") showError(state.message);
  else showWarning(state.message);
  await reloadLibrary();
}

async function startPrune() {
  pruneButton.disabled = true;
  try {
    showPrune(await fetchJson("/api/photos/prune", { method: "POST" }));
    clearError();
    setTimeout(() => pollPrune({ watched: true }), PRUNE_POLL_MS);
  } catch (error) {
    pruneButton.disabled = false;
    showError(error.message);
  }
}

async function start() {
  startLoading(false);
  try {
    await loadFacets();
  } catch (error) {
    stopLoading();
    resultCount.hidden = true;
    showFatalError(`${error.message} Is the backup drive mounted?`);
    return;
  }
  await loadPage();
  pollPrune();
}

form.addEventListener("input", () => loadPage());
form.addEventListener("submit", (event) => event.preventDefault());
pruneButton.addEventListener("click", askToPrune);
document.getElementById("prune-cancel").addEventListener("click", () => pruneConfirm.close());
pruneGo.addEventListener("click", () => {
  pruneConfirm.close();
  startPrune();
});
loadMore.addEventListener("click", () => loadPage({ append: true }));
document.getElementById("detail-close").addEventListener("click", () => detail.close());
// Escape closes the dialog without the button, so stop the clip here.
detail.addEventListener("close", () => {
  const video = document.getElementById("detail-video");
  video.pause();
  video.removeAttribute("src");
  video.load();
});
document.addEventListener("click", (event) => {
  const button = event.target.closest(".detail-mark");
  if (button) setMark(button);
});

start();
