"""Windows smoke test: send real targeted input only to our temporary WinForms app."""
import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
ctypes.windll.user32.SetProcessDPIAware()


def fixture():
    import clr
    clr.AddReference('System.Windows.Forms')
    clr.AddReference('System.Drawing')
    from System.Windows import Forms as F
    from System.Drawing import Point, Size

    form = F.Form()
    form.Text, form.ClientSize, form.TopMost = 'Unhandy input test', Size(320, 250), True
    form.StartPosition, form.Location = F.FormStartPosition.Manual, Point(42, 82)
    button = F.Button()
    button.Text = 'Invoke'
    box = F.CheckBox()
    box.Text = 'Toggle'
    field = F.TextBox()
    panel = F.Panel()
    items = F.ListBox()
    for i in range(40):
        items.Items.Add('Item ' + str(i))
    controls = [button, box, field, panel, items]
    for i, c in enumerate(controls):
        c.SetBounds(8, 8 + 36*i, 300, 88 if c == items else 30)
        form.Controls.Add(c)
    counts = dict(button=0, down=0, up=0, drag=0, wheel=0)

    def count(name):
        counts[name] += 1

    button.Click += lambda *_: count('button')
    panel.MouseDown += lambda *_: count('down')
    panel.MouseUp += lambda *_: count('up')
    panel.MouseWheel += lambda *_: count('wheel')
    # WinForms MouseEventArgs.Button reads the global hardware button state.
    # This canvas uses its own down/up events to track the drag in client pixels.
    def move(sender, event):
        if counts['down'] > counts['up']:
            count('drag')
            counts['last_x'] = event.X
    panel.MouseMove += move

    def ready(*_):
        p = form.PointToScreen(Point(0, 0))
        print(json.dumps([p.X, p.Y, form.Handle.ToInt64()]), flush=True)

    def report(*_):
        print(json.dumps(dict(**counts, text=field.Text, checked=box.Checked, top=items.TopIndex)), flush=True)

    form.Shown += ready
    form.FormClosed += report
    timer = F.Timer()
    timer.Interval, timer.Enabled = 15000, True
    timer.Tick += lambda *_: form.Close()
    F.Application.Run(form)


def run():
    import actions
    from agent_input import Target, auto
    from ctypes import wintypes

    def pointer():
        p = wintypes.POINT()
        assert ctypes.windll.user32.GetCursorPos(ctypes.byref(p))
        return p.x, p.y

    with subprocess.Popen([sys.executable, __file__, 'fixture'], stdout=subprocess.PIPE, text=True) as app:
        try:
            x, y, hwnd = json.loads(app.stdout.readline())
            root = Target.window(hwnd)
            assert root.pid == app.pid
            children = auto.ControlFromHandle(hwnd).GetChildren()
            print('Test window is', 'exposed' if Target.at(x+50, y+130).pid == app.pid else 'covered',
                  '(using fixture-local hit testing)')

            def control_at(px, py):
                for child in children:
                    r = child.BoundingRectangle
                    if r.left <= px < r.right and r.top <= py < r.bottom:
                        return child
                raise AssertionError('Point outside fixture controls')

            def only_fixture(px, py):
                target = Target.window(control_at(px, py).NativeWindowHandle)
                assert target.pid == app.pid and target.root == hwnd
                return target

            with patch.dict(os.environ, UNHANDY_INPUT_MODE='independent', SMOOTH_CURSOR='true'), \
                    patch.object(Target, 'at', side_effect=only_fixture), \
                    patch.object(auto, 'ControlFromPoint', side_effect=control_at), \
                    patch('actions._send_inputs', side_effect=AssertionError('Physical input attempted')):
                seen = []
                ex = actions.DesktopActionExecutor(on_visual=lambda *e: seen.append((e, pointer())))
                ex._norm_to_px = lambda px, py: (x+px, y+py)
                before = pointer()

                def act(name, **args):
                    res = ex.execute(name, args)
                    print(name, res.get('dispatch', ''), res['status'])
                    assert res['status'] == 'ok', res

                act('move_mouse', x=50, y=130)
                act('click', x=48, y=20)
                act('click', x=18, y=55)
                act('click_and_type', x=50, y=88, text='before', press_enter=False)
                act('hotkey', keys=['ctrl', 'a'])
                act('type_text', text='Independent \U0001f600')
                act('drag', x1=36, y1=125, x2=238, y2=125)
                act('scroll', x=90, y=192, dy=-4)
                time.sleep(.15)
                assert seen and all(pos == before for _, pos in seen) and pointer() == before, 'System pointer moved during test'
                root.post(0x10, 0, 0)
                state = json.loads(app.communicate(timeout=5)[0])
                print(ascii(state))
                assert state['button'] == 1 and state['checked'] and state['text'] == 'Independent \U0001f600'
                assert state['down'] == state['up'] == 1 and state['drag'] > 1 and state['top'] > 0
                assert state['last_x'] == 238 - 8
                print('Windows smoke test passed. Physical pointer unchanged across', len(seen), 'events.')
        finally:
            if app.poll() is None:
                app.terminate()


if __name__ == '__main__':
    fixture() if sys.argv[1:] == ['fixture'] else run()
