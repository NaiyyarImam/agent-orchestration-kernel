"use strict";

/*
 * JARVIS command-centre client.
 *
 * Presentation only.  Voice state arrives from the server snapshot
 * (GET /api/voice/state) and its event stream (GET /api/voice/events); voice
 * controls ask the server to drive the one authoritative
 * VoiceSessionController.  Every other panel reads a dashboard API that is
 * backed by real local state; nothing here simulates data, and modules whose
 * source is not connected are labelled as such.
 */
(function (global) {
  const VOICE_STATE_KEYS = {
    IDLE: "idle",
    LISTENING: "listening",
    THINKING: "thinking",
    SPEAKING: "speaking",
    INTERRUPTED: "interrupted",
    ERROR: "error",
  };

  const VOICE_LABELS = {
    idle: "IDLE",
    listening: "LISTENING",
    thinking: "THINKING",
    speaking: "SPEAKING",
    interrupted: "INTERRUPTED",
    error: "ERROR",
  };

  const VOICE_HINTS = {
    idle: "Activate to start listening.",
    listening: "Listening. Activate to stop.",
    thinking: "Processing. Activate to stop.",
    speaking: "Speaking. Activate to interrupt.",
    interrupted: "Interrupted. Listening again.",
    error: "Voice error. Activate to retry.",
  };

  // The ShipNotes orb natively renders idle / listening / thinking / speaking.
  // JARVIS states outside that set are mapped at this boundary; the renderer
  // itself is left untouched.
  const VOICE_ORB_STATES = {
    idle: "idle",
    listening: "listening",
    thinking: "thinking",
    speaking: "speaking",
    interrupted: "listening",
    error: "idle",
  };

  const VOICE_CONTROL_ENDPOINTS = {
    start: "/api/voice/start",
    stop: "/api/voice/stop",
    interrupt: "/api/voice/interrupt",
  };

  const UI_STATUS_LABELS = {
    completed: "",
    needs_clarification: "JARVIS needs a little more detail.",
    authorization_required: "Authorization required.",
    temporarily_unavailable: "JARVIS is temporarily unavailable.",
    failed: "JARVIS could not complete that request.",
  };

  const RECONNECT_BASE_MS = 1000;
  const RECONNECT_MAX_MS = 15000;

  const VIEW_META = {
    home: { title: "Command centre", eyebrow: "JARVIS / Home" },
    conversations: { title: "Conversations", eyebrow: "JARVIS / Memory" },
    briefing: { title: "Daily Briefing", eyebrow: "JARVIS / Intelligence" },
    reports: { title: "Reports Centre", eyebrow: "JARVIS / Intelligence" },
    gmail: { title: "Gmail Intelligence", eyebrow: "JARVIS / External" },
    finance: { title: "Earnings & Finance", eyebrow: "JARVIS / External" },
    research: { title: "Research", eyebrow: "JARVIS / Intelligence" },
    tasks: { title: "Tasks & Automation", eyebrow: "JARVIS / Operations" },
    activity: { title: "Activity", eyebrow: "JARVIS / Operations" },
    vision: { title: "Visual Intelligence", eyebrow: "JARVIS / Computer" },
    integrations: { title: "Integrations", eyebrow: "JARVIS / System" },
    settings: { title: "Settings", eyebrow: "JARVIS / System" },
  };

  const MODULES_LEFT = [
    { id: "conversations", label: "Conversations", icon: "chat" },
    { id: "briefing", label: "Daily Briefing", icon: "briefing" },
    { id: "gmail", label: "Gmail Intelligence", icon: "mail" },
    { id: "research", label: "Research", icon: "research" },
  ];
  const MODULES_RIGHT = [
    { id: "reports", label: "Reports Centre", icon: "report" },
    { id: "finance", label: "Earnings & Finance", icon: "finance" },
    { id: "tasks", label: "Tasks & Automation", icon: "tasks" },
    { id: "screen_context", label: "Visual Intelligence", icon: "vision" },
  ];
  const MODULE_VIEW = {
    conversations: "conversations",
    briefing: "briefing",
    gmail: "gmail",
    research: "research",
    reports: "reports",
    finance: "finance",
    tasks: "tasks",
    screen_context: "vision",
  };

  const SECTION_LABELS = {
    important_updates: "Important updates",
    emails_requiring_attention: "Emails requiring attention",
    completed_work: "Completed work",
    pending_work: "Pending work",
    important_findings: "Important findings",
    upcoming_deadlines: "Upcoming deadlines",
    system_issues: "System issues",
  };

  const REPORT_FILTERS = [
    { id: "", label: "All" },
    { id: "daily_briefing", label: "Daily Briefing" },
    { id: "weekly_briefing", label: "Weekly" },
    { id: "system_health", label: "System Health" },
    { id: "research", label: "Research" },
    { id: "gmail_analysis", label: "Gmail" },
    { id: "earnings", label: "Earnings" },
    { id: "productivity", label: "Productivity" },
  ];

  const state = {
    initialized: false,
    csrfToken: "",
    conversationId: "",
    busy: false,
    maxChars: 4000,
    ready: false,
    // Voice state mirrored from the server contract.
    voiceState: "idle",
    voiceSessionId: "",
    voiceSeq: -1,
    voiceTranscript: "",
    voiceConnection: "connecting",
    voiceAvailable: true,
    voicePending: "",
    voiceErrorVisible: false,
    // Command-centre state.
    view: "home",
    overview: null,
    conversations: [],
    conversationQuery: "",
    reports: [],
    reportCategory: "",
    reportQuery: "",
    briefing: null,
    briefingHistory: [],
    briefingPending: false,
    reportPending: false,
    activity: [],
    integrations: null,
    screen: null,
    screenCapture: null,
    monitoring: false,
    monitorTimer: null,
    settings: { reduceMotion: false, particles: 11000 },
  };

  const elements = readElements();

  let voiceSource = null;
  let reconnectTimer = null;
  let reconnectAttempt = 0;
  let searchTimer = null;
  let activeModal = null;

  // ── DOM helpers ──────────────────────────────────────────────────────

  function byId(id) {
    if (typeof document === "undefined" || !document) {
      return null;
    }
    return document.getElementById(id);
  }

  function readElements() {
    return {
      transcript: byId("transcript"),
      emptyState: byId("empty-state"),
      composer: byId("composer"),
      input: byId("command"),
      send: byId("send"),
      sendLabel: byId("send-label"),
      newConversation: byId("new-conversation"),
      status: byId("status"),
      diagnostics: byId("diagnostics"),
      diagnosticsBody: byId("diagnostics-body"),
      errorBanner: byId("error-banner"),
      errorText: byId("error-text"),
      authorizationBanner: byId("authorization-banner"),
      authorizationDetail: byId("authorization-detail"),
      conversationId: byId("conversation-id"),
      voiceOrb: byId("voice-orb"),
      voiceOrbStatus: byId("voice-orb-status"),
      voiceConnectionDot: byId("voice-connection-dot"),
      voiceConnectionLabel: byId("voice-connection-label"),
      voiceTranscript: byId("voice-transcript"),
      voiceAnnouncer: byId("voice-announcer"),
      voiceStart: byId("voice-start"),
      voiceStop: byId("voice-stop"),
      voiceInterrupt: byId("voice-interrupt"),
      // Command-centre chrome
      app: byId("app"),
      nav: byId("nav"),
      navToggle: byId("nav-toggle"),
      navCollapse: byId("nav-collapse"),
      scrim: byId("scrim"),
      historyDrawer: byId("history-drawer"),
      historyList: byId("history-list"),
      historyClose: byId("history-close"),
      historyNew: byId("history-new"),
      openHistory: byId("open-history"),
      conversationPanel: byId("conversation-panel"),
      conversationClose: byId("conversation-close"),
      conversationNew: byId("conversation-new"),
      conversationContext: byId("conversation-context"),
      conversationSearch: byId("conversation-search"),
      modulesLeft: byId("modules-left"),
      modulesRight: byId("modules-right"),
      briefingGlance: byId("briefing-glance"),
      recentActivity: byId("recent-activity"),
      runtimeLine: byId("runtime-line"),
      activityCount: byId("activity-count"),
      viewTitle: byId("view-title"),
      viewEyebrow: byId("view-eyebrow"),
      threadComposer: byId("thread-composer"),
      threadInput: byId("thread-command"),
      threadSend: byId("thread-send"),
      notifications: byId("notifications"),
      openSettings: byId("open-settings"),
      toastStack: byId("toast-stack"),
    };
  }

  function on(element, type, handler) {
    if (element && typeof element.addEventListener === "function") {
      element.addEventListener(type, handler);
    }
    return element;
  }

  function h(tag, className, text) {
    const node = document.createElement(tag);
    if (className) {
      node.className = className;
    }
    if (text !== undefined && text !== null) {
      node.textContent = String(text);
    }
    return node;
  }

  function append(parent, children) {
    if (!parent) {
      return parent;
    }
    children.forEach(function (child) {
      if (child) {
        parent.appendChild(child);
      }
    });
    return parent;
  }

  function clear(node) {
    if (!node) {
      return;
    }
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
    node.textContent = "";
  }

  function icon(name) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("aria-hidden", "true");
    const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
    use.setAttribute("href", "#i-" + name);
    svg.appendChild(use);
    return svg;
  }

  function setStatus(text) {
    if (elements.status) {
      elements.status.textContent = text || "";
    }
  }

  function showError(message) {
    if (elements.errorText) {
      elements.errorText.textContent = message || "";
    }
    if (elements.errorBanner) {
      elements.errorBanner.hidden = false;
    }
  }

  function clearError() {
    if (elements.errorText) {
      elements.errorText.textContent = "";
    }
    if (elements.errorBanner) {
      elements.errorBanner.hidden = true;
    }
  }

  function showAuthorization(message) {
    if (elements.authorizationDetail) {
      elements.authorizationDetail.textContent =
        message || "This action needs approval before JARVIS can run it.";
    }
    if (elements.authorizationBanner) {
      elements.authorizationBanner.hidden = false;
    }
  }

  function clearAuthorization() {
    if (elements.authorizationBanner) {
      elements.authorizationBanner.hidden = true;
    }
  }

  function toast(message, kind) {
    if (!elements.toastStack) {
      return;
    }
    const node = h("div", "toast" + (kind === "error" ? " toast--error" : ""), message);
    elements.toastStack.appendChild(node);
    setTimeout(function () {
      node.remove();
    }, 5200);
  }

  function loadSettings() {
    try {
      const raw = global.localStorage && global.localStorage.getItem("jarvis.settings");
      if (!raw) {
        return;
      }
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed === "object") {
        if (typeof parsed.reduceMotion === "boolean") {
          state.settings.reduceMotion = parsed.reduceMotion;
        }
        const particles = Number(parsed.particles);
        if (Number.isFinite(particles) && particles >= 200 && particles <= 20000) {
          state.settings.particles = Math.round(particles);
        }
      }
    } catch (error) {
      /* local preferences are optional */
    }
  }

  function saveSettings() {
    try {
      if (global.localStorage) {
        global.localStorage.setItem("jarvis.settings", JSON.stringify(state.settings));
      }
    } catch (error) {
      /* private mode: preferences stay session-only */
    }
  }

  function applySettings() {
    if (elements.app) {
      elements.app.classList.toggle("is-reduced-motion", Boolean(state.settings.reduceMotion));
    }
    if (elements.voiceOrb && elements.voiceOrb.setAttribute) {
      elements.voiceOrb.setAttribute("particles", String(state.settings.particles));
      // The ShipNotes renderer's own `recording` attribute stops its internal
      // animation loop and preserves the last drawn frame — a static orb,
      // which is exactly the reduced-motion request.  No custom renderer.
      if (state.settings.reduceMotion) {
        elements.voiceOrb.setAttribute("recording", "");
      } else if (typeof elements.voiceOrb.removeAttribute === "function") {
        elements.voiceOrb.removeAttribute("recording");
      }
    }
  }

  function formatTime(value) {
    if (!value) {
      return "";
    }
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) {
      return String(value).slice(0, 24);
    }
    const today = new Date();
    const sameDay = date.toDateString() === today.toDateString();
    return sameDay
      ? date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })
      : date.toLocaleString([], { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" });
  }

  async function apiGet(path) {
    try {
      const response = await fetch(path, {
        method: "GET",
        credentials: "same-origin",
        headers: { Accept: "application/json" },
      });
      if (!response || !response.ok) {
        return null;
      }
      const payload = await response.json();
      return payload && payload.ok === false ? null : payload;
    } catch (error) {
      return null;
    }
  }

  async function apiPost(path, body) {
    const response = await fetch(path, {
      method: "POST",
      credentials: "same-origin",
      headers: {
        "Content-Type": "application/json",
        "X-Jarvis-Csrf": state.csrfToken,
      },
      body: JSON.stringify(body || {}),
    });
    let payload = null;
    try {
      payload = await response.json();
    } catch (error) {
      payload = null;
    }
    return { response: response, payload: payload };
  }

  // ── Voice state ──────────────────────────────────────────────────────

  function normalizeVoiceState(raw) {
    if (typeof raw !== "string") {
      return "idle";
    }
    const key = raw.trim().toUpperCase();
    return Object.prototype.hasOwnProperty.call(VOICE_STATE_KEYS, key)
      ? VOICE_STATE_KEYS[key]
      : "idle";
  }

  function renderVoiceState() {
    const key = state.voiceState;
    const label = VOICE_LABELS[key] || VOICE_LABELS.idle;
    const connected = state.voiceConnection === "online";

    if (elements.voiceOrb) {
      const orbState = connected ? VOICE_ORB_STATES[key] || "idle" : "idle";
      elements.voiceOrb.setAttribute("state", orbState);
      elements.voiceOrb.className = "voice-orb voice-orb--" + key;
      elements.voiceOrb.setAttribute(
        "aria-label",
        "JARVIS voice: " + label + ". " + (VOICE_HINTS[key] || "")
      );
    }
    if (elements.voiceOrbStatus) {
      elements.voiceOrbStatus.textContent = label;
    }
    if (elements.voiceConnectionDot) {
      elements.voiceConnectionDot.className = connected
        ? "dot dot--" + key
        : state.voiceConnection === "connecting"
        ? "dot dot--idle"
        : "dot dot--offline";
    }
    if (elements.voiceConnectionLabel) {
      elements.voiceConnectionLabel.textContent = connected
        ? label
        : state.voiceConnection === "connecting"
        ? "CONNECTING"
        : "OFFLINE";
    }
    syncVoiceControls();
  }

  function announceVoiceState(key, sessionChanged) {
    if (!elements.voiceAnnouncer) {
      return;
    }
    const prefix = sessionChanged ? "New voice session. " : "";
    elements.voiceAnnouncer.textContent =
      prefix + "Voice " + (VOICE_LABELS[key] || "IDLE").toLowerCase();
  }

  function setVoiceState(nextState, options) {
    const opts = options || {};
    const changed = nextState !== state.voiceState || Boolean(opts.sessionChanged);
    state.voiceState = nextState;
    renderVoiceState();
    if (changed) {
      announceVoiceState(nextState, Boolean(opts.sessionChanged));
    }
  }

  function setVoiceTranscript(text) {
    const value = typeof text === "string" ? text.trim() : "";
    state.voiceTranscript = value;
    if (!elements.voiceTranscript) {
      return;
    }
    elements.voiceTranscript.textContent = value;
    elements.voiceTranscript.hidden = value === "";
  }

  function applyVoiceUpdate(payload, options) {
    const opts = options || {};
    if (!payload || typeof payload !== "object") {
      return false;
    }
    if (payload.type && payload.type !== "voice_state") {
      return false;
    }
    const seq = typeof payload.seq === "number" && isFinite(payload.seq) ? payload.seq : -1;
    if (!opts.force && seq >= 0 && state.voiceSeq >= 0 && seq <= state.voiceSeq) {
      return false;
    }

    const nextSessionId =
      typeof payload.session_id === "string" ? payload.session_id : state.voiceSessionId;
    const sessionChanged = Boolean(nextSessionId) && nextSessionId !== state.voiceSessionId;
    const nextState = normalizeVoiceState(payload.state);

    if (seq >= 0) {
      state.voiceSeq = seq;
    }
    state.voiceSessionId = nextSessionId;
    if (typeof payload.available === "boolean") {
      state.voiceAvailable = payload.available;
    }
    if (typeof payload.transcript === "string") {
      setVoiceTranscript(payload.transcript);
    }
    setVoiceState(nextState, { sessionChanged: sessionChanged });

    if (nextState === "error") {
      if (typeof payload.error === "string" && payload.error) {
        showError(payload.error);
        state.voiceErrorVisible = true;
      }
    } else if (state.voiceErrorVisible) {
      state.voiceErrorVisible = false;
      clearError();
    }
    return true;
  }

  async function refreshVoiceState(options) {
    const opts = options || {};
    try {
      const response = await fetch("/api/voice/state", {
        method: "GET",
        credentials: "same-origin",
        headers: { Accept: "application/json" },
      });
      if (!response || !response.ok) {
        return false;
      }
      const payload = await response.json();
      if (!payload || payload.ok === false) {
        return false;
      }
      return applyVoiceUpdate(payload, { force: Boolean(opts.force) });
    } catch (error) {
      if (!opts.quiet) {
        showError("Voice state is unavailable right now.");
      }
      return false;
    }
  }

  function syncVoiceControls() {
    const key = state.voiceState;
    const usable = state.ready && state.voiceAvailable;
    const pending = state.voicePending;

    setButton(elements.voiceStart, {
      disabled:
        !usable ||
        pending !== "" ||
        key === "listening" ||
        key === "thinking" ||
        key === "speaking",
      busy: pending === "start",
      label: pending === "start" ? "Starting…" : "Start",
    });
    setButton(elements.voiceStop, {
      disabled:
        !usable || pending !== "" || (key === "idle" && !state.voiceSessionId),
      busy: pending === "stop",
      label: pending === "stop" ? "Stopping…" : "Stop",
    });
    setButton(elements.voiceInterrupt, {
      disabled: !usable || pending !== "" || key !== "speaking",
      busy: pending === "interrupt",
      label: pending === "interrupt" ? "Interrupting…" : "Interrupt",
    });
  }

  function setButton(button, options) {
    if (!button) {
      return;
    }
    button.disabled = Boolean(options.disabled);
    button.textContent = options.label;
    button.setAttribute("aria-busy", options.busy ? "true" : "false");
  }

  // ── Voice event stream ───────────────────────────────────────────────

  function handleVoiceMessage(payload) {
    if (!payload || typeof payload !== "object") {
      return false;
    }
    if (payload.type !== "voice_state") {
      return false;
    }
    return applyVoiceUpdate(payload);
  }

  function connectVoiceStream() {
    if (voiceSource || typeof global.EventSource !== "function") {
      return;
    }
    let source;
    try {
      source = new global.EventSource("/api/voice/events");
    } catch (error) {
      scheduleVoiceReconnect();
      return;
    }
    voiceSource = source;

    source.onopen = function () {
      reconnectAttempt = 0;
      state.voiceConnection = "online";
      renderVoiceState();
      state.voiceSeq = -1;
      refreshVoiceState({ quiet: true });
    };

    source.onerror = function () {
      state.voiceConnection = "offline";
      closeVoiceStream();
      renderVoiceState();
      scheduleVoiceReconnect();
    };

    source.onmessage = function (message) {
      if (!message || typeof message.data !== "string" || message.data === "") {
        return;
      }
      let payload;
      try {
        payload = JSON.parse(message.data);
      } catch (error) {
        return;
      }
      handleVoiceMessage(payload);
    };
  }

  function closeVoiceStream() {
    if (!voiceSource) {
      return;
    }
    try {
      voiceSource.close();
    } catch (error) {
      /* already closed */
    }
    voiceSource = null;
  }

  function scheduleVoiceReconnect() {
    if (reconnectTimer !== null) {
      return;
    }
    const delay = Math.min(
      RECONNECT_BASE_MS * Math.pow(2, reconnectAttempt),
      RECONNECT_MAX_MS
    );
    reconnectAttempt += 1;
    reconnectTimer = setTimeout(function () {
      reconnectTimer = null;
      connectVoiceStream();
    }, delay);
  }

  function stopVoiceStream() {
    if (reconnectTimer !== null) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
    closeVoiceStream();
  }

  // ── Voice controls ───────────────────────────────────────────────────

  async function sendVoiceControl(action) {
    const endpoint = VOICE_CONTROL_ENDPOINTS[action];
    if (!endpoint || state.voicePending || !state.ready) {
      return;
    }
    if (!state.voiceAvailable) {
      showError(
        "Voice is not running in this process. Start it with: python live_voice.py --dashboard"
      );
      return;
    }
    state.voicePending = action;
    syncVoiceControls();
    clearError();
    clearAuthorization();
    setStatus(
      action === "start"
        ? "Starting voice…"
        : action === "stop"
        ? "Stopping voice…"
        : "Interrupting…"
    );

    try {
      const response = await fetch(endpoint, {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "Content-Type": "application/json",
          "X-Jarvis-Csrf": state.csrfToken,
        },
        body: "{}",
      });
      let payload = null;
      try {
        payload = await response.json();
      } catch (error) {
        payload = null;
      }
      if (!response.ok || !payload || payload.ok === false) {
        const reason =
          payload && payload.error
            ? payload.error
            : "Voice control failed (" + response.status + ").";
        showError(reason);
        setStatus("");
        if (payload && payload.code === "bad_csrf") {
          await loadState();
        }
        await refreshVoiceState({ quiet: true });
        return;
      }
      applyVoiceUpdate(
        {
          type: "voice_state",
          state: payload.state || state.voiceState,
          session_id:
            typeof payload.session_id === "string"
              ? payload.session_id
              : state.voiceSessionId,
          seq: typeof payload.seq === "number" ? payload.seq : -1,
        },
        { force: true }
      );
      // A live session is not a failed Start: say so plainly.
      if (payload.already_active) {
        setStatus("Voice session is already active.");
      } else {
        setStatus(payload.message || "");
      }
      await refreshVoiceState({ quiet: true });
      loadOverview();
    } catch (error) {
      showError("Network error: voice control did not reach JARVIS.");
      setStatus("");
    } finally {
      state.voicePending = "";
      syncVoiceControls();
    }
  }

  function toggleVoiceFromOrb() {
    if (state.voicePending) {
      return;
    }
    const key = state.voiceState;
    if (key === "speaking") {
      sendVoiceControl("interrupt");
      return;
    }
    if (key === "listening" || key === "thinking") {
      sendVoiceControl("stop");
      return;
    }
    sendVoiceControl("start");
  }

  // ── Conversation ─────────────────────────────────────────────────────

  function applyState(payload) {
    if (!payload) {
      return;
    }
    if (typeof payload.csrf_token === "string") {
      state.csrfToken = payload.csrf_token;
    }
    if (payload.conversation_id) {
      setConversation(payload.conversation_id);
    }
    if (Array.isArray(payload.messages)) {
      renderMessages(payload.messages);
    }
    if (payload.limits && Number.isFinite(payload.limits.max_message_chars)) {
      state.maxChars = payload.limits.max_message_chars;
      if (elements.input) {
        elements.input.maxLength = state.maxChars;
      }
      if (elements.threadInput) {
        elements.threadInput.maxLength = state.maxChars;
      }
    }
  }

  async function loadState() {
    setStatus("Connecting…");
    try {
      const responses = await Promise.all([
        fetch("/api/state", {
          method: "GET",
          credentials: "same-origin",
          headers: { Accept: "application/json" },
        }),
        fetch("/api/voice/state", {
          method: "GET",
          credentials: "same-origin",
          headers: { Accept: "application/json" },
        }).catch(function () {
          return null;
        }),
      ]);
      const stateResponse = responses[0];
      const voiceResponse = responses[1];
      const payload = await stateResponse.json();
      if (!stateResponse.ok || !payload || typeof payload !== "object") {
        throw new Error("state_unavailable");
      }

      applyState(payload);
      state.ready = true;
      clearError();
      setBusy(false);

      if (voiceResponse && voiceResponse.ok) {
        try {
          const voicePayload = await voiceResponse.json();
          if (voicePayload && voicePayload.ok !== false) {
            applyVoiceUpdate(voicePayload, { force: true });
          }
        } catch (error) {
          /* the voice snapshot is optional; the stream still updates state */
        }
      }

      connectVoiceStream();
    } catch (error) {
      state.ready = false;
      state.voiceConnection = "offline";
      if (elements.send) {
        elements.send.disabled = true;
      }
      renderVoiceState();
      setStatus("");
      showError(
        "Can't reach JARVIS. Check that the dashboard server is running, then reload."
      );
    }
  }

  function setBusy(busy) {
    state.busy = busy;
    if (elements.send) {
      elements.send.disabled = busy || !state.ready;
    }
    if (elements.input) {
      elements.input.disabled = busy;
    }
    if (elements.newConversation) {
      elements.newConversation.disabled = busy;
    }
    if (elements.sendLabel) {
      elements.sendLabel.textContent = busy ? "Working…" : "Send";
    }
    if (busy) {
      setStatus("Processing…");
    }
    syncVoiceControls();
  }

  function setConversation(id) {
    state.conversationId = id || "";
    if (elements.conversationId) {
      elements.conversationId.textContent = id ? "Conversation " + id : "";
    }
    if (elements.conversationContext) {
      elements.conversationContext.textContent = id ? "Conversation " + id : "No conversation selected";
    }
  }

  function addMessage(role, text, options) {
    const opts = options || {};
    if (!elements.transcript) {
      return null;
    }
    const wrapper = h(
      "article",
      "message message--" + role + (opts.pending ? " message--pending" : "")
    );

    const meta = h("div", "message__meta");
    meta.appendChild(h("span", "", role === "user" ? "You" : "JARVIS"));
    if (opts.source) {
      meta.appendChild(h("span", "", opts.source));
    }
    if (opts.createdAt) {
      meta.appendChild(h("span", "", formatTime(opts.createdAt)));
    }

    const bubble = h("div", "message__bubble", text);

    wrapper.appendChild(meta);
    wrapper.appendChild(bubble);
    elements.transcript.appendChild(wrapper);
    updateEmptyState();
    scrollToBottom();
    return wrapper;
  }

  function renderMessages(messages) {
    if (!elements.transcript) {
      return;
    }
    Array.prototype.slice.call(elements.transcript.querySelectorAll(".message")).forEach(function (node) {
      node.remove();
    });
    (messages || []).forEach(function (message) {
      addMessage(message.role, message.text, {
        source: message.source,
        createdAt: message.created_at,
      });
    });
    updateEmptyState();
    scrollToBottom();
  }

  function updateEmptyState() {
    if (!elements.transcript || !elements.emptyState) {
      return;
    }
    const hasMessages = elements.transcript.querySelector(".message") !== null;
    elements.emptyState.hidden = hasMessages;
  }

  function scrollToBottom() {
    if (elements.transcript) {
      elements.transcript.scrollTop = elements.transcript.scrollHeight;
    }
  }

  function statusLabel(payload) {
    const key = payload && payload.ui_status;
    if (key && Object.prototype.hasOwnProperty.call(UI_STATUS_LABELS, key)) {
      return UI_STATUS_LABELS[key];
    }
    return payload && payload.success === false
      ? "JARVIS could not complete that request."
      : "";
  }

  function renderDiagnostics(payload) {
    if (!elements.diagnostics || !elements.diagnosticsBody) {
      return;
    }
    const info = payload && payload.diagnostics;
    if (!info) {
      elements.diagnostics.hidden = true;
      return;
    }
    elements.diagnosticsBody.textContent = JSON.stringify(info, null, 2);
    elements.diagnostics.hidden = false;
  }

  async function sendCommand(text) {
    if (state.busy || !state.ready) {
      return;
    }
    const message = String(text || "").trim();
    if (!message) {
      setStatus("Type a command first.");
      return;
    }
    if (message.length > state.maxChars) {
      showError("That message is longer than " + state.maxChars + " characters.");
      return;
    }

    clearError();
    clearAuthorization();
    setBusy(true);
    setStatus("JARVIS is working…");
    addMessage("user", message, { source: "text" });
    const pending = addMessage("assistant", "Thinking…", { pending: true });

    try {
      const response = await fetch("/api/command", {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "Content-Type": "application/json",
          "X-Jarvis-Csrf": state.csrfToken,
        },
        body: JSON.stringify({ message: message }),
      });
      const payload = await response.json();

      if (!response.ok || !payload) {
        if (pending) {
          pending.remove();
        }
        const reason =
          payload && payload.error
            ? payload.error
            : "JARVIS could not process that request.";
        showError(reason);
        if (payload && payload.code === "bad_csrf") {
          await loadState();
        }
        return;
      }

      if (pending) {
        pending.remove();
      }
      addMessage("assistant", payload.answer, {
        source: payload.response_source,
        createdAt: new Date().toISOString(),
      });
      setConversation(payload.conversation_id);
      if (payload.authorization_required) {
        showAuthorization(payload.answer);
      }
      setStatus(payload.success === false ? statusLabel(payload) : "");
      renderDiagnostics(payload);
      if (elements.input) {
        elements.input.value = "";
      }
      if (elements.threadInput) {
        elements.threadInput.value = "";
      }
      resizeInput();
      openConversationPanel();
      loadConversations(state.conversationQuery);
      loadOverview();
    } catch (error) {
      if (pending) {
        pending.remove();
      }
      showError("Network error: JARVIS did not answer. Check the connection and try again.");
    } finally {
      setBusy(false);
      if (elements.input && typeof elements.input.focus === "function") {
        elements.input.focus();
      }
    }
  }

  async function newConversation() {
    if (state.busy || !state.ready) {
      return;
    }
    clearError();
    clearAuthorization();
    setBusy(true);
    setStatus("Starting a new conversation…");
    try {
      const result = await apiPost("/api/conversation/new", {});
      if (!result.response || !result.response.ok || !result.payload) {
        showError(
          result.payload && result.payload.error
            ? result.payload.error
            : "Could not start a new conversation."
        );
        return;
      }
      applyState(result.payload);
      setStatus("New conversation started.");
      loadConversations();
      loadOverview();
      openConversationPanel();
    } catch (error) {
      showError("Network error: could not start a new conversation.");
    } finally {
      setBusy(false);
      if (elements.input && typeof elements.input.focus === "function") {
        elements.input.focus();
      }
    }
  }

  function resizeInput() {
    if (!elements.input) {
      return;
    }
    const lines = String(elements.input.value || "").split("\n").length;
    elements.input.rows = Math.min(6, Math.max(1, lines));
  }

  // ── Navigation and drawers ───────────────────────────────────────────

  function navigate(view, options) {
    const opts = options || {};
    if (!VIEW_META[view]) {
      view = "home";
    }
    state.view = view;
    const panels = document.querySelectorAll("[data-view-panel]");
    Array.prototype.slice.call(panels).forEach(function (panel) {
      panel.classList.toggle("is-active", panel.getAttribute("data-view-panel") === view);
    });
    const links = document.querySelectorAll("[data-view]");
    Array.prototype.slice.call(links).forEach(function (link) {
      if (link.getAttribute("data-view") === view) {
        link.setAttribute("aria-current", "page");
      } else if (link.classList && link.classList.contains("nav__link")) {
        link.removeAttribute("aria-current");
      }
    });
    if (elements.viewTitle) {
      elements.viewTitle.textContent = VIEW_META[view].title;
    }
    if (elements.viewEyebrow) {
      elements.viewEyebrow.textContent = VIEW_META[view].eyebrow;
    }
    if (!opts.silentHash && global.location && global.location.hash !== "#/" + view) {
      try {
        global.location.hash = "#/" + view;
      } catch (error) {
        /* history is optional */
      }
    }
    if (opts.closeDrawers !== false) {
      closeMobileNav();
    }
    loadView(view);
  }

  function loadView(view) {
    if (view === "home") {
      loadOverview();
    } else if (view === "conversations") {
      renderConversationsView();
      loadConversations(state.conversationQuery);
    } else if (view === "briefing") {
      loadBriefingView();
    } else if (view === "reports") {
      loadReportsView();
    } else if (view === "gmail") {
      renderGmailView();
    } else if (view === "finance") {
      renderFinanceView();
    } else if (view === "research") {
      loadResearchView();
    } else if (view === "tasks") {
      loadTasksView();
    } else if (view === "activity") {
      loadActivityView();
    } else if (view === "vision") {
      loadVisionView();
    } else if (view === "integrations") {
      loadIntegrationsView();
    } else if (view === "settings") {
      renderSettingsView();
    }
  }

  function panelFor(view) {
    if (!document || typeof document.querySelector !== "function") {
      return null;
    }
    return document.querySelector('[data-view-panel="' + view + '"]');
  }

  function viewHead(title, description, actions) {
    const head = h("div", "view__head");
    const text = h("div");
    text.appendChild(h("h2", "", title));
    text.appendChild(h("p", "", description));
    head.appendChild(text);
    if (actions && actions.length) {
      const holder = h("div", "view__actions");
      actions.forEach(function (action) {
        holder.appendChild(action);
      });
      head.appendChild(holder);
    }
    return head;
  }

  function actionButton(label, handler, variant) {
    const button = h(
      "button",
      "button button--small" + (variant ? " button--" + variant : ""),
      label
    );
    button.type = "button";
    button.addEventListener("click", handler);
    return button;
  }

  function openScrim() {
    if (elements.scrim) {
      elements.scrim.hidden = false;
      elements.scrim.classList.add("is-visible");
    }
  }

  function closeScrimIfIdle() {
    const historyOpen = elements.historyDrawer && elements.historyDrawer.classList.contains("is-open");
    const panelOpen =
      elements.conversationPanel && elements.conversationPanel.classList.contains("is-open");
    const navOpen = elements.nav && elements.nav.classList.contains("is-open");
    if (!historyOpen && !panelOpen && !navOpen && elements.scrim) {
      elements.scrim.classList.remove("is-visible");
      elements.scrim.hidden = true;
    }
  }

  function openHistory() {
    if (!elements.historyDrawer) {
      return;
    }
    elements.historyDrawer.classList.add("is-open");
    elements.historyDrawer.setAttribute("aria-hidden", "false");
    openScrim();
    loadConversations(state.conversationQuery);
  }

  function closeHistory() {
    if (!elements.historyDrawer) {
      return;
    }
    elements.historyDrawer.classList.remove("is-open");
    elements.historyDrawer.setAttribute("aria-hidden", "true");
    closeScrimIfIdle();
  }

  function openConversationPanel() {
    if (!elements.conversationPanel) {
      return;
    }
    elements.conversationPanel.classList.add("is-open");
    elements.conversationPanel.setAttribute("aria-hidden", "false");
    openScrim();
  }

  function closeConversationPanel() {
    if (!elements.conversationPanel) {
      return;
    }
    elements.conversationPanel.classList.remove("is-open");
    elements.conversationPanel.setAttribute("aria-hidden", "true");
    closeScrimIfIdle();
    if (state.view === "conversations") {
      loadConversations(state.conversationQuery);
    }
  }

  function closeAllOverlays() {
    closeHistory();
    closeConversationPanel();
    closeMobileNav();
    closeModal();
  }

  function closeMobileNav() {
    if (elements.nav) {
      elements.nav.classList.remove("is-open");
    }
    closeScrimIfIdle();
  }

  function openModal(title, bodyNodes) {
    closeModal();
    const modal = h("div", "modal");
    modal.setAttribute("role", "dialog");
    modal.setAttribute("aria-modal", "true");
    const box = h("div", "modal__box");
    const head = h("div", "modal__head");
    head.appendChild(h("h2", "", title));
    const close = h("button", "icon-button", "");
    close.type = "button";
    close.setAttribute("aria-label", "Close");
    close.appendChild(icon("close"));
    close.addEventListener("click", closeModal);
    head.appendChild(close);
    const body = h("div", "modal__body");
    bodyNodes.forEach(function (node) {
      body.appendChild(node);
    });
    box.appendChild(head);
    box.appendChild(body);
    modal.appendChild(box);
    modal.addEventListener("click", function (event) {
      if (event.target === modal) {
        closeModal();
      }
    });
    (elements.app || document.body).appendChild(modal);
    activeModal = modal;
    close.focus();
  }

  function closeModal() {
    if (activeModal) {
      activeModal.remove();
      activeModal = null;
    }
  }

  // ── Overview, modules and activity ───────────────────────────────────

  async function loadOverview() {
    const payload = await apiGet("/api/overview");
    if (!payload) {
      return;
    }
    state.overview = payload;
    renderModules();
    renderNavDots();
    renderBriefingGlance();
    renderRecentActivity();
    if (typeof payload.counts === "object" && payload.counts) {
      if (elements.runtimeLine) {
        elements.runtimeLine.textContent =
          (payload.voice && payload.voice.available ? "Voice attached" : "Voice not attached") +
          " · " +
          (payload.counts.reports || 0) +
          " reports";
      }
    }
  }

  function capabilityMap() {
    const map = {};
    const list = state.overview && Array.isArray(state.overview.capabilities)
      ? state.overview.capabilities
      : [];
    list.forEach(function (capability) {
      if (capability && capability.id) {
        map[capability.id] = capability;
      }
    });
    return map;
  }

  function renderModuleButton(config, capability) {
    const status = capability ? capability.status : "unavailable";
    const button = h(
      "button",
      "module" + (status === "connected" ? " is-connected" : ""),
      ""
    );
    button.type = "button";
    button.setAttribute("data-capability", config.id);
    button.setAttribute("data-status", status);
    button.setAttribute("title", capability ? capability.detail || "" : "");
    const iconWrap = h("span", "module__icon");
    iconWrap.appendChild(icon(config.icon));
    const text = h("span", "module__text");
    text.appendChild(h("span", "module__label", config.label));
    text.appendChild(
      h(
        "span",
        "module__state is-" + status,
        status.replace(/_/g, " ")
      )
    );
    button.appendChild(iconWrap);
    button.appendChild(text);
    button.addEventListener("click", function () {
      navigate(MODULE_VIEW[config.id] || "home");
    });
    return button;
  }

  function renderModules() {
    const caps = capabilityMap();
    if (elements.modulesLeft) {
      clear(elements.modulesLeft);
      MODULES_LEFT.forEach(function (config) {
        elements.modulesLeft.appendChild(renderModuleButton(config, caps[config.id]));
      });
    }
    if (elements.modulesRight) {
      clear(elements.modulesRight);
      MODULES_RIGHT.forEach(function (config) {
        elements.modulesRight.appendChild(renderModuleButton(config, caps[config.id]));
      });
    }
    renderNetworkLiveness(caps);
  }

  function renderNetworkLiveness(caps) {
    const groups = [
      { ids: ["net-left-1", "net-left-2", "net-left-3", "net-left-4"], caps: MODULES_LEFT },
      { ids: ["net-right-1", "net-right-2", "net-right-3", "net-right-4"], caps: MODULES_RIGHT },
    ];
    groups.forEach(function (group) {
      group.ids.forEach(function (pathId, index) {
        const config = group.caps[index];
        const path = byId(pathId);
        if (!path) {
          return;
        }
        const live = Boolean(caps[config.id] && caps[config.id].status === "connected");
        path.classList.toggle("is-live", live);
      });
    });
    const svg = byId("orb-network");
    if (svg) {
      const sparks = svg.querySelectorAll(".spark");
      Array.prototype.slice.call(sparks).forEach(function (spark, index) {
        const config = index < 2
          ? MODULES_LEFT[index === 0 ? 0 : 2]
          : MODULES_RIGHT[index === 2 ? 1 : 3];
        spark.classList.toggle(
          "is-live",
          Boolean(config && caps[config.id] && caps[config.id].status === "connected")
        );
      });
    }
  }

  function renderNavDots() {
    const caps = capabilityMap();
    const dots = document.querySelectorAll(".nav__dot[data-cap]");
    Array.prototype.slice.call(dots).forEach(function (dot) {
      const capability = caps[dot.getAttribute("data-cap")];
      const status = capability ? capability.status : "unavailable";
      dot.className = "nav__dot nav__dot--" + status;
    });
  }

  function renderBriefingGlance() {
    if (!elements.briefingGlance) {
      return;
    }
    clear(elements.briefingGlance);
    elements.briefingGlance.appendChild(h("p", "section-label", "Latest briefing"));
    const latest = state.overview && state.overview.latest_briefing;
    if (!latest) {
      elements.briefingGlance.appendChild(
        h(
          "p",
          "briefing-glance__text",
          "No briefing generated yet. JARVIS will only summarise activity it actually recorded."
        )
      );
    } else {
      elements.briefingGlance.appendChild(h("p", "briefing-glance__title", latest.title));
      elements.briefingGlance.appendChild(
        h("p", "briefing-glance__meta", latest.created_at ? formatTime(latest.created_at) : "")
      );
      elements.briefingGlance.appendChild(
        h("p", "briefing-glance__text", latest.summary || "")
      );
    }
    elements.briefingGlance.appendChild(
      actionButton("Open Daily Briefing", function () {
        navigate("briefing");
      }, "ghost")
    );
  }

  function renderRecentActivity() {
    if (!elements.recentActivity) {
      return;
    }
    clear(elements.recentActivity);
    const items = (state.overview && state.overview.recent_activity) || [];
    if (!items.length) {
      elements.recentActivity.appendChild(h("li", "", "No recorded activity yet."));
      return;
    }
    items.slice(0, 6).forEach(function (item) {
      const li = h("li");
      li.appendChild(h("time", "", formatTime(item.timestamp)));
      li.appendChild(h("span", "", item.summary || item.kind));
      elements.recentActivity.appendChild(li);
    });
    if (elements.activityCount) {
      const counts = state.overview && state.overview.counts;
      const total = counts && Number.isFinite(counts.activity) ? counts.activity : items.length;
      elements.activityCount.textContent = String(total);
      elements.activityCount.hidden = total === 0;
    }
  }

  // ── Conversations ────────────────────────────────────────────────────

  async function loadConversations(query) {
    const encoded = query ? "?q=" + encodeURIComponent(query) : "";
    const payload = await apiGet("/api/conversations" + encoded);
    if (!payload || !Array.isArray(payload.conversations)) {
      return;
    }
    state.conversations = payload.conversations;
    renderHistoryList();
    if (state.view === "conversations") {
      renderConversationsView();
    }
  }

  function renderHistoryList() {
    if (!elements.historyList) {
      return;
    }
    clear(elements.historyList);
    if (!state.conversations.length) {
      elements.historyList.appendChild(
        h("p", "briefing-empty", state.conversationQuery ? "No matching conversations." : "No conversations yet.")
      );
      return;
    }
    state.conversations.forEach(function (conversation) {
      const button = h(
        "button",
        "history-item" +
          (conversation.conversation_id === state.conversationId ? " is-active" : "")
      );
      button.type = "button";
      button.appendChild(h("span", "history-item__title", conversation.title || "New conversation"));
      button.appendChild(
        h(
          "span",
          "history-item__meta",
          (conversation.message_count || 0) +
            " messages · " +
            formatTime(conversation.updated_at)
        )
      );
      button.addEventListener("click", function () {
        selectConversation(conversation.conversation_id);
      });
      elements.historyList.appendChild(button);
    });
  }

  async function selectConversation(conversationId) {
    if (!conversationId) {
      return;
    }
    setStatus("Opening conversation…");
    try {
      const result = await apiPost("/api/conversations/select", {
        conversation_id: conversationId,
      });
      if (!result.response || !result.response.ok || !result.payload) {
        toast(
          (result.payload && result.payload.error) || "Could not open that conversation.",
          "error"
        );
        return;
      }
      applyState(result.payload);
      openConversationPanel();
      closeHistory();
      setStatus("");
      try {
        if (global.localStorage) {
          global.localStorage.setItem("jarvis.conversation", conversationId);
        }
      } catch (error) {
        /* preference is optional */
      }
      renderHistoryList();
    } catch (error) {
      toast("Network error: conversation did not open.", "error");
    }
  }

  function renderConversationsView() {
    const panel = panelFor("conversations");
    if (!panel) {
      return;
    }
    clear(panel);
    panel.appendChild(
      viewHead(
        "Conversations",
        "Every typed and spoken turn in one shared history. Selecting a conversation opens the transcript panel; the orb stays available.",
        [actionButton("Open history", openHistory, "ghost"), actionButton("New conversation", newConversation, "primary")]
      )
    );
    const listPanel = h("div", "panel");
    if (!state.conversations.length) {
      const empty = h("div", "empty");
      empty.appendChild(h("strong", "", "No conversations yet"));
      empty.appendChild(h("span", "", "Ask JARVIS something to begin one."));
      listPanel.appendChild(empty);
    } else {
      const list = h("ul", "list");
      state.conversations.forEach(function (conversation) {
        const item = h("li", "list__item");
        const main = h("div", "list__main");
        main.appendChild(h("p", "list__title", conversation.title || "New conversation"));
        main.appendChild(
          h(
            "p",
            "list__meta",
            (conversation.message_count || 0) +
              " messages · updated " +
              formatTime(conversation.updated_at) +
              (conversation.active ? " · active" : "")
          )
        );
        const actions = h("div", "list__actions");
        actions.appendChild(
          actionButton("Open", function () {
            selectConversation(conversation.conversation_id);
          }, "ghost")
        );
        item.appendChild(main);
        item.appendChild(actions);
        list.appendChild(item);
      });
      listPanel.appendChild(list);
    }
    panel.appendChild(listPanel);
  }

  // ── Briefing ─────────────────────────────────────────────────────────

  async function loadBriefingView() {
    const panel = panelFor("briefing");
    if (!panel) {
      return;
    }
    clear(panel);
    panel.appendChild(
      viewHead(
        "Daily Briefing",
        "Consolidated only from sources JARVIS can actually read. Each item carries its timestamp and source; unavailable sources are named, never filled in.",
        [
          actionButton("Generate daily", function () {
            generateBriefing("daily");
          }, "primary"),
          actionButton("Generate weekly", function () {
            generateBriefing("weekly");
          }, "ghost"),
        ]
      )
    );
    const loading = h("div", "panel");
    loading.appendChild(h("p", "briefing-empty", "Loading briefing state…"));
    panel.appendChild(loading);
    const payload = await apiGet("/api/briefing");
    if (!payload) {
      clear(loading);
      loading.appendChild(h("p", "briefing-empty", "Briefing service is unavailable."));
      return;
    }
    state.briefing = payload.latest || null;
    state.briefingHistory = payload.history || [];
    clear(panel);
    panel.appendChild(
      viewHead(
        "Daily Briefing",
        "Consolidated only from sources JARVIS can actually read. Each item carries its timestamp and source; unavailable sources are named, never filled in.",
        [
          actionButton("Generate daily", function () {
            generateBriefing("daily");
          }, "primary"),
          actionButton("Generate weekly", function () {
            generateBriefing("weekly");
          }, "ghost"),
        ]
      )
    );
    panel.appendChild(renderBriefingPanel(state.briefing));
    if (state.briefingHistory.length) {
      const history = h("div", "panel");
      history.appendChild(h("p", "section-label", "Previous briefings"));
      const list = h("ul", "list");
      state.briefingHistory.forEach(function (report) {
        const item = h("li", "list__item");
        const main = h("div", "list__main");
        main.appendChild(h("p", "list__title", report.title));
        main.appendChild(
          h("p", "list__meta", (report.category_label || report.category) + " · " + formatTime(report.created_at))
        );
        const actions = h("div", "list__actions");
        actions.appendChild(
          actionButton("Open", function () {
            openReport(report.id);
          }, "ghost")
        );
        item.appendChild(main);
        item.appendChild(actions);
        list.appendChild(item);
      });
      history.appendChild(list);
      panel.appendChild(history);
    }
  }

  function renderBriefingPanel(report) {
    const panel = h("div", "panel");
    if (!report) {
      const empty = h("div", "empty");
      empty.appendChild(h("strong", "", "No briefing yet"));
      empty.appendChild(
        h("span", "", "Generate one to consolidate the activity and reports JARVIS has actually recorded.")
      );
      panel.appendChild(empty);
      return panel;
    }
    panel.appendChild(h("h3", "briefing-glance__title", report.title));
    panel.appendChild(
      h(
        "p",
        "briefing-glance__meta",
        (report.period_start ? "Period " + formatTime(report.period_start) + " → " : "") +
          formatTime(report.created_at)
      )
    );
    panel.appendChild(h("p", "briefing-glance__text", report.summary || ""));
    const details = report.details || {};
    const sections = details.sections || {};
    Object.keys(SECTION_LABELS).forEach(function (key) {
      panel.appendChild(renderBriefingSection(key, sections[key] || []));
    });
    const coverage = details.coverage || report.sources || [];
    if (coverage.length) {
      panel.appendChild(h("p", "section-label", "Source coverage"));
      const grid = h("div", "source-grid");
      coverage.forEach(function (source) {
        const row = h("div", "source-row");
        row.appendChild(
          h(
            "span",
            "badge badge--" + (source.status || "unavailable"),
            String(source.status || "").replace(/_/g, " ")
          )
        );
        row.appendChild(h("span", "source-row__label", source.label || source.id || ""));
        row.setAttribute("title", source.detail || "");
        grid.appendChild(row);
      });
      panel.appendChild(grid);
    }
    const interpretations = details.interpretations || [];
    if (interpretations.length) {
      panel.appendChild(h("p", "section-label", "Interpretation"));
      interpretations.forEach(function (item) {
        const row = h("div", "briefing-item");
        row.appendChild(h("span", "badge badge--interpretation", "interpretation"));
        row.appendChild(h("div", "briefing-item__text", item.text || ""));
        panel.appendChild(row);
      });
    }
    return panel;
  }

  function renderBriefingSection(key, items) {
    const wrapper = h("div", "briefing-section");
    const head = h("div", "section-head");
    head.appendChild(h("h3", "", SECTION_LABELS[key] || key));
    head.appendChild(h("span", "", items.length + " item" + (items.length === 1 ? "" : "s")));
    wrapper.appendChild(head);
    if (!items.length) {
      wrapper.appendChild(h("p", "briefing-empty", "No recorded items in this period."));
      return wrapper;
    }
    items.forEach(function (item) {
      const row = h("div", "briefing-item");
      row.appendChild(
        h("span", "badge badge--" + (item.kind === "interpretation" ? "interpretation" : "fact"), item.kind || "fact")
      );
      const main = h("div", "briefing-item__text");
      main.appendChild(h("span", "", item.text || ""));
      main.appendChild(
        h(
          "span",
          "briefing-item__meta",
          (item.source || "unknown") + " · " + formatTime(item.timestamp)
        )
      );
      row.appendChild(main);
      wrapper.appendChild(row);
    });
    return wrapper;
  }

  async function generateBriefing(kind) {
    // One generation per click: a double click must not store two reports.
    if (state.briefingPending) {
      return;
    }
    state.briefingPending = true;
    setStatus("Generating " + kind + " briefing…");
    try {
      const result = await apiPost("/api/briefing", { kind: kind });
      if (!result.response || !result.response.ok || !result.payload) {
        toast((result.payload && result.payload.error) || "Briefing generation failed.", "error");
        return;
      }
      state.briefing = result.payload;
      toast("Briefing generated from recorded activity.");
      loadBriefingView();
      loadOverview();
    } catch (error) {
      toast("Network error: briefing was not generated.", "error");
    } finally {
      state.briefingPending = false;
      setStatus("");
    }
  }

  // ── Reports ──────────────────────────────────────────────────────────

  async function loadReportsView(category, query) {
    if (typeof category === "string") {
      state.reportCategory = category;
    }
    if (typeof query === "string") {
      state.reportQuery = query;
    }
    const panel = panelFor("reports");
    if (!panel) {
      return;
    }
    let params = [];
    if (state.reportCategory) {
      params.push("category=" + encodeURIComponent(state.reportCategory));
    }
    if (state.reportQuery) {
      params.push("q=" + encodeURIComponent(state.reportQuery));
    }
    const payload = await apiGet("/api/reports" + (params.length ? "?" + params.join("&") : ""));
    if (!payload) {
      clear(panel);
      panel.appendChild(viewHead("Reports Centre", "Persistent reports stored locally."));
      const error = h("div", "panel");
      error.appendChild(h("p", "briefing-empty", "Report service is unavailable."));
      panel.appendChild(error);
      return;
    }
    clear(panel);
    panel.appendChild(
      viewHead(
        "Reports Centre",
        "One persistent report store for briefings, research, Gmail, earnings and system health. Categories without a connected source stay empty.",
        [
          actionButton("System health report", generateSystemHealthReport, "ghost"),
          actionButton("Refresh", function () {
            loadReportsView();
          }, "ghost"),
        ]
      )
    );

    const filters = h("div", "filters");
    REPORT_FILTERS.forEach(function (filter) {
      const chip = h("button", "chip", filter.label);
      chip.type = "button";
      chip.setAttribute("aria-pressed", String(state.reportCategory === filter.id));
      chip.addEventListener("click", function () {
        loadReportsView(filter.id, state.reportQuery);
      });
      filters.appendChild(chip);
    });
    const search = h("label", "search-field");
    search.appendChild(icon("search"));
    const input = document.createElement("input");
    input.type = "search";
    input.placeholder = "Search reports";
    input.value = state.reportQuery;
    input.addEventListener("input", function () {
      const value = input.value;
      if (searchTimer !== null) {
        clearTimeout(searchTimer);
      }
      searchTimer = setTimeout(function () {
        searchTimer = null;
        loadReportsView(state.reportCategory, value);
      }, 260);
    });
    search.appendChild(input);
    filters.appendChild(search);
    panel.appendChild(filters);

    const listPanel = h("div", "panel");
    if (!payload.reports.length) {
      const empty = h("div", "empty");
      empty.appendChild(h("strong", "", "No reports in this category"));
      const categoryMeta = (payload.categories || []).find(function (item) {
        return item.id === state.reportCategory;
      });
      empty.appendChild(
        h(
          "span",
          "",
          categoryMeta && !categoryMeta.generatable
            ? categoryMeta.description
            : "Generate a briefing or wait for a source to produce a report."
        )
      );
      listPanel.appendChild(empty);
    } else {
      payload.reports.forEach(function (report) {
        listPanel.appendChild(renderReportCard(report));
      });
    }
    panel.appendChild(listPanel);

    const categoriesPanel = h("div", "panel");
    categoriesPanel.appendChild(h("p", "section-label", "Report categories"));
    const grid = h("div", "source-grid");
    (payload.categories || []).forEach(function (category) {
      const row = h("div", "source-row");
      row.appendChild(
        h("span", "badge badge--" + (category.generatable ? "connected" : "not_configured"), category.generatable ? "available" : "needs source")
      );
      row.appendChild(h("span", "source-row__label", category.label));
      row.setAttribute("title", category.description);
      grid.appendChild(row);
    });
    categoriesPanel.appendChild(grid);
    panel.appendChild(categoriesPanel);
  }

  async function generateSystemHealthReport() {
    if (state.reportPending) {
      return;
    }
    state.reportPending = true;
    setStatus("Generating system health report…");
    try {
      const result = await apiPost("/api/reports/system_health", {});
      if (!result.response || !result.response.ok || !result.payload) {
        toast((result.payload && result.payload.error) || "System health report failed.", "error");
        return;
      }
      toast("System health report stored.");
      loadReportsView(state.reportCategory === "system_health" ? "system_health" : state.reportCategory);
      loadOverview();
    } catch (error) {
      toast("Network error: system health report was not stored.", "error");
    } finally {
      state.reportPending = false;
      setStatus("");
    }
  }

  function renderReportCard(report) {
    const card = h("div", "report-card");
    const main = h("div", "report-card__main");
    main.appendChild(h("p", "report-card__title", report.title));
    main.appendChild(h("p", "report-card__summary", report.summary || ""));
    const meta = h("div", "report-card__meta");
    meta.appendChild(h("span", "badge", report.category_label || report.category));
    meta.appendChild(h("span", "", formatTime(report.created_at)));
    main.appendChild(meta);
    const actions = h("div", "list__actions");
    actions.appendChild(
      actionButton("Open", function () {
        openReport(report.id);
      }, "ghost")
    );
    card.appendChild(main);
    card.appendChild(actions);
    return card;
  }

  async function openReport(reportId) {
    const payload = await apiGet("/api/reports/" + encodeURIComponent(reportId));
    if (!payload || !payload.report) {
      toast("Report could not be opened.", "error");
      return;
    }
    const report = payload.report;
    const details = report.details || {};
    const nodes = [];
    const meta = h("p", "list__meta", (report.category_label || report.category) + " · " + formatTime(report.created_at));
    nodes.push(meta);
    const summary = h("p", "list__body", report.summary || "");
    nodes.push(summary);

    const sections = details.sections;
    if (sections && typeof sections === "object") {
      Object.keys(SECTION_LABELS).forEach(function (key) {
        nodes.push(renderBriefingSection(key, sections[key] || []));
      });
    } else if (Object.keys(details).length) {
      const pre = h("pre", "ocr-text", JSON.stringify(details, null, 2));
      nodes.push(pre);
    }
    const coverage = details.coverage || report.sources || [];
    if (coverage.length) {
      nodes.push(h("p", "section-label", "Sources"));
      const grid = h("div", "source-grid");
      coverage.forEach(function (source) {
        const row = h("div", "source-row");
        row.appendChild(h("span", "badge badge--" + (source.status || "unavailable"), String(source.status || "").replace(/_/g, " ")));
        row.appendChild(h("span", "source-row__label", source.label || source.id || ""));
        row.setAttribute("title", source.detail || "");
        grid.appendChild(row);
      });
      nodes.push(grid);
    }
    const exportLink = document.createElement("a");
    exportLink.className = "button button--small";
    exportLink.href = "/api/reports/" + encodeURIComponent(report.id) + "/export";
    exportLink.textContent = "Export Markdown";
    nodes.push(exportLink);
    openModal(report.title, nodes);
  }

  // ── Gmail / Finance / Research / Tasks / Activity ────────────────────

  function sourceRequirementPanel(title, description, requirements, planned) {
    const panel = h("div", "panel");
    const empty = h("div", "empty");
    empty.appendChild(h("strong", "", title));
    empty.appendChild(h("span", "", description));
    panel.appendChild(empty);
    if (requirements && requirements.length) {
      panel.appendChild(h("p", "section-label", "To enable this"));
      const list = h("ul", "list");
      requirements.forEach(function (item) {
        const li = h("li", "list__item");
        li.appendChild(h("div", "list__main"));
        li.firstChild.appendChild(h("p", "list__title", item.title));
        li.firstChild.appendChild(h("p", "list__body", item.detail));
        list.appendChild(li);
      });
      panel.appendChild(list);
    }
    if (planned && planned.length) {
      panel.appendChild(h("p", "section-label", "Planned capabilities"));
      const list = h("ul", "list");
      planned.forEach(function (item) {
        const li = h("li", "list__item");
        li.appendChild(h("span", "badge badge--planned", "planned"));
        const main = h("div", "list__main");
        main.appendChild(h("p", "list__title", item));
        li.appendChild(main);
        list.appendChild(li);
      });
      panel.appendChild(list);
    }
    return panel;
  }

  async function renderGmailView() {
    const panel = panelFor("gmail");
    if (!panel) {
      return;
    }
    if (!state.integrations) {
      state.integrations = await apiGet("/api/integrations");
    }
    if (state.view !== "gmail") {
      return;
    }
    clear(panel);
    panel.appendChild(
      viewHead(
        "Gmail Intelligence",
        "Read-only inbox analysis through an explicitly authorized connector. No message is sent, deleted or archived.",
        [actionButton("Refresh status", function () {
          renderGmailView();
        }, "ghost")]
      )
    );
    const configured = Boolean(
      state.integrations &&
        state.integrations.gmail &&
        state.integrations.gmail.configured
    );
    if (!configured) {
      panel.appendChild(
        sourceRequirementPanel(
          "Gmail is not connected",
          "JARVIS has no authorized Gmail data, so this view shows no inbox, senders, unread counts or deadlines. It will not invent them.",
          [
            {
              title: "Authorize a read-only connector",
              detail: "A dedicated Gmail adapter must be configured with OAuth credentials in the local secret store. Credentials are never stored in plaintext or sent to the dashboard.",
            },
            {
              title: "Keep analysis read-only",
              detail: "Sending, deleting, archiving and modifying messages stay disabled until separately authorized.",
            },
          ],
          [
            "Inbox summary",
            "Important email identification",
            "Sender analysis",
            "Unread overview",
            "Unanswered email tracking",
            "Deadline and meeting extraction",
            "Follow-up suggestions",
            "Daily and weekly email reports",
          ]
        )
      );
      return;
    }
    panel.appendChild(
      sourceRequirementPanel(
        "Gmail connector detected",
        "Read-only analysis is available. Email reports are stored in the Reports Centre. No send, delete or archive action is exposed.",
        [],
        ["Inbox summary", "Sender analysis", "Unanswered tracking"]
      )
    );
  }

  async function renderFinanceView() {
    const panel = panelFor("finance");
    if (!panel) {
      return;
    }
    if (!state.integrations) {
      state.integrations = await apiGet("/api/integrations");
    }
    if (state.view !== "finance") {
      return;
    }
    clear(panel);
    panel.appendChild(
      viewHead(
        "Earnings & Finance",
        "Financial reporting from an authorized source only. No balances, transactions or earnings are estimated.",
        [actionButton("Refresh status", function () {
          renderFinanceView();
        }, "ghost")]
      )
    );
    const configured = Boolean(
      state.integrations &&
        state.integrations.finance &&
        state.integrations.finance.configured
    );
    if (!configured) {
      panel.appendChild(
        sourceRequirementPanel(
          "No financial source is authorized",
          "JARVIS has no access to accounts, transactions or earnings. This section stays empty until you explicitly authorize a source.",
          [
            {
              title: "Authorize a financial source",
              detail: "Financial integrations stay separate from the reasoning engine. JARVIS only reads what the authorized source reports.",
            },
            {
              title: "Reporting only",
              detail: "Payment initiation, transfers and transactions are not part of this capability.",
            },
          ],
          [
            "Income tracking",
            "Earnings summaries",
            "Financial activity reports",
            "Monthly and annual summaries",
            "Trend analysis",
            "Financial report history",
          ]
        )
      );
      return;
    }
    const stored = h("div", "panel");
    stored.appendChild(h("p", "section-label", "Financial reports"));
    stored.appendChild(
      h("p", "briefing-empty", "Source authorized. Earnings reports will appear here once generated.")
    );
    panel.appendChild(stored);
  }

  async function loadResearchView() {
    const panel = panelFor("research");
    if (!panel) {
      return;
    }
    clear(panel);
    panel.appendChild(
      viewHead(
        "Research",
        "Research reports produced by the kernel research adapter. The dashboard reads stored reports; it does not run its own search.",
        [actionButton("Refresh", function () {
          loadResearchView();
        }, "ghost")]
      )
    );
    const payload = await apiGet("/api/research");
    if (!payload) {
      const error = h("div", "panel");
      error.appendChild(h("p", "briefing-empty", "Research status is unavailable."));
      panel.appendChild(error);
      return;
    }
    const statusPanel = h("div", "panel");
    statusPanel.appendChild(h("p", "section-label", "Adapter"));
    statusPanel.appendChild(h("p", "briefing-glance__text", payload.detail || ""));
    statusPanel.appendChild(
      h("span", "badge badge--" + (payload.available ? "connected" : "not_configured"), payload.available ? "connected" : "not configured")
    );
    panel.appendChild(statusPanel);
    const listPanel = h("div", "panel");
    listPanel.appendChild(h("p", "section-label", "Stored research reports"));
    if (!payload.reports || !payload.reports.length) {
      listPanel.appendChild(h("p", "briefing-empty", "No research reports have been produced yet."));
    } else {
      payload.reports.forEach(function (report) {
        listPanel.appendChild(renderReportCard(report));
      });
    }
    panel.appendChild(listPanel);
  }

  async function loadTasksView() {
    const panel = panelFor("tasks");
    if (!panel) {
      return;
    }
    clear(panel);
    panel.appendChild(
      viewHead(
        "Tasks & Automation",
        "Task lifecycle and automation events. Nothing here is simulated: an unattached task manager is reported as such.",
        [actionButton("Refresh", function () {
          loadTasksView();
        }, "ghost")]
      )
    );
    const payload = await apiGet("/api/tasks");
    const statusPanel = h("div", "panel");
    statusPanel.appendChild(h("p", "section-label", "Task manager"));
    statusPanel.appendChild(
      h("span", "badge badge--" + (payload && payload.available ? "connected" : "unavailable"), payload && payload.available ? "attached" : "not attached")
    );
    statusPanel.appendChild(
      h("p", "briefing-glance__text", (payload && payload.detail) || "Task status is unavailable.")
    );
    panel.appendChild(statusPanel);

    // Display tasks list
    let tasksSection = null;
    if (payload && payload.tasks && payload.tasks.length > 0) {
      const tasksTable = h("table", "tasks-table");
      const thead = h("thead");
      const headerRow = h("tr");
      ['Name', 'State', 'Scheduled At', 'Actions'].forEach(text => {
        headerRow.appendChild(h("th", text));
      });
      thead.appendChild(headerRow);
      tasksTable.appendChild(thead);
      const tbody = h("tbody");
      payload.tasks.forEach(function (task) {
        const tr = h("tr");
        tr.appendChild(h("td", task.name || "Unnamed"));
        tr.appendChild(h("td", task.state || "unknown"));
        const scheduled = task.scheduled_at ? new Date(task.scheduled_at).toLocaleString() : "—";
        tr.appendChild(h("td", scheduled));
        const actions = [];
        if (task.state !== "COMPLETED" && task.state !== "CANCELLED" && task.state !== "DISABLED") {
          actions.push(actionButton("Run Now", function () {
            apiPost(`/api/task/run-now/${task.task_id}`);
            loadTasksView();
          }, "primary"));
          actions.push(actionButton("Cancel", function () {
            apiPost(`/api/task/cancel/${task.task_id}`);
            loadTasksView();
          }, "danger"));
        }
        tr.appendChild(h("td", actions.length > 0 ? actions.join('') : "—"));
        tbody.appendChild(tr);
      });
      tasksTable.appendChild(tbody);
      tasksSection = h("div", "tasks-section", [h("h3", "Scheduled Tasks"), tasksTable]);
    } else {
      tasksSection = h("div", "tasks-section", [h("h3", "Scheduled Tasks"), h("p", "briefing-empty", "No tasks scheduled.")]);
    }
    panel.appendChild(tasksSection);

    const activityPanel = h("div", "panel");
    activityPanel.appendChild(h("p", "section-label", "Recent automation and task activity"));
    activityPanel.appendChild(h("p", "briefing-empty", "Loading activity…"));
    panel.appendChild(activityPanel);
    const activity = await apiGet("/api/activity?limit=100");
    clear(activityPanel);
    activityPanel.appendChild(h("p", "section-label", "Recent automation and task activity"));
    const relevant = ((activity && activity.activity) || []).filter(function (item) {
      return String(item.kind || "").indexOf("task") !== -1 ||
        String(item.kind || "").indexOf("briefing") !== -1 ||
        String(item.source || "") === "voice";
    });
    if (!relevant.length) {
      activityPanel.appendChild(h("p", "briefing-empty", "No task or automation activity recorded."));
    } else {
      activityPanel.appendChild(renderActivityList(relevant));
    }
    panel.appendChild(activityPanel);
  }

  function renderActivityList(items) {
    const list = h("ul", "list");
    items.forEach(function (item) {
      const li = h("li", "list__item");
      const main = h("div", "list__main");
      main.appendChild(h("p", "list__title", item.summary || item.kind));
      main.appendChild(
        h("p", "list__meta", (item.source || "unknown") + " · " + (item.kind || "") + " · " + formatTime(item.timestamp))
      );
      li.appendChild(main);
      list.appendChild(li);
    });
    return list;
  }

  async function loadActivityView() {
    const panel = panelFor("activity");
    if (!panel) {
      return;
    }
    clear(panel);
    panel.appendChild(
      viewHead(
        "Activity",
        "Dashboard events plus live voice lifecycle events. Message text is never copied into this log.",
        [actionButton("Refresh", function () {
          loadActivityView();
        }, "ghost")]
      )
    );
    const payload = await apiGet("/api/activity?limit=100");
    const listPanel = h("div", "panel");
    if (!payload || !payload.activity || !payload.activity.length) {
      listPanel.appendChild(h("p", "briefing-empty", "No activity recorded yet."));
    } else {
      listPanel.appendChild(renderActivityList(payload.activity));
    }
    panel.appendChild(listPanel);
  }

  // ── Vision ───────────────────────────────────────────────────────────

  async function loadVisionView() {
    const panel = panelFor("vision");
    if (!panel) {
      return;
    }
    clear(panel);
    panel.appendChild(
      viewHead(
        "Visual Intelligence & Computer Control",
        "Read-only screen context on explicit request. JARVIS observes here; it does not click, type or submit, and screenshots are not retained.",
        [
          actionButton("Capture screen", function () {
            captureScreen();
          }, "primary"),
        ]
      )
    );
    const statusPanel = h("div", "panel");
    statusPanel.appendChild(h("p", "section-label", "Screen context adapter"));
    statusPanel.appendChild(h("p", "briefing-empty", "Checking capability…"));
    panel.appendChild(statusPanel);

    const previewPanel = h("div", "panel");
    previewPanel.appendChild(h("p", "section-label", "Screen preview"));
    const preview = h("div", "screen-preview");
    preview.appendChild(
      h("div", "screen-preview__placeholder", "No capture requested. JARVIS never captures your screen automatically.")
    );
    previewPanel.appendChild(preview);
    panel.appendChild(previewPanel);

    const detailPanel = h("div", "panel");
    detailPanel.appendChild(h("p", "section-label", "Extracted context"));
    detailPanel.appendChild(
      h("p", "briefing-empty", "OCR text and window context appear after an explicit capture.")
    );
    panel.appendChild(detailPanel);

    panel.appendChild(
      sourceRequirementPanel(
        "Computer control is not enabled",
        "Mouse, keyboard and application actions require ExecutiveEngine planning and authorization. This build exposes no control surface, so nothing can be clicked, typed, deleted or submitted by the dashboard.",
        [],
        [
          "Authorized computer-control adapter through the ExecutiveEngine",
          "Per-action trace: target, execution result and verification",
          "Explicit confirmation for destructive or external actions",
        ]
      )
    );

    const status = await apiGet("/api/screen/status");
    state.screen = status;
    if (state.view !== "vision") {
      return;
    }
    state.monitoring = Boolean(status && status.monitoring);
    clear(statusPanel);
    statusPanel.appendChild(h("p", "section-label", "Screen context adapter"));
    if (!status) {
      statusPanel.appendChild(h("p", "briefing-empty", "Screen status is unavailable."));
    } else {
      statusPanel.appendChild(renderScreenStatus(status));
    }
    renderScreenCapture(preview, detailPanel);
    renderMonitoringControls(panel, status);
  }

  function renderScreenStatus(status) {
    const wrapper = document.createDocumentFragment();
    const grid = h("div", "vision-meta");
    [
      ["Capture", status.supported ? "available" : "unsupported"],
      ["Accessibility", status.accessibility && status.accessibility.available ? "available" : "not granted"],
      ["OCR", status.ocr_available ? "available" : "unavailable"],
      ["Vision model", status.vision_model || "not configured"],
      ["Monitoring", status.monitoring ? "active" : "inactive"],
    ].forEach(function (pair) {
      const cell = h("div", "vision-meta__cell");
      cell.appendChild(h("span", "", pair[0]));
      cell.appendChild(h("strong", "", pair[1]));
      grid.appendChild(cell);
    });
    wrapper.appendChild(grid);
    if (status.accessibility && status.accessibility.detail) {
      wrapper.appendChild(h("p", "briefing-empty", status.accessibility.detail));
    }
    if (status.latest_error) {
      wrapper.appendChild(h("p", "briefing-empty", status.latest_error));
    }
    wrapper.appendChild(
      h(
        "p",
        "briefing-empty",
        status.supported
          ? "macOS Screen Recording permission is required for capture. Images stay in memory and are returned to this page only."
          : "Screen capture is not implemented for this host."
      )
    );
    return wrapper;
  }

  function renderScreenCapture(previewNode, detailNode) {
    clear(previewNode);
    clear(detailNode);
    detailNode.appendChild(h("p", "section-label", "Extracted context"));
    const capture = state.screenCapture;
    if (!capture) {
      previewNode.appendChild(
        h("div", "screen-preview__placeholder", "No capture requested. JARVIS never captures your screen automatically.")
      );
      detailNode.appendChild(
        h("p", "briefing-empty", "OCR text and window context appear after an explicit capture.")
      );
      return;
    }
    if (capture.image) {
      const img = document.createElement("img");
      img.src = capture.image;
      img.alt = "Screenshot captured on explicit request";
      previewNode.appendChild(img);
    } else {
      previewNode.appendChild(
        h("div", "screen-preview__placeholder", "Capture returned no preview image.")
      );
    }
    const grid = h("div", "vision-meta");
    [
      ["Application", capture.application || "unknown"],
      ["Window", capture.window_title || "untitled"],
      ["Captured", formatTime(capture.captured_at)],
      ["Vision model", capture.vision_model || "not configured"],
    ].forEach(function (pair) {
      const cell = h("div", "vision-meta__cell");
      cell.appendChild(h("span", "", pair[0]));
      cell.appendChild(h("strong", "", pair[1]));
      grid.appendChild(cell);
    });
    detailNode.appendChild(grid);
    if (capture.text) {
      detailNode.appendChild(h("p", "section-label", "OCR text"));
      detailNode.appendChild(h("pre", "ocr-text", capture.text));
    } else {
      detailNode.appendChild(
        h("p", "briefing-empty", "No text was extracted from this capture.")
      );
    }
    if (!capture.interpretation) {
      detailNode.appendChild(
        h(
          "p",
          "briefing-empty",
          "Visual interpretation is unavailable: no vision-capable model is configured. The text above is extracted, not interpreted."
        )
      );
    }
  }

  function renderMonitoringControls(panel, status) {
    const node = h("div", "panel");
    node.appendChild(h("p", "section-label", "Screen monitoring"));
    if (state.monitoring) {
      const flag = h("span", "monitor-flag");
      flag.appendChild(h("span", "dot dot--thinking"));
      flag.appendChild(h("span", "", "Monitoring active"));
      node.appendChild(flag);
      node.appendChild(
        h("p", "briefing-empty", "Captures at a low interval and keeps only the latest context. Stop at any time.")
      );
    } else {
      node.appendChild(
        h("p", "briefing-empty", "Monitoring is off. Start it explicitly; it never runs in the background by default.")
      );
    }
    const controls = h("div", "view__actions");
    if (state.monitoring) {
      controls.appendChild(actionButton("Stop monitoring", stopMonitoring, "danger"));
    } else {
      controls.appendChild(actionButton("Start monitoring", startMonitoring, "ghost"));
    }
    node.appendChild(controls);
    panel.appendChild(node);
  }

  async function captureScreen() {
    if (!state.ready) {
      return;
    }
    setStatus("Capturing screen…");
    try {
      const result = await apiPost("/api/screen/capture", { include_image: true });
      if (!result.response || !result.payload || result.payload.ok === false) {
        const reason =
          (result.payload && result.payload.error) ||
          "Screen capture failed. Check Screen Recording permission.";
        showError(reason);
        toast(reason, "error");
        return;
      }
      state.screenCapture = result.payload.context;
      toast("Screen context captured.");
      loadVisionView();
      loadOverview();
    } catch (error) {
      toast("Network error: screen capture did not run.", "error");
    } finally {
      setStatus("");
    }
  }

  async function startMonitoring() {
    const result = await apiPost("/api/screen/monitor", {
      action: "start",
      interval_seconds: 15,
    });
    if (!result.response || !result.payload || result.payload.ok === false) {
      toast((result.payload && result.payload.error) || "Monitoring could not start.", "error");
      return;
    }
    state.monitoring = true;
    toast("Screen monitoring started. Stop it at any time.");
    loadVisionView();
  }

  async function stopMonitoring() {
    const result = await apiPost("/api/screen/monitor", { action: "stop" });
    if (!result.response || !result.payload || result.payload.ok === false) {
      toast("Monitoring could not stop.", "error");
      return;
    }
    state.monitoring = false;
    toast("Screen monitoring stopped.");
    loadVisionView();
    loadOverview();
  }

  // ── Integrations and settings ────────────────────────────────────────

  async function loadIntegrationsView() {
    const panel = panelFor("integrations");
    if (!panel) {
      return;
    }
    clear(panel);
    panel.appendChild(
      viewHead(
        "Integrations & Permissions",
        "What JARVIS can actually reach from this process. A module is connected only when its backend is attached and authorized.",
        [actionButton("Refresh", function () {
          loadIntegrationsView();
        }, "ghost")]
      )
    );
    const payload = await apiGet("/api/integrations");
    state.integrations = payload;
    if (!payload) {
      const error = h("div", "panel");
      error.appendChild(h("p", "briefing-empty", "Integration status is unavailable."));
      panel.appendChild(error);
      return;
    }
    const list = h("div", "panel");
    (payload.capabilities || []).forEach(function (capability) {
      const item = h("div", "list__item");
      const main = h("div", "list__main");
      const title = h("p", "list__title");
      title.appendChild(h("span", "", capability.label));
      main.appendChild(title);
      main.appendChild(h("p", "list__body", capability.detail || ""));
      if (capability.requires_authorization) {
        main.appendChild(h("p", "list__meta", "Requires explicit authorization"));
      }
      item.appendChild(
        h("span", "badge badge--" + capability.status, String(capability.status || "").replace(/_/g, " "))
      );
      item.appendChild(main);
      list.appendChild(item);
    });
    panel.appendChild(list);
    const security = h("div", "panel");
    security.appendChild(h("p", "section-label", "Security boundaries"));
    [
      "Dashboard binds to loopback only.",
      "State-changing requests require a per-process CSRF token and same-origin headers.",
      "No Gmail, financial or screen credentials are stored by the dashboard.",
      "Screen data is captured only on request and is not retained.",
      "Computer actions are unavailable: they must pass through ExecutiveEngine authorization.",
    ].forEach(function (line) {
      const row = h("div", "source-row");
      row.appendChild(h("span", "dot dot--online"));
      row.appendChild(h("span", "source-row__label", line));
      security.appendChild(row);
    });
    panel.appendChild(security);
  }

  function renderSettingsView() {
    const panel = panelFor("settings");
    if (!panel) {
      return;
    }
    clear(panel);
    panel.appendChild(
      viewHead("Settings", "Local display preferences for this browser. No security setting can be weakened here.")
    );
    const panelNode = h("div", "panel");
    panelNode.appendChild(h("p", "section-label", "Display"));

    const motionRow = h("div", "list__item");
    const motionMain = h("div", "list__main");
    motionMain.appendChild(h("p", "list__title", "Reduce orb motion"));
    motionMain.appendChild(
      h("p", "list__body", "Applies the system reduced-motion treatment to the interface.")
    );
    const motionToggle = h("button", "button button--small", state.settings.reduceMotion ? "On" : "Off");
    motionToggle.type = "button";
    motionToggle.setAttribute("aria-pressed", String(state.settings.reduceMotion));
    motionToggle.addEventListener("click", function () {
      state.settings.reduceMotion = !state.settings.reduceMotion;
      saveSettings();
      applySettings();
      renderSettingsView();
    });
    motionRow.appendChild(motionMain);
    motionRow.appendChild(motionToggle);
    panelNode.appendChild(motionRow);

    const densityRow = h("div", "list__item");
    const densityMain = h("div", "list__main");
    densityMain.appendChild(h("p", "list__title", "Orb particle density"));
    densityMain.appendChild(
      h("p", "list__body", "Original ShipNotes renderer quality. Lower values use less GPU; 11,000 is the default.")
    );
    densityRow.appendChild(densityMain);
    [6000, 11000, 16000].forEach(function (value) {
      const chip = h("button", "chip", String(value));
      chip.type = "button";
      chip.setAttribute("aria-pressed", String(state.settings.particles === value));
      chip.addEventListener("click", function () {
        state.settings.particles = value;
        saveSettings();
        applySettings();
        renderSettingsView();
      });
      densityRow.appendChild(chip);
    });
    panelNode.appendChild(densityRow);
    panel.appendChild(panelNode);

    const security = h("div", "panel");
    security.appendChild(h("p", "section-label", "Security"));
    security.appendChild(
      h(
        "p",
        "briefing-glance__text",
        "The dashboard is a presentation layer: ExecutiveEngine remains the sole reasoning, decision and execution authority; LLMRouter remains the only model router; VoiceSessionController and VoiceEventBus remain the voice authorities."
      )
    );
    panel.appendChild(security);
  }

  // ── Wiring ───────────────────────────────────────────────────────────

  function openActivityOrConversations() {
    navigate("activity");
  }

  function bindEvents() {
    on(elements.input, "input", resizeInput);

    on(elements.input, "keydown", function (event) {
      if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
        event.preventDefault();
        if (elements.composer && elements.composer.requestSubmit) {
          elements.composer.requestSubmit();
        } else {
          sendCommand(elements.input ? elements.input.value : "");
        }
      }
    });

    on(elements.composer, "submit", function (event) {
      event.preventDefault();
      if (state.busy) {
        return;
      }
      sendCommand(elements.input ? elements.input.value : "");
    });

    on(elements.threadComposer, "submit", function (event) {
      event.preventDefault();
      if (state.busy) {
        return;
      }
      sendCommand(elements.threadInput ? elements.threadInput.value : "");
    });

    on(elements.threadInput, "keydown", function (event) {
      if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
        event.preventDefault();
        if (elements.threadComposer && elements.threadComposer.requestSubmit) {
          elements.threadComposer.requestSubmit();
        }
      }
    });

    on(elements.newConversation, "click", function () {
      newConversation();
    });

    on(elements.voiceStart, "click", function (event) {
      if (event && event.preventDefault) {
        event.preventDefault();
      }
      sendVoiceControl("start");
    });

    on(elements.voiceStop, "click", function (event) {
      if (event && event.preventDefault) {
        event.preventDefault();
      }
      sendVoiceControl("stop");
    });

    on(elements.voiceInterrupt, "click", function (event) {
      if (event && event.preventDefault) {
        event.preventDefault();
      }
      sendVoiceControl("interrupt");
    });

    on(elements.voiceOrb, "click", function (event) {
      if (event && event.preventDefault) {
        event.preventDefault();
      }
      toggleVoiceFromOrb();
    });

    on(elements.voiceOrb, "keydown", function (event) {
      if (!event) {
        return;
      }
      if (event.key === "Enter" || event.key === " " || event.key === "Spacebar") {
        if (event.preventDefault) {
          event.preventDefault();
        }
        toggleVoiceFromOrb();
      }
    });

    const navLinks = document.querySelectorAll(".nav__link[data-view]");
    Array.prototype.slice.call(navLinks).forEach(function (link) {
      link.addEventListener("click", function () {
        navigate(link.getAttribute("data-view"));
      });
    });
    const shortcutLinks = document.querySelectorAll("[data-view]:not(.nav__link)");
    Array.prototype.slice.call(shortcutLinks).forEach(function (link) {
      link.addEventListener("click", function () {
        navigate(link.getAttribute("data-view"));
      });
    });

    on(elements.navToggle, "click", function () {
      if (!elements.nav) {
        return;
      }
      const willOpen = !elements.nav.classList.contains("is-open");
      elements.nav.classList.toggle("is-open");
      if (willOpen) {
        openScrim();
      } else {
        closeScrimIfIdle();
      }
    });
    on(elements.navCollapse, "click", function () {
      if (elements.app) {
        elements.app.classList.toggle("is-nav-collapsed");
      }
    });
    on(elements.openHistory, "click", openHistory);
    on(elements.historyClose, "click", closeHistory);
    on(elements.historyNew, "click", newConversation);
    on(elements.conversationClose, "click", closeConversationPanel);
    on(elements.conversationNew, "click", newConversation);
    on(elements.notifications, "click", openActivityOrConversations);
    on(elements.openSettings, "click", function () {
      navigate("settings");
    });

    on(elements.conversationSearch, "input", function (event) {
      const value = event && event.target ? event.target.value : "";
      state.conversationQuery = value;
      if (searchTimer !== null) {
        clearTimeout(searchTimer);
      }
      searchTimer = setTimeout(function () {
        searchTimer = null;
        loadConversations(value);
      }, 220);
    });

    on(elements.scrim, "click", closeAllOverlays);

    if (global && typeof global.addEventListener === "function") {
      global.addEventListener("beforeunload", stopVoiceStream);
      global.addEventListener("hashchange", function () {
        const hash = String(global.location.hash || "").replace(/^#\/?/, "");
        if (VIEW_META[hash] && hash !== state.view) {
          navigate(hash, { silentHash: true });
        }
      });
      global.addEventListener("keydown", function (event) {
        if (event.key === "Escape") {
          closeAllOverlays();
        }
      });
    }
  }

  function initialView() {
    if (global.location && global.location.hash) {
      const hash = String(global.location.hash).replace(/^#\/?/, "");
      if (VIEW_META[hash]) {
        return hash;
      }
    }
    return "home";
  }

  async function init() {
    if (state.initialized) {
      return state.ready;
    }
    state.initialized = true;
    loadSettings();
    applySettings();
    bindEvents();
    await loadState();
    renderVoiceState();
    navigate(initialView(), { silentHash: true, closeDrawers: false });
    loadConversations();
    return state.ready;
  }

  const api = {
    state: state,
    elements: elements,
    init: init,
    normalizeVoiceState: normalizeVoiceState,
    applyVoiceUpdate: applyVoiceUpdate,
    handleVoiceMessage: handleVoiceMessage,
    refreshVoiceState: refreshVoiceState,
    connectVoiceStream: connectVoiceStream,
    stopVoiceStream: stopVoiceStream,
    sendVoiceControl: sendVoiceControl,
    setVoiceState: setVoiceState,
    renderVoiceState: renderVoiceState,
    syncVoiceControls: syncVoiceControls,
    navigate: navigate,
    loadOverview: loadOverview,
    loadConversations: loadConversations,
  };

  if (global) {
    global.__jarvisDashboard = api;
  }

  if (typeof document !== "undefined" && document) {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", init);
    } else {
      init();
    }
  }
})(typeof window !== "undefined" ? window : globalThis);
