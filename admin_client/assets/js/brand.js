state.brandLogoImg = null;
state.brandLogoUrl = "";
state.brandSlogans = [];
state.brandClusters = [];

const LABEL_PRESETS = {
  neck: { w: 750, h: 450 },
  care: { w: 450, h: 750 },
  hang: { w: 600, h: 1050 },
  hem: { w: 600, h: 300 }
};

async function loadBrandInfo() {
  const nameInp = document.getElementById("brandNameInput");
  const lblTextInp = document.getElementById("lblBrandText");
  const box = document.getElementById("brandLogosGallery");
  const lblBox = document.getElementById("savedLabelsGallery");
  const lblCnt = document.getElementById("savedLabelsCount");
  try {
    const data = await apiFetch("/api/brand-info");
    if (data.brand_name) {
      if (nameInp) nameInp.value = data.brand_name;
      if (lblTextInp) lblTextInp.value = data.brand_name;
    }
    const logos = data.logos || [];
    if (box) {
      box.innerHTML = logos.length ? logos.map((it) => `
        <div class="col-6 col-sm-4 col-md-3 col-xl-2">
          <div class="glass-card p-2 h-100 d-flex flex-column gap-1">
            <a href="${esc(safeUrl(it.secure_url))}" target="_blank" class="text-decoration-none">
              <img src="${esc(safeUrl(it.secure_url))}" alt="${esc(it.filename)}"
                style="width:100%;height:110px;object-fit:contain;background:#fff;border-radius:10px;padding:6px;" />
            </a>
            <div class="d-flex justify-content-between align-items-center gap-1 mt-1">
              <span class="small text-secondary code-font text-truncate" title="${esc(it.filename)}">${esc(it.filename)}</span>
              <button class="btn btn-reject btn-sm px-2 py-0" type="button" title="Delete Logo"
                onclick="deleteBrandAsset('${escJs(it.public_id)}', '${escJs(it.filename)}')">
                <i class="bi bi-trash"></i>
              </button>
            </div>
          </div>
        </div>`).join("") : '<div class="col-12 small text-secondary">No brand logo uploaded yet.</div>';
    }

    const labels = data.labels || [];
    if (lblCnt) lblCnt.textContent = labels.length;
    if (lblBox) {
      lblBox.innerHTML = labels.length ? labels.map((it) => `
        <div class="col-6 col-sm-4 col-md-3 col-xl-2">
          <div class="glass-card p-2 h-100 d-flex flex-column gap-1">
            <a href="${esc(safeUrl(it.secure_url))}" target="_blank" class="text-decoration-none">
              <img src="${esc(safeUrl(it.secure_url))}" alt="${esc(it.filename)}"
                style="width:100%;height:110px;object-fit:contain;background:#161422;border-radius:10px;padding:6px;" />
            </a>
            <div class="d-flex justify-content-between align-items-center gap-1 mt-1">
              <span class="small text-secondary code-font text-truncate">${esc(it.filename)}</span>
              <div class="d-flex gap-1">
                <a class="btn btn-glass btn-sm px-2 py-0" href="${esc(safeUrl(it.secure_url))}" target="_blank" download="${esc(it.filename)}.png"><i class="bi bi-download"></i></a>
                <button class="btn btn-reject btn-sm px-2 py-0" type="button" title="Delete Label"
                  onclick="deleteBrandAsset('${escJs(it.public_id)}', '${escJs(it.filename)}')">
                  <i class="bi bi-trash"></i>
                </button>
              </div>
            </div>
          </div>
        </div>`).join("") : '<div class="col-12 small text-secondary">No saved labels yet.</div>';
    }

    if (!logos.length) {
      state.brandLogoUrl = "";
      state.brandLogoImg = null;
      renderLabelCanvas();
    } else if (logos[0].secure_url !== state.brandLogoUrl) {
      state.brandLogoUrl = logos[0].secure_url;
      const img = new Image();
      img.crossOrigin = "anonymous";
      img.onload = () => {
        state.brandLogoImg = img;
        renderLabelCanvas();
      };
      img.src = logos[0].secure_url;
    } else {
      renderLabelCanvas();
    }
  } catch (err) {
    if (box) box.innerHTML = `<div class="col-12 small text-danger">${esc(err.message)}</div>`;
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

window.deleteBrandAsset = async function (publicId, filename) {
  if (!confirm(`Delete ${filename} from Cloudinary brand_info/?`)) return;
  try {
    await apiFetch("/api/brand-info/delete-logo", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ public_id: publicId })
    });
    showToast(`Deleted ${filename} from Cloudinary.`);
    await loadBrandInfo();
  } catch (err) {
    showToast(err.message, "danger");
  }
};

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

