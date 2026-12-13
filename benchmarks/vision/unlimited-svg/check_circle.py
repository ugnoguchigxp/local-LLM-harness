"""Measure the blue disc in an input PNG and a vectorization response/SVG.

Run with the benchmark requirements, separately from the production worker.
This is an acceptance check for the blue-disc fixture, not a general SVG metric.
"""
import argparse
import io
import json
from pathlib import Path
import sys

import cairosvg
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'apps/unlimited-svg'))
from contract import validate_svg


def blue_bounds(image):
    rgba = image.convert('RGBA')
    mask = Image.new('1', rgba.size)
    mask.putdata([a >= 128 and b >= 100 and b > 1.3 * r and b > 1.1 * g
                  for r, g, b, a in rgba.get_flattened_data()])
    bounds = mask.getbbox()
    if bounds is None:
        raise ValueError('blue disc not found')
    width, height = bounds[2] - bounds[0], bounds[3] - bounds[1]
    return {'bounds': list(bounds), 'width': width, 'height': height,
            'heightOverWidth': height / width}


def compare(image, svg, tolerance=0.02):
    validate_svg(svg)
    rendered = Image.open(io.BytesIO(cairosvg.svg2png(
        bytestring=svg.encode('utf-8'), output_width=1024, output_height=1024)))
    source, output = blue_bounds(image), blue_bounds(rendered)
    return {'input': source, 'output1024': output, 'tolerance': tolerance,
            'inputIsCircle': abs(source['heightOverWidth'] - 1) <= tolerance,
            'outputIsCircle': abs(output['heightOverWidth'] - 1) <= tolerance,
            'passed': abs(source['heightOverWidth'] - 1) <= tolerance
                      and abs(output['heightOverWidth'] - 1) <= tolerance}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--png', type=Path, required=True)
    parser.add_argument('--svg', type=Path, required=True, help='SVG or LARM response JSON')
    parser.add_argument('--report', type=Path, required=True)
    args = parser.parse_args()
    content = args.svg.read_text()
    svg = json.loads(content)['svg'] if args.svg.suffix == '.json' else content
    with Image.open(args.png) as image:
        result = compare(image, svg)
    args.report.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result))
    sys.exit(0 if result['passed'] else 1)
