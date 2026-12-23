state.assets = [];
state.assetFilter = "APPROVED";
state.assetCounts = {};
state.selectedRejectedIds = new Set();
state.selectedZipFiles = [];
state.allZips = [];
state.zipSearch = "";
state.decisionSearch = "";
state.cloudGalleries = { templates: [], mockups: [], template_codes: [], mockup_codes: [] };
state.cleanTplCode = "ALL";
state.cleanTplSearch = "";
state.aiMockupCode = "ALL";
state.aiMockupSearch = "";

window.downloadAssetFile = async function (url, filename) {
  const cleanUrl = safeUrl(url);
  if (!cleanUrl) return;
  try {
    const resp = await fetch(cleanUrl, { mode: "cors" });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const blob = await resp.blob();
    const objUrl = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = objUrl;
    a.download = filename || "download";
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(objUrl);
  } catch {
    window.open(cleanUrl, "_blank");
  }
};

async function loadTemplateZips() {
  const box = document.getElementById("templateZipsContainer");
  if (!box) return;
  try {
    const data = await apiFetch("/api/templates/zips");
    state.allZips = data.zips || [];
    renderTemplateZips();
  } catch (err) {
    box.innerHTML = `<div class="text-danger small">${esc(err.message)}</div>`;
  }
}

window.downloadZipForCode = async function (productCode, filename) {
  const headers = state.token ? { Authorization: `Bearer ${state.token}` } : {};
  try {
    const res = await fetch(`${state.apiBase}/api/templates/download-zip/${encodeURIComponent(productCode)}`, {
      credentials: "include",
      headers
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.error || `Download failed (HTTP ${res.status})`);
    }
    const blob = await res.blob();
    const objUrl = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = objUrl;
    a.download = filename || `${productCode}.zip`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(objUrl);
  } catch (err) {
    showToast(err.message, "danger");
  }
};

function renderTemplateZips() {
  const box = document.getElementById("templateZipsContainer");
  const cntEl = document.getElementById("zipFilesCount");
  if (!box) return;
  const q = (state.zipSearch || "").trim().toLowerCase();
  const zips = (state.allZips || []).filter((z) =>
    !q || String(z.product_code || "").toLowerCase().includes(q) || String(z.filename || "").toLowerCase().includes(q)
  );
  if (cntEl) cntEl.textContent = zips.length;
  if (!zips.length) {
    box.innerHTML = '<div class="text-secondary small">No matching template .zip files found.</div>';
    return;
  }
  const fmtSize = (b) => !b ? "—" : (b >= 1048576 ? `${(b / 1048576).toFixed(2)} MB` : `${Math.max(1, Math.round(b / 1024))} KB`);
  box.innerHTML = `
    <table class="table table-dark table-hover table-sm align-middle mb-0">
      <thead>
        <tr>
          <th>Product Code</th>
          <th>ZIP File</th>
          <th>Colours</th>
          <th>Size</th>
          <th>Uploaded</th>
          <th class="text-end">Access</th>
        </tr>
      </thead>
      <tbody>
        ${zips.map((z) => {
          const colsHtml = (z.colours || []).length
            ? z.colours.map((c) => `<span class="badge text-bg-secondary me-1">${esc(c)}</span>`).join("")
            : '<span class="text-secondary small">—</span>';
          const zipCopyUrl = z.secure_url || `${state.apiBase}/api/templates/download-zip/${encodeURIComponent(z.product_code)}`;
          const accessHtml = `
            <button class="btn btn-glass btn-sm px-2 py-1" type="button" onclick="downloadZipForCode('${escJs(z.product_code)}', '${escJs(z.filename)}')">
              <i class="bi bi-download me-1"></i>Download ZIP
            </button>
            <button class="btn btn-glass btn-sm px-2 py-1" type="button" title="Copy ZIP URL" onclick="navigator.clipboard?.writeText('${escJs(zipCopyUrl)}').then(() => showToast('ZIP URL copied!'))">
              <i class="bi bi-clipboard"></i>
            </button>`;
          return `
          <tr>
            <td><span class="badge text-bg-info code-font">${esc(z.product_code)}</span></td>
            <td class="code-font small">${esc(z.filename)}</td>
            <td>${colsHtml}</td>
            <td class="small text-secondary">${fmtSize(z.bytes || 0)}</td>
            <td class="small text-secondary">${esc((z.created_at || "").slice(0, 19).replace("T", " "))}</td>
            <td class="text-end d-flex justify-content-end gap-2">${accessHtml}</td>
          </tr>`;
        }).join("")}
      </tbody>
    </table>
  `;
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

window.deleteCleanTemplate = async function (publicId, secureUrl, productCode, filename) {
  if (!confirm(`Delete template ${filename} (${productCode}) from Cloudinary and database?`)) {
    return;
  }
  try {
    await apiFetch("/api/cloudinary/delete-template", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ public_id: publicId, secure_url: secureUrl, product_code: productCode })
    });
    showToast(`Deleted template ${filename} from Cloudinary & database.`);
    await Promise.all([loadCloudinaryGalleries(), loadTemplateZips()]);
  } catch (err) {
    showToast(err.message, "danger");
  }
};

