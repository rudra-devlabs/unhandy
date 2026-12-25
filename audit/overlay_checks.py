"""Offline UI checks. Run with Playwright + Chromium; no Gemini or desktop input."""
import ast
from pathlib import Path
import sys
from io import BytesIO

from PIL import Image
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from unhandy_assets import overlay_html, with_typewriter


def check():
    tree = ast.parse((ROOT/'overlay_ui.py').read_text(encoding='utf-8'))
    html = {n.targets[0].id: with_typewriter(ast.literal_eval(n.value)) for n in tree.body
            if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name)
            and n.targets[0].id in ('_BOX_HTML', '_CTRL_HTML')}
    bridge = '''<script>window.events=[];window.chrome ??= {};
        window.chrome.webview={postMessage:s=>events.push(JSON.parse(s))}</script>'''
    sheet = Image.new('RGB', (720, 300), '#e8eaed')
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=p.chromium.executable_path)
        for dpi, width in [(1, 640), (1.25, 640), (2, 390)]:
            page = browser.new_page(device_scale_factor=dpi, reduced_motion='reduce')
            page.set_default_timeout(2500)
            errors = []
            page.on('pageerror', lambda e: errors.append(str(e)))

            def snapshot(y):
                if dpi == 1:
                    image = Image.open(BytesIO(page.screenshot(omit_background=True))).convert('RGBA')
                    sheet.paste(image, ((720-image.width)//2, y), image)

            page.set_viewport_size({'width': min(620, width), 'height': 324})
            page.set_content(html['_BOX_HTML'].replace('<body>', '<body>'+bridge))
            page.evaluate("__boxUpdate({visible:true,status:'Reading…',text:'I found the file in Downloads.',complete:true})")
            snapshot(0)
            stop = page.locator('#stop').bounding_box()
            hit = page.evaluate('events.at(-1)')
            assert all(abs(stop[k]-hit[k]) < 1 for k in ('x', 'y', 'width', 'height'))
            page.locator('#stop').click()
            assert page.evaluate('events.at(-1).type') == 'stop'
            page.evaluate("__boxUpdate({visible:true,text:'Long message. '.repeat(120),complete:true})")
            assert page.evaluate('textScroll.scrollWidth <= textScroll.clientWidth && textScroll.scrollTop > 0')
            page.emulate_media(reduced_motion='no-preference')
            first = page.evaluate('''() => {
              __boxUpdate({visible:true,text:'Hello from the agent',reset:true});
              return typed.textContent;
            }''')
            assert first == 'H'
            page.evaluate("__boxUpdate({visible:true,text:'Hello from the agent 👩🏽‍💻',complete:true})")
            page.wait_for_function("typed.textContent === 'Hello from the agent 👩🏽‍💻' && !caret.classList.contains('active')")
            page.evaluate("__boxUpdate({visible:true,text:'Interrupt this sentence',reset:true})")
            page.evaluate("__boxUpdate({visible:true,text:'Paused',isNotice:true,reset:true,complete:true})")
            assert page.locator('#typed').text_content() == 'Paused'
            page.emulate_media(reduced_motion='reduce')
            page.set_viewport_size({'width':width, 'height':120})
            page.set_content(html['_CTRL_HTML'].replace('<body>', '<body>'+bridge))
            page.evaluate('__ctrlSync({state:{micMuted:true,ttsEnabled:true}})')
            box = page.locator('#promptBox')
            assert box.bounding_box()['width'] == 170
            snapshot(65)
            page.locator('#btnType').click()
            assert box.bounding_box()['width'] == width
            assert page.evaluate('document.activeElement.id') == 'chatInput'
            assert box.bounding_box()['height'] == 46
            page.keyboard.insert_text('One line')
            assert box.bounding_box()['height'] == 46
            page.keyboard.press('Shift+Enter')
            assert box.bounding_box()['height'] == 68
            page.keyboard.press('Backspace')
            assert box.bounding_box()['height'] == 46
            page.locator('#chatInput').fill('A longer prompt that wraps. ' * 12)
            assert box.bounding_box()['height'] == 116
            page.locator('#chatInput').fill('')
            page.keyboard.insert_text('Open the latest report')
            assert box.bounding_box()['height'] == 46
            page.keyboard.press('Escape')
            page.locator('#btnType').click()
            snapshot(147)
            assert page.locator('#chatInput').input_value() == 'Open the latest report'
            page.keyboard.press('Enter')
            assert page.evaluate('events.find(e=>e.type==="send_text").text') == 'Open the latest report'
            assert box.bounding_box()['width'] == 170
            page.locator('#btnTts').click()
            page.locator('#btnMic').click()
            assert page.evaluate('events.filter(e=>e.type==="action").map(e=>e.kind)') == ['toggle_tts','toggle_mic']
            page.emulate_media(reduced_motion='no-preference')
            assert page.evaluate('''() => {
              __ctrlSync({voiceInterim:'Open the fold'});
              return voicePreview.textContent;
            }''') == 'O'
            page.wait_for_function("voicePreview.textContent === 'Open the fold'")
            page.evaluate("__ctrlSync({voiceInterim:'Open the file'})")
            assert page.locator('#voicePreview').text_content().startswith('Open the f')
            page.evaluate("__ctrlSync({voiceFinal:'Open the file now.'}); __ctrlSync({voiceInterim:''})")
            page.wait_for_function("voicePreview.textContent === 'Open the file now.' && !promptBox.classList.contains('transcribing')")
            page.evaluate("__ctrlSync({voiceDelta:'Read'}); __ctrlSync({voiceDelta:' it back'})")
            page.wait_for_function("voicePreview.textContent === 'Read it back'")
            page.evaluate("__ctrlSync({voiceInterim:'Discard this partial text'}); __ctrlSync({focusChat:true})")
            page.keyboard.insert_text('my draft')
            page.evaluate("__ctrlSync({voiceFinal:'Do not replace the draft'})")
            assert page.locator('#chatInput').input_value() == 'my draft'
            assert page.locator('#voicePreview').text_content() == ''
            page.set_viewport_size({'width':100, 'height':100})
            page.set_content(overlay_html())
            page.evaluate("window.__cursorState('move')")
            assert page.evaluate('''() => {
              const tips = [...document.images].filter(i => getComputedStyle(i).opacity === '1');
              const r = tips[0].getBoundingClientRect();
              return tips.length === 1 && tips[0].parentElement.style.opacity === '1' &&
                  r.left + r.width / 2 === 50 && r.top + 2 === 50 && !document.getAnimations().length;
            }''')
            page.evaluate("window.__cursorState('')")
            assert page.evaluate("document.images[0].parentElement.style.opacity === '0'")
            page.evaluate("window.__cursorState('thinking'); window.__ringPing('click')")
            assert not errors, errors
            page.close()
        browser.close()
    if len(sys.argv)>1:
        sheet.save(sys.argv[1])
    print('Overlay checks passed at 100%, 125% and 200% scale.')


if __name__ == '__main__':
    check()
