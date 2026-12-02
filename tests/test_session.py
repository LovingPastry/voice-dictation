"""无需麦克风或桌面，验证云端流式任务与录音会话隔离。"""
import ast
from pathlib import Path
from types import SimpleNamespace
import queue
import threading
import time
import unittest
import numpy as np

source = ast.parse((Path(__file__).resolve().parents[1] / 'dictate.py').read_text())
nodes = [n for n in source.body if isinstance(n, ast.ClassDef)
         and n.name in ('Dictation', 'RecognitionError', 'Overlay')]

class Thread:
    def __init__(self, target, args=(), daemon=None): pass
    def start(self): pass

namespace = dict(threading=SimpleNamespace(Thread=Thread, Event=threading.Event),
                 SimpleNamespace=SimpleNamespace, active_window=lambda: '42', np=np,
                 SAMPLE_RATE=16000, MAX_SECONDS=60, REQUEST_TIMEOUT=30,
                 PREROLL=.3, time=time, queue=queue, log=lambda *args: None)
exec(compile(ast.Module(body=nodes, type_ignores=[]), 'dictate.py', 'exec'), namespace)


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.d = object.__new__(namespace['Dictation'])
        self.d.lock = threading.Lock()
        self.d.recording = self.d.busy = False
        self.d.sess = None
        self.d.preroll = []
        self.d.ui = queue.Queue()
        self.d.mic = None
        self.d.rec = SimpleNamespace(stream=lambda sess, preview: 'final result')

    def test_busy_start_preserves_pending_result_without_new_recording(self):
        self.d.start()
        first = self.d.sess
        self.d.stop()
        self.d.start()
        self.assertIs(self.d.sess, first)
        self.assertFalse(self.d.recording)
        self.assertTrue(self.d.result_valid(first))
        self.d._finalize(first)
        self.assertFalse(self.d.busy)
        self.assertIn(('result', (first, 'final result')), list(self.d.ui.queue))

    def test_cancel_stops_stream_and_suppresses_result(self):
        self.d.start()
        sess = self.d.sess
        self.d.stop(commit=False)
        self.assertTrue(sess.cancelled)
        self.assertTrue(sess.stopped.is_set())
        self.assertTrue(self.d.busy)  # 网络任务退出之前不能叠加新连接。
        self.d.ui = queue.Queue()
        self.d._finalize(sess)
        self.assertTrue(self.d.ui.empty())
        self.assertFalse(self.d.busy)
        self.d.start()
        self.assertIsNot(self.d.sess, sess)
        self.assertFalse(self.d.result_valid(sess))

    def test_microphone_callback_queues_audio_before_release(self):
        block = np.ones((800, 1), dtype=np.float32) * .2
        self.d.start()
        self.d._on_audio(block, 800, None, None)
        self.assertTrue(self.d.recording)
        self.assertEqual(self.d.sess.samples, 800)
        np.testing.assert_array_equal(self.d.sess.audio.get_nowait(), block[:, 0])
        self.assertFalse(self.d.sess.stopped.is_set())

    def test_stop_sets_final_budget_without_second_worker_or_audio_copy(self):
        self.d.start()
        sess = self.d.sess
        self.assertIsNone(sess.deadline)
        before = time.monotonic()
        self.d.stop()
        self.assertTrue(sess.stopped.is_set())
        self.assertGreaterEqual(sess.deadline, before + 30)
        self.assertTrue(self.d.busy)

    def test_failure_stops_recording_and_releases_busy(self):
        self.d.start()
        self.d.ui = queue.Queue()
        def fail(sess, preview):
            raise namespace['RecognitionError']('safe error')
        self.d.rec = SimpleNamespace(stream=fail)
        self.d._finalize(self.d.sess)
        self.assertEqual(self.d.ui.get_nowait(), ('error', 'safe error'))
        self.assertFalse(self.d.busy)
        self.assertFalse(self.d.recording)
        self.assertTrue(self.d.sess.cancelled)

    def test_overlong_audio_is_cancelled_not_truncated(self):
        self.d.start()
        self.d.sess.samples = 16000 * 60
        self.d._on_audio(np.zeros((800, 1)), 800, None, None)
        self.assertFalse(self.d.recording)
        self.assertTrue(self.d.sess.cancelled)
        self.assertTrue(self.d.sess.stopped.is_set())
        self.assertTrue(self.d.sess.audio.empty())

    def test_upload_backlog_is_bounded_and_fails_loudly(self):
        self.d.start()
        sess = self.d.sess
        for _ in range(sess.audio.maxsize):
            sess.audio.put_nowait(np.zeros(800))
        self.d._on_audio(np.zeros((800, 1)), 800, None, None)
        self.assertFalse(self.d.recording)
        self.assertTrue(sess.cancelled)
        self.assertEqual(sess.audio.qsize(), 100)
        self.assertIn('处理跟不上', list(self.d.ui.queue)[-1][1])

    def test_preview_is_valid_only_while_current_session_records(self):
        self.d.start()
        sess = self.d.sess
        self.d.ui = queue.Queue()
        self.d._preview(sess, 'partial')
        self.assertEqual(self.d.ui.get_nowait(), ('preview', (sess, 'partial')))
        self.d.stop()
        self.d.ui = queue.Queue()
        self.d._preview(sess, 'late partial')
        self.assertTrue(self.d.ui.empty())
        self.assertFalse(self.d.preview_valid(sess))


