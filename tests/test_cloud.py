"""离线验证鉴权、流式收发与失败行为；不读取真实密钥。"""
import ast
import gzip
import io
import json
import os
from pathlib import Path
import queue
import re
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid
import numpy as np
import websocket

ROOT = Path(__file__).resolve().parents[1]
source = ast.parse((ROOT / 'dictate.py').read_text())
nodes = [n for n in source.body if isinstance(n, ast.ClassDef)
         and n.name in ('Recognizer', 'RecognitionError')]
ns = dict(os=os, stat=stat, json=json, struct=struct, gzip=gzip, io=io, uuid=uuid,
          time=time, np=np, websocket=websocket, threading=threading, queue=queue,
          SimpleNamespace=SimpleNamespace, re=re, log=lambda *args: None,
          SAMPLE_RATE=16000, MAX_SECONDS=60, REQUEST_TIMEOUT=30,
          MAX_RESPONSE=1024*1024, CONFIG_FILE=Path('/not-used'), PUNCT=' .,?!。，、？！；：…')
exec(compile(ast.Module(body=nodes, type_ignores=[]), 'dictate.py', 'exec'), ns)
Recognizer, Error = ns['Recognizer'], ns['RecognitionError']


def response(text=None, final=False, raw=None):
    body = raw if raw is not None else ({'result': {'text': text}} if text is not None else {})
    payload = gzip.compress(json.dumps(body).encode())
    return bytes((0x11, 0x93 if final else 0x91, 0x11, 0)) + struct.pack('>iI', -1 if final else 1, len(payload)) + payload


def session(*blocks):
    sess = SimpleNamespace(cancelled=False, audio=queue.Queue(maxsize=100),
                           stopped=threading.Event(), started=time.monotonic(), deadline=None)
    for block in blocks:
        sess.audio.put_nowait(block)
    return sess


def finish(sess):
    sess.deadline = time.monotonic() + 30
    sess.stopped.set()


class Socket:
    """默认完全不发配置 ACK，仅在识别结果变化/收到末包时推送。"""
    def __init__(self, text='你好。', partial=None, status=101, final=True):
        self.text, self.partial, self.status, self.final = text, partial, status, final
        self.messages = queue.Queue()
        self.sent, self.closed = [], False
        self.audio_sent = threading.Event()
        self.receiving = threading.Event()
    def getstatus(self): return self.status
    def getheaders(self): return {'x-tt-logid': 'safe-logid-123'}
    def settimeout(self, value): assert value == 1
    def send_binary(self, data):
        self.sent.append(data)
        if data[1] >> 4 == 2:
            self.audio_sent.set()
            if data[1] & 2:
                if self.final:
                    self.messages.put(response(self.text, final=True))
            elif self.partial:
                self.messages.put(response(self.partial))
    def recv(self):
        self.receiving.set()
        try:
            return self.messages.get(timeout=.02)
        except queue.Empty:
            raise websocket.WebSocketTimeoutException('unit-test-placeholder') from None
        finally:
            self.receiving.clear()
    def close(self, timeout):
        assert not self.receiving.is_set(), 'close 与接收线程同时读取 socket'
        self.closed = True
        self.messages.put(b'')


class CloudTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix='.cloud-test-', dir=ROOT / 'tests')
    @classmethod
    def tearDownClass(cls): cls.tmp.cleanup()
    def setUp(self):
        self.config = Path(self.tmp.name) / 'config.json'
        self.config.write_text(json.dumps({'api_key': 'unit-test-placeholder'}))
        self.config.chmod(0o600)
        self.rec = Recognizer(self.config)

    def test_headless_config_check_without_mic_or_network(self):
        env = dict(os.environ, HOME=self.tmp.name, DICTATE_MODE='cloud')
        env.pop('DISPLAY', None)
        command = [sys.executable, '-I', str(ROOT / 'dictate.py'), '--check-config']
        result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 78)
        self.assertNotIn('Traceback', result.stderr)
        config = Path(self.tmp.name) / '.config/voice-dictation/volcengine.json'
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({'api_key': 'unit-test-placeholder'}))
        config.chmod(0o600)
        try:
            result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn('unit-test-placeholder', result.stderr)
        finally:
            config.unlink()

    def test_private_config_required(self):
        self.config.chmod(0o644)
        with self.assertRaises(Error): Recognizer(self.config)

    def test_missing_and_malformed_config_fail_safely(self):
        with self.assertRaises(Error): Recognizer(Path(self.tmp.name) / 'missing')
        self.config.write_text('unit-test-placeholder')
        with self.assertRaises(Error) as caught: Recognizer(self.config)
        self.assertNotIn('unit-test-placeholder', str(caught.exception))

    def test_header_injection_rejected(self):
        self.config.write_text(json.dumps({'api_key': 'key\r\nBad: injected'}))
        with self.assertRaises(Error): Recognizer(self.config)

    def test_audio_and_preview_arrive_before_release_without_config_ack(self):
        sess, sock = session(np.full(6400, .25, dtype=np.float32)), Socket(partial='你')
        preview, results, errors = [], [], []
        got_preview = threading.Event()
        def receive_preview(text):
            self.assertFalse(sess.stopped.is_set())
            preview.append(text)
            got_preview.set()
        def run():
            try: results.append(self.rec.stream(sess, receive_preview))
            except Exception as e: errors.append(e)
        with patch.object(websocket, 'create_connection', return_value=sock) as connect:
            worker = threading.Thread(target=run)
            worker.start()
            try:
                self.assertTrue(sock.audio_sent.wait(2), '松手前没有上传音频')
                self.assertTrue(got_preview.wait(2), '松手前没有流式预览')
                self.assertFalse(any(p[1] & 2 for p in sock.sent[1:]))
            finally:
                finish(sess)
                worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(results, ['你好。'])
        self.assertEqual(preview, ['你'])
        self.assertEqual(connect.call_count, 1)
        self.assertTrue(connect.call_args.args[0].endswith('/bigmodel_async'))
        self.assertEqual(connect.call_args.kwargs['redirect_limit'], 0)
        self.assertEqual(connect.call_args.kwargs['header']['X-Api-Resource-Id'], 'volc.seedasr.sauc.duration')
        self.assertTrue(sock.closed)
        initial = json.loads(gzip.decompress(sock.sent[0][8:]))
        self.assertEqual(initial['audio']['rate'], 16000)
        self.assertEqual(sock.sent[-1][1], 0x22)
        pcm = b''.join(gzip.decompress(p[8:]) for p in sock.sent[1:])
        self.assertEqual(len(pcm), 6400*2)

    def test_sending_does_not_wait_for_partial_responses(self):
        sess, sock = session(np.zeros(16000)), Socket(text='')
        finish(sess)
        with patch.object(websocket, 'create_connection', return_value=sock):
            self.assertEqual(self.rec.stream(sess, lambda _: self.fail('late preview')), '')
        self.assertEqual(len(sock.sent), 6)  # 配置 + 五包音频；只有末包有回复。

    def test_recording_longer_than_request_timeout_can_stream(self):
        sess, sock = session(np.zeros(6400)), Socket()
        sess.started -= 45
        finish(sess)
        with patch.object(websocket, 'create_connection', return_value=sock):
            self.assertEqual(self.rec.stream(sess, lambda _: None), '你好。')

    def test_cancel_joins_receiver_before_close_without_final_or_retry(self):
        sess, sock, errors = session(np.zeros(6400)), Socket(), []
        def run():
            try: self.rec.stream(sess, lambda _: None)
            except Exception as e: errors.append(e)
        with patch.object(websocket, 'create_connection', return_value=sock) as connect:
            worker = threading.Thread(target=run)
            worker.start()
            try:
                self.assertTrue(sock.audio_sent.wait(2))
            finally:
                sess.cancelled = True
                worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(sock.closed)
        self.assertFalse(any(p[1] & 2 for p in sock.sent[1:]))
        self.assertEqual(connect.call_count, 1)

    def test_final_deadline_and_invalid_audio_close_connection(self):
        for block, expired in ((np.zeros(6400), True), (np.full(6400, np.nan), False),
                               (np.zeros((6400, 2)), False)):
            with self.subTest(expired=expired, shape=block.shape):
                sess, sock = session(block), Socket(final=False)
                finish(sess)
                if expired: sess.deadline = time.monotonic() - 1
                with patch.object(websocket, 'create_connection', return_value=sock):
                    with self.assertRaises(Error): self.rec.stream(sess, lambda _: None)
                self.assertTrue(sock.closed)

    def test_missing_final_result_times_out_after_release(self):
        sess, sock = session(np.zeros(6400)), Socket(final=False)
        finish(sess)
        sess.deadline = time.monotonic() + .05
        with patch.object(websocket, 'create_connection', return_value=sock):
            with self.assertRaisesRegex(Error, '超时'):
                self.rec.stream(sess, lambda _: None)
        self.assertTrue(sock.closed)

    def test_premature_final_is_rejected(self):
        sess, sock = session(), Socket()
        sock.messages.put(response('incomplete', final=True))
        with patch.object(websocket, 'create_connection', return_value=sock):
            with self.assertRaisesRegex(Error, '提前结束'):
                self.rec.stream(sess, lambda _: None)

    def test_handshake_errors_classified_without_secret_or_retry(self):
        for code, hint in ((403, '授权'), (429, '受限'), (503, '暂时不可用')):
            error = websocket.WebSocketBadStatusException('unit-test-placeholder', code,
                resp_headers={'x-tt-logid': 'safe-logid-123'}, resp_body=b'unit-test-placeholder')
            with patch.object(websocket, 'create_connection', side_effect=error) as connect:
                with self.assertRaises(Error) as caught: self.rec.stream(session(), lambda _: None)
            self.assertIn(hint, str(caught.exception))
            self.assertIn(str(code), str(caught.exception))
            self.assertNotIn('unit-test-placeholder', str(caught.exception))
            self.assertEqual(connect.call_count, 1)

    def test_service_error_classifies_server_failure_not_quota(self):
        for code in (55000000, 55000001, 55000031):
            payload = b'unit-test-placeholder'
            msg = bytes((0x11, 0xf0, 0, 0)) + struct.pack('>II', code, len(payload)) + payload
            for frame in (msg, response(raw={'code': code, 'message': 'unit-test-placeholder'})):
                with self.assertRaises(Error) as caught: Recognizer._response(frame)
                self.assertIn(str(code), str(caught.exception))
                self.assertNotIn('额度', str(caught.exception))
                self.assertNotIn('unit-test-placeholder', str(caught.exception))

    def test_logid_is_the_only_logged_response_header(self):
        logged = []
        with patch.dict(ns, log=logged.append):
            Recognizer._log_request('request-123', {'x-tt-logid': 'safe-123', 'secret': 'unit-test-placeholder'})
            Recognizer._log_request('request-123', {'x-tt-logid': 'unsafe\nunit-test-placeholder'})
        self.assertIn('safe-123', logged[0])
        self.assertNotIn('unit-test-placeholder', ''.join(logged))

    def test_malformed_responses_fail_safely(self):
        for message in (b'', b'badframe', response(final=True, raw={}),
                        response(final=True, raw={'result': {'text': 42}}),
                        response(raw={'code': 'unit-test-placeholder'}),
                        response('ok', final=True)[:-1],
                        bytes((0x11, 0xf0, 0, 0)) + struct.pack('>II', 55000000, 99)):
            with self.subTest(message=message[:12]):
                with self.assertRaises(Error): Recognizer._response(message)

    def test_oversized_compressed_payload_rejected(self):
        with self.assertRaises(Error):
            Recognizer._response(response('a' * (1024*1024), final=True))


if __name__ == '__main__':
    unittest.main()
