"""Live Rich terminal dashboard (TUI) for Free-Drive.

Shows everything the assistant is thinking, doing, verifying, and measuring
in real time inside the terminal window where `main.py` is launched, without
blocking the WinForms/WebView2 STA UI thread.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime
import sys
import threading
import time
from typing import Any, Callable, Optional

from rich import box
from rich.console import Console, Group
from rich.layout import Layout
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

if sys.platform == "win32":
    import msvcrt
else:  # pragma: no cover
    msvcrt = None  # type: ignore[assignment]


@dataclass
class TimelineEntry:
    ts: str
    rel_s: float
    stage: str
    detail: str
    outcome: str = "INFO"
    latency_ms: Optional[float] = None


@dataclass
class ThoughtBlock:
    ts: str
    model: str
    effort: str
    text: str = ""
    ttft_ms: Optional[float] = None
    total_ms: Optional[float] = None
    complete: bool = False


@dataclass
class FeedItem:
    ts: str
    role: str
    text: str
    meta: str = ""


def _fmt_ms(ms: Optional[float]) -> Text:
    if ms is None:
        return Text("—", style="dim")
    if ms >= 2500.0:
        style = "bold red"
    elif ms >= 900.0:
        style = "yellow"
    else:
        style = "green"
    if ms >= 1000.0:
        return Text(f"{ms / 1000.0:.2f}s", style=style)
    return Text(f"{ms:.0f}ms", style=style)


def _outcome_text(outcome: str) -> Text:
    norm = (outcome or "INFO").upper()
    styles = {
        "OK": "bold green",
        "PASS": "bold green",
        "DONE": "bold green",
        "FAIL": "bold red",
        "ERR": "bold red",
        "ERROR": "bold red",
        "ABORT": "bold red",
        "BLOCKED": "bold red",
        "NOT_DONE": "bold yellow",
        "WARN": "yellow",
        "CANCEL": "yellow",
        "SKIP": "dim",
        "RUN": "bold cyan",
        "THINK": "magenta",
        "INFO": "cyan",
    }
    return Text(norm, style=styles.get(norm, "white"))


def _stage_text(stage: str) -> Text:
    norm = (stage or "SYS").upper()
    styles = {
        "USER": "bold bright_white",
        "VOICE": "bright_blue",
        "MODEL": "bold cyan",
        "THOUGHT": "bold magenta",
        "TOOL": "bold yellow",
        "VERIFY": "bold green",
        "UIA": "blue",
        "FRAME": "dim cyan",
        "WIN": "bright_cyan",
        "CFG": "bright_magenta",
        "SYS": "dim white",
    }
    return Text(norm, style=styles.get(norm, "white"))


class TerminalTUI:
    """Thread-safe Rich live dashboard + terminal shortcut handler."""

    def __init__(
        self,
        on_shortcut: Optional[Callable[[str], None]] = None,
        session_dir: str = "",
        max_timeline: int = 120,
        max_thoughts: int = 8,
        max_feed: int = 40,
    ) -> None:
        self._on_shortcut = on_shortcut
        self._lock = threading.RLock()
        self._t0 = time.monotonic()
        self._dirty = threading.Event()
        self._stop_event = threading.Event()
        self._render_thread: Optional[threading.Thread] = None
        self._key_thread: Optional[threading.Thread] = None
        self._console = Console()
        self._tty = bool(getattr(sys.stdout, "isatty", lambda: False)())

        self._state: dict[str, Any] = {
            "backend": "qwen",
            "model": "",
            "effort": "MINIMAL",
            "verifier_enabled": True,
            "mode": "computer_use",
            "mic_muted": True,
            "pointer_locked": False,
            "status": "Ready",
            "active_window": "—",
            "last_ttft_ms": None,
            "last_total_ms": None,
            "last_step_ms": None,
            "last_tokens": None,
            "quota_info": "",
            "last_verify": "—",
            "active_goal": "—",
            "uia_stats": "—",
            "frame_stats": "—",
            "voice_interim": "",
            "session_dir": session_dir,
        }

        self._timeline: deque[TimelineEntry] = deque(maxlen=max_timeline)
        self._thoughts: deque[ThoughtBlock] = deque(maxlen=max_thoughts)
        self._feed: deque[FeedItem] = deque(maxlen=max_feed)
        self._streaming_reply: Optional[FeedItem] = None
        self._listeners: list[Callable[[], None]] = []

    def attach_listener(self, fn: Callable[[], None]) -> None:
        """Register a lightweight callback notified whenever TUI state changes."""
        with self._lock:
            if fn not in self._listeners:
                self._listeners.append(fn)

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of live state, thoughts, feed, and timeline."""
        with self._lock:
            return {
                "uptime_s": round(self._rel_s(), 1),
                "state": dict(self._state),
                "thoughts": [
                    {
                        "ts": tb.ts,
                        "model": tb.model,
                        "effort": tb.effort,
                        "text": tb.text,
                        "ttft_ms": tb.ttft_ms,
                        "total_ms": tb.total_ms,
                        "complete": tb.complete,
                    }
                    for tb in self._thoughts
                ],
                "feed": [
                    {"ts": it.ts, "role": it.role, "text": it.text, "meta": it.meta}
                    for it in self._feed
                ],
                "timeline": [
                    {
                        "ts": e.ts,
                        "rel_s": round(e.rel_s, 2),
                        "stage": e.stage,
                        "detail": e.detail,
                        "outcome": e.outcome,
                        "latency_ms": e.latency_ms,
                    }
                    for e in self._timeline
                ],
            }

    @staticmethod
    def _now_ts() -> str:
        return datetime.now().strftime("%H:%M:%S")

    def _rel_s(self) -> float:
        return time.monotonic() - self._t0

    def _touch(self) -> None:
        self._dirty.set()
        for fn in list(self._listeners):
            try:
                fn()
            except Exception:
                pass

    def start(self) -> None:
        self._stop_event.clear()
        if not self._tty:
            return
        if self._render_thread is None or not self._render_thread.is_alive():
            self._render_thread = threading.Thread(
                target=self._live_loop, daemon=True, name="terminal-tui"
            )
            self._render_thread.start()
        if (
            sys.platform == "win32"
            and msvcrt is not None
            and getattr(sys.stdin, "isatty", lambda: False)()
            and (self._key_thread is None or not self._key_thread.is_alive())
        ):
            self._key_thread = threading.Thread(
                target=self._key_loop, daemon=True, name="terminal-tui-keys"
            )
            self._key_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._dirty.set()
        if self._render_thread and self._render_thread.is_alive():
            self._render_thread.join(timeout=1.5)
        if self._key_thread and self._key_thread.is_alive():
            self._key_thread.join(timeout=0.5)

    # ------------------------------------------------------------------
    # Thread-safe telemetry updates
    # ------------------------------------------------------------------

    def update_state(self, **patch: Any) -> None:
        with self._lock:
            self._state.update(patch)
        self._touch()

    def add_timeline(
        self,
        stage: str,
        detail: str,
        outcome: str = "INFO",
        latency_ms: Optional[float] = None,
    ) -> None:
        entry = TimelineEntry(
            ts=self._now_ts(),
            rel_s=self._rel_s(),
            stage=stage.upper(),
            detail=detail.replace("\r", " ").replace("\n", " ").strip(),
            outcome=outcome.upper(),
            latency_ms=latency_ms,
        )
        with self._lock:
            self._timeline.append(entry)
        if not self._tty:
            lat = f" [{latency_ms:.0f}ms]" if latency_ms is not None else ""
            print(f"[{entry.ts}] {entry.stage:<7} {entry.outcome:<8}{lat} {entry.detail}", flush=True)
        self._touch()

    def begin_thought(self, model: str = "", effort: str = "") -> None:
        with self._lock:
            cur_model = model or str(self._state.get("model") or self._state.get("backend") or "")
            cur_eff = effort or str(self._state.get("effort") or "MINIMAL")
            if self._thoughts and not self._thoughts[-1].complete and not self._thoughts[-1].text:
                self._thoughts[-1].model = cur_model
                self._thoughts[-1].effort = cur_eff
            else:
                self._thoughts.append(ThoughtBlock(ts=self._now_ts(), model=cur_model, effort=cur_eff))
        self._touch()

    def append_thought(self, chunk: str, model: str = "", effort: str = "") -> None:
        if not chunk:
            return
        with self._lock:
            if not self._thoughts or self._thoughts[-1].complete:
                self.begin_thought(model=model, effort=effort)
            self._thoughts[-1].text += chunk
            # Keep single thought block bounded so Rich wraps cleanly
            if len(self._thoughts[-1].text) > 6000:
                self._thoughts[-1].text = "…" + self._thoughts[-1].text[-5500:]
        self._touch()

    def finish_thought(
        self,
        ttft_ms: Optional[float] = None,
        total_ms: Optional[float] = None,
        fallback_note: str = "",
    ) -> None:
        with self._lock:
            if self._thoughts:
                tb = self._thoughts[-1]
                tb.complete = True
                if ttft_ms is not None:
                    tb.ttft_ms = ttft_ms
                if total_ms is not None:
                    tb.total_ms = total_ms
                if not tb.text.strip() and fallback_note:
                    tb.text = fallback_note
        self._touch()

    def append_reply(self, chunk: str, role: str = "MODEL", meta: str = "") -> None:
        if not chunk:
            return
        with self._lock:
            if self._streaming_reply is None or self._streaming_reply.role != role:
                self._streaming_reply = FeedItem(
                    ts=self._now_ts(), role=role, text=chunk, meta=meta
                )
                self._feed.append(self._streaming_reply)
            else:
                self._streaming_reply.text += chunk
                if meta:
                    self._streaming_reply.meta = meta
        self._touch()

    def finish_reply(self, meta: str = "") -> None:
        with self._lock:
            if self._streaming_reply is not None and meta:
                self._streaming_reply.meta = meta
            self._streaming_reply = None
        self._touch()

    def add_feed(self, role: str, text: str, meta: str = "") -> None:
        clean = text.replace("\r", " ").strip()
        if not clean:
            return
        with self._lock:
            self._streaming_reply = None
            self._feed.append(FeedItem(ts=self._now_ts(), role=role, text=clean, meta=meta))
        self._touch()

    def clear(self) -> None:
        with self._lock:
            self._timeline.clear()
            self._thoughts.clear()
            self._feed.clear()
            self._streaming_reply = None
        self.add_timeline("SYS", "Cleared TUI panels", outcome="INFO")

    # ------------------------------------------------------------------
    # Unified telemetry hook consumed by engines & main
    # ------------------------------------------------------------------

    def handle_telemetry(self, event: dict[str, Any]) -> None:
        etype = str(event.get("type", ""))
        if not etype:
            return

        if etype == "state":
            patch = {k: v for k, v in event.items() if k != "type"}
            self.update_state(**patch)
            return

        if etype == "thought_begin":
            self.begin_thought(
                model=str(event.get("model", "")),
                effort=str(event.get("effort", "")),
            )
            return

        if etype == "thought_delta":
            self.append_thought(
                str(event.get("text", "")),
                model=str(event.get("model", "")),
                effort=str(event.get("effort", "")),
            )
            return

        if etype == "thought_end":
            self.finish_thought(
                ttft_ms=event.get("ttft_ms"),
                total_ms=event.get("total_ms"),
                fallback_note=str(event.get("note", "")),
            )
            return

        if etype == "reply_delta":
            self.append_reply(
                str(event.get("text", "")),
                role=str(event.get("role", "MODEL")),
                meta=str(event.get("meta", "")),
            )
            return

        if etype == "reply_end":
            self.finish_reply(meta=str(event.get("meta", "")))
            return

        if etype == "feed":
            self.add_feed(
                role=str(event.get("role", "SYS")),
                text=str(event.get("text", "")),
                meta=str(event.get("meta", "")),
            )
            return

        if etype == "timeline":
            self.add_timeline(
                stage=str(event.get("stage", "SYS")),
                detail=str(event.get("detail", "")),
                outcome=str(event.get("outcome", "INFO")),
                latency_ms=event.get("latency_ms"),
            )
            return

    # ------------------------------------------------------------------
    # Rendering
    # ------------------------------------------------------------------

    def _build_header(self, st: dict[str, Any]) -> Panel:
        line1 = Text(no_wrap=True, overflow="ellipsis")
        line1.append(" FREE-DRIVE ", style="bold black on bright_cyan")
        line1.append(" Model: ", style="dim")
        line1.append(str(st.get("model") or st.get("backend") or "—"), style="bold white")
        line1.append("  Effort: ", style="dim")
        eff = str(st.get("effort") or "MINIMAL").upper()
        eff_style = {
            "MINIMAL": "bold green",
            "LOW": "bold cyan",
            "MEDIUM": "bold yellow",
            "HIGH": "bold magenta",
        }.get(eff, "bold white")
        line1.append(eff, style=eff_style)

        line1.append("  Verifier: ", style="dim")
        if st.get('backend') == 'gemini':
            line1.append('Task ledger', style='bold green')
        elif st.get("verifier_enabled", True):
            line1.append("ON (dec-2)", style="bold green")
        else:
            line1.append("OFF", style="bold red")

        if st.get("backend") == "qwen":
            line1.append("  Mode: ", style="dim")
            line1.append(str(st.get("mode", "computer_use")), style="cyan")

        line1.append("  Mic: ", style="dim")
        line1.append("MUTED" if st.get("mic_muted", True) else "LIVE", style="dim" if st.get("mic_muted", True) else "bold green")
        line1.append("  TTS: ", style="dim")
        tts_on = bool(st.get("tts_enabled", True))
        tts_voice = str(st.get("tts_voice") or "Koda")
        line1.append(f"ON ({tts_voice})" if tts_on else "OFF", style="bold green" if tts_on else "dim red")
        if st.get("pointer_locked"):
            line1.append("  PTR LOCKED", style="bold yellow")

        line2 = Text(no_wrap=True, overflow="ellipsis")
        line2.append(" Status: ", style="dim")
        status = str(st.get("status") or "Ready")
        st_style = "bold yellow" if status.lower() in ("thinking", "reconnecting", "working") else (
            "bold green" if status.lower() in ("ready", "live") else "cyan"
        )
        line2.append(status, style=st_style)

        line2.append("  Win: ", style="dim")
        win = str(st.get("active_window") or "—")
        if len(win) > 36:
            win = win[:35] + "…"
        line2.append(win, style="white")
        line2.append(f"  Verify: {st.get('last_verify', '—')}", style="dim")

        line3 = Text(no_wrap=True, overflow="ellipsis")
        line3.append(" TTFT: ", style="dim")
        line3.append_text(_fmt_ms(st.get("last_ttft_ms")))
        line3.append("   LLM: ", style="dim")
        line3.append_text(_fmt_ms(st.get("last_total_ms")))
        line3.append("   Tool: ", style="dim")
        line3.append_text(_fmt_ms(st.get("last_step_ms")))
        if st.get("last_tokens") is not None:
            line3.append(f"   Tok: {st['last_tokens']}", style="dim")
        if st.get("quota_info"):
            line3.append(f"   Quota: {st['quota_info']}", style="cyan")

        return Panel(Group(line1, line2, line3), box=box.ROUNDED, border_style="cyan", padding=(0, 1))

    def _build_timeline_panel(self, entries: list[TimelineEntry], max_rows: int) -> Panel:
        tbl = Table(
            box=box.SIMPLE,
            expand=True,
            pad_edge=False,
            show_header=True,
            header_style="bold dim",
        )
        tbl.add_column("Time", width=8, no_wrap=True, style="dim")
        tbl.add_column("Stage", width=7, no_wrap=True)
        tbl.add_column("Action / System Detail", ratio=1, overflow="ellipsis")
        tbl.add_column("Result", width=8, no_wrap=True)
        tbl.add_column("Lat", width=7, justify="right", no_wrap=True)

        visible = entries[-max(5, max_rows):]
        for ev in visible:
            tbl.add_row(
                ev.ts,
                _stage_text(ev.stage),
                Text(ev.detail, style="red" if ev.outcome in ("FAIL", "ERR", "ERROR", "ABORT") else "white"),
                _outcome_text(ev.outcome),
                _fmt_ms(ev.latency_ms),
            )
        if not visible:
            tbl.add_row("—", Text("SYS", style="dim"), Text("Waiting for events...", style="dim"), Text("INFO", style="dim"), Text("—", style="dim"))

        return Panel(
            tbl,
            title=f"[bold white]Execution & System Timeline[/] [dim]({len(entries)} events)[/]",
            border_style="bright_blue",
            box=box.ROUNDED,
            padding=(0, 1),
        )

    def _build_thoughts_panel(self, thoughts: list[ThoughtBlock], effort: str) -> Panel:
        parts: list[Any] = []
        recent = thoughts[-3:]
        if not recent:
            msg = (
                "Thinking effort is locked to MINIMAL for lowest latency."
                if effort == "MINIMAL"
                else "No model thoughts emitted for the latest turn yet."
            )
            parts.append(Text(msg, style="dim"))
        else:
            for idx, tb in enumerate(recent):
                hdr = Text()
                hdr.append(f"[{tb.ts}] ", style="dim")
                hdr.append(tb.model or "model", style="bold magenta")
                hdr.append(f" · {tb.effort}", style="cyan")
                if tb.ttft_ms is not None or tb.total_ms is not None:
                    hdr.append(" · ", style="dim")
                    if tb.ttft_ms is not None:
                        hdr.append(f"ttft={tb.ttft_ms:.0f}ms ", style="dim")
                    if tb.total_ms is not None:
                        hdr.append(f"total={tb.total_ms:.0f}ms", style="dim")
                if not tb.complete:
                    hdr.append(" ● streaming", style="bold yellow")
                parts.append(hdr)
                body = (tb.text or "").strip()
                if len(body) > 950:
                    body = "…" + body[-940:]
                parts.append(Text(body or "(empty)", style="italic bright_white" if tb.text.strip() else "dim"))
                if idx + 1 < len(recent):
                    parts.append(Text("─" * 24, style="dim"))

        return Panel(
            Group(*parts),
            title="[bold magenta]Model Thinking / Reasoning[/]",
            border_style="magenta",
            box=box.ROUNDED,
            padding=(0, 1),
        )

    def _build_output_panel(self, st: dict[str, Any], feed: list[FeedItem]) -> Panel:
        parts: list[Any] = []
        if st.get("voice_interim"):
            v = Text()
            v.append("MIC (live): ", style="bold bright_blue")
            v.append(str(st["voice_interim"]), style="bright_white")
            parts.append(v)

        goal_line = Text()
        goal_line.append("Goal: ", style="bold dim")
        goal_txt = str(st.get("active_goal") or "—")
        if len(goal_txt) > 95:
            goal_txt = goal_txt[:92] + "…"
        goal_line.append(goal_txt, style="bold bright_white" if goal_txt != "—" else "dim")
        parts.append(goal_line)

        sys_line = Text()
        sys_line.append("Capture: ", style="dim")
        sys_line.append(str(st.get("frame_stats") or "—"), style="cyan")
        sys_line.append("   UIA: ", style="dim")
        sys_line.append(str(st.get("uia_stats") or "—"), style="blue")
        parts.append(sys_line)
        parts.append(Text("─" * 30, style="dim"))

        recent_feed = feed[-8:]
        if not recent_feed:
            parts.append(Text("No prompts, replies, or verifier results yet.", style="dim"))
        else:
            for item in recent_feed:
                row = Text()
                row.append(f"[{item.ts}] ", style="dim")
                role = item.role.upper()
                r_style = {
                    "USER": "bold bright_white",
                    "VOICE": "bold bright_blue",
                    "MODEL": "bold green",
                    "VERIFY": "bold yellow",
                    "ERROR": "bold red",
                    "SYS": "cyan",
                }.get(role, "white")
                row.append(f"{role}: ", style=r_style)
                txt = item.text
                if len(txt) > 260:
                    txt = txt[:257] + "…"
                row.append(txt, style="red" if role == "ERROR" else "white")
                if item.meta:
                    row.append(f" ({item.meta})", style="dim")
                parts.append(row)

        return Panel(
            Group(*parts),
            title="[bold green]Output, Verifier & System State[/]",
            border_style="green",
            box=box.ROUNDED,
            padding=(0, 1),
        )

    def _build_footer(self, st: dict[str, Any]) -> Panel:
        txt = Text()
        shortcuts = [
            ("Alt+V / v", "Mic"),
            ("Alt+R", "Pause/Resume"),
            ("Alt+S", "Subtitles"),
            ("Alt+Space", "Chatbox"),
            ("c", "Clear"),
            ("Alt+Q / q", "Quit"),
        ]
        for idx, (k, desc) in enumerate(shortcuts):
            if idx:
                txt.append("  │  ", style="dim")
            txt.append(f"[{k}]", style="bold cyan")
            txt.append(f" {desc}", style="white")
        sdir = st.get("session_dir")
        if sdir:
            txt.append(f"\n Log: {sdir}", style="dim")
        return Panel(txt, box=box.ROUNDED, border_style="dim", padding=(0, 1))

    def render(self) -> Layout:
        with self._lock:
            st = dict(self._state)
            entries = list(self._timeline)
            thoughts = list(self._thoughts)
            feed = list(self._feed)

        h = max(24, self._console.size.height)
        w = max(80, self._console.size.width)
        timeline_rows = max(8, h - 13)

        root = Layout(name="root")
        root.split_column(
            Layout(self._build_header(st), name="header", size=5),
            Layout(name="body", ratio=1),
            Layout(self._build_footer(st), name="footer", size=4 if st.get("session_dir") else 3),
        )

        right = Layout(name="right")
        right.split_column(
            Layout(self._build_thoughts_panel(thoughts, str(st.get("effort", "MINIMAL"))), name="thoughts", ratio=1),
            Layout(self._build_output_panel(st, feed), name="output", ratio=1),
        )

        if w >= 115:
            root["body"].split_row(
                Layout(self._build_timeline_panel(entries, timeline_rows), name="timeline", ratio=3),
                right,
            )
            root["body"]["right"].ratio = 2
        else:
            root["body"].split_column(
                Layout(self._build_timeline_panel(entries, max(6, timeline_rows // 2)), name="timeline", ratio=1),
                right,
            )
        return root

    # ------------------------------------------------------------------
    # Background Live & Keyboard Loops
    # ------------------------------------------------------------------

    def _live_loop(self) -> None:
        with Live(
            self.render(),
            console=self._console,
            screen=True,
            auto_refresh=False,
            transient=False,
        ) as live:
            while not self._stop_event.is_set():
                self._dirty.wait(timeout=0.15)
                self._dirty.clear()
                if self._stop_event.is_set():
                    break
                try:
                    live.update(self.render(), refresh=True)
                except Exception:
                    pass
                time.sleep(0.05)

    def _key_loop(self) -> None:
        if msvcrt is None:
            return
        keymap = {
            "v": "toggle_mic",
            "c": "clear_tui",
            "q": "quit",
            "\x03": "quit",
        }
        while not self._stop_event.is_set():
            try:
                if msvcrt.kbhit():
                    ch = msvcrt.getwch()
                    if ch in ("\x00", "\xe0"):
                        if msvcrt.kbhit():
                            msvcrt.getwch()
                        continue
                    action = keymap.get(ch.lower())
                    if action == "clear_tui":
                        self.clear()
                    elif action and self._on_shortcut is not None:
                        self._on_shortcut(action)
                    continue
            except Exception:
                pass
            time.sleep(0.05)
