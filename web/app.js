const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
const pages = {
  extract: ["Giải nén ZIP", "Sắp xếp nội dung mod an toàn vào thư mục Mods."],
  overview: ["Tổng quan", "Theo dõi phiên bản và những mod đã xử lý."],
  local: ["Mods cục bộ", "Đối chiếu tên manifest, folder và trạng thái cài đặt."],
  history: ["Lịch sử hoạt động", "Tìm kiếm trên toàn bộ log đã lưu."],
};
const columns = {
  overview: [
    ["name", "Tên mod", true], ["author", "Tác giả", true], ["steam_item_id", "Workshop ID", true],
    ["manifest_mod_id", "Manifest ID", false], ["last_downloaded_at", "Lần xử lý", true],
    ["current_version", "Current", true], ["old_version", "Old", true],
    ["version_status", "Trạng thái", true], ["steam_updated_at", "Steam cập nhật", false],
    ["archive_path", "ZIP nguồn", false], ["mod_folder", "Thư mục mod", false], ["record_id", "Log ID", false],
  ],
  local: [
    ["mod_name", "Tên mod (manifest)", true], ["folder_name", "Tên folder", true],
    ["manifest_id", "Manifest ID", true], ["author", "Tác giả", true],
    ["mod_version", "Phiên bản", true], ["manifest_status", "Manifest", true], ["folder_path", "Đường dẫn", false],
  ],
  history: [
    ["last_downloaded_at", "Thời gian", true], ["name", "Tên mod", true], ["author", "Tác giả", true],
    ["steam_item_id", "Workshop ID", true], ["manifest_mod_id", "Manifest ID", false],
    ["current_version", "Current", true], ["old_version", "Old", true], ["version_status", "Trạng thái", true],
    ["steam_updated_at", "Steam cập nhật", false], ["archive_path", "ZIP nguồn", false],
    ["mod_folder", "Thư mục mod", false], ["manifest_path", "Vị trí manifest", false],
    ["manifest_error", "Lỗi manifest", false], ["steam_lookup_error", "Lỗi Steam", false], ["record_id", "Log ID", false],
  ],
};
const sortState = { overview: ["last_downloaded_at", true], local: ["mod_name", false], history: ["last_downloaded_at", true] };
let state = { config: {}, dashboard: [], history: [], local_mods: [] };
let preparedBatch = null;
let localRows = [];
let hanRegex;
try { hanRegex = new RegExp("\\p{Script=Han}", "gu"); } catch { hanRegex = /[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]/g; }

