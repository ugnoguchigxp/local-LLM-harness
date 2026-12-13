"""Controlled held-image transitions for smoothing, separate from real video."""
import argparse
from pathlib import Path
import cv2
import numpy as np
from PIL import Image, ImageEnhance, ImageOps
from runtime import dump, external


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    output = external(args.output); output.mkdir(parents=True, exist_ok=True)
    video = cv2.VideoWriter(str(output / 'transitions.avi'), cv2.VideoWriter_fourcc(*'MJPG'), 12, (768, 512))
    if not video.isOpened():
        raise RuntimeError('cannot create transition video')
    sequence = [('bus.jpg', 'bus on a street'), ('dogs.jpg', 'dogs'),
                ('repair-workbench.png', 'people repairing a toy car'), ('bus.jpg', 'bus on a street')]
    truth = []
    try:
        for index, (name, label) in enumerate(sequence):
            image = Image.open(args.dataset/name).convert('RGB')
            image = ImageOps.pad(image, (768, 512), color=(128, 128, 128))
            for frame in range(72):
                # Mild illumination changes retain the scene ground truth.
                varied = ImageEnhance.Brightness(image).enhance([1, .8, 1.2][frame//12 % 3])
                video.write(cv2.cvtColor(np.asarray(varied), cv2.COLOR_RGB2BGR))
            truth.append({'start_seconds': index*6, 'end_seconds': (index+1)*6, 'expected': label})
    finally:
        video.release()
    dump(output / 'truth.json', {'note': 'Controlled held photos with brightness changes, not a live human activity dataset.', 'segments': truth})


if __name__ == '__main__':
    main()
