"""Zero-OCR dynamic STT vocabulary builder powered by Windows UIA and window titles."""

from __future__ import annotations

import os
import re
import threading
import time
from typing import Any, Callable, Iterable, Optional, Sequence

from desktop_tools import _enum_visible_windows
from session_logger import SessionLogger


# Generic UI verbs, navigation noise, stopwords, adverbs, and fillers to strip from scraped text.
_STOPWORDS: frozenset[str] = frozenset({
    # Articles / pronouns / conjunctions / prepositions / auxiliaries
    "a", "an", "the", "and", "or", "but", "if", "then", "else", "when", "while", "where",
    "what", "which", "who", "whom", "whose", "why", "how", "that", "this", "these", "those",
    "i", "me", "my", "mine", "we", "us", "our", "ours", "you", "your", "yours",
    "he", "him", "his", "she", "her", "hers", "it", "its", "they", "them", "their", "theirs",
    "in", "on", "at", "to", "for", "from", "of", "by", "with", "without", "into", "onto",
    "over", "under", "above", "below", "between", "through", "during", "before", "after",
    "about", "against", "across", "around", "near", "off", "out", "up", "down",
    "is", "am", "are", "was", "were", "be", "been", "being", "do", "does", "did", "done",
    "have", "has", "had", "can", "could", "will", "would", "shall", "should", "may", "might", "must",
    "as", "so", "than", "such", "both", "each", "few", "more", "most", "other", "some", "any", "all", "no", "not", "nor",
    "own", "same", "only", "very", "too", "just", "also", "even", "still", "ever", "never", "always",
    "really", "actually", "literally", "already", "almost", "enough", "quite", "rather", "pretty",
    "quickly", "slowly", "easily", "simply", "automatically", "currently", "recently", "directly",
    "here", "there", "now", "today", "tomorrow", "yesterday", "again", "once", "twice", "well", "better", "best",
    # Common Hinglish/filler words
    "bro", "bhai", "yaar", "haan", "nahi", "kya", "hai", "hain", "tha", "thi", "kar", "karo", "kardo",
    "mere", "mera", "meri", "tum", "aap", "ye", "wo", "woh", "ab", "abhi", "phir", "aur", "par", "lekin",
    # Generic UI chrome & command verbs
    "click", "tap", "press", "hit", "open", "close", "exit", "quit", "launch", "run", "start", "stop",
    "save", "saved", "saving", "delete", "remove", "clear", "reset", "cancel", "apply", "confirm", "done",
    "edit", "cut", "copy", "paste", "undo", "redo", "select", "deselect", "insert", "replace", "rename",
    "search", "find", "filter", "sort", "browse", "go", "back", "forward", "refresh", "reload", "retry",
    "next", "prev", "previous", "skip", "submit", "send", "post", "reply", "share", "download", "upload",
    "play", "pause", "resume", "mute", "unmute", "volume", "fullscreen", "miniplayer", "theater", "autoplay",
    "like", "dislike", "subscribe", "subscribed", "unsubscribe", "follow", "following", "comment", "comments",
    "sign", "signin", "signup", "login", "logout", "register", "account", "profile", "settings", "setting",
    "options", "option", "preferences", "menu", "main", "home", "page", "pages", "tab", "tabs", "new",
    "window", "windows", "file", "files", "folder", "folders", "view", "views", "help", "about", "tools",
    "show", "hide", "expand", "collapse", "toggle", "enable", "disable", "enabled", "disabled", "active",
    "maximize", "minimize", "restore", "pin", "unpin", "drag", "drop", "scroll", "zoom", "resize", "move",
    "add", "create", "make", "update", "install", "uninstall", "check", "uncheck", "switch", "change",
    "load", "loading", "wait", "waiting", "error", "warning", "info", "ok", "okay", "yes", "true", "false",
    "untitled", "document", "text", "button", "link", "image", "video", "audio", "item", "list", "panel",
    "bar", "header", "footer", "sidebar", "toolbar", "dialog", "popup", "notification", "notifications",
    "inbox", "drafts", "spam", "trash", "sent", "starred", "unread", "read", "more", "less", "details",
    "hour", "hours", "min", "mins", "minute", "minutes", "sec", "secs", "second", "seconds", "ago", "day", "days",
    "month", "year", "views", "watching", "live", "stream", "online", "offline", "free", "pro", "beta",
    "http", "https", "www", "com", "org", "net", "html", "php", "exe", "lnk", "dll", "tmp", "index",
    "system", "default", "unnamed", "blank", "empty", "none", "null", "unknown", "user", "admin",
    "left", "right", "top", "bottom", "center", "middle", "side", "area", "box", "field", "input", "output",
    "scrollable", "content", "container", "region", "section", "group", "personal", "work", "guest",
    "ran", "running", "finding", "searching", "opening", "closing", "saving", "sending", "clicked",
})

_URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s]+")
_SEP_RE = re.compile(r"\s*(?:\||—|–|·|•|»|›|::| - )\s*")
_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9.+#_-]{1,31}")
_ALLOWED_TERM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 .+#_'/-]{0,46}[A-Za-z0-9+#]$|^[A-Za-z0-9]{2}$")
_NOISE_NUM_RE = re.compile(r"^\d+[\d:.,/%x×-]*$", re.IGNORECASE)
_COUNT_PREFIX_RE = re.compile(r"^\(\d+\+?\)\s*")
_COUNT_SUFFIX_RE = re.compile(r"\s+\d{1,3}:\d{2}(?::\d{2})?$")
_HEX_RE = re.compile(r"^[0-9a-f]{8,}$", re.IGNORECASE)
_GENERIC_EXE_IGNORE: frozenset[str] = frozenset({
    "applicationframehost", "explorer", "svchost", "dwm", "shellexperiencehost",
    "searchhost", "startmenuexperiencehost", "textinputhost", "rundll32",
    "conhost", "cmd", "python", "pythonw", "windowsterminal", "openconsole",
})


def _sanitize_term(term: str) -> str:
    clean = " ".join((term or "").replace("\r", " ").replace("\n", " ").split()).strip(" \t.,;:!?()[]{}\"'`~")
    if len(clean) < 2 or len(clean) > 48:
        return ""
    if not _ALLOWED_TERM_RE.match(clean):
        return ""
    if _NOISE_NUM_RE.match(clean) or _HEX_RE.match(clean):
        return ""
    return clean


def _normalize_title_key(title: str) -> str:
    """Normalize a window title so clock ticks or unread badges don't trigger reconnects."""
    t = _COUNT_PREFIX_RE.sub("", (title or "").strip())
    t = _COUNT_SUFFIX_RE.sub("", t)
    t = re.sub(r"\b\d{1,2}:\d{2}(?::\d{2})?\b", "", t)
    t = re.sub(r"\b\d+\s*(?:unread|new|notifications?)\b", "", t, flags=re.IGNORECASE)
    t = " ".join(t.split()).strip().lower()
    return t


def _casing_score(term: str) -> int:
    """Prefer brand/PascalCase/acronym casing over plain lowercase."""
    if not term:
        return 0
    if any(ch.isupper() for ch in term[1:]):
        return 3  # CamelCase, PascalCase, acronyms (e.g., GitHub, YouTube, UIA, FFmpeg)
    if term[0].isupper():
        return 2
    return 1


def _is_meaningful_word(word: str) -> bool:
    if not word:
        return False
    low = word.lower().strip("._-+#")
    if len(low) < 2 or low in _STOPWORDS:
        return False
    if _NOISE_NUM_RE.match(low) or _HEX_RE.match(low):
        return False
    # Reject super long gibberish / hash-like strings without separators
    if len(low) > 24 and not any(c in word for c in "._-"):
        return False
    # Keep acronyms / mixed-case / technical tokens
    if any(c.isupper() for c in word) or any(c in word for c in "+#._"):
        return True
    # Reject tiny 2-letter lowercase words (almost always noise)
    if len(low) <= 2:
        return False
    return True