window.deleteSingleDesignMedia = async function (jobId) {
  if (!confirm(`Delete Cloudinary PNG/mockup files for ${jobId}? (Remarks and reviews stay in the database.)`)) {
    return;
  }
  try {
    const res = await apiFetch("/api/assets/delete-design", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ job_id: jobId })
    });
    showToast(`Deleted ${res.cloudinary_deleted} Cloudinary file(s) for ${jobId}; DB remarks preserved.`);
    await loadAssets();
  } catch (err) {
    showToast(err.message, "danger");
  }
};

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

async function loadCloudinaryGalleries() {
  try {
    const data = await apiFetch("/api/cloudinary/galleries");
    state.cloudGalleries = data;
    const tplSel = document.getElementById("cleanTplCodeFilter");
    if (tplSel) {
      const prev = state.cleanTplCode;
      tplSel.innerHTML = `<option value="ALL">All Products</option>` +
        (data.template_codes || []).map((c) => `<option value="${esc(c)}" ${c === prev ? "selected" : ""}>${esc(c)}</option>`).join("");
    }
    const mockSel = document.getElementById("aiMockupCodeFilter");
    if (mockSel) {
      const prev = state.aiMockupCode;
      mockSel.innerHTML = `<option value="ALL">All Products</option>` +
        (data.mockup_codes || []).map((c) => `<option value="${esc(c)}" ${c === prev ? "selected" : ""}>${esc(c)}</option>`).join("");
    }
    renderCloudinaryGalleries();
  } catch (err) {
    const tg = document.getElementById("cleanTemplatesGallery");
    if (tg) tg.innerHTML = `<div class="col-12 small text-danger">${esc(err.message)}</div>`;
  }
}

function renderCloudinaryGalleries() {
  const data = state.cloudGalleries || {};
  const tplQ = (state.cleanTplSearch || "").trim().toLowerCase();
  const tpls = (data.templates || []).filter((t) =>
    (state.cleanTplCode === "ALL" || t.product_code === state.cleanTplCode) &&
    (!tplQ || String(t.product_code || "").toLowerCase().includes(tplQ) || String(t.filename || "").toLowerCase().includes(tplQ))
  );

  const tcEl = document.getElementById("cleanTplCount");
  if (tcEl) tcEl.textContent = tpls.length;

  const tplBox = document.getElementById("cleanTemplatesGallery");
  if (tplBox) {
    tplBox.innerHTML = tpls.length ? tpls.map((t) => `
      <div class="col-6 col-sm-4 col-md-3 col-xl-2">
        <div class="glass-card p-2 h-100 d-flex flex-column gap-1">
          <a href="${esc(safeUrl(t.secure_url))}" target="_blank" class="text-decoration-none">
            <img src="${esc(safeUrl(t.secure_url))}" alt="${esc(t.filename)}"
              style="width:100%;height:140px;object-fit:contain;background:#161422;border-radius:10px;padding:4px;" />
          </a>
          <div class="d-flex justify-content-between align-items-center mt-1 gap-1">
            <span class="badge text-bg-info code-font">${esc(t.product_code)}</span>
            <div class="d-flex gap-1">
              <button class="btn btn-glass btn-sm px-2 py-0" type="button" title="Download Template PNG"
                onclick="downloadAssetFile('${escJs(t.secure_url)}', '${escJs(t.filename)}.png')">
                <i class="bi bi-download"></i>
              </button>
              <button class="btn btn-reject btn-sm px-2 py-0" type="button" title="Delete Template from Cloudinary & DB"
                onclick="deleteCleanTemplate('${escJs(t.public_id)}', '${escJs(t.secure_url)}', '${escJs(t.product_code)}', '${escJs(t.filename)}')">
                <i class="bi bi-trash"></i>
              </button>
            </div>
          </div>
          <div class="small text-secondary code-font text-truncate" title="${esc(t.filename)}">${esc(t.filename)}</div>
        </div>
      </div>`).join("") : '<div class="col-12 small text-secondary">No matching clean blank templates found.</div>';
  }
}

