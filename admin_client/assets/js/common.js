const ADMIN_BASE = window.location.pathname.includes("/pages/") ? ".." : ".";

const DEFAULT_API_BASE = (() => {
  const saved = localStorage.getItem("qikink_api_base");
  if (saved) return saved.replace(/\/+$/, "");
  const { hostname, port, origin } = window.location;
  if ((hostname === "127.0.0.1" || hostname === "localhost") && port === "5500") {
    return "http://127.0.0.1:8765";
  }
  return origin;
})();

const state = {
  apiBase: DEFAULT_API_BASE,
  token: localStorage.getItem("qikink_admin_bearer") || "",
  activePage: "",
  admin: null,
  admins: [],
  busy: false
};

function applyTheme(theme) {
  const mode = theme === "light" ? "light" : "dark";
  document.documentElement.setAttribute("data-bs-theme", mode);
  if (document.body) {
    document.body.classList.toggle("theme-light", mode === "light");
  }
  localStorage.setItem("qikink_admin_theme", mode);
  const icon = document.getElementById("themeToggleIcon");
  const lbl = document.getElementById("themeToggleLabel");
  if (icon) icon.className = mode === "light" ? "bi bi-moon-stars-fill" : "bi bi-sun-fill";
  if (lbl) lbl.textContent = mode === "light" ? "Dark Mode" : "Light Mode";
}

applyTheme(localStorage.getItem("qikink_admin_theme") || "dark");

