# みやび（Miyabi） TTS

Miyabi is a Japanese TTS project built on Irodori-TTS v4.1 Small. The local
training pipeline distils a two-step model for phrase-based streaming. The
approved voices in `avatars.json` are `lady` (default), `dandy` (low male voice)
and `maid` (brighter and more playful), all at 1.4×. Refresh the voice list
before using saved settings. The provider no longer accepts `calm`.
Each preset selects a checksum-verified `reference` under
`$MIYABI_ROOT/avatars/references/`. The original filenames stay fixed when a
voice changes its public name. The new `maid-bright.wav` is a separate synthetic
reference. See the [Miyabi API specification](../../../specs/miyabi-tts-api.html#voices)
for the asset mapping and provenance. For ordinary phrases the provider uses
three steps for `lady` and `maid`, and two for `dandy`. At 24 kHz it smooths
matching periods over 56–190 samples for the female voices and 96–344 samples
for `dandy`. On `initials17` and its successors, `dandy` uses three steps with smoothing for phrases
containing こんにちは, こんにちわ or 落ち着いた. The worker supplies the readings
コンニチワ and オチツイタ. The six shared guided readings take priority and use
four steps without smoothing for all voices. On `reading19` and `reading19b`, when a `dandy`
phrase has at least 20 characters and 確認もせず immediately precedes a kanji,
the worker selects the trained モセズ token and uses four steps with smoothing.
This keeps the phrase intact and preserves the original もせず token elsewhere.
On `reading19b`, `dandy` also selects a trained ダトユー token within
にお住まいだという情報, using four steps, seed 43 and normal
duration with smoothing. The next phrase starts with its own synthesis settings.

## Baseline benchmarks

This benchmark compares the existing VOICEVOX provider with Irodori-TTS Anime,
Irodori MeanFlow, and audio.cpp without adding inference runtimes or model weights
to LARM. The `miyabi-*` benchmark IDs identify comparison runs. Their HTTP
model names, request fields, and source revisions follow each upstream server.

## Safety and data placement

- Keep checkouts under `/srv/ai/apps`, weights under `/srv/ai/models`, caches under
  `/srv/ai/cache`, and results under `/srv/ai/results` (or equivalent external paths).
- Never put reference audio, generated audio, model weights, or speaker inversion
  artifacts in this repository.
- A reference voice is opt-in through `BENCH_TTS_REFERENCE_WAV`. Without a
  consented local file, run no-reference/caption-only tests and mark fixed-speaker
  validation incomplete.
- Start and stop only the process IDs created for the benchmark. Do not stop the
  resident LLM, ASR, or TTS services for co-resident measurements.

## Corpus

`ja-quality.jsonl` contains 31 utterances. `ja-latency.jsonl` is the fixed set of
four short, four medium, and four long utterances. `ja-dictionary.jsonl` provides
identical display text and dictionary-expanded spoken text for A/B runs.

`ja-dialogue-100.jsonl` has 100 training prompts (20 each for greetings,
responses, food and drink, daily life, and assistance), 12 validation prompts,
and 20 test prompts. Select only `split == "train"` for parameter updates.
The complete tea greeting is reserved for evaluation in `test-001` through
`test-003`. The benchmark runner reads all rows when given the full file.

`ja-dialogue-readings.jsonl` adds 16 training contexts and 16 separate test
contexts for the two greetings and 落ち着いた. The teacher audio uses
`spoken_text`. To test the deployed worker, select `split == "test"` and use
`--text raw` so the original spelling reaches the server. Score the target
reading and the whole sentence separately. See the
[dandy comparison](../../../specs/miyabi-tts-api.html#dandy-readings).

`ja-mosezu.jsonl` pairs 25 training texts with 43 screened low male clips
(24 Irodori, 19 Qwen3). Its 44 test cases were used to choose the embedding
and synthesis parameters. The 12 sentences in `ja-mosezu-holdout.jsonl` were
reserved for the final check. Send the original `display_text` for evaluation.

To reproduce the [reading19 candidate](../../../specs/miyabi-tts-api.html#dandy-mosezu),
use the Miyabi training environment with the local Irodori sources on
`PYTHONPATH`. Store each 24 kHz mono WAV as `<sha256>.wav` under `$TEACHERS`
using the digests in `teachers`. Use the original `initials17` checkpoint,
the native seed-42 noise and a new directory outside this repository.

```sh
python benchmarks/tts/miyabi/train_reading.py \
  --checkpoint "$INITIALS17" --references "$MIYABI_ROOT/avatars/references" \
  --noise "$SEED42" --teachers "$TEACHERS" --out "$EXPERIMENT/reading19" \
  --step 20 --schedule 160 --mix 0.35 --piece モセズ
```

Without `--piece`, the trainer emits the candidate row and its provenance.
With `--piece`, it also exports a checkpoint and tokenizer, checks token IDs on
the corpus and appends one alternate reading. Keep the shared row intact.
Compare the quantized tensors, test the activated phrases and controls on each
voice, and verify the native streaming output before changing the worker pin.

`ja-datoyu.jsonl` pairs 30 training sentences with 54 low male clips (25
Irodori and 29 Qwen3) and includes 48 separate evaluation sentences. Keep
the 12 additional sentences in `ja-datoyu-holdout.jsonl` out of training.
To reproduce [reading19b](../../../specs/miyabi-tts-api.html#dandy-datoyu),
start from the exported `reading19` checkpoint. Store the new teacher files by
digest under `$TEACHERS` as above.

```sh
python benchmarks/tts/miyabi/train_reading.py \
  --checkpoint "$EXPERIMENT/reading19" --references "$MIYABI_ROOT/avatars/references" \
  --corpus benchmarks/tts/miyabi/corpus/ja-datoyu.jsonl \
  --noise "$SEED42" --teachers "$TEACHERS" --out "$EXPERIMENT/reading19b" \
  --step 20 --schedule 160 --mix 0.70 --piece ダトユー
```

`ja-maid-long.jsonl` contains five conversations for measuring streaming
latency. Send each script as one request with voice `maid` and measure both
the first PCM chunk and the end of the stream.

The runner sends `spoken_text` by default. Use `--text raw` for dictionary A and
`--text spoken` for dictionary B. Dictionary replacement itself is deliberately
limited to the benchmark helper: NFKC is applied first, then longest match,
priority, and declaration order.

## Run

The provider must already be listening at the URL in its profile. Override a URL
with `--url`; use `--mode larm` when that URL is the LARM public speech route.

```bash
bun run bench:tts:miyabi --profile voicevox-cpu --dry-run
bun run bench:tts:miyabi \
  --profile miyabi-anime-audiocpp-cpu-q8 \
  --output /srv/ai/results/larm/tts/anime-q8-c1 \
  --warmups 2 --iterations 5 --concurrency 1 --seed 42 --save-audio
bun run bench:tts:report --input /srv/ai/results/larm/tts/anime-q8-c1
```

Useful options are `--corpus`, `--url`, `--mode direct|larm`,
`--text raw|spoken`, `--warmups`, `--iterations`, `--concurrency`, `--seed`,
`--timeout-ms`, `--save-audio`, and `--dry-run`. Each completed request is
appended immediately to `runs.jsonl`. SIGINT stops scheduling new batches and
preserves completed requests.

## Output

Each external run directory contains `environment.json`, `runs.jsonl`, and,
after report generation, `summary.json`, `summary.csv`, and `summary.md`.
`audio/` is created only with `--save-audio`. HTTP TTFB and first playable audio
are recorded separately, although non-streaming providers commonly deliver both
at the same time.

Run the local unit suite with:

```bash
bun test benchmarks/tts/miyabi/tests
```

Network/model integration remains opt-in and is not part of the normal unit test
suite.