def _extract_phrases_and_words(raw_text: str, *, include_phrases: bool = True) -> list[str]:
    """Extract clean noun phrases and significant words from a UI label or window title."""
    if not raw_text:
        return []
    text = _COUNT_PREFIX_RE.sub("", raw_text)
    text = _URL_RE.sub(" ", text)
    text = _PATH_RE.sub(" ", text)
    text = text.replace("\r", " ").replace("\n", " ")

    results: list[str] = []
    for segment in _SEP_RE.split(text):
        seg = " ".join(segment.split()).strip()
        if not seg:
            continue

        # Grab clean single tokens first (captures brand names, camelCase, acronyms, technical terms).
        tokens = _TOKEN_RE.findall(seg)
        kept_tokens: list[str] = []
        for tok in tokens:
            t_clean = tok.strip("._-").rstrip(".")
            if not _is_meaningful_word(t_clean):
                continue
            # Strip trailing file extensions for cleaner speech recognition hints
            low = t_clean.lower()
            if "." in t_clean and low.rsplit(".", 1)[-1] in {"py", "js", "ts", "md", "txt", "json", "exe", "pdf", "png", "jpg", "mp4"}:
                stem = t_clean.rsplit(".", 1)[0]
                if _is_meaningful_word(stem):
                    t_clean = stem
            san = _sanitize_term(t_clean)
            if san:
                kept_tokens.append(san)
                results.append(san)

        # Optionally include short 2-3 word title/heading phrases (e.g., "PDF Editors", "Windows Terminal").
        if include_phrases and 2 <= len(seg.split()) <= 4:
            words_raw = [w.strip(".,;:!?()[]{}\"'`~") for w in seg.split()]
            if all(w and not _NOISE_NUM_RE.match(w) for w in words_raw):
                meaningful_count = sum(1 for w in words_raw if _is_meaningful_word(w))
                if meaningful_count >= 2:
                    phrase = _sanitize_term(" ".join(words_raw))
                    if phrase and phrase.lower() not in _STOPWORDS:
                        results.append(phrase)

        # Also preserve contiguous pairs of kept proper-noun/capitalized tokens from longer titles.
        if include_phrases and 2 <= len(kept_tokens) <= 6:
            for a, b in zip(kept_tokens, kept_tokens[1:]):
                if (a[0].isupper() and b[0].isupper()) and a.lower() != b.lower():
                    pair = _sanitize_term(f"{a} {b}")
                    if pair:
                        results.append(pair)

    return results


def _exe_to_friendly_name(exe_name: str) -> str:
    stem = os.path.splitext((exe_name or "").strip())[0]
    if not stem or stem.lower() in _GENERIC_EXE_IGNORE:
        return ""
    if len(stem) < 2 or len(stem) > 32:
        return ""
    return _sanitize_term(stem.replace("_", " ").replace("-", " "))


