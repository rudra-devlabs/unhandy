"""Run from the repo root: python audit/offline_checks.py (Windows).

Assertions express desired behavior. Failures reproduce bugs; this deliberately
doesn't assert that the current wrong behavior should be preserved. No desktop
interaction, captures, credentials, network requests or session logs required.
"""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import httpx
from PIL import Image
import actions
import desktop_tools
import hybrid_engine as h
from live_grounder import LiveGrounder
from ui_grounding import UIAScanner, UIElement


def step(name, **kwargs):
    return h.PlannedStep(name, kwargs, f'{name} succeeded')


def plan(*steps, complete=True, note=''):
    stream = h.PlanStream('offline')
    for item in steps:
        stream.events.put(('step', item))
    stream.events.put(('end', dict(completes_task=complete, step_count=len(steps), handoff_note=note)))
    return stream


def gate(which='step_0', done=False, met=True):
    return dict(which_step=which, is_task_done=done, expectations_met=met,
                done_prob=float(done), exp_prob=float(met), needs_screenshot=False), 0


class Offline(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('hybrid_engine._get_foreground_window_info', return_value=(1,'Editor','editor.exe')))
        self.enterContext(patch('hybrid_engine._ensure_non_overlay_focus'))
        self.enterContext(patch('actions.is_escape_pressed', return_value=False))
        self.native = self.enterContext(patch('actions._user32'))
        self.http = self.enterContext(patch('httpx.Client')).return_value
        self.http.stream.side_effect = AssertionError('unexpected network call')
        self.enterContext(patch('hybrid_engine.mss.mss', side_effect=AssertionError('unexpected capture')))
        self.executor = Mock()
        self.executor.execute.return_value = {'status':'ok'}
        self.o = h.HybridOrchestrator(h.HybridConfig('dummy', max_horizons=1), executor=self.executor)
        self.addCleanup(self.o.close)
        self.o.set_fallback_image(Image.new('RGB', (80, 60)))
        self.o.triage_task = Mock(return_value=(dict(task_kind='multistep_task', task_kind_conf=.99,
            one_click_action='not_applicable', target_uia='none_use_llm'), 0))
        self.o._start_plan_stream = Mock()
        self.o.gate_next_step = Mock(return_value=gate())
        self.o._ask_needs_screenshot = Mock(return_value=(False, 0., 0.))
        self.o._call_llm = Mock(return_value=({'text': 'Partial result'}, 0))

    def run_plan(self, *plans, abort=None):
        self.o._start_plan_stream.side_effect = plans
        return self.o.run_task('Read the table and save a report', should_abort=abort)

    def dispatched(self):
        return [call.args[0] for call in self.executor.execute.call_args_list]

    def test_completed_plan_positive_control(self):
        self.o.gate_next_step.return_value = gate('already_done', done=True)
        res = self.run_plan(plan(step('write_file', path='example.txt', content='text')))
        self.assertEqual((res['status'], self.dispatched()), ('done', ['write_file']))

    def test_missing_plan_is_not_final(self):
        self.assertFalse(self.o.parse_plan_bundle(None)[1])

    def test_truncated_stream_does_not_verify_a_phantom_step(self):
        # Simulate the first response in session 122648 without replaying any user data.
        fn = {'name':'submit_plan', 'arguments':'{"goal":"save","steps":['}
        chunk = {'choices':[{'delta':{'tool_calls':[{'index':0, 'function':fn}]}, 'finish_reason':'length'}]}
        self.http.stream.side_effect = None
        self.http.stream.return_value.__enter__.return_value = httpx.Response(
            200, text='data: ' + json.dumps(chunk) + '\n\ndata: [DONE]\n\n')
        stream = h.PlanStream('offline')
        self.o._stream_plan_openai_into_queue(stream, 'TokenHarbor', 'offline', 'dummy', 'test', 'sys', 'user', '')
        self.run_plan(stream)
        self.assertEqual(self.o.gate_next_step.call_count, 0)

    def test_valid_empty_plan_is_distinct_from_parse_failure(self):
        plan_data = {'steps':[], 'goal':'already satisfied', 'completes_task':True}
        self.assertEqual(self.o.parse_plan_bundle(plan_data), ([],True,''))

    def test_string_false_is_not_true(self):
        self.assertFalse(self.o.parse_plan_bundle({'steps':[], 'completes_task':'false'})[1])

    def test_invalid_click_rejected_before_dispatch(self):
        self.assertIsNone(self.o._step_from_dict({'tool':'click','args_json':'{'}))

    def test_partial_report_is_not_completion(self):
        res = self.run_plan(plan(step('report_result'), complete=False, note='still need to save'))
        self.assertNotEqual(res['status'], 'done')

    def test_empty_report_is_not_success(self):
        self.o._call_llm.return_value = ({'text':''}, 0)
        res = self.run_plan(plan(step('report_result')))
        self.assertNotEqual((res['status'],res.get('reply')), ('done', 'Done.'))

    def test_no_skipping_required_write(self):
        self.o.gate_next_step.return_value = gate('already_done', done=True)
        res = self.run_plan(plan(step('read_file', path='source'), step('write_file', path='out', content='x'), step('report_result')))
        self.assertFalse(res['status']=='done' and 'write_file' not in self.dispatched(), self.dispatched())

    def test_conflicting_gate_is_not_proof(self):
        self.o.gate_next_step.return_value = gate('already_done', done=False, met=False)
        self.o._cfg.max_replans = 0
        res = self.run_plan(plan(step('list_dir'), step('write_file', path='out', content='x')))
        self.assertNotEqual(res['status'], 'done')

    def test_failure_blocks_dependent_input(self):
        self.o._cfg.max_replans = 0
        self.executor.execute.side_effect = [{'status':'error','error':'no such window'}, {'status':'ok'}]
        self.run_plan(plan(step('focus_window', title_query='missing'), step('type_text', text='example')))
        self.assertEqual(self.dispatched(), ['focus_window'])

    def test_budget_is_not_success_with_gate_off(self):
        self.o._verifier = Mock(enabled=False)
        res = self.run_plan(plan(step('list_dir'), complete=False))
        self.assertNotEqual(res['status'], 'done')

    def test_gate_cancellation_prevents_dispatch(self):
        aborted = []
        def cancel(*args, **kwargs):
            aborted.append(True)
            return gate()
        self.o.gate_next_step.side_effect = cancel
        self.run_plan(plan(step('list_dir'), step('type_text', text='obsolete')), abort=lambda: bool(aborted))
        self.assertEqual(self.dispatched(), ['list_dir'])

    def test_late_one_click_is_cancelled(self):
        self.o.triage_task.return_value = (dict(task_kind='one_click_task', task_kind_conf=.99,
            one_click_action='left_click', target_uia='needs_x_y_coords'), 0)
        live = self.o._live_grounder = Mock(enabled=True)
        live.locate_element.return_value = dict(confidence=.9, x=500, y=500, px=40, py=30, latency_ms=10)
        self.o.run_task('Click Save', should_abort=lambda: live.locate_element.called)
        self.executor.execute.assert_not_called()

    def test_gate_does_not_accept_the_wrong_window(self):
        self.o.triage_task.return_value = (dict(task_kind='one_click_task', task_kind_conf=.99,
            one_click_action='close_window', target_uia='none_use_llm'), 0)
        self.o.run_task('Close tab')
        self.assertNotIn('window_control', self.dispatched())

    def test_replan_keeps_read_and_handoff(self):
        self.executor.execute.side_effect = [{'status':'ok','content':'ROW_42'}, {'status':'error','error':'failed'}]
        self.run_plan(plan(step('read_file', path='source'),step('focus_window'),complete=False,note='SAVE_NEXT'), plan())
        ctx = self.o._start_plan_stream.call_args.args[1]
        self.assertTrue('ROW_42' in ctx and 'SAVE_NEXT' in ctx, ctx)

    def test_clipboard_value_reaches_report(self):
        self.executor.execute.return_value = {'status':'ok','summary':'Read 6 chars','text':'ROW_42'}
        self.run_plan(plan(step('clipboard',action='get'), step('report_result')))
        self.assertIn('ROW_42', self.o._call_llm.call_args.args[1])

    def test_stream_failover_does_not_replay_step(self):
        del self.o._start_plan_stream
        self.o._cfg.tokenharbor_api_key = 'dummy'
        def disconnect(stream, *args, **kwargs):
            stream.events.put(('step', step('hotkey', keys=['ctrl','v'])))
            raise httpx.ReadTimeout('after first step')
        def fallback(stream, *args, **kwargs):
            stream.events.put(('step', step('hotkey', keys=['ctrl','v'])))
            stream.events.put(('end', {}))
        self.o._stream_plan_gemini_into_queue = disconnect
        self.o._stream_plan_openai_into_queue = fallback
        stream = self.o._start_plan_stream('sys','user','')
        stream.join()
        events = []
        while not stream.events.empty():
            events.append(stream.events.get_nowait()[0])
        self.assertLessEqual(events.count('step'), 1, events)

    def test_report_outages_have_bounded_attempts(self):
        # Stop at six attempts even if the real fallback path would keep recursing.
        self.o._cfg.tokenharbor_api_key = 'dummy'
        attempts = []
        def outage(method, endpoint, **kwargs):
            attempts.append('Gemini' if 'googleapis' in endpoint else 'TH')
            if len(attempts) > 5:
                raise RuntimeError('test cutoff')
            response = Mock()
            response.__enter__ = Mock(return_value=httpx.Response(503, text='offline'))
            response.__exit__ = Mock(return_value=False)
            return response
        self.http.stream.side_effect = outage
        try:
            h.HybridOrchestrator._call_llm(self.o, 'sys', 'user', '', with_plan_tool=False)
        except RuntimeError:
            pass
        self.assertLessEqual(len(attempts), 4, attempts)

    def test_invalid_window_handle_never_substitutes_first_window(self):
        with patch('desktop_tools._enum_visible_windows',return_value=[{'hwnd':7}]):
            self.assertIsNone(desktop_tools.DesktopToolbox()._find_window(hwnd=99))

    def test_missing_browser_is_not_another_browser(self):
        windows = [{'hwnd':7,'exe':'chrome.exe','title':'Browser'}]
        with patch('desktop_tools._enum_visible_windows',return_value=windows):
            self.assertIsNone(desktop_tools.DesktopToolbox()._resolve_browser_window('Brave'))

    def test_recycled_id_does_not_click_other_element(self):
        scanner = UIAScanner()
        scanner._elements = [UIElement(1,'Save','',1,1,21,21,11,11)]
        original = scanner.get_snapshot()[0][0]
        scanner._elements = [UIElement(1,'Delete','',100,100,120,120,110,110)]
        executor = actions.DesktopActionExecutor(id_lookup=scanner.get_by_id)
        executor._click_px = Mock(return_value={'status':'ok'})
        res = executor.execute('click', {'element_id':original.id, 'target_name':original.name})
        self.assertFalse(res['status']=='ok' and res['clicked']!=original.name, res)

    def test_zero_native_events_is_failure(self):
        self.native.SendInput.return_value = 0
        with patch('agent_input.independent_mode', return_value=False):
            res = actions.DesktopActionExecutor().execute('press_key',{'key':'a'})
        self.assertNotEqual(res['status'], 'ok')

    def test_non_bmp_keystrokes_are_utf16(self):
        sent = []
        with patch('agent_input.independent_mode', return_value=False), patch('actions._send_inputs', side_effect=lambda items: sent.extend(x.ki.wScan for x in items if not x.ki.dwFlags & actions.KEYEVENTF_KEYUP)):
            actions.DesktopActionExecutor()._type_unicode('\U0001f600')
        self.assertEqual(sent,[0xD83D,0xDE00])

    def test_url_preserves_path_and_query(self):
        url = 'https://example.org/AaB?x=Case'
        self.assertEqual(self.o._parse_direct_url('Open '+url), (url,''))

    def test_minus_is_not_dropped(self):
        self.assertIn(self.o._parse_direct_hotkey('Press Ctrl+-'), (['ctrl','-'],['ctrl','minus']))

    def test_invalid_coordinates_never_become_confident_click(self):
        live = LiveGrounder('dummy')
        def result(coro, timeout):
            coro.close()
            return 'report_coords', {'x':-55, 'y':1300}, 1.0
        live._run_coro = result
        try:
            res = live.locate_element(Image.new('RGB',(1920,1080)), 'missing')
        except (ValueError, RuntimeError):
            return
        self.assertNotEqual(res['status'],'ok',res)


if __name__ == '__main__':
    unittest.main(verbosity=2)
