"""Persistent two-tier local memory store ("grows with you") for Unhandy.

Stores:
- `General`: user facts & universal workflow preferences (injected in SYSTEM_INSTRUCTION).
- `categories`: app/website-specific tips, shortcuts, and procedures (matched at <1ms using
  exact/alias/chunk matching + `minishlab/potion-base-8M` embeddings + fuzzy fallback against
  both the user's query and the active window title/process).

Persisted atomically to `%LOCALAPPDATA%\\Unhandy\\memory.json` so memories survive app updates.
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


DEFAULT_MEMORY_DIR = Path(os.getenv("LOCALAPPDATA", str(Path.home()))) / "Unhandy"
DEFAULT_MEMORY_PATH = DEFAULT_MEMORY_DIR / "memory.json"

MAX_GENERAL_ENTRIES = 30
MAX_ENTRIES_PER_CATEGORY = 25
MAX_NOTE_CHARS = 240
MAX_AUTO_INJECT_CATEGORIES = 3

_GENERAL_ALIASES: frozenset[str] = frozenset({
    "general", "global", "user", "personal", "about me", "preferences", "default", "misc",
})

# Conservative compact aliases so e.g. "yt" matches "YouTube" and "vscode" matches "VS Code".
_CATEGORY_ALIASES: dict[str, tuple[str, ...]] = {
    "youtube": ("yt", "you tube"),
    "vscode": ("vs code", "visual studio code", "code editor"),
    "github": ("git hub",),
    "x": ("twitter", "x.com"),
    "twitter": ("x", "x.com"),
    "file explorer": ("explorer", "file manager", "windows explorer"),
    "microsoft edge": ("edge", "msedge"),
    "google chrome": ("chrome",),
    "brave": ("brave browser",),
    "whatsapp": ("whatsapp web", "whats app"),
    "instagram": ("insta", "ig"),
    "chatgpt": ("chat gpt",),
    "powershell": ("pwsh",),
    "windows terminal": ("terminal", "wt"),
    "stackoverflow": ("stack overflow",),
}

_STOP_WORDS: frozenset[str] = frozenset({
    "a", "an", "the", "to", "in", "on", "of", "for", "and", "or", "is", "are", "was", "were",
    "it", "this", "that", "these", "those", "my", "your", "me", "you", "i", "we", "please",
    "can", "could", "would", "should", "bro", "hey", "hi", "ok", "okay", "do", "does", "did",
    "go", "open", "use", "using", "with", "from", "at", "by", "as", "up", "down", "out",
    "want", "need", "like", "just", "make", "set", "get", "check", "tell", "show", "find",
    "speed", "slow", "play", "pause", "stop", "click", "scroll", "close", "window", "tab",
    "page", "app", "site", "website", "video", "file", "folder", "how", "what", "why", "when",
})


def _norm_key(text: str) -> str:
    s = re.sub(r"[\u200e\u200f\u202a-\u202e\ufeff]", "", str(text or "")).lower().strip()
    s = re.sub(r"[^a-z0-9.\s]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _compact(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", _norm_key(text))


def _norm_note(text: str) -> str:
    s = re.sub(r"\s+", " ", str(text or "").strip())
    return s[:MAX_NOTE_CHARS].strip()


def _note_sig(text: str) -> str:
    return _norm_key(text).rstrip(".!?")


def _alias_variants(cat_name: str) -> list[str]:
    norm = _norm_key(cat_name)
    comp = _compact(cat_name)
    out: list[str] = []
    for cand in (norm, comp):
        if cand and cand not in out:
            out.append(cand)
    for k, vals in _CATEGORY_ALIASES.items():
        if norm == k or comp == _compact(k) or norm in vals:
            for item in (k, *vals):
                it_n = _norm_key(item)
                if it_n and it_n not in out:
                    out.append(it_n)
    return out


def _extract_chunks(text: str, max_chunks: int = 24) -> list[str]:
    """Extract informative 1-3 word chunks from a query or window title."""
    norm = _norm_key(text)
    if not norm:
        return []
    raw_tokens = [t for t in norm.split() if len(t) >= 2]
    tokens = [t for t in raw_tokens if t not in _STOP_WORDS]
    if not tokens:
        tokens = raw_tokens[:6]

    chunks: list[str] = []
    seen: set[str] = set()

    def _add(val: str) -> None:
        v = val.strip()
        if len(v) >= 2 and v not in seen:
            seen.add(v)
            chunks.append(v)

    for n in (1, 2, 3):
        for i in range(0, len(tokens) - n + 1):
            _add(" ".join(tokens[i : i + n]))
            if len(chunks) >= max_chunks:
                return chunks
    return chunks


class MemoryStore:
    """Thread-safe persistent JSON store with local embedding + fuzzy category lookup."""

    def __init__(self, path: Optional[Path] = None, embedder_getter: Any = None) -> None:
        self._path = Path(path) if path is not None else DEFAULT_MEMORY_PATH
        self._embedder_getter = embedder_getter
        self._lock = threading.RLock()
        self._general: list[str] = []
        self._categories: dict[str, list[str]] = {}
        self._general_revision: int = 0
        self._cat_revision: int = 0
        self._vec_revision: int = -1
        self._vec_items: list[tuple[str, str]] = []  # [(canonical_cat, phrase), ...]
        self._vec_matrix: Optional[np.ndarray] = None
        self._load_locked()

    @property
    def path(self) -> Path:
        return self._path

    @property
    def general_revision(self) -> int:
        with self._lock:
            return self._general_revision

    def _load_locked(self) -> None:
        if not self._path.exists():
            self._general = []
            self._categories = {}
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except Exception:
            self._general = []
            self._categories = {}
            return

        gen_raw = data.get("general", [])
        self._general = [
            _norm_note(x) for x in (gen_raw if isinstance(gen_raw, list) else []) if _norm_note(x)
        ][:MAX_GENERAL_ENTRIES]

        cats: dict[str, list[str]] = {}
        raw_cats = data.get("categories", {})
        if isinstance(raw_cats, dict):
            for k, v in raw_cats.items():
                key = str(k or "").strip()
                if not key:
                    continue
                entries_raw = v.get("entries", []) if isinstance(v, dict) else (v if isinstance(v, list) else [])
                cleaned = [_norm_note(x) for x in entries_raw if _norm_note(x)][:MAX_ENTRIES_PER_CATEGORY]
                if cleaned:
                    cats[key] = cleaned
        self._categories = cats
        self._vec_revision = -1

    def _save_locked(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "general": list(self._general),
            "categories": {
                cat: {"entries": list(entries)}
                for cat, entries in sorted(self._categories.items(), key=lambda kv: kv[0].lower())
                if entries
            },
        }
        tmp = self._path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self._path)

    def _is_general(self, category: str) -> bool:
        return _norm_key(category) in _GENERAL_ALIASES

    def _resolve_category_locked(self, category: str) -> Optional[str]:
        norm = _norm_key(category)
        comp = _compact(category)
        if not norm:
            return None
        for existing in self._categories:
            if _norm_key(existing) == norm or (comp and _compact(existing) == comp):
                return existing
        # Also match compact aliases (e.g. "yt" -> existing "YouTube")
        cat_vars = set(_alias_variants(category))
        for existing in self._categories:
            ex_vars = set(_alias_variants(existing))
            if cat_vars & ex_vars:
                return existing
        return None

    def list_categories(self) -> list[str]:
        with self._lock:
            return sorted(self._categories.keys(), key=lambda s: s.lower())

    def get_general_entries(self) -> list[str]:
        with self._lock:
            return list(self._general)

    def _upsert_entry(self, entries: list[str], note: str, max_items: int) -> tuple[str, list[str]]:
        sig = _note_sig(note)
        for idx, existing in enumerate(entries):
            ex_sig = _note_sig(existing)
            if ex_sig == sig:
                return "already_saved", entries
            if len(sig) >= 8 and len(ex_sig) >= 8 and SequenceMatcher(None, ex_sig, sig).ratio() >= 0.90:
                entries[idx] = note
                return "updated", entries
        entries.append(note)
        if len(entries) > max_items:
            entries = entries[-max_items:]
        return "saved", entries

    def write_memory(self, category: str, note: str) -> dict[str, Any]:
        """Save a memory note under `General` or an app/site category (auto-creating if needed)."""
        raw_cat = str(category or "").strip()
        clean_note = _norm_note(note)
        if not raw_cat:
            return {"status": "error", "action": "write_memory", "error": "category is required"}
        if not clean_note:
            return {"status": "error", "action": "write_memory", "error": "note is required"}

        with self._lock:
            if self._is_general(raw_cat):
                outcome, updated = self._upsert_entry(self._general, clean_note, MAX_GENERAL_ENTRIES)
                self._general = updated
                if outcome != "already_saved":
                    self._general_revision += 1
                    self._save_locked()
                return {
                    "status": "ok",
                    "action": "write_memory",
                    "category": "General",
                    "outcome": outcome,
                    "note": clean_note,
                    "count": len(self._general),
                    "summary": (
                        f"Already saved in General: {clean_note}"
                        if outcome == "already_saved"
                        else f"Saved to General memory ({outcome}): {clean_note}"
                    ),
                }

            resolved = self._resolve_category_locked(raw_cat)
            created = False
            if resolved is None:
                resolved = raw_cat
                self._categories[resolved] = []
                created = True

            outcome, updated = self._upsert_entry(
                self._categories[resolved], clean_note, MAX_ENTRIES_PER_CATEGORY
            )
            self._categories[resolved] = updated
            if outcome != "already_saved" or created:
                self._cat_revision += 1
                self._vec_revision = -1
                self._save_locked()

            return {
                "status": "ok",
                "action": "write_memory",
                "category": resolved,
                "created_category": created,
                "outcome": outcome,
                "note": clean_note,
                "count": len(self._categories[resolved]),
                "summary": (
                    f"Already saved in '{resolved}': {clean_note}"
                    if outcome == "already_saved"
                    else f"Saved to '{resolved}' memory ({'new category' if created else outcome}): {clean_note}"
                ),
            }

    def get_memory(self, category: str = "all") -> dict[str, Any]:
        """Read memory for a specific category (case-insensitive), `General`, or `all`."""
        raw_cat = str(category or "").strip()
        low = _norm_key(raw_cat)
        with self._lock:
            if not raw_cat or low in ("all", "list", "categories", "*"):
                cats = sorted(self._categories.keys(), key=lambda s: s.lower())
                return {
                    "status": "ok",
                    "action": "get_memory",
                    "general": list(self._general),
                    "categories": {c: len(self._categories[c]) for c in cats},
                    "summary": (
                        f"General: {len(self._general)} note(s); "
                        f"Categories ({len(cats)}): {', '.join(cats) if cats else 'none'}"
                    ),
                }

            if self._is_general(raw_cat):
                return {
                    "status": "ok",
                    "action": "get_memory",
                    "category": "General",
                    "entries": list(self._general),
                    "summary": f"General memory has {len(self._general)} note(s).",
                }

            resolved = self._resolve_category_locked(raw_cat)
            if resolved is None:
                cats = sorted(self._categories.keys(), key=lambda s: s.lower())
                return {
                    "status": "ok",
                    "action": "get_memory",
                    "category": raw_cat,
                    "entries": [],
                    "existing_categories": cats,
                    "summary": f"No saved memory for '{raw_cat}'. Existing categories: {', '.join(cats) if cats else 'none'}.",
                }
            entries = list(self._categories[resolved])
            return {
                "status": "ok",
                "action": "get_memory",
                "category": resolved,
                "entries": entries,
                "summary": f"'{resolved}' memory has {len(entries)} note(s).",
            }

    def delete_memory(self, category: str, note_match: str = "") -> dict[str, Any]:
        """Delete a matching note (case-insensitive) or wipe a whole category when `note_match='*'`."""
        raw_cat = str(category or "").strip()
        match_str = str(note_match or "").strip()
        if not raw_cat:
            return {"status": "error", "action": "delete_memory", "error": "category is required"}
        if not match_str:
            return {
                "status": "error",
                "action": "delete_memory",
                "error": "Provide note_match text to delete a specific note, or '*' to delete the entire category.",
            }

        with self._lock:
            is_gen = self._is_general(raw_cat)
            if is_gen:
                target_label = "General"
                entries = self._general
            else:
                resolved = self._resolve_category_locked(raw_cat)
                if resolved is None:
                    cats = sorted(self._categories.keys(), key=lambda s: s.lower())
                    return {
                        "status": "error",
                        "action": "delete_memory",
                        "error": f"Category '{raw_cat}' not found. Existing categories: {', '.join(cats) if cats else 'none'}.",
                    }
                target_label = resolved
                entries = self._categories[resolved]

            if match_str == "*":
                removed = list(entries)
                if is_gen:
                    self._general = []
                    self._general_revision += 1
                else:
                    del self._categories[target_label]
                    self._cat_revision += 1
                    self._vec_revision = -1
                self._save_locked()
                return {
                    "status": "ok",
                    "action": "delete_memory",
                    "category": target_label,
                    "removed": removed,
                    "remaining": 0,
                    "summary": f"Deleted all {len(removed)} note(s) from '{target_label}'.",
                }

            m_low = match_str.lower()
            m_norm = _norm_key(match_str)
            kept: list[str] = []
            removed = []
            for entry in entries:
                if m_low in entry.lower() or (m_norm and m_norm in _norm_key(entry)):
                    removed.append(entry)
                else:
                    kept.append(entry)

            if not removed and m_norm:
                # Mild fuzzy fallback so slight wording differences still delete the right entry.
                best_idx = -1
                best_ratio = 0.0
                for idx, entry in enumerate(entries):
                    ratio = SequenceMatcher(None, m_norm, _norm_key(entry)).ratio()
                    if ratio > best_ratio:
                        best_ratio = ratio
                        best_idx = idx
                if best_idx >= 0 and best_ratio >= 0.72:
                    removed = [entries[best_idx]]
                    kept = [e for i, e in enumerate(entries) if i != best_idx]

            if not removed:
                return {
                    "status": "error",
                    "action": "delete_memory",
                    "category": target_label,
                    "entries": list(entries),
                    "error": f"No note matching '{match_str}' found in '{target_label}'.",
                }

            if is_gen:
                self._general = kept
                self._general_revision += 1
            else:
                if kept:
                    self._categories[target_label] = kept
                else:
                    del self._categories[target_label]
                self._cat_revision += 1
                self._vec_revision = -1
            self._save_locked()
            return {
                "status": "ok",
                "action": "delete_memory",
                "category": target_label,
                "removed": removed,
                "remaining": len(kept),
                "summary": f"Removed {len(removed)} note(s) from '{target_label}'.",
            }

    def _get_loaded_embed_model(self) -> Any:
        """Return already-loaded Model2Vec model without triggering slow network downloads."""
        if self._embedder_getter is not None:
            try:
                return self._embedder_getter()
            except Exception:
                return None
        try:
            from local_matcher import get_local_matcher
            matcher = get_local_matcher()
            if matcher.ready and getattr(matcher, "_model", None) is not None:
                return matcher._model
        except Exception:
            return None
        return None

    def _ensure_cat_vectors_locked(self, model: Any) -> bool:
        if self._vec_revision == self._cat_revision and self._vec_matrix is not None:
            return True
        items: list[tuple[str, str]] = []
        for cat in sorted(self._categories.keys(), key=lambda s: s.lower()):
            for variant in _alias_variants(cat):
                if len(variant) >= 2:
                    items.append((cat, variant))
        if not items:
            self._vec_items = []
            self._vec_matrix = None
            self._vec_revision = self._cat_revision
            return False
        try:
            raw = np.asarray(model.encode([p for _, p in items]), dtype=np.float32)
            norms = np.linalg.norm(raw, axis=1, keepdims=True)
            norms[norms == 0] = 1.0
            self._vec_matrix = raw / norms
            self._vec_items = items
            self._vec_revision = self._cat_revision
            return True
        except Exception:
            return False

    def match_categories(
        self,
        query: str,
        active_window: str = "",
        *,
        max_matches: int = MAX_AUTO_INJECT_CATEGORIES,
        min_embed: float = 0.72,
        min_fuzzy: float = 0.86,
    ) -> list[str]:
        """Return up to `max_matches` saved app/site categories matching query or active window."""
        with self._lock:
            if not self._categories:
                return []
            cat_names = sorted(self._categories.keys(), key=lambda s: s.lower())
            scores: dict[str, float] = {}

            def _bump(cat: str, score: float) -> None:
                if score > scores.get(cat, 0.0):
                    scores[cat] = score

            combined_parts = [p for p in (str(query or "").strip(), str(active_window or "").strip()) if p]
            if not combined_parts:
                return []
            combined_norm = _norm_key(" ".join(combined_parts))
            combined_comp = _compact(" ".join(combined_parts))

            # 1. Exact word-boundary & alias matching (0.02ms, ultra reliable)
            for cat in cat_names:
                for variant in _alias_variants(cat):
                    if len(variant) <= 1:
                        if re.search(rf"(?<![a-z0-9]){re.escape(variant)}(?![a-z0-9])", combined_norm):
                            _bump(cat, 1.0)
                    elif " " in variant:
                        if variant in combined_norm:
                            _bump(cat, 1.0)
                    elif re.search(rf"(?<![a-z0-9]){re.escape(variant)}(?![a-z0-9])", combined_norm):
                        _bump(cat, 0.99)
                    elif len(variant) >= 4 and variant in combined_comp:
                        _bump(cat, 0.95)

            # 2. Local potion-base-8M embedding match on short chunks (zero API latency)
            chunks = _extract_chunks(query, max_chunks=16) + _extract_chunks(active_window, max_chunks=10)
            chunks = list(dict.fromkeys(chunks))
            model = self._get_loaded_embed_model() if (chunks and len(scores) < max_matches) else None
            if model is not None and self._ensure_cat_vectors_locked(model) and self._vec_matrix is not None:
                try:
                    q_raw = np.asarray(model.encode(chunks), dtype=np.float32)
                    q_norms = np.linalg.norm(q_raw, axis=1, keepdims=True)
                    q_norms[q_norms == 0] = 1.0
                    q_vecs = q_raw / q_norms
                    sims = q_vecs @ self._vec_matrix.T  # (n_chunks, n_variants)
                    max_per_var = np.max(sims, axis=0)
                    for idx, score in enumerate(max_per_var):
                        if float(score) >= min_embed:
                            cat_key = self._vec_items[idx][0]
                            _bump(cat_key, float(score))
                except Exception:
                    pass

            # 3. Fuzzy typo fallback on single words (e.g. "youtbe" -> "YouTube")
            if len(scores) < max_matches:
                words = [w for w in _norm_key(" ".join(combined_parts)).split() if len(w) >= 4 and w not in _STOP_WORDS]
                for cat in cat_names:
                    if cat in scores:
                        continue
                    for variant in _alias_variants(cat):
                        if len(variant) < 4 or " " in variant:
                            continue
                        for w in words:
                            r = SequenceMatcher(None, w, variant).ratio()
                            if r >= min_fuzzy:
                                _bump(cat, r * 0.92)

            ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0].lower()))
            return [cat for cat, _ in ranked[:max_matches]]

    def format_system_general_block(self) -> str:
        """Render the `General` memory block for `SYSTEM_INSTRUCTION` on WebSocket connect."""
        with self._lock:
            if not self._general:
                return ""
            lines = ["[General User Memory]"]
            for note in self._general:
                lines.append(f"- {note}")
            return "\n".join(lines)

    def format_turn_memory_context(
        self,
        query: str,
        active_window: str = "",
        *,
        include_general: bool = False,
        max_matches: int = MAX_AUTO_INJECT_CATEGORIES,
    ) -> str:
        """Render compact per-turn memory context: category list + matched notes (+ updated General)."""
        lines: list[str] = []
        with self._lock:
            cats = sorted(self._categories.keys(), key=lambda s: s.lower())
            if include_general and self._general:
                lines.append("[General User Memory (updated)]")
                for note in self._general:
                    lines.append(f"- {note}")
            if cats:
                lines.append(f"[Saved Memory Categories: {', '.join(cats)}]")

        if cats:
            matched = self.match_categories(query, active_window=active_window, max_matches=max_matches)
            if matched:
                with self._lock:
                    for cat in matched:
                        entries = self._categories.get(cat, [])
                        if entries:
                            lines.append(f"[Memory — {cat}]")
                            for note in entries:
                                lines.append(f"- {note}")
        return "\n".join(lines)


_STORE_SINGLETON: Optional[MemoryStore] = None
_STORE_LOCK = threading.Lock()


def get_memory_store() -> MemoryStore:
    global _STORE_SINGLETON
    if _STORE_SINGLETON is None:
        with _STORE_LOCK:
            if _STORE_SINGLETON is None:
                _STORE_SINGLETON = MemoryStore()
    return _STORE_SINGLETON
