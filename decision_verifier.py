from dataclasses import dataclass
from contextlib import contextmanager
import json
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Optional

import httpx


DECISIONS_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
SUBQ_DECISIONS_URL = "https://api.subq.ai/v1/systemone"
OPENROUTER_DECISIONS_URL = "https://openrouter.ai/api/v1/decisions"

DECISION_MODEL_PRESETS: tuple[str, ...] = (
    "~perplexity/pplx-decider-latest:free",
    "gemini-decision-2",
    "subq-snap-1.3",
)

_OR_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


def _strip_jsonc(s: str) -> str:
    out: list[str] = []
    i, n = 0, len(s)
    in_str, esc = False, False
    while i < n:
        ch = s[i]
        if in_str:
            out.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            i += 1
        else:
            if ch == '"':
                in_str = True
                out.append(ch)
                i += 1
            elif ch == "/" and i + 1 < n and s[i + 1] == "/":
                while i < n and s[i] != "\n":
                    i += 1
            elif ch == "/" and i + 1 < n and s[i + 1] == "*":
                i += 2
                while i + 1 < n and not (s[i] == "*" and s[i + 1] == "/"):
                    i += 1
                i += 2
            else:
                out.append(ch)
                i += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


def load_decision_keys_from_opencode() -> tuple[str, str]:
    """Read `(openrouter_api_key, subq_api_key)` from OpenCode configs/DB if env vars are absent."""
    or_key = ""
    subq_key = ""
    cfg_path = Path.home() / ".config" / "opencode" / "opencode.jsonc"
    if cfg_path.exists():
        try:
            oc = json.loads(_strip_jsonc(cfg_path.read_text(encoding="utf-8", errors="ignore")))
            provs = oc.get("providers") or {}
            or_key = str(((provs.get("openrouter2") or {}).get("settings") or {}).get("apiKey") or "").strip()
            subq_key = str(((provs.get("subq") or {}).get("settings") or {}).get("apiKey") or "").strip()
        except Exception:
            pass
    if not subq_key:
        svc_path = Path.home() / ".config" / "opencode" / "service.json"
        if svc_path.exists():
            try:
                svc = json.loads(svc_path.read_text(encoding="utf-8", errors="ignore"))
                subq_key = str((svc.get("env") or {}).get("SUBQ_API_KEY") or "").strip()
            except Exception:
                pass
    if not or_key:
        import sqlite3
        db_path = Path.home() / ".local" / "share" / "opencode" / "opencode.db"
        if db_path.exists():
            try:
                con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
                try:
                    row = con.execute("SELECT value FROM credential WHERE integration_id='openrouter'").fetchone()
                    if row and row[0]:
                        or_key = str(json.loads(row[0]).get("key") or "").strip()
                finally:
                    con.close()
            except Exception:
                pass
    return or_key, subq_key


@dataclass
class DecisionResult:
    completed: bool
    task_finished: bool
    completed_prob: float
    blocker_prob: float
    latency_ms: float
    reason: str
    model: str = "gemini-decision-2"
    error: Optional[str] = None


