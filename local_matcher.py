"""Ultra-fast zero-VRAM semantic + fuzzy local app/site matcher (`minishlab/potion-base-8M`).

Combines:
1. Static Model2Vec embeddings (`minishlab/potion-base-8M`, ~30MB CPU-only, ~0.1-0.3ms/query)
   for synonym & semantic matching (e.g. 'stopwatch' -> Clock, 'code editor' -> VS Code).
2. Character fuzzy / alias matching (`difflib.SequenceMatcher`) for typos
   (e.g. 'articifical analysis' -> https://artificialanalysis.ai).

Caches the normalized embedding matrix & catalog in `%LOCALAPPDATA%\\Unhandy\\`.
If top score/margin isn't strong enough, returns None so Unhandy falls back to cloud models.
"""

from __future__ import annotations

from difflib import SequenceMatcher
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Optional

import numpy as np


MODEL_ID = "minishlab/potion-base-8M"
CACHE_DIR = Path(os.getenv("LOCALAPPDATA", str(Path.home()))) / "Unhandy"
INDEX_META = CACHE_DIR / "local_matcher_meta.json"
INDEX_VECS = CACHE_DIR / "local_matcher_vecs.npy"

# Curated Windows apps & Store URIs with semantic descriptions for embedding matching.
BUILTIN_APPS: list[dict[str, Any]] = [
    {"label": "Microsoft Edge", "target": "edge", "aliases": ["edge", "msedge", "microsoft edge", "edge browser", "web browser", "browser"]},
    {"label": "Google Chrome", "target": "chrome", "aliases": ["chrome", "google chrome", "chrome browser"]},
    {"label": "Brave Browser", "target": "brave", "aliases": ["brave", "brave browser"]},
    {"label": "Microsoft Store", "target": "microsoft store", "aliases": ["microsoft store", "ms store", "windows store", "app store", "store"]},
    {"label": "Clock", "target": "clock", "aliases": ["clock", "stopwatch", "timer", "alarm", "alarms", "world clock", "windows clock"]},
    {"label": "Calculator", "target": "calc", "aliases": ["calc", "calculator", "math", "windows calculator"]},
    {"label": "Notepad", "target": "notepad", "aliases": ["notepad", "text editor", "plain text", "notes app", "windows notepad"]},
    {"label": "Paint", "target": "paint", "aliases": ["paint", "mspaint", "drawing app", "image editor"]},
    {"label": "Terminal", "target": "terminal", "aliases": ["terminal", "windows terminal", "command prompt", "shell", "console", "wt"]},
    {"label": "PowerShell", "target": "powershell", "aliases": ["powershell", "ps", "pwsh"]},
    {"label": "CMD", "target": "cmd", "aliases": ["cmd", "command prompt", "dos"]},
    {"label": "File Explorer", "target": "explorer", "aliases": ["explorer", "file explorer", "files", "my computer", "folders", "file manager"]},
    {"label": "VS Code", "target": "vscode", "aliases": ["vscode", "vs code", "visual studio code", "code editor", "code", "ide"]},
    {"label": "Antigravity", "target": "antigravity", "aliases": ["antigravity", "agy", "agy ide"]},
    {"label": "Task Manager", "target": "taskmgr", "aliases": ["taskmgr", "task manager", "processes", "cpu usage", "activity monitor"]},
    {"label": "Settings", "target": "settings", "aliases": ["settings", "windows settings", "system settings", "control panel", "preferences"]},
    {"label": "Snipping Tool", "target": "snippingtool", "aliases": ["snipping tool", "screenshot tool", "screen capture", "snip"]},
    {"label": "Camera", "target": "camera", "aliases": ["camera", "webcam"]},
    {"label": "Calendar", "target": "calendar", "aliases": ["calendar", "outlook calendar"]},
    {"label": "Photos", "target": "photos", "aliases": ["photos", "image viewer", "gallery"]},
]

