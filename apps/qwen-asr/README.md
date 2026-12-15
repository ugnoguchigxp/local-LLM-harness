# 日本語音声認識

通常の音声Profileと `stt-default` は Qwen3-ASR-1.7B を使う。Qwenの単体Profileは `asr-qwen`。Graniteは常駐を解除し、`asr-granite` で明示選択できる。

既定は日本語の追加学習版 `ja-t3-160`。元のスナップショットをFP32で読み、起動時にT3のLoRAを最終4層のQとVに統合する。ファイル入力とWebSocketはこの重みを共有する。初文字表示用の判断層は全文生成に使わない。通常更新中に1〜5トークンの列が4回連続した場合は、その下書きだけを破棄し、音声を保持して次回の補正に使う。

## 受け付ける入力

- ファイルは従来の `POST /v1/audio/transcriptions` を使う。言語省略時は日本語、明示的な `auto` は自動判定。上限は256 MiB、3,600秒。空の発話には空の文字列を返す。
- 逐次入力は `GET /v1/audio/transcriptions/stream` にWebSocketで接続する。LARMのBearerまたは確保したASRのProvider BearerをAuthorizationヘッダーで渡す。クエリに資格情報を置かない。
- HTTPとWebSocketは同じFP32モデルと推論枠を共有する。使用中のリクエストに対する二重認識は行わない。

## 1発話の手順

1. ASRのモデル名をカタログから取り、`{"type":"start","id":"turn-1","model":"qwen3-asr-1.7b","language":"ja","sample_rate":16000}` を送る。idは英数、ピリオド、ハイフン、アンダースコアで1〜128文字。
2. `ready` の後、ヘッダーのない16 kHz、モノラル、符号付き16ビットリトルエンディアンのPCMをバイナリで送る。推奨20ms単位、1フレームは偶数かつ1〜65,536バイト、1発話は30秒まで。無音も送る。
3. `partial` と `correction` は同じidの全文を新しいrevisionで置き換える。samplesは入力冒頭から認識に使った末尾までのサンプル数。correction後も続きの音声を受け付ける。
4. 送信期限を持つクライアントはその時点の表示文を採用し、`{"type":"commit","id":"turn-1"}` を送る。追加の補正待ちはない。完了まで待てる場合は代わりに `finish`、破棄は `cancel` を使う。ASRはLLMへ送信しない。
5. `done`（text、revision、corrected）、`cancelled`、`error` のいずれかを受け取ってから新しいidで次の発話を開始する。LARMへの接続は再利用できる。

## 配備

Python 3.13、gfx1151対応のPyTorch ROCmに `requirements.txt` を導入する。モデル、VAD、予測表はソース外に置く。

日本語100本を使ったT3の160更新目の `t3/160.safetensors` を `/srv/ai/models/qwen-asr/ja-t3-160.safetensors` に配置する。場所は `QWEN_ASR_ADAPTER` で変更できる。配布元のモデルにはこのファイルは含まれない。`japanese_adapter.py` のSHA-256と合わない場合や差分を統合できない場合は起動を中止する。再起動したProviderの `/health` で `adapter.id`、`adapter.sha256`、`adapter.merged_projections`（8）、`dtype`（float32）を確認する。

起動時に1〜30秒の入力で使う畳み込みと日本語デコーダーを準備してからリクエストを受け付ける。MIOpenの初回探索は数分かかる場合があるため、サービスのホームディレクトリに書き込み可能な永続キャッシュを用意する。次の発話が直前の確定・取消と重なったときだけ、実行中のGPU処理が終了するまで最大1秒間 `ready` を待つ。発話中の割り込み要求は `busy` になる。

```bash
python prepare_stream.py "$MODEL" "$FLEURS_JA/train.tsv" "$SILERO_ONNX" /srv/ai/models/qwen-asr/stream-ja-v1
```

FLEURS日本語の学習用原文（Google、CC BY 4.0）だけから短い続きを予測し、採用前に同じモデルで照合する。準備時に学習用メタデータとSilero VADのダイジェストを確認する。推論時に学習用の原文は不要。

標準の [systemd unit](../../deploy/local-node/systemd/qwen-asr.service) は配備済みのアプリを使う。旧unitの作業ディレクトリが `/srv/ai/apps/qwen-speech/asr` の場合は、元のapi.pyを退避して `host_entry.py` を同ディレクトリのapi.pyとして置く。起動時のリリースに逐次認識が含まれる場合にFP32と資産パスを指定する。リリース変更後はプロセスの再読込と `/health` のdtype、streamingの確認が必要。
