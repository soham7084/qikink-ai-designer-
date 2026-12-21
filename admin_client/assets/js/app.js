const state = {
  apiBase: "http://127.0.0.1:8765",
  token: localStorage.getItem("qikink_admin_bearer") || "",
  activeTab: "quotas",
  admin: null,
  admins: [],
  quotas: null,
  jobs: [],
  reviewSearch: "",
  reviewView: "split",
  selectedJobId: null,
  activePreview: "print",
  checkerTheme: "dark",
  assets: [],
  assetFilter: "APPROVED",
  assetCounts: {},
  tableName: "design_jobs",
  tablePage: 1,
  tableQuery: "",
  tableData: null,
  pipelineStatusFilter: "ALL",
  pipelineSearch: "",
  pipelineData: null,
  pipelinePollTimer: null,
  busy: false
};

const esc = (s) => String(s || "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
const escJs = (s) => esc(String(s || "").replace(/\\/g, "\\\\").replace(/'/g, "\\'"));
const safeUrl = (u) => (/^(https?:\/\/|data:image\/)/i.test(String(u || "").trim()) ? u : "");

function showToast(msg, kind = "success") {
  const el = document.getElementById("globalToast");
  el.className = `alert alert-${kind} py-2 px-3 small mb-3`;
  el.textContent = msg;
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => el.classList.add("d-none"), 4500);
}

async function apiFetch(path, opts = {}) {
  const headers = { ...(opts.headers || {}) };
  if (state.token) headers.Authorization = `Bearer ${state.token}`;
  const res = await fetch(`${state.apiBase}${path}`, {
    credentials: "include",
    cache: "no-store",
    ...opts,
    headers
  });
  const data = await res.json().catch(() => ({}));
  if (res.status === 401) {
    logoutLocal();
    throw new Error(data.error || "Session expired. Please sign in.");
  }
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

function showAuthMode(mode = "login") {
  const isSignup = mode === "signup";
  document.getElementById("loginForm").classList.toggle("d-none", isSignup);
  document.getElementById("signupForm").classList.toggle("d-none", !isSignup);
  document.getElementById("showLoginTabBtn").classList.toggle("active", !isSignup);
  document.getElementById("showSignupTabBtn").classList.toggle("active", isSignup);
  document.getElementById("loginError").classList.add("d-none");
}

function showLogin(mode = "login") {
  document.getElementById("appShell").classList.add("d-none");
  document.getElementById("loginView").classList.remove("d-none");
  showAuthMode(mode);
}

function showShell() {
  document.getElementById("loginView").classList.add("d-none");
  document.getElementById("appShell").classList.remove("d-none");
  document.getElementById("sidebarAdminEmail").textContent = state.admin?.email || state.admin?.phone || "";
}

function logoutLocal() {
  state.token = "";
  localStorage.removeItem("qikink_admin_bearer");
  showLogin("login");
}

async function boot() {
  const collapsed = localStorage.getItem("qikink_admin_sidebar_collapsed") === "1";
  document.getElementById("leftSidebar").classList.toggle("collapsed", collapsed);

  if (!state.token) {
    try {
      const h = await fetch(`${state.apiBase}/api/health`).then((r) => r.json());
      showLogin(h.admins_configured === 0 ? "signup" : "login");
    } catch {
      showLogin("login");
    }
    return;
  }
  try {
    const me = await apiFetch("/api/auth/me");
    state.admin = me.admin;
    state.admins = me.admins || [];
    showShell();
    await loadCurrentTab();
  } catch {
    showLogin("login");
  }
}

function switchTab(tab) {
  state.activeTab = tab;
  if (tab !== "pipeline" && state.pipelinePollTimer) {
    clearInterval(state.pipelinePollTimer);
    state.pipelinePollTimer = null;
  }
  document.querySelectorAll("[data-tab]").forEach((el) => el.classList.toggle("active", el.dataset.tab === tab));
  ["quotas", "pipeline", "review", "assets", "tables", "admins"].forEach((t) => {
    document.getElementById(`tab-${t}`).classList.toggle("d-none", t !== tab);
  });
  loadCurrentTab();
}

async function loadCurrentTab() {
  if (state.activeTab === "quotas") await loadQuotas();
  else if (state.activeTab === "pipeline") await loadPipelineStatus();
  else if (state.activeTab === "review") await loadReviewQueue();
  else if (state.activeTab === "assets") await loadAssets();
  else if (state.activeTab === "tables") await loadTable();
  else if (state.activeTab === "admins") await loadAdmins();
}

async function loadPipelineStatus() {
  const qs = new URLSearchParams({ status: state.pipelineStatusFilter || "ALL" });
  const data = await apiFetch(`/api/pipeline/status?${qs.toString()}`);
  state.pipelineData = data;
  renderPipeline();

  const shouldPoll = state.activeTab === "pipeline" && Boolean(data.worker && data.worker.running);
  if (shouldPoll && !state.pipelinePollTimer) {
    state.pipelinePollTimer = setInterval(() => {
      if (state.activeTab === "pipeline") loadPipelineStatus().catch(() => {});
    }, 2500);
  } else if (!shouldPoll && state.pipelinePollTimer) {
    clearInterval(state.pipelinePollTimer);
    state.pipelinePollTimer = null;
  }
}

function renderPipeline() {
  const data = state.pipelineData;
  if (!data) return;
  const enabled = Boolean(data.pipeline_enabled);
  const w = data.worker || {};
  const counts = data.status_counts || {};

  const sw = document.getElementById("pipelineMasterSwitch");
  const swLabel = document.getElementById("pipelineSwitchLabel");
  const badge = document.getElementById("pipelineStateBadge");
  const runQueueBtn = document.getElementById("runQueueBtn");
  sw.checked = enabled;
  swLabel.textContent = enabled ? "ON" : "OFF";

  if (w.stopping_after_current) {
    badge.className = "badge rounded-pill text-bg-warning";
    badge.textContent = "STOPPING AFTER CURRENT JOB";
  } else if (w.running) {
    badge.className = "badge rounded-pill text-bg-success";
    badge.textContent = "RUNNING";
  } else if (enabled) {
    badge.className = "badge rounded-pill text-bg-primary";
    badge.textContent = "ONLINE (READY)";
  } else {
    badge.className = "badge rounded-pill text-bg-danger";
    badge.textContent = "PAUSED (OFF)";
  }

  runQueueBtn.disabled = !enabled || Boolean(w.running);

  document.getElementById("plCntQueued").textContent = counts.READY_FOR_GPU || 0;
  document.getElementById("plCntRunning").textContent = counts.IN_PROGRESS || 0;
  document.getElementById("plCntAwaiting").textContent = counts.AWAITING_HUMAN || 0;
  document.getElementById("plCntApproved").textContent = counts.APPROVED || 0;
  document.getElementById("plCntRejected").textContent = counts.REJECTED || 0;

  const timing = w.running
    ? `Started: ${w.started_at || ""}`
    : (w.finished_at ? `Last finished: ${w.finished_at}` : "Idle");
  document.getElementById("workerTimingText").textContent = timing;

  const stageMap = {
    idle: 0,
    starting: 10,
    claimed: 20,
    generating: 45,
    reviewing: 70,
    scored: 85,
    completed: 100,
    pipeline_off: 100,
    error: 100,
  };
  const pct = w.running ? (stageMap[w.stage] || 30) : (w.stage === "completed" ? 100 : 0);
  const activeMeta = w.active_job_id
    ? `<span class="badge text-bg-info me-2">${esc(w.active_job_id)}</span>` +
      (w.active_category ? `<span class="badge text-bg-secondary me-2">${esc(w.active_category)}</span>` : "") +
      (w.active_colour ? `<span class="badge text-bg-dark me-2">${esc(w.active_colour)}</span>` : "")
    : "";

  document.getElementById("workerProgressBody").innerHTML = `
    <div class="d-flex flex-wrap align-items-center justify-content-between gap-2 mb-2">
      <div>${activeMeta}<span class="fw-semibold">${esc(w.message || "Idle")}</span></div>
      <div class="small text-secondary code-font">
        Stage: ${esc(w.stage || "idle")}${w.attempt ? ` · Attempt ${w.attempt}/${w.max_attempts || 3}` : ""}${w.score != null ? ` · Score ${w.score}/10` : ""}
      </div>
    </div>
    <div class="progress" style="height:8px;background:rgba(255,255,255,0.08);">
      <div class="progress-bar ${w.stopping_after_current ? "bg-warning" : "bg-info"}" role="progressbar" style="width:${pct}%"></div>
    </div>
  `;

  const evs = Array.isArray(w.recent_events) ? w.recent_events : [];
  document.getElementById("workerEventsLog").innerHTML = evs.length
    ? evs.map((ev) => `<div class="py-1 border-bottom border-secondary border-opacity-10"><span class="text-secondary">[${esc(ev.time)}]</span> ${ev.job_id ? `<span class="text-info">${esc(ev.job_id)}</span> ` : ""}<span class="text-warning">${esc(ev.stage)}</span> — ${esc(ev.message)}</div>`).join("")
    : '<span class="text-secondary">No worker activity logged in this session yet.</span>';

  const q = (state.pipelineSearch || "").trim().toLowerCase();
  const jobs = (data.jobs || []).filter((j) => {
    if (!q) return true;
    return [j.job_id, j.category, j.target_colour, j.print_method, j.design_title, j.status]
      .some((v) => String(v || "").toLowerCase().includes(q));
  });

  const cont = document.getElementById("pipelineJobsContainer");
  if (!jobs.length) {
    cont.innerHTML = '<div class="text-secondary small">No design jobs match this filter.</div>';
    return;
  }

  cont.innerHTML = `
    <table class="table table-dark table-hover table-sm align-middle mb-0">
      <thead>
        <tr>
          <th>Job ID</th>
          <th>Product</th>
          <th>Colour</th>
          <th>Method</th>
          <th>Title</th>
          <th>Status</th>
          <th>Score</th>
          <th>Attempts</th>
          <th class="text-end">Action</th>
        </tr>
      </thead>
      <tbody>
        ${jobs.map((j) => {
          const isRunningThis = Boolean(j.is_active);
          const statusCls =
            j.status === "APPROVED" ? "text-bg-success" :
            j.status === "REJECTED" ? "text-bg-danger" :
            j.status === "IN_PROGRESS" ? "text-bg-warning" :
            j.status === "AWAITING_HUMAN" ? "text-bg-info" : "text-bg-secondary";
          const canRun = enabled && !w.running && j.status !== "IN_PROGRESS";
          const btnLabel = j.status === "READY_FOR_GPU" ? "Run Job" : "Re-run Job";
          return `
            <tr>
              <td class="code-font">${esc(j.job_id)}</td>
              <td class="fw-semibold">${esc(j.category)}</td>
              <td>${esc(j.target_colour || "—")}</td>
              <td class="text-uppercase small">${esc(j.print_method || "dtf")}</td>
              <td class="small" style="max-width:220px;">${esc(j.design_title || "—")}</td>
              <td>
                <span class="badge ${statusCls}">${esc(j.status)}</span>
                ${isRunningThis ? `<div class="small text-warning mt-1">${esc(w.stage || "running")}</div>` : ""}
              </td>
              <td>${j.art_director_score != null ? `${j.art_director_score}/10` : "—"}</td>
              <td>${j.attempt_count || 0}</td>
              <td class="text-end">
                <button class="btn btn-gradient btn-sm px-2 py-1" type="button"
                  ${canRun ? "" : "disabled"}
                  onclick="runPipelineJob('${escJs(j.job_id)}')">
                  <i class="bi bi-play-fill me-1"></i>${isRunningThis ? "Running..." : btnLabel}
                </button>
              </td>
            </tr>
          `;
        }).join("")}
      </tbody>
    </table>
  `;
}

async function togglePipelineSwitch(enabled) {
  try {
    const res = await apiFetch("/api/pipeline/toggle", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled }),
    });
    showToast(res.message, res.stopping_after_current ? "warning" : "success");
    await loadPipelineStatus();
  } catch (err) {
    showToast(err.message, "danger");
    await loadPipelineStatus();
  }
}

