(function () {
  "use strict";

  const POLL_IDLE_MS = 5000;
  const POLL_BUSY_MS = 3000;
  const HISTORY_INITIAL_COUNT = 8;
  const HISTORY_STEP_COUNT = 12;

  const tg = (window.Telegram && window.Telegram.WebApp) ? window.Telegram.WebApp : null;
  const initData = (tg && typeof tg.initData === "string") ? tg.initData : "";

  const state = {
    view: "home",
    session: null,
    quota: null,
    health: null,
    conversations: [],
    conversationsTotal: 0,
    historyVisibleCount: HISTORY_INITIAL_COUNT,
    models: [],
    currentModel: null,
    workspacePath: "",
    workspaceParent: null,
    workspaceShowHidden: false,
    offline: false,
    expired: false,
    unauthorized: false,
    mutating: false,
    pollTimer: null,
    toastTimer: null,
    hasLoaded: false,
  };

  const el = {
    statusPill: document.getElementById("status-pill"),
    content: document.getElementById("content"),
    bannerExpired: document.getElementById("banner-expired"),
    bannerOffline: document.getElementById("banner-offline"),
    bannerAuth: document.getElementById("banner-auth"),
    toast: document.getElementById("toast"),

    viewHome: document.getElementById("view-home"),
    viewWorkspaces: document.getElementById("view-workspaces"),
    viewModels: document.getElementById("view-models"),

    sessionMode: document.getElementById("session-mode"),
    sessionWorkspace: document.getElementById("session-workspace"),
    sessionModel: document.getElementById("session-model"),
    sessionConv: document.getElementById("session-conv"),
    sessionBusy: document.getElementById("session-busy"),

    quotaMeta: document.getElementById("quota-meta"),
    quotaBody: document.getElementById("quota-body"),
    convosMeta: document.getElementById("convos-meta"),
    convosBody: document.getElementById("convos-body"),
    convosFooter: document.getElementById("convos-footer"),
    btnConvosMore: document.getElementById("btn-convos-more"),

    healthBadge: document.getElementById("health-badge"),
    healthDetail: document.getElementById("health-detail"),
    hUptime: document.getElementById("h-uptime"),
    hRss: document.getElementById("h-rss"),
    hLoad: document.getElementById("h-load"),
    hDisk: document.getElementById("h-disk"),
    hAgy: document.getElementById("h-agy"),
    hSessions: document.getElementById("h-sessions"),

    wsCurrentPath: document.getElementById("ws-current-path"),
    wsDirs: document.getElementById("ws-dirs"),
    wsRecent: document.getElementById("ws-recent"),
    btnWsUp: document.getElementById("btn-ws-up"),
    btnWsHidden: document.getElementById("btn-ws-hidden"),

    modelsCurrent: document.getElementById("models-current"),
    modelsBody: document.getElementById("models-body"),
  };

  function hapticImpact(style) {
    try {
      if (tg && tg.HapticFeedback && tg.HapticFeedback.impactOccurred) {
        tg.HapticFeedback.impactOccurred(style || "light");
      }
    } catch (_) {
      // ignore unsupported clients
    }
  }

  function hapticNotify(type) {
    try {
      if (tg && tg.HapticFeedback && tg.HapticFeedback.notificationOccurred) {
        tg.HapticFeedback.notificationOccurred(type || "success");
      }
    } catch (_) {
      // ignore
    }
  }

  function hapticSelect() {
    try {
      if (tg && tg.HapticFeedback && tg.HapticFeedback.selectionChanged) {
        tg.HapticFeedback.selectionChanged();
      }
    } catch (_) {
      // ignore
    }
  }

  function applyTheme() {
    if (!tg) return;
    if (tg.colorScheme) {
      document.documentElement.setAttribute("data-theme", tg.colorScheme);
    }
  }

  function showToast(message, kind) {
    if (state.toastTimer) {
      clearTimeout(state.toastTimer);
    }
    el.toast.textContent = message;
    el.toast.className = "toast" + (kind === "error" ? " toast-error" : kind === "ok" ? " toast-ok" : "");
    state.toastTimer = setTimeout(function () {
      el.toast.classList.add("hidden");
    }, 3200);
  }

  function clearChildren(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function makeEl(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function controlsLocked() {
    return state.offline || state.expired || state.unauthorized || state.mutating || Boolean(state.session && state.session.busy);
  }

  function syncBannerAndControls() {
    el.bannerExpired.classList.toggle("hidden", !state.expired);
    el.bannerOffline.classList.toggle("hidden", !state.offline || state.expired || state.unauthorized);
    el.bannerAuth.classList.toggle("hidden", !state.unauthorized);

    const dimmed = state.offline || state.expired || state.unauthorized;
    el.content.classList.toggle("dimmed", dimmed && state.hasLoaded);

    const disabled = controlsLocked();
    const buttons = document.querySelectorAll(".mutate-btn");
    for (let i = 0; i < buttons.length; i += 1) {
      buttons[i].disabled = disabled;
    }

    if (state.expired) {
      el.statusPill.textContent = "Expired";
      el.statusPill.className = "pill pill-danger";
    } else if (state.unauthorized) {
      el.statusPill.textContent = "Auth Error";
      el.statusPill.className = "pill pill-danger";
    } else if (state.offline) {
      el.statusPill.textContent = "Offline";
      el.statusPill.className = "pill pill-warn";
    } else if (state.session && state.session.busy) {
      el.statusPill.textContent = "Busy";
      el.statusPill.className = "pill pill-warn";
    } else if (state.hasLoaded) {
      el.statusPill.textContent = "Online";
      el.statusPill.className = "pill pill-ok";
    }
  }

  function stopPolling() {
    if (state.pollTimer) {
      clearTimeout(state.pollTimer);
      state.pollTimer = null;
    }
  }

  function schedulePoll() {
    stopPolling();
    if (document.hidden || state.expired || state.unauthorized) {
      return;
    }
    const interval = (state.session && state.session.busy) ? POLL_BUSY_MS : POLL_IDLE_MS;
    state.pollTimer = setTimeout(function () {
      pollState().finally(schedulePoll);
    }, interval);
  }

  async function apiFetch(path, options) {
    if (!initData) {
      state.unauthorized = true;
      syncBannerAndControls();
      const err = new Error("Missing Telegram initData");
      err.code = "unauthorized";
      throw err;
    }
    const opts = options || {};
    const headers = Object.assign(
      { "Authorization": "tma " + initData },
      opts.headers || {}
    );
    if (opts.body !== undefined && !headers["Content-Type"]) {
      headers["Content-Type"] = "application/json";
    }

    let resp;
    try {
      resp = await fetch(path, {
        method: opts.method || "GET",
        headers: headers,
        body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
        cache: "no-store",
      });
    } catch (netErr) {
      state.offline = true;
      syncBannerAndControls();
      const err = new Error("Network error");
      err.code = "offline";
      throw err;
    }

    let data = null;
    try {
      data = await resp.json();
    } catch (_) {
      data = null;
    }

    if (resp.status === 401) {
      if (data && data.error === "auth_expired") {
        state.expired = true;
        state.unauthorized = false;
      } else {
        state.unauthorized = true;
      }
      stopPolling();
      syncBannerAndControls();
      const err = new Error((data && data.error) || "unauthorized");
      err.status = 401;
      err.data = data;
      throw err;
    }

    state.offline = false;
    syncBannerAndControls();

    if (!resp.ok) {
      const err = new Error((data && (data.detail || data.error)) || ("HTTP " + resp.status));
      err.status = resp.status;
      err.data = data;
      throw err;
    }

    return data;
  }

  function renderSession(session) {
    state.session = session;
    if (!session) return;
    el.sessionMode.textContent = String(session.mode || "print").toUpperCase();
    el.sessionWorkspace.textContent = session.workspace || "—";
    el.sessionModel.textContent = session.model || "(agy default)";
    el.sessionConv.textContent = session.conversation_id
      ? session.conversation_id
      : "None (fresh chat)";
    el.sessionBusy.textContent = session.busy ? "Running task…" : "Idle";
  }

  function formatResetTime(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return "";
    const withinDay = d.getTime() - Date.now() < 24 * 60 * 60 * 1000;
    const opts = withinDay
      ? { hour: "numeric", minute: "2-digit" }
      : { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" };
    return "resets " + d.toLocaleString(undefined, opts);
  }

  function renderQuota(quota) {
    state.quota = quota;
    clearChildren(el.quotaBody);
    if (!quota) {
      el.quotaMeta.textContent = "—";
      el.quotaBody.appendChild(makeEl("p", "empty-text", "No quota data yet."));
      return;
    }

    const parts = [];
    if (quota.refreshing) {
      parts.push("refreshing…");
    } else if (typeof quota.age_seconds === "number") {
      parts.push(Math.round(quota.age_seconds) + "s ago");
    } else {
      parts.push("not fetched");
    }
    if (quota.stale && !quota.refreshing) {
      parts.push("stale");
    }
    el.quotaMeta.textContent = parts.join(" · ");

    const data = quota.data;
    if (!data) {
      const msg = quota.last_error
        ? ("Last error: " + quota.last_error)
        : (quota.refreshing ? "Fetching quota in background…" : "No quota data cached yet.");
      el.quotaBody.appendChild(makeEl("p", "empty-text", msg));
      return;
    }

    if (quota.last_error) {
      el.quotaBody.appendChild(makeEl("p", "meta-text", "Last refresh error: " + quota.last_error));
    }

    const groups = Array.isArray(data.groups) ? data.groups : [];
    if (!groups.length) {
      el.quotaBody.appendChild(makeEl("pre", "quota-raw", data.raw_text || "No usage data returned."));
      return;
    }

    for (let i = 0; i < groups.length; i += 1) {
      const g = groups[i];
      const gWrap = makeEl("div", "quota-group");
      gWrap.appendChild(makeEl("div", "quota-group-title", g.name || "Models"));
      if (g.description) {
        gWrap.appendChild(makeEl("div", "quota-group-desc", g.description));
      }
      const buckets = Array.isArray(g.buckets) ? g.buckets : [];
      for (let j = 0; j < buckets.length; j += 1) {
        const b = buckets[j];
        let frac = Number(b.remaining_fraction);
        if (!Number.isFinite(frac)) frac = 0;
        frac = Math.max(0, Math.min(1, frac));
        const pct = Math.round(frac * 100);

        const bWrap = makeEl("div", "quota-bucket");
        const head = makeEl("div", "quota-bucket-head");
        head.appendChild(makeEl("span", "", b.name || "Limit"));
        const pctWrap = makeEl("span", "quota-pct-wrap");
        const resetText = formatResetTime(b.reset_time);
        if (resetText) {
          pctWrap.appendChild(makeEl("span", "quota-reset", resetText + " · "));
        }
        pctWrap.appendChild(makeEl("span", "mono", pct + "%"));
        head.appendChild(pctWrap);
        bWrap.appendChild(head);

        const prog = document.createElement("progress");
        prog.max = 100;
        prog.value = pct;
        prog.className = "quota-progress" + (pct < 20 ? " low" : pct < 50 ? " warn" : "");
        bWrap.appendChild(prog);

        if (b.description) {
          bWrap.appendChild(makeEl("div", "meta-text", b.description));
        }
        gWrap.appendChild(bWrap);
      }
      el.quotaBody.appendChild(gWrap);
    }
  }

  function renderHealth(health) {
    state.health = health;
    if (!health) return;
    const isHealthy = health.status === "healthy";
    el.healthBadge.textContent = isHealthy ? "HEALTHY" : "DEGRADED";
    el.healthBadge.className = "pill " + (isHealthy ? "pill-ok" : "pill-warn");

    el.hUptime.textContent = health.uptime_formatted || "—";
    el.hRss.textContent = (health.rss_mb !== undefined ? health.rss_mb + " MB" : "—");
    el.hLoad.textContent = (
      typeof health.load1 === "number"
        ? (health.load1.toFixed(2) + " / " + health.load5.toFixed(2))
        : "—"
    );
    el.hDisk.textContent = (
      health.free_gb !== undefined
        ? (health.free_gb + " GB (" + health.used_pct + "% used)")
        : "—"
    );
    el.hAgy.textContent = health.agy_available ? "Available" : "Missing";
    el.hSessions.textContent = health.active_sessions !== undefined ? String(health.active_sessions) : "—";

    const details = [];
    if (health.pid) details.push("PID " + health.pid);
    if (health.python_version) details.push("Python " + health.python_version);
    if (Array.isArray(health.degraded_reasons) && health.degraded_reasons.length) {
      details.push("Reasons: " + health.degraded_reasons.join(", "));
    }
    el.healthDetail.textContent = details.join(" · ") || "—";
  }

  function confirmDelete(title, convId) {
    const promptText = "Delete conversation permanently?\n\n" + title + "\n" + convId.slice(0, 12) + "…\n\nThis cannot be undone.";
    return new Promise(function (resolve) {
      if (tg && typeof tg.showConfirm === "function") {
        try {
          tg.showConfirm(promptText, function (ok) {
            resolve(Boolean(ok));
          });
          return;
        } catch (_) {
          // fallback below
        }
      }
      resolve(window.confirm(promptText));
    });
  }

  function workspaceBaseName(conv) {
    if (conv.workspace_name) return conv.workspace_name;
    const ws = conv.workspace || "";
    if (!ws) return "";
    const trimmed = ws.replace(/\/+$/, "");
    const parts = trimmed.split("/");
    return parts[parts.length - 1] || trimmed;
  }

  function renderConversations(convos, totalCount) {
    state.conversations = Array.isArray(convos) ? convos : [];
    const total = (typeof totalCount === "number" && totalCount >= state.conversations.length)
      ? totalCount
      : state.conversations.length;
    state.conversationsTotal = total;

    clearChildren(el.convosBody);

    if (total === 0) {
      el.convosMeta.textContent = "0";
      el.convosFooter.classList.add("hidden");
      el.convosBody.appendChild(makeEl("p", "empty-text", "No saved conversations."));
      return;
    }

    el.convosMeta.textContent = total > state.conversations.length
      ? (state.conversations.length + " of " + total)
      : (total + " total");

    const visibleCount = Math.min(state.conversations.length, state.historyVisibleCount);
    for (let i = 0; i < visibleCount; i += 1) {
      const c = state.conversations[i];
      const item = makeEl("div", "list-item" + (c.is_active ? " active" : ""));
      const titleLabel = c.title || c.id.slice(0, 8);

      const main = c.is_active
        ? makeEl("div", "list-item-main")
        : makeEl("button", "list-item-main list-item-main-btn mutate-btn");
      if (!c.is_active) {
        main.type = "button";
        main.setAttribute("aria-label", "Reopen conversation " + titleLabel);
        main.addEventListener("click", function () {
          selectConversation(c.id);
        });
      }

      const titleRow = makeEl("div", "list-item-title-row");
      titleRow.appendChild(
        makeEl("div", "list-item-title", (c.is_active ? "● " : "") + titleLabel)
      );
      if (c.is_active) {
        titleRow.appendChild(makeEl("span", "badge badge-accent", "Active"));
      } else {
        titleRow.appendChild(makeEl("span", "history-reopen-hint", "Reopen"));
      }
      main.appendChild(titleRow);

      const subParts = [];
      if (c.modified) subParts.push(c.modified);
      if (c.size) subParts.push(c.size);
      subParts.push(c.id.slice(0, 8));
      main.appendChild(makeEl("div", "list-item-sub mono", subParts.join(" · ")));

      const wsName = workspaceBaseName(c);
      if (wsName || c.model) {
        const chips = makeEl("div", "list-item-chips");
        if (wsName) {
          const wsChip = makeEl("span", "meta-chip", wsName);
          if (c.workspace) wsChip.title = c.workspace;
          chips.appendChild(wsChip);
        }
        if (c.model) {
          chips.appendChild(makeEl("span", "meta-chip mono", c.model));
        }
        main.appendChild(chips);
      }

      const actions = makeEl("div", "list-item-actions");
      const delBtn = makeEl("button", "btn btn-danger btn-sm mutate-btn", "Delete");
      delBtn.type = "button";
      delBtn.addEventListener("click", function () {
        deleteConversation(c);
      });
      actions.appendChild(delBtn);

      item.appendChild(main);
      item.appendChild(actions);
      el.convosBody.appendChild(item);
    }

    if (state.conversations.length > HISTORY_INITIAL_COUNT) {
      const remaining = state.conversations.length - visibleCount;
      el.convosFooter.classList.remove("hidden");
      el.btnConvosMore.textContent = remaining > 0
        ? ("Show more (" + remaining + " more)")
        : "Show fewer";
    } else {
      el.convosFooter.classList.add("hidden");
    }

    syncBannerAndControls();
  }

  function renderWorkspaces(payload) {
    state.workspacePath = payload.current || "";
    state.workspaceParent = payload.parent || null;
    state.workspaceShowHidden = Boolean(payload.show_hidden);

    el.wsCurrentPath.textContent = state.workspacePath || "—";
    el.btnWsUp.disabled = !state.workspaceParent || state.offline || state.expired || state.unauthorized;
    el.btnWsHidden.textContent = state.workspaceShowHidden ? "Hide ." : "Show .";

    clearChildren(el.wsDirs);
    const dirs = Array.isArray(payload.directories) ? payload.directories : [];
    if (!dirs.length) {
      el.wsDirs.appendChild(makeEl("p", "empty-text", "No subdirectories."));
    } else {
      for (let i = 0; i < dirs.length; i += 1) {
        const d = dirs[i];
        const row = makeEl("div", "list-item");
        const main = makeEl("div", "list-item-main");
        main.appendChild(makeEl("div", "list-item-title", (d.is_symlink ? "↗ " : "") + d.name));
        main.appendChild(makeEl("div", "list-item-sub mono", d.path));

        const actions = makeEl("div", "list-item-actions");
        const openBtn = makeEl("button", "btn btn-ghost btn-sm", "Open");
        openBtn.type = "button";
        openBtn.addEventListener("click", function () {
          hapticSelect();
          loadWorkspaces(d.path);
        });
        const setBtn = makeEl("button", "btn btn-secondary btn-sm mutate-btn", "Use");
        setBtn.type = "button";
        setBtn.addEventListener("click", function () {
          setWorkspace(d.path);
        });
        actions.appendChild(openBtn);
        actions.appendChild(setBtn);

        row.appendChild(main);
        row.appendChild(actions);
        el.wsDirs.appendChild(row);
      }
    }

    clearChildren(el.wsRecent);
    const recent = Array.isArray(payload.recent) ? payload.recent : [];
    if (!recent.length) {
      el.wsRecent.appendChild(makeEl("p", "empty-text", "No recent workspaces."));
    } else {
      for (let i = 0; i < recent.length; i += 1) {
        const r = recent[i];
        const isCurrent = Boolean(payload.active_workspace && payload.active_workspace === r.path);
        const row = makeEl("div", "list-item" + (isCurrent ? " active" : ""));
        const main = makeEl("div", "list-item-main");
        main.appendChild(makeEl("div", "list-item-title", r.name || r.path));
        main.appendChild(makeEl("div", "list-item-sub mono", r.path));
        const actions = makeEl("div", "list-item-actions");
        const useBtn = makeEl("button", "btn btn-secondary btn-sm mutate-btn", isCurrent ? "Active" : "Switch");
        useBtn.type = "button";
        useBtn.addEventListener("click", function () {
          setWorkspace(r.path);
        });
        actions.appendChild(useBtn);
        row.appendChild(main);
        row.appendChild(actions);
        el.wsRecent.appendChild(row);
      }
    }

    syncBannerAndControls();
  }

  function renderModels(payload) {
    state.models = Array.isArray(payload.groups) ? payload.groups : [];
    state.currentModel = payload.current_model || null;
    el.modelsCurrent.textContent = state.currentModel || "(agy default)";

    clearChildren(el.modelsBody);
    if (!state.models.length) {
      el.modelsBody.appendChild(makeEl("p", "empty-text", "No models returned. Try Refresh."));
      return;
    }

    for (let i = 0; i < state.models.length; i += 1) {
      const grp = state.models[i];
      const wrap = makeEl("div", "model-group");
      wrap.appendChild(makeEl("div", "model-group-name", grp.name || grp.slug));

      const row = makeEl("div", "variant-row");
      const variants = Array.isArray(grp.variants) ? grp.variants : [];
      for (let j = 0; j < variants.length; j += 1) {
        const v = variants[j];
        const isActive = Boolean(
          state.currentModel &&
          (state.currentModel === v.id || state.currentModel === v.full_name)
        );
        const btn = makeEl(
          "button",
          "btn btn-secondary btn-sm variant-btn mutate-btn" + (isActive ? " active" : ""),
          v.label || v.variant || v.id
        );
        btn.type = "button";
        btn.addEventListener("click", function () {
          selectModel(v.id);
        });
        row.appendChild(btn);
      }
      wrap.appendChild(row);
      el.modelsBody.appendChild(wrap);
    }

    syncBannerAndControls();
  }

  function setView(viewName) {
    state.view = viewName;
    el.viewHome.classList.toggle("hidden", viewName !== "home");
    el.viewWorkspaces.classList.toggle("hidden", viewName !== "workspaces");
    el.viewModels.classList.toggle("hidden", viewName !== "models");

    if (tg && tg.BackButton) {
      if (viewName === "home") {
        tg.BackButton.hide();
      } else {
        tg.BackButton.show();
      }
    }
    window.scrollTo(0, 0);
  }

  async function pollState() {
    try {
      const data = await apiFetch("/api/state");
      state.hasLoaded = true;
      renderSession(data.session);
      renderQuota(data.quota);
      renderHealth(data.health);
      syncBannerAndControls();
    } catch (err) {
      if (err.code !== "offline" && err.status !== 401) {
        showToast("State refresh failed: " + err.message, "error");
      }
    }
  }

  async function loadConversations() {
    try {
      const data = await apiFetch("/api/conversations");
      renderConversations(data.conversations || [], data.total);
      if (data.warning) {
        showToast("Partial conversation list: " + data.warning, "error");
      }
    } catch (err) {
      if (err.code !== "offline" && err.status !== 401) {
        showToast("Failed to load conversations: " + err.message, "error");
      }
    }
  }

  async function loadWorkspaces(path) {
    const qs = new URLSearchParams();
    if (path) qs.set("path", path);
    if (state.workspaceShowHidden) qs.set("hidden", "1");
    const suffix = qs.toString() ? ("?" + qs.toString()) : "";
    try {
      const data = await apiFetch("/api/workspaces" + suffix);
      renderWorkspaces(data);
    } catch (err) {
      if (err.code !== "offline" && err.status !== 401) {
        hapticNotify("error");
        showToast("Cannot open folder: " + err.message, "error");
      }
    }
  }

  async function loadModels(forceRefresh) {
    try {
      const suffix = forceRefresh ? "?refresh=1" : "";
      const data = await apiFetch("/api/models" + suffix);
      renderModels(data);
    } catch (err) {
      if (err.code !== "offline" && err.status !== 401) {
        showToast("Failed to load models: " + err.message, "error");
      }
    }
  }

  async function runMutation(fn) {
    if (controlsLocked()) return;
    state.mutating = true;
    syncBannerAndControls();
    try {
      await fn();
    } finally {
      state.mutating = false;
      syncBannerAndControls();
    }
  }

  async function refreshQuotaNow() {
    hapticImpact("light");
    await runMutation(async function () {
      try {
        const data = await apiFetch("/api/quota/refresh", { method: "POST" });
        renderQuota(data.quota);
        hapticNotify("success");
        showToast("Quota refreshed.", "ok");
      } catch (err) {
        if (err.data && err.data.quota) {
          renderQuota(err.data.quota);
        }
        hapticNotify("error");
        showToast("Quota refresh failed: " + err.message, "error");
      }
    });
  }

  async function selectConversation(convId) {
    hapticImpact("light");
    await runMutation(async function () {
      try {
        const data = await apiFetch("/api/conversations/select", {
          method: "POST",
          body: { conversation_id: convId },
        });
        renderSession(data.session);
        hapticNotify("success");
        if (!convId) {
          showToast(
            data.exited_interactive
              ? "Started fresh chat context (interactive session closed)."
              : "Started fresh chat context.",
            "ok"
          );
        } else if (data.already_active) {
          showToast("Conversation is already active.", "ok");
        } else if (data.exited_interactive) {
          showToast("Active conversation switched (interactive session closed).", "ok");
        } else {
          showToast("Active conversation switched.", "ok");
        }
        await loadConversations();
      } catch (err) {
        hapticNotify("error");
        showToast(err.status === 409 ? "Session is busy." : ("Select failed: " + err.message), "error");
      }
    });
  }

  async function deleteConversation(conv) {
    if (controlsLocked()) return;
    const confirmed = await confirmDelete(conv.title || conv.id.slice(0, 8), conv.id);
    if (!confirmed) return;

    hapticImpact("medium");
    await runMutation(async function () {
      try {
        const intent = await apiFetch("/api/conversations/" + encodeURIComponent(conv.id) + "/delete-intent", {
          method: "POST",
        });
        const result = await apiFetch("/api/conversations/" + encodeURIComponent(conv.id), {
          method: "DELETE",
          body: { nonce: intent.nonce },
        });
        renderSession(result.session);
        hapticNotify("success");
        showToast(result.cleared_active ? "Deleted active conversation." : "Conversation deleted.", "ok");
        await loadConversations();
      } catch (err) {
        hapticNotify("error");
        showToast(err.status === 409 ? "Session is busy." : ("Delete failed: " + err.message), "error");
      }
    });
  }

  async function setWorkspace(path) {
    hapticImpact("light");
    await runMutation(async function () {
      try {
        const data = await apiFetch("/api/workspace", {
          method: "POST",
          body: { path: path },
        });
        renderSession(data.session);
        hapticNotify("success");
        showToast("Workspace updated.", "ok");
        setView("home");
        await loadConversations();
      } catch (err) {
        hapticNotify("error");
        showToast(err.status === 409 ? "Session is busy." : ("Workspace switch failed: " + err.message), "error");
      }
    });
  }

  async function selectModel(modelId) {
    hapticImpact("light");
    await runMutation(async function () {
      try {
        const data = await apiFetch("/api/model", {
          method: "POST",
          body: { model: modelId },
        });
        renderSession(data.session);
        state.currentModel = data.session ? data.session.model : null;
        el.modelsCurrent.textContent = state.currentModel || "(agy default)";
        renderModels({ current_model: state.currentModel, groups: state.models });
        hapticNotify("success");
        showToast(modelId ? ("Model set to " + modelId) : "Model reset to default.", "ok");
      } catch (err) {
        hapticNotify("error");
        showToast(err.status === 409 ? "Session is busy." : ("Model update failed: " + err.message), "error");
      }
    });
  }

  function wireEvents() {
    document.getElementById("btn-refresh-all").addEventListener("click", function () {
      hapticImpact("light");
      pollState();
      loadConversations();
    });
    document.getElementById("btn-open-workspaces").addEventListener("click", function () {
      hapticSelect();
      setView("workspaces");
      loadWorkspaces(state.session ? state.session.workspace : "");
    });
    document.getElementById("btn-open-models").addEventListener("click", function () {
      hapticSelect();
      setView("models");
      loadModels(false);
    });
    document.getElementById("btn-new-chat").addEventListener("click", function () {
      selectConversation(null);
    });
    document.getElementById("btn-refresh-quota").addEventListener("click", refreshQuotaNow);
    document.getElementById("btn-refresh-convos").addEventListener("click", function () {
      hapticImpact("light");
      loadConversations();
    });
    el.btnConvosMore.addEventListener("click", function () {
      hapticSelect();
      if (state.historyVisibleCount >= state.conversations.length) {
        state.historyVisibleCount = HISTORY_INITIAL_COUNT;
      } else {
        state.historyVisibleCount += HISTORY_STEP_COUNT;
      }
      renderConversations(state.conversations, state.conversationsTotal);
    });

    document.getElementById("btn-ws-back-home").addEventListener("click", function () {
      setView("home");
    });
    document.getElementById("btn-ws-up").addEventListener("click", function () {
      if (state.workspaceParent) {
        hapticSelect();
        loadWorkspaces(state.workspaceParent);
      }
    });
    document.getElementById("btn-ws-hidden").addEventListener("click", function () {
      state.workspaceShowHidden = !state.workspaceShowHidden;
      hapticSelect();
      loadWorkspaces(state.workspacePath);
    });
    document.getElementById("btn-ws-select").addEventListener("click", function () {
      if (state.workspacePath) setWorkspace(state.workspacePath);
    });

    document.getElementById("btn-models-back-home").addEventListener("click", function () {
      setView("home");
    });
    document.getElementById("btn-models-refresh").addEventListener("click", function () {
      hapticImpact("light");
      loadModels(true);
    });
    document.getElementById("btn-model-reset").addEventListener("click", function () {
      selectModel(null);
    });

    document.addEventListener("visibilitychange", function () {
      if (document.hidden) {
        stopPolling();
      } else {
        pollState().finally(schedulePoll);
      }
    });

    window.addEventListener("online", function () {
      state.offline = false;
      syncBannerAndControls();
      pollState().finally(schedulePoll);
    });
    window.addEventListener("offline", function () {
      state.offline = true;
      syncBannerAndControls();
    });
  }

  function boot() {
    if (tg) {
      try {
        tg.ready();
        tg.expand();
      } catch (_) {
        // ignore
      }
      applyTheme();
      if (typeof tg.onEvent === "function") {
        tg.onEvent("themeChanged", applyTheme);
      }
      if (tg.BackButton && typeof tg.BackButton.onClick === "function") {
        tg.BackButton.onClick(function () {
          setView("home");
        });
      }
    }

    wireEvents();

    if (!initData) {
      state.unauthorized = true;
      syncBannerAndControls();
      return;
    }

    Promise.all([pollState(), loadConversations()]).finally(schedulePoll);
  }

  boot();
})();
