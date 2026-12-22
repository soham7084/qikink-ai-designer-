state.aiMockups = [];
state.aiMockupCodes = [];
state.aiMockupCode = "ALL";
state.aiMockupSearch = "";

window.downloadMockupFile = async function (url, filename) {
  const cleanUrl = safeUrl(url);
  if (!cleanUrl) return;
  try {
    const resp = await fetch(cleanUrl, { mode: "cors" });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const blob = await resp.blob();
    const objUrl = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = objUrl;
    a.download = filename || "mockup.jpg";
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(objUrl);
  } catch {
    window.open(cleanUrl, "_blank");
  }
};

async function loadMockupsGallery() {
  const box = document.getElementById("aiMockupsGallery");
  try {
    const data = await apiFetch("/api/cloudinary/galleries");
    state.aiMockups = data.mockups || [];
    state.aiMockupCodes = data.mockup_codes || [];

    const sel = document.getElementById("aiMockupCodeFilter");
    if (sel) {
      const prev = state.aiMockupCode;
      sel.innerHTML = `<option value="ALL">All Products</option>` +
        state.aiMockupCodes.map((c) => `<option value="${esc(c)}" ${c === prev ? "selected" : ""}>${esc(c)}</option>`).join("");
    }
    renderMockupsGallery();
  } catch (err) {
    if (box) box.innerHTML = `<div class="col-12 small text-danger">${esc(err.message)}</div>`;
  }
}

window.onMockupImgError = function (imgEl) {
  const cardCol = imgEl.closest(".col-6");
  if (cardCol) cardCol.remove();
  const cntEl = document.getElementById("aiMockupCount");
  if (cntEl) {
    cntEl.textContent = document.querySelectorAll("#aiMockupsGallery > div").length;
  }
};

function renderMockupsGallery() {
  const q = (state.aiMockupSearch || "").trim().toLowerCase();
  const mocks = (state.aiMockups || []).filter((m) =>
    (state.aiMockupCode === "ALL" || m.product_code === state.aiMockupCode) &&
    (!q || String(m.product_code || "").toLowerCase().includes(q) || String(m.filename || "").toLowerCase().includes(q))
  );

  const cntEl = document.getElementById("aiMockupCount");
  if (cntEl) cntEl.textContent = mocks.length;

  const box = document.getElementById("aiMockupsGallery");
  if (!box) return;
  box.innerHTML = mocks.length ? mocks.map((m) => `
    <div class="col-6 col-sm-4 col-md-3 col-xl-2">
      <div class="glass-card p-2 h-100 d-flex flex-column gap-1">
        <a href="${esc(safeUrl(m.secure_url))}" target="_blank" class="text-decoration-none">
          <img src="${esc(safeUrl(m.secure_url))}" alt="${esc(m.filename)}" onerror="onMockupImgError(this)"
            style="width:100%;height:160px;object-fit:cover;background:#161422;border-radius:10px;" />
        </a>
        <div class="d-flex justify-content-between align-items-center mt-1 gap-1">
          <div class="d-flex gap-1 align-items-center">
            <span class="badge text-bg-info code-font">${esc(m.product_code)}</span>
            <span class="badge ${m.folder_kind === "approved" ? "text-bg-success" : "text-bg-secondary"}">${esc(m.folder_kind)}</span>
          </div>
          <button class="btn btn-glass btn-sm px-2 py-0" type="button" title="Download Mockup"
            onclick="downloadMockupFile('${escJs(m.secure_url)}', '${escJs(m.filename)}.jpg')">
            <i class="bi bi-download"></i>
          </button>
        </div>
        <div class="small text-secondary code-font text-truncate" title="${esc(m.filename)}">${esc(m.filename)}</div>
      </div>
    </div>`).join("") : '<div class="col-12 small text-secondary">No matching AI-designed mockups found.</div>';
}

document.getElementById("aiMockupSearchInput").addEventListener("input", (e) => {
  state.aiMockupSearch = e.target.value;
  renderMockupsGallery();
});
document.getElementById("aiMockupCodeFilter").addEventListener("change", (e) => {
  state.aiMockupCode = e.target.value;
  renderMockupsGallery();
});

initLayout("mockups", loadMockupsGallery);
