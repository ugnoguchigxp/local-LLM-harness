import base64
import io
import json
from pathlib import Path
import selectors
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import wave
from types import SimpleNamespace

from fastapi.testclient import TestClient
import irodori_api as api


class FakeWorker:
    def __init__(self, settings):
        self.settings, self.calls = settings, 0
        self.process = SimpleNamespace(pid=123)
        self.alive = False
        self.block = None
        self.entered = threading.Event()
        self.fail = False

    def start(self):
        self.alive = True

    def stop(self):
        self.alive = False

    def healthy(self):
        return self.alive

    def synthesize(self, text):
        self.calls += 1
        self.entered.set()
        if self.block:
            self.block.wait(timeout=5)
        if self.fail:
            raise api.WorkerFailure('fixture')
        return b'\0\0' * 4800, .01


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.settings = {'pitch_semitones': 2.5, 'legacy_voice_aliases': {'Kasukabe_Tsumugi': 8, '11': 11}}
        self.worker = FakeWorker(self.settings)
        self.app = api.create_app(lambda: self.settings, lambda _: self.worker,
                                  lambda pcm, *_: b'\0\0' * 2400)
        self.context = TestClient(self.app)
        self.client = self.context.__enter__()

    def tearDown(self):
        self.context.__exit__(None, None, None)

    def speech(self, **changes):
        return self.client.post('/v1/audio/speech', json={'input': '確認です。', **changes})

    def test_legacy_alias_uses_resident_worker_and_returns_public_pcm_format(self):
        for voice in ['Kasukabe_Tsumugi', '11', api.VOICE]:
            response = self.speech(model='voicevox-core', voice=voice, response_format='pcm')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers['content-type'], 'audio/pcm;rate=24000;channels=1;format=s16le')
            self.assertEqual(response.headers['x-tts-backend'], api.MODEL)
            self.assertNotIn('x-voicevox-credit', response.headers)
            self.assertEqual(len(response.content), 4800)
        self.assertEqual(self.worker.calls, 3)
        self.assertEqual(self.client.get('/health').json()['worker_pid'], 123)
        response = self.speech()
        with wave.open(io.BytesIO(response.content), 'rb') as wav:
            self.assertEqual((wav.getframerate(), wav.getnchannels(), wav.getsampwidth()), (24000, 1, 2))
            self.assertEqual(wav.getnframes(), 2400)

    def test_unsupported_controls_never_synthesize(self):
        for body, code in [({'stream': True}, 400), ({'voice': 'unknown'}, 400),
                           ({'style': 'sweet'}, 400), ({'intonation_scale': 1.2}, 422),
                           ({'language': 'en'}, 400), ({'instruct': 'other voice'}, 400),
                           ({'input': ' '}, 422),
                           ({'input': 'a' * 4097}, 422), ({'model': 'unknown'}, 400)]:
            self.assertEqual(self.speech(**body).status_code, code, body)
        self.assertEqual(self.worker.calls, 0)
        self.assertEqual(self.speech(voice='Kasukabe_Tsumugi', style=8).status_code, 200)

    def test_body_limit_before_synthesis(self):
        response = self.client.post('/v1/audio/speech', content=b'x' * 65537,
                                    headers={'content-type': 'application/json'})
        self.assertEqual(response.status_code, 413)
        self.assertEqual(self.worker.calls, 0)

    def test_busy_health_and_admission_release_after_failure(self):
        self.worker.block = threading.Event()
        result = []
        request = threading.Thread(target=lambda: result.append(self.speech()))
        request.start()
        self.assertTrue(self.worker.entered.wait(2))
        self.assertEqual(self.client.get('/health?fail_on_no_slot=true').status_code, 503)
        self.assertEqual(self.client.get('/health').status_code, 200)
        self.assertEqual(self.client.get('/health').json()['status'], 'healthy')
        busy = self.speech()
        self.assertEqual(busy.status_code, 429)
        self.assertEqual(busy.headers['retry-after'], '1')
        self.worker.block.set()
        request.join(3)
        self.assertEqual(result[0].status_code, 200)
        self.worker.fail = True
        self.assertEqual(self.speech().status_code, 503)
        self.worker.fail = False
        self.assertEqual(self.speech().status_code, 200)

    def test_monitor_recovers_dead_worker_without_a_synthesis_request(self):
        self.worker.alive = False
        deadline = time.monotonic() + 4
        while not self.worker.alive and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertTrue(self.worker.alive)
        self.assertEqual(self.worker.calls, 0)

    def test_discovery_reports_actual_single_synthetic_voice(self):
        catalog = self.client.get('/v1/audio/voices').json()
        self.assertEqual(catalog['default_voice'], api.VOICE)
        self.assertEqual(len(catalog['voices']), 1)
        self.assertEqual(catalog['voices'][0]['capabilities']['intonation_scale']['minimum'], 1)

    def test_original_voice_and_style_destinations_remain_discoverable_and_synthesize(self):
        settings = json.loads((Path(__file__).resolve().parents[2] /
                               'deploy/local-node/irodori-trial.json').read_text())
        worker = FakeWorker(settings)
        app = api.create_app(lambda: settings, lambda _: worker, lambda *_: b'\0\0' * 2400)
        with TestClient(app) as client:
            catalog = client.get('/v1/audio/voices').json()
            self.assertEqual(catalog['default_voice'], 'Kasukabe_Tsumugi')
            indexed = {v['id']: v for v in catalog['voices']}
            for original in settings['legacy_voice_catalog']['voices']:
                self.assertIn(original['id'], indexed)
                for style in original['styles']:
                    self.assertIn(style['id'], {s['id'] for s in indexed[original['id']]['styles']})
                    response = client.post('/v1/audio/speech', json={
                        'input': '確認です。', 'voice': original['id'], 'style': style['id']})
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.headers['x-tts-voice'], api.VOICE)

    def test_health_does_not_confuse_backend_model_with_public_compatibility_alias(self):
        health = self.client.get('/health').json()
        self.assertEqual(health['actual_model'], api.MODEL)
        self.assertEqual(health['compatibility_model'], 'voicevox-core')
        # The existing semantic-readiness contract rejects a declared model
        # unless it equals the profile's publicModel; leaving it out is valid.
        self.assertIn(health.get('model', 'voicevox-core'), {'voicevox-core'})
        self.assertEqual(health['status'], 'healthy')


