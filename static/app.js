const state = {
  token: localStorage.getItem("booking_token") || null,
  user: null,
  authMode: "login",
  activeView: "browse",
  events: [],
  holds: [],
  bookings: [],
  holdIdempotencyKeys: {},
};

const els = {
  authSection: document.getElementById("auth-section"),
  appSection: document.getElementById("app-section"),
  authStatus: document.getElementById("auth-status"),
  currentUsername: document.getElementById("current-username"),
  logoutBtn: document.getElementById("logout-btn"),
  tabLogin: document.getElementById("tab-login"),
  tabSignup: document.getElementById("tab-signup"),
  authForm: document.getElementById("auth-form"),
  authUsername: document.getElementById("auth-username"),
  authPassword: document.getElementById("auth-password"),
  authSubmit: document.getElementById("auth-submit"),
  toast: document.getElementById("toast"),
  eventsList: document.getElementById("events-list"),
  myHoldsList: document.getElementById("my-holds-list"),
  myBookingsList: document.getElementById("my-bookings-list"),
  createEventForm: document.getElementById("create-event-form"),
};

function showToast(message, type = "success") {
  els.toast.textContent = message;
  els.toast.className = `toast ${type}`;
  els.toast.classList.remove("hidden");
  clearTimeout(showToast._timer);
  showToast._timer = setTimeout(() => {
    els.toast.classList.add("hidden");
  }, 4500);
}

async function api(path, options = {}) {
  const headers = { ...(options.headers || {}) };
  if (options.body && !headers["Content-Type"]) {
    headers["Content-Type"] = "application/json";
  }
  if (state.token) {
    headers["Authorization"] = `Bearer ${state.token}`;
  }
  const resp = await fetch(path, { ...options, headers });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(data.detail || `Request failed (${resp.status})`);
  }
  return data;
}

function getOrCreateIdempotencyKey(holdId) {
  if (!state.holdIdempotencyKeys[holdId]) {
    state.holdIdempotencyKeys[holdId] =
      (crypto.randomUUID && crypto.randomUUID()) ||
      `idem-${holdId}-${Date.now()}-${Math.random().toString(16).slice(2)}`;
  }
  return state.holdIdempotencyKeys[holdId];
}

function setAuthMode(mode) {
  state.authMode = mode;
  els.tabLogin.classList.toggle("active", mode === "login");
  els.tabSignup.classList.toggle("active", mode === "signup");
  els.authSubmit.textContent = mode === "login" ? "Log In" : "Create Account";
}

function setView(viewName) {
  state.activeView = viewName;
  document.querySelectorAll(".nav-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.view === viewName);
  });
  document.querySelectorAll(".view").forEach((v) => v.classList.add("hidden"));
  document.getElementById(`view-${viewName}`).classList.remove("hidden");
  if (viewName === "browse") {
    loadEvents();
  } else if (viewName === "my-bookings") {
    loadMyBookings();
  }
}

function renderAuthState() {
  const loggedIn = Boolean(state.user);
  els.authSection.classList.toggle("hidden", loggedIn);
  els.appSection.classList.toggle("hidden", !loggedIn);
  els.authStatus.classList.toggle("hidden", !loggedIn);
  if (loggedIn) {
    els.currentUsername.textContent = state.user.username;
  }
}

function escapeHtml(str) {
  const div = document.createElement("div");
  div.textContent = str ?? "";
  return div.innerHTML;
}