const esc = (s) => String(s || "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
const escJs = (s) => esc(String(s || "").replace(/\\/g, "\\\\").replace(/'/g, "\\'"));
const safeUrl = (u) => (/^(https?:\/\/|data:image\/)/i.test(String(u || "").trim()) ? u : "");

function showToast(msg, kind = "success") {
  const el = document.getElementById("globalToast");
  if (!el) return;
  el.className = `alert alert-${kind} py-2 px-3 small mb-3`;
  el.textContent = msg;
  el.classList.remove("d-none");
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => el.classList.add("d-none"), 4500);
}

function renderGlobalAlerts(alerts) {
  const alertsBox = document.getElementById("globalAlertsBox");
  if (!alertsBox) return;
  if (!alerts || !alerts.length) {
    alertsBox.classList.add("d-none");
    alertsBox.innerHTML = "";
    return;
  }
  alertsBox.classList.remove("d-none");
  alertsBox.innerHTML = alerts.map((a) => `
    <div class="alert alert-${a.severity === "critical" ? "danger" : "warning"} py-2 px-3 small mb-2">
      <i class="bi bi-exclamation-triangle-fill me-2"></i><strong>${esc(a.service)}:</strong> ${esc(a.message)}
    </div>`).join("");
}

async function apiFetch(path, opts = {}) {
  const headers = { ...(opts.headers || {}) };
  if (state.token) headers["Authorization"] = `Bearer ${state.token}`;
  const res = await fetch(`${state.apiBase}${path}`, {
    ...opts,
    headers,
    credentials: "include"
  });
  if (res.status === 401) {
    logoutLocal();
    throw new Error("Session expired. Please sign in.");
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

function logoutLocal() {
  state.token = "";
  localStorage.removeItem("qikink_admin_bearer");
  const p = window.location.pathname || "";
  if (p !== "/" && !p.endsWith("/index.html")) {
    window.location.href = `${ADMIN_BASE}/index.html`;
  }
}

async function _stitchPartial(mountId, relPath) {
  const el = document.getElementById(mountId);
  if (!el) return;
  const res = await fetch(`${ADMIN_BASE}/${relPath}`, { cache: "no-store" });
  if (res.ok) {
    el.innerHTML = await res.text();
  }
}

async function initLayout(activePage, onReadyOrRefresh) {
  state.activePage = activePage;

  await Promise.all([
    _stitchPartial("sidebarMount", "partials/sidebar.html"),
    _stitchPartial("topbarMount", "partials/topbar.html"),
    _stitchPartial("footerMount", "partials/footer.html")
  ]);

  applyTheme(localStorage.getItem("qikink_admin_theme") || "dark");

  const themeBtn = document.getElementById("themeToggleBtn");
  if (themeBtn) {
    themeBtn.addEventListener("click", () => {
      const next = document.body.classList.contains("theme-light") ? "dark" : "light";
      applyTheme(next);
    });
  }

  const PAGE_TITLES = {
    quotas: "System & Quotas",
    pipeline: "Design Jobs",
    review: "Review Queue",
    assets: "Assets & Decisions",
    mockups: "Mockups Gallery",
    brand: "Brand & Labels",
    tables: "Turso Tables & CSV",
    admins: "Admins"
  };
  const titleEl = document.getElementById("topbarPageTitle");
  if (titleEl) titleEl.textContent = PAGE_TITLES[activePage] || "Admin Studio";

  document.querySelectorAll("[data-page]").forEach((el) => {
    const p = el.dataset.page;
    el.setAttribute("href", `${ADMIN_BASE}/pages/${p}.html`);
    el.classList.toggle("active", p === activePage);
  });

  if (localStorage.getItem("qikink_admin_sidebar_collapsed") === "1") {
    const sb = document.getElementById("leftSidebar");
    if (sb) sb.classList.add("collapsed");
  }

  const toggleBtn = document.getElementById("sidebarToggleBtn");
  if (toggleBtn) {
    toggleBtn.addEventListener("click", () => {
      const sb = document.getElementById("leftSidebar");
      if (!sb) return;
      sb.classList.toggle("collapsed");
      localStorage.setItem("qikink_admin_sidebar_collapsed", sb.classList.contains("collapsed") ? "1" : "0");
    });
  }

  const logoutBtn = document.getElementById("sidebarLogoutBtn");
  if (logoutBtn) {
    logoutBtn.addEventListener("click", async () => {
      await fetch(`${state.apiBase}/api/auth/logout`, { method: "POST", credentials: "include" }).catch(() => {});
      logoutLocal();
    });
  }

  const refreshBtn = document.getElementById("globalRefreshBtn");
  if (refreshBtn && typeof onReadyOrRefresh === "function") {
    refreshBtn.addEventListener("click", () => onReadyOrRefresh());
  }

  try {
    const me = await apiFetch("/api/auth/me");
    state.admin = me.admin;
    state.admins = me.admins || [];
    const ident = (state.admin && (state.admin.email || state.admin.phone)) || "";
    const emailEl = document.getElementById("sidebarAdminEmail");
    if (emailEl && state.admin) {
      emailEl.textContent = ident;
    }
    if (state.admin) {
      const nameStr = state.admin.name || ident.split("@")[0] || "Admin";
      const roleStr = String(state.admin.role || "admin").replace(/_/g, " ").toUpperCase();
      const avEl = document.getElementById("topbarUserAvatar");
      const nmEl = document.getElementById("topbarUserName");
      const rlEl = document.getElementById("topbarUserRole");
      const idEl = document.getElementById("topbarUserIdentifier");
      if (avEl) avEl.textContent = nameStr.charAt(0).toUpperCase();
      if (nmEl) nmEl.textContent = nameStr;
      if (rlEl) rlEl.textContent = roleStr;
      if (idEl) idEl.textContent = ident;
    }
  } catch {
    logoutLocal();
    return;
  }

  // Keep Review Queue badge & global alerts synced across all pages
  apiFetch("/api/jobs/awaiting").then((d) => {
    const badge = document.getElementById("topQueueBadge");
    if (badge) badge.textContent = (d.counts && d.counts.AWAITING_HUMAN) || d.count || 0;
  }).catch(() => {});

  if (typeof onReadyOrRefresh === "function") {
    await onReadyOrRefresh();
  }
}
