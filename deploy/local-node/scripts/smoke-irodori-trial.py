#!/usr/bin/env python3
"""Exercise the temporary TTS via HTTP without printing credentials or input text."""
import argparse
from array import array
import hashlib
import io
import json
from pathlib import Path
import shlex
import statistics
import time
import urllib.request
import urllib.error
import wave

parser=argparse.ArgumentParser()
parser.add_argument('--base-url',default='http://127.0.0.1:9810')
parser.add_argument('--output',type=Path,required=True)
parser.add_argument('--requests',type=int,default=20)
parser.add_argument('--authenticated',action='store_true')
args=parser.parse_args();args.output.mkdir(parents=True,exist_ok=True)
headers={'Content-Type':'application/json'}
if args.authenticated:
 for line in Path('/etc/larm/larm.env').read_text().splitlines():
  key,sep,value=line.partition('=')
  if key.strip()=='LARM_API_TOKEN' and sep:
   headers['Authorization']='Bearer '+shlex.split(value)[0]
 if 'Authorization' not in headers:raise RuntimeError('API credential unavailable')
http=urllib.request.build_opener(urllib.request.ProxyHandler({}))
def request(path,body=None):
 req=urllib.request.Request(args.base_url+path,data=json.dumps(body,ensure_ascii=False).encode() if body is not None else None,headers=headers)
 started=time.perf_counter()
 try:
  with http.open(req,timeout=90) as r:return r.status,dict(r.headers),r.read(),time.perf_counter()-started
 except urllib.error.HTTPError as r:return r.code,dict(r.headers),r.read(),time.perf_counter()-started
texts=['お待たせしました。準備はできています。それでは、落ち着いて始めましょう。',
       'はい、わかりました。続けてお話しください。',
       '明日の会議は午前十時からです。資料を確認しておきましょう。',
       '少しずつ整理していきましょう。まずは、気になっていることを教えてください。']
report={'base_url':args.base_url,'results':[]}
for i in range(args.requests):
 fmt='wav' if i%2==0 else 'pcm';voice=['Kasukabe_Tsumugi','11','irodori-resonant-b'][i%3]
 status,rh,body,elapsed=request('/v1/audio/speech',{'model':'voicevox-core','input':texts[i%4],'voice':voice,'response_format':fmt})
 assert status==200,(i,status,body[:300])
 if fmt=='wav':
  with wave.open(io.BytesIO(body),'rb') as f:
   assert (f.getframerate(),f.getnchannels(),f.getsampwidth())==(24000,1,2)
   pcm=f.readframes(f.getnframes())
 else:
  assert rh.get('X-Audio-Sample-Rate',rh.get('x-audio-sample-rate'))=='24000',rh
  assert len(body)%2==0
  pcm=body
 samples=array('h',pcm);assert samples and max(map(abs,samples))>100
 assert max(map(abs,samples))<32767
 (args.output/f'turn-{i:02d}.{fmt}').write_bytes(body)
 row={'turn':i,'format':fmt,'voice_alias':voice,'seconds':elapsed,'audio_seconds':len(pcm)/48000,'pcm_sha256':hashlib.sha256(pcm).hexdigest(),'peak':max(map(abs,samples))/32768,'status':status}
 report['results'].append(row)
 # Preserve a WAV with the original benchmark text for ASR and golden comparison.
 if i==0:(args.output/'sample.wav').write_bytes(body)
for body,expected in [({'stream':True},400),({'style':'sweet'},400),({'intonation_scale':1.2},422)]:
 status,_,_,_=request('/v1/audio/speech',{'model':'voicevox-core','input':'確認です。',**body});assert status==expected,(body,status)
status,_,body,_=request('/v1/audio/voices?model=voicevox-core');assert status==200,(status,body[:200])
catalog=json.loads(body);assert catalog['default_voice']=='Kasukabe_Tsumugi'
assert {'Shikoku_Metan','Zundamon','Kasukabe_Tsumugi','Amehare_Hau','Kurono_Takehiro','Kenzaki_Mesuo'}.issubset({v['id'] for v in catalog['voices']})
report['voice_catalog']=catalog
report['median_seconds']=statistics.median(r['seconds'] for r in report['results'])
report['max_seconds']=max(r['seconds'] for r in report['results'])
report['all_successful']=True
(args.output/'summary.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
print(json.dumps({'requests':len(report['results']),'median_seconds':report['median_seconds'],'max_seconds':report['max_seconds'],'all_successful':True},indent=2))
