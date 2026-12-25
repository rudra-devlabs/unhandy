# Unhandy cursor and sound kit

Open `preview.html` directly in a browser. Choose any action to audition it, switch backgrounds, or check Actual size for the 32 px version. Hover over the stage to see the native-scale cursor. The preview works offline.

## Windows agent

`main.py` passes action labels to `overlay_ui.py`. The existing transparent WebView2 reticle shows a short cue at the target. A move or scroll identifies the destination; a click follows button release. The overlay embeds small arrow and I-beam PNGs plus `motion.js`. It skips the 512 px artwork, preview, animation files and film renderer.

The prompt uses the Windows text cursor. The agent shows its own I-beam while typing, a three-dot orbit while thinking, and a moving scan line during verification. Its click-through WebView follows the agent's coordinates. Starting or quitting Unhandy leaves the Windows cursor scheme unchanged.

Optional settings in the project's `.env`, read at startup:

```ini
UNHANDY_INPUT_MODE=independent
UNHANDY_CURSOR=chrome
UNHANDY_CURSOR_SOUND=on
```

The legacy `chrome` name selects the matte pointer. Use `UNHANDY_CURSOR=ring` for the original blue reticle. Sound is off by default. Playback uses `winsound` on Windows, skips overlapping cues and has a 55 ms minimum interval.

| Action | Asset name |
|---|---|
| Move, click, hold, scroll | `move`, `click`, `hold`, `scroll` |
| Double or triple click | `double` |
| Start and finish a drag | `grab`, `drop` |
| Agent input, model thinking and verification | `type`, `thinking`, `verifying` |
| Additional effects available in the kit | `scan`, `success`, `error`, `spin` |

## Other surfaces

```html
<div id="target" style="position:relative;width:100px;height:100px"></div>
<script src="unhandy_assets/motion.js"></script>
<script>
const cue = UnhandyCursor(document.querySelector('#target'),
  'unhandy_assets/art/chrome-64.png', 'unhandy_assets/art/spin.webp', 'unhandy_assets/art/text-64.png');
cue.play('click'); // hotspot at the center of the 100 px square
// cue.play('thinking', true) or cue.play('verifying', true) until the next cue or clear().
// cue.clear() interrupts playback; cue.destroy() removes the layer.
</script>
```

For the arrow use `cursor: url('unhandy_assets/art/chrome-32.png') 16 2, auto;`. For editable text use `cursor: url('unhandy_assets/art/text-32.png') 16 16, text; caret-color: #fafafa;`.

For Windows use `native/chrome.cur` or `native/text.cur` (32/40/48/64 px, embedded hotspots). `native/shine.ani`, `native/thinking.ani` and `native/verifying.ani` are 32 px animated pointers with a fixed tip. All `sounds/*.wav` files are short 24 kHz mono PCM clips. For example, `from unhandy_assets import play_sound; play_sound('success')`.

Run `python unhandy_assets/build_pointers.py` from the project root to regenerate the matte PNG, WebP, CUR and ANI assets with Pillow. The legacy filenames keep existing shortcuts and Windows cursor paths working.
