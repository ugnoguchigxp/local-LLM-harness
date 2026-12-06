import importlib.util
import json
import os
from pathlib import Path
import signal
import struct
import subprocess
import tempfile
import textwrap
import time
import unittest

spec = importlib.util.spec_from_file_location("video_worker", Path(__file__).with_name("hyperflow-video-provider.py"))
worker = importlib.util.module_from_spec(spec); spec.loader.exec_module(worker)


class VideoWorkerTest(unittest.TestCase):
    def test_parameters_and_latent_reject_unsupported_inputs(self):
        request = dict(jobId="video_" + "a" * 32, model="hyperflow-h3-flash", prompt="Flash",
                       width=480, height=480, durationSeconds=5, steps=4, seed=42)
        self.assertEqual(worker.validate_request(request), request)
        for change in ({"seed": True}, {"width": 224}, {"durationSeconds": 15}, {"jobId": "../escape"}, {"engine": "bad"}):
            with self.assertRaises(ValueError): worker.validate_request({**request, **change})
        with tempfile.TemporaryDirectory() as temp:
            latent = Path(temp) / "latent.bin"
            latent.write_bytes(struct.pack("<8i", 5, 0, 0, 30, 30, 37, 25, 1) + struct.pack("<f", float("nan")) * 832500)
            with self.assertRaises(ValueError): worker.validate_latent(latent)

    def test_real_balanced_webm_packaging_from_fake_engine_and_finite_latent(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); engine = root / "engine.py"
            engine.write_text(textwrap.dedent('''\
                #!/usr/bin/env python3
                import os,struct,subprocess,sys
                from pathlib import Path
                output=sys.argv[sys.argv.index('-o')+1]
                subprocess.run(['ffmpeg','-nostdin','-v','error','-n','-f','lavfi','-i','testsrc2=size=480x480:rate=24','-f','lavfi','-i','anullsrc=r=32000:cl=stereo','-t','5.166667','-c:v','mjpeg','-q:v','6','-c:a','pcm_s16le',output],check=True)
                Path(os.environ['LARM_H3_SAVE_LATENT']).write_bytes(struct.pack('<8i',5,0,0,30,30,37,25,1)+bytes(832500*4))
                print('two_time=1')
                for i in range(1,5): print(f'H3 Euler step {i}/4 finite=832500/832500')
            ''')); engine.chmod(0o755)
            config = dict(modelRevision="a" * 40, engineSha256="b" * 64, engine=str(engine), assets={k: {"path": "/unused"} for k in ("model", "encoder", "videoVae", "audioVae")})
            provider = worker.Worker(config, root)
            old = worker.available_bytes; worker.available_bytes = lambda: 128 * 1024**3
            try:
                result = provider.generate(dict(jobId="video_" + "b" * 32, prompt="A fast runner; $(touch never)", seed=42))
                output = root / "work" / ("video_" + "b" * 32) / "output.webm"
                self.assertEqual(result["bytes"], output.stat().st_size)
                self.assertEqual(result["mimeType"], "video/webm")
                self.assertEqual(result["encoding"]["crf"], 24)
                self.assertGreater(result["encoding"]["conversionSeconds"], 0)
                probe = json.loads(subprocess.check_output(['ffprobe','-v','error','-count_frames','-show_streams','-of','json',str(output)]))
                video = next(s for s in probe['streams'] if s['codec_type']=='video')
                audio = next(s for s in probe['streams'] if s['codec_type']=='audio')
                self.assertEqual((video['codec_name'], video['nb_read_frames'], video['pix_fmt'], video['color_range']), ('av1', '120', 'yuv420p10le', 'pc'))
                self.assertEqual((audio['codec_name'], audio['sample_rate'], audio['channels']), ('opus', '48000', 2))
                self.assertFalse((root / "never").exists())
            finally: worker.available_bytes = old; provider.stop()

    def test_stop_terminates_only_the_owned_process_group(self):
        with tempfile.TemporaryDirectory() as temp:
            provider = worker.Worker({}, Path(temp))
            provider.child = subprocess.Popen(["sleep", "60"], start_new_session=True)
            unrelated = subprocess.Popen(["sleep", "60"], start_new_session=True)
            try:
                provider.stop()
                self.assertIsNotNone(provider.child.poll()); self.assertIsNone(unrelated.poll())
            finally: unrelated.terminate(); unrelated.wait(timeout=5)


if __name__ == "__main__": unittest.main()
