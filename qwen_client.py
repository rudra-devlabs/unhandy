import base64
from dataclasses import dataclass
import io
import json
import queue
import re
import threading
import time
from typing import Any, Callable, Optional

import httpx
import mss
import numpy as np
from PIL import Image

from actions import DesktopActionExecutor, get_openai_direct_tools, normalize_thinking_level
from decision_verifier import DecisionVerifier
from live_client import (
    _describe_window_transition,
    _ensure_non_overlay_focus,
    _get_foreground_window_info,
    _looks_like_question,
)
from session_logger import SessionLogger
from ui_grounding import UIAScanner


QWEN_MODES: tuple[str, ...] = ("normal", "computer_use")

NIM_CHAT_ENDPOINT = "https://integrate.api.nvidia.com/v1/chat/completions"
NIM_MODELS_ENDPOINT = "https://integrate.api.nvidia.com/v1/models"
GROQ_CHAT_ENDPOINT = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODELS_ENDPOINT = "https://api.groq.com/openai/v1/models"
ORCA_CHAT_ENDPOINT = "https://api.orcarouter.ai/v1/chat/completions"
ORCA_MODELS_ENDPOINT = "https://api.orcarouter.ai/v1/models"
OPENROUTER_CHAT_ENDPOINT = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_MODELS_ENDPOINT = "https://openrouter.ai/api/v1/models"

ORCA_MODEL_PRESETS: tuple[str, ...] = (
    "deepseek/deepseek-v4.1-flash-1214-free",
    "z-ai/glm-5.3-flash-free",
)

OPENROUTER_MODEL_PRESETS: tuple[str, ...] = (
    "prime-intellect/intellect-4:free",
)

_OPENROUTER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

GROQ_MODEL_PRESETS: tuple[str, ...] = (
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
)

NIM_MODEL_PRESETS: tuple[str, ...] = (
    "qwen/qwen4-35b-a3b",
    "thinkingmachines/inkling-2-mini",
    "minimaxai/minimax-m3.1-flash",
    "z-ai/glm-5.3-flash",
)

GROQ_VISION_MODELS: set[str] = {
    "qwen/qwen3.8-27b",
}

NIM_MODEL_ALIASES: dict[str, str] = {
    "orca": "deepseek/deepseek-v4.1-flash-1214-free",
    "orcarouter": "deepseek/deepseek-v4.1-flash-1214-free",
    "ds": "deepseek/deepseek-v4.1-flash-1214-free",
    "ds4": "deepseek/deepseek-v4.1-flash-1214-free",
    "deepseek": "deepseek/deepseek-v4.1-flash-1214-free",
    "deepseek-flash": "deepseek/deepseek-v4.1-flash-1214-free",
    "deepseek-v4.1": "deepseek/deepseek-v4.1-flash-1214-free",
    "deepseek-v4.1-flash-free": "deepseek/deepseek-v4.1-flash-1214-free",
    "deepseek-v4.1-flash-1214-free": "deepseek/deepseek-v4.1-flash-1214-free",
    "glm": "z-ai/glm-5.3-flash-free",
    "glm5": "z-ai/glm-5.3-flash-free",
    "glm5.3": "z-ai/glm-5.3-flash-free",
    "glm-free": "z-ai/glm-5.3-flash-free",
    "orca-glm": "z-ai/glm-5.3-flash-free",
    "glm-5.3-flash-free": "z-ai/glm-5.3-flash-free",
    "glm-nim": "z-ai/glm-5.3-flash",
    "groq": "qwen/qwen3.8-27b",
    "qwen3": "qwen/qwen3.8-27b",
    "qwen3.8": "qwen/qwen3.8-27b",
    "qwen3.8-27b": "qwen/qwen3.8-27b",
    "oss120": "openai/gpt-oss-120b",
    "gpt-oss-120b": "openai/gpt-oss-120b",
    "oss20": "openai/gpt-oss-20b",
    "gpt-oss-20b": "openai/gpt-oss-20b",
    "allam": "allam-2-7b",
    "qwen": "qwen/qwen4-35b-a3b",
    "qwen4": "qwen/qwen4-35b-a3b",
    "qwen4-35b": "qwen/qwen4-35b-a3b",
    "inkling": "thinkingmachines/inkling-2-mini",
    "inkling2": "thinkingmachines/inkling-2-mini",
    "inkling-2": "thinkingmachines/inkling-2-mini",
    "inkling-2-mini": "thinkingmachines/inkling-2-mini",
    "inkling-2-small": "thinkingmachines/inkling-2-small",
    "minimax": "minimaxai/minimax-m3.1-flash",
    "minimax3": "minimaxai/minimax-m3.1-flash",
    "minimax-m3.1-flash": "minimaxai/minimax-m3.1-flash",
    "m3.1": "minimaxai/minimax-m3.1-flash",
    "intellect": "prime-intellect/intellect-4:free",
    "intellect4": "prime-intellect/intellect-4:free",
    "intellect-4": "prime-intellect/intellect-4:free",
    "intellect-4:free": "prime-intellect/intellect-4:free",
    "prime": "prime-intellect/intellect-4:free",
}


def resolve_nim_model(model_or_alias: str) -> str:
    """Resolve short aliases ('orca', 'ds', 'glm', 'intellect', 'oss120', 'inkling', 'qwen4') to full model IDs."""
    cleaned = str(model_or_alias or "").strip()
    if not cleaned:
        return ORCA_MODEL_PRESETS[0]
    low = cleaned.lower()
    if low.startswith("groq:"):
        cleaned = cleaned[5:].strip()
    elif low.startswith("orca:"):
        cleaned = cleaned[5:].strip()
    elif low.startswith("orcarouter:"):
        cleaned = cleaned[11:].strip()
    elif low.startswith("openrouter:"):
        cleaned = cleaned[11:].strip()
    return NIM_MODEL_ALIASES.get(cleaned.lower(), cleaned)


def is_openrouter_model(model: str) -> bool:
    """Return True if the model ID belongs to OpenRouter."""
    low = (model or "").strip().lower()
    return (
        low in OPENROUTER_MODEL_PRESETS
        or low.startswith("prime-intellect/")
        or low.startswith("openrouter:")
        or low.endswith(":free")
    )


def is_orca_model(model: str) -> bool:
    """Return True if the model ID belongs to OrcaRouter."""
    if is_openrouter_model(model):
        return False
    low = (model or "").strip().lower()
    return (
        low in {
            "deepseek/deepseek-v4.1-flash-1214-free",
            "deepseek/deepseek-v4.1-flash-free",
            "z-ai/glm-5.3-flash-free",
            "tencent/hy4-preview-free",
            "orcarouter/free",
        }
        or low.startswith("orcarouter/")
        or low.startswith("orca:")
        or low.endswith("-free")
    )


def is_groq_model(model: str) -> bool:
    """Return True if the model ID belongs to Groq API."""
    low = (model or "").strip().lower()
    return (
        low in {"qwen/qwen3.8-27b", "openai/gpt-oss-120b", "openai/gpt-oss-20b", "openai/gpt-oss-safeguard-20b", "allam-2-7b"}
        or low.startswith("openai/gpt-oss")
        or low.startswith("qwen/qwen3.8")
        or low.startswith("groq:")
    )


def is_compact_model(model: str) -> bool:
    """Fast compact mode (800x450 capture + short schema) for OrcaRouter, OpenRouter, and Groq."""
    return is_openrouter_model(model) or is_orca_model(model) or is_groq_model(model)


def model_supports_vision(model: str) -> bool:
    """Return True when the active model accepts OpenAI image_url inputs."""
    low = (model or "").strip().lower()
    if is_groq_model(low):
        return low in GROQ_VISION_MODELS
    if low in ("tencent/hy4-preview-free", "prime-intellect/intellect-4:free", "prime-intellect/intellect-4"):
        return False
    return True


def _nim_thinking_kwargs(
    model: str, enable_thinking: bool, effort: str = "MINIMAL"
) -> dict[str, Any]:
    """Return provider/model-appropriate thinking parameters (zero extra tokens when OFF)."""
    low = (model or "").lower()
    eff = normalize_thinking_level(effort)
    is_on = bool(enable_thinking) and eff != "MINIMAL"
    if "intellect-4" in low:
        return {"reasoning": {"effort": eff.lower() if is_on else "minimal"}}
    if is_orca_model(low):
        return {"thinking": {"type": "enabled" if is_on else "disabled"}}
    if "qwen3.8" in low:
        return {"reasoning_effort": "default" if is_on else "none"}
    if "gpt-oss" in low:
        return {"reasoning_effort": eff.lower() if is_on else "low"}
    if "allam" in low:
        return {}
    if "inkling" in low:
        return {"reasoning_effort": eff.lower() if is_on else "minimal"}
    if "glm-" in low:
        return {"reasoning_effort": eff.lower() if is_on else "low"}
    return {"chat_template_kwargs": {"enable_thinking": bool(is_on)}}


def _build_nim_http_client() -> httpx.Client:
    """Create an HTTP/2 persistent client tuned for low-latency keepalive reuse."""
    return httpx.Client(
        http2=True,
        trust_env=False,
        limits=httpx.Limits(max_keepalive_connections=6, max_connections=12, keepalive_expiry=300.0),
        timeout=httpx.Timeout(35.0, connect=6.0),
    )

QWEN_NORMAL_SYSTEM = (
    "You are a fast visual desktop assistant watching the user's Windows screen. "
    "Each user message includes their latest desktop screenshot. "
    "Answer clearly, concisely, and directly based on what is actually visible on screen."
)

