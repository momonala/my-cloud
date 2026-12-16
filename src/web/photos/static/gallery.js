import { showError, clearError, showFatalError, showWarning, clearWarning } from "/static/banners.js";
import { fetchJson } from "/static/http.js";

const PRUNE_POLL_MS = 2000;

function formatBytes(bytes) {
  if (bytes == null) return "—";
  let size = bytes;
  for (const unit of ["B", "KB", "MB", "GB"]) {
    if (size < 1000) return `${size.toFixed(1)} ${unit}`;
    size /= 1000;
  }
  return `${size.toFixed(1)} TB`;
}

function formatDate(isoString) {
  return new Date(isoString).toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });
}

const form = document.getElementById("filters");
const grid = document.getElementById("grid");
const summary = document.getElementById("library-summary");
const resultCount = document.getElementById("result-count");
const loadMore = document.getElementById("load-more");
const gridEmpty = document.getElementById("grid-empty");
const detail = document.getElementById("detail");
const detailMarks = detail.querySelector(".detail-marks");
const detailError = detail.querySelector(".error-banner");
const video = document.getElementById("detail-video");
const pruneButton = document.getElementById("prune");
const pruneConfirm = document.getElementById("prune-confirm");

let nextOffset = null;
let inFlight = null;
let detailRequest = 0;
let marked = { count: 0, bytes: 0 };
let prunePhase = null;

function assetUrl(assetId) {
  return `/api/photos/assets/${encodeURIComponent(assetId)}`;
}

function formatDuration(seconds) {
  if (!seconds) return null;
  const whole = Math.round(seconds);
  const minutes = Math.floor(whole / 60);
  return minutes ? `${minutes}:${String(whole % 60).padStart(2, "0")}` : `${whole}s`;
}

function facts(...parts) {
  return parts.filter(Boolean).join(" · ");
}

function currentQuery() {
  const params = new URLSearchParams();
  for (const [key, value] of new FormData(form)) {
    if (value) params.set(key, value);
  }
  return params;
}

function placeholder(text) {
  const span = document.createElement("span");
  span.className = "photo-placeholder";
  span.textContent = text;
  return span;
}

function thumbnail(asset) {
  if (!asset.relative_path) return placeholder("Not on the drive");
  const frame = document.createElement("span");
  frame.className = "photo-frame";
  const image = document.createElement("img");
  image.className = "photo-thumb";
  image.loading = "lazy";
  image.decoding = "async";
  image.alt = asset.filename;
  image.addEventListener("error", () => frame.replaceChildren(placeholder("Cannot be rendered")), { once: true });
  image.src = `${assetUrl(asset.id)}/image?size=grid`;
  frame.append(image);
  return frame;
}

function card(asset) {
  const item = document.createElement("li");
  item.className = "photo-card";
  item.dataset.id = asset.id;
  if (asset.mark) item.dataset.mark = asset.mark;

  const button = document.createElement("button");
  button.type = "button";
  button.className = "photo-button";
  const caption = document.createElement("span");
  caption.className = "photo-caption";
  caption.textContent = facts(
    formatDate(asset.asset_date),
    formatBytes(asset.original_bytes),
    formatDuration(asset.duration_seconds),
    asset.in_icloud ? "iCloud" : null,
    asset.relative_path ? "drive" : null,
  );
  button.append(thumbnail(asset), caption);
  button.addEventListener("click", () => openDetail(asset.id));
  item.append(button);
  return item;
}

function setLoading(loading) {
  grid.setAttribute("aria-busy", String(loading));
  loadMore.disabled = loading;
}

async function loadPage({ append = false } = {}) {
  const params = currentQuery();
  params.set("offset", String(append ? nextOffset : 0));

  // Abort the older request, or its late answer would overwrite the newer one.
  inFlight?.abort();
  const request = new AbortController();
  inFlight = request;
  setLoading(true);

  try {
    const page = await fetchJson(`/api/photos/assets?${params}`, { signal: request.signal });
    clearError();
    if (!append) grid.replaceChildren();
    grid.append(...page.assets.map(card));
    nextOffset = page.next_offset;
    loadMore.hidden = nextOffset === null;
    gridEmpty.hidden = page.total > 0;
    resultCount.hidden = [...params.keys()].every((key) => key === "sort" || key === "offset");
    resultCount.textContent = facts(`${page.total.toLocaleString()} matching`, formatBytes(page.total_bytes));
  } catch (error) {
    if (error.name !== "AbortError") showError(error.message);
  } finally {
    if (inFlight === request) {
      inFlight = null;
      setLoading(false);
    }
  }
}

function renderMeta(asset) {
  const list = document.createElement("dl");
  list.className = "detail-facts";
  for (const [key, value] of Object.entries(asset)) {
    if (value === null || typeof value === "object") continue;
    const term = document.createElement("dt");
    term.textContent = key;
    const description = document.createElement("dd");
    description.textContent = key.endsWith("_bytes") ? formatBytes(value) : String(value);
    list.append(term, description);
  }
  const raw = document.createElement("pre");
  raw.className = "detail-raw";
  raw.textContent = JSON.stringify(asset.raw, null, 2);
  document.getElementById("detail-meta").replaceChildren(list, raw);
}

