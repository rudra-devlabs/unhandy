"""Local session viewer server for Gemini 4 Live recordings in logs/."""

from __future__ import annotations

import argparse
from collections import defaultdict, deque
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
from pathlib import Path
import re
from typing import Any
from urllib.parse import unquote, urlparse
import webbrowser

ROOT_DIR = Path(__file__).resolve().parent
LOGS_DIR = ROOT_DIR / "logs"
STATIC_DIR = ROOT_DIR / "viewer_static"

LOG_LINE_RE = re.compile(
    r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3})\] \(\+\s*([\d.]+)s\) ([A-Z_]+): ?(.*)$"
)
TOOL_RESULT_RE = re.compile(r"^([a-zA-Z0-9_]+)\s+\((\d+(?:\.\d+)?)ms\):\s*(.*)$", re.DOTALL)
FRAME_META_RE = re.compile(r"^#(\d+)\s+reason=(\S+)\s+file=(\S+)\s+bytes=(\d+)")


def _safe_json_loads(text: str) -> Any:
    try:
        return json.loads(text)
    except Exception:
        return None


def _parse_ffconcat(ffconcat_path: Path) -> tuple[dict[str, tuple[float, float]], float]:
    """Return mapping of frame filename -> (start_s, duration_s) and total duration."""
    if not ffconcat_path.exists():
        return {}, 0.0

    timings: dict[str, tuple[float, float]] = {}
    cursor = 0.0
    pending_file: str | None = None

    for raw in ffconcat_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if line.startswith("file "):
            pending_file = line[5:].strip().strip("'\"")
        elif line.startswith("duration ") and pending_file is not None:
            try:
                dur = max(0.0, float(line.split()[1]))
            except (IndexError, ValueError):
                dur = 0.0
            timings[pending_file] = (round(cursor, 3), round(dur, 3))
            cursor += dur
            pending_file = None

    if pending_file is not None and pending_file not in timings:
        timings[pending_file] = (round(cursor, 3), 0.1)
        cursor += 0.1

    return timings, round(cursor, 3)


