"""One LARM-owned systemd worker and its private, authenticated llama.cpp child."""
import base64
import hashlib
import json
import os
import re
from pathlib import Path
import secrets
import signal
import sys
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from contract import MODEL, REVISION, Rejected, prepare, extract_svg
from quality import PIPELINE

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def strict_json(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError('duplicate key')
            result[key] = value
        return result
    return json.loads(raw, object_pairs_hook=pairs, parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))


def analyze_image(value):
    try:
        completed = subprocess.run([sys.executable, '-B', str(Path(__file__).with_name('quality.py'))],
            input=json.dumps(value).encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=25,
            env={**os.environ, 'OPENBLAS_NUM_THREADS':'1', 'OMP_NUM_THREADS':'1'})
        if completed.returncode or len(completed.stdout) > 4*1024**2:
            raise ValueError('analysis failed')
        return strict_json(completed.stdout)
    except (subprocess.TimeoutExpired, ValueError):
        if value.get('trace'):
            raise Rejected('trace_or_analysis_failed', 502) from None
        return {'svg':value['svg'], 'quality':{'status':'unavailable','calibrated':False},
                'transformations':[], 'pipelineRevision':PIPELINE}


def audit(config, value):
    """Private bounded diagnostics, never HTTP credentials; no raw input image retention."""
    directory = config.get('auditDirectory')
    if not directory:
        return
    value = dict(value)
    if isinstance(value.get('rawSvg'),str) and len(value['rawSvg'].encode()) > 2*1024**2:
        value['rawSvg'] = None
        value['rawSvgOmitted'] = 'size-limit'
    root = Path(directory)
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    if root.is_symlink():
        raise RuntimeError('unsafe_audit_directory')
    files = sorted(root.glob('*.json'),key=lambda p:p.stat().st_mtime,reverse=True)
    now = time.time()
    for index,path in enumerate(files):
        if index >= 15 or now-path.stat().st_mtime > 86400:
            path.unlink()
    destination = root/(value['requestId']+'.json')
    with open(destination,'x',opener=lambda path,flags:os.open(path,flags,0o600)) as stream:
        json.dump(value,stream,allow_nan=False)


def diagnostic(config, value):
    try:
        audit(config,value)
    except (OSError,ValueError,RuntimeError):
        # An audit-storage fault must not become a successful-looking missing record.
        print('svg_diagnostics_write_failed',file=sys.stderr,flush=True)


def digest(value):
    return hashlib.sha256(value.encode() if isinstance(value,str) else value).hexdigest()


def enrich(response, analysis, record, v2):
    response['svg'] = analysis['svg']
    if v2:
        response['contractVersion'] = 'larm.image-vectorization.v2'
        response.update({'method':'generative','quality':analysis['quality'],
            'transformations':analysis['transformations'], 'diagnostics':record})
    return response


