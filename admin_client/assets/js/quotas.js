state.quotas = null;

async function loadQuotas() {
  const data = await apiFetch("/api/system/quotas");
  state.quotas = data;
  renderQuotas();
}

function renderQuotas() {
  const q = state.quotas;
  if (!q) return;

  const alertsBox = document.getElementById("globalAlertsBox");
  if (q.alerts?.length) {
    alertsBox.classList.remove("d-none");
    alertsBox.innerHTML = q.alerts.map((a) => `
      <div class="alert alert-${a.level === "critical" ? "danger" : "warning"} py-2 px-3 small mb-2" style="border-radius:14px;">
        <i class="bi bi-exclamation-triangle-fill me-2"></i><strong>${esc(a.service)}:</strong> ${esc(a.message)}
      </div>`).join("");
  } else {
    alertsBox.classList.add("d-none");
  }

  const cards = [
    ["ComfyUI Designer API", q.services.comfyui, "bi-gpu-card"],
    ["Cloudinary", q.services.cloudinary, "bi-cloud-check"],
    ["Turso SQL", q.services.turso, "bi-database"],
    ["Gemini AI", q.services.gemini, "bi-stars"],
    ["Hugging Face", q.services.huggingface, "bi-cpu"]
  ];

  document.getElementById("quotaCardsRow").innerHTML = cards.map(([title, s, icon]) => {
    const st = s?.status || "warning";
    let badgeText = st;
    if (title === "ComfyUI Designer API" && s) {
      badgeText = s.running ? "RUNNING" : "OFFLINE";
    }
    let extra = "";
    if (title === "Cloudinary" && s?.credits_pct !== undefined) {
      extra = `<div class="progress mt-2" style="height:6px;background:rgba(255,255,255,0.1);"><div class="progress-bar ${st === "critical" ? "bg-danger" : st === "warning" ? "bg-warning" : "bg-success"}" style="width:${Math.min(100, s.credits_pct)}%"></div></div>
         <div class="small text-secondary mt-2">Storage: ${s.storage_used_mb} MB • Bandwidth: ${s.bandwidth_used_mb} MB • Remaining: ${s.credits_remaining} credits</div>`;
    } else if (title === "ComfyUI Designer API" && s?.workflow) {
      extra = `<div class="small text-secondary mt-2 code-font">Workflow: ${esc(s.workflow)}</div>`;
    }
    return `
      <div class="col-md-6 col-xl-4">
        <div class="glass-card p-3 h-100">
          <div class="d-flex justify-content-between align-items-center mb-2">
            <div class="fw-bold"><i class="bi ${icon} me-2 text-gradient"></i>${title}</div>
            <span class="status-pill status-${esc(st)}">${esc(badgeText)}</span>
          </div>
          <div class="small text-secondary">${esc(s?.detail || "Unknown")}</div>
          ${extra}
        </div>
      </div>`;
  }).join("");

  updateInrCalculator();
  renderBudgetTrackers();
}

function updateInrCalculator() {
  const c = state.quotas?.services?.cloudinary || {};
  const used = Number(c.credits_used || 0);
  const baseInr = Number(document.getElementById("calcBaseInr").value || 0);
  const included = Number(document.getElementById("calcIncludedCredits").value || 25);
  const rateInr = Number(document.getElementById("calcRateInr").value || 0);
  const overageCredits = Math.max(0, used - included);
  const estTotal = baseInr + overageCredits * rateInr;
  document.getElementById("inrEstimateBox").innerHTML = `
    <div class="d-flex justify-content-between small mb-1"><span>Cloudinary Credits Used:</span><strong>${used.toFixed(2)}</strong></div>
    <div class="d-flex justify-content-between small mb-1"><span>Overage Credits (&gt; ${included}):</span><strong>${overageCredits.toFixed(2)}</strong></div>
    <div class="d-flex justify-content-between fs-5 fw-bold mt-2 pt-2 border-top border-secondary border-opacity-25">
      <span>Estimated Monthly Total:</span><span class="text-gradient">₹ ${estTotal.toFixed(2)}</span>
    </div>`;
}

function renderBudgetTrackers() {
  const saved = JSON.parse(localStorage.getItem("qikink_budget_trackers") || '{"gemini":{"baseline":1000,"used":0},"hf":{"baseline":500,"used":0}}');
  const box = document.getElementById("budgetTrackersBox");
  box.innerHTML = ["gemini", "hf"].map((key) => {
    const label = key === "gemini" ? "Gemini Budget / Credits" : "Hugging Face Credits (INR / USD)";
    const b = Number(saved[key]?.baseline || 0);
    const u = Number(saved[key]?.used || 0);
    const rem = Math.max(0, b - u);
    return `
      <div class="p-3 rounded-4" style="background:rgba(0,0,0,0.25);border:1px solid var(--glass-border);">
        <div class="d-flex justify-content-between small fw-semibold mb-2">
          <span>${label}</span>
          <span>Remaining: <strong class="text-gradient">${rem.toFixed(2)}</strong></span>
        </div>
        <div class="row g-2">
          <div class="col-6"><input type="number" class="form-control form-control-sm" placeholder="Baseline" value="${b}" onchange="updateTracker('${key}','baseline',this.value)" /></div>
          <div class="col-6"><input type="number" class="form-control form-control-sm" placeholder="Used" value="${u}" onchange="updateTracker('${key}','used',this.value)" /></div>
        </div>
      </div>`;
  }).join("");
}

window.updateTracker = (key, field, val) => {
  const saved = JSON.parse(localStorage.getItem("qikink_budget_trackers") || '{"gemini":{"baseline":1000,"used":0},"hf":{"baseline":500,"used":0}}');
  saved[key] = saved[key] || { baseline: 0, used: 0 };
  saved[key][field] = Number(val || 0);
  localStorage.setItem("qikink_budget_trackers", JSON.stringify(saved));
  renderBudgetTrackers();
};

["calcBaseInr", "calcIncludedCredits", "calcRateInr"].forEach((id) => {
  document.getElementById(id).addEventListener("input", updateInrCalculator);
});

initLayout("quotas", loadQuotas);