async function loadInspirations() {
  const box = document.getElementById("inspirationsGallery");
  const cntEl = document.getElementById("inspirationsCount");
  if (!box) return;
  try {
    const data = await apiFetch("/api/inspirations");
    const items = data.inspirations || [];
    if (cntEl) cntEl.textContent = items.length;
    box.innerHTML = items.length ? items.map((it) => `
      <div class="col-6 col-sm-4 col-md-3 col-xl-2">
        <div class="glass-card p-2 h-100 d-flex flex-column gap-1">
          <a href="${esc(safeUrl(it.secure_url))}" target="_blank" class="text-decoration-none">
            <img src="${esc(safeUrl(it.secure_url))}" alt="${esc(it.filename)}"
              style="width:100%;height:140px;object-fit:cover;background:#161422;border-radius:10px;" />
          </a>
          <div class="d-flex justify-content-between align-items-center mt-1 gap-1">
            <span class="small text-secondary code-font text-truncate" title="${esc(it.filename)}">${esc(it.filename)}</span>
            <button class="btn btn-reject btn-sm px-2 py-0" type="button" title="Delete Inspiration Image"
              onclick="deleteInspiration('${escJs(it.public_id)}', '${escJs(it.filename)}')">
              <i class="bi bi-trash"></i>
            </button>
          </div>
        </div>
      </div>`).join("") : '<div class="col-12 small text-secondary">No inspiration reference images uploaded yet.</div>';
  } catch (err) {
    box.innerHTML = `<div class="col-12 small text-danger">${esc(err.message)}</div>`;
  }
}

window.deleteInspiration = async function (publicId, filename) {
  if (!confirm(`Delete inspiration image ${filename} from Cloudinary?`)) return;
  try {
    await apiFetch("/api/inspirations/delete", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ public_id: publicId })
    });
    showToast(`Deleted inspiration ${filename}.`);
    await loadInspirations();
  } catch (err) {
    showToast(err.message, "danger");
  }
};

async function uploadInspirationFiles(files) {
  const allowed = Array.from(files || []).filter((f) => /\.(png|jpe?g|webp)$/i.test(f.name));
  if (!allowed.length) {
    showToast("Only PNG, JPG, or WEBP images are allowed.", "warning");
    return;
  }
  const lbl = document.getElementById("inspirationDropLabel");
  for (let i = 0; i < allowed.length; i++) {
    const f = allowed[i];
    if (lbl) lbl.innerHTML = `<span class="text-info">Uploading <strong>${esc(f.name)}</strong> (${i + 1}/${allowed.length})...</span>`;
    const b64 = await new Promise((resolve, reject) => {
      const r = new FileReader();
      r.onload = () => resolve(r.result);
      r.onerror = reject;
      r.readAsDataURL(f);
    });
    try {
      await apiFetch("/api/inspirations/upload", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ filename: f.name, data_base64: b64 })
      });
    } catch (err) {
      showToast(`${f.name}: ${err.message}`, "danger");
    }
  }
  if (lbl) lbl.innerHTML = 'Drag &amp; drop high-quality streetwear reference images here (PNG, JPG, WEBP), or click <strong>Add Inspiration Images</strong>.';
  showToast(`Uploaded ${allowed.length} inspiration image(s) to Cloudinary inspirations/.`);
  await loadInspirations();
}

