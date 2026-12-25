import argparse
import ctypes
import os
from pathlib import Path
import sys
import threading

from actions import THINKING_LEVELS, DesktopActionExecutor, normalize_thinking_level
from decision_verifier import DecisionVerifier, load_decision_keys_from_opencode
from desktop_tools import DesktopToolbox
from hybrid_engine import ORCA_PLANNER_MODELS, TOKENHARBOR_PLANNER_MODELS, HybridConfig, HybridEngine, load_orcarouter_key_from_opencode
from live_client import GeminiLiveEngine, LiveConfig
from live_tts import GeminiLiveTTSSpeaker, LiveTTSConfig
from live_web import LiveWebServer
from overlay_ui import OverlayWindow
from qwen_client import (
    GROQ_MODEL_PRESETS,
    NIM_MODEL_PRESETS,
    OPENROUTER_MODEL_PRESETS,
    ORCA_MODEL_PRESETS,
    QwenConfig,
    QwenEngine,
    VisualGrounder,
    normalize_qwen_mode,
    resolve_nim_model,
)
from session_logger import SessionLogger
from terminal_tui import TerminalTUI
from stt_vocab import DynamicVocabRefresher
from transcribe_client import (
    DEFAULT_TRANSCRIBE_VOCAB,
    GeminiLiveTranscriber,
    TranscribeConfig,
    is_filler_utterance,
)
from ui_grounding import UIAScanner


def _load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


