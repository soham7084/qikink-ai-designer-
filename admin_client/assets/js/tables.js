state.tableName = "design_jobs";
state.tablePage = 1;
state.tableSearchCol = "";
state.tableColQuery = "";
state.tableData = null;

async function loadTable() {
  const qs = new URLSearchParams({
    page: String(state.tablePage),
    page_size: "25",
    col: state.tableSearchCol,
    col_q: state.tableColQuery
  });
  const data = await apiFetch(`/api/tables/${encodeURIComponent(state.tableName)}?${qs.toString()}`);
  state.tableData = data;
  const cols = data.columns || [];
  const colSel = document.getElementById("tableSearchCol");
  if (colSel) {
    const prev = state.tableSearchCol && cols.includes(state.tableSearchCol) ? state.tableSearchCol : "";
    state.tableSearchCol = prev;
    colSel.innerHTML = `<option value="">All columns</option>` +
      cols.map((c) => `<option value="${esc(c)}" ${c === prev ? "selected" : ""}>${esc(c)}</option>`).join("");
  }
  const sc = data.status_counts || {};
  document.getElementById("tableStatusSummary").innerHTML = [
    ["APPROVED", sc.APPROVED || 0, "status-APPROVED"],
    ["IN_PROGRESS", sc.IN_PROGRESS || 0, "status-warning"],
    ["READY_FOR_GPU", sc.READY_FOR_GPU || 0, "status-READY_FOR_GPU"],
    ["AWAITING_HUMAN", sc.AWAITING_HUMAN || 0, "status-AWAITING_HUMAN"],
    ["REJECTED", sc.REJECTED || 0, "status-REJECTED"]
  ].map(([lbl, n, cls]) => `
    <div class="col-6 col-md-auto">
      <div class="glass-card px-3 py-2 d-flex align-items-center gap-2">
        <span class="status-pill ${cls}">${lbl}</span><strong>${n}</strong>
      </div>
    </div>`).join("");

  const rows = data.rows || [];
  document.getElementById("tablePaginationInfo").textContent = `Page ${data.page} • Showing ${rows.length} of ${data.total} row(s)`;
  document.getElementById("tablePrevBtn").disabled = data.page <= 1;
  document.getElementById("tableNextBtn").disabled = data.page * data.page_size >= data.total;

  if (!rows.length) {
    document.getElementById("tableViewerContainer").innerHTML = `<div class="small text-secondary py-3">No rows found in ${esc(state.tableName)}.</div>`;
    return;
  }
  document.getElementById("tableViewerContainer").innerHTML = `
    <table class="table table-dark table-hover table-sm mb-0 turso-full-table">
      <thead><tr>${cols.map((c) => `<th>${esc(c)}</th>`).join("")}</tr></thead>
      <tbody>
        ${rows.map((r) => `<tr>${cols.map((c) => `<td class="code-font">${esc(r[c] === null || r[c] === undefined ? "" : r[c])}</td>`).join("")}</tr>`).join("")}
      </tbody>
    </table>`;
}

async function downloadCurrentTableCsv() {
  const headers = state.token ? { Authorization: `Bearer ${state.token}` } : {};
  const res = await fetch(`${state.apiBase}/api/tables/${encodeURIComponent(state.tableName)}.csv`, {
    credentials: "include",
    headers
  });
  if (!res.ok) { showToast(`CSV download failed (HTTP ${res.status})`, "danger"); return; }
  const blob = await res.blob();
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `${state.tableName}.csv`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

const tableNameFilter = document.getElementById("tableNameFilterInput");
if (tableNameFilter) {
  tableNameFilter.addEventListener("input", (e) => {
    const q = e.target.value.trim().toLowerCase();
    document.querySelectorAll("#tableSelectorPills .filter-pill").forEach((b) => {
      const name = String(b.dataset.table || "").toLowerCase();
      b.classList.toggle("d-none", Boolean(q) && !name.includes(q));
    });
  });
  tableNameFilter.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      const firstVisible = document.querySelector("#tableSelectorPills .filter-pill:not(.d-none)");
      if (firstVisible) firstVisible.click();
    }
  });
}

document.querySelectorAll("#tableSelectorPills .filter-pill").forEach((b) => {
  b.addEventListener("click", () => {
    state.tableName = b.dataset.table;
    state.tablePage = 1;
    state.tableSearchCol = "";
    state.tableColQuery = "";
    document.getElementById("tableSearchCol").value = "";
    document.getElementById("tableColQueryInput").value = "";
    document.querySelectorAll("#tableSelectorPills .filter-pill").forEach((x) => x.classList.toggle("active", x === b));
    loadTable();
  });
});
document.getElementById("tableSearchCol").addEventListener("change", (e) => { state.tableSearchCol = e.target.value; state.tablePage = 1; loadTable(); });
document.getElementById("tableColQueryInput").addEventListener("input", (e) => { state.tableColQuery = e.target.value; state.tablePage = 1; loadTable(); });
document.getElementById("tablePrevBtn").addEventListener("click", () => { if (state.tablePage > 1) { state.tablePage--; loadTable(); } });
document.getElementById("tableNextBtn").addEventListener("click", () => { state.tablePage++; loadTable(); });
document.getElementById("downloadCsvBtn").addEventListener("click", downloadCurrentTableCsv);

initLayout("tables", loadTable);