async function loadBrandInfo() {
  const nameInp = document.getElementById("brandNameInput");
  const box = document.getElementById("brandLogosGallery");
  if (!box) return;
  try {
    const data = await apiFetch("/api/brand-info");
    if (nameInp && data.brand_name) nameInp.value = data.brand_name;
    const logos = data.logos || [];
    box.innerHTML = logos.length ? logos.map((it) => `
      <div class="col-6 col-sm-4 col-md-3 col-xl-2">
        <a href="${esc(safeUrl(it.secure_url))}" target="_blank" class="text-decoration-none">
          <div class="glass-card p-2 h-100 d-flex flex-column gap-1">
            <img src="${esc(safeUrl(it.secure_url))}" alt="${esc(it.filename)}"
              style="width:100%;height:110px;object-fit:contain;background:#fff;border-radius:10px;padding:6px;" />
            <div class="small text-secondary code-font text-truncate">${esc(it.filename)}</div>
          </div>
        </a>
      </div>`).join("") : '<div class="col-12 small text-secondary">No brand logo uploaded yet.</div>';
  } catch (err) {
    box.innerHTML = `<div class="col-12 small text-danger">${esc(err.message)}</div>`;
  }
}

async function loadAssets() {
  await Promise.all([loadTemplateZips(), loadCloudinaryGalleries()]);
  state.selectedRejectedIds.clear();
  const data = await apiFetch(`/api/assets?status=${encodeURIComponent(state.assetFilter)}`);
  state.assets = data.assets || [];
  state.assetCounts = data.counts || {};
  document.getElementById("assetCntApproved").textContent = state.assetCounts.APPROVED || 0;
  document.getElementById("assetCntRejected").textContent = state.assetCounts.REJECTED || 0;
  const rdEl = document.getElementById("assetCntRedesign");
  if (rdEl) rdEl.textContent = state.assetCounts.RERUN_FEEDBACK || 0;
  document.getElementById("assetCntPending").textContent = state.assetCounts.AWAITING_HUMAN || 0;

  renderDecisionAssets();
}