class ProtocolTests(unittest.TestCase):
    def test_timeout_discards_worker_instead_of_reusing_desynchronized_pipe(self):
        settings = {'request_timeout_seconds': .05, 'max_audio_seconds': 1,
                    'caption': 'test', 'seed': 42, 'steps': 4, 'duration_scale': .85}
        worker = api.Worker(settings)
        worker.process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],
                                          stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        worker.selector = selectors.DefaultSelector()
        worker.selector.register(worker.process.stdout, selectors.EVENT_READ)
        worker.ready = {'type': 'ready'}
        process = worker.process
        with self.assertRaises(api.WorkerFailure):
            worker.synthesize('test')
        self.assertIsNotNone(process.poll())
        self.assertFalse(worker.healthy())
        self.assertFalse(worker.buffer)

    def test_progress_before_pcm_and_terminal_sample_count(self):
        settings = {'request_timeout_seconds': 2, 'max_audio_seconds': 1,
                    'caption': 'test', 'seed': 42, 'steps': 4, 'duration_scale': .85}
        script = """import sys,json,base64
r=json.loads(sys.stdin.readline());i=r['id']
for m in [{'type':'progress','id':i,'done':.5},
          {'type':'chunk','id':i,'seq':0,'pcm':base64.b64encode(b'\\0\\0'*10).decode()},
          {'type':'end','id':i,'stop':'complete','samples':10}]:
 print(json.dumps(m),flush=True)
sys.stdin.read()
"""
        worker = api.Worker(settings)
        worker.process = subprocess.Popen([sys.executable, '-c', script], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        worker.selector = selectors.DefaultSelector()
        worker.selector.register(worker.process.stdout, selectors.EVENT_READ)
        worker.ready = {'type': 'ready'}
        try:
            pcm, first = worker.synthesize('test')
            self.assertEqual(len(pcm), 20)
            self.assertGreaterEqual(first, 0)
        finally:
            worker.stop()

    def test_processed_audio_preserves_duration_and_has_headroom(self):
        import math
        import struct
        pcm = b''.join(struct.pack('<h', round(30000 * math.sin(2 * math.pi * 100 * n / 48000)))
                       for n in range(48000))
        out = api.process_audio(pcm, {'pitch_semitones': 2.5, 'request_timeout_seconds': 10}, 1, 0)
        self.assertAlmostEqual(len(out) / (24000 * 2), 1, delta=.02)
        samples = struct.unpack('<' + str(len(out) // 2) + 'h', out)
        self.assertLessEqual(max(map(abs, samples)), round(.981 * 32768))
        faster = api.process_audio(pcm, {'pitch_semitones': 2.5, 'request_timeout_seconds': 10}, 2, 0)
        self.assertAlmostEqual(len(faster) / (24000 * 2), .5, delta=.03)


if __name__ == '__main__':
    unittest.main()