async function runPipelineJob(jobId = null) {
  try {
    const res = await apiFetch("/api/pipeline/run", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(jobId ? { job_id: jobId } : {}),
    });
    showToast(res.message);
    await loadPipelineStatus();
  } catch (err) {
    showToast(err.message, "danger");
  }
}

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

async function loadReviewQueue() {
  const data = await apiFetch("/api/jobs/awaiting");
  state.jobs = data.jobs || [];
  document.getElementById("topQueueBadge").textContent = state.jobs.length;
  if (!state.jobs.some((j) => j.job_id === state.selectedJobId)) {
    state.selectedJobId = state.jobs[0]?.job_id || null;
    state.activePreview = "print";
  }
  renderReview();
}

function renderReview() {
  const q = state.reviewSearch.trim().toLowerCase();
  const filtered = state.jobs.filter((j) => !q || j.job_id.toLowerCase().includes(q) || j.product_code.toLowerCase().includes(q));
  const splitEl = document.getElementById("reviewSplitContainer");
  const gridEl = document.getElementById("reviewGridContainer");
  if (state.reviewView === "grid") {
    splitEl.classList.add("d-none"); gridEl.classList.remove("d-none");
    gridEl.innerHTML = filtered.length ? filtered.map((j) => `
      <div class="col-sm-6 col-lg-4">
        <div class="glass-card p-3 h-100" style="cursor:pointer;" onclick="openReviewJob('${escJs(j.job_id)}')">
          <img src="${esc(safeUrl(j.print_file))}" class="grid-card-img w-100 mb-2" />
          <div class="code-font small text-secondary">${esc(j.job_id)} • ${esc(j.product_code)}</div>
          <div class="fw-bold">${esc(j.article_name)}</div>
        </div>
      </div>`).join("") : `<div class="col-12"><div class="glass-card p-5 text-center text-secondary">No AWAITING_HUMAN jobs.</div></div>`;
    return;
  }

  splitEl.classList.remove("d-none"); gridEl.classList.add("d-none");
  if (!filtered.length) {
    splitEl.innerHTML = `<div class="glass-card p-5 text-center text-secondary"><i class="bi bi-check2-all fs-1 d-block mb-2 text-success"></i>No products awaiting human review.</div>`;
    return;
  }

  const idx = Math.max(0, filtered.findIndex((j) => j.job_id === state.selectedJobId));
  const job = filtered[idx];
  state.selectedJobId = job.job_id;
  const mockEntries = Object.entries(job.mockups || {});
  const previewUrl = state.activePreview !== "print" && job.mockups?.[state.activePreview] ? job.mockups[state.activePreview] : job.print_file;

  splitEl.innerHTML = `
    <div class="row g-4">
      <div class="col-lg-7">
        <div class="glass-card p-3 p-md-4">
          <div class="d-flex justify-content-between align-items-center mb-3">
            <span class="small text-secondary">${esc(state.activePreview === "print" ? "Transparent Print PNG" : `Mockup: ${state.activePreview}`)}</span>
            <div class="btn-group btn-group-sm">
              <button class="btn btn-glass ${state.checkerTheme === "dark" ? "active" : ""}" onclick="setChecker('dark')">Dark Grid</button>
              <button class="btn btn-glass ${state.checkerTheme === "light" ? "active" : ""}" onclick="setChecker('light')">Light Grid</button>
            </div>
          </div>
          <div class="preview-stage ${state.checkerTheme === "light" ? "checker-light" : "checker-dark"} mb-3">
            <img src="${esc(safeUrl(previewUrl))}" alt="${esc(job.job_id)}" />
          </div>
          <div class="d-flex gap-2 overflow-auto pb-1">
            <button class="thumb-btn ${state.activePreview === "print" ? "active" : ""}" onclick="setPreview('print')">
              <img src="${esc(safeUrl(job.print_file))}" style="object-fit:contain;" /><span>Design PNG</span>
            </button>
            ${mockEntries.map(([k, u]) => `
              <button class="thumb-btn ${state.activePreview === k ? "active" : ""}" onclick="setPreview('${escJs(k)}')">
                <img src="${esc(safeUrl(u))}" /><span>${esc(k)}</span>
              </button>`).join("")}
          </div>
          <div class="d-flex justify-content-between mt-3 pt-3 border-top border-secondary border-opacity-25">
            <button class="btn btn-glass btn-sm" ${idx === 0 ? "disabled" : ""} onclick="selectReviewIdx(${idx - 1})">Previous</button>
            <span class="small text-secondary code-font">${idx + 1} / ${filtered.length}</span>
            <button class="btn btn-glass btn-sm" ${idx === filtered.length - 1 ? "disabled" : ""} onclick="selectReviewIdx(${idx + 1})">Next</button>
          </div>
        </div>
      </div>
      <div class="col-lg-5">
        <div class="glass-card p-3 p-md-4 d-flex flex-column gap-3">
          <div class="d-flex justify-content-between">
            <div><div class="code-font small text-secondary">${esc(job.job_id)}</div><h2 class="h5 fw-bold mb-0">${esc(job.article_name)}</h2></div>
            <span class="status-pill status-AWAITING_HUMAN">${esc(job.product_code)} • ${esc(job.print_type)}</span>
          </div>
          <div class="small">
            <div class="text-secondary fw-semibold">AI Critique (${job.art_director_score}/10)</div>
            <p class="mb-2" style="white-space:pre-line;">${esc(job.critique_notes || "None")}</p>
            <div class="text-secondary fw-semibold">Human Feedback History</div>
            <p class="mb-2" style="white-space:pre-line;">${esc(job.human_feedback || "None yet")}</p>
          </div>
          <textarea id="reviewFeedbackInput" class="form-control small" rows="3" placeholder="Optional approval note or feedback/rejection cause..."></textarea>
          <div class="d-grid gap-2">
            <button class="btn btn-approve py-2" onclick="decideJob('${escJs(job.job_id)}','approve')">Approve (Move to approved/)</button>
            <button class="btn btn-regen py-2" onclick="decideJob('${escJs(job.job_id)}','regenerate')">Regenerate with Feedback</button>
            <button class="btn btn-reject py-2" onclick="decideJob('${escJs(job.job_id)}','reject')">Reject &amp; Remember Cause</button>
          </div>
        </div>
      </div>
    </div>`;
}

