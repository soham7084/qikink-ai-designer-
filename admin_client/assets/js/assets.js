state.assets = [];
state.assetFilter = "APPROVED";
state.assetCounts = {};
state.selectedRejectedIds = new Set();
state.selectedZipFile = null;

async function loadTemplateZips() {
  const box = document.getElementById("templateZipsContainer");
  const cntEl = document.getElementById("zipFilesCount");
  if (!box) return;
  try {
    const data = await apiFetch("/api/templates/zips");
    const zips = data.zips || [];
    if (cntEl) cntEl.textContent = zips.length;
    if (!zips.length) {
      box.innerHTML = '<div class="text-secondary small">No template .zip files found in Cloudinary yet.</div>';
      return;
    }
    const fmtSize = (b) => b >= 1048576 ? `${(b / 1048576).toFixed(2)} MB` : `${Math.max(1, Math.round(b / 1024))} KB`;
    box.innerHTML = `
      <table class="table table-dark table-hover table-sm align-middle mb-0">
        <thead>
          <tr>
            <th>Product Code</th>
            <th>ZIP File</th>
            <th>Size</th>
            <th>Uploaded</th>
            <th class="text-end">Access</th>
          </tr>
        </thead>
        <tbody>
          ${zips.map((z) => `
            <tr>
              <td><span class="badge text-bg-info code-font">${esc(z.product_code)}</span></td>
              <td class="code-font small">${esc(z.filename)}</td>
              <td class="small text-secondary">${fmtSize(z.bytes || 0)}</td>
              <td class="small text-secondary">${esc((z.created_at || "").slice(0, 19).replace("T", " "))}</td>
              <td class="text-end d-flex justify-content-end gap-2">
                <a class="btn btn-glass btn-sm px-2 py-1" href="${esc(safeUrl(z.secure_url))}" target="_blank" download="${esc(z.filename)}">
                  <i class="bi bi-download me-1"></i>Download ZIP
                </a>
                <button class="btn btn-glass btn-sm px-2 py-1" type="button" onclick="navigator.clipboard?.writeText('${escJs(z.secure_url)}').then(() => showToast('ZIP URL copied!'))">
                  <i class="bi bi-clipboard"></i>
                </button>
              </td>
            </tr>
          `).join("")}
        </tbody>
      </table>
    `;
  } catch (err) {
    box.innerHTML = `<div class="text-danger small">${esc(err.message)}</div>`;
  }
}

window.onAssetImgError = function (imgEl) {
  const card = imgEl.closest(".glass-card");
  const row = imgEl.closest(".asset-media-row");
  const link = imgEl.closest(".asset-img-link");
  if (link) link.remove();
  if (row && !row.querySelector(".asset-img-link")) row.remove();
  if (card && !card.querySelector(".asset-img-link")) {
    const chk = card.querySelector(".rej-select-chk");
    if (chk) {
      state.selectedRejectedIds.delete(chk.dataset.jobId);
      chk.remove();
    }
    const delBtn = card.querySelector(".rej-delete-btn");
    if (delBtn) delBtn.remove();
    updateRejectedSelectionUi();
    const bulkBar = document.getElementById("rejectedBulkBar");
    if (bulkBar && !document.querySelector(".rej-select-chk")) {
      bulkBar.classList.add("d-none");
    }
  }
};

function updateRejectedSelectionUi() {
  const cnt = state.selectedRejectedIds.size;
  const cntEl = document.getElementById("selectedRejCount");
  const delSelBtn = document.getElementById("deleteSelectedRejBtn");
  const selAllChk = document.getElementById("rejectedSelectAllChk");
  if (cntEl) cntEl.textContent = cnt;
  if (delSelBtn) delSelBtn.disabled = cnt === 0;
  const allChks = Array.from(document.querySelectorAll(".rej-select-chk"));
  if (selAllChk) {
    selAllChk.checked = allChks.length > 0 && allChks.every((c) => c.checked);
  }
}

window.deleteRejectedDesigns = async function (jobIds = [], deleteAll = false) {
  const label = deleteAll
    ? "ALL rejected design image files"
    : `${jobIds.length} selected rejected design image file(s)`;
  if (!confirm(`Delete ${label} from Cloudinary? (All remarks, reviews, and database records will stay in Turso.)`)) {
    return;
  }
  try {
    const res = await apiFetch("/api/assets/delete-rejected", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ job_ids: jobIds, delete_all: deleteAll })
    });
    showToast(`Deleted ${res.cloudinary_deleted} Cloudinary file(s) for ${res.deleted_count} rejected design(s); DB remarks & reviews preserved.`);
    await loadAssets();
  } catch (err) {
    showToast(err.message, "danger");
  }
};

