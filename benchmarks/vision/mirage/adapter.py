"""Mirage 4.1 output adapter and compact perception records."""
from datetime import datetime, timezone
import math
from pathlib import Path


def pixel_box(box, size):
    """Official bbox is [x1,y1,x2,y2] in image-relative 0..1000 units."""
    if not isinstance(box, (list, tuple)) or len(box) != 4:
        raise ValueError('bbox must contain four coordinates')
    if any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) for x in box):
        raise ValueError('bbox coordinates must be finite numbers')
    x1, y1, x2, y2 = box
    if x2 < x1 or y2 < y1:
        raise ValueError('bbox corners are reversed')
    w, h = size
    return tuple(round(max(0, min(1000, x)) * scale / 1000)
                 for x, scale in zip(box, (w, h, w, h)))


def decisions(raw):
    result = {}
    for name, field in raw.get('form', {}).items():
        if not isinstance(field, dict):
            raise ValueError('Mirage form field must be an object')
        probabilities = field.get('probabilities', {})
        result[name] = {'value': field.get('value'), 'probabilities': probabilities,
                        'selected_probability': probabilities.get(field.get('value')),
                        'abstention_probability': probabilities.get('-')}
    return result


def normalize(raw, latency_ms):
    if not isinstance(raw, dict):
        raise ValueError('Mirage result must be an object')
    return {'timestamp': datetime.now(timezone.utc).isoformat(), 'source': 'mirage',
            'scene': raw.get('scene', {}), 'objects': raw.get('objects', []),
            'regions': raw.get('regions', []),
            'relations': raw.get('relations', []), 'ocr': raw.get('text', []),
            'decisions': decisions(raw), 'latency_ms': latency_ms, 'raw_result': raw}


def compact(record):
    """Only perception goes to a text reader; no masks or generated reasoning."""
    return {key: ([{k: v for k, v in obj.items() if k != 'mask'} for obj in value]
                  if key in ('objects', 'regions') else value)
            for key, value in record.items()
            if key in ('scene', 'objects', 'regions', 'relations', 'ocr', 'decisions')}


def fallback_reasons(record, *, detail_requested=False, threshold=0.7):
    reasons = ['user_requested_visual_detail'] if detail_requested else []
    for name, field in record['decisions'].items():
        if field['value'] is None or field['value'] == 'unknown':
            reasons.append(f'{name}:abstained_or_unknown')
        elif field['selected_probability'] is None or field['selected_probability'] < threshold:
            reasons.append(f'{name}:low_probability')
    return reasons


def overlay(image, raw, target):
    from PIL import ImageDraw, ImageFont
    canvas = image.copy().convert('RGB')
    draw = ImageDraw.Draw(canvas)
    font_path = Path('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf')
    font = ImageFont.truetype(str(font_path), max(14, canvas.width // 85)) if font_path.exists() else ImageFont.load_default()
    for category, color in (('objects', '#ff3b30'), ('text', '#007aff')):
        for obj in raw.get(category, []):
            if 'bbox' not in obj:
                continue
            box = pixel_box(obj['bbox'], canvas.size)
            draw.rectangle(box, outline=color, width=max(2, canvas.width // 500))
            label = f"{obj.get('id', '')} {obj.get('name', obj.get('string', ''))} {obj.get('score', 0):.2f}".strip()
            x, y = box[:2]
            bounds = draw.textbbox((x, y), label, font=font)
            draw.rectangle(bounds, fill=color)
            draw.text((x, y), label, fill='white', font=font)
    canvas.save(target)
