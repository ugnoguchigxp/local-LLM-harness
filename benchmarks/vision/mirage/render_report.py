"""Export a local results gallery; all media and measurements stay outside Git."""
import argparse
import base64
from html import escape
import io
import json
from pathlib import Path
from PIL import Image, ImageOps
from adapter import overlay
from runtime import external


def load(path, default):
    return json.loads(path.read_text()) if path.exists() else default


def number(value):
    return f'{value:.2f}' if isinstance(value, (int, float)) else 'unmeasured'


def picture(path):
    with Image.open(path) as opened:
        image = ImageOps.exif_transpose(opened).convert('RGB')
    image.thumbnail((768, 512))
    buffer = io.BytesIO(); image.save(buffer, format='JPEG', quality=86)
    return '<img src="data:image/jpeg;base64,' + base64.b64encode(buffer.getvalue()).decode() + '" alt="evaluation image">'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--work', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    root, target = external(args.work), external(args.output)
    target.parent.mkdir(parents=True, exist_ok=True)
    rows = load(root/'comparison-1024/comparison-final.json',
                load(root/'comparison-1024/comparison.json', []))
    manifest = load(root/'dataset/manifest.json', {'cases': []})
    cases = {case['id']: case for case in manifest['cases']}
    html = ['<!doctype html><html lang="ja"><meta charset="utf-8"><title>Mirage / LFM3 実機比較</title>',
            '<style>body{font:16px system-ui;max-width:1300px;margin:36px auto;padding:0 20px;background:#f5f6fa;color:#182033}section{background:white;padding:24px;margin:24px 0;border-radius:12px}img{max-width:100%;height:auto}table{border-collapse:collapse;width:100%}td,th{padding:10px;border-bottom:1px solid #ccd;text-align:left;vertical-align:top}.grid{display:grid;grid-template-columns:1fr 1fr;gap:20px}pre{white-space:pre-wrap;overflow-wrap:anywhere}.error{color:#a22}@media(max-width:750px){.grid{display:block}}</style>',
            '<h1>Mirage / 既存LFM3-VL-2B 実機比較</h1>',
            '<p>2026-11-09 · 同じ画像・同じ質問。写真8枚＋合成画像2枚の探索評価です。少数例の分類成功率を一般的な認識精度とは扱いません。画像にない説明、保留、実行失敗も表示します。</p>',
            '<p><strong>採用評価：既存VLMの置換は見送り。</strong> Mirageの省メモリは確認できましたが、意味の誤認、不正JSON、CPU速度が課題です。Python 3.12.14 / cactus-compute 4.1.0。</p>']
    summary = load(root/'comparison-1024/summary-final.json',
                   load(root/'comparison-1024/summary.json', {}))
    if summary:
        html.append('<section><h2>比較時間</h2><table><tr><th>経路</th><th>完了数</th><th>p50 ms</th><th>p95 ms</th><th>分類正解数</th><th>API試行</th></tr>')
        names = {'A_vlm_pixels': '既存VLM：全体説明', 'B_mirage_text_reader': 'Mirage JSONからLLMで説明',
                 'A_decision': '既存VLM：10カテゴリ分類', 'mirage_decision': 'Mirage：10カテゴリ分類',
                 'C_hybrid_decision': '不確かな場合にVLMへ'}
        for key, result in summary['metrics'].items():
            timing = result['all_ms'] or {}
            html.append('<tr>' + ''.join('<td>'+escape(str(x))+'</td>' for x in [names[key], str(result['completed_cases'])+'/10', number(timing.get('p50')), number(timing.get('p95')), str(result['correct'])+'/10' if 'decision' in key else '対象外', result['api_calls']]) + '</tr>')
        html.append('</table><p>API時間は全応答完了まで。Mirage＋text readerは元のMirage時間を含みます。初回・APIエラー・queueの影響は各raw応答も確認してください。</p></section>')
    bench = load(root/'benchmark-original/benchmark.json', [])
    if bench:
        html.append('<section><h2>Mirage CPU 100回反復</h2><table><tr><th>モード</th><th>native p50/p95 ms</th><th>E2E p50/p95 ms</th><th>FPS</th><th>CPU %</th><th>RSS MiB</th></tr>')
        for row in bench:
            native, e2e = row['native_ms'] or {}, row['e2e_ms'] or {}
            values = [row['mode'], number(native.get('p50'))+' / '+number(native.get('p95')),
                      number(e2e.get('p50'))+' / '+number(e2e.get('p95')), number(row['fps']),
                      number(row['process_cpu_percent_one_core_100']), number(row['peak_rss_mib'])]
            html.append('<tr>'+''.join('<td>'+escape(str(x))+'</td>' for x in values)+'</tr>')
        html.append('</table><p>nativeは公式C API全体で内部前処理・decode・JSON生成を含みます。純粋なニューラル計算時間は未公開・未測定です。CPU 100% = 1 logical core。</p></section>')
    ocr = load(root/'targeted-ocr.json', [])
    if ocr:
        html.append('<section><h2>OCRを明示した追加比較</h2>')
        for row in ocr:
            html.append('<h3>'+escape(row['image'])+'</h3><p>既存VLM: '+escape(row.get('vlm',{}).get('answer','実行失敗'))+'</p>')
            texts = [x.get('string','') for x in row.get('mirage',{}).get('raw',{}).get('text',[])]
            html.append('<p>Mirage: '+escape(' / '.join(texts) if texts else 'JSON取得失敗')+'</p>')
        html.append('<p>修理画像でVLMはCAUTIONと日本語、Mirageは製造番号を読みました。看板はVLMが文字内容を取得し、Mirageは不正JSONになりました。</p></section>')
    for row in rows:
        case = cases[row['id']]
        source = root/'dataset'/case['image']
        html.append('<section><h2>'+escape(row['id'])+'</h2><p>正解scene: '+escape(row['expected_scene'])+'</p><div class="grid"><div><h3>元画像</h3>'+picture(source)+'</div><div><h3>Mirageの枠</h3>')
        raw = row.get('mirage', {}).get('raw_result')
        if raw:
            with Image.open(source) as opened:
                image = ImageOps.exif_transpose(opened).convert('RGB')
            image.thumbnail((1024, 1024))
            path = target.parent/(row['id']+'-overlay.jpg')
            overlay(image, raw, path)
            html.append(picture(path))
        else:
            html.append('<p class="error">Full結果の取得失敗。原応答とエラーを記録しています。</p>')
        html.append('</div></div>')
        for key, title in [('A_vlm_pixels', 'A: 既存VLMが画像を直接認識'), ('B_mirage_text_reader', 'B: Mirage JSONからLLMが説明')]:
            result = row.get(key)
            html.append('<h3>'+title+'</h3>')
            html.append('<p>'+escape(result['answer'])+'</p><p>'+number(result['e2e_ms'])+' ms</p>' if result else '<p class="error">未完了</p>')
        html.append('<details><summary>Mirageの構造化観測とDecision</summary><pre>'+escape(json.dumps({'perception': {k:v for k,v in (raw or {}).items() if k not in ('objects','reasoning')},
                     'objects': [{k:v for k,v in x.items() if k!='mask'} for x in (raw or {}).get('objects',[])],
                     'mirage_decision': row.get('mirage_decision'), 'vlm_decision': row.get('A_decision',{}).get('answer'),
                     'hybrid': row.get('C_hybrid_decision'), 'errors': row.get('errors',[])},ensure_ascii=False,indent=2))+'</pre></details></section>')
    html.append('</html>')
    target.write_text('\n'.join(html))
    print(target)


if __name__ == '__main__':
    main()
