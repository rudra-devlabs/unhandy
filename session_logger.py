import base64
from datetime import datetime
import io
import json
from pathlib import Path
import queue
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Optional

from PIL import Image, ImageDraw, ImageFont

from session_report import render_session_report


_FONT = ImageFont.load_default()

_SECRET_URL_RE = re.compile(r"([?&](?:key|api_key|token|access_token)=)[^&\s]+", re.IGNORECASE)
_SECRET_KEY_RE = re.compile(r"\b(AIza[0-9A-Za-z\-_]{20,}|gsk_[0-9A-Za-z]{20,}|nvapi-[0-9A-Za-z\-_]{20,}|sk-[0-9A-Za-z\-_]{20,}|apikey_[0-9A-Za-z\-_]{20,})")
_DATA_URI_RE = re.compile(r"^data:(image/[a-zA-Z0-9.+-]+);base64,(.+)$", re.DOTALL)
_SECRET_HEADER_KEYS = {"authorization", "x-goog-api-key", "x-api-key", "api-key", "proxy-authorization"}


def redact_secrets(value: Any) -> Any:
    """Recursively redact API keys and auth headers from strings/dicts/lists."""
    if isinstance(value, str):
        s = _SECRET_URL_RE.sub(r"\1[REDACTED]", value)
        s = _SECRET_KEY_RE.sub("[REDACTED]", s)
        return s
    if isinstance(value, dict):
        out: dict[Any, Any] = {}
        for k, v in value.items():
            if isinstance(k, str) and k.lower() in _SECRET_HEADER_KEYS:
                out[k] = "[REDACTED]"
            else:
                out[k] = redact_secrets(v)
        return out
    if isinstance(value, list):
        return [redact_secrets(v) for v in value]
    return value


