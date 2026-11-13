import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from PIL import Image
from adapter import compact, decisions, fallback_reasons, normalize, overlay, pixel_box
from compare import request
from runtime import Engine, external
from smoothing import Smoother, sequence_metrics


class AdapterTests(unittest.TestCase):
    def test_coordinate_scale_and_invalid_boxes(self):
        self.assertEqual(pixel_box([100, 200, 900, 800], (200, 100)), (20, 20, 180, 80))
        self.assertEqual(pixel_box([-10, 0, 1100, 1000], (200, 100)), (0, 0, 200, 100))
        for box in [[5, 0, 2, 1], [float('nan'), 0, 1, 1], [True, 0, 1, 1], [1, 2]]:
            with self.assertRaises(ValueError):
                pixel_box(box, (100, 100))

    def test_null_is_abstention_and_minus_is_not_unknown(self):
        raw = {'form': {'activity': {'value': None, 'probabilities': {'working': .2, 'unknown': .1, '-': .7}}}}
        value = decisions(raw)['activity']
        self.assertIsNone(value['selected_probability'])
        self.assertEqual(value['abstention_probability'], .7)
        record = normalize(raw, 3)
        self.assertIn('activity:abstained_or_unknown', fallback_reasons(record))
        raw['form']['activity']['value'] = 'unknown'
        self.assertEqual(decisions(raw)['activity']['selected_probability'], .1)

    def test_compact_drops_masks_trace_but_preserves_ocr_and_relations(self):
        raw = {'scene': {'setting': 'desk'}, 'objects': [{'id': 1, 'mask': [[1, 2]], 'name': 'mug'}],
               'reasoning': 'generated inference', 'text': [{'string': 'SN:A1058'}],
               'regions': [{'id': 2, 'name': 'person', 'mask': []}],
               'relations': [{'subject': 1, 'predicate': 'on', 'object': 2}]}
        record = normalize(raw, 10)
        value = compact(record)
        self.assertEqual(record['raw_result'], raw)
        self.assertNotIn('mask', value['objects'][0])
        self.assertNotIn('reasoning', value)
        self.assertEqual(value['ocr'], raw['text'])
        self.assertEqual(value['relations'], raw['relations'])
        self.assertEqual(value['regions'], [{'id': 2, 'name': 'person'}])

    def test_detail_question_escalates_even_confident_decision(self):
        record = normalize({'form': {'activity': {'value': 'working', 'probabilities': {'working': .99}}}}, 3)
        self.assertEqual(fallback_reasons(record), [])
        self.assertEqual(fallback_reasons(record, detail_requested=True), ['user_requested_visual_detail'])

    def test_overlay_preserves_size_and_input(self):
        image = Image.new('RGB', (100, 50), 'white')
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / 'overlay.png'
            overlay(image, {'objects': [{'name': 'mug', 'bbox': [0, 0, 1000, 1000], 'score': .7}]}, target)
            with Image.open(target) as result:
                self.assertEqual(result.size, image.size)
                self.assertNotEqual(result.getpixel((0, 49)), image.getpixel((0, 49)))
            self.assertEqual(image.getpixel((0, 49)), (255, 255, 255))

    def test_corrupt_input_fails_before_model_initialization(self):
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / 'bad.jpg'; file.write_bytes(b'not an image')
            process = subprocess.run([sys.executable, str(Path(__file__).with_name('poc.py')), '--work', str(Path(folder)/'no-model'),
                                      'image', str(file), '--output', str(Path(folder)/'output')], capture_output=True, text=True)
            self.assertEqual(process.returncode, 1)
            self.assertEqual(json.loads(process.stderr)['error'], 'UnidentifiedImageError')

    def test_invalid_native_json_is_saved_and_not_silently_repaired(self):
        from types import SimpleNamespace
        engine = Engine.__new__(Engine)
        engine.vision = SimpleNamespace(_buffer=SimpleNamespace(value=b'{"text":[{"score":-nan}]}'))
        def broken(*args):
            return json.loads(engine.vision._buffer.value)
        engine._run = broken
        with self.assertRaises(json.JSONDecodeError):
            engine.run(None, 'full')
        self.assertEqual(engine.invalid_json, '{"text":[{"score":-nan}]}')

    def test_repository_output_is_rejected(self):
        with self.assertRaises(ValueError):
            external(Path(__file__).parent / 'generated')


class SmoothingTests(unittest.TestCase):
    def test_hysteresis_rejects_glitch_and_has_measurable_response_delay(self):
        smooth = Smoother(window=3, confirmations=3, dwell_seconds=.5)
        for t in [0, .3, .6]:
            state = smooth.update('working', .9, t)
        self.assertEqual(state['hysteresis'], 'working')
        self.assertEqual(smooth.update('eating', .9, .9)['hysteresis'], 'working')
        smooth.update('working', .9, 1.2)
        for t in [1.5, 1.8]:
            self.assertEqual(smooth.update('eating', .9, t)['hysteresis'], 'working')
        self.assertEqual(smooth.update('eating', .9, 2.1)['hysteresis'], 'eating')

    def test_transition_delay_uses_source_boundary_not_first_sample(self):
        rows = [{'media_seconds': 0, 'completed_seconds': 1,
                 'states': dict.fromkeys(['raw','majority','threshold','hysteresis'], 'working')},
                {'media_seconds': 7, 'completed_seconds': 8,
                 'states': dict.fromkeys(['raw','majority','threshold','hysteresis'], 'eating')}]
        segments = [{'start_seconds': 0, 'end_seconds': 6, 'expected': 'working'},
                    {'start_seconds': 6, 'end_seconds': 12, 'expected': 'eating'}]
        self.assertEqual(sequence_metrics(rows, segments)['raw']['transitions'][1]['response_delay_seconds'], 2)

    def test_abstention_votes_are_retained(self):
        smooth = Smoother(window=3)
        smooth.update('working', .9, 0)
        self.assertIsNone(smooth.update(None, None, 1)['majority'])
        self.assertIsNone(smooth.update(None, None, 2)['majority'])


class ExistingApiTests(unittest.TestCase):
    def test_pixel_and_json_paths_use_same_question_without_exposing_credentials(self):
        requests = []
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_POST(self):
                requests.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
                body = json.dumps({'choices': [{'message': {'content': 'answer'}, 'finish_reason': 'stop'}]}).encode()
                self.send_response(200); self.end_headers(); self.wfile.write(body)
        server = HTTPServer(('127.0.0.1', 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True); worker.start()
        try:
            endpoint = f'http://127.0.0.1:{server.server_port}/v1/chat/completions'
            image = Image.new('RGB', (10, 10))
            a = request(endpoint, 'test-token', 'test-model', 'question', image=image)
            b = request(endpoint, 'test-token', 'test-model', 'question', observations={'scene': 'desk'})
            self.assertEqual(a['answer'], b['answer'])
            self.assertEqual(requests[0]['messages'][0]['content'][0]['text'], 'question')
            self.assertTrue(requests[1]['messages'][0]['content'][0]['text'].startswith('question'))
            self.assertNotIn('test-token', json.dumps([a, b]))
            self.assertEqual(requests[0]['messages'][0]['content'][1]['type'], 'image_url')
            self.assertEqual(len(requests[1]['messages'][0]['content']), 1)
        finally:
            server.shutdown(); server.server_close(); worker.join()


if __name__ == '__main__':
    unittest.main()