QWEN_CU_SYSTEM = (
    "You are a fast desktop agent operating the user's Windows PC. "
    "ALWAYS PREFER FAST DIRECT TOOLS OVER GUI CLICKING whenever applicable:\n"
    "- Apps/Web/Search: STRICTLY open URLs and searches (`open_url('https://www.google.com/search?q=...')`) ONLY inside an already-opened browser window (if any is open) — `open_url` automatically reuses & focuses it. Do NOT open a new window unless the user EXPLICITLY asks for a new window; for a NEW window, open Windows Search -> search the browser name -> open it.\n"
    "- Windows/Files/Shell: use focus_window / window_control / list_windows / list_tabs / close_tab / write_file / read_file / list_dir / search_files / run_command / clipboard / media_control.\n"
    "- GUI interactions (computer_use): for inputs/search boxes, use action='type' WITH coordinate=[x, y] and press_enter=true to click+type+submit in 1 turn.\n"
    "- For tiny icons, dense UIs, or fine visual puzzles, use action='zoom_region' with coordinate=[x1, y1] and target_coordinate=[x2, y2] (0-1000) to get a sharp native-res crop.\n"
    "CORE WORKING PRINCIPLE:\n"
    "1. CLARIFY FIRST IF UNCLEAR: If an essential choice or destructive command is ambiguous, ask briefly in plain text without tools.\n"
    "2. ONE ACTION PER STEP: Execute ONE step per turn, inspect the post-action screenshot + [Active] + [Controls] hint, and self-correct immediately if something missed or didn't change.\n"
    "3. COMPLETE SILENTLY (SKYDIVE STYLE): Call computer_use(action='terminate') when done (text='' on commands; only write text to answer questions or report a blocker)."
)

GROQ_CU_SYSTEM = (
    "Windows desktop agent. Prefer os() for apps/urls/windows/tabs/files/shell; "
    "use cu() for clicks (xy 0-1000), scroll (dy), type (xy+txt). "
    "STRICT: always open URLs & searches via os(t='open_url') inside the already-open browser window (if any is open); "
    "only open a new window if explicitly asked by opening Windows Search -> searching the browser -> opening it. "
    "Inspect post-action state, fix errors first, call cu(a='done') silently when complete; "
    "output text only for questions or blockers."
)

GROQ_COMPACT_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "cu",
            "description": "GUI action on 0-1000 grid.",
            "parameters": {
                "type": "object",
                "properties": {
                    "a": {
                        "type": "string",
                        "enum": ["click", "rclick", "dbl", "drag", "scroll", "type", "key", "zoom", "done"],
                    },
                    "xy": {"type": "array", "items": {"type": "integer"}},
                    "xy2": {"type": "array", "items": {"type": "integer"}},
                    "txt": {"type": "string"},
                    "dy": {"type": "integer"},
                    "n": {"type": "string"},
                },
                "required": ["a"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "os",
            "description": "Fast direct Windows/file/shell tool.",
            "parameters": {
                "type": "object",
                "properties": {
                    "t": {
                        "type": "string",
                        "enum": [
                            "open_app",
                            "open_url",
                            "focus_window",
                            "window_control",
                            "list_windows",
                            "list_tabs",
                            "close_tab",
                            "read_file",
                            "write_file",
                            "list_dir",
                            "run_command",
                            "clipboard",
                            "media_control",
                        ],
                    },
                    "a1": {"type": "string"},
                    "a2": {"type": "string"},
                },
                "required": ["t"],
            },
        },
    },
]

QWEN_CU_TOOLS: list[dict[str, Any]] = [{
    "type": "function",
    "function": {
        "name": "computer_use",
        "description": (
            "Operate mouse and keyboard on Windows. Screen coordinates [x, y] are normalized 0-1000."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "left_click",
                        "right_click",
                        "double_click",
                        "triple_click",
                        "middle_click",
                        "mouse_move",
                        "left_click_drag",
                        "scroll",
                        "type",
                        "key",
                        "wait",
                        "zoom_region",
                        "terminate",
                    ],
                },
                "coordinate": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "[x, y] on 0-1000 grid (target position, or drag start for left_click_drag).",
                },
                "target_coordinate": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "[x2, y2] end position on 0-1000 grid for left_click_drag.",
                },
                "target_name": {
                    "type": "string",
                    "description": "Optional visible UI control label near coordinate for precision snapping.",
                },
                "text": {
                    "type": "string",
                    "description": "Text for 'type', key combo like 'ctrl+l' for 'key', or final summary for 'terminate'.",
                },
                "keys": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional key list for 'key' hotkeys, e.g. ['ctrl', 'shift', 'p'].",
                },
                "press_enter": {
                    "type": "boolean",
                    "description": "Whether to press Enter after typing (for 'type').",
                },
                "pixels": {
                    "type": "integer",
                    "description": "Scroll amount (negative scrolls down, positive scrolls up).",
                },
                "wait_ms": {
                    "type": "integer",
                    "description": "Milliseconds to wait (for 'wait').",
                },
                "status": {
                    "type": "string",
                    "enum": ["success", "failure"],
                    "description": "Final completion status for 'terminate'.",
                },
            },
            "required": ["action"],
        },
    },
}]


def normalize_qwen_mode(mode: str) -> str:
    """Normalize Qwen mode to 'normal' or 'computer_use'."""
    cleaned = str(mode or "normal").strip().lower()
    if cleaned in ("cu", "agent", "cu_agent", "computer_use"):
        return "computer_use"
    return "normal"


@dataclass
class QwenConfig:
    api_key: str = ""
    groq_api_key: str = ""
    orca_api_key: str = ""
    openrouter_api_key: str = ""
    model: str = "deepseek/deepseek-v4.1-flash-1214-free"
    api_url: str = NIM_CHAT_ENDPOINT
    groq_api_url: str = GROQ_CHAT_ENDPOINT
    orca_api_url: str = ORCA_CHAT_ENDPOINT
    openrouter_api_url: str = OPENROUTER_CHAT_ENDPOINT
    fallback_models: tuple[str, ...] = ORCA_MODEL_PRESETS + OPENROUTER_MODEL_PRESETS + NIM_MODEL_PRESETS + GROQ_MODEL_PRESETS
    max_width: int = 1280
    max_height: int = 720
    jpeg_quality: int = 62
    groq_max_width: int = 800
    groq_max_height: int = 450
    groq_jpeg_quality: int = 54
    max_cu_steps: int = 25


class VisualGrounder:
    """Fast visual UI coordinate grounder powered by OrcaRouter/NIM/Groq VLMs (warm HTTP/2)."""

    def __init__(
        self,
        api_key: str = "",
        groq_api_key: str = "",
        orca_api_key: str = "",
        model: str = "deepseek/deepseek-v4.1-flash-1214-free",
        api_url: str = NIM_CHAT_ENDPOINT,
        groq_api_url: str = GROQ_CHAT_ENDPOINT,
        orca_api_url: str = ORCA_CHAT_ENDPOINT,
        http_client: Optional[httpx.Client] = None,
        http_client_getter: Optional[Callable[[], httpx.Client]] = None,
    ) -> None:
        self._api_key = api_key
        self._groq_api_key = groq_api_key
        self._orca_api_key = orca_api_key
        self._model = resolve_nim_model(model)
        self._api_url = api_url
        self._groq_api_url = groq_api_url
        self._orca_api_url = orca_api_url
        self._lock = threading.Lock()
        self._http: Optional[httpx.Client] = http_client
        self._http_getter = http_client_getter
        self._owns_http = http_client is None and http_client_getter is None
        self._rate_limited_until: dict[str, float] = {}

    def set_model(self, model: str) -> None:
        resolved = resolve_nim_model(model)
        if model_supports_vision(resolved):
            self._model = resolved

    def _candidate_models(self) -> list[str]:
        now = time.monotonic()
        ordered: list[str] = []
        if self._orca_api_key:
            ordered.extend(m for m in ORCA_MODEL_PRESETS if model_supports_vision(m))
        if self._api_key:
            ordered.extend(m for m in NIM_MODEL_PRESETS if model_supports_vision(m))
        if is_groq_model(self._model) and self._groq_api_key:
            ordered.extend(m for m in GROQ_MODEL_PRESETS if model_supports_vision(m))
        if not ordered and self._groq_api_key:
            ordered.append("qwen/qwen3.8-27b")
        if self._model in ordered:
            ordered = [self._model] + [m for m in ordered if m != self._model]
        fresh = [m for m in ordered if self._rate_limited_until.get(m, 0.0) <= now]
        cooled = [m for m in ordered if m not in fresh]
        return fresh + cooled

    def set_http_client_getter(self, getter: Optional[Callable[[], httpx.Client]]) -> None:
        with self._lock:
            self._http_getter = getter
            if getter is not None and self._owns_http and self._http is not None:
                try:
                    self._http.close()
                except Exception:
                    pass
                self._http = None
                self._owns_http = False

    def close(self) -> None:
        with self._lock:
            if self._owns_http and self._http is not None:
                try:
                    self._http.close()
                except Exception:
                    pass
                self._http = None

    def ground(self, instruction: str, action: str = "left_click") -> dict[str, Any]:
        if not self._api_key and not self._groq_api_key and not self._orca_api_key:
            return {"error": "Missing ORCAROUTER_API_KEY / NVIDIA_API_KEY / GROQ_API_KEY"}

        with mss.mss() as sct:
            raw = sct.grab(sct.monitors[1])
            img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
        img.thumbnail((800, 450), Image.Resampling.BILINEAR)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=56)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")

        is_drag = action == "drag"
        schema_hint = (
            'JSON only: {"x":int,"y":int,"x2":int,"y2":int}'
            if is_drag
            else 'JSON only: {"x":int,"y":int}'
        )
        prompt = f"Target ({action}): {instruction}. 0-1000 coords. {schema_hint}"

        t0 = time.perf_counter()
        try:
            if self._http_getter is not None:
                client = self._http_getter()
            else:
                with self._lock:
                    if self._http is None:
                        self._http = _build_nim_http_client()
                        self._owns_http = True
                    client = self._http

            resp = None
            last_err = ""
            for cand_model in self._candidate_models():
                if is_orca_model(cand_model):
                    key, url = self._orca_api_key, self._orca_api_url
                elif is_groq_model(cand_model):
                    key, url = self._groq_api_key, self._groq_api_url
                else:
                    key, url = self._api_key, self._api_url
                if not key:
                    continue
                headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
                body = {
                    "model": cand_model,
                    "messages": [{
                        "role": "user",
                        "content": [
                            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                            {"type": "text", "text": prompt},
                        ],
                    }],
                    "max_tokens": 96,
                    "temperature": 0.0,
                    **_nim_thinking_kwargs(cand_model, False),
                }
                resp = client.post(url, headers=headers, json=body, timeout=20.0)
                if resp.status_code in (429, 404, 402, 503):
                    self._rate_limited_until[cand_model] = time.monotonic() + 60.0
                    last_err = f"Grounder HTTP {resp.status_code} on {cand_model}"
                    continue
                if resp.status_code == 200 and cand_model != self._model:
                    self._model = cand_model
                break

            ms = round((time.perf_counter() - t0) * 1000.0, 1)
            if resp is None or resp.status_code != 200:
                return {"error": last_err or (f"Grounder HTTP {resp.status_code}: {resp.text[:120]}" if resp else "Grounder failed")}
            msg_obj = ((resp.json().get("choices") or [{}])[0]).get("message", {}) or {}
            text = (msg_obj.get("content") or msg_obj.get("reasoning_content") or "").strip()
            match = re.search(r"\{[^{}]*\}", text, re.DOTALL)
            if not match:
                return {"error": f"Grounder returned non-JSON: {text[:100]}"}
            parsed = json.loads(match.group(0))
            def _scalar_int(v: Any) -> int:
                while isinstance(v, (list, tuple)) and v:
                    v = v[0]
                return int(round(float(v)))

            out: dict[str, Any] = {
                "x": _scalar_int(parsed["x"]),
                "y": _scalar_int(parsed["y"]),
                "latency_ms": ms,
            }
            if "x2" in parsed and "y2" in parsed:
                out["x2"] = _scalar_int(parsed["x2"])
                out["y2"] = _scalar_int(parsed["y2"])
            return out
        except Exception as exc:
            return {"error": f"Grounder failed: {exc}"}


