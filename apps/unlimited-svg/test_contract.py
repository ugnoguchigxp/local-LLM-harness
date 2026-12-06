import base64
import io
import unittest
from unittest.mock import Mock, patch
from PIL import Image
from contract import Rejected, prepare, extract_svg, validate_svg
from server import Worker, strict_json

SVG = '<svg xmlns="http://www.w3.org/2000/svg"><circle cx="50" cy="50" r="20"/></svg>'
def image(mode='RGBA', size=(16, 8)):
    output = io.BytesIO(); Image.new(mode, size, (0, 0, 0, 0) if mode == 'RGBA' else 'red').save(output, format='PNG')
    return 'data:image/png;base64,' + base64.b64encode(output.getvalue()).decode()
class Contract(unittest.TestCase):
    def test_normalization_and_transparency(self):
        request, info, uri = prepare({'model': 'unlimited-svg', 'image': image()})
        self.assertEqual(request, {'maxNewTokens': 8192, 'temperature': 0})
        self.assertEqual((info['width'], info['height']), (16, 8))
        rendered = Image.open(io.BytesIO(base64.b64decode(uri.split(',')[1])))
        self.assertEqual(rendered.size, (2048, 2048))
        self.assertEqual(rendered.getpixel((1024, 1024)), (255, 255, 255))
        self.assertEqual(rendered.getpixel((0, 0)), (127, 127, 127))
    def test_inputs_are_bounded_and_typed(self):
        base = {'model': 'unlimited-svg', 'image': image()}
        for change in [{'model': 'other'}, {'image': '/tmp/input.png'}, {'image': 'https://example.com/a'},
                       {'image': image().replace('image/png', 'image/jpeg')}, {'maxNewTokens': True},
                       {'maxNewTokens': 30001}, {'temperature': True}, {'temperature': float('nan')}, {'prompt': 'override'}]:
            with self.subTest(change=change), self.assertRaises(Rejected): prepare({**base, **change})
        with self.assertRaises(Rejected): prepare({**base, 'image': image('RGB', (8193, 1))})
        with self.assertRaises(Rejected): prepare({**base, 'image': image('RGB', (2049, 2048))})
    def test_static_svg_and_failed_generation(self):
        self.assertEqual(extract_svg('```svg\n' + SVG + '\n```', 'stop'), SVG)
        for bad in [SVG.replace('</svg>', ''), SVG.replace('circle', 'script'), SVG.replace('circle', 'foreignObject'),
                    SVG.replace('cx="50"', 'onload="x"'), SVG.replace('cx="50"', 'href="https://example.com"'),
                    SVG.replace('cx="50"', 'style="fill:url(https://example.com/a)"'),
                    SVG.replace('cx="50"', 'style="fill:u&#114;l(https://example.com/a)"'),
                    SVG.replace('cx="50"', 'xml:base="https://example.com/"'),
                    '<!DOCTYPE svg [<!ENTITY x "x">]>' + SVG, SVG.replace('circle', 'image'),
                    '<svg xmlns="http://www.w3.org/2000/svg"/>']:
            with self.subTest(svg=bad), self.assertRaises(Rejected): validate_svg(bad)
        with self.assertRaises(Rejected) as result: extract_svg(SVG, 'length')
        self.assertEqual(result.exception.code, 'generation_truncated')
        with self.assertRaises(Rejected): extract_svg('prose' + SVG, 'stop')
    def test_duplicate_and_nonfinite_json(self):
        for raw in ['{"model":"one","model":"two"}', '{"x":NaN}', '{"x":Infinity}']:
            with self.assertRaises(ValueError): strict_json(raw)
    def test_worker_excludes_concurrent_call_and_cancels_watchdog_on_failure(self):
        worker = Worker.__new__(Worker)
        import threading
        worker.lock = threading.Lock(); worker.process = Mock(); worker.process.poll.return_value = None
        worker.lock.acquire()
        with self.assertRaises(Rejected) as result: worker.convert({})
        self.assertEqual(result.exception.status, 429); worker.lock.release()
        worker.call = Mock(side_effect=TimeoutError)
        with patch('server.threading.Timer') as timer, self.assertRaises(Rejected):
            worker.convert({'model': 'unlimited-svg', 'image': image()})
        timer.return_value.cancel.assert_called_once()
        self.assertFalse(worker.lock.locked())
        def expire(_seconds, callback):
            callback()
            return Mock()
        with patch('server.threading.Timer', side_effect=expire), self.assertRaises(Rejected) as failure:
            worker.convert({'model': 'unlimited-svg', 'image': image()})
        self.assertEqual(failure.exception.status, 504)
        worker.process.kill.assert_called_once()
if __name__ == '__main__': unittest.main()