def build_custom_vocabulary(
    base_vocab: Sequence[str],
    *,
    memory_categories: Iterable[str] = (),
    fg_title: str = "",
    open_windows: Iterable[dict[str, Any]] = (),
    uia_texts: Iterable[str] = (),
    max_terms: int = 250,
) -> tuple[tuple[str, ...], frozenset[str]]:
    """Build a prioritized, deduplicated STT vocabulary tuple and its dynamic lower-case term set."""
    ordered_keys: list[str] = []
    best_form: dict[str, str] = {}
    base_keys: set[str] = set()

    def _add(term: str, *, is_base: bool = False) -> None:
        san = _sanitize_term(term)
        if not san:
            return
        key = san.lower()
        if key in best_form:
            # Upgrade casing only if not pinned base and new form is higher-signal.
            if not is_base and key not in base_keys and _casing_score(san) > _casing_score(best_form[key]):
                best_form[key] = san
            return
        if len(ordered_keys) >= max_terms:
            return
        best_form[key] = san
        ordered_keys.append(key)
        if is_base:
            base_keys.add(key)

    # 1. Pinned base vocabulary (always first).
    for item in base_vocab:
        _add(item, is_base=True)

    # 2. Saved memory categories (user's own apps/websites).
    for cat in memory_categories:
        _add(cat)
        for tok in _extract_phrases_and_words(cat, include_phrases=False):
            _add(tok)

    # 3. Active foreground window title (highest contextual priority).
    if fg_title:
        for term in _extract_phrases_and_words(fg_title, include_phrases=True):
            _add(term)

    # 4. Open window titles and executable names.
    for win in open_windows:
        if not isinstance(win, dict):
            continue
        b_name = str(win.get("browser") or "").strip()
        if b_name:
            _add(b_name)
        exe_friendly = "" if b_name else _exe_to_friendly_name(str(win.get("exe") or ""))
        if exe_friendly:
            _add(exe_friendly)
        title = str(win.get("title") or "").strip()
        if title and title != fg_title:
            for term in _extract_phrases_and_words(title, include_phrases=True):
                _add(term)

    # 5. Visible UIA text nodes & interactive element labels.
    for raw in uia_texts:
        if len(ordered_keys) >= max_terms:
            break
        for term in _extract_phrases_and_words(raw, include_phrases=True):
            _add(term)
            if len(ordered_keys) >= max_terms:
                break

    final_vocab = tuple(best_form[k] for k in ordered_keys)
    dynamic_keys = frozenset(k for k in ordered_keys if k not in base_keys)
    return final_vocab, dynamic_keys


def should_refresh_vocab(
    old_dynamic: frozenset[str],
    new_dynamic: frozenset[str],
    old_win_key: str,
    new_win_key: str,
    *,
    min_added_terms: int = 2,
    min_jaccard_delta: float = 0.15,
) -> bool:
    """Return True only when the dynamic vocabulary changed meaningfully enough to refresh WS."""
    if not old_dynamic and new_dynamic:
        return True
    if old_dynamic == new_dynamic:
        return False
    added_count = len(new_dynamic - old_dynamic)
    diff_count = len(old_dynamic ^ new_dynamic)
    union_size = max(1, len(old_dynamic | new_dynamic))
    jaccard_delta = diff_count / union_size
    if old_win_key != new_win_key and added_count >= 1:
        return True
    return added_count >= min_added_terms and jaccard_delta >= min_jaccard_delta