function latinOnly(value) { return String(value ?? "").replace(hanRegex, "").replace(/[\u3000\s]+/g, " ").trim(); }
function dateLabel(value) {
  if (!value) return "—";
  const date = typeof value === "number" ? new Date(value * 1000) : new Date(String(value));
  if (Number.isNaN(date.getTime())) return String(value);
  const day = String(date.getDate()).padStart(2, "0");
  const month = String(date.getMonth() + 1).padStart(2, "0");
  let hour = date.getHours() % 12; if (!hour) hour = 12;
  return `${day}/${month} @ ${hour}:${String(date.getMinutes()).padStart(2, "0")} ${date.getHours() < 12 ? "am" : "pm"}`;
}
function fieldValue(row, key) {
  const value = row?.[key];
  if (key === "last_downloaded_at" || key === "steam_updated_at") return dateLabel(value);
  return value === null || value === undefined || value === "" ? "—" : String(value);
}
function displayLabel(key, value) {
  if (key === "version_status") return ({ Updated: "Đã cập nhật", Downgraded: "Bản cũ hơn", Unchanged: "Không đổi", Unknown: "Chưa rõ" })[value] || value;
  return value;
}
function statusClass(value) {
  return ({ Updated: "updated", Downgraded: "downgraded", Unchanged: "unchanged", Unknown: "unknown" })[value] || "";
}
function setStatus(text, kind = "") {
  const line = $(".status-line");
  line.classList.toggle("busy", kind === "busy");
  line.classList.toggle("error", kind === "error");
  $("#status-text").textContent = text;
}
async function api(path, body) {
  const options = body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  const response = await fetch(path, options);
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(payload.error || `Yêu cầu thất bại (${response.status})`);
  return payload;
}
function navigate(page) {
  $$(".page").forEach(el => el.classList.toggle("active", el.id === `page-${page}`));
  $$(".nav-item").forEach(el => el.classList.toggle("active", el.dataset.page === page));
  $("#page-title").textContent = pages[page][0];
  $("#page-subtitle").textContent = pages[page][1];
  history.replaceState(null, "", `#${page}`);
}
function preferredColumns(tableKey) {
  const storageKey = `ziprepair-columns-${tableKey}`;
  try {
    const saved = JSON.parse(localStorage.getItem(storageKey) || "null");
    if (Array.isArray(saved)) return new Set(saved);
  } catch { /* use defaults */ }
  return new Set(columns[tableKey].filter(item => item[2]).map(item => item[0]));
}
function saveVisibleColumns(tableKey, visible) {
  localStorage.setItem(`ziprepair-columns-${tableKey}`, JSON.stringify([...visible]));
}
function renderColumnPicker(tableKey) {
  const target = $(`#${tableKey}-columns`);
  target.replaceChildren();
  const visible = preferredColumns(tableKey);
  columns[tableKey].forEach(([key, label]) => {
    const wrapper = document.createElement("label");
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox"; checkbox.checked = visible.has(key);
    checkbox.addEventListener("change", () => {
      const next = preferredColumns(tableKey);
      if (checkbox.checked) next.add(key); else next.delete(key);
      saveVisibleColumns(tableKey, next);
      renderTable(tableKey);
    });
    wrapper.append(checkbox, document.createTextNode(label));
    target.append(wrapper);
  });
}
function compareValues(a, b, latin) {
  if (typeof a === "number" && typeof b === "number") return a - b;
  const left = latin ? latinOnly(a) : String(a ?? "");
  const right = latin ? latinOnly(b) : String(b ?? "");
  return left.localeCompare(right, undefined, { numeric: true, sensitivity: "base" });
}
function sortValue(row, key) {
  if (key === "last_downloaded_at" || key === "steam_updated_at") {
    const date = typeof row?.[key] === "number" ? new Date(row[key] * 1000) : new Date(String(row?.[key] || ""));
    return Number.isNaN(date.getTime()) ? "" : date.getTime();
  }
  return fieldValue(row, key);
}
function makeCell(key, row) {
  const td = document.createElement("td");
  const raw = fieldValue(row, key);
  const value = displayLabel(key, raw);
  if (key === "name" || key === "mod_name") td.classList.add("primary-cell");
  if (key === "version_status") {
    const badge = document.createElement("span"); badge.className = `badge ${statusClass(raw)}`; badge.textContent = value; td.append(badge);
  } else td.textContent = value;
  return td;
}
function renderTable(tableKey) {
  const table = $(`#${tableKey}-table`);
  const search = $(`#${tableKey}-search`).value.trim();
  const latin = $(`#${tableKey}-latin`).checked;
  const query = (latin ? latinOnly(search) : search).toLocaleLowerCase();
  const visible = preferredColumns(tableKey);
  let rows = tableKey === "overview" ? [...state.dashboard] : tableKey === "local" ? [...localRows] : [...state.history];
  rows = rows.filter(row => {
    if (search && latin && !query) return false;
    if (!query) return true;
    return columns[tableKey].some(([key]) => {
      const value = fieldValue(row, key);
      return (latin ? latinOnly(value) : value).toLocaleLowerCase().includes(query);
    });
  });
  const [sortKey, reverse] = sortState[tableKey];
  rows.sort((a, b) => compareValues(sortValue(a, sortKey), sortValue(b, sortKey), latin) * (reverse ? -1 : 1));
  const thead = document.createElement("thead");
  const header = document.createElement("tr");
  columns[tableKey].forEach(([key, label]) => {
    const th = document.createElement("th");
    th.textContent = label;
    th.hidden = !visible.has(key);
    if (sortKey === key) th.classList.add("sorted");
    th.title = "Nhấn để sắp xếp";
    th.addEventListener("click", () => {
      sortState[tableKey] = [key, sortState[tableKey][0] === key ? !sortState[tableKey][1] : false];
      renderTable(tableKey);
    });
    header.append(th);
  });
  thead.append(header);
  const tbody = document.createElement("tbody");
  rows.forEach(row => {
    const tr = document.createElement("tr");
    columns[tableKey].forEach(([key]) => {
      const td = makeCell(key, row); td.hidden = !visible.has(key); tr.append(td);
    });
    tbody.append(tr);
  });
  table.replaceChildren(thead, tbody);
  const countNode = $(`#${tableKey}-count`);
  const sourceCount = tableKey === "overview" ? state.dashboard.length : tableKey === "local" ? localRows.length : state.history.length;
  countNode.textContent = `${rows.length.toLocaleString()} mục${rows.length !== sourceCount ? ` trong ${sourceCount.toLocaleString()}` : ""}${tableKey === "history" ? " · toàn bộ bản ghi log" : ""}`;
}
function updateSummary() {
  const total = state.dashboard.length;
  const updated = state.dashboard.filter(row => row.version_status === "Updated").length;
  const logs = state.history.length;
  $("#overview-summary").innerHTML = "";
  [["Mod đã theo dõi", total], ["Bản có cập nhật", updated], ["Bản ghi lịch sử", logs]].forEach(([label, value]) => {
    const card = document.createElement("div"); card.className = "summary-card";
    const title = document.createElement("span"); title.textContent = label;
    const number = document.createElement("strong"); number.textContent = Number(value).toLocaleString();
    card.append(title, number); $("#overview-summary").append(card);
  });
}
function renderAllTables() {
  ["overview", "local", "history"].forEach(renderTable);
  updateSummary();
}
function archiveLines() {
  return $("#archive-paths").value.split(/\r?\n/).map(line => line.trim().replace(/^"|"$/g, "")).filter(Boolean);
}
let configTimer;
function saveConfigSoon() {
  clearTimeout(configTimer);
  configTimer = setTimeout(async () => {
    const archives = archiveLines();
    const output = $("#output-root").value.trim();
    const localRoot = $("#local-root").value.trim();
    try {
      await api("/api/config", {
        mods_root: output, local_mods_root: localRoot || output,
        folder_name_mode: $(".mode.selected")?.dataset.mode || "smart",
        rename_zip: $("#rename-zip").checked,
        archives,
      });
    } catch (error) { console.warn("Could not save preferences:", error); }
  }, 450);
}
function applyState(payload) {
  state = payload;
  localRows = payload.local_mods || [];
  const config = payload.config || {};
  if (!$("#archive-paths").value && Array.isArray(config.archives)) $("#archive-paths").value = config.archives.join("\n");
  if (!$("#output-root").value) $("#output-root").value = config.mods_root || config.local_mods_root || "";
  if (!$("#local-root").value) $("#local-root").value = config.local_mods_root || config.mods_root || "";
  const mode = config.folder_name_mode || "smart";
  $$(".mode").forEach(button => button.classList.toggle("selected", button.dataset.mode === mode));
  $("#rename-zip").checked = Boolean(config.rename_zip) && mode !== "archive";
  $("#rename-zip").disabled = mode === "archive";
  $("#footer-log-path").textContent = `Log cục bộ: ${payload.log_path || ""}`;
  renderAllTables();
}
async function refreshData() {
  try { applyState(await api("/api/state")); }
  catch (error) { showResult(error.message, true); }
}
function showResult(message, isError = false, details = []) {
  const panel = $("#result-panel"); panel.classList.remove("hidden", "error");
  if (isError) panel.classList.add("error");
  panel.replaceChildren();
  const text = document.createElement("div"); text.textContent = message; panel.append(text);
  if (details.length) {
    const list = document.createElement("ul");
    details.forEach(item => { const li = document.createElement("li"); li.textContent = item; list.append(li); });
    panel.append(list);
  }
}
function showProgress(on) { $("#progress-wrap").classList.toggle("hidden", !on); $("#progress-bar").style.width = on ? "35%" : "0"; }
function conflictForm(batch) {
  preparedBatch = batch;
  const conflicts = batch.jobs.filter(job => job.conflict);
  if (!conflicts.length) return runPrepared(batch, {});
  const list = $("#conflict-list"); list.replaceChildren();
  conflicts.forEach(job => {
    const item = document.createElement("div"); item.className = "conflict-item";
    const detail = document.createElement("div");
    const title = document.createElement("strong"); title.textContent = job.archive;
    const path = document.createElement("small"); path.textContent = job.destination;
    detail.append(title, path);
    const select = document.createElement("select"); select.dataset.index = job.index;
    [["skip", "Bỏ qua ZIP này"], ["replace", "Thay thế folder cũ"], ["copy", "Thêm bản sao"]].forEach(([value, label]) => {
      const option = document.createElement("option"); option.value = value; option.textContent = label; select.append(option);
    });
    item.append(detail, select); list.append(item);
  });
  $("#conflict-dialog").showModal();
}
async function runPrepared(batch, actions) {
  $("#conflict-dialog").close();
  showProgress(true); $("#prepare-button").disabled = true; setStatus("Đang giải nén mod và ghi lịch sử…", "busy");
  try {
    const result = await api("/api/extract", { batch_id: batch.batch_id, actions });
    showProgress(false); $("#prepare-button").disabled = false;
    if (result.cancelled) { setStatus(result.message); return; }
    const renamed = [];
    (result.completed || []).forEach(item => {
      if (item.rename) {
        renamed.push(`${item.rename.old_path} → ${item.rename.new_path}`);
        const paths = archiveLines().map(path => path === item.rename.old_path ? item.rename.new_path : path);
        $("#archive-paths").value = paths.join("\n");
      }
    });
    if (result.completed?.length) $("#local-root").value = $("#output-root").value;
    await saveConfigNow(); await refreshData();
    const done = result.completed?.length || 0;
    const summary = `Hoàn tất ${done} ZIP · ${result.total_files || 0} file · ${(result.total_bytes || 0).toLocaleString()} byte${result.skipped ? ` · bỏ qua ${result.skipped}` : ""}.`;
    const extra = [...renamed, ...(result.warnings || [])];
    showResult(summary, result.warnings?.length > 0, extra);
    setStatus("Giải nén hoàn tất.");
  } catch (error) {
    showProgress(false); $("#prepare-button").disabled = false;
    showResult(error.message, true); setStatus("Không thể hoàn tất thao tác.", "error");
  }
}
async function saveConfigNow() {
  const mode = $(".mode.selected")?.dataset.mode || "smart";
  await api("/api/config", {
    mods_root: $("#output-root").value.trim(),
    local_mods_root: $("#local-root").value.trim() || $("#output-root").value.trim(),
    folder_name_mode: mode, rename_zip: $("#rename-zip").checked,
    archives: archiveLines(),
  });
}
async function prepare() {
  $("#result-panel").classList.add("hidden");
  const archives = archiveLines();
  if (!archives.length) { showResult("Thêm ít nhất một đường dẫn ZIP, mỗi đường dẫn một dòng.", true); return; }
  if (!$("#output-root").value.trim()) { showResult("Nhập đường dẫn đầy đủ đến thư mục Mods đích.", true); return; }
  const mode = $(".mode.selected")?.dataset.mode || "smart";
  showProgress(true); $("#prepare-button").disabled = true; setStatus("Đang kiểm tra ZIP và đọc manifest…", "busy");
  try {
    const batch = await api("/api/prepare", {
      archives, output_root: $("#output-root").value.trim(), mode,
      rename_archives: $("#rename-zip").checked,
    });
    showProgress(false); $("#prepare-button").disabled = false;
    if (batch.jobs.some(job => job.conflict)) conflictForm(batch);
    else await runPrepared(batch, {});
  } catch (error) {
    showProgress(false); $("#prepare-button").disabled = false;
    showResult(error.message, true); setStatus("Không thể chuẩn bị ZIP.", "error");
  }
}
async function scanLocal() {
  const root = $("#local-root").value.trim();
  if (!root) { setStatus("Nhập đường dẫn Mods cần quét.", "error"); return; }
  $("#scan-local").disabled = true;
  try {
    const result = await api("/api/scan", { mods_root: root });
    localRows = result.rows || []; $("#local-count").textContent = `${localRows.length.toLocaleString()} mục trong ${result.root}`;
    await saveConfigNow(); renderTable("local"); setStatus(`Đã quét ${localRows.length} folder Mods.`);
  } catch (error) { setStatus(error.message, "error"); }
  finally { $("#scan-local").disabled = false; }
}