async function loadAssets() {
  loadTemplateZips();
  state.selectedRejectedIds.clear();
  const data = await apiFetch(`/api/assets?status=${encodeURIComponent(state.assetFilter)}`);
  state.assets = data.assets || [];
  state.assetCounts = data.counts || {};
  document.getElementById("assetCntApproved").textContent = state.assetCounts.APPROVED || 0;
  document.getElementById("assetCntRejected").textContent = state.assetCounts.REJECTED || 0;
  const rdEl = document.getElementById("assetCntRedesign");
  if (rdEl) rdEl.textContent = state.assetCounts.RERUN_FEEDBACK || 0;
  document.getElementById("assetCntPending").textContent = state.assetCounts.AWAITING_HUMAN || 0;

  const rejectedWithImages = state.assets.filter(
    (a) => String(a.status || "").toUpperCase() === "REJECTED" && (safeUrl(a.print_file) || Object.keys(a.mockups || {}).length > 0)
  );
  const bulkBar = document.getElementById("rejectedBulkBar");
  if (bulkBar) {
    bulkBar.classList.toggle("d-none", rejectedWithImages.length === 0);
  }
  updateRejectedSelectionUi();

  const box = document.getElementById("assetsGalleryContainer");
  if (!state.assets.length) {
    box.innerHTML = `<div class="col-12"><div class="glass-card p-5 text-center text-secondary">No Cloudinary assets found for ${esc(state.assetFilter)}.</div></div>`;
    return;
  }
  box.innerHTML = state.assets.map((item) => {
    const isRejected = String(item.status || "").toUpperCase() === "REJECTED";
    const isRedesign = String(item.status || "").toUpperCase() === "READY_FOR_GPU" && Boolean(String(item.human_feedback || "").trim());
    const statusLabel = isRedesign ? "REDESIGN QUEUED" : item.status;
    const printUrl = safeUrl(item.print_file);
    const mockupEntries = Object.entries(item.mockups || {}).filter(([, u]) => Boolean(safeUrl(u)));
    const hasMedia = Boolean(printUrl || mockupEntries.length > 0);
    const mockupsHtml = mockupEntries.map(([k, u]) => `
      <a href="${esc(u)}" target="_blank" class="text-decoration-none asset-img-link">
        <img src="${esc(safeUrl(u))}" title="${esc(k)}" onerror="onAssetImgError(this)"
          style="width:74px;height:88px;object-fit:cover;border-radius:8px;border:1px solid var(--glass-border);" />
      </a>`).join("");
    const printHtml = printUrl ? `
      <a href="${esc(printUrl)}" target="_blank" class="asset-img-link">
        <img src="${esc(printUrl)}" onerror="onAssetImgError(this)"
          style="width:110px;height:110px;object-fit:contain;background:#161422;border-radius:10px;padding:6px;" />
      </a>` : "";
    const mediaBlock = hasMedia ? `
      <div class="d-flex gap-2 align-items-start flex-wrap asset-media-row">
        ${printHtml}
        ${mockupsHtml ? `<div class="d-flex gap-2 flex-wrap">${mockupsHtml}</div>` : ""}
      </div>` : "";
    const remarkText = item.human_feedback || item.critique_notes || "";
    return `
      <div class="col-md-6 col-xl-4">
        <div class="glass-card p-3 h-100 d-flex flex-column gap-2">
          <div class="d-flex justify-content-between align-items-center gap-2">
            <div class="d-flex align-items-center gap-2">
              ${isRejected && hasMedia ? `<input type="checkbox" class="form-check-input m-0 rej-select-chk" data-job-id="${esc(item.job_id)}" style="cursor:pointer;" />` : ""}
              <span class="code-font small fw-bold">${esc(item.job_id)} • ${esc(item.product_code)}</span>
            </div>
            <div class="d-flex align-items-center gap-2">
              <span class="status-pill status-${esc(item.status)}">${esc(statusLabel)}</span>
              ${isRejected && hasMedia ? `<button class="btn btn-reject btn-sm px-2 py-0 rej-delete-btn" type="button" title="Delete rejected PNG" onclick="deleteRejectedDesigns(['${escJs(item.job_id)}'], false)"><i class="bi bi-trash"></i></button>` : ""}
            </div>
          </div>
          ${mediaBlock}
          <div class="small text-secondary">${esc(remarkText || "No remarks recorded.")}</div>
        </div>
      </div>`;
  }).join("");

  box.querySelectorAll(".rej-select-chk").forEach((chk) => {
    chk.addEventListener("change", (e) => {
      const jid = e.target.dataset.jobId;
      if (e.target.checked) state.selectedRejectedIds.add(jid);
      else state.selectedRejectedIds.delete(jid);
      updateRejectedSelectionUi();
    });
  });
}

