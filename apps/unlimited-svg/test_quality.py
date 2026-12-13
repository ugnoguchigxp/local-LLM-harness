import base64
import io
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image, ImageChops, ImageDraw
from contract import Rejected
from quality import analyze, circles, raster, trace
from server import TraceWorker, Worker

BLUE = '#1976d2'
BAD = 'M491 504A177 177 0 1 1 140 504 177 177 0 1 1 491 504Z'

def fixture(shape='circle', transparent=False):
    image = Image.new('RGBA' if transparent else 'RGB',(240,160),(255,255,255,0) if transparent else 'white')
    draw = ImageDraw.Draw(image)
    if shape == 'circle': draw.ellipse((33,37,114,118),fill=BLUE)
    elif shape == 'ellipse': draw.ellipse((33,27,114,128),fill=BLUE)
    elif shape == 'ring': draw.ellipse((33,37,114,118),outline=BLUE,width=8)
    elif shape == 'square': draw.rectangle((33,37,114,118),fill=BLUE)
    elif shape == 'lens':
        # A curved lens squashed to square bounds still must not become a circle.
        left=Image.new('L',(260,200));right=left.copy()
        ImageDraw.Draw(left).ellipse((0,10,180,190),fill=255)
        ImageDraw.Draw(right).ellipse((80,10,260,190),fill=255)
        mask=ImageChops.darker(left,right)
        mask=mask.crop(mask.getbbox()).resize((82,82),Image.Resampling.NEAREST)
        image.paste(BLUE,(33,37,115,119),mask)
    data = io.BytesIO(); image.save(data,format='PNG')
    return image.convert('RGB'),'data:image/png;base64,'+base64.b64encode(data.getvalue()).decode()

def svg(path=BAD,extra='',attrs=''):
    return f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1024 1024" {attrs}><path fill="{BLUE}" d="{path}"/>{extra}</svg>'

def bbox(image):
    a=np.asarray(image)
    yy,xx=np.where((a[:,:,2]>a[:,:,0]*1.3)&(a[:,:,2]>a[:,:,1]*1.1)&(a[:,:,2]>100))
    return xx.max()-xx.min()+1,yy.max()-yy.min()+1