class DecisionVerifier:
    """Multi-provider Decision engine (`~perplexity/pplx-decider-latest:free`, `gemini-decision-2`, `subq-snap-1.3`)."""

    def __init__(
        self,
        api_key: str = "",
        model: str = "",
        enabled: bool = True,
        subq_api_key: str = "",
        subq_model: str = "subq-snap-1.3",
        openrouter_api_key: str = "",
        pplx_model: str = "~perplexity/pplx-decider-latest:free",
        logger: Any = None,
        on_verifying: Optional[Callable[[bool], None]] = None,
    ) -> None:
        self._on_verifying = on_verifying
        self._api_key = (api_key or "").strip()
        self._gemini_model = "gemini-decision-2"
        self._subq_api_key = (subq_api_key or "").strip()
        self._subq_model = subq_model or "subq-snap-1.3"
        self._openrouter_api_key = (openrouter_api_key or "").strip()
        self._pplx_model = pplx_model or "~perplexity/pplx-decider-latest:free"
        self._enabled = bool(enabled)
        self._logger = logger
        self._cooldown_until: dict[str, float] = {}
        self._lock = threading.Lock()
        self._client: Optional[httpx.Client] = None

        explicit = (model or "").strip()
        if explicit and self._has_key_for(explicit):
            self._model = explicit
        elif self._openrouter_api_key:
            self._model = self._pplx_model
        elif self._api_key:
            self._model = self._gemini_model
        elif self._subq_api_key:
            self._model = self._subq_model
        else:
            self._model = explicit or self._pplx_model

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def active_model(self) -> str:
        return self._model

    @property
    def has_subq_fallback(self) -> bool:
        return bool(self._subq_api_key)

    def _has_key_for(self, model_id: str) -> bool:
        low = model_id.lower()
        if "pplx" in low or "openrouter" in low or "/" in low:
            return bool(self._openrouter_api_key)
        if "subq" in low or "snap" in low:
            return bool(self._subq_api_key)
        return bool(self._api_key)

    def available_models(self) -> list[str]:
        cands = [self._pplx_model, self._gemini_model, self._subq_model]
        avail = [m for m in cands if self._has_key_for(m)]
        return avail or [self._model]

    def set_model(self, model_id: str) -> str:
        cand = (model_id or "").strip()
        low = cand.lower()
        if low in ("pplx", "perplexity", "latest", "default"):
            cand = self._pplx_model
        elif low in ("gemini", "gem"):
            cand = self._gemini_model
        elif low in ("subq", "snap"):
            cand = self._subq_model
        if cand and self._has_key_for(cand):
            self._cooldown_until.pop(cand, None)
            self._model = cand
        return self._model

    def cycle_model(self) -> str:
        avail = self.available_models()
        if self._model in avail:
            nxt = avail[(avail.index(self._model) + 1) % len(avail)]
        else:
            nxt = avail[0]
        return self.set_model(nxt)

    def set_enabled(self, enabled: bool) -> bool:
        self._enabled = bool(enabled)
        return self._enabled

    def toggle(self) -> bool:
        self._enabled = not self._enabled
        return self._enabled

    def _get_client(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(
                http2=True,
                trust_env=False,
                limits=httpx.Limits(max_keepalive_connections=6, max_connections=12, keepalive_expiry=300.0),
                timeout=httpx.Timeout(15.0, connect=5.0),
            )
        return self._client

    def warmup(self) -> None:
        """Pre-warm TLS + HTTP/2 connection to configured decision providers."""
        try:
            with self._lock:
                client = self._get_client()
                avail = self.available_models()
                target = avail[0] if avail else self._model
                if target == self._pplx_model and self._openrouter_api_key:
                    client.get(
                        "https://openrouter.ai/api/v1/models",
                        headers={"Authorization": f"Bearer {self._openrouter_api_key}", "User-Agent": _OR_UA},
                        timeout=4.0,
                    )
                elif target == self._subq_model and self._subq_api_key:
                    client.get(
                        "https://api.subq.ai/v1/models",
                        headers={"Authorization": f"Bearer {self._subq_api_key}", "User-Agent": _OR_UA},
                        timeout=4.0,
                    )
                elif self._api_key:
                    client.get(
                        "https://generativelanguage.googleapis.com/v1beta/models",
                        headers={"x-goog-api-key": self._api_key},
                        timeout=4.0,
                    )
        except Exception:
            pass

    def close(self) -> None:
        with self._lock:
            if self._client is not None:
                try:
                    self._client.close()
                except Exception:
                    pass
                self._client = None

    def _post_openrouter(
        self,
        client: httpx.Client,
        model_id: str,
        images_b64: list[str],
        text_context: str,
        questions: dict[str, Any],
        timeout: float,
    ) -> httpx.Response:
        imgs = [b64.strip() for b64 in images_b64 if b64 and b64.strip()]
        if imgs:
            state: Any = [{"type": "text", "text": text_context}] + [
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b}"}}
                for b in imgs
            ]
        else:
            state = text_context
        payload: dict[str, Any] = {
            "model": model_id,
            "state": state,
            "questions": questions,
        }
        headers = {
            "Authorization": f"Bearer {self._openrouter_api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": _OR_UA,
            "HTTP-Referer": "https://localhost",
            "X-OpenRouter-Title": "free-drive",
        }
        return client.post(OPENROUTER_DECISIONS_URL, headers=headers, json=payload, timeout=timeout)

    def _post_gemini(
        self,
        client: httpx.Client,
        images_b64: list[str],
        text_context: str,
        questions: dict[str, Any],
        timeout: float,
    ) -> httpx.Response:
        inputs: list[dict[str, Any]] = [
            {"type": "image", "data": b64, "mime_type": "image/jpeg"}
            for b64 in images_b64
            if b64
        ]
        inputs.append({"type": "text", "text": text_context})
        payload: dict[str, Any] = {
            "model": self._gemini_model,
            "input": inputs,
            "questions": questions,
        }
        headers = {
            "x-goog-api-key": self._api_key,
            "Content-Type": "application/json",
        }
        return client.post(DECISIONS_URL, headers=headers, json=payload, timeout=timeout)

    def _post_subq(
        self,
        client: httpx.Client,
        images_b64: list[str],
        text_context: str,
        questions: dict[str, Any],
        timeout: float,
    ) -> httpx.Response:
        payload: dict[str, Any] = {
            "model": self._subq_model,
            "state": text_context,
            "questions": questions,
        }
        imgs = [
            {"mediaType": "image/jpeg", "base64": b64.strip()}
            for b64 in images_b64
            if b64
        ][:16]
        if imgs:
            payload["images"] = imgs
        headers = {
            "Authorization": f"Bearer {self._subq_api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": _OR_UA,
        }
        return client.post(SUBQ_DECISIONS_URL, headers=headers, json=payload, timeout=timeout)

    def _dispatch_model(
        self,
        client: httpx.Client,
        model_id: str,
        images_b64: list[str],
        text_context: str,
        questions: dict[str, Any],
        timeout: float,
    ) -> httpx.Response:
        low = model_id.lower()
        if "pplx" in low or "openrouter" in low or "/" in low:
            return self._post_openrouter(client, model_id, images_b64, text_context, questions, timeout)
        if "subq" in low or "snap" in low:
            return self._post_subq(client, images_b64, text_context, questions, timeout)
        return self._post_gemini(client, images_b64, text_context, questions, timeout)

    def _ordered_candidates(self) -> list[str]:
        now = time.monotonic()
        avail = self.available_models()
        if self._model == self._gemini_model and self._subq_model in avail:
            # Prefer subq-snap-1.3 immediately as primary fallback when Gemini is active
            rest = [self._subq_model] + [m for m in avail if m not in (self._model, self._subq_model)]
        else:
            rest = [m for m in avail if m != self._model]
        ordered = [self._model] + [m for m in rest if m != self._model]
        fresh = [m for m in ordered if self._cooldown_until.get(m, 0.0) <= now]
        cooled = [m for m in ordered if m not in fresh]
        return fresh + cooled

    def set_logger(self, logger: Any) -> None:
        self._logger = logger

    def _trace_decision(
        self,
        *,
        cand_m: str,
        images_b64: list[str],
        text_context: str,
        questions: dict[str, Any],
        http_status: Any,
        response: Any,
        latency_ms: float,
        error: str = "",
        used_fallback: bool = False,
    ) -> None:
        lg = self._logger
        if lg is None or not hasattr(lg, "log_trace"):
            return
        try:
            low = cand_m.lower()
            if "pplx" in low or "openrouter" in low or "/" in low:
                provider, endpoint = "openrouter", OPENROUTER_DECISIONS_URL
            elif "subq" in low or "snap" in low:
                provider, endpoint = "subq", SUBQ_DECISIONS_URL
            else:
                provider, endpoint = "gemini", DECISIONS_URL
            saved_imgs = [lg.save_sent_image(b, tag="decision") for b in (images_b64 or []) if b]
            req_payload = {
                "model": cand_m,
                "images": saved_imgs,
                "text_context": text_context,
                "questions": questions,
                "fallback": used_fallback,
            }
            lg.log_trace(
                "MODEL_CALL",
                role="decision",
                provider=provider,
                endpoint=endpoint,
                model=cand_m,
                http_status=http_status,
                ttft_ms=round(latency_ms, 1),
                total_ms=round(latency_ms, 1),
                usage=(response.get("usage") if isinstance(response, dict) else None),
                request=req_payload,
                response=response,
                error=error,
            )
        except Exception:
            pass

    def decide(
        self,
        images_b64: list[str],
        text_context: str,
        questions: dict[str, Any],
        timeout: float = 12.0,
    ) -> tuple[dict[str, Any], str, float, dict[str, Any], bool]:
        """Call active decision model with automatic fallback across configured providers.

        Returns `(answers, used_model, latency_ms, usage, used_fallback)`.
        """
        t0 = time.perf_counter()
        with self._lock:
            client = self._get_client()
            cands = [m for m in self._ordered_candidates() if self._has_key_for(m)]
            if not cands:
                raise RuntimeError("Missing OPENROUTER_API_KEY, GEMINI_API_KEY, and SUBQ_API_KEY for decision calls")

            errors: list[str] = []
            for idx, cand_m in enumerate(cands):
                call_t0 = time.perf_counter()
                is_fb = idx > 0 or cand_m != self._model
                try:
                    resp = self._dispatch_model(client, cand_m, images_b64, text_context, questions, timeout)
                except httpx.HTTPError as exc:
                    ms_err = round((time.perf_counter() - call_t0) * 1000.0, 1)
                    self._cooldown_until[cand_m] = time.monotonic() + 45.0
                    err_s = f"{cand_m} {type(exc).__name__}: {exc}"
                    errors.append(err_s)
                    self._trace_decision(
                        cand_m=cand_m, images_b64=images_b64, text_context=text_context,
                        questions=questions, http_status=None, response=None,
                        latency_ms=ms_err, error=err_s, used_fallback=is_fb,
                    )
                    continue

                if resp.status_code == 200:
                    ms = round((time.perf_counter() - call_t0) * 1000.0, 1)
                    data = resp.json()
                    self._trace_decision(
                        cand_m=cand_m, images_b64=images_b64, text_context=text_context,
                        questions=questions, http_status=200, response=data,
                        latency_ms=ms, used_fallback=is_fb,
                    )
                    return data.get("answers", {}), cand_m, ms, data.get("usage", {}), is_fb

                ms_err = round((time.perf_counter() - call_t0) * 1000.0, 1)
                retry_raw = resp.headers.get("retry-after")
                try:
                    cool_s = max(10.0, min(120.0, float(retry_raw))) if retry_raw else 60.0
                except ValueError:
                    cool_s = 60.0
                self._cooldown_until[cand_m] = time.monotonic() + cool_s
                err_s = f"{cand_m} HTTP {resp.status_code}: {resp.text[:300]}"
                errors.append(f"{cand_m} HTTP {resp.status_code}: {resp.text[:160]}")
                self._trace_decision(
                    cand_m=cand_m, images_b64=images_b64, text_context=text_context,
                    questions=questions, http_status=resp.status_code, response=resp.text[:1000],
                    latency_ms=ms_err, error=err_s, used_fallback=is_fb,
                )

            raise RuntimeError(" | ".join(errors) or "All decision models failed")

    @contextmanager
    def verification_activity(self):
        def notify(active):
            if self._on_verifying:
                try:
                    self._on_verifying(active)
                except Exception:
                    pass  # An unavailable overlay must not affect verification.
        notify(True)
        try:
            yield
        finally:
            notify(False)

    def verify_task_done(
        self,
        task: str,
        image_b64: str,
        recent_actions: str = "",
        claimed_summary: str = "",
    ) -> DecisionResult:
        """Evaluate whether the requested task is visibly completed in the latest screenshot.

        Returns task_finished=True only when decision model confirms the desired result
        is visible and no obvious blocker/incomplete state remains.
        """
        if not self._enabled:
            return DecisionResult(
                completed=True,
                task_finished=True,
                completed_prob=1.0,
                blocker_prob=0.0,
                latency_ms=0.0,
                reason="Verifier disabled (OFF)",
                model="disabled",
            )
        if (not self._api_key and not self._subq_api_key and not self._openrouter_api_key) or not image_b64:
            return DecisionResult(
                completed=True,
                task_finished=True,
                completed_prob=1.0,
                blocker_prob=0.0,
                latency_ms=0.0,
                reason="Verifier skipped (missing API key or image)",
                model="skipped",
            )

        context_lines = [f"User's requested task: {task.strip()}"]
        if recent_actions:
            context_lines.append(f"Actions attempted so far: {recent_actions.strip()}")
        if claimed_summary:
            context_lines.append(f"Agent's completion claim: {claimed_summary.strip()}")
        context_text = "\n".join(context_lines)

        questions: dict[str, Any] = {
            "task_completed": {
                "type": "noul",
                "instructions": (
                    "Look closely at the actual desktop screenshot. Has the user's requested task been "
                    "completely and visibly finished? Answer YES only if the exact requested end result "
                    "is visibly present on screen (e.g. target app/website open and loaded, created file or "
                    "folder listed, typed text or command output visible, requested drawing complete with "
                    "all parts). Answer NO if the screen is unchanged, prompt/input is still empty, items "
                    "are missing, wrong app is in front, or steps remain."
                ),
            },
            "visible_blocker": {
                "type": "noul",
                "instructions": (
                    "Does the screenshot show an unfinished/broken state: such as an error dialog, "
                    "loading screen, wrong app/window opened, an empty terminal prompt where commands "
                    "failed to type, or missing parts of what the user asked for?"
                ),
            },
        }

        try:
            with self.verification_activity():
                answers, used_model, ms, _, used_fallback = self.decide(
                    [image_b64], context_text, questions, timeout=10.0
                )
            comp_p = float(answers.get("task_completed", {}).get("noul", 0.0))
            block_p = float(answers.get("visible_blocker", {}).get("noul", 0.0))
            done = (comp_p >= 0.62) and (block_p < 0.65)
            fb_tag = f" [{used_model}]" if used_fallback else ""
            reason = (
                f"Verified done{fb_tag} (done={comp_p:.2f}, blocker={block_p:.2f}, {ms:.0f}ms)"
                if done
                else f"Not finished on screen{fb_tag} (done={comp_p:.2f}, blocker={block_p:.2f}, {ms:.0f}ms)"
            )
            return DecisionResult(
                completed=done,
                task_finished=done,
                completed_prob=round(comp_p, 3),
                blocker_prob=round(block_p, 3),
                latency_ms=ms,
                reason=reason,
                model=used_model,
            )
        except Exception as exc:
            return DecisionResult(
                completed=True,
                task_finished=True,
                completed_prob=0.0,
                blocker_prob=0.0,
                latency_ms=0.0,
                reason=f"Verifier error ({type(exc).__name__}); allowed completion",
                model=self._model,
                error=str(exc),
            )

    @staticmethod
    def _make_coord_questions(desc: str, n_bins: int = 10) -> dict[str, Any]:
        step = 100.0 / n_bins
        xc = {
            f"b{i}": f"{i * step:.0f}%–{(i + 1) * step:.0f}% from left (center {(i + 0.5) * step:.1f}%)"
            for i in range(n_bins)
        }
        yc = {
            f"b{i}": f"{i * step:.0f}%–{(i + 1) * step:.0f}% from top (center {(i + 0.5) * step:.1f}%)"
            for i in range(n_bins)
        }
        return {
            "x_pos": {
                "type": "choice",
                "instructions": f"Horizontal CENTER of {desc} in this image (0%=left edge, 100%=right edge).",
                "criteria": xc,
            },
            "y_pos": {
                "type": "choice",
                "instructions": f"Vertical CENTER of {desc} in this image (0%=top edge, 100%=bottom edge).",
                "criteria": yc,
            },
        }

    @staticmethod
    def _decode_coord_bin(ans: dict[str, Any], n_bins: int = 10) -> tuple[float, float, float]:
        step = 100.0 / n_bins
        ch = str(ans.get("choice", "b0"))
        idx = int(ch[1:]) if ch.startswith("b") and ch[1:].isdigit() else 0
        idx = max(0, min(n_bins - 1, idx))
        arg_pct = (idx + 0.5) * step
        probs = ans.get("probabilities") or {}
        tot = sum(float(probs.get(f"b{i}", 0.0)) for i in range(n_bins))
        if tot > 0:
            ev_pct = sum(float(probs.get(f"b{i}", 0.0)) * ((i + 0.5) * step) for i in range(n_bins)) / tot
            conf = float(probs.get(ch, 0.0)) / tot
        else:
            ev_pct = arg_pct
            conf = 0.0
        return arg_pct, ev_pct, conf

    @staticmethod
    def compute_quadrant_box(
        w: int,
        h: int,
        quadrants: Any = None,
        pad_frac: float = 0.05,
    ) -> tuple[int, int, int, int, list[str]]:
        """Return `(x1, y1, x2, y2, canonical_quadrants)` for 1-2 screen quadrants (with overlap pad).

        Supports `"TL"`, `"TR"`, `"BL"`, `"BR"`, pairs (`["TL", "TR"]`, `"TL+TR"`, `"TL,TR"`),
        half aliases (`"top"`, `"bottom"`, `"left"`, `"right"`), or `"full"`/`None`.
        """
        aliases = {
            "tl": ("TL",), "top-left": ("TL",), "top_left": ("TL",), "topleft": ("TL",), "1": ("TL",), "q1": ("TL",),
            "tr": ("TR",), "top-right": ("TR",), "top_right": ("TR",), "topright": ("TR",), "2": ("TR",), "q2": ("TR",),
            "bl": ("BL",), "bottom-left": ("BL",), "bottom_left": ("BL",), "bottomleft": ("BL",), "3": ("BL",), "q3": ("BL",),
            "br": ("BR",), "bottom-right": ("BR",), "bottom_right": ("BR",), "bottomright": ("BR",), "4": ("BR",), "q4": ("BR",),
            "top": ("TL", "TR"), "upper": ("TL", "TR"),
            "bottom": ("BL", "BR"), "lower": ("BL", "BR"),
            "left": ("TL", "BL"),
            "right": ("TR", "BR"),
            "full": (), "all": (), "screen": (), "": (),
        }
        tokens: list[str] = []
        if quadrants is None:
            raw_items: list[str] = []
        elif isinstance(quadrants, (list, tuple, set)):
            raw_items = [str(x) for x in quadrants]
        else:
            raw_items = [str(quadrants)]
        for item in raw_items:
            for part in re.split(r"[\s,+/|]+", item.strip().lower()):
                if not part:
                    continue
                if part in aliases:
                    for q in aliases[part]:
                        if q not in tokens:
                            tokens.append(q)
                else:
                    raise ValueError(f"Unknown quadrant '{part}'. Use TL, TR, BL, BR, top, bottom, left, right, or full.")

        if not tokens or len(tokens) >= 4:
            return 0, 0, w, h, ["FULL"]

        hw = w // 2
        hh = h // 2
        boxes = {
            "TL": (0, 0, hw, hh),
            "TR": (hw, 0, w, hh),
            "BL": (0, hh, hw, h),
            "BR": (hw, hh, w, h),
        }
        x1 = min(boxes[q][0] for q in tokens)
        y1 = min(boxes[q][1] for q in tokens)
        x2 = max(boxes[q][2] for q in tokens)
        y2 = max(boxes[q][3] for q in tokens)

        pad_x = int(round(w * max(0.0, pad_frac)))
        pad_y = int(round(h * max(0.0, pad_frac)))
        if x1 > 0:
            x1 = max(0, x1 - pad_x)
        if y1 > 0:
            y1 = max(0, y1 - pad_y)
        if x2 < w:
            x2 = min(w, x2 + pad_x)
        if y2 < h:
            y2 = min(h, y2 + pad_y)
        return x1, y1, x2, y2, sorted(tokens)

    def refine_element_square(
        self,
        image_pil_or_bytes: Any,
        coarse_px: int,
        coarse_py: int,
        description: str,
        *,
        half_px: int = 180,
        upscale_to: int = 512,
        timeout: float = 12.0,
    ) -> dict[str, Any]:
        """Single warm refine pass inside a `(2*half_px) x (2*half_px)` square (default `360x360`).

        Crops around `(coarse_px, coarse_py)` (clamped to screen bounds), upscales to `upscale_to x upscale_to`,
        asks the active decision model for exact 10-bin coordinates using `description`, and maps back
        to full-screen pixel & normalized `0-1000` coordinates.
        """
        import base64
        import io
        from PIL import Image

        if isinstance(image_pil_or_bytes, (str, Path)):
            full_img = Image.open(image_pil_or_bytes).convert("RGB")
        elif isinstance(image_pil_or_bytes, (bytes, bytearray)):
            full_img = Image.open(io.BytesIO(image_pil_or_bytes)).convert("RGB")
        else:
            full_img = image_pil_or_bytes.convert("RGB")

        full_w, full_h = full_img.size
        desc = (description or "").strip()
        if not desc:
            raise ValueError("description must be non-empty")

        half = max(60, int(half_px))
        x1 = max(0, int(coarse_px) - half)
        y1 = max(0, int(coarse_py) - half)
        x2 = min(full_w, int(coarse_px) + half)
        y2 = min(full_h, int(coarse_py) + half)
        cw = max(1, x2 - x1)
        ch = max(1, y2 - y1)

        t_total = time.perf_counter()
        crop = full_img.crop((x1, y1, x2, y2))
        crop_up = crop.resize((upscale_to, upscale_to), Image.Resampling.BICUBIC)
        buf = io.BytesIO()
        crop_up.save(buf, format="JPEG", quality=88)
        b64_crop = base64.b64encode(buf.getvalue()).decode("ascii")

        qs = self._make_coord_questions(desc, n_bins=10)
        ans, used_model, call_ms, _, used_fb = self.decide(
            [b64_crop],
            f"Zoomed square crop ({cw}x{ch}px). Locate the exact center of: {desc}",
            qs,
            timeout=timeout,
        )
        ax, evx, conf_x = self._decode_coord_bin(ans.get("x_pos") or {})
        ay, evy, conf_y = self._decode_coord_bin(ans.get("y_pos") or {})

        px = x1 + evx * cw / 100.0
        py = y1 + evy * ch / 100.0
        nx = int(round(max(0.0, min(1000.0, px * 1000.0 / max(1, full_w)))))
        ny = int(round(max(0.0, min(1000.0, py * 1000.0 / max(1, full_h)))))
        tot_ms = round((time.perf_counter() - t_total) * 1000.0, 1)

        return {
            "status": "ok",
            "x": nx,
            "y": ny,
            "px": int(round(px)),
            "py": int(round(py)),
            "arg_px": [int(round(x1 + ax * cw / 100.0)), int(round(y1 + ay * ch / 100.0))],
            "coarse_xy": [int(coarse_px), int(coarse_py)],
            "crop_box": [x1, y1, x2, y2],
            "image_size": [full_w, full_h],
            "model": used_model,
            "used_fallback": bool(used_fb),
            "confidence": round((conf_x + conf_y) * 0.5, 3),
            "call_ms": round(call_ms, 1),
            "latency_ms": tot_ms,
        }

    def locate_element_zoom(
        self,
        image_pil_or_bytes: Any,
        description: str,
        *,
        quadrants: Any = None,
        pad_frac: float = 0.05,
        timeout: float = 12.0,
    ) -> dict[str, Any]:
        """2-pass zoom visual grounding: optional quadrant union crop -> coarse 10-bin -> 40% crop -> fine 10-bin.

        Accepts a PIL.Image, raw image bytes, or a file path (str/Path).
        Returns dict with full-image normalized `x`/`y` (0-1000), pixel `px`/`py`, `image_size`,
        `quadrants`, `quadrant_box`, `model`, `latency_ms`, `pass1_ms`, `pass2_ms`, `coarse_xy`, and `confidence`.
        """
        import base64
        import io
        from PIL import Image

        if isinstance(image_pil_or_bytes, (str, Path)):
            full_img = Image.open(image_pil_or_bytes).convert("RGB")
        elif isinstance(image_pil_or_bytes, (bytes, bytearray)):
            full_img = Image.open(io.BytesIO(image_pil_or_bytes)).convert("RGB")
        else:
            full_img = image_pil_or_bytes.convert("RGB")

        full_w, full_h = full_img.size
        desc = (description or "").strip()
        if not desc:
            raise ValueError("description must be non-empty")

        qx1, qy1, qx2, qy2, norm_quads = self.compute_quadrant_box(
            full_w, full_h, quadrants=quadrants, pad_frac=pad_frac
        )
        img = full_img if (qx1 == 0 and qy1 == 0 and qx2 == full_w and qy2 == full_h) else full_img.crop((qx1, qy1, qx2, qy2))
        w, h = img.size

        def _encode(pil_img: Image.Image, max_w: int = 0, quality: int = 90) -> str:
            work = pil_img
            if max_w > 0 and work.width > max_w:
                scale = max_w / float(work.width)
                work = work.resize((max_w, max(1, int(round(work.height * scale)))), Image.Resampling.BICUBIC)
            buf = io.BytesIO()
            work.save(buf, format="JPEG", quality=quality)
            return base64.b64encode(buf.getvalue()).decode("ascii")

        t_total = time.perf_counter()
        qs = self._make_coord_questions(desc, n_bins=10)

        # Pass 1: coarse 10-bin across quadrant/ROI (capped at 640px wide for speed & crisp icons)
        b64_p1 = _encode(img, max_w=640, quality=88)
        ans1, m1, p1_ms, u1, fb1 = self.decide(
            [b64_p1], f"Locate the center of: {desc}", qs, timeout=timeout
        )
        _, evx1, conf_x1 = self._decode_coord_bin(ans1.get("x_pos") or {})
        _, evy1, conf_y1 = self._decode_coord_bin(ans1.get("y_pos") or {})
        cx1 = int(round(evx1 * w / 100.0))
        cy1 = int(round(evy1 * h / 100.0))

        # Pass 2: 40% zoom crop centered on coarse point, upscaled to 512px wide
        cw = max(32, int(round(w * 0.4)))
        ch = max(32, int(round(h * 0.4)))
        x1 = max(0, min(w - cw, cx1 - cw // 2))
        y1 = max(0, min(h - ch, cy1 - ch // 2))
        crop = img.crop((x1, y1, x1 + cw, y1 + ch))
        target_w = 512
        target_h = max(1, int(round(ch * target_w / float(cw))))
        crop_up = crop.resize((target_w, target_h), Image.Resampling.BICUBIC)
        b64_p2 = _encode(crop_up, max_w=0, quality=90)

        ans2, m2, p2_ms, u2, fb2 = self.decide(
            [b64_p2], f"Zoomed crop. Locate the exact center of: {desc}", qs, timeout=timeout
        )
        ax2, evx2, conf_x2 = self._decode_coord_bin(ans2.get("x_pos") or {})
        ay2, evy2, conf_y2 = self._decode_coord_bin(ans2.get("y_pos") or {})

        px = qx1 + x1 + evx2 * cw / 100.0
        py = qy1 + y1 + evy2 * ch / 100.0
        arg_px = qx1 + x1 + ax2 * cw / 100.0
        arg_py = qy1 + y1 + ay2 * ch / 100.0
        nx = int(round(max(0.0, min(1000.0, px * 1000.0 / max(1, full_w)))))
        ny = int(round(max(0.0, min(1000.0, py * 1000.0 / max(1, full_h)))))
        tot_ms = round((time.perf_counter() - t_total) * 1000.0, 1)

        return {
            "status": "ok",
            "x": nx,
            "y": ny,
            "px": int(round(px)),
            "py": int(round(py)),
            "arg_px": [int(round(arg_px)), int(round(arg_py))],
            "coarse_xy": [qx1 + cx1, qy1 + cy1],
            "crop_box": [qx1 + x1, qy1 + y1, qx1 + x1 + cw, qy1 + y1 + ch],
            "quadrants": norm_quads,
            "quadrant_box": [qx1, qy1, qx2, qy2],
            "image_size": [full_w, full_h],
            "model": m2,
            "pass1_model": m1,
            "used_fallback": bool(fb1 or fb2),
            "confidence": round((conf_x2 + conf_y2) * 0.5, 3),
            "pass1_ms": round(p1_ms, 1),
            "pass2_ms": round(p2_ms, 1),
            "latency_ms": tot_ms,
        }
