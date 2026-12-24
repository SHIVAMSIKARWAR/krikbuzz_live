(() => {
  "use strict";

  const MATCH_ID = "demo";
  const state = {
    token: localStorage.getItem("kb_token") || "",
    user: JSON.parse(localStorage.getItem("kb_user") || "null"),
    lastSeq: 0,
    balls: new Map(),
    scorecard: null,
    ws: null,
    retryMs: 800,
    authMode: "login",
    notificationsOn: false,
  };

  const $ = (id) => document.getElementById(id);

  function showToast(msg, ms = 3200) {
    const el = $("toast");
    el.textContent = msg;
    el.classList.remove("hidden");
    clearTimeout(el._t);
    el._t = setTimeout(() => el.classList.add("hidden"), ms);
  }

  function escapeHtml(s) {
    const d = document.createElement("div");
    d.textContent = String(s ?? "");
    return d.innerHTML;
  }

  function authHeaders() {
    const h = { "Content-Type": "application/json" };
    if (state.token) h["Authorization"] = `Bearer ${state.token}`;
    return h;
  }

  async function api(path, opts = {}) {
    const res = await fetch(path, {
      ...opts,
      headers: { ...authHeaders(), ...(opts.headers || {}) },
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const err = new Error(data.detail || `Request failed (${res.status})`);
      err.status = res.status;
      throw err;
    }
    return data;
  }

  function ballPillInfo(b) {
    if (b.is_wicket) return { label: "W", cls: "wicket" };
    if (b.extra_type === "wide") return { label: `${b.total_runs}Wd`, cls: "extra" };
    if (b.extra_type === "noball") return { label: `${b.total_runs}Nb`, cls: "extra" };
    if (b.runs_off_bat === 6) return { label: "6", cls: "six" };
    if (b.runs_off_bat === 4) return { label: "4", cls: "four" };
    return { label: String(b.total_runs), cls: "" };
  }

  function renderScorecard(sc) {
    state.scorecard = sc;
    localStorage.setItem("kb_cached_scorecard", JSON.stringify(sc));
    $("matchTitle").textContent = sc.title;
    $("battingTeam").textContent = sc.batting_team;
    $("scoreBig").textContent = `${sc.runs}/${sc.wickets}`;
    $("oversText").textContent = `(${sc.overs} ov)`;
    $("crrVal").textContent = Number(sc.run_rate || 0).toFixed(2);
    $("viewerCount").textContent = `${sc.viewers || 1} live`;
    $("seqBadge").textContent = `seq ${state.lastSeq}`;

    if (sc.target != null) {
      $("targetBox").classList.remove("hidden");
      $("rrrBox").classList.remove("hidden");
      $("targetVal").textContent = sc.target;
      $("rrrVal").textContent = Number(sc.required_rate || 0).toFixed(2);
      $("chaseLine").classList.remove("hidden");
      $("chaseLine").textContent = `${sc.batting_team} need ${sc.runs_needed} runs off ${sc.balls_left} ball(s)`;
    } else {
      $("targetBox").classList.add("hidden");
      $("rrrBox").classList.add("hidden");
      $("chaseLine").classList.add("hidden");
    }

    const pills = $("recentBalls");
    if (sc.recent && sc.recent.length) {
      pills.innerHTML = sc.recent
        .map((lbl) => {
          let cls = "";
          if (lbl === "W") cls = "wicket";
          else if (lbl === "6") cls = "six";
          else if (lbl === "4") cls = "four";
          else if (lbl.includes("Wd") || lbl.includes("Nb")) cls = "extra";
          return `<span class="pill ${cls}">${escapeHtml(lbl)}</span>`;
        })
        .join("");
    }

    const predOver = sc.next_predictable_over || 1;
    $("predTargetLabel").textContent = `Innings ${sc.current_innings} · Over ${predOver}`;
  }

  function renderBallFeed() {
    const list = $("ballFeed");
    const items = Array.from(state.balls.values()).sort((a, b) => b.seq - a.seq).slice(0, 40);
    if (!items.length) {
      list.innerHTML = `<li class="empty-state">Waiting for live deliveries from the simulator…</li>`;
      return;
    }
    list.innerHTML = items
      .map((b) => {
        const p = ballPillInfo(b);
        const ov = `${b.over - 1}.${b.ball_in_over}`;
        const comm = b.commentary
          ? escapeHtml(b.commentary)
          : `${escapeHtml(b.bowler)} to ${escapeHtml(b.batsman)} — generating AI commentary…`;
        return `
          <li class="feed-item">
            <span class="feed-ov">${ov}</span>
            <span class="pill ${p.cls}">${escapeHtml(p.label)}</span>
            <div class="feed-body">
              <div>${comm}</div>
              <div class="feed-meta">seq ${b.seq} · Inn ${b.innings} · ${escapeHtml(b.batsman)} vs ${escapeHtml(b.bowler)}</div>
            </div>
          </li>`;
      })
      .join("");
  }

  async function refreshMatch() {
    try {
      const sc = await api(`/api/matches/${MATCH_ID}`);
      renderScorecard(sc);
      if (sc.summaries && sc.summaries.length) {
        const last = sc.summaries[sc.summaries.length - 1];
        renderSummary(last.innings, last.highlights);
      }
    } catch (_e) {
      const cached = localStorage.getItem("kb_cached_scorecard");
      if (cached) renderScorecard(JSON.parse(cached));
    }
  }

  function renderSummary(innings, highlights) {
    const box = $("inningsSummary");
    box.classList.remove("hidden");
    box.innerHTML = `<strong>Innings ${innings} AI Highlights</strong><ul>${highlights
      .map((h) => `<li>${escapeHtml(h)}</li>`)
      .join("")}</ul>`;
  }

  function handleBall(ball, isLive) {
    if (state.balls.has(ball.seq)) return;
    state.balls.set(ball.seq, ball);
    if (ball.seq > state.lastSeq) state.lastSeq = ball.seq;
    $("seqBadge").textContent = `seq ${state.lastSeq}`;
    renderBallFeed();
    refreshMatch();

    if (isLive && ball.is_wicket && state.notificationsOn && "Notification" in window) {
      if (Notification.permission === "granted") {
        new Notification("WICKET! Krikbuzz Live", {
          body: `${ball.batsman} is out (${ball.wicket_type || "out"}) off ${ball.bowler}!`,
        });
      }
    }
  }

  function connectWS() {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const url = `${proto}//${location.host}/ws?matchId=${MATCH_ID}&since=${state.lastSeq}`;
    $("connStatus").textContent = state.lastSeq ? `Reconnecting from seq ${state.lastSeq}…` : "Connecting…";

    const ws = new WebSocket(url);
    state.ws = ws;

    ws.onopen = () => {
      state.retryMs = 800;
      $("liveDot").classList.add("connected");
      $("offlineBanner").classList.add("hidden");
      $("connStatus").textContent = "Live · Realtime WS";
    };

    ws.onmessage = (ev) => {
      let msg;
      try { msg = JSON.parse(ev.data); } catch { return; }
      if (msg.type === "ball") {
        handleBall(msg, true);
      } else if (msg.type === "commentary") {
        const b = state.balls.get(msg.seq);
        if (b) {
          b.commentary = msg.commentary;
          renderBallFeed();
        }
      } else if (msg.type === "chat") {
        appendChat(msg);
      } else if (msg.type === "leaderboard") {
        renderLeaderboard(msg.leaderboard || []);
        loadMyPredictions();
      } else if (msg.type === "innings_summary") {
        renderSummary(msg.innings, msg.highlights || []);
      } else if (msg.type === "reset") {
        state.balls.clear();
        state.lastSeq = 0;
        renderBallFeed();
        refreshMatch();
        showToast("New match cycle started!");
      }
    };

    ws.onclose = () => {
      $("liveDot").classList.remove("connected");
      $("connStatus").textContent = "Disconnected — retrying…";
      if (!navigator.onLine) $("offlineBanner").classList.remove("hidden");
      setTimeout(connectWS, state.retryMs);
      state.retryMs = Math.min(state.retryMs * 1.8, 8000);
    };
  }

  function appendChat(msg) {
    const box = $("chatMessages");
    const empty = box.querySelector(".empty-state");
    if (empty) empty.remove();
    const div = document.createElement("div");
    div.className = "chat-msg";
    div.innerHTML = `<strong>${escapeHtml(msg.user_name)}</strong>${escapeHtml(msg.text)}`;
    box.appendChild(div);
    box.scrollTop = box.scrollHeight;
  }

  async function loadChat() {
    try {
      const data = await api(`/api/matches/${MATCH_ID}/chat`);
      const box = $("chatMessages");
      if (!data.messages.length) {
        box.innerHTML = `<p class="empty-state">No messages yet. Say hello to fellow fans!</p>`;
        return;
      }
      box.innerHTML = "";
      data.messages.forEach(appendChat);
    } catch (_e) {}
  }

  function renderLeaderboard(rows) {
    const wrap = $("lbWrap");
    if (!rows.length) {
      wrap.innerHTML = `<p class="empty-state">No scored predictions yet. Be the first on the board!</p>`;
      return;
    }
    wrap.innerHTML = `
      <table class="lb-table">
        <thead><tr><th>#</th><th>Fan</th><th>Exact</th><th>Pts</th></tr></thead>
        <tbody>${rows
          .map(
            (r) =>
              `<tr><td>${r.rank}</td><td>${escapeHtml(r.name)}</td><td>${r.exact_hits}</td><td><strong>${r.points}</strong></td></tr>`
          )
          .join("")}</tbody>
      </table>`;
  }

  async function loadLeaderboard() {
    try {
      const data = await api(`/api/matches/${MATCH_ID}/leaderboard`);
      renderLeaderboard(data.leaderboard || []);
    } catch (_e) {}
  }

  async function loadMyPredictions() {
    const list = $("myPredList");
    if (!state.token) {
      list.innerHTML = `<li class="empty-state">Sign in to make predictions and climb the leaderboard.</li>`;
      return;
    }
    try {
      const data = await api(`/api/matches/${MATCH_ID}/predictions/me`);
      if (!data.predictions.length) {
        list.innerHTML = `<li class="empty-state">No predictions yet. Pick a bucket above!</li>`;
        return;
      }
      list.innerHTML = data.predictions
        .map((p) => {
          const badge = p.scored
            ? `→ actual ${p.actual_runs} (${p.actual_bucket}) · <strong>+${p.points} pts</strong>`
            : "pending";
          return `<li class="feed-item"><div class="feed-body">Inn ${p.innings}, Over ${p.over}: <strong>${escapeHtml(p.bucket)}</strong> ${badge}</div></li>`;
        })
        .join("");
    } catch (_e) {}
  }

  function updateAuthUI() {
    if (state.user) {
      $("authBtn").textContent = `${state.user.name} · Out`;
      if (state.user.role === "admin") $("adminControls").classList.remove("hidden");
      else $("adminControls").classList.add("hidden");
    } else {
      $("authBtn").textContent = "Sign in";
      $("adminControls").classList.add("hidden");
    }
    loadMyPredictions();
  }

  function clearAuth() {
    state.token = "";
    state.user = null;
    localStorage.removeItem("kb_token");
    localStorage.removeItem("kb_user");
    updateAuthUI();
  }

  async function restoreSession() {
    const token = state.token;
    if (!token) return;
    try {
      const { user } = await api("/api/auth/session");
      if (state.token !== token) return;
      state.user = user;
      localStorage.setItem("kb_user", JSON.stringify(user));
      updateAuthUI();
    } catch (err) {
      if (err.status === 401 && state.token === token) clearAuth();
    }
  }

  function openAuthModal() {
    $("authError").classList.add("hidden");
    $("authModal").classList.remove("hidden");
    $("authEmail").focus();
  }

  function closeAuthModal() {
    $("authModal").classList.add("hidden");
  }

  function setAuthMode(mode) {
    state.authMode = mode;
    $("modeLogin").classList.toggle("active", mode === "login");
    $("modeSignup").classList.toggle("active", mode === "signup");
    $("nameField").classList.toggle("hidden", mode !== "signup");
    $("authSubmitBtn").textContent = mode === "signup" ? "Create account" : "Log in";
  }

  // Event bindings
  document.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.dataset.tab;
      document.querySelectorAll(".tab").forEach((t) => {
        t.classList.toggle("active", t === btn);
        t.setAttribute("aria-selected", t === btn ? "true" : "false");
      });
      document.querySelectorAll(".panel").forEach((p) => {
        p.classList.toggle("active", p.id === `panel-${target}`);
      });
    });
  });

  $("authBtn").addEventListener("click", () => {
    if (state.user) {
      api("/api/auth/session", { method: "DELETE" }).catch(() => {});
      clearAuth();
      showToast("Signed out");
    } else {
      openAuthModal();
    }
  });
  $("closeModalBtn").addEventListener("click", closeAuthModal);
  $("modeLogin").addEventListener("click", () => setAuthMode("login"));
  $("modeSignup").addEventListener("click", () => setAuthMode("signup"));

  $("authForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    $("authError").classList.add("hidden");
    const email = $("authEmail").value.trim();
    const password = $("authPassword").value;
    const name = $("authName").value.trim();
    try {
      const path = state.authMode === "signup" ? "/api/auth/signup" : "/api/auth/login";
      const payload = state.authMode === "signup" ? { email, password, name } : { email, password };
      const data = await api(path, { method: "POST", body: JSON.stringify(payload) });
      state.token = data.token;
      state.user = data.user;
      localStorage.setItem("kb_token", data.token);
      localStorage.setItem("kb_user", JSON.stringify(data.user));
      updateAuthUI();
      closeAuthModal();
      showToast(`Welcome, ${data.user.name}!`);
    } catch (err) {
      $("authError").textContent = err.message;
      $("authError").classList.remove("hidden");
    }
  });

  document.querySelectorAll(".bucket-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      if (!state.token) { openAuthModal(); return; }
      const sc = state.scorecard;
      const innings = sc ? sc.current_innings : 1;
      const over = sc ? sc.next_predictable_over : 1;
      try {
        await api(`/api/matches/${MATCH_ID}/predictions`, {
          method: "POST",
          body: JSON.stringify({ innings, over, bucket: btn.dataset.bucket }),
        });
        $("predStatus").textContent = `Locked in ${btn.dataset.bucket} for Inn ${innings}, Over ${over}!`;
        loadMyPredictions();
      } catch (err) {
        $("predStatus").textContent = err.message;
        showToast(err.message);
      }
    });
  });

  $("refreshLbBtn").addEventListener("click", loadLeaderboard);

  $("chatForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!state.token) { openAuthModal(); return; }
    const input = $("chatInput");
    const text = input.value.trim();
    if (!text) return;
    try {
      await api(`/api/matches/${MATCH_ID}/chat`, {
        method: "POST",
        body: JSON.stringify({ text }),
      });
      input.value = "";
    } catch (err) {
      showToast(err.message, 4000);
    }
  });

  async function submitAsk(question) {
    const history = $("askHistory");
    const empty = history.querySelector(".empty-state");
    if (empty) empty.remove();
    const card = document.createElement("div");
    card.className = "ask-item";
    card.innerHTML = `<div class="ask-q">Q: ${escapeHtml(question)}</div><div>Thinking…</div>`;
    history.prepend(card);
    try {
      const data = await api(`/api/matches/${MATCH_ID}/ask`, {
        method: "POST",
        body: JSON.stringify({ question }),
      });
      card.innerHTML = `<div class="ask-q">Q: ${escapeHtml(question)}</div><div>${escapeHtml(data.answer)}</div>`;
    } catch (err) {
      card.innerHTML = `<div class="ask-q">Q: ${escapeHtml(question)}</div><div class="error-text">${escapeHtml(err.message)}</div>`;
    }
  }

  $("askForm").addEventListener("submit", (e) => {
    e.preventDefault();
    const q = $("askInput").value.trim();
    if (!q) return;
    $("askInput").value = "";
    submitAsk(q);
  });

  document.querySelectorAll("[data-ask]").forEach((btn) => {
    btn.addEventListener("click", () => submitAsk(btn.dataset.ask));
  });

  document.querySelectorAll("[data-sim]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        const payload = btn.dataset.sim ? { outcome: btn.dataset.sim } : {};
        await api(`/api/matches/${MATCH_ID}/simulate`, {
          method: "POST",
          body: JSON.stringify(payload),
        });
      } catch (err) {
        showToast(err.message);
      }
    });
  });

  // Bonus: Push notifications for wickets
  $("notifyBtn").addEventListener("click", async () => {
    if (!("Notification" in window)) {
      showToast("Browser notifications not supported on this device.");
      return;
    }
    const perm = await Notification.requestPermission();
    state.notificationsOn = perm === "granted";
    $("notifyBtn").setAttribute("aria-pressed", state.notificationsOn ? "true" : "false");
    showToast(state.notificationsOn ? "Wicket alerts enabled!" : "Notifications permission denied.");
  });

  // Bonus: Voice "Ask the match" via Web Speech API
  $("voiceBtn").addEventListener("click", () => {
    const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!SR) {
      showToast("Voice input not supported in this browser.");
      return;
    }
    const rec = new SR();
    rec.lang = "en-IN";
    rec.onresult = (e) => {
      const transcript = e.results[0][0].transcript;
      $("askInput").value = transcript;
      submitAsk(transcript);
    };
    rec.onerror = () => showToast("Voice capture failed — try typing instead.");
    rec.start();
    showToast("Listening… ask about the match");
  });

  window.addEventListener("online", () => $("offlineBanner").classList.add("hidden"));
  window.addEventListener("offline", () => $("offlineBanner").classList.remove("hidden"));

  // Register Service Worker for PWA offline scorecard
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/sw.js").catch(() => {});
  }

  // Bootstrap
  updateAuthUI();
  restoreSession();
  refreshMatch();
  loadChat();
  loadLeaderboard();
  connectWS();
})();
