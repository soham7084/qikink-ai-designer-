function showAuthMode(mode = "login") {
  const isSignup = mode === "signup";
  document.getElementById("loginForm").classList.toggle("d-none", isSignup);
  document.getElementById("signupForm").classList.toggle("d-none", !isSignup);
  document.getElementById("showLoginTabBtn").classList.toggle("active", !isSignup);
  document.getElementById("showSignupTabBtn").classList.toggle("active", isSignup);
  document.getElementById("loginError").classList.add("d-none");
  document.getElementById("loginInfo").classList.add("d-none");
}

function showLogin(mode = "login") {
  document.getElementById("loginView").classList.remove("d-none");
  showAuthMode(mode);
}

async function bootLogin() {
  try {
    await apiFetch("/api/auth/me");
    window.location.href = "pages/quotas.html";
  } catch {
    showLogin("login");
  }
}

document.getElementById("showLoginTabBtn").addEventListener("click", () => showAuthMode("login"));
document.getElementById("showSignupTabBtn").addEventListener("click", () => showAuthMode("signup"));
document.getElementById("switchToSignupLink").addEventListener("click", (e) => { e.preventDefault(); showAuthMode("signup"); });
document.getElementById("switchToLoginLink").addEventListener("click", (e) => { e.preventDefault(); showAuthMode("login"); });

document.getElementById("loginForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const errEl = document.getElementById("loginError");
  const infoEl = document.getElementById("loginInfo");
  errEl.classList.add("d-none");
  infoEl.classList.add("d-none");
  try {
    const res = await fetch(`${state.apiBase}/api/auth/login`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "include",
      body: JSON.stringify({
        identifier: document.getElementById("loginIdentifier").value.trim(),
        password: document.getElementById("loginPassword").value
      })
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || "Sign in failed.");
    state.token = data.token || "";
    localStorage.setItem("qikink_admin_bearer", state.token);
    window.location.href = "pages/quotas.html";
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
      headers: { "Content-Type": "application/json" },
      credentials: "include",
      body: JSON.stringify({
        name: document.getElementById("signupName").value.trim(),
        email: document.getElementById("signupEmail").value.trim(),
        phone: document.getElementById("signupPhone").value.trim(),
        password: document.getElementById("signupPassword").value
      })
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || "Sign up failed.");
    if (data.pending_approval) {
      infoEl.textContent = data.message || "Account created. Awaiting Super Admin approval before sign in.";
      infoEl.classList.remove("d-none");
      document.getElementById("signupForm").reset();
      showAuthMode("login");
      infoEl.textContent = data.message || "Account created. Awaiting Super Admin approval before sign in.";
      infoEl.classList.remove("d-none");
      return;
    }
    state.token = data.token || "";
    localStorage.setItem("qikink_admin_bearer", state.token);
    window.location.href = "pages/quotas.html";
  } catch (err) {
    errEl.textContent = err.message;
    errEl.classList.remove("d-none");
  }
});

bootLogin();
