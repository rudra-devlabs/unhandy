import asyncio
import base64
from dataclasses import dataclass, field
import json
import re
import threading
import time
from typing import Callable, Optional, Sequence

import sounddevice as sd
import websockets

from session_logger import SessionLogger


TRANSCRIBE_WS_BASE = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)

DEFAULT_TRANSCRIBE_VOCAB: tuple[str, ...] = (
    "Unhandy",
    "Antigravity",
    "OpenSkydive",
    "Brave",
    "Microsoft Edge",
    "PowerShell",
    "Windows Terminal",
    "File Explorer",
    "VS Code",
    "YouTube",
    "Gmail",
    "minimize",
    "maximize",
    "screenshot",
    "computer use",
)


@dataclass
class TranscribeConfig:
    api_key: str
    model: str = "models/gemini-3.5-transcribe-live"
    sample_rate: int = 16000
    chunk_samples: int = 1024  # ~64ms at 16kHz
    mode: str = "VERBATIM"
    custom_vocabulary: tuple[str, ...] = field(default_factory=lambda: DEFAULT_TRANSCRIBE_VOCAB)


_FILLER_WORDS: frozenset[str] = frozenset({
    "m", "mm", "mmm", "hm", "hmm", "hmmm", "uh", "uhh", "um", "umm",
    "er", "err", "ah", "ahh", "eh", "oh", "sh", "shh",
    "म", "मम", "ह", "हम", "हम्म", "हं", "अं", "उम", "आ", "ओ",
})
_KEEP_SHORT_WORDS: frozenset[str] = frozenset({
    "ok", "no", "hi", "go", "up", "yes", "hey", "top", "end",
})


def is_filler_utterance(text: str) -> bool:
    """Return True for coughing/humming/filler STT noises that should not trigger an LLM turn."""
    raw = (text or "").strip()
    if not raw:
        return True
    cleaned = re.sub(r"[^\w\u0900-\u097F]+", " ", raw, flags=re.UNICODE).strip().lower()
    if not cleaned:
        return True
    if cleaned in _KEEP_SHORT_WORDS:
        return False
    tokens = cleaned.split()
    if all(t in _FILLER_WORDS for t in tokens):
        return True
    # Single 1-2 char non-ASCII noise (e.g. stray Devanagari hum)
    if len(tokens) == 1 and len(cleaned) <= 2 and any(ord(c) > 127 for c in cleaned):
        return True
    return False


_QUOTA_ERROR_TOKENS: tuple[str, ...] = (
    "exceeded your current quota",
    "you exceeded",
    "quota",
    "resource_exhausted",
    "resource exhausted",
    "daily limit",
    "limit exceeded",
    "rate limit",
    "check your plan and billing",
    "billing details",
    "429",
)


def is_quota_exhausted_error(exc: BaseException | str) -> bool:
    """Return True only when a transcribe failure indicates quota/rate-limit exhaustion."""
    low = str(exc or "").strip().lower()
    if not low:
        return False
    return any(tok in low for tok in _QUOTA_ERROR_TOKENS)


