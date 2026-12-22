"""Aggregate local Unhandy traces. No prompt, response text, image or tool arguments printed."""
from collections import Counter, defaultdict
import json
from math import ceil
from pathlib import Path
from statistics import median
import sys


def rows(path):
    with path.open(encoding='utf-8') as f:
        for i, line in enumerate(f, 1):
            if line.strip():
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    raise ValueError(f'Malformed event: {path.name}:{i}') from None


def stats(values):
    ordered = sorted(values)
    if not ordered:
        return 'no timings'
    p95 = ordered[ceil(.95 * len(ordered)) - 1]
    return f'n={len(ordered):3}  median={median(ordered):7.1f}ms  p95={p95:7.1f}ms  sum={sum(ordered)/1000:7.2f}s'


def analyze(paths):
    timings = defaultdict(list)
    counts = Counter()
    outcomes = Counter()
    plans = Counter()
    for path in paths:
        if not path.stat().st_size:
            continue
        counts['nonempty files'] += 1
        active = False
        request_no = 0
        for ev in rows(path):
            cat = ev['category']
            if cat == 'USER_REQUEST':
                counts['all requests'] += 1
                request_no += 1
                active = ev.get('backend') == 'hybrid'
                start = ev['rel_s']
                triage = None
                triage_ms = None
                budget = Counter()
                located = False
                first_tool = None
                tools = 0
                errors = 0
                continue
            if cat == 'MODEL_CALL' and (ev.get('response') or {}) and isinstance(ev['response'], dict) and ev['response'].get('cancelled'):
                counts['cancelled model calls (excluded)'] += 1
                continue
            if not active:
                continue
            if cat == 'PLAN_EVENT' and ev.get('stage') == 'TRIAGE':
                triage = ev.get('triage') or {}
            elif cat == 'REQUEST_END':
                active = False
                route, status = ev.get('route'), ev.get('status')
                if route in ('multistep_task', 'multistep_fallback'):
                    route = 'multistep'
                outcomes[route, status] += 1
                if errors and status == 'done':
                    counts['done after at least one error (could be recovered)'] += 1
                if route == 'one_click' and triage is not None:
                    counts['one-click with decision triage'] += 1
                    if first_tool in ('click', 'window_control', 'scroll'):
                        name = 'visual click' if located and first_tool == 'click' else first_tool
                        if ev.get('total_ms') is not None:
                            timings['one-click all outcomes: '+name].append(ev['total_ms'])
                        if triage_ms is not None:
                            timings['one-click triage: '+name].append(triage_ms)
                    if str(triage.get('target_uia', '')).startswith('el_') and triage.get('one_click_action', '').endswith('_click'):
                        counts['UIA one-click'] += 1
                        if triage.get('target_uia_prob', 1) < .60:
                            counts['UIA one-click target p < .60 (missing p excluded)'] += 1
                if ev.get('total_ms') is not None:
                    timings[f'request: {route} {status}'].append(ev['total_ms'])
                if len(paths) == 1:
                    print(f'Request {request_no}: {route} {status}, {tools} tools, {errors} errors, {ev.get("total_ms")}ms')
                    print('  Recorded ms (can overlap):', {k: round(v, 1) for k, v in budget.items()})
            elif cat == 'TOOL_CALL':
                tools += 1
                if tools == 1:
                    first_tool = ev['tool']
                    timings['first tool dispatch estimate'].append((ev['rel_s'] - start)*1000 - ev['exec_ms'])
                errors += ev['status'] == 'error'
                counts['tool errors'] += ev['status'] == 'error'
                counts['tools'] += 1
                budget['tools'] += ev['exec_ms']
                timings['all tools incl. nested locates'].append(ev['exec_ms'])
                if ev['tool'] in ('wait', 'click', 'run_command', 'decider_click', 'hotkey', 'scroll'):
                    timings['tool: ' + ev['tool']].append(ev['exec_ms'])
                if ev['status'] == 'ok' and ev['result'].get('stderr'):
                    counts['ok with stderr'] += 1
            elif cat == 'MODEL_CALL':
                role = ev['role']
                budget[role] += ev['total_ms']
                if ev.get('error') or ev.get('http_status') != 200:
                    counts[f'{role} transport/API errors'] += 1
                    continue
                req, resp = ev.get('request') or {}, ev.get('response') or {}
                key = role
                if role == 'decision':
                    q = req.get('questions', {})
                    key += ': ' + ('triage' if 'task_kind' in q else 'screenshot only' if set(q) == {'needs_screenshot'} else 'other')
                    if 'task_kind' in q:
                        triage_ms = ev['total_ms']
                    if set(q) == {'needs_screenshot'}:
                        need = resp.get('answers', {}).get('needs_screenshot', {}).get('noul', 1) >= .50
                        counts['screenshot only: '+('send' if need else 'skip')] += 1
                elif role == 'live_locate':
                    located = True
                elif role == 'gemini_plan_stream':
                    if resp.get('completes_task') is None:
                        counts[f"{ev['model']} missing completion flag"] += 1
                elif role == 'openai_plan_stream':
                    key = f"{ev['provider']} {ev['model']} cap={req.get('max_tokens')}"
                    raw = (resp.get('raw_tool_calls') or {}).get('0', '')
                    try:
                        json.loads(raw)
                        plans[key, 'JSON parsed'] += 1
                    except (ValueError, TypeError):
                        plans[key, 'invalid/missing JSON'] += 1
                        timings['invalid/missing plan JSON'].append(ev['total_ms'])
                elif role == 'openai_llm' and not resp.get('text'):
                    counts['empty OpenAI-compatible reply'] += 1
                elif role == 'live_observe' and 'call_ms' in resp:
                    timings['observer after tool received'].append(ev['total_ms'] - resp['call_ms'])
                timings[key].append(ev['total_ms'])
    print('Counts:', dict(counts))
    print('Hybrid outcomes:', sum(outcomes.values()), dict(outcomes))
    print('Plan syntax:', dict(plans))
    for k, v in sorted(timings.items()):
        print(f'{k:48} {stats(v)}')


if __name__ == '__main__':
    root = Path(__file__).resolve().parents[1] / 'logs'
    wanted = set(sys.argv[1:])
    selected = sorted(p for p in root.glob('session_*/events.jsonl') if not wanted or p.parent.name in wanted)
    if not selected or wanted - {p.parent.name for p in selected}:
        raise SystemExit('Expected optional session_YYYYMMDD_HHMMSS directory names from logs/')
    analyze(selected)