BUILTIN_SITES: list[dict[str, Any]] = [
    {"label": "Artificial Analysis", "target": "https://artificialanalysis.ai/leaderboards/models", "aliases": ["artificial analysis", "aa leaderboard", "llm leaderboard", "ai leaderboard"]},
    {"label": "YouTube", "target": "https://www.youtube.com", "aliases": ["youtube", "yt", "video site"]},
    {"label": "Google", "target": "https://www.google.com", "aliases": ["google", "google search"]},
    {"label": "Gmail", "target": "https://mail.google.com", "aliases": ["gmail", "google mail", "email", "mail", "inbox"]},
    {"label": "GitHub", "target": "https://github.com", "aliases": ["github", "git hub", "repos"]},
    {"label": "Reddit", "target": "https://www.reddit.com", "aliases": ["reddit"]},
    {"label": "X / Twitter", "target": "https://x.com", "aliases": ["x", "twitter", "x.com", "tweet"]},
    {"label": "Instagram", "target": "https://www.instagram.com", "aliases": ["instagram", "insta", "ig"]},
    {"label": "ChatGPT", "target": "https://chatgpt.com", "aliases": ["chatgpt", "chat gpt", "openai chat"]},
    {"label": "Claude", "target": "https://claude.ai", "aliases": ["claude", "anthropic claude"]},
    {"label": "LinkedIn", "target": "https://www.linkedin.com", "aliases": ["linkedin", "linked in"]},
    {"label": "Netflix", "target": "https://www.netflix.com", "aliases": ["netflix"]},
    {"label": "Spotify", "target": "https://open.spotify.com", "aliases": ["spotify", "music app"]},
    {"label": "Notion", "target": "https://www.notion.so", "aliases": ["notion"]},
    {"label": "Excalidraw", "target": "https://excalidraw.com", "aliases": ["excalidraw", "whiteboard"]},
    {"label": "Discord", "target": "https://discord.com/app", "aliases": ["discord"]},
    {"label": "WhatsApp Web", "target": "https://web.whatsapp.com", "aliases": ["whatsapp", "whats app"]},
    {"label": "Wikipedia", "target": "https://en.wikipedia.org", "aliases": ["wikipedia", "wiki"]},
    {"label": "Stack Overflow", "target": "https://stackoverflow.com", "aliases": ["stackoverflow", "stack overflow"]},
    {"label": "Amazon", "target": "https://www.amazon.in", "aliases": ["amazon"]},
    {"label": "Flipkart", "target": "https://www.flipkart.com", "aliases": ["flipkart"]},
    {"label": "Google Maps", "target": "https://maps.google.com", "aliases": ["maps", "google maps"]},
    {"label": "Google AI Studio", "target": "https://aistudio.google.com", "aliases": ["ai studio", "google ai studio", "aistudio"]},
]

# Phrases that refer to in-page/GUI targets rather than launching an app/website.
_IGNORE_PATTERNS = re.compile(
    r"\b(button|icon|link|tab|post|video|image|photo|menu|popup|dialog|settings page|folder|document|first|second|third|last|blue|red|green|that|this)\b",
    re.I,
)


