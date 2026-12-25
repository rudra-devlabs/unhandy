"""Offline Gemini Live timings. Pass session.log paths; never print user or tool payloads."""
from collections import Counter, defaultdict
import json
from pathlib import Path
import re
import sys

from trace_stats import stats


def analyze(paths):
    counts = Counter()
    times = defaultdict(list)
    for path in paths:
        start = last_result = previous_frame = None
        for line in path.read_text(encoding='utf-8', errors='replace').splitlines():
            match = re.match(r'^\[.*?\] \(\+\s*([\d.]+)s\) (\w+): (.*)', line)
            if not match:
                continue
            ts, event, payload = match.groups()
            now = float(ts) * 1000
            if event == 'USER_TEXT':
                counts['text entries'] += 1
                start = now
                last_result = previous_frame = None
            elif event in ('TURN_COMPLETE', 'INTERRUPTED', 'USER_TRANSCRIPT'):
                start = last_result = previous_frame = None
            elif event == 'TOOL_CALL':
                counts['calls'] += 1
                if start is not None:
                    times['logged text to first tool call'].append(now - start)
                    start = None
                if previous_frame is not None:
                    times['req_frame capture log to next call'].append(now - previous_frame)
                last_result = previous_frame = None
            elif event == 'TOOL_RESULT':
                result = re.match(r'(\w+) \(([\d.]+)ms\): ', payload)
                if not result:
                    continue
                name, ms = result.groups()
                times['execution: ' + name].append(float(ms))
                counts['results'] += 1
                try:
                    data = json.loads(payload[result.end():])
                except json.JSONDecodeError:
                    data = {}
                status = data.get('status')
                counts[status if status in ('ok', 'error', 'blocked', 'aborted') else 'other/unknown'] += 1
                if name == 'req_frame' and isinstance(data.get('wait_ms'), (int, float)):
                    counts['frame wait budget (ms)'] += data['wait_ms']
                if name == 'run_steps':
                    counts['nested waits'] += sum(s.get('action') == 'wait' for s in data.get('step_results', []))
                last_result = now if name == 'req_frame' else None
            elif event == 'FRAME' and 'reason=req_frame ' in payload and last_result is not None:
                times['req_frame result to capture log'].append(now - last_result)
                previous_frame = now
                last_result = None
    print(dict(counts))
    for key, values in sorted(times.items()):
        print(f'{key:36} {stats(values)}')


if __name__ == '__main__':
    if not sys.argv[1:]:
        sys.exit('Usage: python audit/live_stats.py logs/session_YYYYMMDD_HHMMSS/session.log ...')
    analyze(map(Path, sys.argv[1:]))