function renderEvents() {
  if (!state.events.length) {
    els.eventsList.innerHTML = `<div class="card muted">No events yet. Switch to "Create Event" to launch one!</div>`;
    return;
  }

  els.eventsList.innerHTML = state.events
    .map((ev) => {
      const soldOut = ev.available_seats <= 0;
      const badgeClass = soldOut ? "badge-danger" : "badge-ok";
      const badgeText = soldOut ? "Sold Out" : `${ev.available_seats} left`;
      return `
        <article class="card event-card">
          <div class="event-top">
            <div>
              <h3>${escapeHtml(ev.name)}</h3>
              <p class="muted">by ${escapeHtml(ev.organiser_username)}</p>
            </div>
            <span class="badge ${badgeClass}">${badgeText}</span>
          </div>
          ${ev.description ? `<p class="muted">${escapeHtml(ev.description)}</p>` : ""}
          <div class="metrics">
            <div>
              <div class="metric-val">${ev.capacity}</div>
              <div class="metric-lbl">Capacity</div>
            </div>
            <div>
              <div class="metric-val">${ev.available_seats}</div>
              <div class="metric-lbl">Available</div>
            </div>
            <div>
              <div class="metric-val">${ev.active_holds}</div>
              <div class="metric-lbl">Held</div>
            </div>
            <div>
              <div class="metric-val">${ev.confirmed_bookings}</div>
              <div class="metric-lbl">Booked</div>
            </div>
          </div>
          <form class="hold-form" data-event-id="${ev.id}">
            <label>
              Seats
              <input type="number" name="quantity" min="1" max="${Math.max(1, ev.available_seats)}" value="1" required />
            </label>
            <label>
              TTL (sec)
              <input type="number" name="ttl_seconds" min="1" max="900" value="120" required />
            </label>
            <button class="btn btn-primary btn-sm" type="submit" ${soldOut ? "disabled" : ""}>Place Hold</button>
          </form>
        </article>
      `;
    })
    .join("");

  els.eventsList.querySelectorAll(".hold-form").forEach((form) => {
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const eventId = form.dataset.eventId;
      const quantity = Number(form.elements.quantity.value);
      const ttlSeconds = Number(form.elements.ttl_seconds.value);
      try {
        const res = await api(`/api/events/${eventId}/holds`, {
          method: "POST",
          body: JSON.stringify({ quantity, ttl_seconds: ttlSeconds }),
        });
        getOrCreateIdempotencyKey(res.hold.id);
        showToast(`Held ${quantity} seat(s) for ${ttlSeconds}s. Confirm in "My Bookings & Holds".`);
        await loadEvents();
        setView("my-bookings");
      } catch (err) {
        showToast(err.message, "error");
        await loadEvents();
      }
    });
  });
}

function statusBadge(status) {
  if (status === "ACTIVE") return `<span class="badge badge-warn">ACTIVE</span>`;
  if (status === "CONFIRMED") return `<span class="badge badge-ok">CONFIRMED</span>`;
  if (status === "EXPIRED") return `<span class="badge badge-muted">EXPIRED</span>`;
  return `<span class="badge badge-danger">${escapeHtml(status)}</span>`;
}

function renderMyBookings() {
  if (!state.holds.length) {
    els.myHoldsList.innerHTML = `<div class="card muted">You have no holds yet.</div>`;
  } else {
    els.myHoldsList.innerHTML = state.holds
      .map((h) => {
        const idemKey = getOrCreateIdempotencyKey(h.id);
        const remaining = h.status === "ACTIVE" ? Math.max(0, Math.ceil((h.expires_at_ms - Date.now()) / 1000)) : 0;
        const canAct = h.status === "ACTIVE" && remaining > 0;
        return `
          <div class="card row-card" data-hold-id="${h.id}">
            <div>
              <div>
                <strong>${escapeHtml(h.event_name || h.event_id)}</strong>
                ${statusBadge(h.status)}
              </div>
              <div class="muted">
                ${h.quantity} seat(s)
                ${h.status === "ACTIVE" ? `• Expires in <strong class="ttl-countdown" data-expires-ms="${h.expires_at_ms}">${remaining}s</strong>` : ""}
              </div>
              <div class="muted" style="margin-top:4px;">
                Idempotency-Key: <span class="code-chip">${escapeHtml(idemKey)}</span>
              </div>
            </div>
            <div class="row-actions">
              ${
                canAct
                  ? `
                    <button class="btn btn-success btn-sm confirm-hold-btn" data-hold-id="${h.id}">Confirm</button>
                    <button class="btn btn-danger btn-sm cancel-hold-btn" data-hold-id="${h.id}">Cancel Hold</button>
                  `
                  : h.status === "CONFIRMED"
                  ? `<button class="btn btn-secondary btn-sm retry-confirm-btn" data-hold-id="${h.id}">Retry Confirm (Idempotent)</button>`
                  : ""
              }
            </div>
          </div>
        `;
      })
      .join("");
  }

  if (!state.bookings.length) {
    els.myBookingsList.innerHTML = `<div class="card muted">You have no bookings yet.</div>`;
  } else {
    els.myBookingsList.innerHTML = state.bookings
      .map((b) => `
        <div class="card row-card">
          <div>
            <div>
              <strong>${escapeHtml(b.event_name || b.event_id)}</strong>
              ${statusBadge(b.status)}
            </div>
            <div class="muted">
              ${b.quantity} seat(s) • Booking ID: <span class="code-chip">${escapeHtml(b.id)}</span>
            </div>
            <div class="muted" style="margin-top:4px;">
              Idempotency-Key: <span class="code-chip">${escapeHtml(b.idempotency_key)}</span>
            </div>
          </div>
          <div class="row-actions">
            ${
              b.status === "CONFIRMED"
                ? `<button class="btn btn-danger btn-sm cancel-booking-btn" data-booking-id="${b.id}">Cancel Booking</button>`
                : ""
            }
          </div>
        </div>
      `)
      .join("");
  }

  els.myHoldsList.querySelectorAll(".confirm-hold-btn, .retry-confirm-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const holdId = btn.dataset.holdId;
      const key = getOrCreateIdempotencyKey(holdId);
      try {
        const res = await api(`/api/holds/${holdId}/confirm`, {
          method: "POST",
          headers: { "Idempotency-Key": key },
        });
        showToast(`Booking ${res.booking.id} confirmed (${res.booking.quantity} seat(s)).`);
        await loadMyBookings();
      } catch (err) {
        showToast(err.message, "error");
        await loadMyBookings();
      }
    });
  });

  els.myHoldsList.querySelectorAll(".cancel-hold-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        await api(`/api/holds/${btn.dataset.holdId}/cancel`, { method: "POST" });
        showToast("Hold cancelled and seats returned to inventory.");
        await loadMyBookings();
      } catch (err) {
        showToast(err.message, "error");
        await loadMyBookings();
      }
    });
  });

  els.myBookingsList.querySelectorAll(".cancel-booking-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        await api(`/api/bookings/${btn.dataset.bookingId}/cancel`, { method: "POST" });
        showToast("Booking cancelled and seats returned to inventory.");
        await loadMyBookings();
      } catch (err) {
        showToast(err.message, "error");
        await loadMyBookings();
      }
    });
  });
}