def _norm(text: str) -> str:
    s = re.sub(r"[\u200e\u200f\u202a-\u202e\ufeff]", "", str(text or "")).lower().strip()
    s = re.sub(r"[^a-z0-9.\s]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _scan_start_menu_apps(limit: int = 200) -> list[dict[str, Any]]:
    roots = [
        Path(os.path.expandvars(r"%APPDATA%\Microsoft\Windows\Start Menu\Programs")),
        Path(os.path.expandvars(r"%ProgramData%\Microsoft\Windows\Start Menu\Programs")),
    ]
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    skip_words = ("uninstall", "readme", "help", "documentation", "manual", "license", "release notes")
    for root in roots:
        if not root.exists():
            continue
        for lnk in root.rglob("*.lnk"):
            stem = lnk.stem.strip()
            low = stem.lower()
            if not stem or low in seen or any(sw in low for sw in skip_words):
                continue
            seen.add(low)
            found.append({
                "kind": "app",
                "label": stem,
                "target": stem,
                "aliases": [stem.lower()],
            })
            if len(found) >= limit:
                return found
    return found


def _build_catalog() -> list[dict[str, Any]]:
    """Expand each app/site into searchable entries (one vector per phrase/alias for crisp similarity)."""
    items: list[dict[str, Any]] = []
    seen_labels: set[str] = set()

    for app in BUILTIN_APPS:
        seen_labels.add(app["label"].lower())
        for alias in app["aliases"]:
            items.append({
                "kind": "app",
                "label": app["label"],
                "target": app["target"],
                "phrase": _norm(alias),
            })

    for site in BUILTIN_SITES:
        seen_labels.add(site["label"].lower())
        for alias in site["aliases"]:
            items.append({
                "kind": "url",
                "label": site["label"],
                "target": site["target"],
                "phrase": _norm(alias),
            })

    for app in _scan_start_menu_apps():
        if app["label"].lower() in seen_labels:
            continue
        seen_labels.add(app["label"].lower())
        items.append({
            "kind": "app",
            "label": app["label"],
            "target": app["target"],
            "phrase": _norm(app["label"]),
        })
    return items


class LocalMatcher:
    """Thread-safe hybrid Model2Vec + fuzzy matcher for local app/site routing."""

    def __init__(self, model_id: str = MODEL_ID) -> None:
        self._model_id = model_id
        self._lock = threading.Lock()
        self._model: Any = None
        self._items: list[dict[str, Any]] = []
        self._vecs: Optional[np.ndarray] = None
        self._ready = False
        self._load_error: str = ""

    @property
    def ready(self) -> bool:
        return self._ready

    def _load_sync(self, force_rebuild: bool = False) -> bool:
        if self._ready and not force_rebuild:
            return True
        with self._lock:
            if self._ready and not force_rebuild:
                return True
            try:
                from model2vec import StaticModel
                self._model = StaticModel.from_pretrained(self._model_id)
                catalog = _build_catalog()
                phrases = [it["phrase"] for it in catalog]
                signature = f"{self._model_id}:{len(phrases)}:{hash(tuple(phrases))}"

                loaded_cache = False
                if not force_rebuild and INDEX_META.exists() and INDEX_VECS.exists():
                    try:
                        meta = json.loads(INDEX_META.read_text(encoding="utf-8"))
                        if meta.get("signature") == signature:
                            vecs = np.load(INDEX_VECS)
                            if vecs.shape[0] == len(catalog):
                                self._items = meta["items"]
                                self._vecs = vecs
                                loaded_cache = True
                    except Exception:
                        loaded_cache = False

                if not loaded_cache:
                    raw_vecs = np.asarray(self._model.encode(phrases), dtype=np.float32)
                    norms = np.linalg.norm(raw_vecs, axis=1, keepdims=True)
                    norms[norms == 0] = 1.0
                    self._vecs = raw_vecs / norms
                    self._items = catalog
                    try:
                        CACHE_DIR.mkdir(parents=True, exist_ok=True)
                        np.save(INDEX_VECS, self._vecs)
                        INDEX_META.write_text(
                            json.dumps({"signature": signature, "items": catalog}, ensure_ascii=False),
                            encoding="utf-8",
                        )
                    except Exception:
                        pass

                self._ready = True
                self._load_error = ""
                return True
            except Exception as exc:
                self._load_error = str(exc)
                return False

    def warmup_async(self) -> None:
        if self._ready:
            return
        threading.Thread(target=self._load_sync, name="unhandy-local-matcher", daemon=True).start()

    def match(
        self,
        query: str,
        *,
        prefer_kind: Optional[str] = None,
        min_embed: float = 0.72,
        min_fuzzy: float = 0.84,
        min_margin: float = 0.05,
        lazy_load: bool = True,
    ) -> Optional[dict[str, Any]]:
        """Return best `{kind, target, label, score, margin, method, latency_ms}` or None to fall back to cloud."""
        q = _norm(query)
        if not q or len(q) < 2:
            return None
        if _IGNORE_PATTERNS.search(q):
            return None

        t0 = time.perf_counter()
        if not self._ready:
            if not lazy_load:
                return None
            if not self._load_sync():
                return None

        assert self._model is not None and self._vecs is not None
        items = self._items

        # 1. Exact phrase hit (fastest & safest)
        for it in items:
            if prefer_kind and it["kind"] != prefer_kind:
                continue
            if it["phrase"] == q:
                ms = round((time.perf_counter() - t0) * 1000.0, 2)
                return {
                    "kind": it["kind"],
                    "target": it["target"],
                    "label": it["label"],
                    "matched_phrase": it["phrase"],
                    "score": 1.0,
                    "margin": 1.0,
                    "method": "exact",
                    "latency_ms": ms,
                }

        # 2. Vector cosine similarity via potion-base-8M
        q_vec = np.asarray(self._model.encode([q])[0], dtype=np.float32)
        q_norm = float(np.linalg.norm(q_vec))
        emb_scores = (self._vecs @ (q_vec / q_norm)) if q_norm > 0 else np.zeros(len(items), dtype=np.float32)

        # Aggregate best score per unique (kind, target)
        best_by_target: dict[tuple[str, str], tuple[float, float, str, dict[str, Any]]] = {}
        for idx, it in enumerate(items):
            if prefer_kind and it["kind"] != prefer_kind:
                continue
            phrase = it["phrase"]
            e_score = float(emb_scores[idx])
            f_score = SequenceMatcher(None, q, phrase).ratio()
            key = (it["kind"], it["target"])
            prev = best_by_target.get(key)
            combo = max(e_score, f_score)
            if prev is None or combo > max(prev[0], prev[1]):
                best_by_target[key] = (e_score, f_score, phrase, it)

        if not best_by_target:
            return None

        ranked = sorted(
            best_by_target.values(),
            key=lambda row: max(row[0], row[1]),
            reverse=True,
        )
        top_e, top_f, top_phrase, top_item = ranked[0]
        second_score = max(ranked[1][0], ranked[1][1]) if len(ranked) > 1 else 0.0
        top_score = max(top_e, top_f)
        margin = top_score - second_score

        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if top_f >= min_fuzzy and (margin >= 0.03 or top_f >= 0.90):
            return {
                "kind": top_item["kind"],
                "target": top_item["target"],
                "label": top_item["label"],
                "matched_phrase": top_phrase,
                "score": round(top_f, 3),
                "embed_score": round(top_e, 3),
                "fuzzy_score": round(top_f, 3),
                "margin": round(margin, 3),
                "method": "fuzzy",
                "latency_ms": ms,
            }
        if top_e >= min_embed and margin >= min_margin:
            return {
                "kind": top_item["kind"],
                "target": top_item["target"],
                "label": top_item["label"],
                "matched_phrase": top_phrase,
                "score": round(top_e, 3),
                "embed_score": round(top_e, 3),
                "fuzzy_score": round(top_f, 3),
                "margin": round(margin, 3),
                "method": "potion-8M",
                "latency_ms": ms,
            }
        return None


_SINGLETON: Optional[LocalMatcher] = None
_SINGLETON_LOCK = threading.Lock()


def get_local_matcher() -> LocalMatcher:
    global _SINGLETON
    if _SINGLETON is None:
        with _SINGLETON_LOCK:
            if _SINGLETON is None:
                _SINGLETON = LocalMatcher()
    return _SINGLETON
