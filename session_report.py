import json
from pathlib import Path
from typing import Any


def _pretty_json(obj: Any) -> str:
    try:
        return json.dumps(obj, indent=2, ensure_ascii=False)
    except Exception:
        return str(obj)


def _find_saved_images(obj: Any, out: list[str]) -> None:
    if isinstance(obj, str):
        if obj.startswith("<saved: ") and ">" in obj:
            inner = obj[len("<saved: "):].split(" ", 1)[0].rstrip(">").strip()
            if inner and inner not in out:
                out.append(inner)
    elif isinstance(obj, dict):
        for v in obj.values():
            _find_saved_images(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _find_saved_images(v, out)


def render_session_report(session_dir: Path, out_path: Path | None = None) -> Path:
    """Render events.jsonl in `session_dir` into a clean, browsable Markdown flight report."""
    sdir = Path(session_dir)
    events_path = sdir / "events.jsonl"
    report_path = out_path or (sdir / "report.md")

    events: list[dict[str, Any]] = []
    if events_path.exists():
        for raw in events_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except Exception:
                continue

    # Group events by request_id (or "Session / Background" when none)
    groups: list[tuple[dict[str, Any] | None, list[dict[str, Any]]]] = []
    cur_header: dict[str, Any] | None = None
    cur_items: list[dict[str, Any]] = []

    for ev in events:
        cat = ev.get("category", "")
        if cat == "USER_REQUEST":
            if cur_header is not None or cur_items:
                groups.append((cur_header, cur_items))
            cur_header = ev
            cur_items = []
        else:
            cur_items.append(ev)
    if cur_header is not None or cur_items:
        groups.append((cur_header, cur_items))

    # Aggregate stats
    req_count = sum(1 for h, _ in groups if h is not None)
    model_calls = [e for e in events if e.get("category") == "MODEL_CALL"]
    model_fails = [e for e in model_calls if e.get("error") or (isinstance(e.get("http_status"), int) and e["http_status"] >= 400)]
    tool_calls = [e for e in events if e.get("category") == "TOOL_CALL"]
    tool_ok = [e for e in tool_calls if str(e.get("status", "")).lower() == "ok"]
    tool_fail = [e for e in tool_calls if str(e.get("status", "")).lower() != "ok"]
    plan_events = [e for e in events if e.get("category") == "PLAN_EVENT"]
    replans = [e for e in plan_events if "replan" in str(e.get("stage", "")).lower()]
    sent_shots: list[str] = []
    for e in model_calls:
        _find_saved_images(e.get("request"), sent_shots)

    md: list[str] = [
        f"# Free-Drive Session Report — `{sdir.name}`",
        "",
        "## Summary",
        "",
        "| Metric | Value |",
        "| :--- | :--- |",
        f"| User requests | **{req_count}** |",
        f"| Model calls (incl. fallbacks/retries) | **{len(model_calls)}** ({len(model_fails)} failed / 4xx / 5xx) |",
        f"| Tool calls | **{len(tool_calls)}** ({len(tool_ok)} OK, {len(tool_fail)} failed/aborted) |",
        f"| Plan events / Replans | **{len(plan_events)}** ({len(replans)} replans) |",
        f"| Unique screenshots sent to models | **{len(sent_shots)}** |",
        f"| Raw trace | `events.jsonl` · `session.log` · `sent_frames/` |",
        "",
    ]

    if not events:
        md.append("_No trace events recorded yet._")
        report_path.write_text("\n".join(md) + "\n", encoding="utf-8")
        return report_path

    # Table of contents
    md.append("## Requests Index")
    md.append("")
    req_idx = 0
    for hdr, items in groups:
        if hdr is None:
            continue
        req_idx += 1
        prompt = str(hdr.get("prompt", "")).replace("\n", " ").strip()
        end_ev = next((x for x in reversed(items) if x.get("category") == "REQUEST_END"), None)
        status = end_ev.get("status", "in_progress") if end_ev else "in_progress"
        route = end_ev.get("route", "—") if end_ev else "—"
        tot_ms = end_ev.get("total_ms") if end_ev else None
        ms_s = f"{tot_ms:.0f} ms" if isinstance(tot_ms, (int, float)) else "—"
        md.append(f"- [Request #{req_idx}](#request-{req_idx}): `{prompt[:90]}` — **{status}** · `{route}` · `{ms_s}`")
    md.append("")

    # Detailed per-request trace
    req_num = 0
    for hdr, items in groups:
        if hdr is None:
            md.append("## Startup / Background Events")
            md.append("")
        else:
            req_num += 1
            prompt = str(hdr.get("prompt", "")).strip()
            ts = hdr.get("ts", "")
            rel = hdr.get("rel_s", 0.0)
            backend = hdr.get("backend", "—")
            model = hdr.get("model", "—")
            end_ev = next((x for x in reversed(items) if x.get("category") == "REQUEST_END"), None)
            status = end_ev.get("status", "in_progress") if end_ev else "in_progress"
            route = end_ev.get("route", "—") if end_ev else "—"
            tot_ms = end_ev.get("total_ms") if end_ev else None
            ms_s = f"{tot_ms:.1f} ms" if isinstance(tot_ms, (int, float)) else "—"

            md.extend([
                "---",
                "",
                f"<a id=\"request-{req_num}\"></a>",
                f"## Request #{req_num} — {prompt[:120]}",
                "",
                f"- **Time:** `{ts}` (`+{rel:.3f}s`)",
                f"- **Backend / Model:** `{backend}` / `{model}`",
                f"- **Route:** `{route}` | **Status:** **{status}** | **Total:** `{ms_s}`",
            ])
            if end_ev and end_ev.get("goal"):
                md.append(f"- **Goal:** {end_ev['goal']}")
            if end_ev and end_ev.get("reply"):
                md.append(f"- **Reply:** {end_ev['reply']}")
            md.append("")

        for ev in items:
            cat = ev.get("category", "")
            ts = ev.get("ts", "")
            rel = ev.get("rel_s", 0.0)

            if cat == "REQUEST_END":
                badge = "DONE" if str(ev.get("status", "")).lower() in ("done", "ok", "replied") else str(ev.get("status", "END")).upper()
                md.append(f"### End — `{badge}` (`+{rel:.3f}s`)")
                md.append("")
                if ev.get("error"):
                    md.append(f"> **Error:** `{ev['error']}`")
                    md.append("")
                summary_meta = {k: v for k, v in ev.items() if k not in ("category", "ts", "rel_s")}
                md.extend([
                    "<details><summary>Request summary JSON</summary>",
                    "",
                    "```json",
                    _pretty_json(summary_meta),
                    "```",
                    "</details>",
                    "",
                ])
                continue

            if cat == "MODEL_CALL":
                role = ev.get("role", "llm")
                provider = ev.get("provider", "—")
                model = ev.get("model", "—")
                http_s = ev.get("http_status", "—")
                ttft = ev.get("ttft_ms")
                tot = ev.get("total_ms")
                err = ev.get("error", "")
                ok_flag = not err and (not isinstance(http_s, int) or http_s < 400)
                tag = "OK" if ok_flag else "FAIL"
                ttft_s = f"{ttft:.1f} ms" if isinstance(ttft, (int, float)) else "—"
                tot_s = f"{tot:.1f} ms" if isinstance(tot, (int, float)) else "—"
                md.append(f"### [{tag}] Model Call (`{role}`) — `{provider}` / `{model}` (`+{rel:.3f}s`)")
                md.append("")
                md.append(f"- **Endpoint:** `{ev.get('endpoint', '—')}` | **HTTP:** `{http_s}` | **TTFT:** `{ttft_s}` | **Total:** `{tot_s}`")
                if ev.get("usage"):
                    md.append(f"- **Usage:** `{json.dumps(ev['usage'], ensure_ascii=False)}`")
                if err:
                    md.append(f"- **Error:** `{err}`")
                shots: list[str] = []
                _find_saved_images(ev.get("request"), shots)
                if shots:
                    md.append("")
                    for s in shots:
                        md.append(f"![{role} screenshot]({s})")
                md.extend([
                    "",
                    "<details><summary>Request payload sent</summary>",
                    "",
                    "```json",
                    _pretty_json(ev.get("request")),
                    "```",
                    "</details>",
                    "",
                    "<details><summary>Response received</summary>",
                    "",
                    "```json",
                    _pretty_json(ev.get("response")),
                    "```",
                    "</details>",
                    "",
                ])
                continue

            if cat == "PLAN_EVENT":
                stage = ev.get("stage", "PLAN")
                detail = ev.get("detail", "")
                md.append(f"### Plan Event — `{stage}` (`+{rel:.3f}s`)")
                md.append("")
                if detail:
                    md.append(f"{detail}")
                    md.append("")
                extra = {k: v for k, v in ev.items() if k not in ("category", "ts", "rel_s", "stage", "detail")}
                if extra:
                    md.extend([
                        "<details><summary>Plan details JSON</summary>",
                        "",
                        "```json",
                        _pretty_json(extra),
                        "```",
                        "</details>",
                        "",
                    ])
                continue

            if cat == "TOOL_CALL":
                tool = ev.get("tool", "?")
                status = str(ev.get("status", "ok"))
                exec_ms = ev.get("exec_ms")
                ms_s = f"{exec_ms:.1f} ms" if isinstance(exec_ms, (int, float)) else "—"
                tag = "OK" if status.lower() == "ok" else status.upper()
                md.append(f"### [{tag}] Tool Call — `{tool}` (`{ms_s}`, `+{rel:.3f}s`)")
                md.append("")
                if ev.get("expectation"):
                    md.append(f"- **Expectation:** {ev['expectation']}")
                md.extend([
                    "",
                    "<details><summary>Args &amp; Result</summary>",
                    "",
                    "```json",
                    _pretty_json({"args": ev.get("args"), "result": ev.get("result")}),
                    "```",
                    "</details>",
                    "",
                ])
                continue

            if cat in ("TTS", "STT", "ERROR", "STATE"):
                md.append(f"- **`{cat}`** (`{ts}`, `+{rel:.3f}s`): `{json.dumps({k: v for k, v in ev.items() if k not in ('category', 'ts', 'rel_s')}, ensure_ascii=False)}`")
                continue

        md.append("")

    report_path.write_text("\n".join(md) + "\n", encoding="utf-8")
    return report_path