def _read_raw_records(log_path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    if not log_path.exists():
        return records

    for raw_line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        match = LOG_LINE_RE.match(raw_line)
        if match:
            ts_str, rel_s_str, kind, payload = match.groups()
            records.append(
                {
                    "timestamp": ts_str,
                    "rel_s": float(rel_s_str),
                    "kind": kind,
                    "payload": payload,
                }
            )
        elif records:
            records[-1]["payload"] += "\n" + raw_line
    return records


def parse_session(session_dir: Path, include_events: bool = True) -> dict[str, Any]:
    """Parse a logs/session_* folder into structured summary + timeline payloads."""
    session_id = session_dir.name
    log_path = session_dir / "session.log"
    video_path = session_dir / "stream.mp4"
    ffconcat_path = session_dir / "frames" / "ffconcat.txt"

    raw_records = _read_raw_records(log_path)
    ff_timings, ff_duration = _parse_ffconcat(ffconcat_path)

    frames: list[dict[str, Any]] = []
    first_frame_rel_s: float | None = None
    for rec in raw_records:
        if rec["kind"] != "FRAME":
            continue
        if first_frame_rel_s is None:
            first_frame_rel_s = rec["rel_s"]
        m = FRAME_META_RE.match(rec["payload"].strip())
        if not m:
            continue
        num_str, reason, filename, size_str = m.groups()
        if filename in ff_timings:
            video_t, dur_s = ff_timings[filename]
        else:
            video_t = round(max(0.0, rec["rel_s"] - first_frame_rel_s), 3)
            dur_s = 0.0
        frames.append(
            {
                "number": int(num_str),
                "reason": reason,
                "file": filename,
                "bytes": int(size_str),
                "rel_s": rec["rel_s"],
                "video_t": video_t,
                "duration_s": dur_s,
            }
        )

    base_rel_s = first_frame_rel_s if first_frame_rel_s is not None else 0.0
    max_rel_s = raw_records[-1]["rel_s"] if raw_records else 0.0
    fallback_duration = round(max(0.0, max_rel_s - base_rel_s), 3)
    duration_s = ff_duration if ff_duration > 0 else fallback_duration

    def to_video_time(rel_s: float) -> float:
        if frames:
            # Anchor between surrounding frames from ffconcat when possible
            for idx, frame in enumerate(frames):
                if frame["rel_s"] >= rel_s:
                    if idx == 0:
                        return 0.0
                    prev = frames[idx - 1]
                    span = max(1e-6, frame["rel_s"] - prev["rel_s"])
                    frac = (rel_s - prev["rel_s"]) / span
                    t = prev["video_t"] + frac * max(0.0, frame["video_t"] - prev["video_t"])
                    return round(max(0.0, min(duration_s, t)), 3)
            last = frames[-1]
            t = last["video_t"] + max(0.0, rel_s - last["rel_s"])
            return round(max(0.0, min(duration_s, t)), 3)
        return round(max(0.0, rel_s - base_rel_s), 3)

    messages: list[dict[str, Any]] = []
    tools: list[dict[str, Any]] = []
    tokens_series: list[dict[str, Any]] = []
    markers: list[dict[str, Any]] = []

    pending_tools: dict[str, deque[dict[str, Any]]] = defaultdict(deque)
    active_speech: dict[str, Any] | None = None
    last_frame_num = 0
    max_tokens = 0
    error_count = 0
    snap_count = 0
    interrupt_count = 0

    def flush_speech() -> None:
        nonlocal active_speech
        if active_speech is None:
            return
        cleaned = active_speech["text"].strip()
        if cleaned:
            active_speech["text"] = cleaned
            messages.append(active_speech)
        active_speech = None

    for rec in raw_records:
        kind = rec["kind"]
        rel_s = rec["rel_s"]
        video_t = to_video_time(rel_s)
        ts = rec["timestamp"]
        payload = rec["payload"]

        if kind == "FRAME":
            m = FRAME_META_RE.match(payload.strip())
            if m:
                last_frame_num = int(m.group(1))
            continue

        if kind == "TOKENS_USAGE":
            try:
                tok = int(payload.strip())
                max_tokens = max(max_tokens, tok)
                tokens_series.append({"rel_s": rel_s, "video_t": video_t, "tokens": tok})
            except ValueError:
                pass
            continue

        if kind in ("AI_TRANSCRIPT", "USER_TRANSCRIPT"):
            role = "ai" if kind == "AI_TRANSCRIPT" else "user"
            channel = "LIVE VOICE" if role == "ai" else "VOICE"
            if (
                active_speech is not None
                and active_speech["kind"] == kind.lower()
                and (rel_s - active_speech["end_rel_s"]) <= 4.0
            ):
                active_speech["text"] += payload
                active_speech["end_rel_s"] = rel_s
                active_speech["end_video_t"] = video_t
                active_speech["chunks"] += 1
            else:
                flush_speech()
                active_speech = {
                    "id": f"msg-{len(messages) + 1}",
                    "kind": kind.lower(),
                    "role": role,
                    "channel": channel,
                    "text": payload,
                    "timestamp": ts,
                    "rel_s": rel_s,
                    "end_rel_s": rel_s,
                    "video_t": video_t,
                    "end_video_t": video_t,
                    "chunks": 1,
                    "interrupted": False,
                }
            continue

        if kind == "USER_TEXT":
            flush_speech()
            text = payload.strip()
            if text:
                messages.append(
                    {
                        "id": f"msg-{len(messages) + 1}",
                        "kind": "user_text",
                        "role": "user",
                        "channel": "TEXT",
                        "text": text,
                        "timestamp": ts,
                        "rel_s": rel_s,
                        "end_rel_s": rel_s,
                        "video_t": video_t,
                        "end_video_t": video_t,
                        "chunks": 1,
                        "interrupted": False,
                    }
                )
            continue

        if kind == "TURN_COMPLETE":
            flush_speech()
            continue

        if kind == "INTERRUPTED":
            if active_speech is not None:
                active_speech["interrupted"] = True
            flush_speech()
            interrupt_count += 1
            msg_id = f"msg-{len(messages) + 1}"
            messages.append(
                {
                    "id": msg_id,
                    "kind": "interrupted",
                    "role": "system",
                    "channel": "INTERRUPTED",
                    "text": "Turn interrupted (audio flushed on user input)",
                    "timestamp": ts,
                    "rel_s": rel_s,
                    "end_rel_s": rel_s,
                    "video_t": video_t,
                    "end_video_t": video_t,
                    "chunks": 1,
                    "interrupted": True,
                }
            )
            markers.append(
                {
                    "kind": "error",
                    "video_t": video_t,
                    "label": "INTERRUPTED",
                    "target_id": msg_id,
                    "pane": "messages",
                }
            )
            continue

        if kind == "STATUS":
            status_val = payload.strip()
            if status_val in ("reconnecting", "disconnected", "live"):
                flush_speech()
                messages.append(
                    {
                        "id": f"msg-{len(messages) + 1}",
                        "kind": "status",
                        "role": "system",
                        "channel": f"STATUS · {status_val.upper()}",
                        "text": f"Live session state -> {status_val}",
                        "timestamp": ts,
                        "rel_s": rel_s,
                        "end_rel_s": rel_s,
                        "video_t": video_t,
                        "end_video_t": video_t,
                        "chunks": 1,
                        "interrupted": status_val in ("reconnecting", "disconnected"),
                    }
                )
            continue

        if kind == "TOOL_CALL":
            flush_speech()
            parsed = _safe_json_loads(payload.strip()) or {}
            name = str(parsed.get("name") or "unknown_tool")
            args = parsed.get("args") if isinstance(parsed, dict) else {}
            call_id = str(parsed.get("id") or f"call-{len(tools) + 1}")
            entry = {
                "id": f"tool-{len(tools) + 1}",
                "call_id": call_id,
                "name": name,
                "args": args if isinstance(args, dict) else {"raw": args},
                "timestamp": ts,
                "rel_s": rel_s,
                "end_rel_s": rel_s,
                "video_t": video_t,
                "end_video_t": video_t,
                "frame": last_frame_num,
                "duration_ms": None,
                "status": "pending",
                "result": None,
                "raw_result": None,
                "snapped": False,
                "snapped_to": None,
                "snap_dx": None,
                "snap_dy": None,
                "snap_dist": None,
                "snap_score": None,
                "clicked": None,
                "summary": None,
                "window_note": None,
                "px": None,
                "py": None,
                "raw_px": None,
                "raw_py": None,
            }
            tools.append(entry)
            pending_tools[name].append(entry)
            continue

        if kind == "WINDOW_CHANGE":
            if tools:
                tools[-1]["window_note"] = payload.strip()
            continue

        if kind == "TOOL_RESULT":
            m = TOOL_RESULT_RE.match(payload.strip())
            if not m:
                continue
            name, ms_str, res_raw = m.groups()
            duration_ms = round(float(ms_str), 1)
            res_obj = _safe_json_loads(res_raw.strip())
            if pending_tools[name]:
                entry = pending_tools[name].popleft()
            else:
                entry = {
                    "id": f"tool-{len(tools) + 1}",
                    "call_id": f"orphan-{len(tools) + 1}",
                    "name": name,
                    "args": {},
                    "timestamp": ts,
                    "rel_s": rel_s,
                    "video_t": video_t,
                    "frame": last_frame_num,
                }
                tools.append(entry)

            entry["end_rel_s"] = rel_s
            entry["end_video_t"] = video_t
            entry["duration_ms"] = duration_ms
            entry["raw_result"] = res_raw.strip()
            entry["result"] = res_obj if isinstance(res_obj, dict) else {"raw": res_raw.strip()}

            status = "ok"
            if isinstance(res_obj, dict):
                status = str(res_obj.get("status") or "ok").lower()
                if res_obj.get("error"):
                    status = "error"
                entry["px"] = res_obj.get("px")
                entry["py"] = res_obj.get("py")
                entry["raw_px"] = res_obj.get("raw_px")
                entry["raw_py"] = res_obj.get("raw_py")
                entry["clicked"] = res_obj.get("clicked")
                entry["summary"] = res_obj.get("summary")
                if res_obj.get("snapped_to"):
                    entry["snapped"] = True
                    entry["snapped_to"] = res_obj.get("snapped_to")
                    entry["snap_dx"] = res_obj.get("snap_dx")
                    entry["snap_dy"] = res_obj.get("snap_dy")
                    entry["snap_dist"] = res_obj.get("snap_dist")
                    entry["snap_score"] = res_obj.get("snap_score")
                    snap_count += 1
            elif "error" in res_raw.lower():
                status = "error"

            if status not in ("ok", "success"):
                error_count += 1
                marker_kind = "error"
            elif entry.get("snapped"):
                marker_kind = "snap"
            else:
                marker_kind = "tool"

            entry["status"] = status
            markers.append(
                {
                    "kind": marker_kind,
                    "video_t": entry["video_t"],
                    "label": f"{name} ({duration_ms:.0f}ms)",
                    "target_id": entry["id"],
                    "pane": "tools",
                }
            )

    flush_speech()

    # Add markers for any tool calls still pending without TOOL_RESULT
    for entry in tools:
        if entry["status"] == "pending":
            markers.append(
                {
                    "kind": "error",
                    "video_t": entry["video_t"],
                    "label": f"{entry['name']} (pending)",
                    "target_id": entry["id"],
                    "pane": "tools",
                }
            )

    markers.sort(key=lambda item: item["video_t"])

    snap_dists = [
        float(t["snap_dist"])
        for t in tools
        if t.get("snapped") and t.get("snap_dist") is not None
    ]
    avg_snap_dist = round(sum(snap_dists) / len(snap_dists), 1) if snap_dists else 0.0

    started_at = raw_records[0]["timestamp"] if raw_records else ""
    summary = {
        "id": session_id,
        "started_at": started_at,
        "has_video": video_path.exists() and video_path.stat().st_size > 0,
        "video_size_bytes": video_path.stat().st_size if video_path.exists() else 0,
        "has_log": log_path.exists(),
        "duration_s": duration_s,
        "first_frame_rel_s": base_rel_s,
        "frame_count": len(frames),
        "message_count": len(messages),
        "tool_count": len(tools),
        "snap_count": snap_count,
        "avg_snap_px": avg_snap_dist,
        "error_count": error_count,
        "interrupt_count": interrupt_count,
        "max_tokens": max_tokens,
    }

    if not include_events:
        return summary

    return {
        **summary,
        "video_url": f"/media/{session_id}/stream.mp4" if summary["has_video"] else None,
        "frames": frames,
        "messages": messages,
        "tools": tools,
        "tokens_series": tokens_series,
        "markers": markers,
    }


def list_sessions() -> list[dict[str, Any]]:
    """Return summaries for every session_* directory in logs/, newest first."""
    if not LOGS_DIR.exists():
        return []
    dirs = sorted(
        [p for p in LOGS_DIR.iterdir() if p.is_dir() and p.name.startswith("session_")],
        key=lambda p: p.name,
        reverse=True,
    )
    return [parse_session(d, include_events=False) for d in dirs]


class ViewerHandler(BaseHTTPRequestHandler):
    """HTTP handler serving static assets, parsed session JSON, and Range MP4 streams."""

    server_version = "FreeDriveSessionViewer/1.0"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, payload: Any, status: HTTPStatus = HTTPStatus.OK) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass

    def _send_file_range(self, file_path: Path, content_type: str) -> None:
        if not file_path.exists() or not file_path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND, "File not found")
            return

        file_size = file_path.stat().st_size
        range_header = self.headers.get("Range")

        start = 0
        end = file_size - 1
        status = HTTPStatus.OK

        if range_header and file_size > 0:
            m = re.match(r"bytes=(\d*)-(\d*)", range_header.strip())
            if not m:
                self.send_error(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                return
            start_s, end_s = m.groups()
            if start_s == "" and end_s == "":
                self.send_error(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                return
            if start_s == "":
                suffix_len = int(end_s)
                start = max(0, file_size - suffix_len)
                end = file_size - 1
            else:
                start = int(start_s)
                end = int(end_s) if end_s else file_size - 1
            if start >= file_size or end < start:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.end_headers()
                return
            end = min(end, file_size - 1)
            status = HTTPStatus.PARTIAL_CONTENT

        length = max(0, end - start + 1)
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

        if self.command == "HEAD" or length == 0:
            return

        chunk_size = 64 * 1024
        try:
            with file_path.open("rb") as fh:
                fh.seek(start)
                remaining = length
                while remaining > 0:
                    data = fh.read(min(chunk_size, remaining))
                    if not data:
                        break
                    self.wfile.write(data)
                    remaining -= len(data)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass

    def _serve_static(self, rel_path: str) -> None:
        clean = "index.html" if rel_path in ("", "/") else rel_path.lstrip("/")
        target = (STATIC_DIR / clean).resolve()
        if not target.is_relative_to(STATIC_DIR.resolve()) or not target.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return

        ctype, _ = mimetypes.guess_type(str(target))
        if target.suffix == ".woff2":
            ctype = "font/woff2"
        elif target.suffix == ".css":
            ctype = "text/css; charset=utf-8"
        elif target.suffix == ".js":
            ctype = "application/javascript; charset=utf-8"
        elif target.suffix == ".html":
            ctype = "text/html; charset=utf-8"
        self._send_file_range(target, ctype or "application/octet-stream")

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = unquote(parsed.path)

        if path == "/api/sessions":
            self._send_json({"sessions": list_sessions()})
            return

        if path.startswith("/api/sessions/"):
            session_id = path[len("/api/sessions/") :].strip("/")
            if not session_id or "/" in session_id or ".." in session_id:
                self.send_error(HTTPStatus.BAD_REQUEST)
                return
            session_dir = (LOGS_DIR / session_id).resolve()
            if not session_dir.is_relative_to(LOGS_DIR.resolve()) or not session_dir.is_dir():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            self._send_json(parse_session(session_dir, include_events=True))
            return

        if path.startswith("/media/"):
            parts = [p for p in path[len("/media/") :].split("/") if p]
            if len(parts) < 2 or ".." in parts:
                self.send_error(HTTPStatus.BAD_REQUEST)
                return
            session_id = parts[0]
            session_dir = (LOGS_DIR / session_id).resolve()
            if not session_dir.is_relative_to(LOGS_DIR.resolve()) or not session_dir.is_dir():
                self.send_error(HTTPStatus.NOT_FOUND)
                return

            if parts[1] == "stream.mp4" and len(parts) == 2:
                self._send_file_range(session_dir / "stream.mp4", "video/mp4")
                return
            if parts[1] == "frames" and len(parts) == 3:
                frame_path = (session_dir / "frames" / parts[2]).resolve()
                if not frame_path.is_relative_to((session_dir / "frames").resolve()):
                    self.send_error(HTTPStatus.FORBIDDEN)
                    return
                self._send_file_range(frame_path, "image/jpeg")
                return

            self.send_error(HTTPStatus.NOT_FOUND)
            return

        self._serve_static(path)


def main() -> None:
    parser = argparse.ArgumentParser(description="free-drive local session viewer server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-open", action="store_true", help="Do not auto-open the browser")
    args = parser.parse_args()

    server = ThreadingHTTPServer((args.host, args.port), ViewerHandler)
    url = f"http://{args.host}:{args.port}/"
    print(f"[viewer] Serving {len(list_sessions())} sessions from {LOGS_DIR}")
    print(f"[viewer] Open: {url}", flush=True)

    if not args.no_open:
        webbrowser.open(url)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[viewer] Stopped.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
