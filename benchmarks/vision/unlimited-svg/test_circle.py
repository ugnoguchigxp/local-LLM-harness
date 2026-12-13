import base64
import io
import unittest

from PIL import Image, ImageDraw
from check_circle import compare
from contract import prepare, extract_svg


def fixture():
    image = Image.new('RGB', (240, 160), 'white')
    ImageDraw.Draw(image).ellipse((33, 37, 114, 118), fill='#1976d2')
    return image


def svg(path):
    return ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1024 1024">'
            '<path fill="#1976d2" d="' + path + '"/></svg>')


REPORTED = svg('M491 504A177 177 0 1 1 140 504 177 177 0 1 1 491 504Z')


class CircleRegression(unittest.TestCase):
    def test_reported_path_fails_circle_acceptance(self):
        result = compare(fixture(), REPORTED)
        self.assertEqual((result['input']['width'], result['input']['height']), (82, 82))
        self.assertEqual((result['output1024']['width'], result['output1024']['height']), (354, 400))
        self.assertFalse(result['passed'])

    def test_diameter_consistent_arcs_pass(self):
        corrected = REPORTED.replace('177 177', '175.5 175.5')
        self.assertTrue(compare(fixture(), corrected)['passed'])

    def test_round_radius_does_not_imply_round_outline(self):
        self.assertEqual(extract_svg('```svg\n' + REPORTED + '\n```', 'stop'), REPORTED)

    def test_elliptical_source_cannot_pass_circle_acceptance(self):
        image = Image.new('RGB', (240, 160), 'white')
        ImageDraw.Draw(image).ellipse((33, 37, 114, 130), fill='#1976d2')
        corrected = REPORTED.replace('177 177', '175.5 175.5')
        result = compare(image, corrected)
        self.assertFalse(result['inputIsCircle'])
        self.assertFalse(result['passed'])

    def test_prepare_preserves_input_circle(self):
        raw = io.BytesIO()
        fixture().save(raw, format='PNG')
        _, info, uri = prepare({'model': 'unlimited-svg', 'image':
                               'data:image/png;base64,' + base64.b64encode(raw.getvalue()).decode()})
        prepared = Image.open(io.BytesIO(base64.b64decode(uri.split(',')[1])))
        from check_circle import blue_bounds
        bounds = blue_bounds(prepared)
        self.assertEqual(prepared.size, (2048, 2048))
        self.assertEqual((info['width'], info['height']), (240, 160))
        self.assertLessEqual(abs(bounds['heightOverWidth'] - 1), 0.002)


if __name__ == '__main__':
    unittest.main()
