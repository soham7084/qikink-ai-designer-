async function loadAdmins() {
  const data = await apiFetch("/api/admins");
  state.admin = data.current;
  state.admins = data.admins || [];
  const isSuper = String(state.admin?.role || "").toUpperCase() === "SUPER_ADMIN";
  const ctrl = document.getElementById("superAdminControls");
  ctrl.classList.toggle("d-none", !isSuper);
  if (isSuper) {
    document.getElementById("maxAdminsInput").value = data.max_admins || 3;
    document.getElementById("adminSlotsInfo").textContent = `Active Admins: ${data.active_count || 0} / Max Allowed: ${data.max_admins || 3}`;
  }

  const pendingAdmins = state.admins.filter((a) => String(a.status || "").toUpperCase() === "PENDING");
  const reqCard = document.getElementById("pendingRequestsCard");
  const reqList = document.getElementById("pendingRequestsList");
  const reqCnt = document.getElementById("pendingReqCount");
  if (reqCard && reqList && reqCnt) {
    reqCnt.textContent = pendingAdmins.length;
    reqCard.classList.toggle("d-none", !(isSuper && pendingAdmins.length > 0));
    reqList.innerHTML = pendingAdmins.map((a) => `
      <div class="col-md-4">
        <div class="glass-card p-3 h-100 d-flex flex-column" style="border-color:rgba(255,127,39,0.35);">
          <div class="d-flex justify-content-between align-items-center mb-2">
            <strong>${esc(a.name)}</strong>
            <span class="status-pill status-AWAITING_HUMAN">PENDING</span>
          </div>
          <div class="small text-secondary code-font">${esc(a.email || "-")}</div>
          <div class="small text-secondary code-font">${esc(a.phone || "-")}</div>
          <div class="d-flex gap-2 mt-3 pt-2 border-top border-secondary border-opacity-25">
            <button class="btn btn-approve btn-sm flex-fill" onclick="setAdminStatus(${a.id}, 'ACTIVE')">Accept Request</button>
            <button class="btn btn-reject btn-sm" onclick="removeAdmin(${a.id})" title="Decline & Remove">Decline</button>
          </div>
        </div>
      </div>`).join("");
  }

  document.getElementById("adminsListContainer").innerHTML = state.admins.map((a) => {
    const isMe = (a.email && a.email === state.admin?.email) || (a.phone && a.phone === state.admin?.phone);
    const isTargetSuper = String(a.role || "").toUpperCase() === "SUPER_ADMIN";
    const st = String(a.status || "ACTIVE").toUpperCase();
    const stCls = st === "ACTIVE" ? "status-APPROVED" : st === "PENDING" ? "status-AWAITING_HUMAN" : "status-REJECTED";
    const actionsHtml = (isSuper && !isTargetSuper) ? `
      <div class="d-flex gap-2 mt-3 pt-2 border-top border-secondary border-opacity-25">
        ${st !== "ACTIVE" ? `<button class="btn btn-approve btn-sm flex-fill" onclick="setAdminStatus(${a.id}, 'ACTIVE')">Approve Access</button>` : `<button class="btn btn-reject btn-sm flex-fill" onclick="setAdminStatus(${a.id}, 'REVOKED')">Revoke</button>`}
        <button class="btn btn-glass btn-sm" onclick="removeAdmin(${a.id})" title="Delete"><i class="bi bi-trash"></i></button>
      </div>` : "";
    return `
      <div class="col-md-4">
        <div class="glass-card p-3 h-100 d-flex flex-column">
          <div class="d-flex justify-content-between align-items-center mb-2 gap-1">
            <strong>${esc(a.name)}</strong>
            <div class="d-flex gap-1">
              <span class="status-pill ${isTargetSuper ? "status-ok" : "status-READY_FOR_GPU"}">${isTargetSuper ? "SUPER ADMIN" : "ADMIN"}</span>
              <span class="status-pill ${stCls}">${esc(st)}</span>
            </div>
          </div>
          <div class="small text-secondary code-font">${esc(a.email || "-")}</div>
          <div class="small text-secondary code-font">${esc(a.phone || "-")}</div>
          <div class="small text-secondary mt-1">${isMe ? "Current Session" : esc(a.password_mode || "")}</div>
          ${actionsHtml}
        </div>
      </div>`;
  }).join("");
}

window.setAdminStatus = async (id, status) => {
  try {
    await apiFetch(`/api/admins/${id}/status`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ status })
    });
    showToast(`Admin #${id} updated to ${status}.`);
    await loadAdmins();
  } catch (err) {
    showToast(err.message, "danger");
  }
};

window.removeAdmin = async (id) => {
  try {
    await apiFetch(`/api/admins/${id}`, { method: "DELETE" });
    showToast(`Admin #${id} removed.`);
    await loadAdmins();
  } catch (err) {
    showToast(err.message, "danger");
  }
};

document.getElementById("saveMaxAdminsBtn").addEventListener("click", async () => {
  const maxVal = Number(document.getElementById("maxAdminsInput").value || 3);
  try {
    const res = await apiFetch("/api/admins/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ max_admins: maxVal })
    });
    showToast(`Max allowed admins updated to ${res.max_admins}.`);
    await loadAdmins();
  } catch (err) {
    showToast(err.message, "danger");
  }
});

document.getElementById("adminsLogoutBtn").addEventListener("click", () => {
  document.getElementById("sidebarLogoutBtn")?.click();
});

initLayout("admins", loadAdmins);