function extractCodeFromZipName(fname) {
  const stem = String(fname || "").replace(/\.zip$/i, "").replace(/\s*\(\d+\)\s*$/, "");
  return stem.toUpperCase().replace(/[^A-Z0-9_-]+/g, "");
}

function setSelectedZipFile(file) {
  const fileInput = document.getElementById("assetTplFile");
  const codeInput = document.getElementById("assetTplCode");
  const dropLabel = document.getElementById("assetZipDropLabel");
  if (!file) {
    state.selectedZipFile = null;
    if (codeInput) codeInput.value = "";
    if (dropLabel) dropLabel.innerHTML = 'Drag &amp; drop a <code class="code-font">.zip</code> template file here, or click to browse';
    return;
  }
  if (!file.name.toLowerCase().endsWith(".zip")) {
    state.selectedZipFile = null;
    if (fileInput) fileInput.value = "";
    if (codeInput) codeInput.value = "";
    if (dropLabel) dropLabel.innerHTML = 'Drag &amp; drop a <code class="code-font">.zip</code> template file here, or click to browse';
    showToast("Only .zip files are allowed.", "warning");
    return;
  }
  state.selectedZipFile = file;
  try {
    const dt = new DataTransfer();
    dt.items.add(file);
    if (fileInput) fileInput.files = dt.files;
  } catch { }
  if (codeInput) codeInput.value = extractCodeFromZipName(file.name);
  if (dropLabel) {
    const kb = Math.max(1, Math.round(file.size / 1024));
    dropLabel.innerHTML = `<span class="text-success"><i class="bi bi-file-earmark-zip me-1"></i>Ready: <strong>${esc(file.name)}</strong> (${kb} KB)</span>`;
  }
}

document.getElementById("assetTplFile").addEventListener("change", (e) => setSelectedZipFile(e.target.files[0] || null));

const zipDropZone = document.getElementById("assetZipDropZone");
if (zipDropZone) {
  zipDropZone.addEventListener("click", () => document.getElementById("assetTplFile").click());
  ["dragenter", "dragover"].forEach((evtName) => {
    zipDropZone.addEventListener(evtName, (e) => {
      e.preventDefault();
      e.stopPropagation();
      zipDropZone.style.borderColor = "#ff7f27";
      zipDropZone.style.background = "rgba(255,127,39,0.10)";
    });
  });
  ["dragleave", "drop"].forEach((evtName) => {
    zipDropZone.addEventListener(evtName, (e) => {
      e.preventDefault();
      e.stopPropagation();
      zipDropZone.style.borderColor = "rgba(255,127,39,0.45)";
      zipDropZone.style.background = "rgba(255,255,255,0.03)";
    });
  });
  zipDropZone.addEventListener("drop", (e) => {
    const files = e.dataTransfer && e.dataTransfer.files;
    if (files && files.length) setSelectedZipFile(files[0]);
  });
}

document.getElementById("assetTemplateUploadForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const file = state.selectedZipFile || document.getElementById("assetTplFile").files[0];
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
      body: JSON.stringify({ product_code: code, filename: file.name, data_base64: b64 })
    });
    if (res.already_unzipped) {
      showToast(`${code}.zip is already unzipped (unchanged); skipped re-unzipping.`);
    } else {
      showToast(`Uploaded ${code}.zip + ${res.uploaded_cloudinary.length} extracted template(s) to Cloudinary & synced Turso.`);
    }
    document.getElementById("assetTemplateUploadForm").reset();
    setSelectedZipFile(null);
    await loadAssets();
  } catch (err) {
    showToast(err.message, "danger");
  }
});

document.getElementById("refreshZipsBtn").addEventListener("click", loadTemplateZips);
document.getElementById("rejectedSelectAllChk").addEventListener("change", (e) => {
  const checked = Boolean(e.target.checked);
  document.querySelectorAll(".rej-select-chk").forEach((chk) => {
    chk.checked = checked;
    const jid = chk.dataset.jobId;
    if (checked) state.selectedRejectedIds.add(jid);
    else state.selectedRejectedIds.delete(jid);
  });
  updateRejectedSelectionUi();
});
document.getElementById("deleteSelectedRejBtn").addEventListener("click", () => {
  const ids = Array.from(state.selectedRejectedIds);
  if (ids.length) deleteRejectedDesigns(ids, false);
});
document.getElementById("deleteAllRejBtn").addEventListener("click", () => deleteRejectedDesigns([], true));
document.querySelectorAll("#assetFilterTabs .filter-pill").forEach((b) => {
  b.addEventListener("click", () => {
    state.assetFilter = b.dataset.status;
    document.querySelectorAll("#assetFilterTabs .filter-pill").forEach((x) => x.classList.toggle("active", x === b));
    loadAssets();
  });
});

initLayout("assets", loadAssets);