function renderLabelCanvas() {
  const canvas = document.getElementById("labelCanvas");
  if (!canvas) return;
  const presetKey = document.getElementById("lblPreset").value || "neck";
  const dim = LABEL_PRESETS[presetKey] || LABEL_PRESETS.neck;
  canvas.width = dim.w;
  canvas.height = dim.h;

  const ctx = canvas.getContext("2d");
  const bg = document.getElementById("lblBgColor").value || "#111118";
  const fg = document.getElementById("lblFgColor").value || "#f5f5f7";
  const borderStyle = document.getElementById("lblBorder").value || "solid";
  const sizeVal = document.getElementById("lblSize").value || "";
  const brandTxt = document.getElementById("lblBrandText").value.trim();
  const tagline = document.getElementById("lblTagline").value.trim();
  const fabric = document.getElementById("lblFabric").value.trim();
  const origin = document.getElementById("lblOrigin").value.trim();
  const care = document.getElementById("lblCare").value.trim();
  const website = document.getElementById("lblWebsite").value.trim();
  const useLogo = document.getElementById("lblUseLogo").checked;
  const invertLogo = document.getElementById("lblInvertLogo").checked;
  const logoScale = Number(document.getElementById("lblLogoScale").value || 60) / 100;

  ctx.fillStyle = bg;
  ctx.fillRect(0, 0, dim.w, dim.h);

  if (borderStyle !== "none") {
    ctx.save();
    ctx.strokeStyle = fg;
    ctx.lineWidth = 4;
    if (borderStyle === "dashed") ctx.setLineDash([12, 8]);
    ctx.strokeRect(18, 18, dim.w - 36, dim.h - 36);
    ctx.restore();
  }

  let curY = dim.h > dim.w ? 72 : 44;
  if (presetKey === "hang") {
    ctx.beginPath();
    ctx.arc(dim.w / 2, 46, 12, 0, Math.PI * 2);
    ctx.strokeStyle = fg;
    ctx.lineWidth = 3;
    ctx.stroke();
    curY = 92;
  }

  if (useLogo && state.brandLogoImg) {
    const img = state.brandLogoImg;
    const maxW = (dim.w - 80) * logoScale;
    const maxH = (dim.h * 0.42) * logoScale;
    const ratio = Math.min(maxW / img.width, maxH / img.height);
    const dw = Math.round(img.width * ratio);
    const dh = Math.round(img.height * ratio);

    const tmp = document.createElement("canvas");
    tmp.width = dw;
    tmp.height = dh;
    const tctx = tmp.getContext("2d");
    tctx.drawImage(img, 0, 0, dw, dh);
    // Make pure/near-white background transparent so logo sits cleanly on label
    const idata = tctx.getImageData(0, 0, dw, dh);
    const d = idata.data;
    for (let i = 0; i < d.length; i += 4) {
      const lum = (d[i] + d[i + 1] + d[i + 2]) / 3;
      if (lum > 235) {
        d[i + 3] = 0;
      } else if (invertLogo) {
        d[i] = 255 - d[i];
        d[i + 1] = 255 - d[i + 1];
        d[i + 2] = 255 - d[i + 2];
      }
    }
    tctx.putImageData(idata, 0, 0);
    ctx.drawImage(tmp, (dim.w - dw) / 2, curY);
    curY += dh + 18;
  } else if (brandTxt) {
    ctx.fillStyle = fg;
    ctx.font = "800 44px Inter, sans-serif";
    ctx.textAlign = "center";
    ctx.fillText(brandTxt, dim.w / 2, curY + 38);
    curY += 58;
  }

  ctx.fillStyle = fg;
  ctx.textAlign = "center";
  if (tagline) {
    ctx.font = "600 18px Inter, sans-serif";
    ctx.fillText(tagline.toUpperCase(), dim.w / 2, curY + 14);
    curY += 34;
  }

  if (sizeVal) {
    const badgeW = Math.max(54, sizeVal.length * 16 + 24);
    ctx.strokeStyle = fg;
    ctx.lineWidth = 2.5;
    ctx.strokeRect((dim.w - badgeW) / 2, curY, badgeW, 34);
    ctx.font = "700 18px 'JetBrains Mono', monospace";
    ctx.fillText(sizeVal, dim.w / 2, curY + 23);
    curY += 54;
  }

  const lines = [fabric, origin, care, website].filter(Boolean);
  ctx.font = "500 14px 'JetBrains Mono', monospace";
  const lineGap = dim.h > dim.w ? 28 : 22;
  const maxTextW = dim.w - 72;
  lines.forEach((ln) => {
    ctx.fillText(ln, dim.w / 2, curY, maxTextW);
    curY += lineGap;
  });
}