class GeminiLiveTranscriber:
    """Streams mic PCM audio to a dedicated Gemini Live transcribe model and forwards transcripts."""

    def __init__(
        self,
        cfg: TranscribeConfig,
        on_final: Callable[[str], None],
        on_interim: Optional[Callable[[str], None]] = None,
        on_event: Optional[Callable[[str, str], None]] = None,
        on_quota_exhausted: Optional[Callable[[str], None]] = None,
        logger: Optional[SessionLogger] = None,
        echo_guard: Optional[Callable[[], bool]] = None,
        min_vocab_refresh_interval_s: float = 12.0,
        vocab_idle_quiet_s: float = 1.2,
    ) -> None:
        self._cfg = cfg
        self._on_final = on_final
        self._on_interim = on_interim
        self._on_event = on_event
        self._on_quota_exhausted = on_quota_exhausted
        self._logger = logger
        self._echo_guard = echo_guard
        self._min_vocab_refresh_interval_s = max(3.0, float(min_vocab_refresh_interval_s))
        self._vocab_idle_quiet_s = max(0.4, float(vocab_idle_quiet_s))

        self._active = False
        self._mic_muted = True
        self._quota_exhausted = False
        self._consecutive_errors = 0
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._mic_queue: Optional[asyncio.Queue[bytes]] = None

        self._vocab_lock = threading.Lock()
        self._custom_vocab: tuple[str, ...] = tuple(cfg.custom_vocabulary or ())
        self._active_session_vocab: tuple[str, ...] = ()
        self._vocab_dirty = False
        self._vocab_event: Optional[asyncio.Event] = None
        self._in_utterance = False
        self._last_activity_at = 0.0
        self._session_started_at = 0.0

    @property
    def quota_exhausted(self) -> bool:
        return self._quota_exhausted

    @property
    def is_listening(self) -> bool:
        return self._active and not self._mic_muted and not self._quota_exhausted

    def get_custom_vocabulary(self) -> tuple[str, ...]:
        with self._vocab_lock:
            return self._custom_vocab

    def update_custom_vocabulary(self, vocab: Sequence[str], *, force: bool = False) -> bool:
        """Update STT customVocabulary; recycles WS cleanly when idle (setup-only field)."""
        dedup: list[str] = []
        seen: set[str] = set()
        for raw in vocab:
            term = " ".join(str(raw or "").split()).strip()
            if len(term) < 2:
                continue
            key = term.lower()
            if key in seen:
                continue
            seen.add(key)
            dedup.append(term[:48])
            if len(dedup) >= 1000:
                break
        new_tuple = tuple(dedup)
        with self._vocab_lock:
            if not force and new_tuple == self._custom_vocab:
                return False
            self._custom_vocab = new_tuple
            self._vocab_dirty = True
            loop = self._loop
            ev = self._vocab_event
        if loop is not None and loop.is_running() and ev is not None:
            try:
                loop.call_soon_threadsafe(ev.set)
            except Exception:
                pass
        return True

    def _emit(self, kind: str, payload: str = "") -> None:
        if self._logger is not None:
            self._logger.log(f"TRANSCRIBE_{kind.upper()}", payload)
            if kind == "final" and hasattr(self._logger, "log_trace"):
                self._logger.log_trace("STT", model=self._cfg.model, text=payload)
        if self._on_event is not None:
            self._on_event(kind, payload)

    def set_backend_active(self, active: bool) -> None:
        """Enable or disable this transcriber (stays off once quota is exhausted)."""
        self._active = bool(active) and not self._quota_exhausted
        self._sync_runner()

    def set_mic_muted(self, muted: bool) -> None:
        """Mute or unmute microphone streaming to the dedicated Gemini transcribe model."""
        self._mic_muted = bool(muted)
        self._sync_runner()

    def _sync_runner(self) -> None:
        should_run = self._active and not self._mic_muted and not self._quota_exhausted
        if should_run:
            self._start_worker()
        else:
            self._stop_worker()

    def stop(self) -> None:
        self._active = False
        self._mic_muted = True
        self._stop_worker()

    def _start_worker(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_thread,
            daemon=True,
            name="gemini-transcribe-live",
        )
        self._thread.start()

    def _stop_worker(self) -> None:
        self._stop_event.set()
        if self._loop and self._loop.is_running():
            try:
                self._loop.call_soon_threadsafe(self._cancel_all)
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=1.5)
        self._thread = None

    def _cancel_all(self) -> None:
        if self._loop:
            for task in asyncio.all_tasks(self._loop):
                task.cancel()

    def _run_thread(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._main_loop())
        except asyncio.CancelledError:
            pass
        finally:
            self._loop.close()
            self._loop = None

    async def _main_loop(self) -> None:
        self._mic_queue = asyncio.Queue(maxsize=96)

        def mic_callback(indata, frames, time_info, status) -> None:
            if (
                self._stop_event.is_set()
                or self._mic_muted
                or not self._active
                or not self._loop
                or not self._mic_queue
                or (self._echo_guard is not None and self._echo_guard())
            ):
                return
            pcm = bytes(indata)

            def _push() -> None:
                if self._mic_queue is None:
                    return
                if self._mic_queue.full():
                    try:
                        self._mic_queue.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                try:
                    self._mic_queue.put_nowait(pcm)
                except asyncio.QueueFull:
                    pass

            try:
                self._loop.call_soon_threadsafe(_push)
            except Exception:
                pass

        mic_stream = sd.RawInputStream(
            samplerate=self._cfg.sample_rate,
            blocksize=self._cfg.chunk_samples,
            channels=1,
            dtype="int16",
            callback=mic_callback,
        )
        try:
            mic_stream.start()
            while not self._stop_event.is_set() and self._active and not self._mic_muted and not self._quota_exhausted:
                try:
                    recycled_for_vocab = await self._run_session()
                    self._consecutive_errors = 0
                    if recycled_for_vocab and not self._stop_event.is_set() and self._active and not self._mic_muted:
                        await asyncio.sleep(0.05)
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    if self._stop_event.is_set():
                        break
                    if is_quota_exhausted_error(exc):
                        self._quota_exhausted = True
                        self._active = False
                        self._mic_muted = True
                        reason = str(exc).strip()
                        if self._logger is not None:
                            self._logger.log("TRANSCRIBE_QUOTA_EXHAUSTED", reason)
                        self._emit("status", "quota_exhausted")
                        if self._on_quota_exhausted is not None:
                            try:
                                self._on_quota_exhausted(reason)
                            except Exception:
                                pass
                        break
                    self._consecutive_errors += 1
                    if self._logger is not None:
                        self._logger.log(
                            "TRANSCRIBE_RECONNECT",
                            f"attempt={self._consecutive_errors} {exc}",
                        )
                    if self._consecutive_errors >= 3:
                        self._emit("error", "Transcribe reconnecting — checking connection...")
                    delay_s = 0.6 if self._consecutive_errors == 1 else min(4.0, 0.8 * self._consecutive_errors)
                    await asyncio.sleep(delay_s)
        finally:
            try:
                mic_stream.stop()
                mic_stream.close()
            except Exception:
                pass
            self._emit("status", "stopped")

    async def _run_session(self) -> bool:
        url = f"{TRANSCRIBE_WS_BASE}?key={self._cfg.api_key}"
        self._emit("status", "connecting")
        self._vocab_event = asyncio.Event()
        with self._vocab_lock:
            session_vocab = self._custom_vocab
            self._active_session_vocab = session_vocab
            self._vocab_dirty = False
        async with websockets.connect(
            url,
            open_timeout=12,
            max_size=4 * 1024 * 1024,
            ping_interval=20,
            ping_timeout=20,
        ) as ws:
            model_name = self._cfg.model
            if not model_name.startswith("models/"):
                model_name = f"models/{model_name}"
            tr_cfg: dict = {"mode": self._cfg.mode}
            if session_vocab:
                tr_cfg["customVocabulary"] = list(session_vocab)[:1000]
            setup = {
                "setup": {
                    "model": model_name,
                    "generationConfig": {"responseModalities": ["TEXT"]},
                    "inputAudioTranscription": tr_cfg,
                }
            }
            await ws.send(json.dumps(setup))
            raw_setup = await asyncio.wait_for(ws.recv(), timeout=12)
            setup_msg = json.loads(raw_setup)
            if "setupComplete" not in setup_msg:
                raise RuntimeError(f"Unexpected transcribe setup response: {setup_msg}")

            # Drop stale buffered mic audio collected before handshake finished
            if self._mic_queue is not None:
                while not self._mic_queue.empty():
                    try:
                        self._mic_queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break

            self._consecutive_errors = 0
            self._in_utterance = False
            self._session_started_at = time.monotonic()
            self._emit("vocab_applied", f"{len(session_vocab)} terms")
            self._emit("status", "listening")
            send_task = asyncio.create_task(self._send_mic_loop(ws))
            recv_task = asyncio.create_task(self._recv_loop(ws))
            vocab_task = asyncio.create_task(self._vocab_refresh_waiter())
            # Live Transcribe sessions cap at ~10 minutes; recycle cleanly at 9 min
            ttl_task = asyncio.create_task(asyncio.sleep(540))
            tasks = [send_task, recv_task, vocab_task, ttl_task]
            recycled_for_vocab = False
            try:
                done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for t in pending:
                    t.cancel()
                for t in done:
                    if t is ttl_task:
                        continue
                    if t is vocab_task:
                        recycled_for_vocab = True
                        if self._logger is not None:
                            with self._vocab_lock:
                                n_terms = len(self._custom_vocab)
                            self._logger.log("TRANSCRIBE_VOCAB_REFRESH", f"recycling WS cleanly for {n_terms} terms")
                        continue
                    exc = t.exception()
                    if exc is not None:
                        raise exc
                return recycled_for_vocab
            finally:
                for t in tasks:
                    if not t.done():
                        t.cancel()

    async def _vocab_refresh_waiter(self) -> None:
        """Wait until vocab changed AND the user is idle before recycling the WebSocket."""
        ev = self._vocab_event
        if ev is None:
            await asyncio.sleep(540)
            return
        while not self._stop_event.is_set() and self._active and not self._mic_muted:
            await ev.wait()
            ev.clear()
            while not self._stop_event.is_set() and self._active and not self._mic_muted:
                with self._vocab_lock:
                    dirty = self._vocab_dirty and (self._custom_vocab != self._active_session_vocab)
                if not dirty:
                    break
                now = time.monotonic()
                session_age = now - self._session_started_at
                quiet_for = now - self._last_activity_at if self._last_activity_at > 0 else 999.0
                if (
                    not self._in_utterance
                    and quiet_for >= self._vocab_idle_quiet_s
                    and session_age >= self._min_vocab_refresh_interval_s
                    and not (self._echo_guard is not None and self._echo_guard())
                ):
                    return
                await asyncio.sleep(0.35)

    async def _send_mic_loop(self, ws) -> None:
        assert self._mic_queue is not None
        mime = f"audio/pcm;rate={self._cfg.sample_rate}"
        while not self._stop_event.is_set() and self._active and not self._mic_muted:
            pcm = await self._mic_queue.get()
            payload = {
                "realtimeInput": {
                    "audio": {
                        "data": base64.b64encode(pcm).decode("ascii"),
                        "mimeType": mime,
                    }
                }
            }
            await ws.send(json.dumps(payload))

    async def _recv_loop(self, ws) -> None:
        final_parts: list[str] = []
        last_interim = ""
        last_sent = ""
        last_sent_at = 0.0
        session_sent = ""

        def _strip_prefix(text: str, prefix: str) -> str:
            t = " ".join(text.split()).strip()
            p = " ".join(prefix.split()).strip()
            if not t or not p:
                return t
            if t.lower().startswith(p.lower()):
                return t[len(p):].lstrip(" \t.,!?;:-")
            # Handle minor trailing punctuation changes (e.g. "Hey" vs "Hey.")
            p_words = p.split()
            t_words = t.split()
            if len(t_words) >= len(p_words):
                norm_p = [w.strip(".,!?;:-").lower() for w in p_words]
                norm_t = [w.strip(".,!?;:-").lower() for w in t_words[:len(p_words)]]
                if norm_p == norm_t:
                    return " ".join(t_words[len(p_words):]).lstrip(" \t.,!?;:-")
            return t

        def _append_part(parts: list[str], chunk: str) -> None:
            clean = " ".join(chunk.split()).strip()
            if not clean:
                return
            if parts:
                cur = " ".join(parts).strip()
                if clean.lower().startswith(cur.lower()):
                    parts[:] = [clean]
                    return
                if clean.lower() == cur.lower():
                    return
            parts.append(clean)

        def _flush_final() -> None:
            nonlocal last_interim, last_sent, last_sent_at, session_sent
            raw_text = " ".join(p.strip() for p in final_parts if p and p.strip()).strip()
            final_parts.clear()
            last_interim = ""
            text = _strip_prefix(raw_text, session_sent)
            if len(text) < 2:
                return
            now = time.monotonic()
            if text == last_sent and (now - last_sent_at) < 1.5:
                return
            if raw_text and _strip_prefix(raw_text, session_sent) != raw_text:
                session_sent = raw_text
            else:
                session_sent = f"{session_sent} {text}".strip() if session_sent else text
            last_sent = text
            last_sent_at = now
            self._in_utterance = False
            self._last_activity_at = now
            self._emit("final", text)
            self._on_final(text)
            if self._on_interim is not None:
                self._on_interim("")

        async for raw in ws:
            msg = json.loads(raw)
            if "goAway" in msg:
                _flush_final()
                return

            va = msg.get("voiceActivity") or {}
            va_type = va.get("type", "")
            if va_type == "ACTIVITY_START":
                final_parts.clear()
                last_interim = ""
                self._in_utterance = True
                self._last_activity_at = time.monotonic()

            sc = msg.get("serverContent") or {}
            interim = (sc.get("interimInputTranscription") or {}).get("text")
            if interim is not None:
                clean_interim = _strip_prefix(interim.strip(), session_sent)
                if clean_interim and clean_interim != last_interim:
                    last_interim = clean_interim
                    self._in_utterance = True
                    self._last_activity_at = time.monotonic()
                    if self._on_interim is not None:
                        self._on_interim(clean_interim)

            in_tr = (sc.get("inputTranscription") or {}).get("text")
            if in_tr and in_tr.strip():
                self._last_activity_at = time.monotonic()
                _append_part(final_parts, in_tr.strip())

            if sc.get("generationComplete") or va_type == "ACTIVITY_END":
                self._in_utterance = False
                self._last_activity_at = time.monotonic()
                _flush_final()
