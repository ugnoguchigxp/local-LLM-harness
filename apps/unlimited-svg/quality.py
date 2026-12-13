"""Source-grounded geometry and bounded raster comparison (executed in a subprocess)."""
import base64
import io
import json
import math
import re
import resource
import sys
import time
from collections import deque
from xml.etree import ElementTree as XML

import cairosvg
import numpy as np
from PIL import Image, ImageColor, ImageFilter, ImageOps
from contract import SVG, Rejected, validate_svg

PIPELINE = 'source-grounded-svg-2026-12-07.2'
XML.register_namespace('', SVG)


def normalized(uri):
    with Image.open(io.BytesIO(base64.b64decode(uri.split(',', 1)[1], validate=True))) as image:
        rgba = ImageOps.exif_transpose(image).convert('RGBA')
        white = Image.new('RGB', rgba.size, 'white')
        white.paste(rgba, mask=rgba.getchannel('A'))
        return white


def raster(svg, width, height):
    validate_svg(svg)
    data = cairosvg.svg2png(bytestring=svg.encode(), output_width=width, output_height=height,
                           background_color='white', unsafe=False)
    return Image.open(io.BytesIO(data)).convert('RGB')


def components(mask):
    """At most 256² pixels, no recursive flood fill."""
    height, width = mask.shape
    seen = bytearray(width * height)
    for y, x in zip(*np.where(mask)):
        index = int(y) * width + int(x)
        if seen[index]:
            continue
        seen[index] = 1
        queue, points = deque([(int(x), int(y))]), []
        while queue:
            px, py = queue.popleft(); points.append((px, py))
            for nx, ny in ((px-1, py), (px+1, py), (px, py-1), (px, py+1)):
                if 0 <= nx < width and 0 <= ny < height:
                    ni = ny * width + nx
                    if not seen[ni] and mask[ny, nx]:
                        seen[ni] = 1; queue.append((nx, ny))
        if len(points) >= 24:
            yield np.array(points)


def circles(image):
    """Require a solid, isolated, radially circular region; a square bbox is insufficient."""
    scale = min(1, 256 / max(image.size))
    small = image.resize((max(1, round(image.width*scale)), max(1, round(image.height*scale))), Image.Resampling.NEAREST)
    pixels = np.asarray(small).astype(float)
    colors = small.quantize(colors=12).convert('RGB').getcolors(256*256) or []
    found = []
    for count, color in sorted(colors, reverse=True)[:12]:
        if count < 32 or min(color) > 235:
            continue
        mask = np.max(np.abs(pixels-np.array(color)), axis=2) <= 8
        for points in components(mask):
            lo, hi = points.min(axis=0), points.max(axis=0)
            size = hi-lo+1
            if min(size) < 12 or abs(size[0]/size[1]-1) > .025 or np.any(lo <= 1) or hi[0] >= small.width-2 or hi[1] >= small.height-2:
                continue
            boundary = []
            for x, y in points:
                if not (mask[y-1, x] and mask[y+1, x] and mask[y, x-1] and mask[y, x+1]):
                    boundary.append((x, y))
            edge = np.array(boundary, dtype=float)
            cx, cy, constant = np.linalg.lstsq(np.column_stack((2*edge[:,0], 2*edge[:,1], np.ones(len(edge)))),
                                             np.sum(edge**2, axis=1), rcond=None)[0]
            radius = math.sqrt(max(0, constant+cx*cx+cy*cy))
            distances = np.linalg.norm(edge-[cx,cy], axis=1)
            # Filled disk area and all radial residuals reject rings, lenses and overlapping shapes.
            if radius < 6 or len(points)/(math.pi*(radius+.5)**2) < .94 or np.max(np.abs(distances-radius)) > max(.85, radius*.025):
                continue
            spread = np.std(pixels[points[:,1], points[:,0]], axis=0).max()
            if spread > 4:
                continue
            candidate = {'cx': (cx+.5)/scale, 'cy': (cy+.5)/scale, 'r': (float(size.mean())/2)/scale,
                         'color': tuple(int(c) for c in color)}
            if not any(math.hypot(c['cx']-candidate['cx'], c['cy']-candidate['cy']) < candidate['r'] for c in found):
                found.append(candidate)
    return found[:16]


