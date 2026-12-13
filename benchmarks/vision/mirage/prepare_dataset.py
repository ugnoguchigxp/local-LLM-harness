"""Copy already inspected, non-sensitive local evaluation images outside Git."""
import argparse
import hashlib
from pathlib import Path
import shutil
from runtime import dump, external

PHOTO_LABELS = {'parasol.jpg': 'umbrellas', 'livingroom.jpg': 'living room',
                'dogs.jpg': 'dogs', 'coffee_sign.jpg': 'coffee shop sign',
                'chess.jpg': 'chess board', 'seabreeze.jpg': 'person on a boat',
                'boys.jpg': 'children playing music'}
ALL_LABELS = ['spilled drink on desk', 'people repairing a toy car', *PHOTO_LABELS.values(), 'bus on a street']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--photos', type=Path, required=True)
    parser.add_argument('--scenes', type=Path, required=True)
    parser.add_argument('--bus', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    output = external(args.output); output.mkdir(parents=True, exist_ok=True)
    sources = [(args.scenes / 'desk-spill.png', ALL_LABELS[0], 'synthetic'),
               (args.scenes / 'repair-workbench.png', ALL_LABELS[1], 'synthetic')]
    sources += [(args.photos / name, label, 'photo') for name, label in PHOTO_LABELS.items()]
    sources += [(args.bus, ALL_LABELS[-1], 'photo')]
    cases = []
    for source, label, kind in sources:
        target = output / source.name
        shutil.copyfile(source, target)
        cases.append({'id': source.stem, 'image': target.name, 'expected': label, 'kind': kind,
                      'sha256': hashlib.sha256(target.read_bytes()).hexdigest(), 'source': str(source.resolve())})
    dump(output / 'manifest.json', {'note': '10 locally saved images inspected before inference: 8 photos and 2 synthetic scenes. Labels are coarse scene categories, not calibrated activity recognition or a representative Eumenes dataset.',
                                  'labels': ALL_LABELS, 'cases': cases})


if __name__ == '__main__':
    main()