class QualityTests(unittest.TestCase):
    def test_reported_arc_corrects_only_when_source_is_circle(self):
        image,uri=fixture()
        width,height=bbox(raster(svg(),1024,1024))
        self.assertAlmostEqual(width,354,delta=1)
        self.assertEqual(height,400)
        result=analyze(uri,svg(),padded=True)
        self.assertEqual(len(result['transformations']),1)
        width,height=bbox(raster(result['svg'],1024,1024))
        self.assertLess(abs(height/width-1),.02)
        self.assertLess(result['quality']['meanAbsoluteError'],analyze(uri,svg(),padded=True,correct=False)['quality']['meanAbsoluteError'])
        # The corrected circle stays within one original pixel of the measured source center/radius.
        circle=result['transformations'][0]
        self.assertAlmostEqual(circle['cx'],74,delta=1)
        self.assertAlmostEqual(circle['cy'],78,delta=1)
        self.assertAlmostEqual(circle['radius'],41,delta=1)
    def test_circle_sizes_and_positions(self):
        for cx,cy,r in ((30,32,14),(170,103,25),(102,71,38)):
            image=Image.new('RGB',(240,160),'white');ImageDraw.Draw(image).ellipse((cx-r,cy-r,cx+r-1,cy+r-1),fill=BLUE)
            buffer=io.BytesIO();image.save(buffer,format='PNG')
            uri='data:image/png;base64,'+base64.b64encode(buffer.getvalue()).decode()
            path=f'M{cx+r} {cy}A{r*1.02} {r*1.02} 0 1 1 {cx-r} {cy} {r*1.02} {r*1.02} 0 1 1 {cx+r} {cy}Z'
            original=f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 240 160"><path fill="{BLUE}" d="{path}"/></svg>'
            result=analyze(uri,original)
            self.assertEqual(len(result['transformations']),1)
            width,height=bbox(raster(result['svg'],960,640))
            self.assertLess(abs(height/width-1),.02)
    def test_named_short_and_inherited_colors(self):
        for paint in ('#00f','blue','rgb(0,0,255)'):
            image=Image.new('RGB',(240,160),'white');ImageDraw.Draw(image).ellipse((33,37,114,118),fill='blue')
            data=io.BytesIO();image.save(data,format='PNG')
            uri='data:image/png;base64,'+base64.b64encode(data.getvalue()).decode()
            original=f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1024 1024"><g fill="{paint}"><path d="{BAD}"/></g></svg>'
            result=analyze(uri,original,padded=True)
            self.assertEqual(len(result['transformations']),1,paint)
            self.assertIn('<circle',result['svg'])
    def test_negative_shapes_and_complex_compositing_are_untouched(self):
        for shape in ('ellipse','ring','square','lens'):
            image,uri=fixture(shape)
            self.assertFalse(circles(image),shape)
            self.assertEqual(analyze(uri,svg(),padded=True)['svg'],svg(),shape)
        _,uri=fixture()
        for attrs,extra in [('transform="scale(1 1.1)"',''),('','<defs><clipPath id="c"><circle r="1"/></clipPath></defs>'),('stroke="black"',''),('opacity=".5"','')]:
            original=svg(extra=extra,attrs=attrs)
            self.assertEqual(analyze(uri,original,padded=True)['svg'],original)
        original=svg(extra='<circle fill="#1976d2" cx="900" cy="900" r="5"/>')
        self.assertEqual(analyze(uri,original,padded=True)['svg'],original)
    def test_trace_native_resolution_preserves_aspect_and_transparency(self):
        for transparent in (False,True):
            _,uri=fixture(transparent=transparent)
            result=analyze(uri,trace(uri))
            self.assertIn('viewBox="0 0 240 160"',result['svg'])
            width,height=bbox(raster(result['svg'],1024,1024))
            self.assertLess(abs(height/width-1),.02)
            self.assertEqual(result['quality']['alignment'],'original-aspect')
    def test_generative_worker_applies_correction_without_breaking_v1_and_reports_v2(self):
        import threading
        import tempfile
        from unittest.mock import Mock
        worker=Worker.__new__(Worker)
        worker.lock=threading.Lock();worker.process=Mock();worker.process.poll.return_value=None
        worker.call=Mock(return_value={'choices':[{'message':{'content':svg()},'finish_reason':'stop'}],
            'usage':{'prompt_tokens':1060,'completion_tokens':100},
            'timings':{'prompt_ms':1,'predicted_ms':2,'predicted_per_second':50}})
        _,uri=fixture()
        with tempfile.TemporaryDirectory() as directory:
            worker.config={'sourceRevision':'a'*40,'auditDirectory':directory}
            legacy=worker.convert({'model':'unlimited-svg','image':uri})
            self.assertNotIn('quality',legacy)
            self.assertEqual(legacy['contractVersion'],'larm.image-vectorization.v1')
            self.assertIn('<circle',legacy['svg'])
            result=worker.convert({'model':'unlimited-svg','image':uri},True)
            self.assertEqual(result['diagnostics']['parameters']['temperature'],.6)
            self.assertEqual(result['diagnostics']['parameters']['maxNewTokens'],16384)
            self.assertEqual(result['diagnostics']['finishReason'],'stop')
            records=[json.loads(p.read_text()) for p in Path(directory).glob('*.json')]
            self.assertTrue(any(r.get('rawSvg')==svg() for r in records))
            self.assertTrue(any(r.get('svg')==result['svg'] for r in records))
            worker.call.return_value['choices'][0]['finish_reason']='length'
            with self.assertRaises(Rejected) as failure: worker.convert({'model':'unlimited-svg','image':uri},True)
            self.assertEqual(failure.exception.code,'generation_truncated')
            self.assertTrue(any(json.loads(p.read_text()).get('finishReason')=='length' for p in Path(directory).glob('*.json')))
    def test_trace_worker_honest_usage_and_input_contract(self):
        _,uri=fixture()
        worker=TraceWorker({'sourceRevision':'a'*40})
        result=worker.convert({'model':'vtracer','image':uri},True)
        self.assertIsNone(result['usage'])
        self.assertEqual(result['execution'],{'backend':'vtracer','device':'CPU'})
        self.assertEqual(result['quality']['status'],'review-required')
        self.assertEqual(result['diagnostics']['finishReason'],'complete')
        with self.assertRaises(Rejected): worker.convert({'model':'vtracer','image':uri,'temperature':0},True)
        with self.assertRaises(Rejected): worker.convert({'model':'vtracer','image':uri})
    def test_sandbox_times_out_without_inventing_quality(self):
        from server import analyze_image
        _,uri=fixture()
        with patch('server.subprocess.run',side_effect=subprocess.TimeoutExpired('quality',25)):
            result=analyze_image({'image':uri,'svg':svg(),'padded':True})
            self.assertEqual(result['svg'],svg())
            self.assertEqual(result['quality']['status'],'unavailable')
            with self.assertRaises(Rejected): analyze_image({'image':uri,'trace':True})
    def test_diagnostics_retention_and_expiry(self):
        import tempfile
        import os
        from server import audit
        from prune_diagnostics import prune
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); records=root/'trace'
            for i in range(20):
                audit({'auditDirectory':str(records)},{'requestId':str(i),'rawSvg':'safe'})
            self.assertEqual(len(list(records.glob('*.json'))),16)
            expired=next(records.glob('*.json'))
            os.utime(expired,(0,0));prune(root,now=90000)
            self.assertFalse(expired.exists())
            self.assertEqual(records.stat().st_mode&0o777,0o700)
            self.assertTrue(all(path.stat().st_mode&0o777==0o600 for path in records.glob('*.json')))
    def test_exif_normalization(self):
        image,_=fixture(); exif=Image.Exif();exif[274]=6
        data=io.BytesIO();image.save(data,format='JPEG',exif=exif)
        uri='data:image/jpeg;base64,'+base64.b64encode(data.getvalue()).decode()
        from quality import normalized
        self.assertEqual(normalized(uri).size,(160,240))

if __name__ == '__main__': unittest.main()
