state.pipelineStatusFilter = "ALL";
state.pipelineSearch = "";
state.pipelineData = null;
state.pipelinePollTimer = null;

async function loadPipelineStatus() {
  const qs = new URLSearchParams({ status: state.pipelineStatusFilter || "ALL" });
  const data = await apiFetch(`/api/pipeline/status?${qs.toString()}`);
  state.pipelineData = data;
  renderPipeline();

  const shouldPoll = Boolean(data.worker && data.worker.running);
  if (shouldPoll && !state.pipelinePollTimer) {
    state.pipelinePollTimer = setInterval(() => loadPipelineStatus().catch(() => {}), 2500);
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
    badge.textContent = "ONLINE (AUTO)";
  } else {
    badge.className = "badge rounded-pill text-bg-danger";
    badge.textContent = "PAUSED (OFF)";
  }

  document.getElementById("plCntQueued").textContent = counts.READY_FOR_GPU || 0;
  const rerunEl = document.getElementById("plCntRerun");
  if (rerunEl) rerunEl.textContent = counts.RERUN_FEEDBACK || 0;
  document.getElementById("plCntRunning").textContent = counts.IN_PROGRESS || 0;
  document.getElementById("plCntAwaiting").textContent = counts.AWAITING_HUMAN || 0;
  document.getElementById("plCntApproved").textContent = counts.APPROVED || 0;
  document.getElementById("plCntRejected").textContent = counts.REJECTED || 0;

  const timing = w.running
    ? `Started: ${w.started_at || ""}`
    : (w.finished_at ? `Last finished: ${w.finished_at}` : "Idle");
  document.getElementById("workerTimingText").textContent = timing;

  const stageMap = {
    idle: 0, starting: 10, claimed: 20, generating: 45,
    reviewing: 70, scored: 85, completed: 100, pipeline_off: 100, error: 100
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
          const canRun = enabled && j.status !== "IN_PROGRESS" && !isRunningThis;
          const btnLabel = isRunningThis
            ? "Running..."
            : (w.running ? "Run Next" : (j.status === "READY_FOR_GPU" ? "Run Job" : "Re-run Job"));
          const prioBadge = Number(j.priority || 0) > 0 && j.status === "READY_FOR_GPU"
            ? '<span class="badge text-bg-warning ms-1">PRIORITY NEXT</span>'
            : "";
          const isRerunFb = j.status === "READY_FOR_GPU" && Boolean(String(j.human_feedback || "").trim());
          const rerunBadge = isRerunFb
            ? '<span class="badge text-bg-info ms-1">RERUN WITH FEEDBACK</span>'
            : "";
          const fbPreview = isRerunFb
            ? `<div class="small text-info mt-1" style="max-width:260px;">${esc(j.human_feedback)}</div>`
            : "";
          return `
            <tr>
              <td class="code-font">${esc(j.job_id)}</td>
              <td class="fw-semibold">${esc(j.category)}</td>
              <td>${esc(j.target_colour || "—")}</td>
              <td class="text-uppercase small">${esc(j.print_method || "dtf")}</td>
              <td class="small" style="max-width:220px;">${esc(j.design_title || "—")}</td>
              <td>
                <span class="badge ${statusCls}">${esc(j.status)}</span>${prioBadge}${rerunBadge}
                ${isRunningThis ? `<div class="small text-warning mt-1">${esc(w.stage || "running")}</div>` : ""}
                ${fbPreview}
              </td>
              <td>${j.art_director_score != null ? `${j.art_director_score}/10` : "—"}</td>
              <td>${j.attempt_count || 0}</td>
              <td class="text-end">
                <button class="btn btn-gradient btn-sm px-2 py-1" type="button"
                  ${canRun ? "" : "disabled"}
                  onclick="runPipelineJob('${escJs(j.job_id)}')">
                  <i class="bi bi-play-fill me-1"></i>${btnLabel}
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
      body: JSON.stringify({ enabled })
    });
    showToast(res.message, res.stopping_after_current ? "warning" : "success");
    await loadPipelineStatus();
  } catch (err) {
    showToast(err.message, "danger");
    await loadPipelineStatus();
  }
}

window.runPipelineJob = async function (jobId = null) {
  try {
    const res = await apiFetch("/api/pipeline/run", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(jobId ? { job_id: jobId } : {})
    });
    showToast(res.message);
    await loadPipelineStatus();
  } catch (err) {
    showToast(err.message, "danger");
  }
};

document.getElementById("pipelineMasterSwitch").addEventListener("change", (e) => {
  togglePipelineSwitch(Boolean(e.target.checked));
});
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

initLayout("pipeline", loadPipelineStatus);
