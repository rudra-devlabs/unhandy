"""Unhandy WebView2 and Windows effects. No render dependencies."""
from base64 import b64encode
from functools import lru_cache
from pathlib import Path
import time

ROOT = Path(__file__).parent
EVENTS = {'drag start': 'grab', 'drag end': 'drop', 'move': 'move', 'type':'type',
          'scroll': 'scroll', 'click': 'click', '2x click': 'double', '3x click': 'double'}
SOUNDS = frozenset((*EVENTS.values(), 'hold', 'success', 'error', 'scan', 'spin', 'thinking', 'verifying'))

def event_name(label):
    return 'hold' if label.startswith('hold ') else EVENTS.get(label, 'click')

def image_url(name):
    return 'data:image/png;base64,' + b64encode((ROOT/'art'/name).read_bytes()).decode('ascii')

def with_typewriter(html):
    script = (ROOT / 'typewriter.js').read_text(encoding='utf-8')
    return html.replace('<script>', '<script>\n' + script + '\n', 1)

def style_prompt(html):
    style = ('<style>#chatInput{cursor:url(' + image_url('text-32.png') +
             ') 16 16,text;caret-color:#fafafa}</style>')
    return html.replace('</head>',style+'</head>',1)

@lru_cache(maxsize=1)
def overlay_html():
    js = (ROOT / 'motion.js').read_text(encoding='utf-8')
    return ("<!doctype html><meta charset=utf-8><style>body{margin:0;position:absolute;"
            "inset:0;overflow:hidden;pointer-events:none}</style><body><script>" + js +
            "\nconst fx=UnhandyCursor(document.body,'" + image_url('chrome-64.png') +
            "','','" + image_url('text-64.png') + "');window.__ringPing=name=>fx.play(name);"
            "window.__cursorState=name=>name?fx.play(name,true):fx.clear();</script>")

_last_play = 0.0

def play_sound(name):
    """Play a short cue without blocking or replacing an in-progress cue."""
    global _last_play
    now = time.monotonic()
    if name not in SOUNDS or now - _last_play < .055:
        return False
    try:
        import winsound
        winsound.PlaySound(str(ROOT / 'sounds' / (name+'.wav')), winsound.SND_FILENAME |
                           winsound.SND_ASYNC | winsound.SND_NODEFAULT | winsound.SND_NOSTOP)
    except (ImportError, RuntimeError, OSError):
        return False
    _last_play = now
    return True
