"""Offline task ledger integration tests: real SQLite, file I/O and Live tool loop, no API calls."""
import asyncio
import base64
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from decision_verifier import DecisionVerifier
from live_client import GeminiLiveEngine, LiveConfig
from live_ledger import checklist, inspect_file, review_live, same_url
from task_ledger import Ledger


class Socket:
    def __init__(self, *events):
        self.events = iter(events)
        self.sent = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    def __aiter__(self):
        return self

    async def __anext__(self):
        msg = next(self.events, None)
        if msg is None:
            raise StopAsyncIteration
        return json.dumps(msg)

    async def recv(self):
        return await self.__anext__()

    async def send(self, message):
        self.sent.append(json.loads(message))


def finding(key='r1', evidence='screen', met=True, reason='Observed the requested state'):
    return dict(id=key, evidence=evidence, met=met, reason=reason)


def write_pdf(path, rows):
    from pypdf import PdfWriter
    from pypdf.generic import DictionaryObject, NameObject as N, DecodedStreamObject
    writer = PdfWriter()
    font = DictionaryObject({N('/Type'): N('/Font'), N('/Subtype'): N('/Type1'), N('/BaseFont'): N('/Helvetica')})
    for text in rows:
        page = writer.add_blank_page(width=600, height=400)
        page[N('/Resources')] = DictionaryObject({N('/Font'): DictionaryObject({N('/F1'): font})})
        stream = DecodedStreamObject()
        stream.set_data(f'BT /F1 12 Tf 30 300 Td ({text}) Tj ET'.encode('ascii'))
        page[N('/Contents')] = writer._add_object(stream)
    writer.write(str(path))


class LedgerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.root / 'test.sqlite3'
        self.enterContext(patch('live_client._ledger_default_path', return_value=self.db))
        self.enterContext(patch('live_client.get_memory_store'))
        self.enterContext(patch('live_client.ScreenCapturer'))
        self.enterContext(patch('websockets.connect', side_effect=AssertionError('unexpected network request')))
        self.win = self.enterContext(patch('live_client._get_foreground_window_info', return_value=(7, 'Editor', 'editor.exe')))
        self.review = self.enterContext(patch('live_client.review_live', new_callable=AsyncMock))
        self.review.return_value = [finding()]
        self.ex = Mock(enabled=True, independent=True)
        self.ex.execute.return_value = {'status': 'ok', 'verified': False}
        self.events = []
        self.e = GeminiLiveEngine(LiveConfig('offline'), lambda *a: self.events.append(a), executor=self.ex)
        self.e._text_queue = asyncio.Queue()
        self.e._tool_queue = asyncio.Queue()
        buf = io.BytesIO()
        Image.new('RGB', (40, 20), 'blue').save(buf, 'JPEG')
        self.e._capturer.capture_frame = AsyncMock(return_value=(base64.b64encode(buf.getvalue()).decode(), buf.getvalue()))
        self.addCleanup(self.e._close_ledger, 'test finished')
        self.ws = Socket()
        self.n = 0

    def goal(self, text):
        self.e._cancel_pending_tools()
        self.e._reset_task_tracking(text)
        return self.e._ledger

    async def call(self, *steps):
        calls = []
        for step in steps:
            self.n += 1
            name, args, *cid = step
            calls.append(dict(id=cid[0] if cid else str(self.n), name=name, args=args))
        count = len(self.ws.sent)
        await self.e._handle_tool_call(self.ws, {'functionCalls': calls})
        if len(self.ws.sent) == count:
            return []
        return [r['response'] for r in self.ws.sent[-1]['toolResponse']['functionResponses']]

    async def finish(self, answer=''):
        res = await self.call(('finish_task', {'summary': 'Done', 'answer': answer}))
        return res[-1] if res else None

    async def test_checklist_constraints_and_quoted_content(self):
        checks = checklist('Search for three laptops under ₹60,000, compare their specifications, and save the comparison as a PDF on my desktop.')
        self.assertEqual([c['kind'] for c in checks], ['objective', 'objective', 'output'])
        self.assertIn('₹60,000', checks[0]['text'])
        self.assertEqual(len(checklist('Type "hello and save it"')), 1)

    async def test_missing_output_blocks_even_positive_reviewer(self):
        self.goal('Find three laptops and save comparison.pdf on my desktop')
        result = await self.finish()
        self.assertFalse(result['task_finished'])
        self.assertIn('Missing file', result['summary'])
        self.review.assert_not_awaited()

    async def test_real_pdf_two_laptops_cannot_pass_three_item_requirement(self):
        path = self.root / 'Desktop' / 'comparison.pdf'
        path.parent.mkdir()
        ledger = self.goal('Search for three laptops under ₹60,000, compare their specifications, and save the comparison as a PDF on my desktop.')
        rows = ['Lotus One - INR 47000 - 16GB', 'Silver Two - INR 54000 - 32GB', 'Indigo Three - INR 52000 - 16GB']
        for n in [2, 3]:
            write_pdf(path, rows[:n])
            res = (await self.call(('inspect_output', {'path': str(path)})))[0]
            self.assertIn(rows[n-1], res['preview'])
            aid = ledger.state['files'][str(path)]
            self.review.return_value = [finding('r1'), finding('r2'),
                dict(finding('r3', aid), items=['Lotus One', 'Silver Two', 'Indigo Three'])]
            result = await self.finish()
            self.assertEqual(result['task_finished'], n == 3, result)
            if n == 2:
                self.assertIn('3 distinct items', result['summary'])
                self.assertEqual(ledger.outstanding, ['r3'])

    async def test_invalid_and_empty_pdf_never_count(self):
        path = self.root / 'fake.pdf'
        for b in (b'', b'plain text masquerading as PDF'):
            path.write_bytes(b)
            with self.assertRaises(Exception):
                inspect_file(path)

    async def test_failed_shell_with_zero_exit_stops_batch(self):
        self.goal('Run the command and save its output')
        self.ex.execute.return_value = dict(status='ok', exit_code=0, stderr='CommandNotFoundException')
        out = await self.call(('run_command', {'command': 'missing'}), ('write_file', {}))
        self.assertEqual([r['status'] for r in out], ['error', 'cancelled'])

    async def test_preexisting_file_cannot_prove_new_output(self):
        path = self.root / 'existing.txt'
        path.write_text('old')
        ledger = self.goal('Save existing.txt')
        ledger.state['started'] = path.stat().st_mtime_ns + 1
        result = await self.call(('inspect_output', dict(path=str(path))))
        self.assertEqual(result[0]['status'], 'error')
        self.assertFalse((await self.finish())['task_finished'])

    async def test_no_unverified_audio_or_transcript(self):
        self.goal('Save the comparison as a PDF')
        self.e._cfg.speaker_muted = False
        self.e._audio_out.write = Mock()
        msg = {'serverContent': {'outputTranscription': {'text': 'Done!'},
            'modelTurn': {'parts': [{'inlineData': {'mimeType': 'audio/pcm', 'data': 'YWJj'}}]}}}
        await self.e._recv_loop(Socket(msg))
        self.assertNotIn(('ai_transcript', 'Done!'), self.events)
        self.e._audio_out.write.assert_not_called()
        self.goal('Hello')
        await self.e._recv_loop(Socket(msg))
        self.assertIn(('ai_transcript', 'Done!'), self.events)
        self.e._audio_out.write.assert_called_once()

    async def test_confirmation_keeps_goal_and_blocks_actions_until_reply(self):
        ledger = self.goal('Send the report')
        await self.call(('ask_user_confirm', {'question': 'Send to Alex?'}))
        self.assertFalse(self.e._awaiting_evidence())
        result = await self.call(('click', {}))
        self.assertEqual(result[0]['status'], 'blocked')
        self.ex.execute.assert_not_called()
        self.e._enqueue_user_text('yes')
        self.assertEqual(ledger.id, self.e._ledger.id)
        self.assertIn('Send the report', self.e._active_user_task)
        self.assertIn('yes', self.e._active_user_task)

    async def test_url_check_preserves_case_and_rejects_wrong_site(self):
        self.assertTrue(same_url('https://www.example.org/Abc?x=1', 'example.org/Abc?x=1'))
        self.assertFalse(same_url('https://example.org/Abc', 'example.org/abc'))
        self.assertFalse(same_url('https://example.org/', 'example.org.invalid/'))

    async def test_app_open_in_wrong_window_requires_review(self):
        self.goal('Open Calculator')
        self.review.return_value = [finding(met=False, reason='Editor is active')]
        self.assertFalse((await self.finish())['task_finished'])
        self.review.assert_awaited_once()

    async def test_verified_write_fast_path_and_closed_goal(self):
        file = self.root / 'note.txt'
        ledger = self.goal(f'Write "hello" to {file}')
        file.write_text('hello')
        result = await self.call(('write_file', dict(path=str(file), content='hello')), ('finish_task', {}))
        self.assertTrue(result[-1]['task_finished'], result)
        self.assertEqual(ledger.outstanding, [])
        self.assertTrue((await self.finish())['task_finished'])
        self.assertEqual((await self.call(('click', {'x': 4, 'y': 3})))[0]['status'], 'blocked')
        self.ex.execute.assert_called_once()
        self.review.assert_not_awaited()
        self.e._capturer.capture_frame.assert_not_awaited()

    async def test_does_not_accept_dispatched_input_with_no_evidence(self):
        self.goal('Type a message in the editor')
        self.e._screen_paused = True
        await self.call(('type_text', {'text': 'message'}))
        self.assertFalse((await self.finish())['task_finished'])
        self.review.assert_not_awaited()

    async def test_error_cancels_dependent_steps(self):
        self.goal('Find the editor and type a message')
        self.ex.execute.return_value = {'status': 'error', 'error': 'Window missing'}
        out = await self.call(('focus_window', {}), ('type_text', {}), ('finish_task', {}))
        self.assertEqual([r['status'] for r in out], ['error', 'cancelled', 'cancelled'])
        self.ex.execute.assert_called_once()
        self.assertFalse((await self.finish())['task_finished'])

    async def test_report_must_be_grounded_and_nonempty(self):
        ledger = self.goal('Read notes.txt and tell me what it says')
        self.ex.execute.return_value = dict(status='ok', content='meeting at 4')
        res = (await self.call(('read_file', {'path': 'notes.txt'})))[0]
        self.assertFalse((await self.finish('Done.'))['task_finished'])
        self.review.return_value = [finding(k, res['artifact_id']) for k in ('r1', 'r2')]
        self.assertTrue((await self.finish('Meeting at 4.'))['task_finished'])
        self.assertEqual(ledger.state['answer'], 'Meeting at 4.')

    async def test_reviewer_must_supply_valid_proof_per_requirement(self):
        for findings in [[finding(met='false')], [finding(evidence='invented')], [], [finding(), finding()],
                         [finding(reason='')], [finding('r2')], [finding(met=False)]]:
            self.goal('Click the blue button')
            self.review.return_value = findings
            self.assertFalse((await self.finish())['task_finished'], findings)
        self.goal('Click the blue button')
        self.review.return_value = [finding()]
        self.assertTrue((await self.finish())['task_finished'])

    async def test_output_rechecked_before_and_after_review(self):
        for phase in ('before', 'during'):
            path = self.root / 'report.txt'
            ledger = self.goal('Save report.txt')
            path.write_text('A')
            await self.call(('inspect_output', dict(path=str(path))))
            aid = ledger.state['files'][str(path)]
            async def replace(*args):
                path.write_text('B')
                return [finding(evidence=aid)]
            self.review.side_effect = replace
            if phase == 'before':
                path.write_text('B')
            self.assertFalse((await self.finish())['task_finished'])
            self.assertNotEqual(ledger.state['status'], 'done')

    async def test_output_name_and_multiple_file_requirements(self):
        self.goal('Save a.txt and b.txt')
        for name in ('c.txt', 'a.txt'):
            path = self.root / name
            path.write_text('test')
            await self.call(('inspect_output', dict(path=str(path))))
            self.assertFalse((await self.finish())['task_finished'])
        self.review.assert_not_awaited()

    async def test_duplicate_id_and_repeat_limit(self):
        self.goal('Click a button')
        action = ('click', dict(x=50, y=10))
        await self.call((*action, 'abc'))
        self.assertTrue((await self.call((*action, 'abc')))[0]['replayed'])
        self.ex.execute.assert_called_once()
        await self.call(action, action)
        self.assertEqual((await self.call(action))[0]['status'], 'blocked')
        self.assertEqual(self.ex.execute.call_count, 3)

    async def test_review_outage_is_never_success(self):
        self.goal('Open my dashboard')
        self.review.side_effect = TimeoutError()
        result = await self.finish()
        self.assertFalse(result['task_finished'])
        self.assertEqual(result['ledger']['status'], 'paused')

    async def test_invalid_frame_cannot_pass(self):
        self.goal('Click the button')
        self.e._capturer.capture_frame.return_value = ('YWJj', b'abc')
        self.assertFalse((await self.finish())['task_finished'])
        self.review.assert_not_awaited()

    async def test_chat_is_excluded_from_resume(self):
        task = self.goal('Save report.pdf')
        self.goal('Hello')
        await self.e._recv_loop(Socket({'serverContent': {'outputTranscription': {'text': 'Hi!'}, 'turnComplete': True}}))
        self.assertEqual(self.goal('resume').id, task.id)

    async def test_stale_queued_call_does_not_run_on_new_task(self):
        self.goal('Save a document')
        await self.e._recv_loop(Socket({'toolCall': {'functionCalls': [{'id': 'old', 'name': 'click'}]}}))
        self.goal('Open Calculator')
        self.win.return_value = (23, 'Calculator', 'CalculatorApp.exe')
        await self.e._recv_loop(Socket({'toolCall': {'functionCalls': [{'id': 'new', 'name': 'finish_task'}]}}))
        async def send(message):
            self.ws.sent.append(json.loads(message))
            self.e._stop_event.set()
        self.ws.send = send
        await asyncio.wait_for(self.e._tool_worker_loop(self.ws), timeout=2)
        self.assertEqual(self.ws.sent[0]['toolResponse']['functionResponses'][0]['id'], 'new')
        self.ex.execute.assert_not_called()

    async def test_user_interrupt_during_review_discards_verdict(self):
        old = self.goal('Open dashboard')
        async def change(*args):
            self.goal('Click the other button')
            return [finding()]
        self.review.side_effect = change
        self.assertIsNone(await self.finish())
        self.assertNotEqual(old.state['status'], 'done')
        self.assertFalse(self.e._task_finished)

    async def test_foreground_change_invalidates_visual_verdict(self):
        self.goal('Click the button')
        async def move(*args):
            self.win.return_value = (13, 'Other app', 'other.exe')
            return [finding()]
        self.review.side_effect = move
        self.assertFalse((await self.finish())['task_finished'])

    async def test_app_foreground_fast_path(self):
        self.win.return_value = (12, 'Calculator', 'CalculatorApp.exe')
        self.e._enqueue_user_text('Open Calculator', ('open_app', {'app_name': 'calc'}, 'Calculator'))
        await self.e._local_task
        self.assertTrue(self.e._task_finished)
        self.assertTrue(self.e._text_queue.empty())
        self.review.assert_not_awaited()

    async def test_recovery_blocks_uncertain_action(self):
        old = self.goal('Send message')
        old.start('click', dict(x=10, y=10), 'click-id')
        resumed = self.goal('resume')
        self.assertEqual(resumed.id, old.id)
        self.assertEqual((await self.call(('click', {})))[0]['status'], 'blocked')
        self.ex.execute.assert_not_called()
        restored = self.goal('resume confirmed not applied')
        self.assertIsNone(restored.state['pending'])
        self.assertEqual(restored.state['status'], 'running')

    async def test_recovery_verifies_write_and_separates_backends(self):
        path = self.root / 'file.txt'
        old = self.goal(f'Write "content" to {path}')
        old.start('write_file', dict(path=str(path), content='content'), 'save-id')
        path.write_text('content')
        self.e._close_ledger('simulated exit')
        hybrid = Ledger(self.db, 'Another unrelated task')
        hybrid.db.close()
        restored = self.goal('resume')
        self.assertIsNone(restored.state['pending'])
        self.assertEqual(restored.id, old.id)
        self.assertTrue((await self.finish())['task_finished'])
        self.ex.execute.assert_not_called()

    async def test_correction_invalidates_earlier_proofs(self):
        ledger = self.goal('Save old.txt')
        path = self.root / 'old.txt'
        path.write_text('original')
        await self.call(('inspect_output', dict(path=str(path))))
        revised = self.goal('Actually, save new.txt instead')
        self.assertEqual(ledger.id, revised.id)
        self.assertEqual(revised.state['files'], {})
        self.assertEqual(revised.snapshot()['remaining'], ['save new.txt instead'])
        self.assertFalse((await self.finish())['task_finished'])

    async def test_voice_deltas_form_one_durable_goal(self):
        chunks = ['Open', ' Note', 'pad', ' and type ', 'hi']
        ws = Socket(*[{'serverContent': {'inputTranscription': {'text': ch}}} for ch in chunks],
                    {'toolCall': {'functionCalls': [{'id': 'one', 'name': 'open_app'}]}})
        await self.e._recv_loop(ws)
        self.assertEqual(self.e._ledger.goal, ''.join(chunks))
        self.assertEqual(len(self.e._ledger.outstanding), 2)
        self.assertEqual(self.e._tool_queue.qsize(), 1)
        self.assertEqual((await self.e._tool_queue.get())[1]['functionCalls'][0]['id'], 'one')

    async def test_typed_tool_queue_delivers_one_complete_response(self):
        self.e._enqueue_user_text('Open Calculator')
        self.win.return_value = (23, 'Calculator', 'CalculatorApp.exe')
        incoming = Socket({'toolCall': {'functionCalls': [{'name': 'finish_task', 'id': 'complete'}]}})
        await self.e._recv_loop(incoming)
        self.assertEqual(self.e._tool_queue.qsize(), 1)
        async def send(message):
            self.ws.sent.append(json.loads(message))
            self.e._stop_event.set()
        self.ws.send = send
        await asyncio.wait_for(self.e._tool_worker_loop(self.ws), timeout=2)
        result = self.ws.sent[-1]['toolResponse']['functionResponses'][0]['response']
        self.assertTrue(result['task_finished'])
        self.assertEqual(result['ledger']['status'], 'done')

    async def test_confirmed_action_cannot_be_replayed_with_new_id(self):
        ledger = self.goal('Send a message')
        ledger.start('click', {'x': 20, 'y': 40}, 'old-id')
        self.goal('resume confirmed applied')
        result = await self.call(('click', {'x': 20, 'y': 40}, 'new-id'))
        self.assertEqual(result[0]['status'], 'blocked')
        self.ex.execute.assert_not_called()

    async def test_cannot_complete_outdated_task_when_another_session_resumes(self):
        from live_ledger import LiveLedger
        ledger = self.goal('Click a button')
        other = LiveLedger(self.db, 'resume', resume=(ledger.id, ''))
        self.addCleanup(other.close)
        self.assertIsNone(await self.finish())
        self.assertFalse(self.e._task_finished)
        self.assertEqual(other.state['status'], 'running')

    async def test_unrelated_write_blocked_for_simple_app_launch(self):
        self.goal('Open Notepad')
        out = await self.call(('write_file', {'path': str(self.root / 'wrong.txt'), 'content': 'wrong'}))
        self.assertEqual(out[0]['status'], 'blocked')
        self.ex.execute.assert_not_called()

    async def test_no_duplicate_append_or_scope_leak(self):
        path = self.root / 'notes.txt'
        self.goal('Append to notes.txt')
        path.write_text('new')
        action = ('write_file', dict(path=str(path), append=True, content='new'))
        result = (await self.call(action))[0]
        self.assertTrue(result['read_back'])
        self.assertEqual((await self.call(action))[0]['status'], 'blocked')
        self.ex.execute.assert_called_once()
        self.goal('Read another document')
        out = await self.call(('read_artifact', {'artifact_id': result['artifact_id']}))
        self.assertEqual(out[0]['status'], 'error')

    async def test_pause_after_three_rejected_finishes(self):
        self.goal('Save report.pdf')
        for _ in range(3):
            res = await self.finish()
        self.assertEqual(res['ledger']['status'], 'paused')
        self.assertEqual((await self.call(('click', {})))[0]['status'], 'blocked')
        self.ex.execute.assert_not_called()

    async def test_same_model_review_wire_format(self):
        ws = Socket({'setupComplete': {}}, {'toolCall': {'functionCalls': [dict(name='review', args={'findings': [finding()]})]}})
        with patch('websockets.connect', return_value=ws):
            self.assertEqual(await review_live('offline', 'models/gemini-4-live', {'goal': 'test'}, 'YWJj'), [finding()])
        setup = ws.sent[0]['setup']
        self.assertEqual(setup['model'], 'models/gemini-4-live')
        self.assertEqual([fn['name'] for fn in setup['tools'][0]['functionDeclarations']], ['review'])

    async def test_verifier_error_cannot_pass(self):
        verifier = DecisionVerifier('offline')
        self.addCleanup(verifier.close)
        with patch.object(verifier, 'decide', side_effect=TimeoutError()):
            for image in ('', 'YWJj'):
                self.assertFalse(verifier.verify_task_done('open', image).task_finished)
        verifier.set_enabled(False)
        self.assertFalse(verifier.verify_task_done('open', 'YWJj').task_finished)


if __name__ == '__main__':
    unittest.main(verbosity=2)