document.getElementById("brandInfoForm").addEventListener("submit", async (e) => {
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

[
  "lblPreset", "lblSize", "lblBrandText", "lblTagline", "lblFabric", "lblOrigin",
  "lblCare", "lblWebsite", "lblBorder", "lblBgColor", "lblFgColor", "lblLogoScale",
  "lblUseLogo", "lblInvertLogo"
].forEach((id) => {
  const el = document.getElementById(id);
  if (el) el.addEventListener("input", renderLabelCanvas);
  if (el) el.addEventListener("change", renderLabelCanvas);
});

document.getElementById("downloadLabelBtn").addEventListener("click", () => {
  const canvas = document.getElementById("labelCanvas");
  const preset = document.getElementById("lblPreset").value || "label";
  const size = document.getElementById("lblSize").value || "all";
  const a = document.createElement("a");
  a.href = canvas.toDataURL("image/png");
  a.download = `label_${preset}_${size}.png`.toLowerCase();
  document.body.appendChild(a);
  a.click();
  a.remove();
});

document.getElementById("saveLabelCloudBtn").addEventListener("click", async () => {
  const canvas = document.getElementById("labelCanvas");
  const preset = document.getElementById("lblPreset").value || "label";
  const size = document.getElementById("lblSize").value || "all";
  const name = `label_${preset}_${size}`.toLowerCase();
  try {
    await apiFetch("/api/brand-info/labels", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name, data_base64: canvas.toDataURL("image/png") })
    });
    showToast(`Saved ${name}.png to Cloudinary brand_info/labels/.`);
    await loadBrandInfo();
  } catch (err) {
    showToast(err.message, "danger");
  }
});

function parseSlogans(raw) {
  const s = String(raw || "").trim();
  if (!s) return [];
  if (s.startsWith("[")) {
    try {
      const arr = JSON.parse(s);
      if (Array.isArray(arr)) return arr.map((x) => String(x || "").trim()).filter(Boolean);
    } catch { }
  }
  return s.split(/\r?\n/).map((x) => x.trim()).filter(Boolean);
}

function renderSlogans() {
  const box = document.getElementById("sloganListContainer");
  if (!box) return;
  if (!state.brandSlogans.length) {
    box.innerHTML = '<span class="small text-secondary">No slogans added yet.</span>';
    return;
  }
  box.innerHTML = state.brandSlogans.map((sl, i) => `
    <span class="filter-pill active d-inline-flex align-items-center gap-2 py-1 px-2" style="font-size:0.8rem;">
      <span>${esc(sl)}</span>
      <button type="button" class="btn btn-sm p-0 text-white border-0 bg-transparent" title="Remove slogan" onclick="removeSlogan(${i})">
        <i class="bi bi-x-lg"></i>
      </button>
    </span>`).join("");
}