function renderDecisionAssets() {
  const dq = (state.decisionSearch || "").trim().toLowerCase();
  const filtered = (state.assets || []).filter((a) =>
    !dq || String(a.product_code || "").toLowerCase().includes(dq) || String(a.job_id || "").toLowerCase().includes(dq)
  );
  const rejectedWithImages = filtered.filter(
    (a) => String(a.status || "").toUpperCase() === "REJECTED" && (safeUrl(a.print_file) || Object.keys(a.mockups || {}).length > 0)
  );
  const bulkBar = document.getElementById("rejectedBulkBar");
  if (bulkBar) {
    bulkBar.classList.toggle("d-none", rejectedWithImages.length === 0);
  }
  updateRejectedSelectionUi();

  const box = document.getElementById("assetsGalleryContainer");
  if (!filtered.length) {
    box.innerHTML = `<div class="col-12"><div class="glass-card p-5 text-center text-secondary">No matching assets found for ${esc(state.assetFilter)}.</div></div>`;
    return;
  }
  box.innerHTML = filtered.map((item) => {
    const isRejected = String(item.status || "").toUpperCase() === "REJECTED";
    const isRedesign = String(item.status || "").toUpperCase() === "READY_FOR_GPU" && Boolean(String(item.human_feedback || "").trim());
    const statusLabel = isRedesign ? "REDESIGN QUEUED" : item.status;
    const printUrl = safeUrl(item.print_file);
    const mockupEntries = Object.entries(item.mockups || {}).filter(([, u]) => Boolean(safeUrl(u)));
    const hasMedia = Boolean(printUrl || mockupEntries.length > 0);
    const mockupsHtml = mockupEntries.map(([k, u]) => `
      <div class="d-flex flex-column align-items-center gap-1 asset-img-link">
        <a href="${esc(u)}" target="_blank" class="text-decoration-none">
          <img src="${esc(safeUrl(u))}" title="${esc(k)}" onerror="onAssetImgError(this)"
            style="width:74px;height:88px;object-fit:cover;border-radius:8px;border:1px solid var(--glass-border);" />
        </a>
        <button class="btn btn-glass btn-sm px-2 py-0" style="font-size:0.7rem;" type="button" title="Download Mockup"
          onclick="downloadAssetFile('${escJs(u)}', '${escJs(item.job_id + '_' + k)}.jpg')">
          <i class="bi bi-download"></i>
        </button>
      </div>`).join("");
    const printHtml = printUrl ? `
      <div class="d-flex flex-column align-items-center gap-1 asset-img-link">
        <a href="${esc(printUrl)}" target="_blank">
          <img src="${esc(printUrl)}" onerror="onAssetImgError(this)"
            style="width:110px;height:110px;object-fit:contain;background:#161422;border-radius:10px;padding:6px;" />
        </a>
        <button class="btn btn-glass btn-sm px-2 py-0" style="font-size:0.72rem;" type="button" title="Download Design PNG"
          onclick="downloadAssetFile('${escJs(printUrl)}', '${escJs(item.job_id)}.png')">
          <i class="bi bi-download me-1"></i>PNG
        </button>
      </div>` : "";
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
              ${hasMedia ? `<button class="btn btn-reject btn-sm px-2 py-0 rej-delete-btn" type="button" title="Delete PNG from Cloudinary" onclick="${isRejected ? `deleteRejectedDesigns(['${escJs(item.job_id)}'], false)` : `deleteSingleDesignMedia('${escJs(item.job_id)}')`}"><i class="bi bi-trash"></i></button>` : ""}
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

function setSelectedZipFiles(files) {
  const fileInput = document.getElementById("assetTplFile");
  const codeInput = document.getElementById("assetTplCode");
  const dropLabel = document.getElementById("assetZipDropLabel");
  const list = Array.from(files || []);
  if (!list.length) {
    state.selectedZipFiles = [];
state.allZips = [];
state.zipSearch = "";
state.decisionSearch = "";
state.cloudGalleries = { templates: [], mockups: [], template_codes: [], mockup_codes: [] };
state.cleanTplCode = "ALL";
state.cleanTplSearch = "";
state.aiMockupCode = "ALL";
state.aiMockupSearch = "";

window.downloadAssetFile = async function (url, filename) {
  const cleanUrl = safeUrl(url);
  if (!cleanUrl) return;
  try {
    const resp = await fetch(cleanUrl, { mode: "cors" });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const blob = await resp.blob();
    const objUrl = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = objUrl;
    a.download = filename || "download";
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(objUrl);
  } catch {
    window.open(cleanUrl, "_blank");
  }
};
    if (codeInput) codeInput.value = "";
    if (dropLabel) dropLabel.innerHTML = 'Drag &amp; drop one or more <code class="code-font">.zip</code> template files here, or click to browse';
    return;
  }
  const valid = list.filter((f) => f.name.toLowerCase().endsWith(".zip"));
  if (!valid.length) {
    state.selectedZipFiles = [];
state.allZips = [];
state.zipSearch = "";
state.decisionSearch = "";
state.cloudGalleries = { templates: [], mockups: [], template_codes: [], mockup_codes: [] };
state.cleanTplCode = "ALL";
state.cleanTplSearch = "";
state.aiMockupCode = "ALL";
state.aiMockupSearch = "";

window.downloadAssetFile = async function (url, filename) {
  const cleanUrl = safeUrl(url);
  if (!cleanUrl) return;
  try {
    const resp = await fetch(cleanUrl, { mode: "cors" });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const blob = await resp.blob();
    const objUrl = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = objUrl;
    a.download = filename || "download";
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(objUrl);
  } catch {
    window.open(cleanUrl, "_blank");
  }
};
    if (fileInput) fileInput.value = "";
    if (codeInput) codeInput.value = "";
    if (dropLabel) dropLabel.innerHTML = 'Drag &amp; drop one or more <code class="code-font">.zip</code> template files here, or click to browse';
    showToast("Only .zip files are allowed.", "warning");
    return;
  }
  state.selectedZipFiles = valid;
  try {
    const dt = new DataTransfer();
    valid.forEach((f) => dt.items.add(f));
    if (fileInput) fileInput.files = dt.files;
  } catch { }
  if (codeInput) {
    codeInput.value = valid.map((f) => extractCodeFromZipName(f.name)).filter(Boolean).join(", ");
  }
  if (dropLabel) {
    const totalKb = Math.max(1, Math.round(valid.reduce((s, f) => s + f.size, 0) / 1024));
    const names = valid.length === 1 ? valid[0].name : `${valid.length} ZIP files (${valid.map((f) => f.name).join(", ")})`;
    dropLabel.innerHTML = `<span class="text-success"><i class="bi bi-file-earmark-zip me-1"></i>Ready: <strong>${esc(names)}</strong> (${totalKb} KB)</span>`;
  }
}

async function uploadSingleZipFile(file, forcedCode = "") {
  if (!file || !file.name.toLowerCase().endsWith(".zip")) {
    showToast("Only .zip files are allowed.", "warning");
    return null;
  }
  const code = (forcedCode || extractCodeFromZipName(file.name)).trim().toUpperCase();
  if (!code) {
    showToast(`Could not detect product code from ${file.name}.`, "warning");
    return null;
  }
  const b64 = await new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(r.result);
    r.onerror = reject;
    r.readAsDataURL(file);
  });
  const res = await apiFetch("/api/templates/upload", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ product_code: code, filename: file.name, data_base64: b64 })
  });
  if (res.already_unzipped) {
    showToast(`${code}.zip stored in Cloudinary (unchanged PNGs skipped re-unzipping).`);
  } else {
    showToast(`Uploaded ${code}.zip + ${res.uploaded_cloudinary.length} extracted template(s) to templates/${code}/ & synced Turso.`);
  }
  return res;
}