def main() -> None:
    parser = argparse.ArgumentParser(description="Free-Drive desktop voice & vision agent")
    parser.add_argument(
        "-e",
        "--expose",
        action="store_true",
        help="Start the dark-mode live monitoring dashboard exposed on LAN (0.0.0.0)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8765,
        help="Port for the --expose live dashboard server (default: 8765)",
    )
    parser.add_argument('--shared-input', action='store_true',
                        help='Allow physical mouse and keyboard input for this session')
    cli_args, _ = parser.parse_known_args()

    if sys.platform == "win32":
        try:
            _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            _k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
            _k32.CreateMutexW.restype = ctypes.c_void_p
            _singleton_mutex = _k32.CreateMutexW(None, False, "Local\\UnhandyDesktopAgentSingleton")
            if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
                print("[Unhandy] Another instance is already running — exiting duplicate launch.")
                return
        except Exception:
            pass

    if sys.platform == "win32":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass

    _load_dotenv(Path(__file__).resolve().parent / ".env")
    if cli_args.shared_input:
        os.environ['UNHANDY_INPUT_MODE'] = 'shared'

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key or api_key == "your_gemini_api_key_here":
        raise SystemExit("Missing GEMINI_API_KEY in environment or .env file.")
    nv_key = (os.environ.get("NVIDIA_API_KEY") or os.environ.get("NVAPI_KEY") or "").strip()
    groq_key = os.environ.get("GROQ_API_KEY", "").strip()
    orca_key = (os.environ.get("ORCAROUTER_API_KEY") or "").strip() or load_orcarouter_key_from_opencode()
    tokenharbor_key = (os.environ.get("TOKENHARBOR_API_KEY") or "").strip()
    oc_or_key, oc_subq_key = load_decision_keys_from_opencode()
    openrouter_key = (os.environ.get("OPENROUTER_API_KEY") or "").strip() or oc_or_key
    subq_key = (os.environ.get("SUBQ_API_KEY") or os.environ.get("SUBQUADRATIC_API_KEY") or "").strip() or oc_subq_key
    decision_model = os.environ.get("DECISION_MODEL", "").strip()

    fps = float(os.environ.get("SCREEN_FPS", "1.5"))
    model = os.environ.get("GEMINI_LIVE_MODEL", "models/gemini-4-live")
    transcribe_model = os.environ.get("GEMINI_TRANSCRIBE_MODEL", "models/gemini-3.5-transcribe-live")
    thinking_level = "MINIMAL"
    default_fast_model = ORCA_MODEL_PRESETS[0] if orca_key else ("qwen/qwen4-35b-a3b" if nv_key else "openai/gpt-oss-120b")
    qwen_model = resolve_nim_model(
        os.environ.get("ORCA_MODEL")
        or os.environ.get("QWEN_NIM_MODEL")
        or os.environ.get("NIM_MODEL")
        or os.environ.get("GROQ_MODEL")
        or default_fast_model
    )
    qwen_mode = normalize_qwen_mode(os.environ.get("QWEN_MODE", "computer_use"))
    qwen_effort = "MINIMAL"
    qwen_thinking = False
    verifier_enabled = False
    initial_backend = "gemini"
    default_hyb = "tokenharbor" if tokenharbor_key else ("orca" if orca_key else ("groq" if groq_key else "gemini"))
    hybrid_provider = os.environ.get("HYBRID_PROVIDER", default_hyb).strip().lower()
    if (
        hybrid_provider not in ("orca", "tokenharbor", "openrouter", "groq", "gemini")
        or (hybrid_provider == "orca" and not orca_key)
        or (hybrid_provider == "tokenharbor" and not tokenharbor_key)
        or (hybrid_provider == "openrouter" and not openrouter_key)
        or (hybrid_provider == "groq" and not groq_key)
    ):
        hybrid_provider = "gemini"
    subtitles = os.environ.get("SUBTITLES_ENABLED", "true").lower() in ("1", "true", "yes")
    tts_voice = os.environ.get("GEMINI_LIVE_VOICE", "Koda").strip() or "Koda"
    force_local_tts = (
        os.environ.get("FORCE_LOCAL_TTS", "").strip().lower() in ("1", "true", "yes", "on")
        or os.environ.get("DISABLE_CLOUD_TTS", "").strip().lower() in ("1", "true", "yes", "on")
    )
    tts_enabled: list[bool] = [
        os.environ.get("TTS_ENABLED", "true").lower() in ("1", "true", "yes")
    ]
    speaker_muted = True if force_local_tts else (not tts_enabled[0])

    cfg = LiveConfig(
        api_key=api_key,
        model=model,
        voice_name=tts_voice,
        thinking_level=thinking_level,
        fps=fps,
        speaker_muted=speaker_muted,
    )
    qcfg = QwenConfig(api_key=nv_key, groq_api_key=groq_key, orca_api_key=orca_key, openrouter_api_key=openrouter_key, model=qwen_model)
    hcfg = HybridConfig(
        gemini_api_key=api_key,
        groq_api_key=groq_key,
        orca_api_key=orca_key,
        tokenharbor_api_key=tokenharbor_key,
        openrouter_api_key=openrouter_key,
        subq_api_key=subq_key,
        decision_model=decision_model,
        llm_provider=hybrid_provider,
        effort=qwen_effort,
    )

    ui_ref: list[OverlayWindow] = []
    def on_verifying(active: bool) -> None:
        if ui_ref:
            ui_ref[0].push_event('cursor_verify', 'start' if active else 'end')

    scanner = UIAScanner()
    logger = SessionLogger()
    verifier = DecisionVerifier(
        api_key=api_key,
        model=decision_model,
        enabled=verifier_enabled,
        subq_api_key=subq_key,
        openrouter_api_key=openrouter_key,
        logger=logger,
        on_verifying=on_verifying,
    )
    toolbox = DesktopToolbox(workspace_dir=Path(__file__).resolve().parent)
    grounder = (
        VisualGrounder(api_key=nv_key, groq_api_key=groq_key, orca_api_key=orca_key, model=qwen_model)
        if (initial_backend != "gemini" and (nv_key or groq_key or orca_key))
        else None
    )
    active_backend: list[str] = [initial_backend]
    mic_muted: list[bool] = [True]

    tui = TerminalTUI(
        on_shortcut=lambda act: ui_ref[0].trigger_hotkey(act) if ui_ref else None,
        session_dir=str(logger.session_dir),
    )
    def _prov_short(prov_name: str, model_id: str = "") -> str:
        low_p = (prov_name or "").strip().lower()
        low_m = (model_id or "").strip().lower()
        if low_p in ("tokenharbor", "th"):
            return "TH"
        if low_p in ("orca", "orcarouter"):
            return "Orca"
        if low_p in ("openrouter", "or"):
            return "OR"
        if low_p == "groq":
            return "Groq"
        if low_p in ("subq", "snap"):
            return "SubQ"
        if low_p in ("gemini", "google", "gem"):
            return "Gem"
        if "pplx" in low_m or "openrouter" in low_m or low_m.endswith(":free") and "/" in low_m:
            return "OR"
        if "subq" in low_m or "snap" in low_m:
            return "SubQ"
        if "gemini" in low_m:
            return "Gem"
        if "nvidia" in low_m or "nemotron" in low_m or "inkling" in low_m or "minimax" in low_m:
            return "NIM"
        return ""

    if initial_backend == "hybrid":
        if hybrid_provider == "tokenharbor":
            hyb_m = hcfg.tokenharbor_llm_model
        elif hybrid_provider == "orca":
            hyb_m = hcfg.orca_llm_model
        elif hybrid_provider == "openrouter":
            hyb_m = hcfg.openrouter_llm_model
        elif hybrid_provider == "groq":
            hyb_m = hcfg.groq_llm_model
        else:
            hyb_m = hcfg.gemini_llm_model
        init_llm_lbl = f"hybrid:{hyb_m} ({_prov_short(hybrid_provider, hyb_m)})"
    elif initial_backend == "gemini":
        init_llm_lbl = f"{model} (Gem)"
    else:
        ps = _prov_short("", qwen_model)
        init_llm_lbl = f"{qwen_model} ({ps})" if ps else qwen_model
    dec_ps = _prov_short("", verifier.active_model)
    init_dec_lbl = f"{verifier.active_model} ({dec_ps})" if dec_ps else verifier.active_model
    tui.update_state(
        backend="qwen" if initial_backend == "hybrid" else initial_backend,
        model=init_llm_lbl,
        effort=thinking_level if initial_backend == "gemini" else qwen_effort,
        verifier_enabled=verifier.enabled,
        last_verify="Ledger ready" if initial_backend == 'gemini' else (init_dec_lbl if verifier.enabled else 'OFF'),
        mode="hybrid" if initial_backend == "hybrid" else qwen_mode,
        mic_muted=True,
        tts_enabled=tts_enabled[0],
        tts_voice=(os.environ.get("CHOTU_TTS_VOICE", "af_nicole").strip() or "af_nicole") if force_local_tts else tts_voice,
        status="Starting",
    )

    tts_speaker = GeminiLiveTTSSpeaker(
        LiveTTSConfig(
            api_key=api_key,
            model=model,
            voice_name=tts_voice,
            enabled=tts_enabled[0] and (force_local_tts or initial_backend != "gemini"),
            force_local=force_local_tts,
        ),
        logger=logger,
    )
    tts_buf: list[str] = []

    def on_event(kind: str, payload: str) -> None:
        if ui_ref:
            # A Live turn can finish while a loop or screen watch is still running.
            overlay_payload = payload
            if kind == "status" and payload == "live" and active_backend[0] == "gemini":
                if gemini_engine._loop_mgr.is_running:
                    overlay_payload = "executing"
                # Watch completion itself emits 'live' just before its worker exits.
                elif threading.current_thread() is gemini_engine._thread and gemini_engine._screen_watcher.is_watching:
                    overlay_payload = "watching"
            ui_ref[0].push_event(kind, overlay_payload)
        if kind == "user_text":
            tts_buf.clear()
            tts_speaker.cancel()
            tui.update_state(voice_interim="")
            tui.add_timeline("USER", payload, outcome="INFO")
            tui.add_feed("USER", payload)
        elif kind == "user_transcript":
            tui.add_timeline("VOICE", payload, outcome="INFO")
            tui.add_feed("VOICE", payload)
        elif kind == "voice_interim":
            tui.update_state(voice_interim=payload)
        elif kind == "voice_final":
            tts_buf.clear()
            tts_speaker.cancel()
        elif kind == "ai_transcript":
            tui.append_reply(payload, role="MODEL")
            if (force_local_tts or active_backend[0] != "gemini") and tts_enabled[0] and payload:
                tts_buf.append(payload)
        elif kind == "turn_complete":
            tui.finish_reply()
            if (force_local_tts or active_backend[0] != "gemini") and tts_enabled[0] and tts_buf:
                full_reply = "".join(tts_buf).strip()
                tts_buf.clear()
                if full_reply:
                    tts_speaker.speak(full_reply, interrupt=True)
            else:
                tts_buf.clear()
        elif kind == "status":
            tui.update_state(status=payload.capitalize() or "Ready")
        elif kind == "tokens_usage":
            try:
                tui.update_state(last_tokens=int(payload))
            except ValueError:
                pass
        elif kind == "error":
            tui.add_timeline("SYS", payload, outcome="ERR")
            tui.add_feed("ERROR", payload)
        elif kind == "actions_paused":
            tts_buf.clear()
            tts_speaker.cancel()
            tui.update_state(pointer_locked=False)
            tui.add_timeline("SYS", "Actions paused (Esc kill switch)", outcome="ABORT")

    def on_visual(px: int, py: int, label: str) -> None:
        if ui_ref:
            ui_ref[0].show_target_ring(px, py, label)

    def on_kill_switch() -> None:
        tui.update_state(pointer_locked=False)
        if ui_ref:
            ui_ref[0].push_event("actions_paused", "")

    def _on_working_changed(working: bool) -> None:
        # Never block the user's physical mouse during network/planning calls (#29)
        tui.update_state(pointer_locked=False)

    executor = DesktopActionExecutor(
        on_visual=on_visual,
        on_kill_switch=on_kill_switch,
        snap_lookup=scanner.find_nearest_match,
        point_lookup=scanner.find_element_at,
        name_lookup=scanner.find_by_name,
        id_lookup=scanner.get_by_id,
        ground_lookup=grounder.ground if grounder is not None else None,
        toolbox=toolbox,
    )
    toolbox._key_tapper = executor.tap_key
    logger.log('INPUT_MODE', 'independent' if executor.independent else 'shared (physical input enabled)')
    gemini_engine = GeminiLiveEngine(
        cfg,
        on_event=on_event,
        executor=executor,
        scanner=scanner,
        logger=logger,
        verifier=verifier,
        on_telemetry=tui.handle_telemetry,
    )
    qwen_engine = QwenEngine(
        qcfg,
        on_event=on_event,
        executor=executor,
        scanner=scanner,
        logger=logger,
        verifier=verifier,
        initial_thinking=qwen_thinking,
        initial_effort=qwen_effort,
        initial_mode=qwen_mode,
        on_working_changed=_on_working_changed,
        on_model_changed=grounder.set_model if grounder is not None else None,
        on_telemetry=tui.handle_telemetry,
    )
    if grounder is not None:
        grounder.set_http_client_getter(qwen_engine._ensure_http)
    hybrid_engine = HybridEngine(
        hcfg,
        on_event=on_event,
        executor=executor,
        scanner=scanner,
        logger=logger,
        verifier=verifier,
        on_working_changed=_on_working_changed,
        on_telemetry=tui.handle_telemetry,
    )

    def _show_notice(msg: str) -> None:
        on_event("error", msg)

    stt_fallback_to_live: list[bool] = [False]

    def _is_agent_speaking(grace_s: float = 0.55) -> bool:
        if active_backend[0] == "gemini":
            return gemini_engine.is_speaking(grace_s=grace_s)
        return tts_speaker.is_speaking(grace_s=grace_s)

    def _on_transcribe_event(kind: str, payload: str) -> None:
        if kind == "interim":
            on_event("voice_interim", payload)
        elif kind == "error":
            _show_notice(payload)
        elif kind == "vocab_applied":
            tui.add_timeline("VOICE", f"STT vocab active ({payload})", outcome="INFO")
        elif kind == "status":
            tui.add_timeline("VOICE", f"Transcriber {payload}", outcome="WARN" if payload == "quota_exhausted" else "INFO")
            if payload == "listening":
                on_event("voice_interim", "")

    def _on_transcribe_final(spoken_text: str) -> None:
        if active_backend[0] == "gemini" and stt_fallback_to_live[0]:
            return
        cleaned = spoken_text.strip()
        if not cleaned:
            return
        if _is_agent_speaking(grace_s=0.6):
            logger.log("STT_SKIPPED_ECHO", cleaned)
            return
        if is_filler_utterance(cleaned):
            logger.log("STT_SKIPPED_FILLER", cleaned)
            return
        on_event("voice_final", cleaned)
        route_send_text(cleaned)

    vocab_refresher_ref: list[DynamicVocabRefresher] = []

    def _on_transcribe_quota_exhausted(reason: str) -> None:
        if stt_fallback_to_live[0]:
            return
        stt_fallback_to_live[0] = True
        if vocab_refresher_ref:
            vocab_refresher_ref[0].stop()
        logger.log("STT_FALLBACK", f"{transcribe_model} quota exhausted -> {model} STT | {reason}")
        tui.add_timeline("VOICE", f"Transcribe limit reached -> switched to Gemini 4 Live STT", outcome="WARN")
        _show_notice("Transcribe daily limit reached — switched to Gemini 4 Live STT.")
        if active_backend[0] == "gemini" and not mic_muted[0]:
            gemini_engine.set_mic_muted(False)

    transcriber = GeminiLiveTranscriber(
        TranscribeConfig(api_key=api_key, model=transcribe_model),
        on_final=_on_transcribe_final,
        on_interim=lambda txt: (None if _is_agent_speaking(grace_s=0.55) else on_event("voice_interim", txt)),
        on_event=_on_transcribe_event,
        on_quota_exhausted=_on_transcribe_quota_exhausted,
        logger=logger,
        echo_guard=lambda: _is_agent_speaking(grace_s=0.55),
    )
    vocab_refresher = DynamicVocabRefresher(
        scanner=scanner,
        transcriber=transcriber,
        base_vocab=DEFAULT_TRANSCRIBE_VOCAB,
        memory_store=gemini_engine._memory_store,
        logger=logger,
    )
    vocab_refresher_ref.append(vocab_refresher)

    def route_toggle_mic(muted: bool) -> None:
        mic_muted[0] = bool(muted)
        tui.update_state(mic_muted=mic_muted[0], voice_interim="")
        stt_tag = "Gemini 4 Live STT" if (active_backend[0] == "gemini" and stt_fallback_to_live[0]) else transcribe_model
        tui.add_timeline("VOICE", f"Mic {'MUTED' if mic_muted[0] else 'LIVE'} ({stt_tag})", outcome="INFO")
        if active_backend[0] == "gemini" and stt_fallback_to_live[0]:
            transcriber.set_mic_muted(True)
            gemini_engine.set_mic_muted(mic_muted[0])
        else:
            gemini_engine.set_mic_muted(True)
            if not mic_muted[0]:
                vocab_refresher.trigger_now()
            transcriber.set_backend_active(True)
            transcriber.set_mic_muted(mic_muted[0])

    def route_change_model(backend: str) -> None:
        if backend not in ("hybrid", "gemini", "qwen") or backend == active_backend[0]:
            return
        active_backend[0] = backend
        logger.log("MODEL_SWITCH", backend)
        if backend == "hybrid":
            gemini_engine.set_mic_muted(True)
            gemini_engine.pause()
            qwen_engine.deactivate()
            executor.enabled = True
            hybrid_engine.activate()
            tts_buf.clear()
            tts_speaker.set_enabled(tts_enabled[0])
            transcriber.set_backend_active(True)
            transcriber.set_mic_muted(mic_muted[0])
            tui.update_state(
                backend="qwen",
                model=hybrid_engine.active_label,
                effort=hybrid_engine.effort_level,
                mode="hybrid",
            )
            tui.add_timeline("CFG", f"Backend -> {hybrid_engine.active_label}", outcome="INFO")
        elif backend == "qwen":
            gemini_engine.set_mic_muted(True)
            gemini_engine.pause()
            hybrid_engine.deactivate()
            executor.enabled = True
            qwen_engine.activate()
            tts_buf.clear()
            tts_speaker.set_enabled(tts_enabled[0])
            transcriber.set_backend_active(True)
            transcriber.set_mic_muted(mic_muted[0])
            tui.update_state(
                backend="qwen",
                model=qwen_engine.active_nim_model,
                effort=qwen_engine.effort_level,
                mode=qwen_engine._mode,
            )
            tui.add_timeline("CFG", f"Backend -> {qwen_engine.active_nim_model}", outcome="INFO")
        else:
            qwen_engine.deactivate()
            hybrid_engine.deactivate()
            tts_buf.clear()
            tts_speaker.set_enabled(tts_enabled[0] and force_local_tts)
            gemini_engine.set_speaker_muted(True if force_local_tts else (not tts_enabled[0]))
            if stt_fallback_to_live[0]:
                transcriber.set_backend_active(False)
                transcriber.set_mic_muted(True)
                gemini_engine.set_mic_muted(mic_muted[0])
            else:
                gemini_engine.set_mic_muted(True)
                transcriber.set_backend_active(True)
                transcriber.set_mic_muted(mic_muted[0])
            gemini_engine.start()
            eff = normalize_thinking_level(cfg.thinking_level)
            tui.update_state(backend="gemini", model=model, effort=eff)
            tui.add_timeline("CFG", f"Backend -> Gemini Live ({model}, effort={eff})", outcome="INFO")

    def route_cycle_nim_model() -> str:
        # Cycle: Hybrid (Orca DS4.1 -> Orca GLM5.3 -> TokenHarbor DS4.1 -> Gemini) -> Direct CU -> Gemini 4 Live -> Hybrid
        direct_cycle: list[str] = []
        if orca_key:
            direct_cycle.extend(ORCA_MODEL_PRESETS)
        if openrouter_key:
            direct_cycle.extend(OPENROUTER_MODEL_PRESETS)
        if nv_key:
            direct_cycle.extend([
                "qwen/qwen4-35b-a3b",
                "thinkingmachines/inkling-2-mini",
                "minimaxai/minimax-m3.1-flash",
            ])
        if groq_key:
            direct_cycle.append("openai/gpt-oss-120b")

        if active_backend[0] == "gemini":
            if orca_key:
                hybrid_engine.set_provider("orca", ORCA_PLANNER_MODELS[0])
            elif tokenharbor_key:
                hybrid_engine.set_provider("tokenharbor", TOKENHARBOR_PLANNER_MODELS[0])
            else:
                hybrid_engine.set_provider("gemini")
            route_change_model("hybrid")
            return hybrid_engine.active_label

        if active_backend[0] == "hybrid":
            if hybrid_engine.active_provider == "orca":
                cur_om = hybrid_engine._cfg.orca_llm_model
                if cur_om == ORCA_PLANNER_MODELS[0] and len(ORCA_PLANNER_MODELS) > 1:
                    return hybrid_engine.set_provider("orca", ORCA_PLANNER_MODELS[1])
                if tokenharbor_key:
                    return hybrid_engine.set_provider("tokenharbor", TOKENHARBOR_PLANNER_MODELS[0])
                return hybrid_engine.set_provider("gemini")
            if hybrid_engine.active_provider in ("tokenharbor", "openrouter", "groq"):
                return hybrid_engine.set_provider("gemini")
            if direct_cycle:
                new_m = qwen_engine.set_nim_model(direct_cycle[0])
                if grounder is not None:
                    grounder.set_model(new_m)
                route_change_model("qwen")
                return new_m
            route_change_model("gemini")
            return model

        cur = qwen_engine.active_nim_model.lower()
        for idx, cand in enumerate(direct_cycle):
            if cand.lower() == cur:
                if idx + 1 < len(direct_cycle):
                    new_m = qwen_engine.set_nim_model(direct_cycle[idx + 1])
                    if grounder is not None:
                        grounder.set_model(new_m)
                    return new_m
                route_change_model("gemini")
                return model

        route_change_model("gemini")
        return model

    def route_set_effort(level: str) -> str:
        norm = normalize_thinking_level(level)
        if active_backend[0] == "gemini":
            gemini_engine.set_thinking_level(norm)
        elif active_backend[0] == "hybrid":
            hybrid_engine.set_effort(norm)
        else:
            qwen_engine.set_effort(norm)
        tui.update_state(effort=norm)
        return norm

    def route_cycle_effort() -> str:
        if active_backend[0] == "gemini":
            cur = normalize_thinking_level(cfg.thinking_level)
        elif active_backend[0] == "hybrid":
            cur = hybrid_engine.effort_level
        else:
            cur = qwen_engine.effort_level
        idx = THINKING_LEVELS.index(cur) if cur in THINKING_LEVELS else 0
        nxt = THINKING_LEVELS[(idx + 1) % len(THINKING_LEVELS)]
        return route_set_effort(nxt)

    def route_toggle_verifier() -> bool:
        enabled = verifier.toggle()
        logger.log("VERIFIER_TOGGLE", f"{'ON' if enabled else 'OFF'}:{verifier.active_model}")
        tui.update_state(
            verifier_enabled=enabled,
            last_verify=f"{verifier.active_model} (ON)" if enabled else "OFF (skipped)",
        )
        tui.add_timeline(
            "CFG",
            f"Decision verifier -> {'ON (' + verifier.active_model + ')' if enabled else 'OFF (skipped)'}",
            outcome="INFO",
        )
        return enabled

    def route_cycle_decision() -> str:
        new_dm = verifier.cycle_model()
        logger.log("DECISION_MODEL", new_dm)
        tui.update_state(last_verify=f"{new_dm} ({'ON' if verifier.enabled else 'OFF'})")
        tui.add_timeline("CFG", f"Decision model -> {new_dm} (Alt+Z)", outcome="INFO")
        return new_dm

    def route_set_tts(enabled: bool) -> bool:
        tts_enabled[0] = bool(enabled)
        tts_buf.clear()
        gemini_engine.set_speaker_muted(True if force_local_tts else (not tts_enabled[0]))
        tts_speaker.set_enabled(tts_enabled[0] and (force_local_tts or active_backend[0] != "gemini"))
        active_voice_lbl = tts_speaker.fallback_voice if force_local_tts else tts_voice
        logger.log("TTS_TOGGLE", f"{'ON' if tts_enabled[0] else 'OFF'}:{active_voice_lbl}")
        tui.update_state(tts_enabled=tts_enabled[0], tts_voice=active_voice_lbl)
        tui.add_timeline(
            "CFG",
            f"TTS -> {'ON (' + active_voice_lbl + ')' if tts_enabled[0] else 'OFF'} (Alt+T / s)",
            outcome="INFO",
        )
        return tts_enabled[0]

    def route_toggle_tts() -> bool:
        return route_set_tts(not tts_enabled[0])

    def route_send_text(text: str) -> None:
        raw = text.strip()
        low = raw.lower()
        if low in ("/mic", "/voice", "/mic on", "/mic off"):
            if ui_ref:
                if low == "/mic on" and not ui_ref[0].mic_muted:
                    _show_notice("Mic is already ON")
                elif low == "/mic off" and ui_ref[0].mic_muted:
                    _show_notice("Mic is already OFF")
                else:
                    ui_ref[0].toggle_mic()
            return
        if not raw:
            return
        gemini_engine.send_text(raw)

    def route_user_typing(typing: bool) -> None:
        gemini_engine.set_user_typing(typing)
        qwen_engine.set_user_typing(typing)
        hybrid_engine.set_user_typing(typing)

    _quit_done = [False]
    def route_quit() -> None:
        if _quit_done[0]:
            return
        _quit_done[0] = True
        vocab_refresher.stop()
        transcriber.stop()
        tts_speaker.stop()
        hybrid_engine.stop()
        qwen_engine.stop()
        gemini_engine.stop()

    def register_overlay_hwnd(hwnd: int) -> None:
        if hwnd:
            executor.set_overlay_hwnd(int(hwnd))
            scanner.set_exclude_hwnd(int(hwnd))
            vocab_refresher.set_exclude_hwnd(int(hwnd))
            toolbox.set_exclude_hwnd(int(hwnd))
            gemini_engine.set_overlay_hwnd(int(hwnd))
            qwen_engine.set_overlay_hwnd(int(hwnd))
            hybrid_engine.set_overlay_hwnd(int(hwnd))

    def route_toggle_actions(enabled: bool) -> None:
        executor.enabled = bool(enabled)
        gemini_engine.set_actions_enabled(bool(enabled))
        tui.update_state(pointer_locked=False)
        tui.add_timeline(
            "SYS",
            f"Actions {'RESUMED' if enabled else 'PAUSED'} (Alt+R)",
            outcome="OK" if enabled else "ABORT",
        )

    def route_stop_work() -> None:
        # The overlay already paused the executor, loops and watcher through
        # route_toggle_actions(False). Also interrupt any in-flight model turn:
        # Live's reconnect path clears audio, cancels pending tools and retires
        # the WebSocket without destroying the shared capture or input devices.
        tts_buf.clear()
        tts_speaker.cancel()
        tui.finish_reply()
        if active_backend[0] != "gemini":
            # Deactivation advances the request epoch and drains pending work.
            engine = hybrid_engine if active_backend[0] == "hybrid" else qwen_engine
            engine.deactivate()
            engine.activate()
            return

        def interrupt_turn() -> None:
            # Do not offer the cancelled goal for automatic resumption.
            gemini_engine._reset_task_tracking("")
            gemini_engine._turn_t0 = None
            gemini_engine._speech_allowed = False
            gemini_engine._request_reconnect()

        loop = gemini_engine._loop
        if loop and loop.is_running():
            loop.call_soon_threadsafe(interrupt_turn)

    ui = OverlayWindow(
        on_send_text=route_send_text,
        on_toggle_mic=route_toggle_mic,
        on_toggle_screen=gemini_engine.set_screen_paused,
        on_toggle_actions=route_toggle_actions,
        on_stop_work=route_stop_work,
        on_quit=route_quit,
        on_user_typing=route_user_typing,
        on_typing_pause=gemini_engine.on_typing_pause,
        on_change_effort=None,
        on_change_model=None,
        on_toggle_thinking=None,
        on_change_qwen_mode=None,
        on_cycle_nim_model=None,
        on_cycle_effort=None,
        on_toggle_verifier=None,
        on_cycle_decision=None,
        on_toggle_tts=route_toggle_tts,
        on_ready_hwnd=register_overlay_hwnd,
        initial_subtitles=subtitles,
        initial_effort="MINIMAL",
        initial_model="gemini",
        initial_thinking=False,
        initial_qwen_mode=qwen_mode,
        initial_tts=tts_enabled[0],
        fps=fps,
    )
    ui_ref.append(ui)

    vocab_refresher.start()
    tui.start()
    live_web: LiveWebServer | None = None
    if cli_args.expose:
        live_web = LiveWebServer(snapshot_fn=tui.snapshot, host="0.0.0.0", port=cli_args.port)
        local_url, lan_url = live_web.start()
        tui.attach_listener(live_web.notify)
        print(f"\n[Live Dashboard] Local: {local_url}  |  LAN: {lan_url}\n", flush=True)
        tui.add_timeline("SYS", f"Live dashboard exposed: {lan_url} (local: {local_url})", outcome="OK")
    tui.add_timeline(
        "SYS",
        f"Started | backend={initial_backend} | model={init_llm_lbl} | stt={transcribe_model} (fallback={model}) "
        f"| effort={thinking_level if initial_backend == 'gemini' else qwen_effort}",
        outcome="OK",
    )

    if initial_backend == "hybrid":
        hybrid_engine.activate()
        tts_speaker.set_enabled(tts_enabled[0])
        transcriber.set_backend_active(True)
    elif initial_backend == "qwen":
        qwen_engine.activate()
        tts_speaker.set_enabled(tts_enabled[0])
        transcriber.set_backend_active(True)
    else:
        gemini_engine.set_mic_muted(True)
        gemini_engine.start()
        transcriber.set_backend_active(True)
        transcriber.set_mic_muted(True)
    try:
        ui.run()
    finally:
        route_quit()
        try:
            executor.shutdown()
        except Exception:
            pass
        if live_web is not None:
            live_web.stop()
        tui.stop()
        if grounder is not None:
            grounder.close()
        verifier.close()
        logger.close()
        print(f"\nSession report written to: {logger.report_path}")
        sys.stdout.flush()
        os._exit(0)


if __name__ == "__main__":
    main()