window.removeSlogan = function (idx) {
  state.brandSlogans.splice(idx, 1);
  renderSlogans();
};

function parseClusters(raw) {
  const s = String(raw || "").trim();
  if (!s) return [];
  if (s.startsWith("[")) {
    try {
      const arr = JSON.parse(s);
      if (Array.isArray(arr)) {
        return arr
          .filter((x) => x && (x.title || x.value))
          .map((x) => ({ title: String(x.title || "").trim(), value: String(x.value || "").trim() }));
      }
    } catch { }
  }
  return [{ title: "General Direction", value: s }];
}

function renderClusters() {
  const box = document.getElementById("clustersContainer");
  if (!box) return;
  if (!state.brandClusters.length) {
    box.innerHTML = '<div class="col-12 small text-secondary">No design clusters added yet. Add a cluster title and value above.</div>';
    return;
  }
  box.innerHTML = state.brandClusters.map((cl, i) => `
    <div class="col-md-6">
      <div class="p-2 rounded-3 d-flex flex-column gap-2" style="background:rgba(255,255,255,0.04);border:1px solid var(--glass-border);">
        <div class="d-flex align-items-center justify-content-between gap-2">
          <input type="text" class="form-control form-control-sm fw-semibold" value="${esc(cl.title)}"
            placeholder="Cluster Title" oninput="updateCluster(${i}, 'title', this.value)" />
          <button type="button" class="btn btn-reject btn-sm px-2 py-1" title="Remove cluster" onclick="removeCluster(${i})">
            <i class="bi bi-trash"></i>
          </button>
        </div>
        <textarea class="form-control form-control-sm" rows="2" placeholder="Cluster Value"
          oninput="updateCluster(${i}, 'value', this.value)">${esc(cl.value)}</textarea>
      </div>
    </div>`).join("");
}

window.updateCluster = function (idx, field, val) {
  if (state.brandClusters[idx]) state.brandClusters[idx][field] = val;
};

window.removeCluster = async function (idx) {
  state.brandClusters.splice(idx, 1);
  renderClusters();
  await persistBrandProfile(true);
};

