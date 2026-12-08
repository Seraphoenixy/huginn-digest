"""通过回环接口管理本地 ASR 子进程和转写请求。"""

import base64
import os
import re
import secrets
import socket
import subprocess
import threading
import time
import wave
from collections import deque
from contextlib import contextmanager

import requests

from config import LOCAL_ASR_MODEL
from integration.media import system_media_env
from integration.runtime_log import log


_ASR_PREFIX_RE = re.compile(r'^\s*language\s+[A-Za-z-]+\s*(?:<asr_text>\s*)?', re.IGNORECASE)
_ASR_TAG_RE = re.compile(r'</?asr_text>', re.IGNORECASE)
ASR_AUDIO_TOKENS_PER_SECOND = 13.2
ASR_PROMPT_OVERHEAD_TOKENS = 64
ASR_NEED_TOKENS_PER_MINUTE = 300
ASR_CONTEXT_RESERVE_TOKENS = 256
ASR_PROMPT = 'Transcribe the audio.'


class LocalASRError(RuntimeError):
    """消息由固定阶段和状态构成，可写入任务事件。"""


class LocalASRRequestError(LocalASRError):
    pass


def clean_asr_text(text):
    """移除 Qwen3-ASR 的语言前缀和转写标签。"""
    if not text:
        return text
    return _ASR_TAG_RE.sub('', _ASR_PREFIX_RE.sub('', text)).strip()


def asr_prompt_tokens(segment_seconds):
    return int(ASR_AUDIO_TOKENS_PER_SECOND * max(0.0, segment_seconds)) + ASR_PROMPT_OVERHEAD_TOKENS


def asr_max_new_tokens(context_size, segment_seconds):
    return max(0, int(context_size) - asr_prompt_tokens(segment_seconds) - ASR_CONTEXT_RESERVE_TOKENS)


def asr_safe_segment_seconds(context_size, need_tokens):
    return int(max(0, int(context_size) - ASR_CONTEXT_RESERVE_TOKENS - int(need_tokens))
               / ASR_AUDIO_TOKENS_PER_SECOND)


def wav_seconds(path):
    try:
        with wave.open(str(path), 'rb') as audio:
            rate = audio.getframerate()
            return audio.getnframes() / float(rate) if rate else 0.0
    except (OSError, EOFError, wave.Error):
        return 0.0


