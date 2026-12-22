(() => {
  "use strict";

  const SPEEDS = [0.25, 0.5, 1, 1.5, 2, 4];

  const state = {
    sessions: [],
    current: null,
    speed: 1,
    autoFollow: true,
    showReticle: true,
    msgFilter: "all",
    toolFilter: "all",
    activeMsgId: null,
    activeToolId: null,
    isScrubbing: false,
  };

  const els = {
    sessionSelect: document.getElementById("session-select"),
    statFrames: document.getElementById("stat-frames"),
    statMsgs: document.getElementById("stat-msgs"),
    statTools: document.getElementById("stat-tools"),
    statSnaps: document.getElementById("stat-snaps"),
    statTokens: document.getElementById("stat-tokens"),
    autofollowBtn: document.getElementById("autofollow-btn"),
    reticleBtn: document.getElementById("reticle-btn"),
    hudFrame: document.getElementById("hud-frame"),
    hudLogTime: document.getElementById("hud-logtime"),
    hudTokens: document.getElementById("hud-tokens"),
    hudAction: document.getElementById("hud-action"),
    video: document.getElementById("session-video"),
    videoBox: document.getElementById("video-box"),
    reticleLayer: document.getElementById("reticle-layer"),
    videoEmpty: document.getElementById("video-empty"),
    videoEmptyText: document.getElementById("video-empty-text"),
    scrubTrack: document.getElementById("scrub-track"),
    scrubFill: document.getElementById("scrub-fill"),
    scrubThumb: document.getElementById("scrub-thumb"),
    scrubMarkers: document.getElementById("scrub-markers"),
    scrubTooltip: document.getElementById("scrub-tooltip"),
    playBtn: document.getElementById("play-btn"),
    playIcon: document.getElementById("play-icon"),
    pauseIcon: document.getElementById("pause-icon"),
    playLabel: document.getElementById("play-label"),
    stepBackBtn: document.getElementById("step-back-btn"),
    stepFwdBtn: document.getElementById("step-fwd-btn"),
    timeReadout: document.getElementById("time-readout"),
    speedPills: document.getElementById("speed-pills"),
    messagesCount: document.getElementById("messages-count"),
    toolsCount: document.getElementById("tools-count"),
    messagesList: document.getElementById("messages-list"),
    toolsList: document.getElementById("tools-list"),
  };

  function fmtTime(sec) {
    const s = Math.max(0, Number(sec) || 0);
    const mins = Math.floor(s / 60);
    const rem = s - mins * 60;
    return `${String(mins).padStart(2, "0")}:${rem.toFixed(2).padStart(5, "0")}`;
  }

  function fmtInt(n) {
    return Number(n || 0).toLocaleString("en-US");
  }

  function getEffectiveDuration() {
    const vDur = els.video.duration;
    if (Number.isFinite(vDur) && vDur > 0) return vDur;
    return state.current?.duration_s || 0;
  }

  function setSpeed(speed) {
    state.speed = speed;
    els.video.playbackRate = speed;
    for (const btn of els.speedPills.querySelectorAll(".speed-pill")) {
      btn.classList.toggle("is-active", Number(btn.dataset.speed) === speed);
    }
  }

  function seekTo(videoTime, autoPlay = false) {
    const dur = getEffectiveDuration();
    const clamped = Math.max(0, dur > 0 ? Math.min(dur, videoTime) : videoTime);
    if (els.video.src && !els.video.classList.contains("hidden")) {
      els.video.currentTime = clamped;
      if (autoPlay && els.video.paused) {
        els.video.play().catch(() => {});
      }
    }
    syncPlayhead(clamped, true);
  }

  function togglePlay() {
    if (!els.video.src || els.video.classList.contains("hidden")) return;
    if (els.video.paused) {
      els.video.play().catch(() => {});
    } else {
      els.video.pause();
    }
  }

  function updatePlayButton() {
    const playing = !els.video.paused && !els.video.ended;
    els.playIcon.classList.toggle("hidden", playing);
    els.pauseIcon.classList.toggle("hidden", !playing);
    els.playLabel.textContent = playing ? "Pause" : "Play";
  }

  function syncReticleBox() {
    const videoRect = els.video.getBoundingClientRect();
    const boxRect = els.videoBox.getBoundingClientRect();
    if (!videoRect.width || !videoRect.height) return;
    els.reticleLayer.style.left = `${videoRect.left - boxRect.left}px`;
    els.reticleLayer.style.top = `${videoRect.top - boxRect.top}px`;
    els.reticleLayer.style.width = `${videoRect.width}px`;
    els.reticleLayer.style.height = `${videoRect.height}px`;
  }

  function findLatestAtTime(items, t, key = "video_t") {
    let best = null;
    for (const item of items) {
      if (item[key] <= t + 0.15) {
        best = item;
      } else {
        break;
      }
    }
    return best;
  }

  function syncPlayhead(t, forceScroll = false) {
    const data = state.current;
    const dur = getEffectiveDuration();
    const pct = dur > 0 ? Math.max(0, Math.min(100, (t / dur) * 100)) : 0;

    els.scrubFill.style.width = `${pct}%`;
    els.scrubThumb.style.left = `${pct}%`;
    els.scrubTrack.setAttribute("aria-valuenow", String(Math.round(pct)));
    els.timeReadout.textContent = `${fmtTime(t)} / ${fmtTime(dur)}`;

    if (!data) return;

    const frame = findLatestAtTime(data.frames || [], t);
    const frameLabel = frame ? `FRAME #${String(frame.number).padStart(3, "0")}` : "FRAME #--";
    const logRel = frame ? t + (data.first_frame_rel_s || 0) : t + (data.first_frame_rel_s || 0);
    els.hudFrame.textContent = frameLabel;
    els.hudLogTime.textContent = `LOG +${logRel.toFixed(2)}s`;

    const tokEntry = findLatestAtTime(data.tokens_series || [], t);
    els.hudTokens.textContent = tokEntry ? `TOKENS ${fmtInt(tokEntry.tokens)}` : "TOKENS --";

    // Active Message
    let activeMsg = null;
    for (const m of data.messages || []) {
      const start = m.video_t;
      const end = Math.max(m.end_video_t, start + 1.2);
      if (t >= start - 0.15 && t <= end) {
        activeMsg = m;
      } else if (m.video_t <= t + 0.15) {
        activeMsg = m;
      }
    }

    if ((activeMsg?.id || null) !== state.activeMsgId) {
      state.activeMsgId = activeMsg?.id || null;
      for (const el of els.messagesList.querySelectorAll(".event-card")) {
        const match = el.dataset.id === state.activeMsgId;
        el.classList.toggle("is-active", match);
        if (match && (state.autoFollow || forceScroll)) {
          el.scrollIntoView({ block: "nearest", behavior: forceScroll ? "auto" : "smooth" });
        }
      }
    }

    // Active Tool Call
    let activeTool = null;
    for (const tc of data.tools || []) {
      if (tc.video_t <= t + 0.25) {
        activeTool = tc;
      } else {
        break;
      }
    }

    if ((activeTool?.id || null) !== state.activeToolId) {
      state.activeToolId = activeTool?.id || null;
      for (const el of els.toolsList.querySelectorAll(".event-card")) {
        const match = el.dataset.id === state.activeToolId;
        el.classList.toggle("is-active", match);
        if (match && (state.autoFollow || forceScroll)) {
          el.scrollIntoView({ block: "nearest", behavior: forceScroll ? "auto" : "smooth" });
        }
      }
    }

    // HUD recent action + Click Reticle
    const nearbyTool = (data.tools || []).find(
      (tc) => Math.abs(tc.video_t - t) <= 1.25
    );
    const displayTool = nearbyTool || activeTool;
    if (displayTool) {
      const snapTxt = displayTool.snapped
        ? ` -> SNAP ${displayTool.snapped_to} (${displayTool.snap_dx}, ${displayTool.snap_dy})`
        : "";
      els.hudAction.textContent = `${displayTool.name}${snapTxt}`;
    } else {
      els.hudAction.textContent = "Ready";
    }

    renderReticle(nearbyTool, t);
  }

  function renderReticle(tool, t) {
    els.reticleLayer.innerHTML = "";
    if (!state.showReticle || !tool) return;
    const args = tool.args || {};
    if (typeof args.x !== "number" || typeof args.y !== "number") return;
    if (Math.abs(tool.video_t - t) > 1.25) return;

    syncReticleBox();
    const xPct = Math.max(0, Math.min(100, args.x / 10));
    const yPct = Math.max(0, Math.min(100, args.y / 10));

    const ring = document.createElement("div");
    ring.className = `click-reticle${tool.snapped ? " is-snap" : ""}`;
    ring.style.left = `${xPct}%`;
    ring.style.top = `${yPct}%`;

    const tag = document.createElement("span");
    tag.className = "reticle-tag";
    tag.textContent = tool.snapped
      ? `${tool.name} · snap (${tool.snap_dx}, ${tool.snap_dy})px`
      : `${tool.name} (${args.x}, ${args.y})`;
    ring.appendChild(tag);
    els.reticleLayer.appendChild(ring);
  }

  function formatToolArgs(tool) {
    const args = tool.args || {};
    const pairs = Object.entries(args).map(([k, v]) => {
      const val = typeof v === "string" ? `"${v}"` : JSON.stringify(v);
      return `${k}=${val}`;
    });
    return pairs.length ? pairs.join(" · ") : "(no arguments)";
  }

  function buildRoleIcon(role, isAlert, kind) {
    if (isAlert) {
      return `<svg viewBox="0 0 16 16" width="13" height="13" fill="none" aria-hidden="true"><path d="M8 2.5L14 13H2L8 2.5z" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round"/><path d="M8 6.5v3M8 11.2v.3" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></svg>`;
    }
    if (kind === "status") {
      return `<svg viewBox="0 0 16 16" width="13" height="13" fill="none" aria-hidden="true"><circle cx="8" cy="8" r="5" stroke="currentColor" stroke-width="1.5"/><circle cx="8" cy="8" r="2" fill="currentColor"/></svg>`;
    }
    if (role === "user") {
      return `<svg viewBox="0 0 16 16" width="13" height="13" fill="none" aria-hidden="true"><circle cx="8" cy="5.2" r="2.6" stroke="currentColor" stroke-width="1.5"/><path d="M3 13.5c.8-2.4 2.7-3.5 5-3.5s4.2 1.1 5 3.5" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></svg>`;
    }
    return `<svg viewBox="0 0 16 16" width="13" height="13" fill="none" aria-hidden="true"><rect x="3" y="3" width="10" height="10" rx="2.5" stroke="currentColor" stroke-width="1.5"/><circle cx="6.3" cy="8" r="1" fill="currentColor"/><circle cx="9.7" cy="8" r="1" fill="currentColor"/></svg>`;
  }

  function buildToolIcon(status, snapped) {
    if (status !== "ok" && status !== "success") {
      return `<svg viewBox="0 0 16 16" width="13" height="13" fill="none" aria-hidden="true"><circle cx="8" cy="8" r="5.5" stroke="currentColor" stroke-width="1.5"/><path d="M6 6l4 4M10 6l-4 4" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></svg>`;
    }
    if (snapped) {
      return `<svg viewBox="0 0 16 16" width="13" height="13" fill="none" aria-hidden="true"><circle cx="8" cy="8" r="4.8" stroke="currentColor" stroke-width="1.5"/><path d="M8 1.5v2.5M8 12v2.5M1.5 8H4M12 8h2.5" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></svg>`;
    }
    return `<svg viewBox="0 0 16 16" width="13" height="13" fill="none" aria-hidden="true"><circle cx="8" cy="8" r="5.5" stroke="currentColor" stroke-width="1.5"/><path d="M5.5 8.2l1.8 1.8 3.4-3.6" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
  }

  function renderMessages() {
    const data = state.current;
    if (!data) return;

    const all = data.messages || [];
    const filtered = all.filter((m) => {
      if (state.msgFilter === "all") return true;
      return m.role === state.msgFilter;
    });

    els.messagesCount.textContent = String(filtered.length);
    els.messagesList.innerHTML = "";

    if (!filtered.length) {
      els.messagesList.innerHTML = `<div class="empty-list">No messages match this filter in ${data.id}.</div>`;
      return;
    }

    const frag = document.createDocumentFragment();
    for (const msg of filtered) {
      const card = document.createElement("article");
      const isAlert = msg.kind === "interrupted" || msg.interrupted;
      card.className = `event-card${isAlert ? " is-interrupted" : ""}${msg.id === state.activeMsgId ? " is-active" : ""}`;
      card.dataset.id = msg.id;

      const roleCls =
        msg.role === "user"
          ? "role-user"
          : msg.role === "ai"
            ? "role-ai"
            : isAlert
              ? "role-system"
              : "role-status";

      const chunkNote =
        msg.chunks > 1 ? `<div class="msg-sub">${msg.chunks} streamed chunks · ${fmtTime(msg.video_t)} -> ${fmtTime(msg.end_video_t)}</div>` : "";

      card.innerHTML = `
        <div class="card-meta">
          <span class="channel-tag ${roleCls}">${buildRoleIcon(msg.role, isAlert, msg.kind)}<span>${escapeHtml(msg.channel)}</span></span>
          <span class="meta-right"><span class="time-jump">${fmtTime(msg.video_t)}</span></span>
        </div>
        <div class="msg-body">${escapeHtml(msg.text)}</div>
        ${chunkNote}
      `;

      card.addEventListener("click", () => seekTo(msg.video_t));
      frag.appendChild(card);
    }
    els.messagesList.appendChild(frag);
  }

  function renderTools() {
    const data = state.current;
    if (!data) return;

    const all = data.tools || [];
    const filtered = all.filter((tc) => {
      if (state.toolFilter === "snapped") return tc.snapped;
      if (state.toolFilter === "error") return tc.status !== "ok" && tc.status !== "success";
      return true;
    });

    els.toolsCount.textContent = String(filtered.length);
    els.toolsList.innerHTML = "";

    if (!filtered.length) {
      els.toolsList.innerHTML = `<div class="empty-list">No tool calls match this filter in ${data.id}.</div>`;
      return;
    }

    const frag = document.createDocumentFragment();
    for (const tc of filtered) {
      const isErr = tc.status !== "ok" && tc.status !== "success";
      const isSnap = !isErr && tc.snapped;

      const card = document.createElement("article");
      card.className = `event-card${isErr ? " is-error" : isSnap ? " is-snap" : ""}${tc.id === state.activeToolId ? " is-active" : ""}`;
      card.dataset.id = tc.id;

      const tagCls = isErr ? "tool-err" : isSnap ? "tool-snap" : "tool-ok";
      const msTxt = tc.duration_ms !== null && tc.duration_ms !== undefined ? `${tc.duration_ms.toFixed(0)} ms` : "pending";
      const isSlow = (tc.duration_ms || 0) >= 800;

      let summaryHtml = "";
      const summaryText = tc.window_note
        ? (tc.summary ? `${tc.summary} -> ${tc.window_note}` : tc.window_note)
        : tc.summary;
      if (summaryText) {
        summaryHtml = `<div class="tool-summary">${escapeHtml(summaryText)}</div>`;
      }

      let snapHtml = "";
      if (tc.snapped) {
        const coords =
          tc.raw_px !== null && tc.px !== null
            ? `raw (${tc.raw_px}, ${tc.raw_py}) -> (${tc.px}, ${tc.py}) · `
            : "";
        const score = tc.snap_score !== null ? ` · score ${tc.snap_score}` : "";
        snapHtml = `
          <div class="snap-callout">
            <span class="snap-target">UIA SNAP: ${escapeHtml(tc.snapped_to)}</span>
            <span class="snap-delta">${coords}dx=${tc.snap_dx}px dy=${tc.snap_dy}px (${tc.snap_dist}px${score})</span>
          </div>
        `;
      } else if (tc.clicked) {
        snapHtml = `<div class="msg-sub">control: ${escapeHtml(tc.clicked)} · screen (${tc.px}, ${tc.py})</div>`;
      } else if (tc.px !== null && tc.py !== null) {
        snapHtml = `<div class="msg-sub">screen coords (${tc.px}, ${tc.py})</div>`;
      }

      let errHtml = "";
      if (isErr && tc.raw_result) {
        errHtml = `<div class="err-callout">${escapeHtml(tc.raw_result)}</div>`;
      }

      const rawJson = JSON.stringify({ args: tc.args, result: tc.result }, null, 2);

      card.innerHTML = `
        <div class="card-meta">
          <span class="channel-tag ${tagCls}">${buildToolIcon(tc.status, tc.snapped)}<span>${escapeHtml(tc.name)}</span></span>
          <span class="meta-right">
            <span class="ms-badge${isSlow ? " is-slow" : ""}">${msTxt}</span>
            <span class="time-jump">${fmtTime(tc.video_t)}</span>
          </span>
        </div>
        <div class="tool-args">${escapeHtml(formatToolArgs(tc))}</div>
        ${summaryHtml}
        ${snapHtml}
        ${errHtml}
        <details class="json-details">
          <summary>JSON payload</summary>
          <pre class="json-pre">${escapeHtml(rawJson)}</pre>
        </details>
      `;

      card.addEventListener("click", (evt) => {
        if (evt.target.closest("details")) return;
        seekTo(tc.video_t);
      });
      frag.appendChild(card);
    }
    els.toolsList.appendChild(frag);
  }

  function renderMarkers() {
    const data = state.current;
    els.scrubMarkers.innerHTML = "";
    if (!data) return;

    const dur = getEffectiveDuration();
    if (dur <= 0) return;

    const frag = document.createDocumentFragment();
    for (const marker of data.markers || []) {
      const pct = Math.max(0, Math.min(100, (marker.video_t / dur) * 100));
      const dot = document.createElement("button");
      dot.type = "button";
      dot.className = `station-node${marker.kind === "snap" ? " is-snap" : marker.kind === "error" ? " is-error" : ""}`;
      dot.style.left = `${pct}%`;
      dot.setAttribute("aria-label", `${marker.label} at ${fmtTime(marker.video_t)}`);

      dot.addEventListener("mouseenter", () => {
        els.scrubTooltip.textContent = `${fmtTime(marker.video_t)} · ${marker.label}`;
        els.scrubTooltip.style.left = `${pct}%`;
        els.scrubTooltip.classList.remove("hidden");
      });
      dot.addEventListener("mouseleave", () => {
        els.scrubTooltip.classList.add("hidden");
      });
      dot.addEventListener("click", (evt) => {
        evt.stopPropagation();
        seekTo(marker.video_t);
      });
      frag.appendChild(dot);
    }
    els.scrubMarkers.appendChild(frag);
  }

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  async function loadSession(sessionId) {
    const res = await fetch(`/api/sessions/${encodeURIComponent(sessionId)}`);
    if (!res.ok) throw new Error(`Failed to load ${sessionId}`);
    const data = await res.json();
    state.current = data;
    state.activeMsgId = null;
    state.activeToolId = null;

    els.statFrames.textContent = fmtInt(data.frame_count);
    els.statMsgs.textContent = fmtInt(data.message_count);
    els.statTools.textContent = fmtInt(data.tool_count);
    els.statSnaps.textContent = fmtInt(data.snap_count);
    els.statTokens.textContent = fmtInt(data.max_tokens);

    els.video.pause();
    if (data.has_video && data.video_url) {
      els.video.classList.remove("hidden");
      els.videoEmpty.classList.add("hidden");
      els.video.src = data.video_url;
      els.video.load();
      setSpeed(state.speed);
    } else {
      els.video.removeAttribute("src");
      els.video.classList.add("hidden");
      els.videoEmpty.classList.remove("hidden");
      els.videoEmptyText.textContent = `No stream.mp4 recorded in ${sessionId}.`;
    }

    renderMessages();
    renderTools();
    renderMarkers();
    syncPlayhead(0, true);
    updatePlayButton();
  }

  async function init() {
    const res = await fetch("/api/sessions");
    const payload = await res.json();
    state.sessions = payload.sessions || [];

    els.sessionSelect.innerHTML = "";
    if (!state.sessions.length) {
      const opt = document.createElement("option");
      opt.textContent = "No sessions found in logs/";
      els.sessionSelect.appendChild(opt);
      return;
    }

    for (const s of state.sessions) {
      const opt = document.createElement("option");
      opt.value = s.id;
      const vidMark = s.has_video ? "" : " [no video]";
      opt.textContent = `${s.id} · ${fmtTime(s.duration_s)} · ${s.tool_count} tools${vidMark}`;
      els.sessionSelect.appendChild(opt);
    }

    const defaultSession =
      state.sessions.find((s) => s.has_video && (s.tool_count > 0 || s.message_count > 0)) ||
      state.sessions[0];
    els.sessionSelect.value = defaultSession.id;
    await loadSession(defaultSession.id);
  }

  // Event bindings
  els.sessionSelect.addEventListener("change", () => {
    loadSession(els.sessionSelect.value).catch(console.error);
  });

  els.playBtn.addEventListener("click", togglePlay);
  els.video.addEventListener("click", togglePlay);
  els.video.addEventListener("play", updatePlayButton);
  els.video.addEventListener("pause", updatePlayButton);
  els.video.addEventListener("ended", updatePlayButton);
  els.video.addEventListener("loadedmetadata", () => {
    setSpeed(state.speed);
    renderMarkers();
    syncReticleBox();
    syncPlayhead(els.video.currentTime || 0, true);
  });
  els.video.addEventListener("timeupdate", () => {
    if (!state.isScrubbing) {
      syncPlayhead(els.video.currentTime || 0, false);
    }
  });

  window.addEventListener("resize", syncReticleBox);

  els.stepBackBtn.addEventListener("click", () => {
    seekTo((els.video.currentTime || 0) - 5);
  });
  els.stepFwdBtn.addEventListener("click", () => {
    seekTo((els.video.currentTime || 0) + 5);
  });

  els.speedPills.addEventListener("click", (evt) => {
    const btn = evt.target.closest(".speed-pill");
    if (!btn) return;
    setSpeed(Number(btn.dataset.speed));
  });

  els.autofollowBtn.addEventListener("click", () => {
    state.autoFollow = !state.autoFollow;
    els.autofollowBtn.classList.toggle("is-on", state.autoFollow);
    els.autofollowBtn.setAttribute("aria-pressed", String(state.autoFollow));
  });

  els.reticleBtn.addEventListener("click", () => {
    state.showReticle = !state.showReticle;
    els.reticleBtn.classList.toggle("is-on", state.showReticle);
    els.reticleBtn.setAttribute("aria-pressed", String(state.showReticle));
    syncPlayhead(els.video.currentTime || 0, false);
  });

  document.querySelectorAll(".filter-pills").forEach((group) => {
    group.addEventListener("click", (evt) => {
      const pill = evt.target.closest(".filter-pill");
      if (!pill) return;
      for (const b of group.querySelectorAll(".filter-pill")) {
        b.classList.toggle("is-active", b === pill);
      }
      if (group.dataset.filterGroup === "messages") {
        state.msgFilter = pill.dataset.filter;
        renderMessages();
      } else {
        state.toolFilter = pill.dataset.filter;
        renderTools();
      }
    });
  });

  // Smooth scrubber drag
  function scrubFromClientX(clientX) {
    const rect = els.scrubTrack.getBoundingClientRect();
    const frac = Math.max(0, Math.min(1, (clientX - rect.left) / Math.max(1, rect.width)));
    const target = frac * getEffectiveDuration();
    seekTo(target);
  }

  els.scrubTrack.addEventListener("pointerdown", (evt) => {
    if (evt.target.closest(".station-node")) return;
    state.isScrubbing = true;
    els.scrubTrack.setPointerCapture(evt.pointerId);
    scrubFromClientX(evt.clientX);
  });
  els.scrubTrack.addEventListener("pointermove", (evt) => {
    if (state.isScrubbing) {
      scrubFromClientX(evt.clientX);
    }
  });
  els.scrubTrack.addEventListener("pointerup", (evt) => {
    if (state.isScrubbing) {
      state.isScrubbing = false;
      els.scrubTrack.releasePointerCapture(evt.pointerId);
    }
  });

  // Keyboard shortcuts
  window.addEventListener("keydown", (evt) => {
    if (["INPUT", "SELECT", "TEXTAREA"].includes(document.activeElement?.tagName)) return;
    if (evt.code === "Space") {
      evt.preventDefault();
      togglePlay();
    } else if (evt.code === "ArrowLeft") {
      evt.preventDefault();
      seekTo((els.video.currentTime || 0) - 5);
    } else if (evt.code === "ArrowRight") {
      evt.preventDefault();
      seekTo((els.video.currentTime || 0) + 5);
    } else if (evt.key === "[" || evt.key === "<") {
      const idx = Math.max(0, SPEEDS.indexOf(state.speed) - 1);
      setSpeed(SPEEDS[idx]);
    } else if (evt.key === "]" || evt.key === ">") {
      const idx = Math.min(SPEEDS.length - 1, SPEEDS.indexOf(state.speed) + 1);
      setSpeed(SPEEDS[idx]);
    }
  });

  init().catch((err) => {
    console.error(err);
    els.videoEmpty.classList.remove("hidden");
    els.videoEmptyText.textContent = `Error initializing viewer: ${err.message}`;
  });
})();