$$(".nav-item").forEach(button => button.addEventListener("click", () => navigate(button.dataset.page)));
$("#refresh-all").addEventListener("click", refreshData);
$("#exit-app").addEventListener("click", async () => {
  if (!confirm("Dừng máy chủ ZipFolderRepair trên máy này?")) return;
  try { await api("/api/shutdown", {}); setStatus("Đã yêu cầu dừng máy chủ. Có thể đóng tab này."); }
  catch (error) { showResult(error.message, true); }
});
$("#prepare-button").addEventListener("click", prepare);
$("#scan-local").addEventListener("click", scanLocal);
$("#use-local-root").addEventListener("click", () => { $("#output-root").value = $("#local-root").value; saveConfigSoon(); });
$("#conflict-form").addEventListener("submit", event => {
  event.preventDefault();
  const actions = {}; $$("#conflict-list select").forEach(select => { actions[select.dataset.index] = select.value; });
  if (preparedBatch) runPrepared(preparedBatch, actions);
});
$("#cancel-batch").addEventListener("click", async () => {
  if (preparedBatch) {
    const first = preparedBatch.jobs.find(job => job.conflict);
    try { await api("/api/extract", { batch_id: preparedBatch.batch_id, actions: first ? { [first.index]: "cancel" } : {} }); } catch { /* dialog still closes */ }
  }
  $("#conflict-dialog").close(); preparedBatch = null;
});
$$(".mode").forEach(button => button.addEventListener("click", () => {
  $$(".mode").forEach(item => item.classList.toggle("selected", item === button));
  const archiveMode = button.dataset.mode === "archive";
  $("#rename-zip").disabled = archiveMode;
  if (archiveMode) $("#rename-zip").checked = false;
  $("#rename-hint").textContent = archiveMode ? "Đổi tên ZIP chỉ dùng trong chế độ Tự động, Steam hoặc Manifest." : "Không ghi đè file ZIP đã tồn tại.";
  saveConfigSoon();
}));
$("#rename-zip").addEventListener("change", saveConfigSoon);
["#archive-paths", "#output-root", "#local-root"].forEach(selector => $(selector).addEventListener("input", saveConfigSoon));
[["overview", "#overview-search", "#overview-latin"], ["local", "#local-search", "#local-latin"], ["history", "#history-search", "#history-latin"]].forEach(([key, search, latin]) => {
  $(search).addEventListener("input", () => renderTable(key));
  $(latin).addEventListener("change", () => renderTable(key));
  renderColumnPicker(key);
});
const initialPage = location.hash.slice(1);
if (pages[initialPage]) navigate(initialPage);
refreshData();