class DynamicVocabRefresher:
    """Periodically harvests UIA + window titles + memory categories for STT customVocabulary."""

    def __init__(
        self,
        *,
        scanner: Any,
        transcriber: Any,
        base_vocab: Sequence[str],
        memory_store: Any = None,
        logger: Optional[SessionLogger] = None,
        exclude_hwnd: int = 0,
        poll_interval_s: float = 1.5,
        debounce_s: float = 0.8,
        same_window_rescan_s: float = 20.0,
        max_terms: int = 250,
    ) -> None:
        self._scanner = scanner
        self._transcriber = transcriber
        self._base_vocab = tuple(base_vocab)
        self._memory_store = memory_store
        self._logger = logger
        self._exclude_hwnd = int(exclude_hwnd)
        self._poll_interval_s = max(0.5, float(poll_interval_s))
        self._debounce_s = max(0.2, float(debounce_s))
        self._same_window_rescan_s = max(5.0, float(same_window_rescan_s))
        self._max_terms = max(20, min(1000, int(max_terms)))

        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._last_seen_hwnd: int = 0
        self._last_seen_win_key: str = ""
        self._last_change_at: float = 0.0
        self._last_scan_at: float = 0.0
        self._applied_win_key: str = ""
        self._applied_dynamic: frozenset[str] = frozenset()
        self._applied_vocab: tuple[str, ...] = self._base_vocab

    def set_exclude_hwnd(self, hwnd: int) -> None:
        self._exclude_hwnd = int(hwnd)

    def trigger_now(self) -> None:
        """Ask the watcher to rescan on the next wakeup (e.g., right when mic is unmuted)."""
        self._last_scan_at = 0.0
        self._wake_event.set()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            daemon=True,
            name="stt-vocab-refresher",
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread is not None and self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=1.5)
        self._thread = None

    def _collect_memory_categories(self) -> list[str]:
        if self._memory_store is None:
            return []
        try:
            cats = self._memory_store.list_categories()
            return [str(c) for c in cats if c]
        except Exception:
            return []

    def refresh_once(self) -> bool:
        """Run one UIA + window-title vocab scan and push to the transcriber if meaningfully changed."""
        if getattr(self._transcriber, "quota_exhausted", False):
            return False

        try:
            fg_hwnd, fg_title, uia_texts = self._scanner.scan_vocab_texts(max_items=180)
        except Exception:
            fg_hwnd, fg_title, uia_texts = 0, "", []

        try:
            open_wins = _enum_visible_windows(self._exclude_hwnd)
        except Exception:
            open_wins = []

        mem_cats = self._collect_memory_categories()
        vocab, dynamic_keys = build_custom_vocabulary(
            self._base_vocab,
            memory_categories=mem_cats,
            fg_title=fg_title,
            open_windows=open_wins,
            uia_texts=uia_texts,
            max_terms=self._max_terms,
        )
        win_key = f"{fg_hwnd}|{_normalize_title_key(fg_title)}"
        self._last_scan_at = time.monotonic()

        if not should_refresh_vocab(
            self._applied_dynamic,
            dynamic_keys,
            self._applied_win_key,
            win_key,
        ):
            self._applied_win_key = win_key
            return False

        self._applied_dynamic = dynamic_keys
        self._applied_win_key = win_key
        self._applied_vocab = vocab
        updated = False
        try:
            updated = bool(self._transcriber.update_custom_vocabulary(vocab))
        except Exception:
            updated = False
        if updated and self._logger is not None:
            added = len(vocab) - len(self._base_vocab)
            sample = ", ".join(vocab[len(self._base_vocab):len(self._base_vocab) + 12])
            self._logger.log(
                "STT_VOCAB_SCANNED",
                f"win={fg_title[:48]!r} total={len(vocab)} dynamic={max(0, added)} sample=[{sample}]",
            )
        return updated

    def _run_loop(self) -> None:
        # Initial fast scan shortly after startup so first unmute already has fresh context.
        self._wake_event.wait(timeout=0.6)
        if not self._stop_event.is_set() and not getattr(self._transcriber, "quota_exhausted", False):
            self.refresh_once()

        while not self._stop_event.is_set():
            self._wake_event.wait(timeout=self._poll_interval_s)
            forced = self._wake_event.is_set()
            self._wake_event.clear()
            if self._stop_event.is_set():
                break
            if getattr(self._transcriber, "quota_exhausted", False):
                break

            now = time.monotonic()
            if forced:
                self.refresh_once()
                continue

            try:
                fg_hwnd, fg_title = self._scanner.get_foreground_target_info()
            except Exception:
                continue

            win_key = f"{fg_hwnd}|{_normalize_title_key(fg_title)}"
            if win_key != self._last_seen_win_key or fg_hwnd != self._last_seen_hwnd:
                self._last_seen_hwnd = fg_hwnd
                self._last_seen_win_key = win_key
                self._last_change_at = now
                continue

            # Debounce after window/title change so rapid Alt+Tab settles before scanning UIA.
            if self._last_change_at > self._last_scan_at and (now - self._last_change_at) >= self._debounce_s:
                self.refresh_once()
            elif (now - self._last_scan_at) >= self._same_window_rescan_s:
                # Only do periodic same-window rescans when the mic is actually listening.
                if getattr(self._transcriber, "is_listening", False):
                    self.refresh_once()