def compare(source, rendered):
    a, b = np.asarray(source).astype(float)/255, np.asarray(rendered).astype(float)/255
    difference = np.mean(np.abs(a-b), axis=2)
    foreground = np.any(a < .92, axis=2) | np.any(b < .92, axis=2)
    edges_a = np.asarray(source.convert('L').filter(ImageFilter.FIND_EDGES)).astype(float)/255
    edges_b = np.asarray(rendered.convert('L').filter(ImageFilter.FIND_EDGES)).astype(float)/255
    edges_a[[0,-1],:] = 0; edges_a[:,[0,-1]] = 0
    edges_b[[0,-1],:] = 0; edges_b[:,[0,-1]] = 0
    tiles = []
    for y in range(0, source.height, 64):
        for x in range(0, source.width, 64):
            tiles.append({'x': x, 'y': y, 'error': float(difference[y:y+64,x:x+64].mean())})
    coarse = float(np.abs(np.asarray(source.resize((64,64))).astype(float)-np.asarray(rendered.resize((64,64))).astype(float)).mean()/255)
    return {'status': 'review-required', 'calibrated': False, 'meanAbsoluteError': float(difference.mean()),
            'foregroundError': float(difference[foreground].mean()) if foreground.any() else 0.,
            'edgeError': float(np.abs(edges_a-edges_b).mean()), 'coarseError': coarse,
            'worstRegions': sorted(tiles, key=lambda t: t['error'], reverse=True)[:4]}


def viewport(root):
    try:
        values = [float(x) for x in re.split(r'[\s,]+', root.get('viewBox', '').strip())]
        if len(values) == 4 and all(math.isfinite(x) for x in values) and values[2] > 0 and values[3] > 0:
            return values
    except ValueError:
        pass
    return None