document.getElementById("assetTplFile").addEventListener("change", (e) => setSelectedZipFiles(e.target.files));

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
  zipDropZone.addEventListener("drop", async (e) => {
    const allFiles = Array.from((e.dataTransfer && e.dataTransfer.files) || []);
    const zipFiles = allFiles.filter((f) => f.name.toLowerCase().endsWith(".zip"));
    if (!zipFiles.length) {
      showToast("Only .zip files are allowed.", "warning");
      return;
    }
    const dropLabel = document.getElementById("assetZipDropLabel");
    for (let i = 0; i < zipFiles.length; i++) {
      const f = zipFiles[i];
      setSelectedZipFiles([f]);
      if (dropLabel) {
        dropLabel.innerHTML = `<span class="text-info"><i class="bi bi-hourglass-split me-1"></i>Uploading <strong>${esc(f.name)}</strong> (${i + 1}/${zipFiles.length})...</span>`;
      }
      try {
        await uploadSingleZipFile(f);
      } catch (err) {
        showToast(`${f.name}: ${err.message}`, "danger");
      }
    }
    document.getElementById("assetTemplateUploadForm").reset();
    setSelectedZipFiles([]);
    await loadAssets();
  });
}

document.getElementById("assetTemplateUploadForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const files = state.selectedZipFiles.length
    ? state.selectedZipFiles
    : Array.from(document.getElementById("assetTplFile").files || []);
  const zipFiles = files.filter((f) => f.name.toLowerCase().endsWith(".zip"));
  if (!zipFiles.length) {
    showToast("Only .zip files are allowed.", "warning");
    return;
  }
  const dropLabel = document.getElementById("assetZipDropLabel");
  for (let i = 0; i < zipFiles.length; i++) {
    const f = zipFiles[i];
    if (dropLabel) {
      dropLabel.innerHTML = `<span class="text-info"><i class="bi bi-hourglass-split me-1"></i>Uploading <strong>${esc(f.name)}</strong> (${i + 1}/${zipFiles.length})...</span>`;
    }
    try {
      await uploadSingleZipFile(f);
    } catch (err) {
      showToast(`${f.name}: ${err.message}`, "danger");
    }
  }
  document.getElementById("assetTemplateUploadForm").reset();
  setSelectedZipFiles([]);
  await loadAssets();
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

const zipSearchInp = document.getElementById("zipCodeSearchInput");
if (zipSearchInp) zipSearchInp.addEventListener("input", (e) => { state.zipSearch = e.target.value; renderTemplateZips(); });

const decSearchInp = document.getElementById("assetDecisionSearchInput");
if (decSearchInp) decSearchInp.addEventListener("input", (e) => { state.decisionSearch = e.target.value; renderDecisionAssets(); });

const cleanTplSearchInp = document.getElementById("cleanTplSearchInput");
if (cleanTplSearchInp) cleanTplSearchInp.addEventListener("input", (e) => { state.cleanTplSearch = e.target.value; renderCloudinaryGalleries(); });

const aiMockSearchInp = document.getElementById("aiMockupSearchInput");
if (aiMockSearchInp) aiMockSearchInp.addEventListener("input", (e) => { state.aiMockupSearch = e.target.value; renderCloudinaryGalleries(); });

const cleanTplFilter = document.getElementById("cleanTplCodeFilter");
if (cleanTplFilter) {
  cleanTplFilter.addEventListener("change", (e) => {
    state.cleanTplCode = e.target.value;
    renderCloudinaryGalleries();
  });
}
const aiMockFilter = document.getElementById("aiMockupCodeFilter");
if (aiMockFilter) {
  aiMockFilter.addEventListener("change", (e) => {
    state.aiMockupCode = e.target.value;
    renderCloudinaryGalleries();
  });
}

const inspBtn = document.getElementById("uploadInspirationBtn");
const inspInp = document.getElementById("inspirationFileInput");
const inspDrop = document.getElementById("inspirationDropZone");
if (inspBtn && inspInp) inspBtn.addEventListener("click", () => inspInp.click());
if (inspInp) inspInp.addEventListener("change", (e) => { if (e.target.files?.length) uploadInspirationFiles(e.target.files); e.target.value = ""; });
if (inspDrop) {
  inspDrop.addEventListener("click", () => inspInp && inspInp.click());
  ["dragenter", "dragover"].forEach((ev) => inspDrop.addEventListener(ev, (e) => { e.preventDefault(); e.stopPropagation(); inspDrop.style.borderColor = "#E91E63"; }));
  ["dragleave", "drop"].forEach((ev) => inspDrop.addEventListener(ev, (e) => { e.preventDefault(); e.stopPropagation(); inspDrop.style.borderColor = "rgba(233,30,99,0.4)"; }));
  inspDrop.addEventListener("drop", (e) => { if (e.dataTransfer?.files?.length) uploadInspirationFiles(e.dataTransfer.files); });
}

const brandForm = document.getElementById("brandInfoForm");
if (brandForm) {
  brandForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const brandName = (document.getElementById("brandNameInput")?.value || "").trim();
    const file = document.getElementById("brandLogoFile")?.files?.[0] || null;
    let b64 = "";
    if (file) {
      b64 = await new Promise((resolve, reject) => {
        const r = new FileReader();
        r.onload = () => resolve(r.result);
        r.onerror = reject;
        r.readAsDataURL(file);
      });
    }
    try {
      await apiFetch("/api/brand-info", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ brand_name: brandName, filename: file ? file.name : "", data_base64: b64 })
      });
      showToast("Saved brand info & logo to Cloudinary brand_info/.");
      if (document.getElementById("brandLogoFile")) document.getElementById("brandLogoFile").value = "";
      await loadBrandInfo();
    } catch (err) {
      showToast(err.message, "danger");
    }
  });
}

initLayout("assets", loadAssets);