class Worker:
    def __init__(self, config):
        self.lock = threading.Lock()
        self.config = config
        for asset in config['assets']:
            path = Path(asset['path'])
            if not path.is_file() or path.is_symlink() or path.stat().st_size != asset['bytes']:
                raise RuntimeError('asset_identity_mismatch')
            with path.open('rb') as stream:
                if hashlib.file_digest(stream, 'sha256').hexdigest() != asset['sha256']:
                    raise RuntimeError('asset_checksum_mismatch')
        self.private = tempfile.TemporaryDirectory(prefix='larm-unlimited-svg-')
        key = Path(self.private.name) / 'api-key'
        self.token = secrets.token_hex(32)
        key.write_text(self.token); key.chmod(0o600)
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        self.base = 'http://127.0.0.1:' + str(config['enginePort'])
        self.process = subprocess.Popen([config['engine'], '-m', config['model'], '--mmproj', config['projector'],
            '--host', '127.0.0.1', '--port', str(config['enginePort']), '--alias', MODEL, '--api-key-file', str(key),
            '--device', 'ROCm0', '--ctx-size', '32768', '--parallel', '1', '--n-gpu-layers', '999', '--flash-attn', 'on',
            '--threads', '8', '--threads-batch', '8', '--cache-ram', '0', '--no-context-shift', '--no-webui', '--verbosity', '3'], stdin=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline and self.process.poll() is None:
                try:
                    if self.call('/health', None, 2).get('status') == 'ok':
                        return
                except Exception:
                    pass
                time.sleep(0.1)
            raise RuntimeError('engine_start_failed')
        except BaseException:
            self.close()
            raise

    def call(self, path, data, timeout):
        request = urllib.request.Request(self.base + path, data=json.dumps(data).encode() if data is not None else None,
            headers={'authorization': 'Bearer ' + self.token, 'content-type': 'application/json'})
        with self.opener.open(request, timeout=timeout) as response:
            raw = response.read(8 * 1024 ** 2 + 1)
            if len(raw) > 8 * 1024 ** 2:
                raise Rejected('engine_response_too_large', 502)
            return strict_json(raw)

    def convert(self, value, v2=False, gateway_request_id=None):
        if not self.lock.acquire(blocking=False):
            raise Rejected('provider_busy', 429)
        watchdog = None
        started_record = None
        expired = threading.Event()
        try:
            start = time.monotonic()
            request, image, uri = prepare(value, v2=v2)
            request_id = secrets.token_hex(16)
            prepared = time.monotonic()
            started_record = {'requestId':request_id+'-request','inputSha256':digest(base64.b64decode(value['image'].split(',',1)[1])),
                'preparedSha256':digest(base64.b64decode(uri.split(',',1)[1])), 'model':MODEL,'modelRevision':REVISION,
                'sourceRevision':getattr(self,'config',{}).get('sourceRevision','unknown'),'pipelineRevision':PIPELINE,
                'engineRevision':'ce94c097bc2e6d8023728ce9f85de8247264d8b7','parameters':{**request,'seed':42,'topP':1,'topK':0,'minP':0,'repeatPenalty':1},
                'finishReason':'pending'}
            if gateway_request_id:
                started_record['gatewayRequestId'] = gateway_request_id
            diagnostic(getattr(self,'config',{}),started_record)
            # Killing the child enforces the GPU deadline even if HTTP cancellation stalls.
            def deadline():
                expired.set()
                if self.process.poll() is None:
                    self.process.kill()
            watchdog = threading.Timer(240, deadline)
            watchdog.daemon = True; watchdog.start()
            result = self.call('/v1/chat/completions', {'model': MODEL, 'messages': [{'role': 'user', 'content': [
                {'type': 'image_url', 'image_url': {'url': uri}}, {'type': 'text', 'text': ' SVG:'}]}],
                'temperature': request['temperature'], 'top_p': 1, 'top_k': 0, 'min_p': 0,
                'repeat_penalty': 1, 'seed': 42, 'max_tokens': request['maxNewTokens'], 'stream': False, 'cache_prompt': False}, 245)
            inferred = time.monotonic()
            if expired.is_set():
                raise Rejected('generation_timeout', 504)
            choice = result['choices'][0]
            record = {'requestId':request_id,'inputSha256':digest(base64.b64decode(value['image'].split(',',1)[1])),
                'preparedSha256':digest(base64.b64decode(uri.split(',',1)[1])),
                'rawSvgSha256':digest(choice['message'].get('content','')),
                'pipelineRevision':PIPELINE,'sourceRevision':getattr(self,'config',{}).get('sourceRevision','unknown'),
                'engineRevision':'ce94c097bc2e6d8023728ce9f85de8247264d8b7', 'finishReason':choice['finish_reason'],
                'parameters':{**request,'seed':42,'topP':1,'topK':0,'minP':0,'repeatPenalty':1}}
            if gateway_request_id:
                record['gatewayRequestId'] = gateway_request_id
            diagnostic(getattr(self,'config',{}),{**record,'model':MODEL,'modelRevision':REVISION,'rawSvg':choice['message'].get('content','')})
            svg = extract_svg(choice['message']['content'], choice['finish_reason'])
            analysis = analyze_image({'image':value['image'],'svg':svg,'padded':True})
            record['outputSvgSha256'] = digest(analysis['svg'])
            timings, usage = result['timings'], result['usage']
            if type(usage['completion_tokens']) is not int or not 1 <= usage['completion_tokens'] <= request['maxNewTokens']:
                raise Rejected('invalid_engine_usage', 502)
            response = {'contractVersion': 'larm.image-vectorization.v1', 'model': MODEL, 'modelRevision': REVISION,
                'svg': svg, 'image': image, 'truncated': False,
                'usage': {'inputTokens': usage['prompt_tokens'], 'outputTokens': usage['completion_tokens']},
                'timings': {'preprocessMs': (prepared - start) * 1000, 'inferenceMs': (inferred - prepared) * 1000,
                    'promptMs': timings['prompt_ms'], 'generationMs': timings['predicted_ms'],
                    'tokensPerSecond': timings['predicted_per_second'], 'totalMs': (time.monotonic() - start) * 1000},
                'execution': {'backend': 'llama.cpp', 'llmDevice': 'ROCm0', 'visionDevice': 'ROCm0', 'quantization': 'Q8_0',
                    'projector': 'BF16', 'imageSize': 2048, 'flashAttention': True, 'visionFlashAttention': False}}
            diagnostic(getattr(self,'config',{}),{**record,'requestId':request_id+'-result','model':MODEL,'modelRevision':REVISION,
                'rawSvg':svg,'svg':analysis['svg'],'quality':analysis['quality'],'transformations':analysis['transformations']})
            return enrich(response,analysis,record,v2)
        except Rejected as error:
            if started_record:
                diagnostic(getattr(self,'config',{}),{**started_record,'requestId':request_id+'-failure','finishReason':error.code})
            raise
        except (TimeoutError, urllib.error.URLError, KeyError, ValueError, IndexError, TypeError):
            if started_record:
                diagnostic(getattr(self,'config',{}),{**started_record,'requestId':request_id+'-failure',
                    'finishReason':'generation_timeout' if expired.is_set() else 'engine_response_invalid'})
            if expired.is_set():
                raise Rejected('generation_timeout', 504) from None
            raise Rejected('engine_unavailable' if self.process.poll() is not None else 'engine_response_invalid', 502) from None
        finally:
            if watchdog:
                watchdog.cancel()
            self.lock.release()

    def close(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(10)
            except subprocess.TimeoutExpired:
                self.process.kill(); self.process.wait()
        self.private.cleanup()


class TraceWorker:
    def __init__(self,config):
        self.config, self.lock = config, threading.Lock()
        self.process = self
    def poll(self):
        return None
    def close(self):
        pass
    def convert(self,value,v2=False,gateway_request_id=None):
        if not v2:
            raise Rejected('unsupported_contract',400)
        if not self.lock.acquire(blocking=False):
            raise Rejected('provider_busy',429)
        try:
            start = time.monotonic()
            if not isinstance(value,dict) or set(value) != {'model','image'}:
                raise Rejected('invalid_image_vectorization_request')
            request,image,_ = prepare(value,model='vtracer',v2=True)
            analysis = analyze_image({'image':value['image'],'trace':True})
            record = {'requestId':secrets.token_hex(16),'inputSha256':digest(base64.b64decode(value['image'].split(',',1)[1])),
                'outputSvgSha256':digest(analysis['svg']), 'pipelineRevision':PIPELINE,
                'sourceRevision':self.config.get('sourceRevision','unknown'),'engineRevision':'vtracer-1.0.0',
                'finishReason':'complete','parameters':{'mode':'spline','filterSpeckle':4,'pathPrecision':2}}
            if gateway_request_id:
                record['gatewayRequestId'] = gateway_request_id
            record['rawSvgSha256'] = digest(analysis['rawSvg'])
            diagnostic(self.config,{**record,'rawSvg':analysis['rawSvg'],'svg':analysis['svg'],'quality':analysis['quality']})
            return {'contractVersion':'larm.image-vectorization.v2','method':'trace','model':'vtracer','modelRevision':'1.0.0',
                'svg':analysis['svg'],'image':image,'truncated':False,'usage':None,
                'timings':{'totalMs':(time.monotonic()-start)*1000}, 'execution':{'backend':'vtracer','device':'CPU'},
                'quality':analysis['quality'],'transformations':analysis['transformations'],'diagnostics':record}
        finally:
            self.lock.release()


def main():
    config = json.loads(Path(os.environ['UNLIMITED_SVG_CONFIG']).read_text())
    worker = TraceWorker(config) if config.get('method') == 'trace' else Worker(config)
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass
        def respond(self, value, status=200):
            data = json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
            self.send_response(status); self.send_header('content-type', 'application/json')
            self.send_header('content-length', str(len(data))); self.send_header('cache-control', 'no-store')
            self.send_header('x-content-type-options', 'nosniff'); self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass
        def do_GET(self):
            if self.path != '/health':
                self.respond({'error': {'code': 'not_found', 'message': 'not_found'}}, 404); return
            ready = worker.process.poll() is None
            self.respond({'status': 'ok' if ready else 'failed', 'model': 'vtracer' if config.get('method') == 'trace' else MODEL}, 200 if ready else 503)
        def do_POST(self):
            try:
                if self.path not in ('/v1/images/vectorize','/v2/images/vectorize'):
                    raise Rejected('not_found', 404)
                if self.headers.get_content_type() != 'application/json':
                    raise Rejected('unsupported_media_type', 415)
                if self.headers.get('transfer-encoding') or len(self.headers.get_all('content-length', [])) != 1:
                    raise Rejected('content_length_required', 411)
                length = int(self.headers['content-length'])
                if not 1 <= length <= 6 * 1024 ** 2:
                    raise Rejected('body_too_large', 413)
                self.connection.settimeout(15)
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise Rejected('invalid_request')
                value = strict_json(raw)
                gateway_id = self.headers.get('x-request-id','')
                gateway_id = gateway_id if re.fullmatch(r'[A-Za-z0-9._:-]{1,128}',gateway_id) else None
                self.respond(worker.convert(value,v2=self.path.startswith('/v2/'),gateway_request_id=gateway_id))
            except Rejected as error:
                self.respond({'error': {'code': error.code, 'message': error.code}}, error.status)
            except (ValueError, UnicodeError, TimeoutError):
                self.respond({'error': {'code': 'invalid_request', 'message': 'invalid_request'}}, 400)
            except Exception:
                self.respond({'error': {'code': 'provider_error', 'message': 'provider_error'}}, 500)
    server = ThreadingHTTPServer(('127.0.0.1', config['port']), Handler)
    server.daemon_threads = True
    def stop(*_):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, stop); signal.signal(signal.SIGINT, stop)
    try:
        server.serve_forever(poll_interval=0.1)
    finally:
        server.server_close(); worker.close()

if __name__ == '__main__':
    main()
