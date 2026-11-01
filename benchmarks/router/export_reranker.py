"""Export an already pinned local CrossEncoder for CPU comparison, with parity checks."""
import argparse
import hashlib
import json
from pathlib import Path
import time


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--root', required=True)
    p.add_argument('--revision', required=True)
    p.add_argument('--repository', required=True)
    a = p.parse_args()
    from dataset import external_path
    root = external_path(a.root)
    import torch
    import numpy as np
    import onnxruntime as ort
    from onnxruntime.quantization import QuantType, quantize_dynamic
    from transformers import AutoModelForSequenceClassification, AutoTokenizer
    from tokenizers import Tokenizer
    torch.set_num_threads(4)
    torch.set_num_interop_threads(1)
    started = time.perf_counter()
    model = AutoModelForSequenceClassification.from_pretrained(root, local_files_only=True, attn_implementation='eager').eval()
    model.config.reference_compile = False
    tokenizer = AutoTokenizer.from_pretrained(root, local_files_only=True)
    raw_tokenizer = Tokenizer.from_file(str(root / 'tokenizer.json'))
    raw_tokenizer.no_truncation()
    raw_tokenizer.no_padding()

    class Logits(torch.nn.Module):
        def __init__(self, source):
            super().__init__()
            self.source = source

        def forward(self, input_ids, attention_mask):
            return self.source(input_ids=input_ids, attention_mask=attention_mask).logits

    graph = root / 'router-fp32.onnx'
    quantized = root / 'router-int8.onnx'
    sample = tokenizer('明日の天気を教えて', '天気予報を調べる', return_tensors='pt')
    with torch.inference_mode():
        torch.onnx.export(Logits(model), (sample['input_ids'], sample['attention_mask']), str(graph),
                          input_names=['input_ids', 'attention_mask'], output_names=['logits'],
                          dynamic_axes={'input_ids': {0: 'batch', 1: 'sequence'}, 'attention_mask': {0: 'batch', 1: 'sequence'}, 'logits': {0: 'batch'}},
                          opset_version=18, dynamo=False)
    quantize_dynamic(str(graph), str(quantized), weight_type=QuantType.QInt8, per_channel=True,
                     op_types_to_quantize=['MatMul', 'Gemm'])
    options = ort.SessionOptions()
    options.intra_op_num_threads = 4
    options.inter_op_num_threads = 1
    fp32 = ort.InferenceSession(str(graph), options, providers=['CPUExecutionProvider'])
    int8 = ort.InferenceSession(str(quantized), options, providers=['CPUExecutionProvider'])
    checks = []
    for query, passage in [('明日の天気', '天気予報を調べる'), ('作曲してほしい', '保存した音楽を再生する'), ('確認をお願いします。' * 30, '仕事の結果を確かめる')]:
        inputs = tokenizer(query, passage, return_tensors='pt')
        if inputs['input_ids'][0].tolist() != raw_tokenizer.encode(query, passage).ids:
            raise RuntimeError('standalone pair tokenizer differs from source tokenizer')
        with torch.inference_mode():
            reference = model(**inputs).logits.numpy()
        feed = {key: inputs[key].numpy() for key in ('input_ids', 'attention_mask')}
        expected = fp32.run(None, feed)[0]
        actual = int8.run(None, feed)[0]
        if not np.allclose(reference, expected, rtol=1e-3, atol=1e-3):
            raise RuntimeError('export is not equivalent to source logits')
        checks.append({'tokens': inputs['input_ids'].shape[1], 'fp32_max_abs_error': float(np.abs(reference - expected).max()),
                       'int8_max_abs_error': float(np.abs(reference - actual).max())})
    files = []
    for path in [root / 'tokenizer.json', quantized]:
        with path.open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        files.append({'path': path.name, 'bytes': path.stat().st_size, 'sha256': digest})
    manifest = {'repository': a.repository, 'revision': a.revision, 'graph': quantized.name,
                'max_pair_tokens': model.config.max_position_embeddings, 'files': files,
                'head_revision': a.repository.split('/')[-1] + '-' + a.revision[:7] + '-router-int8-v1',
                'calibration_revision': 'unfitted-temperature-1-v1', 'calibration_status': 'provisional-unfitted',
                'temperature': 1.0, 'export_parity': checks, 'export_seconds': time.perf_counter() - started}
    (root / 'router-manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    print(json.dumps({'export_seconds': manifest['export_seconds'], 'export_parity': checks}))


if __name__ == '__main__':
    main()
