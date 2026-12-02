"""离线验证模式选择、本地依赖及重识别预览，不加载真实模型。"""
import ast
import os
from pathlib import Path
import queue
import sys
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import numpy as np
import websocket

ROOT = Path(__file__).resolve().parents[1]
source = ast.parse((ROOT / 'dictate.py').read_text())
names = {'RecognitionError', 'LocalRecognizer', 'find_quiet_cut', 'get_recognizer'}
nodes = [n for n in source.body if isinstance(n, (ast.ClassDef, ast.FunctionDef)) and n.name in names]
ns = dict(os=os, Path=Path, HERE=ROOT, np=np, time=time, queue=queue,
          SAMPLE_RATE=16000, MAX_SECONDS=60, PUNCT=' .,?!。，、？！；：…')
exec(compile(ast.Module(body=nodes, type_ignores=[]), 'dictate.py', 'exec'), ns)
LocalRecognizer, Error = ns['LocalRecognizer'], ns['RecognitionError']


def session(*blocks, stopped=False):
    sess = SimpleNamespace(cancelled=False, audio=queue.Queue(maxsize=100),
                           stopped=threading.Event(), started=time.monotonic(), deadline=None)
    for block in blocks:
        sess.audio.put_nowait(block)
    if stopped:
        sess.deadline = time.monotonic() + 30
        sess.stopped.set()
    return sess


class Engine:
    def __init__(self):
        self.decoded = []
        self.callback = lambda: None
    def create_stream(self):
        stream = SimpleNamespace(result=SimpleNamespace(text=''))
        def accept(rate, audio): stream.audio = audio
        stream.accept_waveform = accept
        return stream
    def decode_stream(self, stream):
        self.decoded.append(len(stream.audio))
        self.callback()
        stream.result.text = '本地文字。'


class ModeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix='.local-test-', dir=ROOT / 'tests')
        cls.model = Path(cls.tmp.name) / 'models/sense-voice'
        cls.model.mkdir(parents=True)
        for name in ('model.int8.onnx', 'tokens.txt'):
            (cls.model / name).write_bytes(b'unit-test-placeholder')
    @classmethod
    def tearDownClass(cls): cls.tmp.cleanup()
    def setUp(self):
        self.engine = Engine()
        self.module = SimpleNamespace(OfflineRecognizer=SimpleNamespace(
            from_sense_voice=lambda **kwargs: self.engine))
    def recognizer(self):
        with patch.dict(sys.modules, sherpa_onnx=self.module):
            return LocalRecognizer(self.model)

    def test_default_and_explicit_cloud_never_load_local(self):
        cloud = object()
        with patch.dict(os.environ), patch.dict(ns,
                Recognizer=lambda: cloud,
                LocalRecognizer=lambda: self.fail('云端不应加载本地模型')):
            os.environ.pop('DICTATE_MODE', None)
            self.assertIs(ns['get_recognizer'](), cloud)
            os.environ['DICTATE_MODE'] = 'cloud'
            self.assertIs(ns['get_recognizer'](), cloud)

    def test_unknown_mode_does_not_fall_back(self):
        for mode in ('', 'auto', 'LOCAL'):
            with patch.dict(os.environ, DICTATE_MODE=mode):
                with self.assertRaisesRegex(Error, '必须为 cloud 或 local'):
                    ns['get_recognizer']()

    def test_local_selection_never_reads_key_or_connects(self):
        with patch.dict(os.environ, DICTATE_MODE='local'), \
             patch.dict(ns, HERE=Path(self.tmp.name),
                        Recognizer=lambda: self.fail('本地不应读取云端 Key')), \
             patch.dict(sys.modules, sherpa_onnx=self.module), \
             patch.object(os, 'open', side_effect=AssertionError('不应读取 Key')), \
             patch.object(websocket, 'create_connection', side_effect=AssertionError('不应联网')):
            rec = ns['get_recognizer']()
            self.assertEqual(rec.mode, 'local')
            result = rec.stream(session(np.zeros(6400), stopped=True), lambda _: None)
            self.assertEqual(result, '本地文字。')

    def test_missing_model_or_dependency_fail_loudly(self):
        with self.assertRaisesRegex(Error, '缺少本地模型'):
            LocalRecognizer(Path(self.tmp.name) / 'missing')
        with patch.dict(sys.modules, sherpa_onnx=None):
            with self.assertRaisesRegex(Error, 'requirements-local.txt'):
                LocalRecognizer(self.model)

    def test_local_headless_check_fails_before_desktop_imports(self):
        # 临时脚本旁的模型路径不存在；与真实安装和真实 Key 隔离。
        isolated = Path(self.tmp.name) / 'isolated'
        isolated.mkdir(exist_ok=True)
        script = isolated / 'dictate.py'
        script.write_text((ROOT / 'dictate.py').read_text())
        env = dict(os.environ, HOME=self.tmp.name, DICTATE_MODE='local')
        env.pop('DISPLAY', None)
        result = subprocess.run([sys.executable, '-I', str(script), '--check-config'],
                                env=env, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 78)
        self.assertIn('缺少本地模型', result.stderr)
        self.assertNotIn('Traceback', result.stderr)

    def test_model_load_failure_is_safe(self):
        def fail(**kwargs): raise RuntimeError('unit-test-sensitive-placeholder')
        module = SimpleNamespace(OfflineRecognizer=SimpleNamespace(from_sense_voice=fail))
        with patch.dict(sys.modules, sherpa_onnx=module):
            with self.assertRaises(Error) as caught: LocalRecognizer(self.model)
        self.assertNotIn('sensitive-placeholder', str(caught.exception))

    def test_local_preview_precedes_release_and_final_is_returned_once(self):
        rec, sess, preview, result, errors = self.recognizer(), session(), [], [], []
        got_preview = threading.Event()
        def show(text):
            self.assertFalse(sess.stopped.is_set())
            preview.append(text)
            got_preview.set()
        def run():
            try: result.append(rec.stream(sess, show))
            except Exception as e: errors.append(e)
        worker = threading.Thread(target=run)
        worker.start()
        try:
            for _ in range(10):
                sess.audio.put_nowait(np.zeros(800, dtype=np.float32))
                time.sleep(.05)
            self.assertTrue(got_preview.wait(2))
        finally:
            sess.deadline = time.monotonic() + 30
            sess.stopped.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(preview)
        self.assertEqual(result, ['本地文字。'])

    def test_cancel_during_native_decode_suppresses_final_result(self):
        rec, sess = self.recognizer(), session(np.zeros(6400), stopped=True)
        self.engine.callback = lambda: setattr(sess, 'cancelled', True)
        self.assertEqual(rec.stream(sess, lambda _: self.fail('取消后不应预览')), '')

    def test_local_deadline_and_invalid_audio(self):
        rec = self.recognizer()
        sess = session(np.zeros(6400), stopped=True)
        sess.deadline = time.monotonic() - 1
        with self.assertRaisesRegex(Error, '本地转写超时'):
            rec.stream(sess, lambda _: None)
        with self.assertRaisesRegex(Error, '录音无效'):
            rec.stream(session(np.full(6400, np.nan), stopped=True), lambda _: None)

    def test_long_preview_freezes_previous_audio_segment(self):
        rec, sess, clock = self.recognizer(), session(), [0.]
        class AudioQueue:
            def get(self, timeout):
                clock[0] = .4
                return np.ones(16000 * 26, dtype=np.float32)
        sess.started, sess.audio = 0., AudioQueue()
        with patch.dict(ns, time=SimpleNamespace(monotonic=lambda: clock[0])):
            self.assertEqual(rec.stream(sess, lambda _: setattr(sess, 'cancelled', True)), '')
        self.assertEqual(self.engine.decoded, [16000 * 25, 16000])


if __name__ == '__main__':
    unittest.main()
