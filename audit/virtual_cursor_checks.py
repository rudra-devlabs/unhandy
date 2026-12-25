"""Offline Windows tests. Never send keyboard or mouse input to the desktop."""
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import actions
import agent_input


class CursorChecks(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, UNHANDY_INPUT_MODE='independent', SMOOTH_CURSOR='false'))
        self.send = self.enterContext(patch('actions._send_inputs', side_effect=AssertionError('global input')))
        self.user = self.enterContext(patch('actions._user32'))
        self.user.GetSystemMetrics.side_effect = (1920, 1080).__getitem__
        self.user.GetAsyncKeyState.return_value = 0
        self.enterContext(patch('actions.time.sleep'))
        self.target = Mock(root=1, pid=15)
        self.at = self.enterContext(patch.object(agent_input.Target, 'at', return_value=self.target))
        self.control = self.enterContext(patch.object(agent_input.auto, 'ControlFromPoint', return_value=None))
        self.visuals = []
        self.ex = actions.DesktopActionExecutor(on_visual=lambda *args: self.visuals.append(args))

    def tearDown(self):
        self.send.assert_not_called()
        self.user.GetCursorPos.assert_not_called()

    def test_default_and_unrecognized_modes_are_independent(self):
        del os.environ['UNHANDY_INPUT_MODE']
        self.assertTrue(actions.DesktopActionExecutor().independent)
        os.environ['UNHANDY_INPUT_MODE'] = 'typo'
        self.assertTrue(actions.DesktopActionExecutor().independent)

    def test_shared_requires_explicit_opt_in(self):
        os.environ['UNHANDY_INPUT_MODE'] = 'shared'
        with patch('actions._send_inputs') as physical:
            result = actions.DesktopActionExecutor().execute('click', dict(x=10, y=20))
            self.assertEqual(result['status'], 'ok')
            self.assertEqual(physical.call_count, 3)

    def test_glide_and_capture_do_not_follow_hardware(self):
        os.environ['SMOOTH_CURSOR'] = 'true'
        self.assertTrue(self.ex._move_smooth(300, 220))
        self.assertGreater(len(self.visuals), 5)
        self.assertEqual(self.visuals[-1], (300, 220, 'glide'))
        self.user.GetCursorPos.return_value = True
        self.assertEqual(self.ex._get_cursor_pos(), (300, 220))
        self.ex._get_capture()._move_cursor_fn(870, 270)
        self.assertEqual(self.ex._get_cursor_pos(), (870, 270))
        self.ex.shutdown()

    def test_targeted_press_drag_and_scroll(self):
        self.assertEqual(self.ex._click_px(12, 15, 'left', 2)['status'], 'ok')
        self.assertEqual([c.args[2] for c in self.target.mouse.call_args_list], [0x201, 0x202, 0x203, 0x202])
        self.ex._scroll_px(40, 50, -2, 1)
        self.target.wheel.assert_called_once_with(40, 50, -2, 1)
        self.target.mouse.reset_mock()
        self.assertEqual(self.ex._run_drag_px(40, 52, 80, 300)['status'], 'ok')
        self.target.mouse.assert_called_with(80, 300, 0x202)
        self.assertEqual(self.visuals[-1], (80, 300, 'drag end'))

    def test_abort_releases_original_target(self):
        def stop(*args, **kwargs):
            if kwargs.get('flags'):
                self.ex.enabled = False
        self.target.mouse.side_effect = stop
        self.assertEqual(self.ex._run_drag_px(40, 52, 80, 300)['status'], 'aborted')
        self.target.mouse.assert_called_with(*self.ex._agent_xy, 0x202)

    def test_unbound_keyboard_and_global_hotkeys_are_blocked(self):
        for name, args in [('type_text', dict(text='private')), ('press_key', dict(key='enter')),
                           ('hotkey', dict(keys=['alt', 'tab']))]:
            self.assertEqual(self.ex.execute(name, args)['status'], 'blocked')

    def test_changed_window_cancels_batch_before_typing(self):
        self.target.check_at.side_effect = agent_input.UnsupportedInput('window changed')
        result = self.ex.execute('run_steps', {'steps': [dict(action='click', x=45, y=100),
                                                          dict(action='type_text', text='private')]})
        self.assertEqual((result['status'], result['failed_step']), ('blocked', 1))
        self.target.mouse.assert_not_called()
        self.target.send.assert_not_called()

    def test_uia_invocation_is_never_replayed_as_a_mouse_click(self):
        btn = Mock(ProcessId=15, IsEnabled=True, IsOffscreen=False, ControlType=agent_input.auto.ControlType.ButtonControl)
        self.control.return_value = btn
        btn.GetPattern.side_effect = [None, Mock()]
        result = self.ex.execute('click', dict(x=54, y=321))
        self.assertEqual(result['dispatch'], 'UIA.Invoke')
        self.target.mouse.assert_not_called()

    def test_uia_typing_refuses_changed_field(self):
        field = Mock(ProcessId=15, IsEnabled=True, IsOffscreen=False, IsPassword=False,
                     ControlType=agent_input.auto.ControlType.EditControl)
        field.GetRuntimeId.return_value = [42]
        field.GetPattern.return_value = Mock(IsReadOnly=False, Value='')
        self.control.return_value = field
        self.target.native_edit.return_value = False
        self.ex._click_px(48, 80, 'left', 1)
        self.assertEqual(self.ex.execute('type_text', {'text': 'target'})['status'], 'ok')
        field.GetRuntimeId.return_value = [43]
        self.assertEqual(self.ex.execute('type_text', {'text': 'wrong'})['status'], 'blocked')
        field.GetPattern.return_value.SetValue.assert_called_once_with('target', waitTime=0)


if __name__ == '__main__':
    unittest.main()
