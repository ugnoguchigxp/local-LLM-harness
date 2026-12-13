#!/usr/bin/env python3
"""Generate explicit voice/latency acceptance samples without changing services."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import time
import wave


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--mode', choices=['eager', 'prepared', 'compiled'], required=True)
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[3]
    output = args.output.resolve()
    if output == repo or repo in output.parents:
        parser.error('Results must be outside the source repository')
    output.mkdir(parents=True, exist_ok=False)
    os.environ['AUDIO8_INFERENCE_MODE'] = args.mode
    os.environ.setdefault('HF_HUB_OFFLINE', '1')
    sys.path.insert(0, str(repo/'apps/audio8-tts'))
    from fastapi.testclient import TestClient
    from audio8_api import create_app

    corpus = [('short', '承知しました。'),
              ('medium', 'お帰りなさいませ。本日も一日、お疲れさまでございました。'),
              ('long', '本日の予定を確認いたします。午前中は資料を整理し、午後は会議の準備を進めます。必要なことがございましたら、お申し付けください。')]
    cases = [('first-short', corpus[0][1], None)]
    cases += [(name, text, None) for name, text in corpus]
    cases += [('legacy-01', corpus[0][1], 'audio8-ja-01'),
              ('legacy-02', corpus[0][1], 'audio8-ja-02')]
    cases += [('repeat-'+name, text, None) for name, text in corpus]
    (output/'corpus.json').write_text(json.dumps(cases, ensure_ascii=False, indent=2))
    app = create_app()
    start = time.perf_counter()
    with TestClient(app) as client, (output/'measurements.jsonl').open('x') as records:
        engine = app.state.engine
        manifest = repo/'apps/audio8-tts/voice-manifest.json'
        evidence = dict(mode=args.mode, load_s=time.perf_counter()-start,
                        voice_manifest_sha256=hashlib.sha256(manifest.read_bytes()).hexdigest(),
                        default_voice=engine.default_voice,
                        voices={key: {field: value[field] for field in ('sha256', 'reference_text', 'output_preset') if field in value}
                                for key, value in engine.voices.items()},
                        gpu=engine.torch.cuda.get_device_name(), torch=engine.torch.__version__)
        (output/'environment.json').write_text(json.dumps(evidence, ensure_ascii=False, indent=2))
        for path in ['/health', '/v1/models', '/v1/audio/voices']:
            if client.get(path).status_code != 200:
                raise RuntimeError('Metadata/readiness failed')
        for name, text, voice in cases:
            body = dict(input=text, response_format='wav')
            if voice is not None:
                body['voice'] = voice
            start = time.perf_counter()
            response = client.post('/v1/audio/speech', json=body)
            elapsed = time.perf_counter()-start
            if response.status_code != 200:
                raise RuntimeError(f'{name}: speech failed with HTTP {response.status_code}')
            with wave.open(io.BytesIO(response.content)) as wav:
                if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) != (24000, 1, 2):
                    raise RuntimeError('Invalid output audio format')
                duration = wav.getnframes()/24000
            (output/(name+'.wav')).write_bytes(response.content)
            row = dict(case=name, voice=voice or engine.default_voice, seconds=elapsed,
                       audio_seconds=duration, rtf=elapsed/duration,
                       effective_mode=engine.optimization.mode,
                       sha256=hashlib.sha256(response.content).hexdigest())
            records.write(json.dumps(row)+'\n'); records.flush()
            print(json.dumps(row), flush=True)
        for name, _text in corpus:
            if (output/(name+'.wav')).read_bytes() != (output/('repeat-'+name+'.wav')).read_bytes():
                raise RuntimeError('Voice/cache/RNG state leaked across requests: '+name)
        if engine.optimization.mode != args.mode:
            raise RuntimeError('Acceptance run fell back from its requested execution mode')
    print('Voice switching, deterministic repeats, audio format and requested execution mode passed', flush=True)


if __name__ == '__main__':
    main()