async function loadEvents() {
  if (!state.user) return;
  const data = await api("/api/events");
  state.events = data.events;
  renderEvents();
}

async function loadMyBookings() {
  if (!state.user) return;
  const data = await api("/api/my/bookings");
  state.holds = data.holds;
  state.bookings = data.bookings;
  renderMyBookings();
}

setInterval(() => {
  let expiredNow = false;
  document.querySelectorAll(".ttl-countdown").forEach((el) => {
    const expiresMs = Number(el.dataset.expiresMs);
    const remaining = Math.max(0, Math.ceil((expiresMs - Date.now()) / 1000));
    el.textContent = `${remaining}s`;
    if (remaining === 0) {
      expiredNow = true;
    }
  });
  if (expiredNow && state.user && state.activeView === "my-bookings") {
    loadMyBookings().catch(() => {});
  }
}, 1000);

els.tabLogin.addEventListener("click", () => setAuthMode("login"));
els.tabSignup.addEventListener("click", () => setAuthMode("signup"));

els.authForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  const username = els.authUsername.value.trim();
  const password = els.authPassword.value;
  try {
    const endpoint = state.authMode === "login" ? "/api/auth/login" : "/api/auth/signup";
    const data = await api(endpoint, {
      method: "POST",
      body: JSON.stringify({ username, password }),
    });
    state.token = data.access_token;
    state.user = data.user;
    localStorage.setItem("booking_token", state.token);
    renderAuthState();
    setView("browse");
    showToast(`Welcome, ${data.user.username}!`);
  } catch (err) {
    showToast(err.message, "error");
  }
});

els.logoutBtn.addEventListener("click", async () => {
  await api("/api/auth/logout", { method: "POST" }).catch(() => {});
  state.token = null;
  state.user = null;
  localStorage.removeItem("booking_token");
  renderAuthState();
});

document.querySelectorAll(".nav-btn").forEach((btn) => {
  btn.addEventListener("click", () => setView(btn.dataset.view));
});

document.getElementById("refresh-events-btn").addEventListener("click", () => {
  loadEvents().catch((err) => showToast(err.message, "error"));
});

document.getElementById("refresh-bookings-btn").addEventListener("click", () => {
  loadMyBookings().catch((err) => showToast(err.message, "error"));
});

els.createEventForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  const name = document.getElementById("event-name").value.trim();
  const capacity = Number(document.getElementById("event-capacity").value);
  const description = document.getElementById("event-description").value.trim();
  try {
    const data = await api("/api/events", {
      method: "POST",
      body: JSON.stringify({ name, capacity, description }),
    });
    els.createEventForm.reset();
    document.getElementById("event-capacity").value = "10";
    showToast(`Created event "${data.event.name}" with ${data.event.capacity} seats.`);
    setView("browse");
  } catch (err) {
    showToast(err.message, "error");
  }
});

async function bootstrap() {
  if (state.token) {
    try {
      const me = await api("/api/auth/me");
      state.user = me.user;
      renderAuthState();
      setView("browse");
      return;
    } catch {
      state.token = null;
      localStorage.removeItem("booking_token");
    }
  }
  renderAuthState();
}

bootstrap();
