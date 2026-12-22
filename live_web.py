"""Premium dark-mode LAN live dashboard server for Free-Drive.

Streams real-time state, thinking/reasoning tokens, conversation feed,
execution timeline, and optional latest captured frame over SSE (`0.0.0.0:<port>`).
Activated via `python main.py --expose` (or `-e`). Zero extra dependencies (stdlib only).
"""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import queue
import socket
import threading
import time
from typing import Any, Callable, Optional
from urllib.parse import urlparse


def get_lan_ip() -> str:
    """Return the primary LAN IPv4 address for this machine (best-effort)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            ip = str(s.getsockname()[0])
            if ip and not ip.startswith("127."):
                return ip
    except Exception:
        pass
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if ip and not ip.startswith("127."):
            return ip
    except Exception:
        pass
    return "127.0.0.1"


def _find_latest_frame(session_dir: str) -> Optional[Path]:
    if not session_dir:
        return None
    base = Path(session_dir)
    if not base.exists():
        return None
    candidates: list[Path] = []
    for sub in ("frames", "sent_frames"):
        d = base / sub
        if d.is_dir():
            for ext in ("*.jpg", "*.jpeg", "*.png"):
                candidates.extend(d.glob(ext))
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_mtime)


_DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
  <meta name="theme-color" content="#07090e" />
  <title>Free-Drive Live</title>
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;600&display=swap" rel="stylesheet" />
  <style>
    :root {
      --bg: #07090e;
      --bg-mesh: radial-gradient(ellipse 80% 50% at 15% -10%, rgba(99, 102, 241, 0.14), transparent 60%),
                 radial-gradient(ellipse 70% 45% at 90% 0%, rgba(6, 182, 212, 0.10), transparent 55%),
                 radial-gradient(ellipse 60% 40% at 50% 100%, rgba(139, 92, 246, 0.08), transparent 60%);
      --card: rgba(15, 20, 32, 0.80);
      --card-elevated: rgba(20, 27, 43, 0.90);
      --border: rgba(255, 255, 255, 0.075);
      --border-strong: rgba(255, 255, 255, 0.13);
      --text: #e8edf5;
      --muted: #93a1b8;
      --dim: #64748b;
      --accent: #818cf8;
      --violet: #a78bfa;
      --cyan: #22d3ee;
      --green: #34d399;
      --amber: #fbbf24;
      --rose: #fb7185;
      --mono: "JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      --sans: "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      --radius: 14px;
    }

    * { box-sizing: border-box; margin: 0; padding: 0; }
    html, body {
      height: 100%;
      background-color: var(--bg);
      background-image: var(--bg-mesh);
      background-attachment: fixed;
      color: var(--text);
      font-family: var(--sans);
      -webkit-font-smoothing: antialiased;
      font-size: 14px;
    }

    ::-webkit-scrollbar { width: 7px; height: 7px; }
    ::-webkit-scrollbar-track { background: transparent; }
    ::-webkit-scrollbar-thumb { background: rgba(148, 163, 184, 0.22); border-radius: 99px; }
    ::-webkit-scrollbar-thumb:hover { background: rgba(148, 163, 184, 0.38); }

    .app {
      min-height: 100vh;
      display: flex;
      flex-direction: column;
      max-width: 1520px;
      margin: 0 auto;
      padding: 12px 16px 18px;
      gap: 12px;
    }

    /* Top Header */
    .topbar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 10px 16px;
      padding: 11px 16px;
      background: var(--card);
      backdrop-filter: blur(18px);
      -webkit-backdrop-filter: blur(18px);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      box-shadow: 0 10px 30px rgba(0, 0, 0, 0.35);
      position: sticky;
      top: 10px;
      z-index: 20;
    }

    .brand {
      display: flex;
      align-items: center;
      gap: 11px;
    }
    .logo {
      width: 30px;
      height: 30px;
      border-radius: 9px;
      background: linear-gradient(135deg, rgba(129,140,248,0.22), rgba(34,211,238,0.18));
      border: 1px solid rgba(129,140,248,0.35);
      display: grid;
      place-items: center;
      flex-shrink: 0;
    }
    .brand-title {
      font-weight: 700;
      font-size: 15px;
      letter-spacing: -0.02em;
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .brand-sub {
      font-size: 11px;
      color: var(--dim);
      font-family: var(--mono);
      margin-top: 1px;
    }

    .live-pill {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 3px 9px;
      border-radius: 99px;
      font-size: 11px;
      font-weight: 600;
      letter-spacing: 0.04em;
      text-transform: uppercase;
      background: rgba(52, 211, 153, 0.12);
      color: var(--green);
      border: 1px solid rgba(52, 211, 153, 0.28);
    }
    .live-pill.working {
      background: rgba(167, 139, 250, 0.14);
      color: var(--violet);
      border-color: rgba(167, 139, 250, 0.35);
    }
    .live-pill.offline {
      background: rgba(251, 113, 133, 0.14);
      color: var(--rose);
      border-color: rgba(251, 113, 133, 0.35);
    }
    .dot {
      width: 7px;
      height: 7px;
      border-radius: 50%;
      background: currentColor;
      box-shadow: 0 0 8px currentColor;
      animation: pulse 1.8s ease-in-out infinite;
    }
    .live-pill.offline .dot { animation: none; opacity: 0.85; }
    @keyframes pulse {
      0%, 100% { transform: scale(1); opacity: 1; }
      50% { transform: scale(0.75); opacity: 0.5; }
    }

    .chip-row {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 6px;
    }
    .chip {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      padding: 4px 10px;
      border-radius: 8px;
      background: rgba(255, 255, 255, 0.04);
      border: 1px solid var(--border);
      font-size: 12px;
      color: var(--muted);
      font-family: var(--mono);
      white-space: nowrap;
    }
    .chip b { color: var(--text); font-weight: 600; }
    .chip.on { border-color: rgba(52, 211, 153, 0.3); color: #a7f3d0; background: rgba(52, 211, 153, 0.08); }
    .chip.warn { border-color: rgba(251, 191, 36, 0.32); color: #fde68a; background: rgba(251, 191, 36, 0.08); }
    .chip.btn { cursor: pointer; transition: all 0.15s ease; }
    .chip.btn:hover { background: rgba(255,255,255,0.09); border-color: var(--border-strong); color: var(--text); }

    /* KPI Strip */
    .kpis {
      display: grid;
      grid-template-columns: repeat(6, minmax(0, 1fr));
      gap: 10px;
    }
    .kpi {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 10px 13px;
      min-width: 0;
      display: flex;
      flex-direction: column;
      gap: 4px;
    }
    .kpi.span-2 { grid-column: span 2; }
    .kpi-label {
      font-size: 10.5px;
      text-transform: uppercase;
      letter-spacing: 0.07em;
      color: var(--dim);
      font-weight: 600;
    }
    .kpi-val {
      font-family: var(--mono);
      font-size: 15px;
      font-weight: 600;
      color: var(--text);
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .kpi-val.small {
      font-family: var(--sans);
      font-size: 13px;
      font-weight: 500;
      color: #cbd5e1;
    }
    .lat-fast { color: var(--green); }
    .lat-mid { color: var(--amber); }
    .lat-slow { color: var(--rose); }

    /* Main Grid */
    .grid {
      display: grid;
      grid-template-columns: minmax(0, 1.08fr) minmax(0, 0.92fr);
      gap: 12px;
      flex: 1;
      min-height: 0;
    }
    .col {
      display: flex;
      flex-direction: column;
      gap: 12px;
      min-width: 0;
      min-height: 0;
    }

    .panel {
      background: var(--card);
      backdrop-filter: blur(16px);
      -webkit-backdrop-filter: blur(16px);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      display: flex;
      flex-direction: column;
      overflow: hidden;
      box-shadow: 0 8px 24px rgba(0, 0, 0, 0.25);
    }
    .panel.grow { flex: 1; min-height: 290px; max-height: 62vh; }
    .panel.feed-panel { min-height: 230px; max-height: 44vh; }
    .panel.timeline-panel { flex: 1; min-height: 420px; max-height: calc(100vh - 205px); }

    .panel-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      padding: 11px 14px;
      border-bottom: 1px solid var(--border);
      background: rgba(255, 255, 255, 0.015);
      flex-shrink: 0;
    }
    .panel-title {
      display: flex;
      align-items: center;
      gap: 8px;
      font-size: 13px;
      font-weight: 600;
      letter-spacing: -0.01em;
    }
    .badge {
      font-family: var(--mono);
      font-size: 10.5px;
      padding: 2px 7px;
      border-radius: 6px;
      background: rgba(255,255,255,0.06);
      color: var(--muted);
      border: 1px solid var(--border);
    }
    .panel-body {
      padding: 12px 14px;
      overflow-y: auto;
      display: flex;
      flex-direction: column;
      gap: 10px;
      flex: 1;
    }

    /* Filter tabs */
    .tabs {
      display: inline-flex;
      gap: 3px;
      background: rgba(0, 0, 0, 0.28);
      padding: 3px;
      border-radius: 8px;
      border: 1px solid var(--border);
    }
    .tab {
      background: transparent;
      border: none;
      color: var(--muted);
      font-size: 11.5px;
      font-weight: 500;
      padding: 3px 9px;
      border-radius: 6px;
      cursor: pointer;
      transition: all 0.14s ease;
    }
    .tab:hover { color: var(--text); }
    .tab.active {
      background: rgba(129, 140, 248, 0.18);
      color: #e0e7ff;
    }

    /* Thought Cards */
    .thought-card {
      background: var(--card-elevated);
      border: 1px solid var(--border);
      border-radius: 11px;
      padding: 11px 13px;
      transition: border-color 0.2s ease, box-shadow 0.2s ease;
    }
    .thought-card.live {
      border-color: rgba(167, 139, 250, 0.50);
      box-shadow: 0 0 0 1px rgba(167, 139, 250, 0.15), 0 8px 24px rgba(139, 92, 246, 0.12);
    }
    .thought-meta {
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 6px;
      margin-bottom: 7px;
      font-size: 11px;
      font-family: var(--mono);
      color: var(--muted);
    }
    .thought-tag {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      color: var(--violet);
      font-weight: 600;
    }
    .thought-text {
      font-family: var(--mono);
      font-size: 12.2px;
      line-height: 1.55;
      color: #d7deeb;
      white-space: pre-wrap;
      word-break: break-word;
    }
    .cursor {
      display: inline-block;
      width: 7px;
      height: 13px;
      background: var(--violet);
      vertical-align: -2px;
      margin-left: 2px;
      animation: blink 0.9s steps(2, start) infinite;
    }
    @keyframes blink { to { opacity: 0; } }

    /* Feed Bubbles */
    .feed-item {
      padding: 9px 12px;
      border-radius: 10px;
      border: 1px solid var(--border);
      background: rgba(255, 255, 255, 0.025);
      display: flex;
      flex-direction: column;
      gap: 4px;
    }
    .feed-item.USER, .feed-item.VOICE {
      border-color: rgba(34, 211, 238, 0.25);
      background: rgba(34, 211, 238, 0.055);
    }
    .feed-item.MODEL {
      border-color: rgba(129, 140, 248, 0.24);
      background: rgba(129, 140, 248, 0.06);
    }
    .feed-item.ERROR {
      border-color: rgba(251, 113, 133, 0.38);
      background: rgba(251, 113, 133, 0.08);
    }
    .feed-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      font-size: 10.5px;
      font-family: var(--mono);
      color: var(--dim);
    }
    .role-pill {
      font-weight: 600;
      letter-spacing: 0.05em;
      text-transform: uppercase;
      color: var(--cyan);
    }
    .feed-item.MODEL .role-pill { color: var(--accent); }
    .feed-item.ERROR .role-pill { color: var(--rose); }
    .feed-item.SYS .role-pill { color: var(--muted); }
    .feed-text {
      font-size: 13.2px;
      line-height: 1.5;
      color: var(--text);
      white-space: pre-wrap;
      word-break: break-word;
    }

    /* Timeline Rows */
    .tl-row {
      display: grid;
      grid-template-columns: 56px 72px 1fr auto;
      gap: 8px;
      align-items: start;
      padding: 8px 10px;
      border-radius: 9px;
      background: rgba(255, 255, 255, 0.02);
      border: 1px solid rgba(255, 255, 255, 0.045);
      font-size: 12.2px;
      line-height: 1.42;
      transition: background 0.14s ease;
    }
    .tl-row:hover { background: rgba(255, 255, 255, 0.045); }
    .tl-row.is-err {
      border-color: rgba(251, 113, 133, 0.30);
      background: rgba(251, 113, 133, 0.055);
    }
    .tl-time {
      font-family: var(--mono);
      font-size: 10.8px;
      color: var(--dim);
      padding-top: 2px;
    }
    .stage {
      font-family: var(--mono);
      font-size: 10.2px;
      font-weight: 700;
      letter-spacing: 0.04em;
      padding: 2px 6px;
      border-radius: 5px;
      text-align: center;
      text-transform: uppercase;
      background: rgba(148, 163, 184, 0.12);
      color: #cbd5e1;
      border: 1px solid rgba(148, 163, 184, 0.22);
    }
    .stage.TOOL { color: var(--amber); background: rgba(251,191,36,0.11); border-color: rgba(251,191,36,0.28); }
    .stage.VERIFY, .stage.FIND, .stage.LIVE_OBS { color: var(--green); background: rgba(52,211,153,0.11); border-color: rgba(52,211,153,0.28); }
    .stage.MODEL, .stage.THOUGHT { color: var(--violet); background: rgba(167,139,250,0.12); border-color: rgba(167,139,250,0.3); }
    .stage.USER, .stage.VOICE { color: var(--cyan); background: rgba(34,211,238,0.12); border-color: rgba(34,211,238,0.28); }
    .stage.WIN { color: #7dd3fc; background: rgba(56,189,248,0.11); border-color: rgba(56,189,248,0.28); }
    .stage.CFG { color: #f0abfc; background: rgba(232,121,249,0.10); border-color: rgba(232,121,249,0.25); }

    .tl-detail {
      color: #dbe3ef;
      word-break: break-word;
      min-width: 0;
    }
    .tl-right {
      display: flex;
      flex-direction: column;
      align-items: flex-end;
      gap: 3px;
      font-family: var(--mono);
      font-size: 10.2px;
      white-space: nowrap;
    }
    .out-pill {
      padding: 1px 6px;
      border-radius: 5px;
      font-weight: 600;
      color: var(--muted);
      background: rgba(255,255,255,0.05);
    }
    .out-pill.OK, .out-pill.PASS, .out-pill.DONE { color: var(--green); background: rgba(52,211,153,0.12); }
    .out-pill.FAIL, .out-pill.ERR, .out-pill.ERROR, .out-pill.ABORT, .out-pill.BLOCKED { color: var(--rose); background: rgba(251,113,133,0.15); }
    .out-pill.WARN, .out-pill.NOT_DONE, .out-pill.CANCEL { color: var(--amber); background: rgba(251,191,36,0.13); }

    /* Optional Frame Preview */
    .frame-img {
      width: 100%;
      border-radius: 9px;
      border: 1px solid var(--border);
      display: block;
      background: #04060a;
    }
    .empty {
      color: var(--dim);
      font-size: 12.5px;
      text-align: center;
      padding: 22px 12px;
    }

    @media (max-width: 1020px) {
      .kpis { grid-template-columns: repeat(3, minmax(0, 1fr)); }
      .kpi.span-2 { grid-column: span 3; }
      .grid { grid-template-columns: 1fr; }
      .panel.grow, .panel.feed-panel, .panel.timeline-panel { max-height: 55vh; }
    }
    @media (max-width: 600px) {
      .app { padding: 8px 10px 14px; }
      .kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .kpi.span-2 { grid-column: span 2; }
      .tl-row { grid-template-columns: 48px 62px 1fr; }
      .tl-right { grid-column: 3; flex-direction: row; justify-content: flex-start; gap: 8px; }
    }
  </style>
</head>
<body>
  <div class="app">
    <header class="topbar">
      <div class="brand">
        <div class="logo" aria-hidden="true">
          <svg width="17" height="17" viewBox="0 0 24 24" fill="none">
            <path d="M4 12h16" stroke="#22d3ee" stroke-width="2" stroke-linecap="round"/>
            <circle cx="8" cy="12" r="3" fill="#0d111a" stroke="#34d399" stroke-width="2"/>
            <circle cx="16" cy="12" r="3" fill="#0d111a" stroke="#a78bfa" stroke-width="2"/>
          </svg>
        </div>
        <div>
          <div class="brand-title">
            Free-Drive Live
            <span id="live-pill" class="live-pill"><span class="dot"></span><span id="live-text">Connecting</span></span>
          </div>
          <div class="brand-sub" id="session-meta">waiting for session…</div>
        </div>
      </div>

      <div class="chip-row">
        <span class="chip">Model <b id="c-model">—</b></span>
        <span class="chip">Effort <b id="c-effort">—</b></span>
        <span class="chip" id="c-verifier-wrap">Gate <b id="c-verifier">—</b></span>
        <span class="chip" id="c-mic-wrap">Mic <b id="c-mic">—</b></span>
        <span class="chip" id="c-tts-wrap">TTS <b id="c-tts">—</b></span>
        <button class="chip btn" id="follow-btn" type="button">Auto-scroll: <b id="follow-val">ON</b></button>
      </div>
    </header>

    <section class="kpis">
      <div class="kpi"><span class="kpi-label">Last TTFT</span><span class="kpi-val" id="k-ttft">—</span></div>
      <div class="kpi"><span class="kpi-label">Last Total</span><span class="kpi-val" id="k-total">—</span></div>
      <div class="kpi"><span class="kpi-label">Last Step</span><span class="kpi-val" id="k-step">—</span></div>
      <div class="kpi"><span class="kpi-label">Last Tokens</span><span class="kpi-val" id="k-tokens">—</span></div>
      <div class="kpi span-2"><span class="kpi-label">Active Window</span><span class="kpi-val small" id="k-window">—</span></div>
    </section>

    <section class="kpis" style="grid-template-columns: 1.4fr 1fr;">
      <div class="kpi"><span class="kpi-label">Active Goal</span><span class="kpi-val small" id="k-goal">—</span></div>
      <div class="kpi"><span class="kpi-label">Last Verification / Decider</span><span class="kpi-val small" id="k-verify">—</span></div>
    </section>

    <main class="grid">
      <div class="col">
        <section class="panel grow">
          <div class="panel-head">
            <div class="panel-title">
              <svg width="15" height="15" viewBox="0 0 24 24" fill="none"><path d="M12 3a6 6 0 0 0-3.5 10.9c.7.5 1 1.3 1 2.1v1h5v-1c0-.8.3-1.6 1-2.1A6 6 0 0 0 12 3Z" stroke="#a78bfa" stroke-width="1.9" stroke-linejoin="round"/><path d="M10 21h4" stroke="#a78bfa" stroke-width="1.9" stroke-linecap="round"/></svg>
              Live Thinking & Reasoning
              <span class="badge" id="thought-count">0</span>
            </div>
            <span class="badge" id="status-badge">Ready</span>
          </div>
          <div class="panel-body" id="thoughts-body">
            <div class="empty">Waiting for model thoughts…</div>
          </div>
        </section>

        <section class="panel feed-panel">
          <div class="panel-head">
            <div class="panel-title">
              <svg width="15" height="15" viewBox="0 0 24 24" fill="none"><path d="M4 5h16v11H8l-4 4V5Z" stroke="#22d3ee" stroke-width="1.9" stroke-linejoin="round"/></svg>
              Conversation & Output Feed
              <span class="badge" id="feed-count">0</span>
            </div>
            <span class="badge" id="voice-interim" style="display:none;color:#22d3ee;"></span>
          </div>
          <div class="panel-body" id="feed-body">
            <div class="empty">No messages yet.</div>
          </div>
        </section>
      </div>

      <div class="col">
        <section class="panel timeline-panel">
          <div class="panel-head">
            <div class="panel-title">
              <svg width="15" height="15" viewBox="0 0 24 24" fill="none"><path d="M4 7h16M4 12h10M4 17h13" stroke="#fbbf24" stroke-width="1.9" stroke-linecap="round"/></svg>
              Execution Timeline
              <span class="badge" id="tl-count">0</span>
            </div>
            <div class="tabs" id="tl-tabs">
              <button class="tab active" data-filter="all" type="button">All</button>
              <button class="tab" data-filter="tools" type="button">Tools</button>
              <button class="tab" data-filter="verify" type="button">Verify</button>
              <button class="tab" data-filter="errors" type="button">Errors</button>
            </div>
          </div>
          <div class="panel-body" id="tl-body">
            <div class="empty">No events yet.</div>
          </div>
        </section>

        <section class="panel">
          <div class="panel-head">
            <div class="panel-title">
              <svg width="15" height="15" viewBox="0 0 24 24" fill="none"><rect x="3" y="5" width="18" height="14" rx="2" stroke="#34d399" stroke-width="1.8"/><circle cx="12" cy="12" r="2.5" stroke="#34d399" stroke-width="1.8"/></svg>
              Latest Captured Frame
            </div>
            <button class="chip btn" id="frame-btn" type="button">Preview: <b id="frame-val">OFF</b></button>
          </div>
          <div class="panel-body" id="frame-wrap" style="display:none;padding:10px;">
            <img id="frame-img" class="frame-img" alt="Latest frame" />
          </div>
        </section>
      </div>
    </main>
  </div>

  <script>
    const $ = (id) => document.getElementById(id);
    let autoFollow = true;
    let tlFilter = "all";
    let frameTimer = null;
    let latestState = null;

    function fmtMs(ms) {
      if (ms === null || ms === undefined || Number.isNaN(Number(ms))) return "—";
      const n = Number(ms);
      return n >= 1000 ? `${(n / 1000).toFixed(2)}s` : `${Math.round(n)}ms`;
    }
    function latClass(ms) {
      if (ms === null || ms === undefined) return "";
      const n = Number(ms);
      if (n >= 2500) return "lat-slow";
      if (n >= 900) return "lat-mid";
      return "lat-fast";
    }
    function esc(s) {
      return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
    }
    function setKpiLat(el, ms) {
      el.textContent = fmtMs(ms);
      el.className = "kpi-val " + latClass(ms);
    }

    function fmtModel(name) {
      const s = String(name || "").trim();
      if (!s || s === "—" || /\([A-Za-z0-9]+\)\s*$/.test(s)) return s || "—";
      const low = s.toLowerCase();
      if (low.includes("deepseek-v4.1-flash:free")) return `${s} (TH)`;
      if (low.includes("1214-free") || low.includes("glm-5.3-flash-free")) return `${s} (Orca)`;
      if (low.includes("pplx") || (low.includes(":free") && low.includes("/"))) return `${s} (OR)`;
      if (low.includes("qwen3.8-27b") || low.includes("gpt-oss")) return `${s} (Groq)`;
      if (low.includes("subq") || low.includes("snap")) return `${s} (SubQ)`;
      if (low.includes("gemini")) return `${s} (Gem)`;
      if (low.includes("nemotron") || low.includes("inkling") || low.includes("minimax") || low.includes("qwen4")) return `${s} (NIM)`;
      return s;
    }

    function render(data) {
      latestState = data;
      const st = data.state || {};
      const statusText = String(st.status || "Ready");
      $("status-badge").textContent = statusText;
      const pill = $("live-pill");
      const isWorking = /work|think|plan|run|listen|speak/i.test(statusText);
      pill.className = "live-pill" + (isWorking ? " working" : "");
      $("live-text").textContent = isWorking ? statusText : "Live";

      $("c-model").textContent = fmtModel(st.model || st.backend || "—");
      $("c-effort").textContent = st.effort || "—";
      $("c-verifier").textContent = st.verifier_enabled ? "ON" : "OFF";
      $("c-verifier-wrap").className = "chip " + (st.verifier_enabled ? "on" : "");
      $("c-mic").textContent = st.mic_muted ? "MUTED" : "LIVE";
      $("c-mic-wrap").className = "chip " + (st.mic_muted ? "" : "on");
      const ttsOn = st.tts_enabled !== false;
      $("c-tts").textContent = ttsOn ? (st.tts_voice || "ON") : "OFF";
      $("c-tts-wrap").className = "chip " + (ttsOn ? "on" : "");

      const sess = st.session_dir ? st.session_dir.split(/[\\/]/).pop() : "live";
      $("session-meta").textContent = `${sess} · uptime ${Math.floor(data.uptime_s || 0)}s`;

      setKpiLat($("k-ttft"), st.last_ttft_ms);
      setKpiLat($("k-total"), st.last_total_ms);
      setKpiLat($("k-step"), st.last_step_ms);
      $("k-tokens").textContent = st.last_tokens ? Number(st.last_tokens).toLocaleString() : "—";
      $("k-window").textContent = st.active_window || "—";
      $("k-goal").textContent = st.active_goal || "—";
      $("k-verify").textContent = st.last_verify || "—";

      const interim = (st.voice_interim || "").trim();
      const ivEl = $("voice-interim");
      if (interim) {
        ivEl.style.display = "inline-block";
        ivEl.textContent = "Listening: " + interim;
      } else {
        ivEl.style.display = "none";
      }

      // Thoughts (newest first so live card is always visible, or scroll bottom)
      const thoughts = data.thoughts || [];
      $("thought-count").textContent = String(thoughts.length);
      const tBody = $("thoughts-body");
      if (!thoughts.length) {
        tBody.innerHTML = '<div class="empty">Waiting for model thoughts…</div>';
      } else {
        tBody.innerHTML = [...thoughts].reverse().map((tb) => {
          const liveCls = tb.complete ? "" : " live";
          const cur = tb.complete ? "" : '<span class="cursor"></span>';
          const lat = [];
          if (tb.ttft_ms != null) lat.push(`TTFT ${fmtMs(tb.ttft_ms)}`);
          if (tb.total_ms != null) lat.push(`Total ${fmtMs(tb.total_ms)}`);
          return `<div class="thought-card${liveCls}">
            <div class="thought-meta">
              <span class="thought-tag">${tb.complete ? "THOUGHT" : "THINKING…"} · ${esc(fmtModel(tb.model || "model"))} (${esc(tb.effort || "—")})</span>
              <span>${esc(tb.ts)}${lat.length ? " · " + lat.join(" · ") : ""}</span>
            </div>
            <div class="thought-text">${esc(tb.text || (tb.complete ? "(no reasoning tokens emitted)" : ""))}${cur}</div>
          </div>`;
        }).join("");
      }

      // Feed
      const feed = data.feed || [];
      $("feed-count").textContent = String(feed.length);
      const fBody = $("feed-body");
      if (!feed.length) {
        fBody.innerHTML = '<div class="empty">No messages yet.</div>';
      } else {
        fBody.innerHTML = feed.map((it) => `
          <div class="feed-item ${esc(it.role)}">
            <div class="feed-head">
              <span class="role-pill">${esc(it.role)}</span>
              <span>${esc(it.ts)}${it.meta ? " · " + esc(it.meta) : ""}</span>
            </div>
            <div class="feed-text">${esc(it.text)}</div>
          </div>
        `).join("");
        if (autoFollow) fBody.scrollTop = fBody.scrollHeight;
      }

      // Timeline
      const rawTl = data.timeline || [];
      const tl = rawTl.filter((e) => {
        const stg = (e.stage || "").toUpperCase();
        const out = (e.outcome || "").toUpperCase();
        if (tlFilter === "tools") return stg === "TOOL" || stg === "WIN";
        if (tlFilter === "verify") return stg === "VERIFY" || stg === "FIND" || stg === "LIVE_OBS" || stg === "TRIAGE";
        if (tlFilter === "errors") return /FAIL|ERR|ERROR|ABORT|BLOCKED|WARN/.test(out);
        return true;
      });
      $("tl-count").textContent = String(tl.length);
      const tlBody = $("tl-body");
      if (!tl.length) {
        tlBody.innerHTML = '<div class="empty">No matching events.</div>';
      } else {
        tlBody.innerHTML = tl.map((e) => {
          const out = (e.outcome || "INFO").toUpperCase();
          const isErr = /FAIL|ERR|ERROR|ABORT|BLOCKED/.test(out);
          return `<div class="tl-row${isErr ? " is-err" : ""}">
            <div class="tl-time">${esc(e.ts)}</div>
            <div class="stage ${esc(e.stage)}">${esc(e.stage)}</div>
            <div class="tl-detail">${esc(e.detail)}</div>
            <div class="tl-right">
              <span class="out-pill ${esc(out)}">${esc(out)}</span>
              ${e.latency_ms != null ? `<span class="${latClass(e.latency_ms)}">${fmtMs(e.latency_ms)}</span>` : ""}
            </div>
          </div>`;
        }).join("");
        if (autoFollow) tlBody.scrollTop = tlBody.scrollHeight;
      }
    }

    $("follow-btn").addEventListener("click", () => {
      autoFollow = !autoFollow;
      $("follow-val").textContent = autoFollow ? "ON" : "OFF";
    });

    $("tl-tabs").addEventListener("click", (ev) => {
      const btn = ev.target.closest(".tab");
      if (!btn) return;
      tlFilter = btn.dataset.filter;
      document.querySelectorAll("#tl-tabs .tab").forEach((b) => b.classList.toggle("active", b === btn));
      if (latestState) render(latestState);
    });

    function refreshFrame() {
      $("frame-img").src = "/api/latest_frame?t=" + Date.now();
    }
    $("frame-btn").addEventListener("click", () => {
      const on = $("frame-wrap").style.display === "none";
      $("frame-wrap").style.display = on ? "block" : "none";
      $("frame-val").textContent = on ? "ON" : "OFF";
      if (on) {
        refreshFrame();
        frameTimer = setInterval(refreshFrame, 1200);
      } else if (frameTimer) {
        clearInterval(frameTimer);
        frameTimer = null;
      }
    });

    let es = null;
    function connect() {
      if (es) es.close();
      es = new EventSource("/events");
      es.onmessage = (ev) => {
        try {
          render(JSON.parse(ev.data));
        } catch (err) {}
      };
      es.onerror = () => {
        const pill = $("live-pill");
        pill.className = "live-pill offline";
        $("live-text").textContent = "Reconnecting";
      };
    }
    connect();
  </script>
</body>
</html>
"""


