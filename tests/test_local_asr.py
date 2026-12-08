import tempfile
import time
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests
from fastapi.testclient import TestClient

from config import LOCAL_ASR_MODEL, ROOT, Settings
from integration.http.local_asr import (
    LocalASRError,
    LocalASRRequestError,
    asr_max_new_tokens,
    asr_safe_segment_seconds,
    clean_asr_text,
)
from interaction.web import create_app
from model.asr import CloudASR, LocalASR, create_asr
from orchestration.service import DailyService


class LocalASRTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.template = (ROOT / 'config.example.toml').read_text(encoding='utf-8')
        self.settings = self.make_settings(self.template.replace('provider = "cloud"', 'provider = "local"'))
        self.asr = LocalASR(self.settings)
        self.addCleanup(self.asr.close)

    def make_settings(self, content):
        config = self.root / 'config.toml'
        config.write_text(content, encoding='utf-8')
        return Settings(config_file=config, data_dir=self.root / 'data',
                        session_secret='x' * 48, secure_cookie=False, asr_key='')

    def install_fixtures(self):
        local = self.settings.local_asr
        for path in (local.executable, local.model_file, local.mmproj_file):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()

    def mock_runtime(self):
        self.install_fixtures()
        process = MagicMock()
        process.poll.return_value = None
        process.stdout.readline.return_value = b''
        spawn = self.enterContext(patch('integration.http.local_asr.subprocess.Popen', return_value=process))
        self.enterContext(patch('integration.http.local_asr.threading.Thread'))
        socket = self.enterContext(patch('integration.http.local_asr.socket.socket'))
        socket.return_value.__enter__.return_value.getsockname.return_value = ('127.0.0.1', 12345)
        session = self.enterContext(patch('integration.http.local_asr.requests.Session')).return_value.__enter__.return_value
        models = session.get.return_value.__enter__.return_value
        models.ok = True
        models.status_code = 200
        models.json.return_value = {'data': [{'id': LOCAL_ASR_MODEL}]}
        transcript = session.post.return_value.__enter__.return_value
        transcript.status_code = 200
        transcript.json.return_value = {
            'choices': [{'message': {'content': 'language Chinese<asr_text>第一段'}, 'finish_reason': 'stop'}],
        }
        timers = self.enterContext(patch('integration.http.local_asr.threading.Timer'))

        def split(_path, folder, seconds):
            self.assertEqual(seconds, 60)
            for index in range(2):
                chunk = Path(folder) / f'{index}.wav'
                chunk.write_bytes(b'fixture')
                yield chunk

        self.enterContext(patch('model.asr.split_audio', side_effect=split))
        self.settings.cache_dir.mkdir(parents=True, exist_ok=True)
        return process, spawn, session, transcript, timers

    def test_config_defaults_to_cloud_and_local_uses_paths_relative_to_config(self):
        legacy = self.make_settings(self.template.replace('provider = "cloud"\n', ''))
        self.assertIsInstance(create_asr(legacy), CloudASR)
        self.assertIsNone(legacy.local_asr)
        local = self.settings.local_asr
        self.assertEqual(local.executable, self.root / 'asr' / 'runtime' / 'llama-server')
        self.assertEqual(local.segment_seconds, 60)
        self.assertEqual(local.context_size, 2048)
        self.assertEqual(local.timeout, 1800)
        self.assertEqual(local.idle_seconds, 60)
        for old, new in (
            ('provider = "cloud"', 'provider = "unknown"'),
            ('segment_seconds = 60', 'segment_seconds = 0'),
            ('context_size = 2048', 'context_size = 1023'),
            ('timeout = 1800', 'timeout = 0'),
            ('threads = 2', 'threads = true'),
            ('idle_seconds = 60', 'idle_seconds = 0'),
        ):
            with self.subTest(new=new), self.assertRaises(ValueError):
                self.make_settings(self.template.replace(old, new).replace('provider = "cloud"', 'provider = "local"'))

    def test_reuses_process_cancels_old_timer_and_reloads_after_idle(self):
        process, spawn, session, transcript, timers = self.mock_runtime()
        first, second = MagicMock(), MagicMock()
        timers.side_effect = [first, second, MagicMock()]
        transcript.json.side_effect = [
            {'choices': [{'message': {'content': 'language Chinese<asr_text>第一段'}, 'finish_reason': 'stop'}]},
            {'choices': [{'message': {'content': ' 第二段 '}, 'finish_reason': 'stop'}]},
            {'choices': [{'message': {'content': ''}, 'finish_reason': 'stop'}]},
            {'choices': [{'message': {'content': '再次识别'}, 'finish_reason': 'stop'}]},
            {'choices': [{'message': {'content': '重新加载'}, 'finish_reason': 'stop'}]},
            {'choices': [{'message': {'content': ''}, 'finish_reason': 'stop'}]},
        ]
        spawn.assert_not_called()
        self.assertEqual(self.asr.transcribe(None), '第一段\n第二段')
        self.assertEqual(self.asr.transcribe(None), '再次识别')
        spawn.assert_called_once()
        session.get.assert_called_once()
        self.assertFalse(session.trust_env)
        self.assertFalse(session.post.call_args.kwargs['allow_redirects'])
        self.assertEqual(session.post.call_args.args[0], 'http://127.0.0.1:12345/v1/chat/completions')
        server_args = spawn.call_args.args[0]
        self.assertEqual(server_args[server_args.index('--ctx-size') + 1], '2048')
        payload = session.post.call_args.kwargs['json']
        self.assertEqual(payload['messages'][0]['content'][0]['text'], 'Transcribe the audio.')
        self.assertEqual(payload['messages'][0]['content'][1]['input_audio']['format'], 'wav')
        self.assertGreater(payload['max_tokens'], 0)
        self.assertEqual(session.post.call_args.kwargs['timeout'], (2, 1800))
        self.assertNotIn('SILICONFLOW_API_KEY', spawn.call_args.kwargs['env'])
        first.cancel.assert_called_once()
        with patch('integration.http.local_asr.threading.current_thread', return_value=first):
            self.asr.server._on_idle()
        process.terminate.assert_not_called()
        with patch('integration.http.local_asr.threading.current_thread', return_value=second):
            self.asr.server._on_idle()
        process.terminate.assert_called_once()
        self.assertEqual(self.asr.transcribe(None), '重新加载')
        self.assertEqual(spawn.call_count, 2)
        self.assertEqual(list(self.settings.cache_dir.iterdir()), [])
        self.asr.close()
        self.assertEqual(process.terminate.call_count, 2)

    def test_timeout_and_crash_are_recoverable_and_do_not_leak_response(self):
        process, spawn, session, _, _ = self.mock_runtime()
        session.post.side_effect = requests.Timeout('fixture detail')
        with self.assertRaisesRegex(LocalASRRequestError, '^本地 ASR 分片转写超时$'):
            self.asr.transcribe(None)
        process.terminate.assert_called_once()
        session.post.side_effect = None
        self.asr.transcribe(None)
        replacement = MagicMock()
        replacement.poll.return_value = None
        spawn.return_value = replacement
        process.poll.return_value = 7
        self.asr.transcribe(None)
        self.assertEqual(spawn.call_count, 3)

    def test_startup_timeout_reaps_child(self):
        process, _, session, _, _ = self.mock_runtime()
        session.get.side_effect = requests.ConnectionError
        with (
            patch('integration.http.local_asr.time.monotonic', side_effect=[0, 1, 100]),
            patch('integration.http.local_asr.time.sleep'),
        ):
            with self.assertRaisesRegex(LocalASRError, '模型加载超时'):
                self.asr.transcribe(None)
        process.terminate.assert_called_once()

    def test_cleans_language_prefix_and_transcript_tags(self):
        cases = {
            'language Chinese<asr_text>第一段</asr_text>': '第一段',
            ' language English\n<asr_text>hello</asr_text>': 'hello',
            'language Cantonese 你好</asr_text>': '你好',
            '<asr_text>保留正文</asr_text>': '保留正文',
            '普通转写': '普通转写',
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(clean_asr_text(value), expected)

    def test_context_budget_caps_generation_and_segment_length(self):
        self.assertGreater(asr_max_new_tokens(2048, 60), 0)
        self.assertEqual(asr_max_new_tokens(512, 60), 0)
        self.assertLess(asr_safe_segment_seconds(2048, 6000), 1)
        self.assertGreater(asr_safe_segment_seconds(2048, 300), 60)

    def test_generation_limit_is_reported_instead_of_returning_partial_text(self):
        _, _, session, transcript, _ = self.mock_runtime()
        transcript.json.return_value = {
            'choices': [{'message': {'content': '不完整'}, 'finish_reason': 'length'}],
        }
        with self.assertRaisesRegex(LocalASRRequestError, '输出达到上下文额度'):
            self.asr.transcribe(None)

    def test_server_output_tail_is_bounded_and_redacts_api_key(self):
        self.asr.server._token = 'fixture-api-token'
        self.asr.server._pump_output(BytesIO(b'line one\nfixture-api-token\n'))
        tail = self.asr.server._log_tail(count=1)
        self.assertEqual(tail, '<redacted>')

    def test_missing_files_are_reported_and_admin_recognizes_local_backend(self):
        with self.assertRaisesRegex(LocalASRError, '缺少运行时、模型权重、音频投影'):
            self.asr.transcribe(None)
        app = create_app(self.settings, run_background=False)
        with TestClient(app) as client:
            client.cookies.set('daily_session', app.state.service.new_session(True))
            page = client.get('/admin').text
            self.assertIn('本地转写缺少文件', page)
            self.assertNotIn('未配置转写 Key', page)
            self.install_fixtures()
            page = client.get('/admin').text
            self.assertIn('本地转写文件已就绪', page)
            self.assertIn(LOCAL_ASR_MODEL, page)

    def test_video_failure_keeps_completed_part_and_worker_shutdown_reaps_child(self):
        process, spawn, session, transcript, _ = self.mock_runtime()
        service = DailyService(self.settings)
        pipeline = service._ensure_pipeline()
        service.enqueue('bili', {'url': 'https://www.bilibili.com/video/BV1Ab411c7ef',
                                 'title': '本地转写测试', 'published': time.time()})
        task = service.store.claim()
        folder = pipeline.folder({'task_id': task['id']})
        source = MagicMock()
        source.get_video_info.return_value = {'desc': '', 'pages': [{'page': 1}, {'page': 2}]}
        responses = session.post.return_value
        session.post.side_effect = [responses, responses, requests.Timeout('fixture detail')]
        with patch('orchestration.pipeline.BiliVideoSource', return_value=source):
            with self.assertRaises(LocalASRRequestError):
                pipeline.traced('acquire')({'task_id': task['id']})
            self.assertTrue((folder / 'part_1.txt').is_file())
            self.assertFalse((folder / 'part_2.txt').exists())
            self.assertFalse((folder / 'raw.txt').exists())
            session.post.side_effect = None
            transcript.json.return_value = {
                'choices': [{'message': {'content': '第二个分P'}, 'finish_reason': 'stop'}],
            }
            result = pipeline.acquire({'task_id': task['id']})
        self.assertEqual(source.download_media.call_count, 3)
        self.assertIn('第二个分P', Path(result['raw_path']).read_text(encoding='utf-8'))
        self.assertEqual(spawn.call_count, 2)
        with patch.object(service, 'check_media_tools'), patch.object(service, 'tick'):
            service.run_forever(once=True)
        self.assertEqual(process.terminate.call_count, 2)