def analyze(uri, svg, padded=False, correct=True):
    source = normalized(uri)
    if padded:
        reference = ImageOps.pad(source, (512,512), method=Image.Resampling.BICUBIC, color='white')
    else:
        reference = source.copy(); reference.thumbnail((512,512))
    baseline = raster(svg, *reference.size)
    before = compare(reference, baseline)
    root = XML.fromstring(svg)
    view = viewport(root)
    changes = []
    # Deliberately refuse complex compositing, CSS, reuse and transformed coordinates.
    # Their original geometry remains untouched and quality is reported for review.
    risky = any(n.tag.rsplit('}',1)[-1] in ('mask','clipPath','use','defs','style') or
                any(k in n.attrib for k in ('transform','style','clip-path','mask','opacity','fill-opacity')) or
                n.get('stroke','none') != 'none' for n in root.iter())
    aspect = source.width/source.height
    expected_aspect = 1 if padded else aspect
    if correct and view and not risky and abs(view[2]/view[3]-expected_aspect) < .001:
        scale = min(view[2]/source.width, view[3]/source.height)
        offset = (view[0]+(view[2]-source.width*scale)/2, view[1]+(view[3]-source.height*scale)/2)
        candidates = circles(source)
        parents = {child:parent for parent in root.iter() for child in parent}
        def paint(node):
            current = node
            while current is not None:
                if 'fill' in current.attrib:
                    return current.get('fill')
                current = parents.get(current)
            return 'black'
        def rgb_color(paint):
            try:
                color = ImageColor.getrgb(paint)
                return color if len(color) == 3 else None
            except (ValueError,TypeError):
                return None
        # Match each generated leaf using its actual raster footprint, not path command guesses.
        for node in list(root.iter())[:257]:
            if node.tag.rsplit('}',1)[-1] not in ('path','ellipse','circle') or len(node):
                continue
            fill = paint(node)
            rgb = rgb_color(fill)
            if rgb is None:
                continue
            matches = [c for c in candidates if max(abs(a-b) for a,b in zip(rgb,c['color'])) <= 18]
            if len(matches) != 1:
                continue
            circle = matches[0]
            isolated = XML.Element(root.tag, root.attrib)
            clone = XML.fromstring(XML.tostring(node))
            clone.set('fill',fill)
            isolated.append(clone)
            footprint = np.asarray(raster(XML.tostring(isolated,encoding='unicode'), *reference.size))
            mask = np.max(np.abs(footprint.astype(float)-np.array(rgb)),axis=2) < 32
            yy, xx = np.where(mask)
            if not len(xx):
                continue
            expected_cx = (offset[0]+circle['cx']*scale-view[0])*reference.width/view[2]
            expected_cy = (offset[1]+circle['cy']*scale-view[1])*reference.height/view[3]
            expected_r = circle['r']*scale*reference.width/view[2]
            if abs((xx.min()+xx.max()+1)/2-expected_cx) > expected_r*.25 or abs((yy.min()+yy.max()+1)/2-expected_cy) > expected_r*.25:
                continue
            if max(abs((xx.max()-xx.min()+1)/(2*expected_r)-1),abs((yy.max()-yy.min()+1)/(2*expected_r)-1)) > .25:
                continue
            # Any other leaf with a similar color is ambiguous (including split/overlapping shapes).
            siblings = [n for n in root.iter() if n is not node and rgb_color(paint(n)) == rgb and n.tag.rsplit('}',1)[-1] in ('path','ellipse','circle')]
            if siblings:
                continue
            old_tag, old_attrib = node.tag, dict(node.attrib)
            node.tag = '{'+SVG+'}circle'
            node.attrib.clear(); node.set('fill', fill)
            for key, number in (('cx',offset[0]+circle['cx']*scale),('cy',offset[1]+circle['cy']*scale),('r',circle['r']*scale)):
                node.set(key, format(number,'.8g'))
            proposed = XML.tostring(root, encoding='unicode')
            rendered = raster(proposed, *reference.size)
            after = compare(reference, rendered)
            x0,x1 = max(0,math.floor(expected_cx-expected_r*1.4)),min(reference.width,math.ceil(expected_cx+expected_r*1.4))
            y0,y1 = max(0,math.floor(expected_cy-expected_r*1.4)),min(reference.height,math.ceil(expected_cy+expected_r*1.4))
            ref = np.asarray(reference).astype(float)
            local_before = np.abs(ref[y0:y1,x0:x1]-np.asarray(baseline)[y0:y1,x0:x1]).mean()
            local_after = np.abs(ref[y0:y1,x0:x1]-np.asarray(rendered)[y0:y1,x0:x1]).mean()
            if after['meanAbsoluteError'] < before['meanAbsoluteError']-.0001 and local_after < local_before*.98:
                changes.append({'kind':'source-circle','cx':circle['cx'],'cy':circle['cy'],'radius':circle['r']})
                svg, baseline, before = proposed, rendered, after
                candidates.remove(circle)
            else:
                node.tag = old_tag; node.attrib.clear(); node.attrib.update(old_attrib)
    quality = compare(reference, baseline)
    quality['comparisonWidth'], quality['comparisonHeight'] = reference.size
    quality['alignment'] = 'isotropic-square-padding' if padded else 'original-aspect'
    quality['textElements'] = sum(n.tag.rsplit('}',1)[-1] == 'text' for n in root.iter())
    quality['textFidelity'] = 'not-evaluated'
    return {'svg':validate_svg(svg),'quality':quality,'transformations':changes,'pipelineRevision':PIPELINE}


def trace(uri):
    import vtracer
    source = normalized(uri)
    data = io.BytesIO(); source.save(data,format='PNG')
    config = vtracer.Config(mode='spline', filter_speckle=4, path_precision=2)
    svg = config.convert_bytes(data.getvalue())
    svg = re.sub(r'<\?xml[^>]*\?>', '', svg).strip()
    root = XML.fromstring(svg)
    root.set('viewBox',f'0 0 {source.width} {source.height}')
    root.set('preserveAspectRatio','xMidYMid meet')
    return XML.tostring(root,encoding='unicode')


def main():
    # In addition to systemd limits: malformed static SVGs cannot pin the worker indefinitely.
    resource.setrlimit(resource.RLIMIT_AS,(1536*1024**2,1536*1024**2))
    resource.setrlimit(resource.RLIMIT_CPU,(15,15))
    value = json.loads(sys.stdin.buffer.read(8*1024**2+1))
    started = time.monotonic()
    svg = trace(value['image']) if value.get('trace') else value['svg']
    result = analyze(value['image'],svg,padded=value.get('padded',False))
    if value.get('trace'):
        result['rawSvg'] = svg
    result['analysisMs'] = (time.monotonic()-started)*1000
    print(json.dumps(result,allow_nan=False))

if __name__ == '__main__':
    main()