class Timer:
    def __init__(self, callback=lambda: None):
        self.callback, self.active = callback, False
    def start(self): self.active = True
    def stop(self): self.active = False
    def fire(self):
        if self.active:
            self.active = False
            self.callback()


class OverlayTests(unittest.TestCase):
    def overlay(self):
        overlay = object.__new__(namespace['Overlay'])
        overlay.q = queue.Queue()
        overlay.result_valid_fn = lambda sess: False
        overlay.preview_valid_fn = lambda sess: False
        overlay.wave = SimpleNamespace(timer=Timer())
        overlay._set_text = lambda text: None
        overlay._place = lambda: None
        overlay.win = SimpleNamespace(isVisible=lambda: True, adjustSize=lambda: None,
                                      windowOpacity=lambda: 1)
        overlay.fade = SimpleNamespace(stop=lambda: None, start=lambda: None,
                                       endValue=lambda: 1, setStartValue=lambda value: None,
                                       setEndValue=lambda value: setattr(overlay, 'opacity_target', value))
        overlay.dismiss_timer = Timer(overlay._hide)
        overlay.opacity_target = 1
        return overlay

    def test_error_notice_dismisses_and_new_recording_cancels_old_timer(self):
        overlay = self.overlay()
        overlay.q.put(('error', 'safe error'))
        overlay._poll()
        self.assertTrue(overlay.dismiss_timer.active)
        self.assertFalse(overlay.wave.timer.active)
        overlay.dismiss_timer.fire()
        self.assertEqual(overlay.opacity_target, 0)
        overlay.q.put(('error', 'another error'))
        overlay.q.put(('show', ''))
        overlay._poll()
        self.assertFalse(overlay.dismiss_timer.active)
        self.assertTrue(overlay.wave.timer.active)
        overlay.opacity_target = 1
        overlay.dismiss_timer.fire()
        self.assertEqual(overlay.opacity_target, 1)

    def test_stale_result_or_preview_never_reopens_or_pastes(self):
        overlay = self.overlay()
        sess = SimpleNamespace(window='42')
        overlay.q.put(('result', (sess, 'stale')))
        overlay.q.put(('preview', (sess, 'stale')))
        overlay._show = lambda *args, **kwargs: self.fail('stale UI')
        overlay._paste = lambda *args: self.fail('stale paste')
        overlay._poll()
        self.assertTrue(overlay.q.empty())

    def test_preview_updates_without_pasting(self):
        overlay = self.overlay()
        sess = SimpleNamespace(window='42')
        overlay.preview_valid_fn = lambda value: value is sess
        shown = []
        overlay._show = shown.append
        overlay._paste = lambda *args: self.fail('preview paste')
        overlay.q.put(('preview', (sess, 'partial')))
        overlay._poll()
        self.assertEqual(shown, ['partial'])

    def test_changed_window_copies_and_dismisses_notice(self):
        copied = []
        namespace['QGuiApplication'] = SimpleNamespace(clipboard=lambda: SimpleNamespace(setText=copied.append))
        overlay = self.overlay()
        overlay.q.put(('result', (SimpleNamespace(window='43'), 'safe text')))
        overlay.result_valid_fn = lambda sess: True
        overlay._paste = lambda *args: self.fail('wrong window paste')
        overlay._poll()
        self.assertEqual(copied, ['safe text'])
        self.assertTrue(overlay.dismiss_timer.active)


if __name__ == '__main__':
    unittest.main()
