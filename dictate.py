#!/usr/bin/env python3
"""长按左 Alt 听写，悬浮窗显示预览，松开后输入最终文字。

DICTATE_MODE=cloud 使用火山引擎流式 API；local 使用本地 SenseVoice 重识别预览。
"""
import fcntl
import gzip
import io
import json
import stat
import struct
import uuid
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import websocket


HERE = Path(__file__).resolve().parent
CONFIG_FILE = Path.home() / ".config/voice-dictation/volcengine.json"


SAMPLE_RATE = 16000
HOLD_THRESHOLD = 0.25    # 按住超过这么久才算听写，短按 Alt 照常给其他程序用
PREROLL = 0.3            # 按下前保留的音频，避免吞掉第一个字
MAX_SECONDS = 60        # 超时整段取消，避免无界录音或意外计费
REQUEST_TIMEOUT = 30
MAX_RESPONSE = 1024 * 1024
PUNCT = " .,?!。，、？！；：…"
# 指定麦克风：PulseAudio 录音源名称里包含的字符串（pactl list sources short 查看）。
# 不设置时自动守护第一个 USB 麦克风。
MIC_MATCH = os.environ.get("DICTATE_MIC", "")
MIC_CHECK_INTERVAL = 2.0  # 每隔多久检查一次麦克风连接（秒）


def log(*args):
    print(time.strftime("%H:%M:%S"), *args, file=sys.stderr, flush=True)


class RecognitionError(Exception):
    """只包含可显示给用户的错误，不带服务端正文或密钥。"""


