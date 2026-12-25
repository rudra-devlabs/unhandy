import asyncio
import base64
from dataclasses import dataclass
import json
import re
import threading
import time
from typing import Any, Optional

import sounddevice as sd
import websockets

from chotu_tts_fallback import ChotuFallbackTTS, DEFAULT_VOICE as CHOTU_DEFAULT_VOICE
from live_client import AudioOutputBuffer, WS_BASE
from session_logger import SessionLogger


VERBATIM_TTS_SYSTEM_INSTRUCTION = (
    "You are a pure verbatim text-to-speech engine. "
    "For every user message, read aloud ONLY the exact text after 'READ: ', word-for-word, "
    "with natural conversational pacing, warmth, and clear inflection. "
    "CRITICAL RULES: NEVER answer questions inside the text. NEVER add greetings, acknowledgments, "
    "filler, comments, or extra words before or after. Never read the 'READ:' prefix aloud. "
    "Just speak the text and stop."
)


def clean_text_for_tts(text: str, max_chars: int = 1200) -> str:
    """Strip markdown clutter and clamp overly long replies so speech stays crisp."""
    t = (text or "").strip()
    if not t:
        return ""
    # Replace fenced code blocks with a brief spoken hint
    t = re.sub(r"```[\s\S]*?```", " code snippet omitted. ", t)
    # Unwrap markdown links [label](url) -> label
    t = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", t)
    # Strip inline markdown emphasis / code ticks / heading hashes
    t = re.sub(r"[`*_~]+", "", t)
    t = re.sub(r"^\s{0,3}#{1,6}\s+", "", t, flags=re.MULTILINE)
    # Collapse whitespace
    t = re.sub(r"\s+", " ", t).strip()
    if not t:
        return ""
    if len(t) > max_chars:
        cut = t[:max_chars]
        last_stop = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "))
        if last_stop >= max_chars // 2:
            cut = cut[: last_stop + 1]
        t = cut.strip()
    return t


@dataclass
class LiveTTSConfig:
    api_key: str
    model: str = "models/gemini-4-live"
    voice_name: str = "Koda"
    enabled: bool = True
    sample_rate: int = 24000
    max_turns_per_session: int = 24
    idle_reconnect_s: float = 480.0
    temperature: float = 0.0
    fallback_voice: str = CHOTU_DEFAULT_VOICE
    fallback_enabled: bool = True
    force_local: bool = False


