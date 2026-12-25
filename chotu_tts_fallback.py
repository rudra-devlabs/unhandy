"""Local offline fallback TTS powered by Chotu-TTS v0.3 FP32 single-pass (af_nicole).

Uses `chotu_tts_v0_3_fp32.onnx` (3.52 MB) with `chunk_size=9999, lookahead=0, chunk_growth=0`
so sentences synthesize in ONE pass with zero chunk-boundary glitches (~105-200 ms on CPU).
Lazy-loaded on first fallback call so startup stays instant when cloud TTS is healthy.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import threading
import time
from typing import Optional

import numpy as np

DEFAULT_VOICE = "af_nicole"
SAMPLE_RATE = 24000
_ASSETS_DIR = Path(__file__).resolve().parent / "chotu_assets"


def _normalize_for_chotu(text: str) -> str:
    t = (text or "").strip()
    if not t:
        return ""
    # Replace common currency/symbols cleanly so English G2P reads them naturally.
    t = t.replace("₹", " rupees ").replace("$", " dollars ").replace("€", " euros ").replace("£", " pounds ")
    t = t.replace("×", " by ").replace("—", ", ").replace("–", ", ").replace("…", "...")
    t = re.sub(r"\s+", " ", t).strip()
    return t


class ChotuFallbackTTS:
    """Thread-safe lazy wrapper around Chotu-TTS v0.3 FP32 single-pass ONNX."""

    def __init__(
        self,
        voice: str = DEFAULT_VOICE,
        assets_dir: Optional[Path] = None,
        sample_rate: int = SAMPLE_RATE,
    ) -> None:
        self.voice = (os.environ.get("CHOTU_TTS_VOICE", "") or voice or DEFAULT_VOICE).strip()
        self.assets_dir = Path(assets_dir) if assets_dir is not None else _ASSETS_DIR
        self.sample_rate = int(sample_rate)
        self._lock = threading.Lock()
        self._backend = None
        self._model_path = self.assets_dir / "chotu_tts_v0_3_fp32.onnx"
        self._vocab_path = self.assets_dir / "vocab.json"
        self._voice_path = self.assets_dir / f"{self.voice}.bin"

    def is_available(self) -> bool:
        return (
            self._model_path.is_file()
            and self._vocab_path.is_file()
            and self._voice_path.is_file()
        )

    def _ensure_loaded(self):
        with self._lock:
            if self._backend is not None:
                return self._backend
            if not self.is_available():
                raise FileNotFoundError(
                    f"Missing Chotu-TTS fallback assets in {self.assets_dir} "
                    f"(expected chotu_tts_v0_3_fp32.onnx, vocab.json, {self.voice}.bin)"
                )
            from chotu_tts.inference.onnx import OnnxBackend

            # Single-pass synthesis (zero chunk boundaries -> cleaner audio & faster CPU throughput).
            self._backend = OnnxBackend(
                self._model_path,
                self._vocab_path,
                sample_rate=self.sample_rate,
                chunk_size=9999,
                lookahead=0,
                chunk_growth=0,
            )
            return self._backend

    def synthesize_pcm16(self, text: str) -> tuple[bytes, float]:
        """Synthesize `text` into 24 kHz mono int16 PCM bytes. Returns (pcm_bytes, synth_ms)."""
        cleaned = _normalize_for_chotu(text)
        if not cleaned:
            return b"", 0.0
        backend = self._ensure_loaded()
        t0 = time.perf_counter()
        with self._lock:
            audio = backend.synthesize(cleaned, voice=self.voice, voice_path=self._voice_path)
        synth_ms = (time.perf_counter() - t0) * 1000.0
        arr = np.asarray(audio, dtype=np.float32).reshape(-1)
        if arr.size == 0:
            return b"", synth_ms
        # Safety peak limit + gentle 8ms fade in/out to avoid start/stop clicks.
        peak = float(np.max(np.abs(arr)))
        if peak > 0.96:
            arr = arr * (0.95 / peak)
        fade_n = min(arr.size // 4, int(self.sample_rate * 0.008))
        if fade_n > 1:
            arr = arr.copy()
            arr[:fade_n] *= np.linspace(0.0, 1.0, fade_n, dtype=np.float32)
            arr[-fade_n:] *= np.linspace(1.0, 0.0, fade_n, dtype=np.float32)
        pcm = np.clip(arr * 32767.0, -32768, 32767).astype(np.int16)
        return pcm.tobytes(), synth_ms
