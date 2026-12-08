import subprocess
import tempfile
import time
from integration.runtime_log import log
from integration.media import split_audio
from integration.http.local_asr import (
    ASR_NEED_TOKENS_PER_MINUTE,
    LocalASRError,
    LocalASRServer,
    asr_safe_segment_seconds,
)
from integration.http.siliconflow_asr import transcribe_audio


def create_asr(settings):
    return LocalASR(settings) if settings.local_asr is not None else CloudASR(settings)


class CloudASR:
    def __init__(self, settings):
        self.settings = settings

    def close(self):
        pass

    def transcribe(self, path):
        s = self.settings
        if not s.asr_key:
            raise ValueError('缺少 SILICONFLOW_API_KEY')
        texts = []
        with tempfile.TemporaryDirectory(dir=s.cache_dir) as folder:
            for chunk in split_audio(path, folder, s.get('asr', 'segment_seconds', 600)):
                number=len(texts)+1
                started=time.perf_counter()
                log(f'ASR：开始上传第 {number} 个音频分片，等待云端识别')
                texts.append(transcribe_audio(chunk, api_key=s.asr_key, model=s.get('asr', 'model'),
                                              timeout=s.get('asr', 'timeout', 300), endpoint=s.asr_base_url))
                log(f'ASR：第 {number} 个分片完成，返回 {len(texts[-1])} 字，耗时 {time.perf_counter()-started:.1f} 秒')
        text = '\n'.join(texts)
        if not text.strip():
            raise ValueError('ASR返回空正文')
        return text


class LocalASR:
    def __init__(self, settings):
        self.settings = settings
        self.server = LocalASRServer(settings.local_asr)

    def transcribe(self, path):
        texts = []
        settings = self.settings
        with self.server.use() as session, tempfile.TemporaryDirectory(dir=settings.cache_dir) as folder:
            segment_seconds = settings.local_asr.segment_seconds
            need_tokens = int(ASR_NEED_TOKENS_PER_MINUTE * segment_seconds / 60)
            safe_seconds = asr_safe_segment_seconds(settings.local_asr.context_size, need_tokens)
            if safe_seconds < segment_seconds:
                if safe_seconds < 1:
                    raise LocalASRError('本地 ASR 分片超过上下文预算')
                log(f'本地 ASR：分片 {segment_seconds} 秒超过上下文预算，已收紧到 {safe_seconds} 秒')
                segment_seconds = safe_seconds
            chunks = split_audio(path, folder, segment_seconds)
            try:
                for number, chunk in enumerate(chunks, 1):
                    started = time.perf_counter()
                    log(f'本地 ASR：开始识别第 {number} 个音频分片')
                    text = self.server.transcribe(session, chunk, settings.local_asr.timeout)
                    if text:
                        texts.append(text)
                    else:
                        log(f'本地 ASR：第 {number} 个分片返回空正文')
                    log(f'本地 ASR：第 {number} 个分片完成，返回 {len(text)} 字，耗时 {time.perf_counter()-started:.1f} 秒')
                    chunk.unlink()
            except (OSError, ValueError, subprocess.SubprocessError):
                raise LocalASRError('本地 ASR 音频分片处理失败') from None
        if not texts:
            raise LocalASRError('本地 ASR 返回空正文')
        return '\n'.join(texts)

    def close(self):
        self.server.close()
