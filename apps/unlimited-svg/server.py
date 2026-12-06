"""One LARM-owned systemd worker and its private, authenticated llama.cpp child."""
import hashlib
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from contract import MODEL, REVISION, Rejected, prepare, extract_svg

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
            '--threads', '8', '--threads-batch', '8', '--cache-ram', '0', '--no-webui', '--verbosity', '3'], stdin=subprocess.DEVNULL)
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

    def convert(self, value):
        if not self.lock.acquire(blocking=False):
            raise Rejected('provider_busy', 429)
        watchdog = None
        expired = threading.Event()
        try:
            start = time.monotonic()
            request, image, uri = prepare(value)
            prepared = time.monotonic()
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
            svg = extract_svg(choice['message']['content'], choice['finish_reason'])
            timings, usage = result['timings'], result['usage']
            if type(usage['completion_tokens']) is not int or not 1 <= usage['completion_tokens'] <= request['maxNewTokens']:
                raise Rejected('invalid_engine_usage', 502)
            return {'contractVersion': 'larm.image-vectorization.v1', 'model': MODEL, 'modelRevision': REVISION,
                'svg': svg, 'image': image, 'truncated': False,
                'usage': {'inputTokens': usage['prompt_tokens'], 'outputTokens': usage['completion_tokens']},
                'timings': {'preprocessMs': (prepared - start) * 1000, 'inferenceMs': (inferred - prepared) * 1000,
                    'promptMs': timings['prompt_ms'], 'generationMs': timings['predicted_ms'],
                    'tokensPerSecond': timings['predicted_per_second'], 'totalMs': (time.monotonic() - start) * 1000},
                'execution': {'backend': 'llama.cpp', 'llmDevice': 'ROCm0', 'visionDevice': 'ROCm0', 'quantization': 'Q8_0',
                    'projector': 'BF16', 'imageSize': 2048, 'flashAttention': True, 'visionFlashAttention': False}}
        except Rejected:
            raise
        except (TimeoutError, urllib.error.URLError, KeyError, ValueError, IndexError, TypeError):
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


def main():
    config = json.loads(Path(os.environ['UNLIMITED_SVG_CONFIG']).read_text())
    worker = Worker(config)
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
            self.respond({'status': 'ok' if ready else 'failed', 'model': MODEL}, 200 if ready else 503)
        def do_POST(self):
            try:
                if self.path != '/v1/images/vectorize':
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
                self.respond(worker.convert(value))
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