class SessionLogger:
    """Non-blocking session logger writing timestamped logs, frames, structured JSONL trace, and report.md."""

    def __init__(self, base_dir: Optional[Path] = None) -> None:
        root = base_dir or (Path(__file__).resolve().parent / "logs")
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.session_dir = root / f"session_{stamp}"
        self.frames_dir = self.session_dir / "frames"
        self.sent_frames_dir = self.session_dir / "sent_frames"
        self.frames_dir.mkdir(parents=True, exist_ok=True)
        self.sent_frames_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = self.session_dir / "session.log"
        self.events_path = self.session_dir / "events.jsonl"
        self.report_path = self.session_dir / "report.md"
        self.video_path = self.session_dir / "stream.mp4"

        self._t0 = time.monotonic()
        self._queue: queue.Queue[Optional[tuple]] = queue.Queue()
        self._frame_records: list[tuple[str, float]] = []  # (filename, rel_t)
        self._frame_idx = 0
        self._sent_idx = 0
        self._sent_lock = threading.Lock()
        self._seen_shot_hashes: dict[int, str] = {}
        self._closed = False

        self._log_file = self.log_path.open("a", encoding="utf-8", buffering=1)
        self._events_file = self.events_path.open("a", encoding="utf-8", buffering=1)
        self._thread = threading.Thread(target=self._writer_loop, daemon=True, name="session-logger")
        self._thread.start()
        self.log("SESSION_START", f"dir={self.session_dir}")

    @staticmethod
    def _now_str() -> str:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]

    def _rel_s(self) -> float:
        return time.monotonic() - self._t0

    def log(self, kind: str, message: str = "") -> None:
        if self._closed:
            return
        ts = self._now_str()
        rel = self._rel_s()
        self._queue.put(("log", ts, rel, kind, redact_secrets(message)))

    def save_sent_image(self, data_or_b64: str | bytes, tag: str = "shot", ext: str = "jpg") -> str:
        """Save the exact unmodified image sent to a model and return a markdown-ready placeholder."""
        try:
            raw = base64.b64decode(data_or_b64) if isinstance(data_or_b64, str) else bytes(data_or_b64)
        except Exception:
            return f"<invalid_image_data tag={tag}>"
        if not raw:
            return "<empty_image>"
        h_key = hash(raw)
        with self._sent_lock:
            existing = self._seen_shot_hashes.get(h_key)
            if existing:
                return existing
            self._sent_idx += 1
            safe_tag = re.sub(r"[^a-zA-Z0-9_\-]+", "_", tag or "shot")[:28].strip("_") or "shot"
            ts_file = datetime.now().strftime("%H%M%S%f")[:-3]
            fname = f"shot_{self._sent_idx:04d}_{safe_tag}_{ts_file}.{ext}"
            fpath = self.sent_frames_dir / fname
            try:
                fpath.write_bytes(raw)
                dims = ""
                try:
                    with Image.open(io.BytesIO(raw)) as im:
                        dims = f"{im.width}x{im.height}, "
                except Exception:
                    pass
                ref = f"<saved: sent_frames/{fname} ({dims}{len(raw)} bytes)>"
                self._seen_shot_hashes[h_key] = ref
                return ref
            except Exception as exc:
                return f"<save_image_err: {exc}>"

    def sanitize_payload(self, obj: Any, tag: str = "shot") -> Any:
        """Replace inline base64 images with saved sent_frames/ links and redact secrets."""
        if isinstance(obj, dict):
            # Gemini inlineData / inline_data
            if "data" in obj and isinstance(obj.get("data"), str):
                mt = str(obj.get("mimeType") or obj.get("mime_type") or "")
                if mt.startswith("image/") or (len(obj["data"]) > 1000 and obj["data"][:8] in ("/9j/4AAQ", "iVBORw0K")):
                    ext = "png" if "png" in mt.lower() else ("webp" if "webp" in mt.lower() else "jpg")
                    out = {k: v for k, v in obj.items() if k != "data"}
                    out["data"] = self.save_sent_image(obj["data"], tag=tag, ext=ext)
                    return redact_secrets(out)
            out_d: dict[Any, Any] = {}
            for k, v in obj.items():
                if isinstance(k, str) and k.lower() in _SECRET_HEADER_KEYS:
                    out_d[k] = "[REDACTED]"
                elif k in ("data_url", "image_url", "url") and isinstance(v, str):
                    m = _DATA_URI_RE.match(v)
                    if m:
                        mt, b64 = m.group(1), m.group(2)
                        ext = "png" if "png" in mt.lower() else ("webp" if "webp" in mt.lower() else "jpg")
                        out_d[k] = self.save_sent_image(b64, tag=tag, ext=ext)
                    else:
                        out_d[k] = redact_secrets(v)
                else:
                    out_d[k] = self.sanitize_payload(v, tag=tag)
            return out_d
        if isinstance(obj, list):
            return [self.sanitize_payload(v, tag=tag) for v in obj]
        if isinstance(obj, str):
            m = _DATA_URI_RE.match(obj)
            if m:
                mt, b64 = m.group(1), m.group(2)
                ext = "png" if "png" in mt.lower() else ("webp" if "webp" in mt.lower() else "jpg")
                return self.save_sent_image(b64, tag=tag, ext=ext)
            return redact_secrets(obj)
        return obj

    def log_trace(self, category: str, **fields: Any) -> None:
        """Append a structured trace event (non-blocking) to events.jsonl."""
        if self._closed:
            return
        ts = self._now_str()
        rel = round(self._rel_s(), 3)
        tag = str(fields.get("role") or category or "shot")
        sanitized = self.sanitize_payload(fields, tag=tag)
        rec = {"category": category, "ts": ts, "rel_s": rel, **sanitized}
        self._queue.put(("trace", rec))
        if category == "REQUEST_END":
            self._queue.put(("render_report",))

    def render_report(self) -> Path:
        try:
            self._events_file.flush()
        except Exception:
            pass
        return render_session_report(self.session_dir, self.report_path)

    def log_frame(self, jpeg_bytes: bytes, reason: str = "stream") -> None:
        if self._closed:
            return
        ts_file = datetime.now().strftime("%H-%M-%S-%f")[:-3]
        ts_disp = self._now_str()
        rel = self._rel_s()
        self._queue.put(("frame", ts_disp, ts_file, rel, reason, jpeg_bytes))

    def _writer_loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                break
            kind = item[0]
            if kind == "log":
                _, ts, rel, ev_kind, msg = item
                clean_msg = str(msg).replace("\r", " ").replace("\n", "\\n")
                self._log_file.write(f"[{ts}] (+{rel:7.3f}s) {ev_kind}: {clean_msg}\n")
            elif kind == "trace":
                _, rec = item
                try:
                    self._events_file.write(json.dumps(rec, ensure_ascii=False) + "\n")
                except Exception as exc:
                    self._log_file.write(f"[TRACE_ERR] {exc}\n")
            elif kind == "render_report":
                try:
                    self.render_report()
                except Exception as exc:
                    self._log_file.write(f"[REPORT_ERR] {exc}\n")
            elif kind == "frame":
                _, ts_disp, ts_file, rel, reason, jpeg_bytes = item
                self._frame_idx += 1
                fname = f"frame_{self._frame_idx:04d}_{ts_file}.jpg"
                fpath = self.frames_dir / fname
                try:
                    img = Image.open(io.BytesIO(jpeg_bytes)).convert("RGB")
                    draw = ImageDraw.Draw(img)
                    label = f"#{self._frame_idx:04d} | {ts_disp} | +{rel:.3f}s | {reason}"
                    tw = max(240, len(label) * 6 + 16)
                    h = img.height
                    draw.rectangle([8, h - 24, min(img.width - 8, 8 + tw), h - 6], fill=(10, 12, 16))
                    draw.text((14, h - 21), label, fill=(255, 235, 120), font=_FONT)
                    img.save(fpath, format="JPEG", quality=82)
                    self._frame_records.append((fname, rel))
                    self._log_file.write(
                        f"[{ts_disp}] (+{rel:7.3f}s) FRAME: #{self._frame_idx:04d} "
                        f"reason={reason} file={fname} bytes={len(jpeg_bytes)}\n"
                    )
                except Exception as exc:
                    self._log_file.write(f"[{ts_disp}] (+{rel:7.3f}s) FRAME_ERR: {exc}\n")

    def _build_mp4(self) -> None:
        if not self._frame_records:
            return
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            return

        concat_path = self.frames_dir / "ffconcat.txt"
        lines = ["ffconcat version 1.0"]
        for i, (fname, rel_t) in enumerate(self._frame_records):
            lines.append(f"file '{fname}'")
            if i + 1 < len(self._frame_records):
                dur = max(0.05, self._frame_records[i + 1][1] - rel_t)
            else:
                dur = max(0.25, self._rel_s() - rel_t)
            lines.append(f"duration {dur:.3f}")
        lines.append(f"file '{self._frame_records[-1][0]}'")
        concat_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        cmd = [
            ffmpeg,
            "-y",
            "-f", "concat",
            "-safe", "0",
            "-i", str(concat_path),
            "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2",
            "-fps_mode", "vfr",
            "-c:v", "libx264",
            "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
            str(self.video_path),
        ]
        try:
            proc = subprocess.run(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
                check=False,
            )
            if proc.returncode != 0:
                self._log_file.write(f"[VIDEO_ERR] ffmpeg exit={proc.returncode}: {proc.stderr[-300:]}\n")
        except Exception as exc:
            self._log_file.write(f"[VIDEO_ERR] {exc}\n")

    def close(self) -> None:
        if self._closed:
            return
        self.log("SESSION_END", f"frames={self._frame_idx}")
        self._closed = True
        self._queue.put(None)
        if self._thread.is_alive():
            self._thread.join(timeout=5.0)
        try:
            self.render_report()
        except Exception:
            pass
        try:
            self._build_mp4()
        finally:
            try:
                self._events_file.close()
            except Exception:
                pass
            try:
                self._log_file.close()
            except Exception:
                pass