function showMedia(asset) {
  const image = document.getElementById("detail-image");
  const onDrive = Boolean(asset.relative_path);
  const playing = onDrive && asset.playable;
  image.hidden = !onDrive || playing;
  image.alt = asset.filename;
  image.src = image.hidden ? "" : `${assetUrl(asset.id)}/image?size=detail`;

  const failed = document.getElementById("detail-video-error");
  failed.hidden = true;
  video.hidden = !playing;
  if (!playing) return;
  video.onerror = () => {
    video.hidden = true;
    failed.hidden = false;
  };
  video.poster = `${assetUrl(asset.id)}/image?size=detail`;
  video.src = `${assetUrl(asset.id)}/video`;
}

async function openDetail(assetId) {
  const ticket = ++detailRequest;
  try {
    const asset = await fetchJson(assetUrl(assetId));
    if (ticket !== detailRequest) return;
    showMedia(asset);
    document.getElementById("detail-title").textContent = asset.filename;
    renderMeta(asset);
    showMark(asset.id, asset.mark);
    detailError.hidden = true;
    detail.showModal();
    document.getElementById("detail-meta").scrollTop = 0;
  } catch (error) {
    showError(error.message);
  }
}

function showMark(assetId, mark) {
  detailMarks.dataset.id = assetId;
  detailMarks.dataset.mark = mark ?? "";
  for (const button of detailMarks.querySelectorAll("button")) {
    button.setAttribute("aria-pressed", String(button.dataset.mark === mark));
  }
}

async function setMark(button) {
  const assetId = detailMarks.dataset.id;
  const mark = detailMarks.dataset.mark === button.dataset.mark ? null : button.dataset.mark;
  const buttons = [...detailMarks.querySelectorAll("button")];
  buttons.forEach((item) => { item.disabled = true; });
  try {
    const { totals } = await fetchJson(`${assetUrl(assetId)}/mark`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mark }),
    });
    showMark(assetId, mark);
    const tile = grid.querySelector(`[data-id="${CSS.escape(assetId)}"]`);
    // An empty attribute would still match `[data-mark]`, so remove it instead.
    if (mark) tile?.setAttribute("data-mark", mark);
    else tile?.removeAttribute("data-mark");
    showTotals(totals);
  } catch (error) {
    detailError.textContent = error.message;
    detailError.hidden = false;
  } finally {
    buttons.forEach((item) => { item.disabled = false; });
  }
}

function count(value, label, bytes) {
  return facts(`${value.toLocaleString()} ${label}`, bytes ? formatBytes(bytes) : null);
}

function showTotals(totals) {
  summary.textContent = [
    count(totals.assets, "assets", totals.bytes),
    totals.in_icloud && count(totals.in_icloud, "in iCloud", totals.in_icloud_bytes),
    totals.on_disk && count(totals.on_disk, "on this drive", totals.on_disk_bytes),
    totals.marked && count(totals.marked, "marked to delete", totals.marked_bytes),
  ]
    .filter(Boolean)
    .join("  |  ");
  summary.hidden = false;
  marked = { count: totals.marked, bytes: totals.marked_bytes };
  renderPruneButton();
}

function renderPruneButton() {
  pruneButton.disabled = prunePhase !== null;
  pruneButton.setAttribute("aria-busy", String(prunePhase !== null));
  pruneButton.hidden = prunePhase === null && !marked.count;
  pruneButton.textContent = prunePhase ?? `Delete ${marked.count.toLocaleString()} marked`;
}

function askToPrune() {
  document.getElementById("prune-confirm-count").textContent = count(marked.count, "marked", marked.bytes);
  pruneConfirm.showModal();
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
  fillOptions("year", facets.years);
  fillOptions("album", facets.albums);
  fillOptions("type", facets.types);
  showTotals(totals);
}

async function pollPrune({ watched = false } = {}) {
  let state;
  try {
    state = await fetchJson("/api/photos/prune");
  } catch (error) {
    showError(error.message);
    if (watched) setTimeout(() => pollPrune({ watched }), PRUNE_POLL_MS);
    return;
  }
  prunePhase = state.status === "running" ? `${state.phase || "Deleting"}…` : null;
  renderPruneButton();
  if (prunePhase !== null) {
    setTimeout(() => pollPrune({ watched: true }), PRUNE_POLL_MS);
    return;
  }
  if (!watched) return;
  try {
    await loadFacets();
  } catch (error) {
    showError(error.message);
    return;
  }
  await loadPage();
  if (state.status === "error") showError(state.message);
  else showWarning(state.message);
}

async function startPrune() {
  pruneConfirm.close();
  clearWarning();
  try {
    await fetchJson("/api/photos/prune", { method: "POST" });
    clearError();
    await pollPrune({ watched: true });
  } catch (error) {
    showError(error.message);
  }
}

async function start() {
  try {
    await loadFacets();
  } catch (error) {
    showFatalError(`${error.message} Is the backup drive mounted?`);
    return;
  }
  await loadPage();
  pollPrune();
}

form.addEventListener("input", () => loadPage());
pruneButton.addEventListener("click", askToPrune);
document.getElementById("prune-cancel").addEventListener("click", () => pruneConfirm.close());
document.getElementById("prune-go").addEventListener("click", startPrune);
loadMore.addEventListener("click", () => loadPage({ append: true }));
detailMarks.addEventListener("click", (event) => {
  const button = event.target.closest("button");
  if (button) setMark(button);
});
document.getElementById("detail-close").addEventListener("click", () => detail.close());
// Escape closes the dialog without the button, and an unloaded clip keeps streaming.
detail.addEventListener("close", () => {
  video.pause();
  video.removeAttribute("src");
  video.removeAttribute("poster");
  video.load();
});

start();
