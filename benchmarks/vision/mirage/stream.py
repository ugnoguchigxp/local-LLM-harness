"""One replaceable frame slot: capture never builds an inference queue."""
import json
import threading
import time
from pathlib import Path
import cv2
from PIL import Image
from adapter import decisions, normalize, overlay
from benchmark import Monitor
from runtime import Engine, dump, external, metadata
from smoothing import Smoother


class LatestFrame:
    def __init__(self, source):
        self.camera = source.isdecimal()
        self.capture = cv2.VideoCapture(int(source) if self.camera else source)
        if not self.capture.isOpened():
            self.capture.release()
            raise ValueError('cannot open camera or video: ' + source)
        self.fps = self.capture.get(cv2.CAP_PROP_FPS) or 30
        self.lock, self.stop = threading.Lock(), threading.Event()
        self.latest, self.done = None, False
        self.started = time.perf_counter()
        self.worker = threading.Thread(target=self._read, daemon=True)
        self.worker.start()

    def _read(self):
        index = 0
        try:
            while not self.stop.is_set():
                if not self.camera and self.stop.wait(max(0, self.started + index / self.fps - time.perf_counter())):
                    break
                ok, frame = self.capture.read()
                if not ok:
                    break
                with self.lock:
                    self.latest = (index, time.perf_counter(), index/self.fps, frame)
                index += 1
        finally:
            self.done = True
            self.capture.release()

    def get(self):
        with self.lock:
            return self.latest

    def close(self):
        self.stop.set()
        self.worker.join(timeout=5)
        if self.worker.is_alive():
            raise RuntimeError('capture did not stop within five seconds')


def run(args):
    output = external(args.output); output.mkdir(parents=True, exist_ok=True)
    engine = Engine(args.work, args.threads)
    frames = None
    rows, errors, smoother = [], [], Smoother(args.window, args.threshold, args.confirmations, args.dwell)
    start, last_index, next_at = time.perf_counter(), -1, 0
    try:
        frames = LatestFrame(args.source)
        start = frames.started
        with Monitor() as monitor, (output / 'frames.jsonl').open('w') as log:
            while time.perf_counter() - start < args.duration:
                item = frames.get()
                if item is None or item[0] == last_index:
                    if frames.done:
                        break
                    time.sleep(0.005); continue
                if time.perf_counter() < next_at:
                    time.sleep(min(0.02, next_at - time.perf_counter())); continue
                index, captured, media, bgr = item
                image = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
                inference_start = time.perf_counter()
                try:
                    raw = engine.run(image, f'decision{len(args.labels)}', args.labels, field=args.field)
                except (ValueError, RuntimeError) as exc:
                    error = {'index': index, 'media_seconds': media, 'phase': 'decision', 'error': str(exc)}
                    errors.append(error)
                    log.write(json.dumps(error) + '\n'); log.flush()
                    if engine.invalid_json is not None:
                        (output / f'invalid-decision-{index}.txt').write_text(engine.invalid_json)
                    last_index, next_at = index, inference_start + 1/args.hz
                    continue
                ms = (time.perf_counter() - inference_start) * 1000
                field = decisions(raw)[args.field]
                completed = time.perf_counter()
                states = smoother.update(field['value'], field['selected_probability'], completed)
                changed = bool(rows and states['hysteresis'] != rows[-1]['states']['hysteresis'])
                description = None
                description_error = None
                if len(rows) % args.describe_every == 0:
                    try:
                        description = engine.run(image, 'full')
                    except (ValueError, RuntimeError) as exc:
                        description_error = {'index': index, 'phase': 'full', 'error': str(exc)}
                        errors.append(description_error)
                        if engine.invalid_json is not None:
                            (output / f'invalid-full-{index}.txt').write_text(engine.invalid_json)
                row = {'index': index, 'media_seconds': media, 'completed_seconds': completed-start,
                       'capture_age_ms': (completed-captured)*1000, 'decision_ms': ms,
                       'processed_fps': (len(rows)+1)/(completed-start),
                       'skipped_frames': max(0, index-last_index-1), 'states': states,
                       'stable_state_changed': changed,
                       'decision': normalize(raw, ms), 'description': description,
                       'description_error': description_error}
                rows.append(row)
                log.write(json.dumps(row, ensure_ascii=False) + '\n'); log.flush()
                canvas = Image.fromarray(image)
                overlay(canvas, description or {}, output / 'latest.jpg')
                display = cv2.cvtColor(image, cv2.COLOR_RGB2BGR)
                label = f"raw={field['value']} stable={states['hysteresis']} fps={row['processed_fps']:.2f} latency={ms:.0f}ms"
                cv2.putText(display, label, (10, 30), cv2.FONT_HERSHEY_SIMPLEX, .6, (0, 0, 255), 2)
                cv2.imwrite(str(output / 'latest-status.jpg'), display)
                if args.display:
                    cv2.imshow('Mirage PoC', display)
                    if cv2.waitKey(1) & 0xff == ord('q'):
                        break
                last_index, next_at = index, inference_start + 1/args.hz
        wall = time.perf_counter()-start
        result = {'metadata': metadata(engine), 'source': args.source, 'frames': len(rows),
                  'wall_seconds': wall, 'actual_fps': len(rows)/wall,
                  'decision_ms': __import__('benchmark').stats([r['decision_ms'] for r in rows]),
                  'cpu_percent_one_core_100': monitor.cpu_percent, 'peak_rss_mib': monitor.peak/1024**2,
                  'skipped_frames': sum(r['skipped_frames'] for r in rows),
                  'errors': errors,
                  'note': 'Video is paced at source FPS; one latest slot; majority/threshold/hysteresis computed after retaining raw decisions. latest-status.jpg displays actual FPS and latency.'}
        dump(output / 'stream.json', result)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    finally:
        if frames is not None:
            frames.close()
        engine.close()
        if args.display:
            cv2.destroyAllWindows()