class LocalASRServer:
    def __init__(self, config):
        self.config = config
        self._lock = threading.Lock()
        self._process = None
        self._timer = None
        self._url = ''
        self._token = ''
        self._log_lines = deque(maxlen=200)
        self._log_thread = None

    @contextmanager
    def use(self):
        # 同一批分片持有进程，空闲计时只在整批结束后开始。
        with self._lock, requests.Session() as session:
            self._cancel_timer()
            session.trust_env = False
            try:
                self._start(session)
                session.headers['Authorization'] = 'Bearer ' + self._token
                yield session
            except LocalASRRequestError:
                self._stop('请求异常')
                raise
            finally:
                if self._process is not None:
                    timer = threading.Timer(self.config.idle_seconds, self._on_idle)
                    timer.daemon = True
                    self._timer = timer
                    timer.start()

    def _start(self, session):
        if self._process is not None and self._process.poll() is None:
            return
        self._stop('进程已退出')
        missing = self.config.missing_files()
        if missing:
            raise LocalASRError('本地 ASR 缺少' + '、'.join(missing))
        c = self.config
        try:
            with socket.socket() as sock:
                sock.bind(('127.0.0.1', 0))
                port = sock.getsockname()[1]
            self._token = secrets.token_urlsafe(32)
            self._url = f'http://127.0.0.1:{port}'
            self._log_lines.clear()
            args = [
                str(c.executable), '--host', '127.0.0.1', '--port', str(port),
                '--model', str(c.model_file), '--mmproj', str(c.mmproj_file),
                '--alias', LOCAL_ASR_MODEL, '--api-key', self._token,
                '--ctx-size', str(c.context_size), '--parallel', '1', '--threads', str(c.threads),
                '--threads-batch', str(c.threads), '--n-gpu-layers', '0', '--no-mmproj-offload',
                '--no-webui',
            ]
            # 外置原生程序使用系统库，仅继承运行所需的系统变量。
            system_env = system_media_env()
            env = {key: value for key, value in system_env.items() if key.upper() in {
                'PATH', 'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP', 'TMPDIR',
                'LD_LIBRARY_PATH', 'LANG', 'LC_ALL',
            }}
            self._process = subprocess.Popen(
                args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                cwd=c.executable.parent, env=env,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
            )
            self._log_thread = threading.Thread(
                target=self._pump_output, args=(self._process.stdout,), daemon=True,
            )
            self._log_thread.start()
        except OSError:
            raise LocalASRError('本地 ASR 启动失败，请检查运行时权限和动态库') from None

        started = time.monotonic()
        log('本地 ASR：启动子进程并加载模型')
        session.headers['Authorization'] = 'Bearer ' + self._token
        try:
            while (remaining := c.startup_timeout - (time.monotonic() - started)) > 0:
                code = self._process.poll()
                if code is not None:
                    tail = self._log_tail()
                    if tail:
                        log(f'本地 ASR：加载阶段日志\n{tail}')
                    raise LocalASRError(f'本地 ASR 在加载阶段退出（退出码 {code}）')
                try:
                    with session.get(self._url + '/v1/models', timeout=min(1, remaining),
                                     allow_redirects=False) as response:
                        if response.status_code == 200:
                            models = response.json().get('data', [])
                            if any(item.get('id') == LOCAL_ASR_MODEL for item in models):
                                log(f'本地 ASR：模型就绪，加载耗时 {time.monotonic()-started:.1f} 秒')
                                return
                except (requests.RequestException, ValueError, AttributeError, TypeError):
                    pass
                time.sleep(min(0.2, remaining))
            raise LocalASRError('本地 ASR 模型加载超时')
        except BaseException:
            self._stop('加载失败')
            raise

    def _pump_output(self, stream):
        try:
            for raw_line in iter(stream.readline, b''):
                line = raw_line.decode('utf-8', errors='replace').rstrip()
                if line:
                    self._log_lines.append(line)
        except (OSError, ValueError):
            return

    def _log_tail(self, count=12):
        lines = list(self._log_lines)[-count:]
        text = '\n'.join(lines)
        if self._token:
            text = text.replace(self._token, '<redacted>')
        return text[-4000:]

    def transcribe(self, session, path, timeout):
        try:
            seconds = wav_seconds(path)
            room = (
                asr_max_new_tokens(self.config.context_size, seconds)
                if seconds > 0 else self.config.context_size // 2
            )
            if room <= 0:
                raise LocalASRRequestError('本地 ASR 分片超过上下文预算')
            with path.open('rb') as audio:
                payload = {
                    'model': LOCAL_ASR_MODEL,
                    'messages': [{
                        'role': 'user',
                        'content': [
                            {'type': 'text', 'text': ASR_PROMPT},
                            {'type': 'input_audio', 'input_audio': {
                                'data': base64.b64encode(audio.read()).decode('ascii'),
                                'format': 'wav',
                            }},
                        ],
                    }],
                    'temperature': 0,
                    'max_tokens': room,
                    'stream': False,
                }
            with session.post(
                self._url + '/v1/chat/completions', json=payload,
                timeout=(2, timeout), allow_redirects=False,
            ) as response:
                if response.status_code != 200:
                    raise LocalASRRequestError(f'本地 ASR 转写失败（HTTP {response.status_code}）')
                result = response.json()
        except requests.Timeout:
            raise LocalASRRequestError('本地 ASR 分片转写超时') from None
        except ValueError:
            raise LocalASRRequestError('本地 ASR 返回无效 JSON') from None
        except requests.RequestException:
            raise LocalASRRequestError('本地 ASR 转写连接中断') from None
        except OSError:
            raise LocalASRError('本地 ASR 无法读取音频分片') from None
        try:
            choice = result['choices'][0]
            text = choice['message']['content']
        except (KeyError, IndexError, TypeError):
            raise LocalASRRequestError('本地 ASR 响应格式异常') from None
        if choice.get('finish_reason') == 'length':
            raise LocalASRRequestError('本地 ASR 输出达到上下文额度，请缩短分片')
        if not isinstance(text, str):
            raise LocalASRRequestError('本地 ASR 响应缺少转写文本')
        return clean_asr_text(text)

    def _on_idle(self):
        with self._lock:
            if self._timer is threading.current_thread():
                self._timer = None
                self._stop('空闲超时')

    def _cancel_timer(self):
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _stop(self, reason):
        process = self._process
        if process is None:
            return
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        if self._log_thread is not None:
            self._log_thread.join(timeout=2)
            self._log_thread = None
        self._process = None
        self._url = ''
        self._token = ''
        log(f'本地 ASR：子进程已退出（{reason}）')

    def close(self):
        with self._lock:
            self._cancel_timer()
            self._stop('应用关闭')