class QwenEngine:
    """Runs NIM VLMs (Qwen 4 35B / Inkling 2 Mini) over persistent warm HTTP/2."""

    def __init__(
        self,
        cfg: QwenConfig,
        on_event: Callable[[str, str], None],
        executor: Optional[DesktopActionExecutor] = None,
        scanner: Optional[UIAScanner] = None,
        logger: Optional[SessionLogger] = None,
        verifier: Optional[DecisionVerifier] = None,
        on_working_changed: Optional[Callable[[bool], None]] = None,
        on_model_changed: Optional[Callable[[str], None]] = None,
        on_telemetry: Optional[Callable[[dict[str, Any]], None]] = None,
        initial_thinking: bool = False,
        initial_effort: Optional[str] = None,
        initial_mode: str = "computer_use",
    ) -> None:
        self._cfg = cfg
        self._cfg.model = resolve_nim_model(self._cfg.model)
        self._on_event = on_event
        self._executor = executor
        self._scanner = scanner
        self._logger = logger
        self._verifier = verifier
        self._on_working_changed = on_working_changed
        self._on_model_changed = on_model_changed
        self._on_telemetry = on_telemetry

        self._effort = normalize_thinking_level(
            initial_effort if initial_effort is not None else ("LOW" if initial_thinking else "MINIMAL")
        )
        self._thinking_enabled = bool(initial_thinking) or self._effort != "MINIMAL"
        if not self._thinking_enabled:
            self._effort = "MINIMAL"
        self._mode = normalize_qwen_mode(initial_mode)
        self._active = False
        self._user_typing = False
        self._overlay_hwnd = 0
        self._last_agent_hwnd = 0
        self._req_epoch = 0

        self._stop_event = threading.Event()
        self._queue: queue.Queue[tuple[int, str]] = queue.Queue()
        self._thread: Optional[threading.Thread] = None
        self._keepalive_thread: Optional[threading.Thread] = None
        self._sct: Optional[mss.mss] = None
        self._http_lock = threading.RLock()
        self._http: Optional[httpx.Client] = None
        self._last_http_at = 0.0
        self._rate_limited_until: dict[str, float] = {}
        self._normal_history: list[dict[str, Any]] = []
        self._cu_turns: list[dict[str, Any]] = []

    @property
    def active_nim_model(self) -> str:
        return self._cfg.model

    @property
    def effort_level(self) -> str:
        return self._effort

    def _tel(self, **event: Any) -> None:
        if self._on_telemetry is not None:
            try:
                self._on_telemetry(event)
            except Exception:
                pass

    def _ensure_http(self, reset: bool = False) -> httpx.Client:
        with self._http_lock:
            if reset and self._http is not None:
                try:
                    self._http.close()
                except Exception:
                    pass
                self._http = None
            if self._http is None:
                self._http = _build_nim_http_client()
            return self._http

    def _close_http(self) -> None:
        with self._http_lock:
            if self._http is not None:
                try:
                    self._http.close()
                except Exception:
                    pass
                self._http = None

    def _ping_keepalive(self) -> None:
        try:
            client = self._ensure_http()
            if is_openrouter_model(self._cfg.model) and self._cfg.openrouter_api_key:
                client.get(
                    OPENROUTER_MODELS_ENDPOINT,
                    headers={"Authorization": f"Bearer {self._cfg.openrouter_api_key}", "User-Agent": _OPENROUTER_UA},
                    timeout=6.0,
                )
            elif is_orca_model(self._cfg.model) and self._cfg.orca_api_key:
                client.get(
                    ORCA_MODELS_ENDPOINT,
                    headers={"Authorization": f"Bearer {self._cfg.orca_api_key}"},
                    timeout=6.0,
                )
            elif is_groq_model(self._cfg.model) and self._cfg.groq_api_key:
                client.get(
                    GROQ_MODELS_ENDPOINT,
                    headers={"Authorization": f"Bearer {self._cfg.groq_api_key}"},
                    timeout=6.0,
                )
            elif self._cfg.api_key:
                client.get(NIM_MODELS_ENDPOINT, timeout=6.0)
            self._last_http_at = time.monotonic()
        except Exception:
            pass

    def _keepalive_loop(self) -> None:
        self._ping_keepalive()
        while not self._stop_event.wait(45.0):
            if not self._active:
                continue
            if (time.monotonic() - self._last_http_at) >= 42.0:
                self._ping_keepalive()

    def set_nim_model(self, model_or_alias: str) -> str:
        new_model = resolve_nim_model(model_or_alias)
        self._rate_limited_until.pop(new_model, None)
        if new_model != self._cfg.model:
            self._cfg.model = new_model
            if self._logger is not None:
                self._logger.log("NIM_MODEL", new_model)
            self._tel(type="state", model=new_model)
            self._tel(type="timeline", stage="CFG", detail=f"Model -> {new_model}", outcome="INFO")
            if self._on_model_changed is not None:
                try:
                    self._on_model_changed(new_model)
                except Exception:
                    pass
        if self._active:
            self._emit_mode_metric()
        return self._cfg.model

    def cycle_nim_model(self) -> str:
        presets = [m for m in (self._cfg.fallback_models or (ORCA_MODEL_PRESETS + NIM_MODEL_PRESETS + GROQ_MODEL_PRESETS)) if self._has_key_for_model(m)]
        if not presets:
            presets = list(ORCA_MODEL_PRESETS + NIM_MODEL_PRESETS)
        if self._cfg.model in presets:
            idx = (presets.index(self._cfg.model) + 1) % len(presets)
            return self.set_nim_model(presets[idx])
        return self.set_nim_model(presets[0])

    def _has_key_for_model(self, model: str) -> bool:
        if is_openrouter_model(model):
            return bool(self._cfg.openrouter_api_key)
        if is_orca_model(model):
            return bool(self._cfg.orca_api_key)
        if is_groq_model(model):
            return bool(self._cfg.groq_api_key)
        return bool(self._cfg.api_key)

    def _endpoint_and_key(self, model: str) -> tuple[str, str, str]:
        if is_openrouter_model(model):
            return "openrouter", self._cfg.openrouter_api_url, self._cfg.openrouter_api_key
        if is_orca_model(model):
            return "orca", self._cfg.orca_api_url, self._cfg.orca_api_key
        if is_groq_model(model):
            return "groq", self._cfg.groq_api_url, self._cfg.groq_api_key
        return "nim", self._cfg.api_url, self._cfg.api_key

    def _candidate_models(self) -> list[str]:
        now = time.monotonic()
        if is_openrouter_model(self._cfg.model):
            same = [m for m in OPENROUTER_MODEL_PRESETS if self._has_key_for_model(m)]
            other = [m for m in (ORCA_MODEL_PRESETS + NIM_MODEL_PRESETS + GROQ_MODEL_PRESETS) if self._has_key_for_model(m)]
        elif is_orca_model(self._cfg.model):
            same = [m for m in ORCA_MODEL_PRESETS if self._has_key_for_model(m)]
            other = [m for m in (OPENROUTER_MODEL_PRESETS + NIM_MODEL_PRESETS + GROQ_MODEL_PRESETS) if self._has_key_for_model(m)]
        elif is_groq_model(self._cfg.model):
            same = [m for m in GROQ_MODEL_PRESETS if self._has_key_for_model(m)]
            other = [m for m in (ORCA_MODEL_PRESETS + OPENROUTER_MODEL_PRESETS + NIM_MODEL_PRESETS) if self._has_key_for_model(m)]
        else:
            same = [m for m in NIM_MODEL_PRESETS if self._has_key_for_model(m)]
            other = [m for m in (ORCA_MODEL_PRESETS + OPENROUTER_MODEL_PRESETS + GROQ_MODEL_PRESETS) if self._has_key_for_model(m)]
        ordered = [self._cfg.model] + [m for m in same + other if m != self._cfg.model]
        ordered = [m for m in ordered if self._has_key_for_model(m)]
        fresh = [m for m in ordered if self._rate_limited_until.get(m, 0.0) <= now]
        cooled = [m for m in ordered if m not in fresh]
        return fresh + cooled

    @staticmethod
    def _parse_reset_seconds(raw_val: Optional[str], default_s: float = 45.0) -> float:
        if not raw_val:
            return default_s
        s = str(raw_val).strip().lower()
        try:
            if s.endswith("ms"):
                return max(1.0, float(s[:-2]) / 1000.0)
            total = 0.0
            for num, unit in re.findall(r"(\d+(?:\.\d+)?)([hms])", s):
                v = float(num)
                total += v * 3600.0 if unit == "h" else (v * 60.0 if unit == "m" else v)
            if total > 0:
                return min(120.0, max(2.0, total))
            return max(2.0, float(s))
        except Exception:
            return default_s

    @staticmethod
    def _prepare_messages_for_model(
        messages: list[dict[str, Any]], model: str
    ) -> list[dict[str, Any]]:
        """Drop image_url blocks automatically when targeting a text-only model (e.g. gpt-oss-120b)."""
        if model_supports_vision(model):
            return messages
        cleaned: list[dict[str, Any]] = []
        for m in messages:
            content = m.get("content")
            if isinstance(content, list):
                txt = " ".join(p.get("text", "") for p in content if p.get("type") == "text").strip()
                cleaned.append({**m, "content": txt or "[Desktop text context]"})
            else:
                cleaned.append(m)
        return cleaned

    def _set_working(self, working: bool) -> None:
        if self._on_working_changed is not None:
            try:
                self._on_working_changed(bool(working))
            except Exception:
                pass

    def activate(self) -> None:
        self._active = True
        self._stop_event.clear()
        self._ensure_http()
        if self._scanner is not None:
            self._scanner.start()
        if not self._thread or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._worker_loop, daemon=True, name="qwen-nim")
            self._thread.start()
        if not self._keepalive_thread or not self._keepalive_thread.is_alive():
            self._keepalive_thread = threading.Thread(
                target=self._keepalive_loop, daemon=True, name="nim-keepalive"
            )
            self._keepalive_thread.start()
        self._emit("status", "ready")
        self._emit_mode_metric()

    def deactivate(self) -> None:
        self._active = False
        self._req_epoch += 1
        while not self._queue.empty():
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break

    def stop(self) -> None:
        self.deactivate()
        self._stop_event.set()
        self._queue.put((self._req_epoch, ""))
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        if self._keepalive_thread and self._keepalive_thread.is_alive():
            self._keepalive_thread.join(timeout=1.0)
        self._close_http()

    def set_thinking(self, enabled: bool) -> None:
        self._thinking_enabled = bool(enabled)
        if not self._thinking_enabled:
            self._effort = "MINIMAL"
        elif self._effort == "MINIMAL":
            self._effort = "LOW"
        if self._logger is not None:
            self._logger.log("QWEN_THINKING", f"{self._thinking_enabled} ({self._effort})")
        self._tel(type="state", effort=self._effort)
        self._tel(
            type="timeline",
            stage="CFG",
            detail=f"NIM Thinking {'ON' if self._thinking_enabled else 'OFF'} ({self._effort})",
            outcome="INFO",
        )
        if self._active:
            self._emit_mode_metric()

    def set_effort(self, level: str) -> str:
        norm = normalize_thinking_level(level)
        self._effort = norm
        self._thinking_enabled = norm != "MINIMAL"
        if self._logger is not None:
            self._logger.log("NIM_EFFORT", f"{norm} (think={self._thinking_enabled})")
        self._tel(type="state", effort=norm)
        self._tel(type="timeline", stage="CFG", detail=f"Thinking effort -> {norm}", outcome="INFO")
        if self._active:
            self._emit_mode_metric()
        return norm

    def set_mode(self, mode: str) -> None:
        norm = normalize_qwen_mode(mode)
        if norm != self._mode:
            self._mode = norm
            self._req_epoch += 1
            self._normal_history.clear()
            if self._logger is not None:
                self._logger.log("QWEN_MODE", norm)
        if self._active:
            self._emit_mode_metric()

    def set_user_typing(self, typing: bool) -> None:
        self._user_typing = typing

    def set_overlay_hwnd(self, hwnd: int) -> None:
        self._overlay_hwnd = hwnd

    def send_text(self, text: str) -> None:
        cleaned = text.strip()
        if not cleaned or not self._active:
            return
        self._req_epoch += 1
        while not self._queue.empty():
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
        self._emit("user_text", cleaned)
        self._emit("status", "thinking")
        self._queue.put((self._req_epoch, cleaned))

    def _emit(self, kind: str, payload: str = "") -> None:
        if self._logger is not None and kind not in ("qwen_metric",):
            self._logger.log(f"QWEN_{kind.upper()}", payload)
        try:
            self._on_event(kind, payload)
        except Exception:
            pass

    def _emit_mode_metric(self, latency_s: Optional[float] = None, total_tok: Optional[int] = None) -> None:
        think_lbl = "Think ON" if self._thinking_enabled else "Think OFF"
        mode_lbl = "CU Agent" if self._mode == "computer_use" else "Normal"
        prov_lbl = "Orca" if is_orca_model(self._cfg.model) else ("Groq" if is_groq_model(self._cfg.model) else "NIM")
        if latency_s is not None and total_tok is not None:
            fmt_tok = f"{total_tok / 1000:.1f}k" if total_tok >= 1000 else str(total_tok)
            msg = f"· {mode_lbl} · {think_lbl} · {latency_s:.2f}s · {fmt_tok} tok"
        else:
            msg = f"· {mode_lbl} · {think_lbl} · {prov_lbl}"
        self._emit("qwen_metric", msg)

    def _capture_frame_bundle(self, reason: str, refresh_uia: bool = False) -> tuple[str, np.ndarray]:
        t0 = time.perf_counter()
        if self._sct is None:
            self._sct = mss.mss()
        monitor = self._sct.monitors[1]
        raw = self._sct.grab(monitor)
        img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
        thumb = np.asarray(img.resize((64, 36)).convert("L"), dtype=np.int16)
        use_compact = is_compact_model(self._cfg.model)
        max_w = self._cfg.groq_max_width if use_compact else self._cfg.max_width
        max_h = self._cfg.groq_max_height if use_compact else self._cfg.max_height
        q = self._cfg.groq_jpeg_quality if use_compact else self._cfg.jpeg_quality
        img.thumbnail((max_w, max_h), Image.Resampling.BILINEAR)
        if refresh_uia and self._scanner is not None:
            self._scanner.trigger_refresh()
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=q)
        raw_bytes = buf.getvalue()
        cap_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        if self._logger is not None:
            self._logger.log_frame(raw_bytes, reason=reason)
        kb = len(raw_bytes) / 1024.0
        self._tel(type="state", frame_stats=f"{img.width}x{img.height} {kb:.0f}KB ({cap_ms:.0f}ms)")
        self._tel(
            type="timeline",
            stage="FRAME",
            detail=f"{reason}: {img.width}x{img.height} ({kb:.0f}KB)",
            outcome="OK",
            latency_ms=cap_ms,
        )
        return base64.b64encode(raw_bytes).decode("ascii"), thumb

    def _capture_screen(self, reason: str, refresh_uia: bool = False) -> str:
        b64, _ = self._capture_frame_bundle(reason=reason, refresh_uia=refresh_uia)
        return b64

    def _crop_region_b64(self, x1: int, y1: int, x2: int, y2: int) -> tuple[str, str]:
        if self._sct is None:
            self._sct = mss.mss()
        monitor = self._sct.monitors[1]
        raw = self._sct.grab(monitor)
        img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
        sw, sh = img.size
        nx1 = max(0, min(980, min(int(x1), int(x2))))
        ny1 = max(0, min(980, min(int(y1), int(y2))))
        nx2 = max(nx1 + 20, min(1000, max(int(x1), int(x2))))
        ny2 = max(ny1 + 20, min(1000, max(int(y1), int(y2))))
        left = int(round(nx1 * sw / 1000.0))
        top = int(round(ny1 * sh / 1000.0))
        right = int(round(nx2 * sw / 1000.0))
        bottom = int(round(ny2 * sh / 1000.0))
        crop = img.crop((left, top, right, bottom))
        if crop.width < 480 and crop.height < 360:
            crop = crop.resize((crop.width * 2, crop.height * 2), Image.Resampling.LANCZOS)
        else:
            crop.thumbnail((960, 720), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        crop.save(buf, format="JPEG", quality=82)
        raw_bytes = buf.getvalue()
        if self._logger is not None:
            self._logger.log_frame(raw_bytes, reason="qwen_zoom")
        desc = f"[{nx1},{ny1}]..[{nx2},{ny2}] ({left},{top})..({right},{bottom})"
        return base64.b64encode(raw_bytes).decode("ascii"), desc

    def _uia_hint_line(self, limit: int = 14) -> str:
        if self._scanner is None:
            return ""
        elems, (sw, sh) = self._scanner.get_snapshot()
        self._tel(type="state", uia_stats=f"{len(elems)} controls")
        if not elems or sw <= 0 or sh <= 0:
            return ""
        seen: set[str] = set()
        items: list[str] = []
        for el in elems:
            label = (el.name or el.auto_id or "").strip().replace("\n", " ")
            if not label or len(label) < 2:
                continue
            key = label.lower()[:28]
            if key in seen:
                continue
            seen.add(key)
            nx = int(round(el.cx * 1000.0 / sw))
            ny = int(round(el.cy * 1000.0 / sh))
            short = label[:24] + (".." if len(label) > 24 else "")
            items.append(f'"{short}"@[{nx},{ny}]')
            if len(items) >= limit:
                break
        return ("Controls: " + ", ".join(items)) if items else ""

    def _post_chat(
        self,
        messages: list[dict[str, Any]],
        tools: Optional[list[dict[str, Any]]] = None,
        temperature: float = 0.0,
        on_delta: Optional[Callable[[str], None]] = None,
        force_thinking: Optional[bool] = None,
        max_tokens: int = 768,
    ) -> tuple[dict[str, Any], float]:
        if not self._cfg.api_key and not self._cfg.groq_api_key and not self._cfg.orca_api_key and not self._cfg.openrouter_api_key:
            raise RuntimeError("Missing OPENROUTER_API_KEY, ORCAROUTER_API_KEY, NVIDIA_API_KEY, and GROQ_API_KEY")
        use_thinking = self._thinking_enabled if force_thinking is None else bool(force_thinking)
        eff_for_call = (self._effort if self._effort != "MINIMAL" else "LOW") if use_thinking else "MINIMAL"
        candidates = self._candidate_models()
        if not candidates:
            raise RuntimeError("No API key configured for the selected model provider")
        last_err: Optional[str] = None

        for cand_model in candidates:
            prov, post_url, post_key = self._endpoint_and_key(cand_model)
            if not post_key:
                continue
            headers = {
                "Authorization": f"Bearer {post_key}",
                "Content-Type": "application/json",
            }
            if prov == "openrouter":
                headers.update({
                    "Accept": "application/json",
                    "User-Agent": _OPENROUTER_UA,
                    "HTTP-Referer": "https://localhost",
                    "X-OpenRouter-Title": "free-drive",
                })
            prep_msgs = self._prepare_messages_for_model(messages, cand_model)
            eff_max_tok = max(max_tokens, 1024) if "intellect-4" in cand_model.lower() else max_tokens
            body: dict[str, Any] = {
                "model": cand_model,
                "messages": prep_msgs,
                "max_tokens": eff_max_tok,
                "temperature": temperature,
                "stream": True,
                **_nim_thinking_kwargs(cand_model, use_thinking, eff_for_call),
            }
            if prov in ("nim", "orca", "openrouter"):
                body["stream_options"] = {"include_usage": True}
            if tools:
                body["tools"] = tools
                body["tool_choice"] = "auto"

            for attempt in range(2):
                client = self._ensure_http(reset=(attempt == 1))
                t0 = time.perf_counter()
                ttft_ms: Optional[float] = None
                think_ttft_ms: Optional[float] = None
                content_parts: list[str] = []
                thought_parts: list[str] = []
                tc_map: dict[int, dict[str, Any]] = {}
                usage: dict[str, Any] = {}
                in_think_tag = False
                tag_carry = ""
                self._tel(type="thought_begin", model=cand_model, effort=eff_for_call)

                def _emit_thought(tchunk: str) -> None:
                    nonlocal think_ttft_ms
                    if not tchunk:
                        return
                    if think_ttft_ms is None:
                        think_ttft_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    thought_parts.append(tchunk)
                    self._tel(type="thought_delta", text=tchunk, model=cand_model, effort=eff_for_call)

                def _emit_answer(achunk: str) -> None:
                    nonlocal ttft_ms
                    if not achunk:
                        return
                    if ttft_ms is None:
                        ttft_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    content_parts.append(achunk)
                    if on_delta is not None:
                        on_delta(achunk)

                try:
                    with client.stream("POST", post_url, headers=headers, json=body, timeout=35.0) as resp:
                        self._last_http_at = time.monotonic()
                        rem_tok = resp.headers.get("x-ratelimit-remaining-tokens")
                        lim_tok = resp.headers.get("x-ratelimit-limit-tokens")
                        rem_req = resp.headers.get("x-ratelimit-remaining-requests")
                        if rem_tok and lim_tok:
                            req_s = f" | {rem_req} req" if rem_req else ""
                            self._tel(type="state", quota_info=f"{rem_tok}/{lim_tok} tok{req_s}")
                        if resp.status_code in (429, 404, 402, 503):
                            err_body = resp.read().decode("utf-8", errors="replace")
                            cool_s = self._parse_reset_seconds(
                                resp.headers.get("retry-after") or resp.headers.get("x-ratelimit-reset-tokens"),
                                default_s=45.0,
                            )
                            self._rate_limited_until[cand_model] = time.monotonic() + cool_s
                            last_err = f"{prov.upper()} HTTP {resp.status_code} ({cand_model}, reset {cool_s:.0f}s): {err_body[:120]}"
                            ms_e = round((time.perf_counter() - t0) * 1000.0, 1)
                            if self._logger is not None and hasattr(self._logger, "log_trace"):
                                self._logger.log_trace(
                                    "MODEL_CALL", role="qwen_chat", provider=prov, endpoint=post_url,
                                    model=cand_model, http_status=resp.status_code, ttft_ms=ms_e, total_ms=ms_e,
                                    request=body, response=err_body[:1200], error=last_err,
                                )
                            self._tel(
                                type="timeline",
                                stage="MODEL",
                                detail=f"{cand_model} HTTP {resp.status_code} (cooldown {cool_s:.0f}s)",
                                outcome="WARN",
                                latency_ms=ms_e,
                            )
                            break
                        if resp.status_code != 200:
                            err_body = resp.read().decode("utf-8", errors="replace")
                            ms_e = round((time.perf_counter() - t0) * 1000.0, 1)
                            err_s = f"{prov.upper()} HTTP {resp.status_code}: {err_body[:160]}"
                            if self._logger is not None and hasattr(self._logger, "log_trace"):
                                self._logger.log_trace(
                                    "MODEL_CALL", role="qwen_chat", provider=prov, endpoint=post_url,
                                    model=cand_model, http_status=resp.status_code, ttft_ms=ms_e, total_ms=ms_e,
                                    request=body, response=err_body[:1500], error=err_s,
                                )
                            raise RuntimeError(err_s)
                        for raw_line in resp.iter_lines():
                            if not raw_line or not raw_line.startswith("data:"):
                                continue
                            data_str = raw_line[5:].strip()
                            if data_str == "[DONE]":
                                break
                            try:
                                chunk = json.loads(data_str)
                            except json.JSONDecodeError:
                                continue
                            if chunk.get("usage"):
                                usage = chunk["usage"]
                            elif (chunk.get("x_groq") or {}).get("usage"):
                                usage = chunk["x_groq"]["usage"]
                            choices = chunk.get("choices") or []
                            if not choices:
                                continue
                            delta = choices[0].get("delta") or {}
                            rtxt = delta.get("reasoning_content") or delta.get("reasoning")
                            if rtxt:
                                _emit_thought(rtxt)
                            txt = delta.get("content")
                            if txt:
                                buf = tag_carry + txt
                                tag_carry = ""
                                while buf:
                                    if not in_think_tag:
                                        open_idx = buf.find("<think>")
                                        if open_idx != -1:
                                            if open_idx > 0:
                                                _emit_answer(buf[:open_idx])
                                            in_think_tag = True
                                            buf = buf[open_idx + 7:]
                                            continue
                                        # Hold possible partial '<think>' suffix
                                        if "<" in buf[max(0, len(buf) - 7):]:
                                            lt = buf.rfind("<")
                                            if "<think>".startswith(buf[lt:]):
                                                _emit_answer(buf[:lt])
                                                tag_carry = buf[lt:]
                                                break
                                        _emit_answer(buf)
                                        break
                                    else:
                                        close_idx = buf.find("</think>")
                                        if close_idx != -1:
                                            if close_idx > 0:
                                                _emit_thought(buf[:close_idx])
                                            in_think_tag = False
                                            buf = buf[close_idx + 8:]
                                            continue
                                        if "<" in buf[max(0, len(buf) - 8):]:
                                            lt = buf.rfind("<")
                                            if "</think>".startswith(buf[lt:]):
                                                _emit_thought(buf[:lt])
                                                tag_carry = buf[lt:]
                                                break
                                        _emit_thought(buf)
                                        break
                            for tc_delta in delta.get("tool_calls") or []:
                                if ttft_ms is None:
                                    ttft_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                                idx = int(tc_delta.get("index", 0))
                                entry = tc_map.setdefault(
                                    idx,
                                    {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                                )
                                if tc_delta.get("id"):
                                    entry["id"] = tc_delta["id"]
                                fn_d = tc_delta.get("function") or {}
                                if fn_d.get("name"):
                                    entry["function"]["name"] += fn_d["name"]
                                if fn_d.get("arguments"):
                                    entry["function"]["arguments"] += fn_d["arguments"]
                    if tag_carry:
                        if in_think_tag:
                            _emit_thought(tag_carry)
                        else:
                            _emit_answer(tag_carry)
                    elapsed_s = time.perf_counter() - t0
                    total_ms = round(elapsed_s * 1000.0, 1)
                    eff_ttft = ttft_ms if ttft_ms is not None else (think_ttft_ms if think_ttft_ms is not None else total_ms)
                    if cand_model != self._cfg.model:
                        prev_m = self._cfg.model
                        self._cfg.model = cand_model
                        if self._on_model_changed is not None:
                            try:
                                self._on_model_changed(cand_model)
                            except Exception:
                                pass
                        self._tel(type="state", model=cand_model)
                        self._emit("error", f"{prev_m} rate-limited -> switched to {cand_model}")
                    self._tel(
                        type="thought_end",
                        ttft_ms=think_ttft_ms or eff_ttft,
                        total_ms=total_ms,
                        note=f"(No reasoning tokens emitted; effort={eff_for_call})",
                    )
                    tool_calls = [tc_map[k] for k in sorted(tc_map)]
                    tc_desc = ""
                    if tool_calls:
                        fn0 = tool_calls[0].get("function", {})
                        tc_desc = f"tool={fn0.get('name')} {str(fn0.get('arguments', ''))[:70]}"
                    else:
                        tc_desc = f"text={''.join(content_parts).strip()[:70]!r}"
                    tot_tok = usage.get("total_tokens")
                    self._tel(
                        type="state",
                        last_ttft_ms=eff_ttft,
                        last_total_ms=total_ms,
                        last_tokens=tot_tok,
                    )
                    self._tel(
                        type="timeline",
                        stage="MODEL",
                        detail=f"{cand_model} (ttft={eff_ttft:.0f}ms, eff={eff_for_call}) -> {tc_desc}",
                        outcome="OK",
                        latency_ms=total_ms,
                    )
                    if self._logger is not None:
                        self._logger.log(
                            "QWEN_TIMING",
                            f"model={cand_model} ttft={eff_ttft}ms think_ttft={think_ttft_ms} "
                            f"total={total_ms:.1f}ms think={use_thinking} effort={eff_for_call} "
                            f"thoughts={len(''.join(thought_parts))}c",
                        )
                    msg: dict[str, Any] = {"content": "".join(content_parts)}
                    if thought_parts:
                        msg["reasoning_content"] = "".join(thought_parts)
                    if tool_calls:
                        msg["tool_calls"] = tool_calls
                    if self._logger is not None and hasattr(self._logger, "log_trace"):
                        self._logger.log_trace(
                            "MODEL_CALL", role="qwen_chat", provider=prov, endpoint=post_url,
                            model=cand_model, http_status=200, ttft_ms=eff_ttft, total_ms=total_ms,
                            usage=usage, request=body, response=msg,
                        )
                    return {"choices": [{"message": msg}], "usage": usage}, elapsed_s
                except (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError, httpx.ConnectError) as net_exc:
                    if attempt == 0 and not content_parts and not tc_map and not thought_parts:
                        last_err = str(net_exc)
                        continue
                    raise

        raise RuntimeError(last_err or "All Groq/NIM models rate-limited (HTTP 429)")

    def _format_cu_memory(self, max_turns: int = 5) -> str:
        if not self._cu_turns:
            return ""
        lines = ["[Recent Session Memory — remember prior context & follow-ups]"]
        for idx, item in enumerate(self._cu_turns[-max_turns:], 1):
            steps_txt = "; ".join(item.get("steps", [])[-4:]) or "no tool steps"
            reply_txt = f" | reply={item['reply']!r}" if item.get("reply") else ""
            lines.append(
                f"{idx}. Task={item['task']!r} [{item['outcome']}] -> {steps_txt}{reply_txt}"
            )
        return "\n".join(lines)

    def _record_cu_turn(
        self, task: str, steps: list[str], outcome: str, reply: str = ""
    ) -> None:
        clean_task = " ".join(str(task or "").split()).strip()
        if not clean_task:
            return
        self._cu_turns.append({
            "task": clean_task[:160],
            "steps": [s[:90] for s in steps[-6:]],
            "outcome": outcome,
            "reply": " ".join(reply.split())[:100] if reply else "",
        })
        if len(self._cu_turns) > 8:
            self._cu_turns = self._cu_turns[-8:]

    @staticmethod
    def _trim_cu_history(messages: list[dict[str, Any]], keep_tail: int = 10) -> list[dict[str, Any]]:
        """Pin initial task message (index 0) and keep latest cleanly aligned conversation tail."""
        if len(messages) <= keep_tail + 1:
            return messages
        start = max(1, len(messages) - keep_tail)
        # Advance start to a clean user message boundary so assistant(tool_calls)->tool stays intact
        while start < len(messages) and messages[start].get("role") != "user":
            start += 1
        if start >= len(messages):
            return messages[:1] + messages[-keep_tail:]
        if start <= 1:
            return messages
        omitted = start - 1
        bridge = {
            "role": "user",
            "content": f"[... {omitted} earlier intermediate turns compacted; stay aligned with original Task above and latest observation below ...]",
        }
        # Avoid back-to-back user messages by merging note if needed; role='user' followed by 'user' is valid,
        # or only insert bridge when messages[start] follows index 0 cleanly.
        return [messages[0], bridge] + messages[start:]

    @staticmethod
    def _strip_old_images(messages: list[dict[str, Any]], keep_last_images: int = 1) -> list[dict[str, Any]]:
        """Drop older base64 images from chat history so multi-turn latency stays low."""
        img_indices: list[int] = []
        for idx, msg in enumerate(messages):
            content = msg.get("content")
            if isinstance(content, list) and any(p.get("type") == "image_url" for p in content):
                img_indices.append(idx)
        keep_set = set(img_indices[-keep_last_images:]) if keep_last_images > 0 else set()

        pruned: list[dict[str, Any]] = []
        for idx, msg in enumerate(messages):
            content = msg.get("content")
            if isinstance(content, list) and idx not in keep_set:
                text_parts = [p.get("text", "") for p in content if p.get("type") == "text"]
                summary_txt = " ".join(t for t in text_parts if t).strip() or "[earlier screen]"
                pruned.append({**msg, "content": summary_txt})
            else:
                pruned.append(msg)
        return pruned

    def _worker_loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                try:
                    epoch, text = self._queue.get(timeout=0.5)
                except queue.Empty:
                    continue
                if self._stop_event.is_set() or not text or epoch != self._req_epoch or not self._active:
                    continue
                t_req = time.perf_counter()
                if self._logger is not None and hasattr(self._logger, "log_trace"):
                    self._logger.log_trace(
                        "USER_REQUEST", prompt=text, backend="qwen", model=self._cfg.model, mode=self._mode
                    )
                try:
                    if self._mode == "computer_use":
                        self._run_computer_use(epoch, text)
                    else:
                        self._run_normal(epoch, text)
                    if self._logger is not None and hasattr(self._logger, "log_trace"):
                        self._logger.log_trace(
                            "REQUEST_END", status="done", route=f"qwen_{self._mode}",
                            total_ms=round((time.perf_counter() - t_req) * 1000.0, 1),
                        )
                except Exception as exc:
                    if self._logger is not None and hasattr(self._logger, "log_trace"):
                        self._logger.log_trace(
                            "REQUEST_END", status="error", route=f"qwen_{self._mode}",
                            error=f"{type(exc).__name__}: {exc}",
                            total_ms=round((time.perf_counter() - t_req) * 1000.0, 1),
                        )
                    if epoch == self._req_epoch and self._active:
                        self._emit("error", str(exc))
                        self._emit("status", "ready")
        finally:
            if self._sct is not None:
                try:
                    self._sct.close()
                except Exception:
                    pass
                self._sct = None
            self._close_http()

    def _run_normal(self, epoch: int, text: str) -> None:
        b64 = self._capture_screen(reason="qwen_user", refresh_uia=False)
        if epoch != self._req_epoch or not self._active:
            return

        self._normal_history.append({
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                {"type": "text", "text": text},
            ],
        })
        max_hist = 6 if is_compact_model(self._cfg.model) else 12
        if len(self._normal_history) > max_hist:
            self._normal_history = self._normal_history[-max_hist:]

        payload_msgs = [{"role": "system", "content": QWEN_NORMAL_SYSTEM}] + self._strip_old_images(
            self._normal_history, keep_last_images=1
        )
        streamed_any = False

        def on_chunk(chunk_txt: str) -> None:
            nonlocal streamed_any
            if epoch == self._req_epoch and self._active:
                streamed_any = True
                self._emit("ai_transcript", chunk_txt)

        max_norm_tok = 512 if is_compact_model(self._cfg.model) else 1024
        data, elapsed_s = self._post_chat(
            payload_msgs, tools=None, temperature=0.2, on_delta=on_chunk, max_tokens=max_norm_tok
        )
        if epoch != self._req_epoch or not self._active:
            return

        msg = (data.get("choices") or [{}])[0].get("message", {})
        reply = (msg.get("content") or "").strip() or "(No text returned)"
        self._normal_history.append({"role": "assistant", "content": reply})
        usage = data.get("usage", {})
        total_tok = usage.get("total_tokens")

        if not streamed_any:
            self._emit("ai_transcript", reply)
        self._emit("turn_complete", "")
        self._emit_mode_metric(latency_s=elapsed_s, total_tok=total_tok)
        self._emit("status", "ready")

    def _dispatch_cu_action(self, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        assert self._executor is not None
        action = str(args.get("action", "")).strip()
        coord = args.get("coordinate") or [500, 500]
        x = int(coord[0]) if len(coord) >= 1 else 500
        y = int(coord[1]) if len(coord) >= 2 else 500
        target_name = args.get("target_name")

        if action == "left_click":
            return "click", {"x": x, "y": y, "button": "left", "clicks": 1, "target_name": target_name}
        if action == "right_click":
            return "click", {"x": x, "y": y, "button": "right", "clicks": 1, "target_name": target_name}
        if action == "double_click":
            return "click", {"x": x, "y": y, "button": "left", "clicks": 2, "target_name": target_name}
        if action == "triple_click":
            return "click", {"x": x, "y": y, "button": "left", "clicks": 3, "target_name": target_name}
        if action == "middle_click":
            return "click", {"x": x, "y": y, "button": "middle", "clicks": 1, "target_name": target_name}
        if action == "mouse_move":
            return "move_mouse", {"x": x, "y": y, "target_name": target_name}
        if action == "left_click_drag":
            tcoord = args.get("target_coordinate")
            if not tcoord or len(tcoord) < 2:
                return "_error", {"status": "error", "error": "left_click_drag requires target_coordinate [x2, y2]"}
            return "drag", {"x1": x, "y1": y, "x2": int(tcoord[0]), "y2": int(tcoord[1])}
        if action == "scroll":
            raw_px = int(args.get("pixels", -3) or -3)
            dy = int(round(raw_px / 60.0)) if abs(raw_px) >= 50 else raw_px
            if dy == 0:
                dy = -3 if raw_px <= 0 else 3
            return "scroll", {"x": x, "y": y, "dy": dy}
        if action == "type":
            txt = str(args.get("text", ""))
            press_enter = bool(args.get("press_enter", False))
            if "coordinate" in args and args.get("coordinate") and len(args["coordinate"]) >= 2:
                return "click_and_type", {
                    "x": int(args["coordinate"][0]),
                    "y": int(args["coordinate"][1]),
                    "text": txt,
                    "press_enter": bool(args.get("press_enter", True)),
                    "target_name": target_name,
                }
            return "type_text", {"text": txt, "press_enter": press_enter}
        if action == "key":
            keys = args.get("keys")
            if isinstance(keys, list) and len(keys) >= 2:
                return "hotkey", {"keys": [str(k) for k in keys]}
            if isinstance(keys, list) and len(keys) == 1:
                return "press_key", {"key": str(keys[0])}
            key_txt = str(args.get("text", "")).strip()
            if "+" in key_txt and len(key_txt) > 1:
                parts = [k.strip() for k in key_txt.split("+") if k.strip()]
                return "hotkey", {"keys": parts}
            return "press_key", {"key": key_txt}
        if action == "wait":
            return "wait", {"ms": int(args.get("wait_ms", 800) or 800)}
        return "_error", {"status": "error", "error": f"Unsupported action: {action}"}

    def _dispatch_compact_tool(self, fn_name: str, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """Map ultra-compact Groq schemas (`cu`, `os`) to DesktopActionExecutor actions."""
        if fn_name == "os":
            t = str(args.get("t", "")).strip()
            a1 = str(args.get("a1", "") or "")
            a2 = str(args.get("a2", "") or "")
            if t == "open_app":
                return "open_app", {"app_name": a1}
            if t == "open_url":
                return "open_url", {"url": a1, **({"browser": a2} if a2 else {})}
            if t == "focus_window":
                return "focus_window", {"title_query": a1}
            if t == "window_control":
                return "window_control", {"action": a1, **({"title_query": a2} if a2 else {})}
            if t == "list_windows":
                return "list_windows", {}
            if t == "list_tabs":
                return "list_tabs", {"window_query": a1} if a1 else {}
            if t == "close_tab":
                return "close_tab", {"window_query": a1, "tab_numbers": a2} if a1 else {"tab_numbers": a2}
            if t == "read_file":
                return "read_file", {"path": a1}
            if t == "write_file":
                return "write_file", {"path": a1, "content": a2}
            if t == "list_dir":
                return "list_dir", {"path": a1}
            if t == "run_command":
                return "run_command", {"command": a1}
            if t == "clipboard":
                return "clipboard", {"action": a1 or "get", **({"text": a2} if a2 else {})}
            if t == "media_control":
                return "media_control", {"action": a1}
            return "_error", {"status": "error", "error": f"Unsupported os tool: {t}"}

        a = str(args.get("a", "")).strip()
        xy = args.get("xy") or [500, 500]
        x = int(xy[0]) if len(xy) >= 1 else 500
        y = int(xy[1]) if len(xy) >= 2 else 500
        label = args.get("n")
        if a == "click":
            return "click", {"x": x, "y": y, "button": "left", "clicks": 1, "target_name": label}
        if a == "rclick":
            return "click", {"x": x, "y": y, "button": "right", "clicks": 1, "target_name": label}
        if a == "dbl":
            return "click", {"x": x, "y": y, "button": "left", "clicks": 2, "target_name": label}
        if a == "drag":
            xy2 = args.get("xy2") or [x, y]
            return "drag", {"x1": x, "y1": y, "x2": int(xy2[0]), "y2": int(xy2[1])}
        if a == "scroll":
            dy = int(args.get("dy", -5) or -5)
            return "scroll", {"x": x, "y": y, "dy": dy}
        if a == "type":
            txt = str(args.get("txt", ""))
            if args.get("xy"):
                return "click_and_type", {"x": x, "y": y, "text": txt, "press_enter": True, "target_name": label}
            return "type_text", {"text": txt, "press_enter": False}
        if a == "key":
            ktxt = str(args.get("txt", "")).strip()
            if "+" in ktxt and len(ktxt) > 1:
                return "hotkey", {"keys": [p.strip() for p in ktxt.split("+") if p.strip()]}
            return "press_key", {"key": ktxt}
        return "_error", {"status": "error", "error": f"Unsupported cu action: {a}"}

    def _check_completion_with_verifier(
        self, task: str, claimed_summary: str, action_summaries: list[str]
    ) -> tuple[bool, Optional[str], str]:
        """Run Gemini Decision 2 completion check against a freshly captured frame."""
        if self._verifier is None or not self._verifier.enabled:
            self._tel(type="state", last_verify="OFF (skipped)")
            self._tel(
                type="timeline",
                stage="VERIFY",
                detail="Decision verifier OFF — skipped check",
                outcome="SKIP",
                latency_ms=0.0,
            )
            return True, None, "Verifier disabled (OFF)"
        verify_b64 = self._capture_screen(reason="qwen_verify", refresh_uia=True)
        dec = self._verifier.verify_task_done(
            task,
            verify_b64,
            "; ".join(action_summaries[-6:]),
            claimed_summary,
        )
        if self._logger is not None:
            self._logger.log("DECISION_VERIFY", dec.reason)
        tag = f"PASS {dec.completed_prob:.2f}" if dec.task_finished else f"NOT_DONE {dec.completed_prob:.2f}"
        self._emit("decision_check", tag)
        self._tel(type="state", last_verify=f"{tag} ({dec.latency_ms:.0f}ms)")
        self._tel(
            type="timeline",
            stage="VERIFY",
            detail=f"done={dec.completed_prob:.2f} blocker={dec.blocker_prob:.2f} | {dec.reason}",
            outcome="PASS" if dec.task_finished else "NOT_DONE",
            latency_ms=dec.latency_ms,
        )
        self._tel(
            type="feed",
            role="VERIFY",
            text=dec.reason,
            meta=f"{'PASS' if dec.task_finished else 'NOT_DONE'} {dec.latency_ms:.0f}ms",
        )
        return dec.task_finished, verify_b64, dec.reason

    def _run_computer_use(self, epoch: int, text: str) -> None:
        if self._executor is None:
            self._emit("error", "Action executor unavailable")
            self._emit("status", "ready")
            return

        self._set_working(True)
        outcome_status = "interrupted"
        final_reply = ""
        action_summaries: list[str] = []
        self._tel(type="state", active_goal=text[:120])
        try:
            b64, prev_thumb = self._capture_frame_bundle(reason="qwen_cu_start", refresh_uia=True)
            win_hwnd, win_title, win_proc = _get_foreground_window_info(self._overlay_hwnd)
            if win_hwnd and win_hwnd != self._overlay_hwnd:
                self._last_agent_hwnd = win_hwnd
            compact_mode = is_compact_model(self._cfg.model)
            uia_limit = 6 if compact_mode else 14
            ctx_parts = []
            if win_title:
                proc_tag = f" ({win_proc})" if win_proc else ""
                ctx_parts.append(f"Active: '{win_title}'{proc_tag}")
            uia_line = self._uia_hint_line(limit=uia_limit)
            if uia_line:
                ctx_parts.append(uia_line)
            ctx_suffix = ("\n" + " | ".join(ctx_parts)) if ctx_parts else ""
            mem_block = self._format_cu_memory(max_turns=3 if compact_mode else 5)
            mem_prefix = f"{mem_block}\n" if mem_block else ""

            history: list[dict[str, Any]] = [{
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                    {"type": "text", "text": f"{mem_prefix}Goal: {text}{ctx_suffix}"},
                ],
            }]

            actions_executed = 0
            used_gui_tools = False
            verify_retries = 0
            last_click_norm: Optional[tuple[int, int]] = None
            stuck_clicks = 0
            auto_think_next = False
            direct_os_tools = {
                "open_app", "open_url", "write_file", "read_file", "list_dir", "search_files",
                "list_windows", "focus_window", "window_control", "clipboard", "media_control", "run_command",
            }

            for _step in range(self._cfg.max_cu_steps):
                if epoch != self._req_epoch or not self._active or self._stop_event.is_set():
                    return

                compact_mode = is_compact_model(self._cfg.model)
                sys_prompt = GROQ_CU_SYSTEM if compact_mode else QWEN_CU_SYSTEM
                cu_all_tools = GROQ_COMPACT_TOOLS if compact_mode else (QWEN_CU_TOOLS + get_openai_direct_tools())
                keep_tail = 4 if compact_mode else 10
                max_step_tokens = 256 if compact_mode else 768

                payload_msgs = [{"role": "system", "content": sys_prompt}] + self._trim_cu_history(
                    self._strip_old_images(history, keep_last_images=1), keep_tail=keep_tail
                )
                use_think = True if auto_think_next else None
                auto_think_next = False
                data, elapsed_s = self._post_chat(
                    payload_msgs,
                    tools=cu_all_tools,
                    temperature=0.0,
                    force_thinking=use_think,
                    max_tokens=max_step_tokens,
                )
                if epoch != self._req_epoch or not self._active:
                    return

                usage = data.get("usage", {})
                self._emit_mode_metric(latency_s=elapsed_s, total_tok=usage.get("total_tokens"))

                msg = (data.get("choices") or [{}])[0].get("message", {})
                tcalls = msg.get("tool_calls") or []
                reply_text = (msg.get("content") or "").strip()

                if not tcalls:
                    is_clarifying = actions_executed == 0 and ("?" in reply_text)
                    need_verify = not is_clarifying and (used_gui_tools or actions_executed == 0)
                    if need_verify and self._verifier is not None and verify_retries < 3:
                        done, verify_b64, reason = self._check_completion_with_verifier(
                            text, reply_text, action_summaries
                        )
                        if not done and verify_b64 is not None:
                            verify_retries += 1
                            auto_think_next = True
                            history.append({"role": "assistant", "content": reply_text or ""})
                            history.append({
                                "role": "user",
                                "content": [
                                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{verify_b64}"}},
                                    {
                                        "type": "text",
                                        "text": (
                                            f"[Verification failed: task_finished=false ({reason})] "
                                            "The latest screenshot does NOT show the task completed yet. "
                                            "Do not stop—fix any mistake and finish the task."
                                        ),
                                    },
                                ],
                            })
                            continue
                    outcome_status = "done"
                    final_reply = reply_text or "Done."
                    self._emit("ai_transcript", final_reply)
                    self._emit("turn_complete", "")
                    self._emit("status", "ready")
                    return

                history.append({
                    "role": "assistant",
                    "content": reply_text or "",
                    "tool_calls": tcalls,
                })

                tc = tcalls[0]
                tc_id = tc.get("id", "cu_0")
                fn = tc.get("function", {})
                fn_name = str(fn.get("name", "computer_use")).strip()
                try:
                    args = json.loads(fn.get("arguments", "{}")) if isinstance(fn.get("arguments"), str) else (fn.get("arguments") or {})
                except json.JSONDecodeError:
                    args = {}

                if fn_name == "computer_use":
                    action = str(args.get("action", "")).strip()
                elif fn_name == "cu":
                    action = str(args.get("a", "")).strip()
                elif fn_name == "os":
                    action = str(args.get("t", "")).strip()
                else:
                    action = fn_name

                is_done = (fn_name == "computer_use" and action == "terminate") or (fn_name == "cu" and action == "done")
                if is_done:
                    term_status = str(args.get("status", "success")).strip().lower()
                    final_msg = str(args.get("text") or args.get("txt") or reply_text or "Task completed.").strip()
                    need_verify = term_status != "failure" and (used_gui_tools or actions_executed == 0)
                    if need_verify and self._verifier is not None and verify_retries < 3:
                        done, verify_b64, reason = self._check_completion_with_verifier(
                            text, final_msg, action_summaries
                        )
                        if not done and verify_b64 is not None:
                            verify_retries += 1
                            auto_think_next = True
                            history.append({
                                "role": "tool",
                                "tool_call_id": tc_id,
                                "content": json.dumps({
                                    "status": "incomplete",
                                    "task_finished": False,
                                    "verifier": "gemini-decision-2",
                                    "reason": reason,
                                    "summary": "task_finished=false: task is NOT finished on screen yet. Keep working.",
                                }),
                            })
                            for extra_tc in tcalls[1:]:
                                history.append({
                                    "role": "tool",
                                    "tool_call_id": extra_tc.get("id", "cu_extra"),
                                    "content": json.dumps({"status": "skipped", "reason": "Verify failed"}),
                                })
                            history.append({
                                "role": "user",
                                "content": [
                                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{verify_b64}"}},
                                    {
                                        "type": "text",
                                        "text": (
                                            "Verifier checked this latest screenshot and returned task_finished=false. "
                                            "Fix what failed or is still missing before calling terminate again."
                                        ),
                                    },
                                ],
                            })
                            continue

                    outcome_status = term_status if term_status in ("success", "failure") else "terminated"
                    final_reply = final_msg
                    history.append({
                        "role": "tool",
                        "tool_call_id": tc_id,
                        "content": json.dumps({"status": "terminated", "task_finished": True}),
                    })
                    if _looks_like_question(text) or term_status == "failure" or actions_executed == 0:
                        self._emit("ai_transcript", final_msg)
                        self._emit("turn_complete", "")
                    self._emit("status", "ready")
                    return

                is_zoom = (fn_name == "computer_use" and action == "zoom_region") or (fn_name == "cu" and action == "zoom")
                if is_zoom:
                    c1 = args.get("coordinate") or args.get("xy") or [250, 250]
                    c2 = args.get("target_coordinate") or args.get("xy2") or [min(1000, int(c1[0]) + 250), min(1000, int(c1[1]) + 250)]
                    self._emit("action_log", "qwen:zoom_region")
                    zoom_b64, zoom_desc = self._crop_region_b64(int(c1[0]), int(c1[1]), int(c2[0]), int(c2[1]))
                    history.append({
                        "role": "tool",
                        "tool_call_id": tc_id,
                        "content": json.dumps({"status": "ok", "action": "zoom_region", "region": zoom_desc}),
                    })
                    for extra_tc in tcalls[1:]:
                        history.append({
                            "role": "tool",
                            "tool_call_id": extra_tc.get("id", "cu_extra"),
                            "content": json.dumps({"status": "skipped", "reason": "Execute one action per turn"}),
                        })
                    history.append({
                        "role": "user",
                        "content": [
                            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{zoom_b64}"}},
                            {"type": "text", "text": f"Native-res zoomed crop for {zoom_desc}. Use full-screen 0-1000 coordinates to act."},
                        ],
                    })
                    continue

                if epoch != self._req_epoch or not self._active:
                    return

                before_win = _get_foreground_window_info(self._overlay_hwnd)
                if fn_name in ("cu", "os"):
                    mapped_name, mapped_args = self._dispatch_compact_tool(fn_name, args)
                elif fn_name != "computer_use":
                    mapped_name, mapped_args = fn_name, args
                else:
                    mapped_name, mapped_args = self._dispatch_cu_action(args)

                if mapped_name == "_error":
                    res = mapped_args
                    exec_ms = 0.0
                else:
                    if mapped_name in ("type_text", "press_key", "hotkey") and not getattr(self._executor, 'independent', False):
                        _ensure_non_overlay_focus(self._overlay_hwnd, prefer_hwnd=self._last_agent_hwnd)
                    self._emit("action_log", f"qwen:{action}")
                    if self._logger is not None:
                        self._logger.log("TOOL_CALL", json.dumps({"id": tc_id, "name": mapped_name, "args": args}))
                    t_exec = time.perf_counter()
                    res = self._executor.execute(mapped_name, mapped_args)
                    exec_ms = round((time.perf_counter() - t_exec) * 1000.0, 1)
                    if self._logger is not None:
                        self._logger.log("TOOL_RESULT", f"{mapped_name} ({exec_ms:.1f}ms): {json.dumps(res)}")
                        if hasattr(self._logger, "log_trace"):
                            self._logger.log_trace(
                                "TOOL_CALL", tool=mapped_name, args=mapped_args,
                                status=str(res.get("status", "ok")), exec_ms=exec_ms, result=res,
                            )

                st_str = str(res.get("status", "ok")).lower()
                tl_out = (
                    "OK"
                    if st_str == "ok"
                    else ("ABORT" if st_str in ("aborted", "blocked") else "FAIL")
                )
                detail_str = res.get("summary") or res.get("error") or res.get("reason") or json.dumps(args)[:90]
                self._tel(type="state", last_step_ms=exec_ms)
                self._tel(
                    type="timeline",
                    stage="TOOL",
                    detail=f"{mapped_name} ({action}): {detail_str}",
                    outcome=tl_out,
                    latency_ms=exec_ms,
                )

                if res.get("status") in ("aborted", "blocked"):
                    outcome_status = str(res.get("status"))
                    self._emit("error", res.get("error") or res.get("reason") or "Actions paused")
                    self._emit("status", "ready")
                    return

                if mapped_name not in direct_os_tools or res.get("status") != "ok":
                    used_gui_tools = True

                if mapped_name in ("click", "click_and_type", "hotkey", "press_key", "type_text", "drag"):
                    time.sleep(0.12)
                elif mapped_name == "scroll":
                    time.sleep(0.06)
                elif mapped_name in ("open_app", "open_url", "focus_window", "window_control"):
                    time.sleep(0.15)
                if self._scanner is not None:
                    self._scanner.trigger_refresh()

                after_win = _get_foreground_window_info(self._overlay_hwnd)
                if after_win[0] and after_win[0] != self._overlay_hwnd:
                    self._last_agent_hwnd = after_win[0]
                win_info = _describe_window_transition(before_win, after_win)
                if after_win[1]:
                    self._tel(type="state", active_window=f"{after_win[1]} ({after_win[2]})" if after_win[2] else after_win[1])
                if win_info is not None:
                    res["active_window"] = win_info["active_window"]
                    if "launched_app" in win_info:
                        res["launched_app"] = win_info["launched_app"]
                    prev_sum = res.get("summary") or mapped_name
                    res["summary"] = f"{prev_sum} -> {win_info['note']}"
                    if self._logger is not None:
                        self._logger.log("WINDOW_CHANGE", win_info["note"])
                    self._tel(type="timeline", stage="WIN", detail=win_info["note"], outcome="OK")

                tool_payload = (
                    json.dumps({"ok": st_str == "ok", "msg": (res.get("summary") or res.get("error") or st_str)[:110]})
                    if is_compact_model(self._cfg.model)
                    else json.dumps(res)
                )
                history.append({"role": "tool", "tool_call_id": tc_id, "content": tool_payload})
                actions_executed += 1
                if res.get("summary"):
                    action_summaries.append(str(res["summary"])[:100])
                    action_summaries = action_summaries[-12:]
                for extra_tc in tcalls[1:]:
                    history.append({
                        "role": "tool",
                        "tool_call_id": extra_tc.get("id", "cu_extra"),
                        "content": json.dumps({"status": "skipped", "reason": "Execute one action per turn"}),
                    })

                next_b64, next_thumb = self._capture_frame_bundle(reason="qwen_post_action", refresh_uia=True)
                frame_diff = float(np.mean(np.abs(next_thumb - prev_thumb)))
                prev_thumb = next_thumb

                stuck_note = ""
                if mapped_name == "click" and "x" in mapped_args and "y" in mapped_args:
                    cx, cy = int(mapped_args["x"]), int(mapped_args["y"])
                    same_spot = (
                        last_click_norm is not None
                        and abs(cx - last_click_norm[0]) <= 30
                        and abs(cy - last_click_norm[1]) <= 30
                    )
                    if frame_diff < 0.45 and same_spot:
                        stuck_clicks += 1
                        auto_think_next = True
                        self._tel(
                            type="timeline",
                            stage="SYS",
                            detail=f"Stuck click near [{cx},{cy}] (diff={frame_diff:.2f})",
                            outcome="WARN",
                        )
                        stuck_note = (
                            f"\n[STUCK WARNING: Screen pixels did NOT change (diff={frame_diff:.2f}) after "
                            f"repeating click near [{cx},{cy}]. Do NOT click this exact spot again—try "
                            "double_click, right_click, a keyboard shortcut, zoom_region, or another control.]"
                        )
                    else:
                        stuck_clicks = 0
                    last_click_norm = (cx, cy)
                else:
                    last_click_norm = None
                    stuck_clicks = 0

                post_meta = [
                    f"Goal: {text[:100]!r} | Step {_step + 1}/{self._cfg.max_cu_steps}"
                ]
                if action_summaries:
                    post_meta.append(f"Done: {'; '.join(action_summaries[-3 if is_compact_model(self._cfg.model) else -5:])}")
                if after_win[1]:
                    p_tag = f" ({after_win[2]})" if after_win[2] else ""
                    post_meta.append(f"Active: '{after_win[1]}'{p_tag}")
                post_uia = self._uia_hint_line(limit=6 if is_compact_model(self._cfg.model) else 14)
                if post_uia:
                    post_meta.append(post_uia)
                meta_txt = " | ".join(post_meta)

                history.append({
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{next_b64}"}},
                        {"type": "text", "text": f"{meta_txt}{stuck_note}"},
                    ],
                })

            outcome_status = "step_limit"
            self._emit("ai_transcript", "Stopped after reaching step limit.")
            self._emit("turn_complete", "")
            self._emit("status", "ready")
        finally:
            self._record_cu_turn(text, action_summaries, outcome_status, final_reply)
            self._set_working(False)
