"""Bounded image-to-SVG contract; no model or OS lifecycle logic."""
import base64
import io
import math
import re
import warnings
from defusedxml import ElementTree as ET
from PIL import Image, ImageOps, UnidentifiedImageError

MODEL = 'unlimited-svg'
REVISION = '98c99f44e7022b88b13a04e0658592c85e73f9b2'
SVG = 'http://www.w3.org/2000/svg'
ELEMENTS = set('svg g path rect circle ellipse line polyline polygon text tspan defs linearGradient radialGradient stop clipPath mask pattern title desc use'.split())

class Rejected(Exception):
    def __init__(self, code, status=400):
        self.code, self.status = code, status
        super().__init__(code)


def prepare(value, model=MODEL, v2=False):
    if not isinstance(value, dict) or set(value) - {'model', 'image', 'temperature', 'maxNewTokens'} or value.get('model') != model:
        raise Rejected('invalid_image_vectorization_request')
    tokens, temperature = value.get('maxNewTokens', 16384 if v2 and model == MODEL else 8192), value.get('temperature', .6 if v2 and model == MODEL else 0)
    if type(tokens) is not int or not 16 <= tokens <= 30000 or type(temperature) not in (int, float) or not math.isfinite(temperature) or not 0 <= temperature <= 1:
        raise Rejected('invalid_generation_parameters')
    uri = value.get('image')
    match = re.fullmatch(r'data:image/(png|jpeg|webp);base64,([A-Za-z0-9+/]+={0,2})', uri) if isinstance(uri, str) and len(uri) <= 5_600_000 else None
    if not match:
        raise Rejected('invalid_image')
    try:
        raw = base64.b64decode(match[2], validate=True)
        if len(raw) > 4 * 1024 ** 2:
            raise Rejected('image_too_large', 413)
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw)) as source:
                if source.format != {'png': 'PNG', 'jpeg': 'JPEG', 'webp': 'WEBP'}[match[1]] or getattr(source, 'n_frames', 1) != 1:
                    raise Rejected('image_format_mismatch')
                if max(source.size) > 8192 or source.width * source.height > 4_194_304:
                    raise Rejected('image_dimensions_exceeded', 413)
                image = ImageOps.exif_transpose(source).convert('RGBA')
                white = Image.new('RGB', image.size, 'white')
                white.paste(image, mask=image.getchannel('A'))
        info = {'width': white.width, 'height': white.height, 'orientation': 'exif-normalized'}
        image = ImageOps.pad(white, (2048, 2048), method=Image.Resampling.BICUBIC, color=(127, 127, 127))
        data = io.BytesIO(); image.save(data, format='PNG')
        return {'maxNewTokens': tokens, 'temperature': temperature}, info, 'data:image/png;base64,' + base64.b64encode(data.getvalue()).decode('ascii')
    except Rejected:
        raise
    except (ValueError, OSError, UnidentifiedImageError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise Rejected('invalid_image') from None


def validate_svg(svg):
    if len(svg.encode('utf-8')) > 2 * 1024 ** 2 or re.search(r'<!DOCTYPE|<!ENTITY|<\?', svg, re.I):
        raise Rejected('unsafe_generated_svg', 502)
    try:
        root = ET.fromstring(svg)
    except Exception:
        raise Rejected('invalid_generated_svg', 502) from None
    if root.tag != '{' + SVG + '}svg':
        raise Rejected('invalid_generated_svg', 502)
    count = 0
    def visit(node, depth):
        nonlocal count
        count += 1
        if count > 10000 or depth > 64 or node.tag not in {'{' + SVG + '}' + name for name in ELEMENTS}:
            raise Rejected('unsafe_generated_svg', 502)
        for name, value in node.attrib.items():
            namespace, local = name[1:].split('}', 1) if name.startswith('{') else ('', name)
            if local.lower().startswith('on') or namespace not in ('', 'http://www.w3.org/1999/xlink', 'http://www.w3.org/XML/1998/namespace'):
                raise Rejected('unsafe_generated_svg', 502)
            if local == 'base' or (local == 'href' and not re.fullmatch(r'#[A-Za-z_][\w:.-]*', value)):
                raise Rejected('unsafe_generated_svg', 502)
            css = re.sub(r'''url\(\s*['"]?#[A-Za-z_][\w:.-]*['"]?\s*\)''', '', value, flags=re.I)
            if re.search(r'url\s*\(|expression\s*\(|@|\\', css, re.I):
                raise Rejected('unsafe_generated_svg', 502)
        for child in node:
            visit(child, depth + 1)
    visit(root, 1)
    if count < 2:
        raise Rejected('empty_generated_svg', 502)
    return svg


def extract_svg(content, finish_reason):
    if finish_reason != 'stop':
        raise Rejected('generation_truncated', 422)
    if not isinstance(content, str):
        raise Rejected('invalid_generated_svg', 502)
    match = re.fullmatch(r'\s*(?:```(?:svg|xml)?\s*)?(<svg\b[\s\S]*</svg>)\s*(?:```)?\s*', content)
    if not match:
        raise Rejected('invalid_generated_svg', 502)
    return validate_svg(match[1])