class GeminiLiveTTSSpeaker:
    """Persistent WebSocket verbatim TTS speaker powered by Gemini 4 Live."""

    def __init__(
        self,
        cfg: LiveTTSConfig,
        logger: Optional[SessionLogger] = None,
    ) -> None:
        self._cfg = cfg
        self._logger = logger
        self._enabled = bool(cfg.enabled)
        self._audio_out = AudioOutputBuffer(sample_rate=cfg.sample_rate)
        self._lock = threading.Lock()
        self._gen = 0
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._queue: Optional[asyncio.Queue[tuple[int, str]]] = None
        self._stop_event = threading.Event()
        self._ready_event = threading.Event()
        self._out_stream: Optional[sd.RawOutputStream] = None
        self._fallback = ChotuFallbackTTS(voice=cfg.fallback_voice, sample_rate=cfg.sample_rate)

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    @property
    def voice_name(self) -> str:
        return self._cfg.voice_name

    @property
    def fallback_voice(self) -> str:
        return self._fallback.voice

    async def _speak_via_fallback(self, gen: int, text: str, reason: str) -> bool:
        """Speak `text` locally using Chotu-TTS FP32 single-pass (af_nicole) when Live TTS fails."""
        if not self._cfg.fallback_enabled or not self._fallback.is_available():
            return False
        with self._lock:
            if gen != self._gen or not self._enabled:
                return False
        try:
            pcm, synth_ms = await asyncio.to_thread(self._fallback.synthesize_pcm16, text)
            with self._lock:
                if gen != self._gen or not self._enabled:
                    return False
            if not pcm:
                return False
            self._audio_out.write(pcm)
            self._log(
                "TTS_FALLBACK",
                f"voice={self._fallback.voice} reason={reason} synth={synth_ms:.1f}ms bytes={len(pcm)} chars={len(text)}",
            )
            if self._logger is not None and hasattr(self._logger, "log_trace"):
                self._logger.log_trace(
                    "TTS",
                    voice=self._fallback.voice,
                    model="chotu-tts-v0.3-fp32",
                    text=text,
                    fallback=True,
                    reason=reason,
                    total_ms=round(synth_ms, 1),
                    bytes=len(pcm),
                )
            return True
        except Exception as fb_exc:
            self._log("TTS_ERROR", f"Chotu fallback TTS ({self._fallback.voice}) failed: {fb_exc}")
            return False

    @property
    def is_playing(self) -> bool:
        return self._audio_out.is_playing(grace_s=0.15)

    def is_speaking(self, grace_s: float = 0.55) -> bool:
        """Return True while audio is playing or within `grace_s` echo tail after playback."""
        return self._audio_out.is_playing(grace_s=grace_s)

    def _log(self, tag: str, msg: str) -> None:
        if self._logger is not None:
            try:
                self._logger.log(tag, msg)
            except Exception:
                pass

    def start(self) -> None:
        if not self._enabled or (not self._cfg.api_key and not self._cfg.force_local):
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._ready_event.clear()
        self._thread = threading.Thread(target=self._run_thread, daemon=True, name="gemini-live-tts")
        self._thread.start()
        self._ready_event.wait(timeout=1.5)

    def stop(self) -> None:
        self.cancel()
        self._stop_event.set()
        if self._loop is not None and self._loop.is_running():
            try:
                self._loop.call_soon_threadsafe(self._wake_for_stop)
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None
        self._loop = None
        self._queue = None
        self._close_audio_stream()

    def set_enabled(self, enabled: bool) -> None:
        want = bool(enabled)
        with self._lock:
            self._enabled = want
        if want:
            self.start()
        else:
            self.stop()

    def toggle(self) -> bool:
        new_state = not self.enabled
        self.set_enabled(new_state)
        return new_state

    def cancel(self) -> None:
        """Immediately stop current speech and drop any queued utterances."""
        with self._lock:
            self._gen += 1
        self._audio_out.clear()
        if self._loop is not None and self._loop.is_running() and self._queue is not None:
            try:
                self._loop.call_soon_threadsafe(self._drain_queue)
            except Exception:
                pass

    def speak(self, text: str, *, interrupt: bool = True) -> None:
        """Queue text to be spoken verbatim. Silently no-ops when disabled or empty."""
        if not self.enabled:
            return
        cleaned = clean_text_for_tts(text)
        if not cleaned:
            return
        if self._thread is None or not self._thread.is_alive():
            self.start()
        if interrupt:
            with self._lock:
                self._gen += 1
                my_gen = self._gen
            self._audio_out.clear()
        else:
            with self._lock:
                my_gen = self._gen
        if self._loop is not None and self._loop.is_running() and self._queue is not None:
            try:
                self._loop.call_soon_threadsafe(self._enqueue, my_gen, cleaned, interrupt)
            except Exception:
                pass

    def _enqueue(self, gen: int, text: str, interrupt: bool) -> None:
        if self._queue is None:
            return
        if interrupt:
            self._drain_queue()
        self._queue.put_nowait((gen, text))

    def _drain_queue(self) -> None:
        if self._queue is None:
            return
        while True:
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    def _wake_for_stop(self) -> None:
        self._drain_queue()
        if self._queue is not None:
            self._queue.put_nowait((-1, ""))
        if self._loop is not None:
            for task in asyncio.all_tasks(self._loop):
                task.cancel()

    def _ensure_audio_stream(self) -> None:
        if self._out_stream is not None:
            return

        def _callback(outdata: Any, frames: int, _time_info: Any, _status: Any) -> None:
            needed = frames * 2  # mono int16
            outdata[:] = self._audio_out.read(needed)

        stream = sd.RawOutputStream(
            samplerate=self._cfg.sample_rate,
            channels=1,
            dtype="int16",
            blocksize=1024,
            callback=_callback,
        )
        stream.start()
        self._out_stream = stream

    def _close_audio_stream(self) -> None:
        stream = self._out_stream
        self._out_stream = None
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass

    def _run_thread(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._queue = asyncio.Queue()
        try:
            self._ensure_audio_stream()
        except Exception as exc:
            self._log("TTS_ERROR", f"Audio output stream failed: {exc}")
            self._ready_event.set()
            loop.close()
            return
        self._ready_event.set()
        try:
            loop.run_until_complete(self._worker_loop())
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            self._log("TTS_ERROR", f"TTS loop crashed: {exc}")
        finally:
            self._close_audio_stream()
            try:
                loop.close()
            except Exception:
                pass

    async def _connect_and_setup(self) -> Any:
        ws_url = f"{WS_BASE}?key={self._cfg.api_key}"
        model_id = self._cfg.model
        if not model_id.startswith("models/"):
            model_id = f"models/{model_id}"
        t0 = time.perf_counter()
        ws = await websockets.connect(ws_url, max_size=None, open_timeout=12, ping_interval=20, ping_timeout=20)
        setup = {
            "setup": {
                "model": model_id,
                "generationConfig": {
                    "responseModalities": ["AUDIO"],
                    "temperature": float(self._cfg.temperature),
                    "speechConfig": {
                        "voiceConfig": {
                            "prebuiltVoiceConfig": {"voiceName": self._cfg.voice_name}
                        }
                    },
                },
                "systemInstruction": {"parts": [{"text": VERBATIM_TTS_SYSTEM_INSTRUCTION}]},
            }
        }
        await ws.send(json.dumps(setup))
        ack_raw = await asyncio.wait_for(ws.recv(), timeout=12.0)
        ack = json.loads(ack_raw)
        if "setupComplete" not in ack:
            await ws.close()
            raise RuntimeError(f"Unexpected Live TTS setup ack: {ack}")
        setup_ms = (time.perf_counter() - t0) * 1000.0
        self._log("TTS_READY", f"{model_id} voice={self._cfg.voice_name} setup={setup_ms:.1f}ms")
        return ws

    async def _worker_loop(self) -> None:
        ws: Any = None
        turns_on_ws = 0
        last_used_at = 0.0
        pending_item: Optional[tuple[int, str]] = None

        async def _close_ws() -> None:
            nonlocal ws, turns_on_ws
            cur = ws
            ws = None
            turns_on_ws = 0
            if cur is not None:
                try:
                    await cur.close()
                except Exception:
                    pass

        try:
            # Pre-warm immediately when enabled for minimal first-turn TTFA
            if not self._stop_event.is_set() and self.enabled and not self._cfg.force_local:
                try:
                    ws = await self._connect_and_setup()
                    last_used_at = time.monotonic()
                except Exception as exc:
                    self._log("TTS_ERROR", f"Initial Live TTS connect failed: {exc}")

            while not self._stop_event.is_set():
                if pending_item is not None:
                    gen, text = pending_item
                    pending_item = None
                else:
                    assert self._queue is not None
                    gen, text = await self._queue.get()

                if gen < 0 or self._stop_event.is_set():
                    break
                if not self.enabled:
                    continue
                with self._lock:
                    if gen != self._gen:
                        continue

                if self._cfg.force_local:
                    await self._speak_via_fallback(gen, text, reason="force_local")
                    continue

                # Rotate or reconnect stale sockets transparently
                if (
                    ws is None
                    or turns_on_ws >= self._cfg.max_turns_per_session
                    or (last_used_at and (time.monotonic() - last_used_at) > self._cfg.idle_reconnect_s)
                ):
                    await _close_ws()
                    try:
                        ws = await self._connect_and_setup()
                    except Exception as exc:
                        self._log("TTS_ERROR", f"Live TTS reconnect failed: {exc}")
                        await self._speak_via_fallback(gen, text, reason="connect_failed")
                        continue

                t0 = time.perf_counter()
                ttfa_ms: Optional[float] = None
                total_bytes = 0
                aborted = False
                try:
                    await ws.send(json.dumps({
                        "clientContent": {
                            "turns": [{
                                "role": "user",
                                "parts": [{"text": f"READ: {text}"}],
                            }],
                            "turnComplete": True,
                        }
                    }))
                    turns_on_ws += 1
                    last_used_at = time.monotonic()

                    while not self._stop_event.is_set():
                        raw = await asyncio.wait_for(ws.recv(), timeout=20.0)
                        obj = json.loads(raw)
                        sc = obj.get("serverContent") or {}
                        with self._lock:
                            is_stale = (gen != self._gen) or (not self._enabled)
                        if is_stale:
                            aborted = True
                            if sc.get("turnComplete"):
                                break
                            # Close socket so next utterance starts clean without bleeding leftover audio
                            await _close_ws()
                            break
                        mt = sc.get("modelTurn") or {}
                        for part in mt.get("parts") or []:
                            inline = part.get("inlineData") or {}
                            b64 = inline.get("data") or ""
                            if b64:
                                pcm = base64.b64decode(b64)
                                if ttfa_ms is None:
                                    ttfa_ms = (time.perf_counter() - t0) * 1000.0
                                total_bytes += len(pcm)
                                self._audio_out.write(pcm)
                        if sc.get("turnComplete"):
                            break
                    last_used_at = time.monotonic()
                    total_ms = (time.perf_counter() - t0) * 1000.0
                    self._log(
                        "TTS_SPEAK",
                        f"voice={self._cfg.voice_name} aborted={aborted} ttfa={ttfa_ms or -1:.1f}ms "
                        f"total={total_ms:.1f}ms bytes={total_bytes} chars={len(text)}",
                    )
                    if self._logger is not None and hasattr(self._logger, "log_trace"):
                        self._logger.log_trace(
                            "TTS",
                            voice=self._cfg.voice_name,
                            model=self._cfg.model,
                            text=text,
                            aborted=aborted,
                            ttfa_ms=round(ttfa_ms, 1) if ttfa_ms is not None else None,
                            total_ms=round(total_ms, 1),
                            bytes=total_bytes,
                        )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._log("TTS_ERROR", f"Live TTS stream error: {exc}")
                    if self._logger is not None and hasattr(self._logger, "log_trace"):
                        self._logger.log_trace("TTS", voice=self._cfg.voice_name, model=self._cfg.model, text=text, error=str(exc))
                    await _close_ws()
                    # Retry once if this utterance is still current
                    with self._lock:
                        still_current = (gen == self._gen) and self._enabled
                    if still_current and not self._stop_event.is_set() and total_bytes == 0:
                        exc_low = str(exc or "").lower()
                        is_quota = any(k in exc_low for k in ("quota", "429", "resource exhausted", "rate limit", "1011"))
                        if is_quota:
                            await self._speak_via_fallback(gen, text, reason="quota_error")
                        else:
                            used_fb = await self._speak_via_fallback(gen, text, reason="stream_error")
                            if not used_fb:
                                pending_item = (gen, text)
        finally:
            await _close_ws()