class Recognizer:
    mode = "cloud"
    ENDPOINT = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async"

    def __init__(self, config=CONFIG_FILE):
        try:
            fd = os.open(config, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd) as f:
                info = os.fstat(f.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                    raise RecognitionError("凭据文件必须属于当前用户且权限为 600")
                raw = f.read(8193)
                if len(raw) > 8192:
                    raise ValueError()
                data = json.loads(raw)
        except (OSError, ValueError):
            raise RecognitionError("请配置 ~/.config/voice-dictation/volcengine.json（参见 README）") from None
        key = data.get("api_key") if isinstance(data, dict) else None
        if not isinstance(key, str) or not key or key != key.strip() or not key.isascii() or any(ord(c) < 33 for c in key):
            raise RecognitionError("配置中需要有效的 api_key，请在本机编辑凭据文件")
        self.api_key = key

    @staticmethod
    def _service_error(code):
        hints = {
            45000001: "语音识别参数无效，请检查客户端配置",
            45000002: "未收到有效音频，请重新录音",
            45000081: "音频上传超时，请检查网络后重新录音",
            45000091: "语音识别会话已结束，请重新录音",
            45000151: "语音服务不支持当前音频格式",
            55000031: "火山语音服务繁忙，请稍后重新录音",
            55001010: "火山语音处理超时，请稍后重新录音",
        }
        hint = hints.get(code)
        if hint is None:
            hint = ("火山语音服务暂时异常，请稍后重新录音" if 55000000 <= code < 56000000
                    else "语音服务返回错误，请查看日志后重试")
        return RecognitionError(f"{hint}（错误码 {code}）")

    @staticmethod
    def _log_request(request_id, headers):
        # 只记录可追踪的标识，服务端正文和其他响应头可能包含敏感信息。
        logid = (headers or {}).get("x-tt-logid", "")
        if not isinstance(logid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", logid):
            logid = "未返回"
        log(f"云端请求 request_id={request_id} logid={logid}")

    @staticmethod
    def _packet(kind, payload, final=False):
        payload = gzip.compress(payload)
        header = bytes((0x11, (kind << 4) | (2 if final else 0),
                        0x11 if kind == 1 else 0x01, 0))
        return header + struct.pack(">I", len(payload)) + payload

    @staticmethod
    def _response(message):
        if not isinstance(message, bytes) or not 8 <= len(message) <= MAX_RESPONSE:
            raise RecognitionError("语音服务返回了无效消息")
        size = (message[0] & 15) * 4
        kind, flags = message[1] >> 4, message[1] & 15
        encoding, compression = message[2] >> 4, message[2] & 15
        if message[0] >> 4 != 1 or size < 4 or size > len(message) - 4:
            raise RecognitionError("语音服务协议版本或消息长度无效")
        if kind == 15:
            if len(message) < size + 8:
                raise RecognitionError("语音服务错误消息不完整")
            code, length = struct.unpack_from(">II", message, size)
            if len(message) - size - 8 != length:
                raise RecognitionError("语音服务错误消息长度不匹配")
            raise Recognizer._service_error(code)
        if kind != 9 or flags not in (0, 1, 2, 3) or encoding != 1 or compression not in (0, 1):
            raise RecognitionError("语音服务返回了不支持的消息格式")
        offset = size + (4 if flags & 1 else 0)
        if len(message) < offset + 4:
            raise RecognitionError("语音服务消息不完整")
        length = struct.unpack_from(">I", message, offset)[0]
        payload = message[offset + 4:]
        if len(payload) != length:
            raise RecognitionError("语音服务消息长度不匹配")
        try:
            if compression:
                with gzip.GzipFile(fileobj=io.BytesIO(payload)) as f:
                    payload = f.read(MAX_RESPONSE + 1)
            if len(payload) > MAX_RESPONSE:
                raise ValueError()
            data = json.loads(payload)
            if not isinstance(data, dict):
                raise ValueError()
            code = data.get("code", 20000000)
            if type(code) is not int or not 0 <= code <= 0xffffffff:
                raise ValueError()
            if code != 20000000:
                raise Recognizer._service_error(code)
            if flags & 2 and (not isinstance(data.get("result"), dict) or "text" not in data["result"]):
                raise ValueError()
            result = data.get("result", {})
            text = result.get("text", "") if isinstance(result, dict) else None
            if not isinstance(text, str) or len(text) > 65536:
                raise ValueError()
        except (ValueError, OSError, EOFError):
            raise RecognitionError("语音服务返回的识别结果无效") from None
        return bool(flags & 2), text.strip()

    def stream(self, sess, preview):
        request = {"user": {"uid": "voice-dictation"},
                   "audio": {"format": "pcm", "codec": "raw", "rate": SAMPLE_RATE,
                             "bits": 16, "channel": 1, "language": "zh-CN"},
                   "request": {"model_name": "bigmodel", "enable_itn": True,
                               "enable_punc": True, "result_type": "full"}}
        ws, receiver = None, None
        request_id = str(uuid.uuid4())
        done = threading.Event()
        state = SimpleNamespace(text="", error=None, sent_final=False)

        def check_deadline():
            now = time.monotonic()
            if sess.deadline is not None and now >= sess.deadline:
                raise RecognitionError("云端转写超时，请检查网络后重新录音")
            if not sess.stopped.is_set() and now - sess.started >= MAX_SECONDS:
                raise RecognitionError("录音超过 60 秒，已取消；请分段听写")

        def receive():
            try:
                while not done.is_set() and not sess.cancelled:
                    try:
                        message = ws.recv()
                    except websocket.WebSocketTimeoutException:
                        continue  # async 仅在结果变化时推送，静音期间没有响应是正常的。
                    final, text = self._response(message)
                    if final:
                        if not state.sent_final:
                            raise RecognitionError("语音服务提前结束，未输入不完整文字")
                        state.text = text
                        done.set()
                        return
                    if text and not sess.stopped.is_set():
                        preview(text)
            except Exception as e:
                state.error = e
                done.set()

        try:
            if sess.cancelled:
                return ""
            # 固定官方 TLS 地址，禁止重定向；连接和收发均不占用录音回调。
            ws = websocket.create_connection(self.ENDPOINT, timeout=min(5, REQUEST_TIMEOUT),
                redirect_limit=0, enable_multithread=True,
                header={"X-Api-Key": self.api_key,
                        "X-Api-Resource-Id": "volc.seedasr.sauc.duration",
                        "X-Api-Request-Id": request_id, "X-Api-Sequence": "-1"})
            self._log_request(request_id, ws.getheaders())
            if sess.cancelled:
                return ""
            if ws.getstatus() != 101:
                raise RecognitionError("语音服务握手失败，请检查网络和接口地址")
            # socket timeout 为收发线程共享；固定短超时，最终结果预算另行检查。
            ws.settimeout(1)
            ws.send_binary(self._packet(1, json.dumps(request).encode()))
            receiver = threading.Thread(target=receive, daemon=True)
            receiver.start()
            pending = bytearray()
            samples = 0
            chunk_bytes = SAMPLE_RATE * 2 // 5  # 200ms；保留末包，在松手时发送负包。
            while not done.is_set() and not sess.cancelled:
                check_deadline()
                try:
                    block = sess.audio.get(timeout=0.1)
                except queue.Empty:
                    if sess.stopped.is_set():
                        break
                    continue
                samples += len(block)
                if (block.ndim != 1 or samples > SAMPLE_RATE * MAX_SECONDS
                        or not np.isfinite(block).all()):
                    raise RecognitionError("录音无效或超过 60 秒，请重新录音")
                pending.extend((np.clip(block, -1, 1) * 32767).astype("<i2").tobytes())
                while len(pending) > chunk_bytes and not done.is_set() and not sess.cancelled:
                    ws.send_binary(self._packet(2, bytes(pending[:chunk_bytes])))
                    del pending[:chunk_bytes]
                if sess.stopped.is_set() and sess.audio.empty():
                    break
            if sess.cancelled:
                return ""
            if not done.is_set():
                check_deadline()
                state.sent_final = True
                ws.send_binary(self._packet(2, bytes(pending), final=True))
                while not done.wait(0.1):
                    if sess.cancelled:
                        return ""
                    check_deadline()
            if state.error is not None:
                raise state.error
            return state.text if state.text.strip(PUNCT) else ""
        except RecognitionError:
            raise
        except websocket.WebSocketBadStatusException as e:
            self._log_request(request_id, e.resp_headers)
            if e.status_code in (401, 403):
                hint = "语音服务鉴权或授权失败，请检查 API Key、服务开通和额度"
            elif e.status_code == 429:
                hint = "语音请求受限，请稍后再试并检查并发额度"
            elif 500 <= e.status_code < 600:
                hint = "火山语音服务暂时不可用，请稍后重新录音"
            else:
                hint = "语音服务握手失败，请检查网络和接口地址"
            raise RecognitionError(f"{hint}（HTTP {e.status_code}）") from None
        except websocket.WebSocketTimeoutException:
            raise RecognitionError("云端转写超时，请检查网络后重新录音") from None
        except (OSError, websocket.WebSocketException):
            raise RecognitionError("云端连接失败或中断，请检查网络后重新录音") from None
        finally:
            done.set()
            # close() 也会读取关闭握手，必须先停掉唯一的接收线程。
            if receiver is not None:
                receiver.join(timeout=2)
                if receiver.is_alive():
                    ws.abort()
                    receiver.join(timeout=2)
                if receiver.is_alive():
                    ws.shutdown()
                    raise RecognitionError("云端连接未能正常结束，请重启听写服务")
            if ws is not None:
                try:
                    ws.close(timeout=1)
                except (OSError, websocket.WebSocketException):
                    pass


class LocalRecognizer:
    mode = "local"

    def __init__(self, model_dir=None):
        model_dir = Path(model_dir) if model_dir is not None else HERE / "models/sense-voice"
        model, tokens = model_dir / "model.int8.onnx", model_dir / "tokens.txt"
        if not model.is_file() or not tokens.is_file():
            raise RecognitionError("缺少本地模型，请先运行 ./download_model.sh")
        try:
            import sherpa_onnx
        except (ImportError, OSError):
            raise RecognitionError("缺少本地推理依赖，请安装 requirements-local.txt") from None
        try:
            self.r = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=str(model), tokens=str(tokens), num_threads=4,
                language="zh", use_itn=True)
        except Exception:
            raise RecognitionError("本地模型加载失败，请检查依赖并重新下载模型") from None

    def _decode(self, audio):
        if len(audio) < SAMPLE_RATE * 0.2:
            return ""
        stream = self.r.create_stream()
        stream.accept_waveform(SAMPLE_RATE, audio)
        self.r.decode_stream(stream)
        text = stream.result.text.strip()
        return text if text.strip(PUNCT) else ""

    def stream(self, sess, preview):
        chunks, samples, frozen = [], 0, ""
        next_preview = time.monotonic() + 0.35

        def check_deadline():
            now = time.monotonic()
            if sess.deadline is not None and now >= sess.deadline:
                raise RecognitionError("本地转写超时，请分段听写")
            if not sess.stopped.is_set() and now - sess.started >= MAX_SECONDS:
                raise RecognitionError("录音超过 60 秒，已取消；请分段听写")

        while not sess.cancelled:
            check_deadline()
            try:
                block = sess.audio.get(timeout=0.1)
            except queue.Empty:
                if sess.stopped.is_set():
                    break
                continue
            samples += len(block)
            if (block.ndim != 1 or samples > SAMPLE_RATE * MAX_SECONDS
                    or not np.isfinite(block).all()):
                raise RecognitionError("录音无效或超过 60 秒，请重新录音")
            chunks.append(block)
            if sess.stopped.is_set() and sess.audio.empty():
                break
            if not sess.stopped.is_set() and time.monotonic() >= next_preview:
                audio = np.concatenate(chunks)
                # SenseVoice 为非流式模型；冻结前段，预览只重算尚未冻结的尾段。
                if len(audio) >= SAMPLE_RATE * 12:
                    cut = find_quiet_cut(audio)
                    if cut is None and len(audio) >= SAMPLE_RATE * 25:
                        cut = len(audio) - SAMPLE_RATE
                    if cut is not None:
                        frozen += self._decode(audio[:cut])
                        audio = audio[cut:]
                        chunks = [audio]
                text = frozen + self._decode(audio)
                check_deadline()
                if not sess.cancelled and not sess.stopped.is_set():
                    preview(text)
                next_preview = time.monotonic() + 0.35
        if sess.cancelled:
            return ""
        check_deadline()
        audio = np.concatenate(chunks) if chunks else np.empty(0, dtype=np.float32)
        text = frozen + self._decode(audio)
        check_deadline()
        return "" if sess.cancelled else text


def find_quiet_cut(audio):
    """在音频后半段找低能量 200ms 窗口，供本地长句预览切段。"""
    win = int(SAMPLE_RATE * 0.2)
    n = len(audio) // win
    if n < 4:
        return None
    frames = audio[:n * win].reshape(n, win)
    energy = np.sqrt((frames ** 2).mean(axis=1))
    lo = n // 2
    i = lo + int(np.argmin(energy[lo:-1]))
    if energy[i] > 0.25 * np.median(energy):
        return None
    return i * win + win // 2


def get_recognizer():
    mode = os.environ.get("DICTATE_MODE", "cloud")
    if mode == "cloud":
        return Recognizer()
    if mode == "local":
        return LocalRecognizer()
    raise RecognitionError("DICTATE_MODE 必须为 cloud 或 local，不会自动回退")


# 配置检查在桌面/麦克风依赖导入前结束，可在无 DISPLAY 的终端执行。
if __name__ == "__main__" and "--check-config" in sys.argv:
    try:
        rec = get_recognizer()
    except RecognitionError as e:
        log(str(e))
        sys.exit(78)
    log(f"{rec.mode} 模式配置检查通过（未联网、未录音）")
    sys.exit(0)

from pynput import keyboard
from PySide6.QtCore import QEasingCurve, QMimeData, QPropertyAnimation, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QCursor, QFont, QFontMetrics, QGuiApplication, QPainter
from PySide6.QtWidgets import QApplication, QGraphicsDropShadowEffect, QHBoxLayout, QLabel, QWidget

# 没有 root 装不了 libportaudio2 时，install.sh 会把它解压到 .local/；系统有就不会走到这里
_LOCAL_PA = HERE / ".local/usr/lib/x86_64-linux-gnu/libportaudio.so.2"
if _LOCAL_PA.exists():
    import ctypes.util
    _find = ctypes.util.find_library
    ctypes.util.find_library = lambda n: _find(n) or (str(_LOCAL_PA) if n == "portaudio" else None)
import sounddevice as sd  # noqa: E402

def active_window():
    try:
        result = subprocess.run(["xdotool", "getactivewindow"], capture_output=True,
                                text=True, timeout=1)
        return result.stdout.strip() if result.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def pactl(*args):
    """运行 pactl，成功返回标准输出，失败返回 None。固定 C locale 方便解析。"""
    try:
        r = subprocess.run(["pactl", *args], capture_output=True, text=True, timeout=5,
                           env={**os.environ, "LC_ALL": "C"})
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 else None


def _blocks(text, header):
    """按 'Card #3' 这类标题把 pactl list 的输出切块，返回 [(序号, 块文本)]。"""
    parts = re.split(rf"^{header} #(\d+)$", text, flags=re.M)
    return [(int(parts[i]), parts[i + 1]) for i in range(1, len(parts) - 1, 2)]


PROFILE_RE = re.compile(r"^\t\t(\S+): .*\(sinks: \d+, sources: (\d+), "
                        r"priority: (\d+), available: (\w+)\)$", re.M)


def parse_cards(text):
    cards = []
    for _, body in _blocks(text, "Card"):
        name = re.search(r"^\tName: (.+)$", body, re.M)
        active = re.search(r"^\tActive Profile: (.+)$", body, re.M)
        if not name:
            continue
        profiles = [dict(name=m[1], sources=int(m[2]), priority=int(m[3]), available=m[4] == "yes")
                    for m in PROFILE_RE.finditer(body)]
        cards.append(dict(name=name[1], active=active[1] if active else None, profiles=profiles))
    return cards


def input_profile_to_restore(card):
    """声卡当前配置没有录音源时（初始化失败退成 off 等），返回应切换到的录音配置。"""
    by_name = {p["name"]: p for p in card["profiles"]}
    current = by_name.get(card["active"])
    if current and current["sources"] > 0:
        return None
    usable = [p for p in card["profiles"] if p["sources"] > 0 and p["available"]]
    return max(usable, key=lambda p: p["priority"])["name"] if usable else None


def parse_sources(text):
    """pactl list sources short -> {名称: 序号}"""
    out = {}
    for line in text.splitlines():
        cols = line.split("\t")
        if len(cols) >= 2 and cols[0].isdigit():
            out[cols[1]] = int(cols[0])
    return out


def parse_source_outputs(text):
    outs = []
    for index, body in _blocks(text, "Source Output"):
        src = re.search(r"^\tSource: (\d+)$", body, re.M)
        pid = re.search(r'^\t\tapplication\.process\.id = "(\d+)"$', body, re.M)
        if src:
            outs.append(dict(index=index, source=int(src[1]), pid=int(pid[1]) if pid else None))
    return outs


class MicKeeper:
    """守护麦克风连接。

    显示器自带的摄像头麦克风会随显示器断电消失。PulseAudio 会把录音流挪到别的源
    （常常是扬声器回环 *.monitor），麦克风回来后也不一定挪回去；设备刚上电时
    PulseAudio 还可能初始化失败，把声卡留在没有录音源的配置上。这里定期检查：
    把声卡切回录音配置，把本进程的录音流挪回目标麦克风，麦克风不在时标记 ok=False。
    """

    def __init__(self, match="", pid=None, run=pactl, log=print):
        self.explicit = bool(match)
        self.match = match or "usb-"
        self.pid = pid if pid is not None else os.getpid()
        self.run = run
        self.log = log
        self.armed = self.explicit  # 自动模式下，见过目标麦克风后才开始守护
        self.ok = True
        self.target = None

    def _is_mic(self, name):
        return self.match in name and not name.endswith(".monitor")

    def check(self):
        for card in parse_cards(self.run("list", "cards") or ""):
            if self.match not in card["name"]:
                continue
            profile = input_profile_to_restore(card)
            if profile and self.run("set-card-profile", card["name"], profile) is not None:
                self.log(f"声卡 {card['name']} 配置 {card['active']} -> {profile}")

        sources = parse_sources(self.run("list", "sources", "short") or "")
        mics = sorted(n for n in sources if self._is_mic(n))
        if not mics:
            self._set_ok(not self.armed, None)
            return
        self.armed = True
        target = self.target if self.target in mics else mics[0]
        outs = [o for o in parse_source_outputs(self.run("list", "source-outputs") or "")
                if o["pid"] == self.pid]
        ok = True
        for o in outs:
            if o["source"] == sources[target]:
                continue
            if self.run("move-source-output", str(o["index"]), target) is not None:
                self.log(f"录音流切回 {target}")
            else:
                ok = False
        self._set_ok(ok, target)

    def _set_ok(self, ok, target):
        if ok and (not self.ok or target != self.target) and target:
            self.log(f"麦克风可用：{target}")
        elif not ok and self.ok:
            self.log("麦克风断开，等待重新连接")
        self.ok, self.target = ok, target


class Dictation:
    def __init__(self, ui_queue):
        self.ui = ui_queue
        self.rec = get_recognizer()
        self.lock = threading.Lock()
        self.recording = False
        self.busy = False
        self.sess = None
        self.preroll = []       # 未录音时的环形缓冲
        self.level = 0.0        # 当前音量 0~1，给悬浮窗的波形用
        self.mic = MicKeeper(MIC_MATCH, log=log) if shutil.which("pactl") else None
        if self.mic is None:
            log("没有 pactl，不守护麦克风连接")
        self.stream = None
        self._open_stream()
        if self.mic:
            threading.Thread(target=self._watch_mic, daemon=True).start()

    @property
    def mic_ok(self):
        return self.mic is None or self.mic.ok

    def _open_stream(self):
        self.stream = sd.InputStream(
            samplerate=SAMPLE_RATE, channels=1, dtype="float32",
            blocksize=int(SAMPLE_RATE * 0.05), callback=self._on_audio)
        self.stream.start()

    def _watch_mic(self):
        while True:
            try:
                self.mic.check()
                if not self.stream.active:  # 录音流本身出错停了，重新打开
                    log("录音流已停止，重新打开")
                    self.stream.close()
                    self._open_stream()
            except Exception as e:
                log(f"检查麦克风出错：{e!r}")
            time.sleep(MIC_CHECK_INTERVAL)

    def _on_audio(self, data, frames, t, status):
        block = data[:, 0].copy()
        if not self.mic_ok:  # 麦克风不在时录到的是别的源（如扬声器回环），丢弃
            block[:] = 0
        db = 20 * np.log10(np.sqrt((block ** 2).mean()) + 1e-9)
        self.level = float(np.clip((db + 50) / 35, 0, 1))
        with self.lock:
            if self.recording:
                error = None
                if self.sess.samples + len(block) > SAMPLE_RATE * MAX_SECONDS:
                    error = "录音超过 60 秒，已取消；请分段听写"
                else:
                    try:
                        self.sess.audio.put_nowait(block)
                        self.sess.samples += len(block)
                    except queue.Full:
                        error = "转写处理跟不上录音，已取消；请稍后重试"
                if error:
                    self.recording = False
                    self.sess.cancelled = True
                    self.sess.stopped.set()
                    self.ui.put(("error", error))
            else:
                self.preroll.append(block)
                keep = int(PREROLL / 0.05)
                if len(self.preroll) > keep:
                    del self.preroll[:-keep]

    def start(self):
        window = active_window()
        with self.lock:
            if self.busy:
                self.ui.put(("error", "上次转写尚未结束，请等待结果后再录音"))
                return
            if self.sess is not None:
                self.sess.cancelled = True
            sess = SimpleNamespace(cancelled=False, window=window, audio=queue.Queue(maxsize=100),
                                   stopped=threading.Event(), deadline=None, started=time.monotonic(),
                                   samples=sum(len(b) for b in self.preroll))
            for block in self.preroll:
                sess.audio.put_nowait(block)
            self.sess = sess
            self.recording = self.busy = True
            self.preroll = []
            self.ui.put(("show", ""))
        threading.Thread(target=self._finalize, args=(sess,), daemon=True).start()

    def result_valid(self, sess):
        with self.lock:
            return self.sess is sess and not sess.cancelled

    def preview_valid(self, sess):
        with self.lock:
            return self.sess is sess and not sess.cancelled and self.recording

    def stop(self, commit=True):
        with self.lock:
            if not self.recording:
                return
            self.recording = False
            sess = self.sess
            sess.deadline = time.monotonic() + REQUEST_TIMEOUT
            sess.stopped.set()
            if not commit:
                sess.cancelled = True
                self.ui.put(("hide", None))
                return
            self.ui.put(("show", "正在完成转写…"))

    def _preview(self, sess, text):
        with self.lock:
            if self.sess is sess and not sess.cancelled and self.recording:
                self.ui.put(("preview", (sess, text)))

    def _finalize(self, sess):
        try:
            text = self.rec.stream(sess, lambda text: self._preview(sess, text))
            log(f"{sess.samples/SAMPLE_RATE:.1f}s 音频, 听写会话 {time.monotonic()-sess.started:.2f}s, {len(text)} 字")
            with self.lock:
                if self.sess is sess and not sess.cancelled:
                    self.ui.put(("result", (sess, text)))
        except RecognitionError as e:
            log(str(e))
            with self.lock:
                if self.sess is sess and not sess.cancelled:
                    self.recording = False
                    sess.cancelled = True
                    sess.stopped.set()
                    self.ui.put(("error", str(e)))
        except Exception:
            log("转写失败：内部错误（未记录敏感异常内容）")
            with self.lock:
                if self.sess is sess and not sess.cancelled:
                    self.recording = False
                    sess.cancelled = True
                    sess.stopped.set()
                    self.ui.put(("error", "转写失败，请检查配置和日志后重试"))
        finally:
            with self.lock:
                if self.sess is sess:
                    self.busy = False


# 这些窗口里粘贴快捷键是 Ctrl+Shift+V（VS Code 内置终端认 Ctrl+V，不在此列）
TERMINAL_CLASSES = ("terminal", "terminator", "tilix", "konsole", "alacritty",
                    "kitty", "xterm", "urxvt", "wezterm")


def paste_keys():
    wid = subprocess.run(["xdotool", "getactivewindow"],
                         capture_output=True, text=True).stdout.strip()
    if not wid:
        return "ctrl+v"
    cls = subprocess.run(["xprop", "-id", wid, "WM_CLASS"],
                         capture_output=True, text=True).stdout.lower()
    return "ctrl+shift+v" if any(c in cls for c in TERMINAL_CLASSES) else "ctrl+v"


class HotkeyListener:
    """长按左 Alt 触发；按住期间若按了别的键（Alt+Tab 等），视为普通快捷键，不录音。"""

    def __init__(self, dictation):
        self.d = dictation
        self.alt_down = False
        self.active = False
        self.combo = False
        self.timer = None
        self.lock = threading.RLock()
        self.generation = 0

    def on_press(self, key):
        with self.lock:
            self._on_press(key)

    def _on_press(self, key):
        if self._is_injected(key):
            return
        if key == keyboard.Key.alt_l:
            if self.alt_down:   # 自动重复
                return
            self.alt_down = True
            self.combo = False
            self.generation += 1
            self.timer = threading.Timer(HOLD_THRESHOLD, self._activate,
                                         args=(self.generation,))
            self.timer.start()
        elif self.alt_down:
            self.combo = True
            if self.timer:
                self.timer.cancel()
            if self.active:     # 录音中按了别的键：取消本次听写
                self.active = False
                self.d.stop(commit=False)

    @staticmethod
    def _is_injected(key):
        # _break_alt_tap 注入的 F20 没有键位映射，xdotool 临时借键码发出，pynput 看到的是 vk=0
        return isinstance(key, keyboard.KeyCode) and not key.vk and not key.char

    def _activate(self, generation):
        with self.lock:
            if generation != self.generation or not self.alt_down or self.combo:
                return
        self._break_alt_tap()
        # 注入期间可能已经松键；重新校验，并把启动与停止串行化。
        with self.lock:
            if generation != self.generation or not self.alt_down or self.combo:
                return
            self.d.start()
            self.active = True

    def _break_alt_tap(self):
        # 很多程序（Firefox、GTK 菜单等）在"单独按下再松开 Alt"时会激活菜单栏。
        # 按住期间注入一个无用按键，让它们认为这是组合键，松开 Alt 时就不弹菜单。
        subprocess.run(["xdotool", "key", "F20"], timeout=1)

    def on_release(self, key):
        with self.lock:
            self._on_release(key)

    def _on_release(self, key):
        if key == keyboard.Key.alt_l:
            self.alt_down = False
            self.generation += 1
            if self.timer:
                self.timer.cancel()
            if self.active:
                self.active = False
                self.d.stop(commit=True)


FONT_FAMILY = "Noto Sans CJK SC"
TEXT_MAX_WIDTH = 560     # 文字区最大宽度，超出换行
TEXT_MAX_LINES = 2       # 最多显示几行，更早的内容从前面截掉


class Waveform(QWidget):
    """随麦克风音量跳动的竖条。"""
    BARS = 5
    SHAPE = (0.45, 0.8, 1.0, 0.8, 0.45)

    def __init__(self, level_fn):
        super().__init__()
        self.level_fn = level_fn
        self.heights = [0.0] * self.BARS
        self.phase = 0.0
        self.setFixedSize(30, 26)
        self.timer = QTimer(self, interval=33, timeout=self._tick)

    def _tick(self):
        self.phase += 0.35
        lv = self.level_fn()
        for i in range(self.BARS):
            wobble = 0.75 + 0.25 * np.sin(self.phase + i * 1.3)
            target = lv * self.SHAPE[i] * wobble
            # 上升快、回落慢，看起来更自然
            k = 0.6 if target > self.heights[i] else 0.18
            self.heights[i] += (target - self.heights[i]) * k
        self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#7aa2ff"))
        bw, gap = 3.0, 3.0
        x0 = (self.width() - (self.BARS * bw + (self.BARS - 1) * gap)) / 2
        for i, h in enumerate(self.heights):
            bh = 4 + h * (self.height() - 4)
            p.drawRoundedRect(QRectF(x0 + i * (bw + gap), (self.height() - bh) / 2, bw, bh), 1.5, 1.5)


class Panel(QWidget):
    """深色半透明圆角胶囊背景。"""

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(QColor(255, 255, 255, 28))
        p.setBrush(QColor(28, 29, 33, 235))
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.drawRoundedRect(r, 22, 22)


class Overlay:
    MARGIN = 24  # 给阴影留的透明边距

    def __init__(self, ui_queue, level_fn, mic_ok_fn=lambda: True, result_valid_fn=lambda s: False,
                 preview_valid_fn=lambda s: False):
        self.q = ui_queue
        self.result_valid_fn = result_valid_fn
        self.preview_valid_fn = preview_valid_fn
        self.mic_ok_fn = mic_ok_fn
        self.app = QApplication.instance() or QApplication(sys.argv)
        self.win = QWidget(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
                           | Qt.WindowDoesNotAcceptFocus | Qt.X11BypassWindowManagerHint)
        self.win.setAttribute(Qt.WA_TranslucentBackground)
        self.win.setAttribute(Qt.WA_ShowWithoutActivating)

        panel = Panel()
        shadow = QGraphicsDropShadowEffect(blurRadius=28, offset=0)
        shadow.setYOffset(6)
        shadow.setColor(QColor(0, 0, 0, 110))
        panel.setGraphicsEffect(shadow)

        self.wave = Waveform(level_fn)
        self.font = QFont(FONT_FAMILY, 13)
        self.label = QLabel()
        self.label.setFont(self.font)
        self.label.setWordWrap(True)
        self.label.setTextFormat(Qt.PlainText)
        self.fm = QFontMetrics(self.font)

        row = QHBoxLayout(panel)
        row.setContentsMargins(16, 11, 22, 11)
        row.setSpacing(12)
        row.addWidget(self.wave, 0, Qt.AlignVCenter)
        row.addWidget(self.label, 1, Qt.AlignVCenter)
        outer = QHBoxLayout(self.win)
        outer.setContentsMargins(self.MARGIN, self.MARGIN, self.MARGIN, self.MARGIN)
        outer.addWidget(panel)

        self.fade = QPropertyAnimation(self.win, b"windowOpacity", duration=140)
        self.fade.setEasingCurve(QEasingCurve.OutCubic)
        self.fade.finished.connect(lambda: self.win.windowOpacity() == 0 and self.win.hide())
        self.dismiss_timer = QTimer(singleShot=True, interval=5000, timeout=self._hide)
        self.timer = QTimer(interval=30, timeout=self._poll)
        self.timer.start()

    def _set_text(self, text):
        if not text:
            hint = "正在聆听…" if self.mic_ok_fn() else "麦克风未连接，等待重新连接…"
            self.label.setStyleSheet("color: rgba(255,255,255,0.55);")
            self.label.setText(hint)
            self.label.setFixedWidth(self.fm.horizontalAdvance(hint) + 2)
            return
        self.label.setStyleSheet("color: #f2f3f5;")
        # 超过 TEXT_MAX_LINES 行就从前面截掉，保留最新说的话
        flags = Qt.TextWordWrap
        def lines(t):
            return self.fm.boundingRect(0, 0, TEXT_MAX_WIDTH, 10000, flags, t).height() // self.fm.lineSpacing()
        if lines(text) > TEXT_MAX_LINES:
            lo, hi = 0, len(text)
            while lo < hi:
                mid = (lo + hi) // 2
                if lines("…" + text[mid:]) > TEXT_MAX_LINES:
                    lo = mid + 1
                else:
                    hi = mid
            text = "…" + text[lo:]
        w = min(self.fm.horizontalAdvance(text) + 2, TEXT_MAX_WIDTH)
        self.label.setFixedWidth(w)
        self.label.setText(text)

    def _show(self, text, transient=False):
        self.dismiss_timer.stop()
        if transient:
            self.dismiss_timer.start()
            self.wave.timer.stop()
        else:
            self.wave.timer.start()
        self._set_text(text)
        self.win.adjustSize()
        self._place()
        if not self.win.isVisible() or self.fade.endValue() == 0:
            self.fade.stop()
            if not self.win.isVisible():
                self.win.setWindowOpacity(0)
                self.win.show()
            self.fade.setStartValue(self.win.windowOpacity())
            self.fade.setEndValue(1.0)
            self.fade.start()

    def _hide(self):
        self.dismiss_timer.stop()
        if not self.win.isVisible():
            return
        self.wave.timer.stop()
        self.fade.stop()
        self.fade.setStartValue(self.win.windowOpacity())
        self.fade.setEndValue(0.0)
        self.fade.start()

    def _place(self):
        screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        g = screen.availableGeometry()
        size = self.win.sizeHint()
        self.win.resize(size)
        self.win.move(g.x() + (g.width() - size.width()) // 2,
                      g.y() + g.height() - size.height() - 70)

    def _poll(self):
        try:
            while True:
                cmd, arg = self.q.get_nowait()
                if cmd == "show":
                    self._show(arg)
                elif cmd == "preview":
                    sess, text = arg
                    if self.preview_valid_fn(sess):
                        self._show(text)
                elif cmd == "hide":
                    self._hide()
                elif cmd == "error":
                    self._show(arg, transient=True)
                elif cmd == "result":
                    sess, text = arg
                    if not self.result_valid_fn(sess):
                        continue
                    if not text:
                        self._show("未识别到语音，请重新录音", transient=True)
                    elif sess.window and active_window() == sess.window:
                        if self._paste(text, sess):
                            self._hide()
                    else:
                        QGuiApplication.clipboard().setText(text)
                        self._show("窗口已切换；识别结果已复制，请手动粘贴", transient=True)
        except queue.Empty:
            pass

    def _paste(self, text, sess):
        if not self.result_valid_fn(sess):
            return
        if not sess.window or active_window() != sess.window:
            QGuiApplication.clipboard().setText(text)
            self._show("窗口已切换；识别结果已复制，请手动粘贴", transient=True)
            return
        # xdotool type 输入中文会丢字乱序，改走剪贴板粘贴，完事后恢复原剪贴板
        cb = QGuiApplication.clipboard()
        old = cb.mimeData()
        old = {f: old.data(f) for f in old.formats()} if old else {}
        cb.setText(text)
        subprocess.run(["xdotool", "key", "--clearmodifiers", paste_keys()])

        def restore():
            if not old or cb.text() != text:
                return
            m = QMimeData()
            for f, data in old.items():
                m.setData(f, data)
            cb.setMimeData(m)
        QTimer.singleShot(500, restore)
        return True

    def run(self):
        self.app.exec()


def main():
    # 单实例：已有一个在运行就直接退出
    lock = open(HERE / ".dictate.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("已经在运行，退出")
        return
    ui_queue = queue.Queue()
    log("初始化听写（按 DICTATE_MODE 选择模式）…")
    try:
        d = Dictation(ui_queue)
    except RecognitionError as e:
        log(str(e))
        log("服务已停止；配置完成后请手动启动（不会自动切换模式）")
        return
    overlay = Overlay(ui_queue, lambda: d.level, lambda: d.mic_ok, d.result_valid, d.preview_valid)
    hk = HotkeyListener(d)
    listener = keyboard.Listener(on_press=hk.on_press, on_release=hk.on_release)
    listener.daemon = True
    listener.start()
    log(f"就绪：{d.rec.mode} 模式；长按左 Alt 说话，松开输入")
    overlay.run()


if __name__ == "__main__":
    main()