class LiveWebServer:
    """Thread-safe LAN HTTP + SSE server mirroring a `TerminalTUI` snapshot live."""

    def __init__(
        self,
        snapshot_fn: Callable[[], dict[str, Any]],
        host: str = "0.0.0.0",
        port: int = 8765,
    ) -> None:
        self._snapshot_fn = snapshot_fn
        self._host = host
        self._requested_port = int(port)
        self.port = self._requested_port
        self.lan_ip = get_lan_ip()
        self._server: Optional[ThreadingHTTPServer] = None
        self._http_thread: Optional[threading.Thread] = None
        self._pub_thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._dirty = threading.Event()
        self._clients_lock = threading.Lock()
        self._clients: list[queue.Queue[str]] = []

    @property
    def local_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def lan_url(self) -> str:
        return f"http://{self.lan_ip}:{self.port}"

    def notify(self) -> None:
        """Called by TerminalTUI whenever state/thoughts/feed/timeline changes."""
        self._dirty.set()

    def _encode_snapshot(self) -> str:
        return json.dumps(self._snapshot_fn(), ensure_ascii=False, default=str)

    def _broadcast(self, payload: str) -> None:
        with self._clients_lock:
            dead: list[queue.Queue[str]] = []
            for q in self._clients:
                try:
                    # Drop stale frame if client is slow so UI always stays fresh
                    while q.full():
                        try:
                            q.get_nowait()
                        except queue.Empty:
                            break
                    q.put_nowait(payload)
                except Exception:
                    dead.append(q)
            for q in dead:
                try:
                    self._clients.remove(q)
                except ValueError:
                    pass

    def _publisher_loop(self) -> None:
        while not self._stop.is_set():
            triggered = self._dirty.wait(timeout=1.0)
            if self._stop.is_set():
                break
            if triggered:
                # Coalesce rapid token deltas (~18 Hz) for silky mobile/LAN streaming
                time.sleep(0.055)
                self._dirty.clear()
            with self._clients_lock:
                has_clients = bool(self._clients)
            if not has_clients:
                continue
            try:
                self._broadcast(self._encode_snapshot())
            except Exception:
                pass

    def _make_handler(self):
        srv = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return  # Keep terminal TUI clean

            def _send_bytes(self, status: int, content_type: str, data: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                path = urlparse(self.path).path
                if path in ("/", "/index.html"):
                    self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", _DASHBOARD_HTML.encode("utf-8"))
                    return
                if path == "/api/state":
                    data = srv._encode_snapshot().encode("utf-8")
                    self._send_bytes(HTTPStatus.OK, "application/json; charset=utf-8", data)
                    return
                if path == "/api/latest_frame":
                    snap = srv._snapshot_fn()
                    sess_dir = str((snap.get("state") or {}).get("session_dir") or "")
                    fp = _find_latest_frame(sess_dir)
                    if fp is None or not fp.exists():
                        self._send_bytes(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"No frame yet")
                        return
                    ctype = "image/png" if fp.suffix.lower() == ".png" else "image/jpeg"
                    try:
                        self._send_bytes(HTTPStatus.OK, ctype, fp.read_bytes())
                    except Exception:
                        self._send_bytes(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"Frame read error")
                    return
                if path == "/events":
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "keep-alive")
                    self.send_header("X-Accel-Buffering", "no")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()

                    q: queue.Queue[str] = queue.Queue(maxsize=4)
                    with srv._clients_lock:
                        srv._clients.append(q)
                    try:
                        # Push immediate initial snapshot
                        init_msg = f"data: {srv._encode_snapshot()}\n\n".encode("utf-8")
                        self.wfile.write(init_msg)
                        self.wfile.flush()
                        while not srv._stop.is_set():
                            try:
                                payload = q.get(timeout=12.0)
                                self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                            except queue.Empty:
                                self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                        pass
                    finally:
                        with srv._clients_lock:
                            try:
                                srv._clients.remove(q)
                            except ValueError:
                                pass
                    return
                self._send_bytes(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"Not found")

        return _Handler

    def start(self) -> tuple[str, str]:
        """Bind `0.0.0.0:<port>` (auto-incrementing if occupied) and return `(local_url, lan_url)`."""
        self._stop.clear()
        last_err: Optional[Exception] = None
        for candidate in range(self._requested_port, self._requested_port + 15):
            try:
                self._server = ThreadingHTTPServer((self._host, candidate), self._make_handler())
                self._server.daemon_threads = True
                self.port = candidate
                break
            except OSError as exc:
                last_err = exc
        if self._server is None:
            raise RuntimeError(f"Could not bind live viewer port near {self._requested_port}: {last_err}")

        self._http_thread = threading.Thread(target=self._server.serve_forever, daemon=True, name="live-web-http")
        self._http_thread.start()
        self._pub_thread = threading.Thread(target=self._publisher_loop, daemon=True, name="live-web-pub")
        self._pub_thread.start()
        return self.local_url, self.lan_url

    def stop(self) -> None:
        self._stop.set()
        self._dirty.set()
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None
        if self._http_thread and self._http_thread.is_alive():
            self._http_thread.join(timeout=1.5)
        if self._pub_thread and self._pub_thread.is_alive():
            self._pub_thread.join(timeout=1.0)
