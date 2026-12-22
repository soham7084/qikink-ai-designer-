state.jobs = [];
state.reviewSearch = "";
state.reviewView = "split";
state.selectedJobId = null;
state.activePreview = "print";
state.checkerTheme = "dark";

async function loadReviewQueue() {
  const data = await apiFetch("/api/jobs/awaiting");
  state.jobs = data.jobs || [];
  const badge = document.getElementById("topQueueBadge");
  if (badge) badge.textContent = state.jobs.length;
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
    splitEl.classList.add("d-none");
    gridEl.classList.remove("d-none");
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

  splitEl.classList.remove("d-none");
  gridEl.classList.add("d-none");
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
    const badge = document.getElementById("topQueueBadge");
    if (badge) badge.textContent = state.jobs.length;
    showToast(`${jobId} -> ${action.toUpperCase()} (${res.moved?.length || 0} moved).`);
    renderReview();
  } catch (err) {
    showToast(err.message, "danger");
  } finally {
    state.busy = false;
  }
};

document.getElementById("reviewSearchInput").addEventListener("input", (e) => { state.reviewSearch = e.target.value; renderReview(); });
document.getElementById("reviewViewToggleBtn").addEventListener("click", (e) => {
  state.reviewView = state.reviewView === "split" ? "grid" : "split";
  e.currentTarget.innerHTML = state.reviewView === "split"
    ? `<i class="bi bi-grid-3x3-gap me-1"></i><span>Grid View</span>`
    : `<i class="bi bi-layout-split me-1"></i><span>Split View</span>`;
  renderReview();
});

initLayout("review", loadReviewQueue);
