# Router evaluation Provider

This is an independent CPU CrossEncoder Provider for Eumenes. The proposed public
profile is `eumenes-router`, Provider `system-one`, protocol `larm.system-one.v1`.
The definition in `deploy/local-node/router/candidate.yaml` is registered in the
production source catalog and reused by isolated tests. Host installation and
activation require the signed release workflow and the new unit's registration.

The evaluated default is the pinned official INT8 VNNI graph of
`hotchpotch/japanese-reranker-xsmall-v2`. Four ONNX Runtime CPU threads score one
query/passage pair at a time. Only descriptions are passages; candidate IDs do
not enter the model. Previous user, previous assistant and current user text
have separate role labels. Named choice probabilities are temperature softmax;
independent scores are sigmoid logits. All candidates and their order survive.

The checked-in manifest has **unfitted temperature 1**, explicitly identified in
`calibration_status`. Production acceptance still requires Eumenes calibration
and test data, acceptable accuracy, and the conversation token/s impact test.
The runtime's proposed 2 GiB allocation is a planning allowance, not a measured
worst-case bound. Maximum history lengths still need a separate capacity check.
The current service rejects every valid `extract` call, including mixed calls,
with HTTP 400 `unsupported_question_type`. There is no internal LLM fallback.

State limits are 2000 Unicode code points for `text`, 1000 each for optional
`previous_user` and `previous_agent`; empty history strings are valid. Each choice
supports 1–128 named descriptions of at most 300 characters. IDs contain only
ASCII letters, digits, `.`, `:`, `_`, `-`, at most 96 characters. The reserved
`__proto__` key is rejected with 400 to prevent the shared JSON validator from
dropping it. Use nonnumeric IDs when insertion order matters in JavaScript.
Over-limit text and tokenized pairs are rejected with 400, never truncated.
Concurrent direct requests return 503 `resource_exhausted`. LARM provides scoped
credentials and admission scheduling when the candidate is eventually deployed.

All weights, environments, private data, predictions, calibration files and
measurement results belong outside the source repository. Provisioning downloads
only pinned public assets and verifies their hashes:

Run provisioning in a preparation environment with `huggingface_hub==1.33.0`.
That download dependency is not needed by the inference service.

```sh
python deploy/local-node/router/provision.py --root /srv/ai/models/router-xsmall-v2-int8
```

The service additionally needs its own Python environment, a selected
manifest at `ROUTER_MANIFEST`, lifecycle permissions and an approved signed release.
The provisioner does not install a service or write an activation manifest.
`deploy/local-node/router/prepare-runtime.sh` installs the frozen environment and
verifies the two model files. Keep the local activation manifest outside the
registered model snapshot at `/srv/ai/models/router-xsmall-v2-int8.manifest.json`.
`install-service.sh`, run with administrator authentication, installs only the
Router unit and its start/stop rule. It leaves existing Providers running. The
unit limits memory to 2 GiB and has no access to GPU devices.

Run the CPU endpoint as an evaluation process, using an external environment with
`requirements.txt` installed and the checked-in asset manifest. Disable access logs:

```sh
ROUTER_MODEL_ROOT=/srv/ai/models/router-xsmall-v2-int8 \
ROUTER_MANIFEST=/path/to/source/apps/router-system-one/assets-xsmall.json \
TOKENIZERS_PARALLELISM=false OPENBLAS_NUM_THREADS=1 PYTHONDONTWRITEBYTECODE=1 \
uvicorn router_api:app --app-dir apps/router-system-one \
  --host 127.0.0.1 --port 18097 --workers 1 --no-access-log
```

`benchmarks/router/benchmark.py` measures 100 or more requests after 10 warmups
per condition. It takes the externally supplied criteria JSON, repeats full
descriptions as needed, and logs only aggregate resource/timing data. Completed
rows are saved atomically; `--resume` skips them and repeats unfinished conditions.
Native HTTP runs require an explicit model revision, device and process ID;
CPU-only native runs must disable device and operation offloading. For ONNX runs,
the cache option does not apply because no input or KV cache exists.

`benchmarks/router/verify.ts` exercises discovery, connection, claim and inference
through an isolated LARM daemon against an existing evaluation endpoint. It cannot
start or stop production services. Run with an external output filename:

```sh
ROUTER_EVALUATION_OUTPUT=/srv/ai/evidence/router-live-check.json \
bun run benchmarks/router/verify.ts
```

`benchmarks/router/evaluate.py` accepts private JSONL and returns only test
predictions. `calibrate.py` fits scalar temperature using calibration rows only;
both reject group leakage and duplicate IDs. Output is an immutable local file
with mode 0600. Old calibration manifests remain available for explicit rollback.
The engine verifies calibration provenance against the selected head and revision.
CrossEncoder weight training and leave-one-criterion-out retraining are not yet
implemented. No evaluation accuracy has been reported without supplied labels.

Unit checks run in `bun run test:router-system-one`; full contract and gateway
tests are also part of `bun run check`.