window.setChecker = (t) => { state.checkerTheme = t; renderReview(); };
window.setPreview = (m) => { state.activePreview = m; renderReview(); };
window.selectReviewIdx = (i) => { state.selectedJobId = state.jobs[i]?.job_id || null; state.activePreview = "print"; renderReview(); };
window.openReviewJob = (id) => { state.selectedJobId = id; state.reviewView = "split"; state.activePreview = "print"; renderReview(); };
window.decideJob = async (jobId, action) => {
  if (state.busy) return;
  const fb = document.getElementById("reviewFeedbackInput")?.value.trim() || "";
  if (action === "regenerate" && !fb) { showToast("Feedback is required to regenerate.", "warning"); return; }
  state.busy = true;
  try {
    const res = await apiFetch(`/api/jobs/${encodeURIComponent(jobId)}/decision`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action, feedback: fb })
    });
    state.jobs = state.jobs.filter((j) => j.job_id !== jobId);
    document.getElementById("topQueueBadge").textContent = state.jobs.length;
    showToast(`${jobId} -> ${action.toUpperCase()} (${res.moved?.length || 0} moved).`);
    renderReview();
  } catch (err) {
    showToast(err.message, "danger");
  } finally {
    state.busy = false;
  }
};

async function loadAssets() {
  const data = await apiFetch(`/api/assets?status=${encodeURIComponent(state.assetFilter)}`);
  state.assets = data.assets || [];
  state.assetCounts = data.counts || {};
  document.getElementById("assetCntApproved").textContent = state.assetCounts.APPROVED || 0;
  document.getElementById("assetCntRejected").textContent = state.assetCounts.REJECTED || 0;
  document.getElementById("assetCntPending").textContent = state.assetCounts.AWAITING_HUMAN || 0;

  const box = document.getElementById("assetsGalleryContainer");
  if (!state.assets.length) {
    box.innerHTML = `<div class="col-12"><div class="glass-card p-5 text-center text-secondary">No Cloudinary assets found for ${esc(state.assetFilter)}.</div></div>`;
    return;
  }
  box.innerHTML = state.assets.map((item) => {
    const mockupsHtml = Object.entries(item.mockups || {}).map(([k, u]) => `
      <a href="${esc(u)}" target="_blank" class="text-decoration-none">
        <img src="${esc(safeUrl(u))}" title="${esc(k)}" style="width:74px;height:88px;object-fit:cover;border-radius:8px;border:1px solid var(--glass-border);" />
      </a>`).join("");
    return `
      <div class="col-md-6 col-xl-4">
        <div class="glass-card p-3 h-100 d-flex flex-column gap-2">
          <div class="d-flex justify-content-between align-items-center">
            <span class="code-font small fw-bold">${esc(item.job_id)} • ${esc(item.product_code)}</span>
            <span class="status-pill status-${esc(item.status)}">${esc(item.status)}</span>
          </div>
          <div class="d-flex gap-2 align-items-start flex-wrap">
            <a href="${esc(item.print_file)}" target="_blank">
              <img src="${esc(safeUrl(item.print_file))}" style="width:110px;height:110px;object-fit:contain;background:#161422;border-radius:10px;padding:6px;" />
            </a>
            <div class="d-flex gap-2 flex-wrap">${mockupsHtml || '<span class="small text-secondary">No mockups</span>'}</div>
          </div>
          <div class="small text-secondary">${esc(item.human_feedback || item.critique_notes || "")}</div>
        </div>
      </div>`;
  }).join("");
}