async function persistBrandProfile(silent = false) {
  const cleanClusters = state.brandClusters
    .map((c) => ({ title: String(c.title || "").trim(), value: String(c.value || "").trim() }))
    .filter((c) => c.title || c.value);
  const payload = {
    brand_name: (document.getElementById("brandNameInput")?.value || "").trim(),
    brand_motto: JSON.stringify(state.brandSlogans),
    target_audience: (document.getElementById("bpAudience")?.value || "").trim(),
    design_inspiration: JSON.stringify(cleanClusters),
    clusters: cleanClusters,
    clothing_types: (document.getElementById("bpClothingTypes")?.value || "").trim(),
    print_methods: (document.getElementById("bpPrintMethods")?.value || "").trim(),
    color_palette_notes: (document.getElementById("bpPaletteNotes")?.value || "").trim()
  };
  try {
    const res = await apiFetch("/api/brand-profile", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    const updEl = document.getElementById("brandProfileUpdated");
    if (updEl && res?.updated_at) updEl.textContent = `Last saved: ${res.updated_at}`;
    if (!silent) showToast("Saved brand motto, design clusters & clothing categories to Turso!");
  } catch (err) {
    showToast(err.message, "danger");
  }
}

async function loadBrandProfile() {
  try {
    const p = await apiFetch("/api/brand-profile");
    const setVal = (id, v) => { const el = document.getElementById(id); if (el) el.value = v || ""; };
    state.brandSlogans = parseSlogans(p.brand_motto);
    renderSlogans();
    setVal("bpAudience", p.target_audience);
    state.brandClusters = Array.isArray(p.clusters) && p.clusters.length
      ? p.clusters.map((c) => ({ title: String(c.title || "").trim(), value: String(c.value || "").trim() }))
      : parseClusters(p.design_inspiration);
    renderClusters();
    setVal("bpClothingTypes", p.clothing_types);
    setVal("bpPrintMethods", p.print_methods || "DTF, DTG, Puff, Embroidery");
    setVal("bpPaletteNotes", p.color_palette_notes);
    const updEl = document.getElementById("brandProfileUpdated");
    if (updEl && p.updated_at) updEl.textContent = `Last saved: ${p.updated_at}`;
    syncClothingChips();
  } catch (err) {
    showToast(err.message, "danger");
  }
}

function syncClothingChips() {
  const inp = document.getElementById("bpClothingTypes");
  if (!inp) return;
  const activeSet = new Set(
    inp.value.split(",").map((s) => s.trim().toLowerCase()).filter(Boolean)
  );
  document.querySelectorAll("#clothingCategoryChips .filter-pill").forEach((btn) => {
    const cat = String(btn.dataset.cat || "").trim().toLowerCase();
    btn.classList.toggle("active", activeSet.has(cat));
  });
}

async function loadBrandPage() {
  await Promise.all([loadBrandInfo(), loadBrandProfile(), loadInspirations()]);
}

document.querySelectorAll("#clothingCategoryChips .filter-pill").forEach((btn) => {
  btn.addEventListener("click", () => {
    const inp = document.getElementById("bpClothingTypes");
    if (!inp) return;
    const cat = String(btn.dataset.cat || "").trim();
    const parts = inp.value.split(",").map((s) => s.trim()).filter(Boolean);
    const idx = parts.findIndex((s) => s.toLowerCase() === cat.toLowerCase());
    if (idx >= 0) parts.splice(idx, 1);
    else parts.push(cat);
    inp.value = parts.join(", ");
    syncClothingChips();
  });
});

const bpClothingInp = document.getElementById("bpClothingTypes");
if (bpClothingInp) bpClothingInp.addEventListener("input", syncClothingChips);

const newSloganInp = document.getElementById("newSloganInput");
const addSloganBtn = document.getElementById("addSloganBtn");
function addSloganFromInput() {
  if (!newSloganInp) return;
  const val = newSloganInp.value.trim();
  if (!val) return;
  if (!state.brandSlogans.some((s) => s.toLowerCase() === val.toLowerCase())) {
    state.brandSlogans.push(val);
    renderSlogans();
  }
  newSloganInp.value = "";
}
if (addSloganBtn) addSloganBtn.addEventListener("click", addSloganFromInput);
if (newSloganInp) {
  newSloganInp.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); addSloganFromInput(); }
  });
}

const newClTitle = document.getElementById("newClusterTitle");
const newClVal = document.getElementById("newClusterValue");
const addClBtn = document.getElementById("addClusterBtn");
async function addClusterFromInput(saveNow = true) {
  if (!newClTitle || !newClVal) return;
  const t = newClTitle.value.trim();
  const v = newClVal.value.trim();
  if (!t && !v) return;
  state.brandClusters.push({ title: t || "Cluster", value: v });
  renderClusters();
  newClTitle.value = "";
  newClVal.value = "";
  if (saveNow) {
    await persistBrandProfile(true);
    showToast("Design cluster saved to Turso.");
  }
}
if (addClBtn) addClBtn.addEventListener("click", () => addClusterFromInput(true));
if (newClVal) {
  newClVal.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); addClusterFromInput(true); }
  });
}

const bpForm = document.getElementById("brandProfileForm");
if (bpForm) {
  bpForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (newSloganInp && newSloganInp.value.trim()) addSloganFromInput();
    if ((newClTitle && newClTitle.value.trim()) || (newClVal && newClVal.value.trim())) await addClusterFromInput(false);
    await persistBrandProfile(false);
    await loadBrandProfile();
  });
}

initLayout("brand", loadBrandPage);
