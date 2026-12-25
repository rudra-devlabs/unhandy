"""Local-only microbenchmarks. Synthetic pixels, no capture, network, or real input."""
from base64 import b64encode
from io import BytesIO
from pathlib import Path
from statistics import median
import sys
from time import perf_counter
from unittest.mock import patch

import httpx
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import actions
from live_grounder import _encode_jpeg_b64, _load_pil


def measure(label, fn, repeats=10):
    times = []
    for _ in range(repeats):
        start = perf_counter()
        fn()
        times.append((perf_counter() - start) * 1000)
    print(f'{label}: n={repeats}, median={median(times):.1f} ms, min={min(times):.1f}, max={max(times):.1f}')


def decision_encode(img):
    frame = img.copy()
    frame.thumbnail((512, 288), Image.Resampling.BILINEAR)
    buf = BytesIO()
    frame.save(buf, format='JPEG', quality=62)
    return b64encode(buf.getvalue()).decode('ascii')


def make_client():
    with httpx.Client(http2=True, trust_env=False):
        pass


if __name__ == '__main__':
    frame = Image.effect_noise((1920, 1080), 50).convert('RGB')
    measure('Decision image prep (replica)', lambda: decision_encode(frame))
    measure('Live image prep', lambda: _encode_jpeg_b64(_load_pil(frame)))
    measure('Create and close HTTP/2 client', make_client)
    with patch('actions._send_inputs', lambda _: None), patch('actions._user32'), patch('agent_input.independent_mode', return_value=False):
        executor = actions.DesktopActionExecutor()
        measure('Type 1000 ASCII chars (native send stubbed)', lambda: executor._type_unicode('x'*1000), 3)