async function loadTable() {
  const qs = new URLSearchParams({
    page: String(state.tablePage),
    page_size: "25",
    q: state.tableQuery
  });
  const data = await apiFetch(`/api/tables/${encodeURIComponent(state.tableName)}?${qs.toString()}`);
  state.tableData = data;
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

  const cols = data.columns || [];
  const rows = data.rows || [];
  document.getElementById("tablePaginationInfo").textContent = `Page ${data.page} • Showing ${rows.length} of ${data.total} row(s)`;
  document.getElementById("tablePrevBtn").disabled = data.page <= 1;
  document.getElementById("tableNextBtn").disabled = data.page * data.page_size >= data.total;

  if (!rows.length) {
    document.getElementById("tableViewerContainer").innerHTML = `<div class="small text-secondary py-3">No rows found in ${esc(state.tableName)}.</div>`;
    return;
  }
  document.getElementById("tableViewerContainer").innerHTML = `
    <table class="table table-dark table-sm align-middle mb-0" style="--bs-table-bg:transparent;font-size:0.78rem;">
      <thead><tr>${cols.map((c) => `<th>${esc(c)}</th>`).join("")}</tr></thead>
      <tbody>
        ${rows.map((r) => `<tr>${cols.map((c) => `<td class="text-truncate" style="max-width:240px;" title="${esc(r[c])}">${esc(r[c])}</td>`).join("")}</tr>`).join("")}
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

document.getElementById("showLoginTabBtn").addEventListener("click", () => showAuthMode("login"));
document.getElementById("showSignupTabBtn").addEventListener("click", () => showAuthMode("signup"));
document.getElementById("switchToSignupLink").addEventListener("click", (e) => { e.preventDefault(); showAuthMode("signup"); });
document.getElementById("switchToLoginLink").addEventListener("click", (e) => { e.preventDefault(); showAuthMode("login"); });

document.getElementById("loginForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const errEl = document.getElementById("loginError");
  errEl.classList.add("d-none");
  try {
    const res = await fetch(`${state.apiBase}/api/auth/login`, {
      method: "POST",
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        identifier: document.getElementById("loginIdentifier").value,
        password: document.getElementById("loginPassword").value
      })
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Login failed");
    state.token = data.token;
    state.admin = data.admin;
    localStorage.setItem("qikink_admin_bearer", state.token);
    showShell();
    await loadCurrentTab();
  } catch (err) {
    errEl.textContent = err.message;
    errEl.classList.remove("d-none");
  }
});

document.getElementById("signupForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const errEl = document.getElementById("loginError");
  const infoEl = document.getElementById("loginInfo");
  errEl.classList.add("d-none");
  infoEl.classList.add("d-none");
  try {
    const res = await fetch(`${state.apiBase}/api/auth/signup`, {
      method: "POST",
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        name: document.getElementById("signupName").value,
        email: document.getElementById("signupEmail").value,
        phone: document.getElementById("signupPhone").value,
        password: document.getElementById("signupPassword").value
      })
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Sign up failed");
    if (data.pending_approval) {
      showAuthMode("login");
      infoEl.textContent = data.message || "Waiting for Super Admin approval.";
      infoEl.classList.remove("d-none");
      document.getElementById("signupForm").reset();
      return;
    }
    state.token = data.token;
    state.admin = data.admin;
    localStorage.setItem("qikink_admin_bearer", state.token);
    showShell();
    await loadCurrentTab();
  } catch (err) {
    errEl.textContent = err.message;
    errEl.classList.remove("d-none");
  }
});

document.getElementById("saveMaxAdminsBtn").addEventListener("click", async () => {
  try {
    const maxVal = Number(document.getElementById("maxAdminsInput").value || 3);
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

document.querySelectorAll("[data-tab]").forEach((el) => el.addEventListener("click", () => switchTab(el.dataset.tab)));
document.getElementById("sidebarToggleBtn").addEventListener("click", () => {
  const sb = document.getElementById("leftSidebar");
  sb.classList.toggle("collapsed");
  localStorage.setItem("qikink_admin_sidebar_collapsed", sb.classList.contains("collapsed") ? "1" : "0");
});
document.getElementById("globalRefreshBtn").addEventListener("click", loadCurrentTab);
document.getElementById("sidebarLogoutBtn").addEventListener("click", async () => {
  await fetch(`${state.apiBase}/api/auth/logout`, { method: "POST", credentials: "include" }).catch(() => { });
  logoutLocal();
});
document.getElementById("adminsLogoutBtn").addEventListener("click", () => document.getElementById("sidebarLogoutBtn").click());

["calcBaseInr", "calcIncludedCredits", "calcRateInr"].forEach((id) => {
  document.getElementById(id).addEventListener("input", updateInrCalculator);
});

document.getElementById("reviewSearchInput").addEventListener("input", (e) => { state.reviewSearch = e.target.value; renderReview(); });
document.getElementById("reviewViewToggleBtn").addEventListener("click", (e) => {
  state.reviewView = state.reviewView === "split" ? "grid" : "split";
  e.currentTarget.innerHTML = state.reviewView === "split"
    ? `<i class="bi bi-grid-3x3-gap me-1"></i><span>Grid View</span>`
    : `<i class="bi bi-layout-split me-1"></i><span>Split View</span>`;
  renderReview();
});

function extractCodeFromZipName(fname) {
  const stem = String(fname || "").replace(/\.zip$/i, "").replace(/\s*\(\d+\)\s*$/, "");
  return stem.toUpperCase().replace(/[^A-Z0-9_-]+/g, "");
}

document.getElementById("assetTplFile").addEventListener("change", (e) => {
  const file = e.target.files[0];
  const codeInput = document.getElementById("assetTplCode");
  if (!file) { codeInput.value = ""; return; }
  if (!file.name.toLowerCase().endsWith(".zip")) {
    e.target.value = "";
    codeInput.value = "";
    showToast("Only .zip files are allowed.", "warning");
    return;
  }
  codeInput.value = extractCodeFromZipName(file.name);
});

document.getElementById("assetTemplateUploadForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const file = document.getElementById("assetTplFile").files[0];
  if (!file || !file.name.toLowerCase().endsWith(".zip")) {
    showToast("Only .zip files are allowed.", "warning");
    return;
  }
  const code = document.getElementById("assetTplCode").value.trim().toUpperCase() || extractCodeFromZipName(file.name);
  if (!code) {
    showToast("Could not detect product code from .zip filename.", "warning");
    return;
  }
  const b64 = await new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(r.result);
    r.onerror = reject;
    r.readAsDataURL(file);
  });
  try {
    const res = await apiFetch("/api/templates/upload", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        product_code: code,
        filename: file.name,
        data_base64: b64
      })
    });
    showToast(`Uploaded ${code}.zip + ${res.uploaded_cloudinary.length} extracted template(s) to Cloudinary & synced Turso.`);
    document.getElementById("assetTemplateUploadForm").reset();
    await loadAssets();
  } catch (err) {
    showToast(err.message, "danger");
  }
});

document.getElementById("pipelineMasterSwitch").addEventListener("change", (e) => {
  togglePipelineSwitch(Boolean(e.target.checked));
});
document.getElementById("runQueueBtn").addEventListener("click", () => runPipelineJob(null));
document.getElementById("pipelineSearchInput").addEventListener("input", (e) => {
  state.pipelineSearch = e.target.value;
  renderPipeline();
});
document.querySelectorAll("#pipelineFilterPills .filter-pill").forEach((b) => {
  b.addEventListener("click", () => {
    state.pipelineStatusFilter = b.dataset.status;
    document.querySelectorAll("#pipelineFilterPills .filter-pill").forEach((x) => x.classList.toggle("active", x === b));
    loadPipelineStatus();
  });
});

document.querySelectorAll("#assetFilterTabs .filter-pill").forEach((b) => {
  b.addEventListener("click", () => {
    state.assetFilter = b.dataset.status;
    document.querySelectorAll("#assetFilterTabs .filter-pill").forEach((x) => x.classList.toggle("active", x === b));
    loadAssets();
  });
});

document.querySelectorAll("#tableSelectorPills .filter-pill").forEach((b) => {
  b.addEventListener("click", () => {
    state.tableName = b.dataset.table;
    state.tablePage = 1;
    document.querySelectorAll("#tableSelectorPills .filter-pill").forEach((x) => x.classList.toggle("active", x === b));
    loadTable();
  });
});
document.getElementById("tableSearchInput").addEventListener("input", (e) => { state.tableQuery = e.target.value; state.tablePage = 1; loadTable(); });
document.getElementById("tablePrevBtn").addEventListener("click", () => { if (state.tablePage > 1) { state.tablePage--; loadTable(); } });
document.getElementById("tableNextBtn").addEventListener("click", () => { state.tablePage++; loadTable(); });
document.getElementById("downloadCsvBtn").addEventListener("click", downloadCurrentTableCsv);

boot();
