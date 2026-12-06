# local-node deployment

This directory is the reproducible `local-node` Linux deployment profile for AI MAX+ 395 hardware.
It contains metadata and launch configuration only. Model weights, virtual environments,
build trees, caches, generated audio, and logs stay outside Git under `/srv/ai`.

## Layout

- `models.yaml`: registered artifact source and absolute runtime placement, never model data
- `releases.yaml`: immutable Runtime-to-artifact release catalog
- `sources.lock.yaml`: external runtime source/release pins, never built binaries
- `systemd/`: the units installed by the `local-node` profile
- `polkit/`: LARMにPreferred providerだけのstart / stopを許可する最小権限rule
- `scripts/prepare-host.sh`: conservative host prerequisites; no firewall mutation or reboot
- `scripts/prepare-embedding-runtime.sh`: 固定source revisionからrepository外へEmbedding binaryをbuild
- `scripts/configure-larm-lan-access.sh`: 現在のLAN prefixを動的検出し、LANから9810だけを許可するplan・apply・rollback
- `scripts/configure-saaa-rest-access.sh`: 旧exact-host ruleの互換運用・rollback用
- `scripts/restore-dhcp.sh`: legacy LARM固定address overlayをattended Netplanで除去してDHCPを検証
- `scripts/install-services.sh`: unitをinstallし、supervisor/controlだけをenableする（restartなし）。
  `LARM_INSTALL_SCOPE=gateway`ではLARM Gatewayだけをinstall・enableし、既存Provider unitを変更しない
- `scripts/preflight-larm.sh`: secretを含めないread-only commissioning inventory
- `scripts/backup-host-state.sh`: installed unitとcurrent pointerのdigest付きoperator backup
- `scripts/network-converge.sh`: listener・UFW差分のplanとdigest確認付き限定apply・rollback
- `scripts/verify-external-assets.ts`: operator配備VOICEVOX VVMのidentity検証
- `scripts/build-larm-release.sh`: 明示したreview済みcommitを非特権で検証・bundle化し、desired intentへ署名
- `scripts/activate-larm-release.sh`: install済みroot helper。署名・treeを再検証しatomic切替だけを実行
- `scripts/record-larm-release-gate.sh`: HTTP canary、consumer一件、24時間soakの順序を状態機械で強制
- `scripts/rollback-larm-release.sh`: candidate codeをroot実行せず前世代へatomic rollback
- `scripts/release-larm.sh`: 新Controller移行前の既存世代向けlegacy release helper
- `scripts/verify.sh`: GPU, service, HTTP health, and memory checks
- `scripts/smoke-larm.sh`: catalogから解決されたLLMのAllocation、stream、release smoke
- `scripts/smoke-agent-http.ts`: 任意のAgent Profileに対するHTTP JSON/SSE・解放・token失効smoke
- `scripts/smoke-http-provider-live.ts`: Bearer＋modelだけでLLM JSON/SSE、ASR、TTSを検証するlive smoke
- `scripts/smoke-contextstill-profile.ts`: ContextStillの3 Provider実処理、LLMの同時処理数4、LLMのみのsubset接続とJSON/SSE、release後のtoken失効を検証する。`LARM_API_TOKEN`と配備済みの完全commitを`LARM_EXPECTED_RELEASE_COMMIT`に設定して`bun run smoke:contextstill`を実行する。既存Connectionがない保守時間に実行し、生成品質や長文4並列の性能試験とは区別する。
- `scripts/monitor-http-provider-soak.ts`: 同一Provider世代の定期smokeを永続集計し、失敗と観測gapを保持
- `scripts/smoke-voice.sh`: operator提供音声によるSTT・通常TTS smoke
- `scripts/canary-gate.sh`: 4 seriesのSLO、boot epoch、fallback、leakを拒否するcanary gate
- `scripts/shadow-larm.sh`: 推論せずlegacyとv1のroute・Runtime・endpointを比較
- `scripts/fault-larm.sh`: 明示confirmationを要求するdaemon・Preferred fault harness
- `scripts/benchmark-larm.ts`: repository外raw JSONと匿名化summaryを分離する4 series benchmark
- `scripts/performance-larm.ts`: LLM・ASR・TTSの単体性能と3系統同時利用時の劣化を比較する診断benchmark
- `scripts/benchmark-ornith15-mtp.sh`: refresh済みOrnith ROCmFP4をMTP OFF/ONの順に比較する診断benchmark
- `scripts/evaluate-streaming-ttfc.ts`: SSE先頭、reasoning先頭、表示用content先頭を分離するTTFC測定
- `scripts/evaluate-qwen35-interaction.ts`: Qwen 3.5 2Bの会話、Tool自動選択、確認質問、Tool結果応答、TTFCを評価
- `scripts/reazonspeech_shadow_api.py`: production routeを変えずCPU ASRを比較する評価専用endpoint
- `scripts/reazonspeech_espnet_shadow_api.py`: ReazonSpeech ESPnet v2をROCmで比較する評価専用endpoint
- `scripts/compare-slo.ts`: version管理された`deploy/local-node/slo.yaml`とのfail-closed比較

Runtime-manager configuration is in [`../../config/local-node`](../../config/local-node).
Application-owned adapters are in [`../../apps`](../../apps).

LARM artifact operations use `/srv/ai/models/.larm-staging` and
`/srv/ai/models/.larm-rollback` for model data, and `/var/lib/larm` for operation
journals. `prepare-host.sh` creates these paths for the operator. The repository
continues to contain metadata only.

Checksummed single files and exact directory snapshots are eligible for unattended staging.
A snapshot fixes a sorted file list, per-file size and SHA-256, total size, file limit, and
canonical snapshot digest. Unlisted files, links, and unsafe paths are rejected. Resident runtime
activation remains an attended operation; Qwen TTS is the first Preferred snapshot activation target.
The installer creates `/etc/larm/larm.env` with local API, Agent Connection signing,
and management credentials. Existing values are preserved and only missing variables
are added. Operator-side smoke commands can load them with
`set -a; source /etc/larm/larm.env; set +a` without printing their values.
The installed daemon explicitly sets `LARM_SERVICE_HARNESS_AUTH_ENABLED=false`: SAAA can discover
and call batch ASR without a Bearer credential while the normal control and LLM boundaries remain
unchanged. Set it to `true` only together with a coordinated SAAA credential contract change.
It also creates non-secret audit settings in `/etc/larm/inference-audit.env`, creates
`/etc/larm/inference-audit.key` without replacing an existing key, and creates
`/var/lib/larm/inference-audit` with mode 0700. The daemon unit requires encrypted LLM audit
capture, and the persistent hourly `larm-inference-audit-prune.timer` enforces the seven-day,
10 GiB, and minimum-free-space bounds even after daemon downtime. Audit payloads are not part of
release or host-state backups. The prune service reads only the audit settings and key; API,
management, and Agent Connection credentials remain outside its environment.
個別Provider unitはinstallのみ行い、boot時はdisableのままです。Providerのhost daemonは
LARMのlifecycle policyとAgent Profile要求に従って起動・維持・停止します。常駐する`llama-swap-worker.service`は
Provider supervisorであり、検証済みreleaseから`/var/lib/larm/provider-config/llama-swap.yaml`へ原子的に
公開された設定を`--watch-config`で追跡します。LARMは同梱のpolkit ruleによりProvider serviceのstart / stopを
無人実行できます。VRAMを共有するllama-swap内部model entryは全同時warmにはせず、Profile参照に従って
load／unloadします。Embeddingモデルは
`intfloat/multilingual-e5-small` revision `614241f622f53c4eeff9890bdc4f31cfecc418b3`の
ONNX/QInt8 snapshotへ固定され、artifact stagingが全6ファイルのsize・SHA-256・snapshot digestを検証します。

選択されたLLM ProviderはloopbackのOpenAI互換HTTP endpointへ接続し、GatewayがJSONまたはSSEとして転送します。
公開data planeはHTTPだけです。`saaa-desktop`の
`host-private` Audienceも標準HTTPの`baseUrl`だけを返します。LAN境界外へ公開する場合は、LARM service
userが読める証明書と秘密鍵の絶対pathを`/etc/larm/larm.env`の`LARM_TLS_CERT_FILE`と
`LARM_TLS_KEY_FILE`へ対で設定し、HTTPSを使用してください。

## Apply

リリース候補の検証には`bun run check:release`を使用します。固定インストール、全依存とproduction依存の
High以上の監査、repository検査、重要経路coverageを同じ入口で実行します。通常の`bun run check`だけでは
release検証の完了にはなりません。標準出力はJSONの検査receipt、各検査の出力は標準エラーです。

```bash
bun run check:release > /tmp/larm-release-gate.json
```

receiptは基準commit、未commit変更の有無、Bun version、lockfileとsource全体のSHA-256、各検査の結果を
保持します。開発中のdirty worktreeも検査できますが、そのreceiptはcleanなrelease artifactの証跡には
流用できません。builderは検証したsourceと候補の一致を確認し、receiptを候補内へ保存します。receiptのない
旧候補は作り直してください。既存候補を再利用する場合も、その時点の依存監査に成功する必要があります。
Provider環境の固定とSLO v2は[実装計画書](../../specs/dependency-reproducibility-and-slo-improvement-plan-2026-10-16.html)の後続作業です。

Before overwriting any installed unit, create an operator-owned backup outside the repository.
The plan rejects symlinked/non-regular units; apply copies the profile's LARM/Provider units and
the current release pointer without copying credential contents.

```bash
backup_label="$(date -u +%Y%m%dT%H%M%SZ)-$(git rev-parse --short=12 HEAD)"
backup_plan="$(env LARM_BACKUP_LABEL="${backup_label}" \
  deploy/local-node/scripts/backup-host-state.sh plan)"
printf '%s\n' "${backup_plan}"
backup_confirm="$(jq -er .confirmation <<<"${backup_plan}")"
sudo env LARM_BACKUP_LABEL="${backup_label}" LARM_BACKUP_CONFIRM="${backup_confirm}" \
  deploy/local-node/scripts/backup-host-state.sh apply
```

`prepare-host.sh` installs packages, masks sleep targets, adds the service account to the GPU
groups, and creates data directories. It does not change or enable UFW, configure ROCm/TTM, or
reboot. LAN REST access is handled separately by `configure-larm-lan-access.sh`, which never
changes SSH or Provider rules. Provider rule removal is handled by the separate digest-bound tool in
[`../../specs/production-completion-plan.html`](../../specs/production-completion-plan.html).

LARM does not require or install a static host address. If the retired
`/etc/netplan/99-larm-static-ip.yaml` overlay is still present, restore DHCP through an attended
Netplan transaction before relying on mDNS/DNS discovery:

```bash
deploy/local-node/scripts/restore-dhcp.sh plan
sudo deploy/local-node/scripts/restore-dhcp.sh apply
```

The LAN rule does not fix an address, prefix, or interface in source. It derives the current
default-route interface and its sole global RFC1918 IPv4 prefix, refuses an inactive or unreadable
firewall, and rejects ambiguous network discovery, duplicate LAN rules, or Gateway rules outside
the discovered prefix. `LARM_LAN_INTERFACE` is only an attended override when multiple default-route
interfaces make automatic discovery impossible. Review the discovered values and plan digest before
applying it.

```bash
lan_plan="$(sudo deploy/local-node/scripts/configure-larm-lan-access.sh plan)"
printf '%s\n' "${lan_plan}"
lan_confirm="$(jq -er .confirmation <<<"${lan_plan}")"
sudo env LARM_LAN_NETWORK_CONFIRM="${lan_confirm}" \
  deploy/local-node/scripts/configure-larm-lan-access.sh apply
```

Rollback is accepted only for a rule recorded as added by this tool:

```bash
lan_rollback_plan="$(sudo deploy/local-node/scripts/configure-larm-lan-access.sh rollback-plan)"
printf '%s\n' "${lan_rollback_plan}"
lan_rollback_confirm="$(jq -er .confirmation <<<"${lan_rollback_plan}")"
sudo env LARM_LAN_NETWORK_ROLLBACK_CONFIRM="${lan_rollback_confirm}" \
  deploy/local-node/scripts/configure-larm-lan-access.sh rollback
```

通常のreleaseは、review済み完全commitから非特権builderがbundleを作り、署名済みdesired intentを
root activatorへ渡します。activatorは候補コードやtestを実行せず、署名、manifest、tree digestを再検証して
atomic切替とdaemon restartだけを行います。

```bash
cd /srv/ai/apps/local-LLM-harness
# Host preparation, only when required:
# sudo deploy/local-node/scripts/prepare-host.sh
# As ugnoguchi, prepare the pinned external Embedding runtime when required:
# deploy/local-node/scripts/prepare-embedding-runtime.sh
deploy/local-node/scripts/preflight-larm.sh
# Complete the reviewed backup block above before installation.
sudo deploy/local-node/scripts/install-services.sh
approved_commit="$(git rev-parse HEAD)" # review済みの完全commitと照合する
LARM_RELEASE_COMMIT="${approved_commit}" deploy/local-node/scripts/build-larm-release.sh
# larm-release-activator.pathが署名済みintentを検出してroot activatorへ引き継ぐ。
systemctl status larm-release-activator.service --no-pager
curl -sS http://127.0.0.1:9810/v1/release-convergence \
  -H "Authorization: Bearer ${LARM_API_TOKEN}" | jq
sudo systemctl start llama-swap-worker.service larm-daemon.service  # first install only
deploy/local-node/scripts/verify.sh
deploy/local-node/scripts/smoke-larm.sh
# After loading /etc/larm/larm.env without printing it, run the HTTP Agent Connection canary:
# LARM_BASE_URL=http://gnosis.local:9810 \
# LARM_AGENT_PROFILE=contextstill-background \
# LARM_AGENT_AUDIENCE=saaa-desktop \
# LARM_AGENT_CLIENT=contextstill \
# LARM_EXPECTED_MODEL=qwen-agent-worker \
# LARM_EXPECTED_RELEASE_COMMIT="$(git rev-parse HEAD)" \
# bun run smoke:agent-http
# Embedding model staging・release activation後のquery/pass、renew、revoke、release canary:
# LARM_EXPECTED_RELEASE_COMMIT="$(git rev-parse HEAD)" bun run smoke:embedding
# LARM_CANARY_AUDIO_FILE=/path/to/non-sensitive.wav deploy/local-node/scripts/smoke-voice.sh
# After production calibration has changed deploy/local-node/slo.yaml to calibrated:
# LARM_CANARY_EVIDENCE_DIR=/srv/ai/logs/larm-canary \
# LARM_BENCHMARK_AUDIO_FILE=/path/to/non-sensitive.wav \
# deploy/local-node/scripts/canary-gate.sh
```

## SAAA基本応答セットの運用

SAAAはAgent Profileと必要なProvider subsetを要求します。LARMはその時点のcatalog、priority、resource
policyからrouteとruntimeを解決し、必要なProviderを準備します。SAAAは特定の内部port、systemd unit、
起動済みprocessをモデルidentityとして扱いません。

現在のcatalogでOrnith構成を使用する場合、Agent Profile `saaa-conversation-ornith15`を選択します。旧client向けの
`saaa-qwen38`はGemma 4構成のfrozen legacy profileとして内容を変更せず残します。一つの
Agent Connectionが`tts`（VOICEVOX）、`asr`（Qwen3 ASR）、`backchannel`（Qwen 3.5 2B、64K）、
`embedding`（multilingual E5）、`llm`（Ornith 1.5 35B、128K）を同じTTLへ固定します。Qwen 2Bは
profile session中だけ維持します。新profileがcatalogにない旧LARMへ接続する場合、
SAAAは`saaa-qwen38`へfallbackし、claimに存在するProviderだけを使用します。`llm`だけを必須とし、
`backchannel`がなければ短応答も`llm`へ送ります。
consumerはclaimで返されたProviderごとのmodel、短期credential、Chat Completionsのcontext windowを使用し、
session終了時にConnectionをreleaseします。

Gemma 4 26B-A4Bを使用する場合は、明示selector `SAAA-gemma4-26b`を要求します。対応するAgent Profile
`saaa-conversation-gemma4-26b-voice`は`llm`、`asr`、日本語`tts`（VOICEVOX）、英語`tts-english`（KittenTTS Nano FP32）、
`embedding`、CPU上のRuri発話態度分類`system-one`を含みます。backchannelは起動しません。
英語TTSはCPU 4スレッド・warm 1 instance、既定声Rosie、男性声Hugoを選べます。モデル名は
`kitten-tts-nano-0.8-fp32`、capabilityは`speech.tts.english`です。consumerは言語と声の選択に応じてProviderを明示します。
Eumenesの既存`speak`は`tts`を使用するため、この追加だけで英語へ自動切替しません。
英語Providerだけを確認する場合は`bun run deploy/local-node/scripts/smoke-kittentts-profile.ts`を使います。
実行環境は`bash deploy/local-node/scripts/prepare-kittentts-runtime.sh`で準備し、新規unitの増分登録には
管理者権限で`bash deploy/local-node/scripts/install-kittentts-service.sh`を実行します。

Gemma runtimeは512Kの共有KV poolと4 session、plain decode、warm 1 instanceで定義されています。
メインは256K、補助3 sessionは明示selector `SAAA-gemma4-26b-64k`（LLMのみの
`saaa-conversation-gemma4-26b-64k`）で各64Kを選びます。両Profileは同じruntimeを共有し、最大合計は448Kです。
context上限は入出力込みで、入力予算はメイン256072 token、補助59464 tokenです。Consumerがtoken予算とメイン1本・補助3本を制御します。
専用slotの予約やgatewayでのtoken数の強制検査は行いません。既定の`SAAA` selectorは変更していません。
artifactは`models.yaml`のrevision、size、SHA-256で固定されています。

SAAA向けの公開selectorは`SAAA`、`SAAA-gemma4-26b`、`SAAA-gemma4-26b-64k`、`SAAA-w-Image`、`SAAA-w-music`です。
2026年9月29日のlive canaryでは4件ともAgent Connectionのready、LLM JSON/SSE応答、release後の
credential失効を確認しました。GemmaのLaya System One判断も成功しています。ただし、Connectionのreadyは
media Variantの起動や生成成功を意味しません。詳細は
[`../../specs/quality-maintainability-improvement-plan.html`](../../specs/quality-maintainability-improvement-plan.html)のR7に記録しています。

## Media Runtime Variant

`music`と`image`は同じ`accelerator-media-heavy`排他groupに属し、同時には起動しません。
media Variantの基本Agent Profileは`saaa-conversation-gemma4-26b-voice`です。画像・楽曲生成は要求が来るまで停止し、生成終了後のidle TTLで停止します。

```bash
deploy/local-node/scripts/runtime-variant.sh start music
deploy/local-node/scripts/runtime-variant.sh stop music
deploy/local-node/scripts/runtime-variant.sh start image
deploy/local-node/scripts/runtime-variant.sh stop image
```

musicはACE-Stepをloopback port 8090へ起動し、LARMの`/v1/music/*` APIから利用します。imageは
共通workerをloopback port 8091へ起動します。`image-models.json`の既定はH3 Q8_0（6 steps）、
`model=qwen-image-2.1-turbo`で既存Qwen Turbo AD-Q4_K（8 steps）を同じ画像APIから明示選択します。
H3は検証済みsd-cli、Qwenはsd-serverを内部で起動し、生成後に停止します。FLUXは廃止しました。
生成物は`/srv/ai/data/generated/images`へ書き、LARMの認証付き`/v1/image-artifacts/*`から取得します。
起動scriptは稼働中の別Variantとの競合を拒否します。画像はnative起動直前に48 GiB以上の
`MemAvailable`を確認し、生成中は16 GiBの安全床を守ります。既存の常駐モデルを解放しません。
両unitはinstall後もdisabledで、明示起動されるまでmemoryを消費しません。
`SAAA-w-Image`と`SAAA-w-music`のConnection作成だけでは、これらのunitは起動しません。
`POST /v1/images/generations`と`POST /v1/music/generations`が対応unitを起動します。
画像は同期応答、楽曲は非同期jobです。画像生成物は`/v1/image-artifacts/*`から取得します。
この変更のソース・隔離実機受入と本番配備を区別します。移行条件、旧clientのsteps指定、
FLUX資産の削除方針は[H3プライマリ画像生成](../../specs/h3-primary-qwen-secondary-image-service-2026-11-13.html)を参照してください。

Personal State製品contractは別gateです。systemd unitは
`LARM_PERSONAL_STATE_ENABLED=false`と`LARM_PERSONAL_STATE_JOURNAL_ROOT=/var/lib/larm/personal-state`を
明示し、通常のManaged Context利用だけでは有効になりません。SAAA側のDelivery adapter、transactional outbox、
late-output／tool-side-effect fenceとrollback rehearsalが完了するまで既定値を維持します。接続contractは
[`../../specs/personal-state-saaa-integration-handoff.html`](../../specs/personal-state-saaa-integration-handoff.html)
を参照してください。

```bash
curl -sS -X POST http://127.0.0.1:9810/v1/chat/completions \
  -H "Authorization: Bearer ${LARM_API_TOKEN}" \
  -H 'Content-Type: application/json' \
  -d '{"model":"ornith-1.5-35b","stream":false,"messages":[{"role":"user","content":"こんにちは"}]}'
```

通常requestのcontext windowは131,072 token、実入力上限は125,000 token、output reserveは4,096 token、
safety marginは1,976 token、同時実行数は1です。Managed Contextのsource容量保証は別gate・別受入として扱います。

Managed Contextは認定済みのreasoning runtimeがhost中のときだけActiveになります。source本文は
control APIへinlineせず、API tokenと同じprincipal scopeへ先にprovisionします。コマンドはlive
runtimeのcanonical tokenizerでattestationを作成し、本文を表示せず、登録に使うhandle、SHA-256、
byte数、token数、tokenizer digestだけを返します。

```bash
set -a
source /etc/larm/larm.env
set +a
bun run context:source:provision provision policy-v7 /absolute/path/to/policy.txt
curl -sS http://127.0.0.1:9810/v1/context-status \
  -H "Authorization: Bearer ${LARM_API_TOKEN}" | jq
```

Personal Stateのlive受入では通常API tokenではなく、SAAA用Agent Connectionがclaimした短期Provider tokenを
使用します。合成sourceだけで次の有限conformanceを実行し、JSON証跡をrepository外へ保存します。scriptは
provision再送・照会、登録、tools込み計測、View v2、実generation、attempt照合、全層forgetを一巡し、途中失敗時も
同じIDでcleanupを試みます。
このProvider tokenを得るAgent Connectionの作成とclaim自体には通常Bearerが必要です。匿名Connectionのclaimには
Personal State scopeを付与しません。

```bash
umask 077
LARM_PERSONAL_STATE_PROVIDER_TOKEN="${claimed_provider_token}" \
LARM_PERSONAL_STATE_ALLOCATION_ID="${allocation_id}" \
LARM_PERSONAL_STATE_RUNTIME="ornith-general" \
LARM_PERSONAL_STATE_MODEL="ornith-1.5-35b" \
  bun run personal-state:conformance \
  > /srv/ai/logs/larm-canary/personal-state.json
```

この成功だけでは製品gateを開きません。response切断、daemon／SAAA再起動、cross-subject、release変更、
backend abort無視を含むfault injectionとSAAA製品harnessの合格後に限り、明示的に
`LARM_PERSONAL_STATE_ENABLED=true`へ変更します。

既定tokenizer endpointはresidentの<code>http://127.0.0.1:8080</code>です。別の認定runtimeを使う場合は
<code>LARM_CONTEXT_TOKENIZER_ENDPOINT</code>をそのloopback endpointへ設定します。Provisionは512 GiBの
source byte quotaと256 GiB filesystem free floorをprocess間lock内で検査します。登録bodyの
<code>byteCount</code>、<code>tokenCount</code>、<code>tokenizerDigest</code>はコマンド出力を使用し、daemon側で
attestationと再照合されます。

Source Set quotaはprincipalあたり20,000,000 tokenです。一回のActive Viewは131,072 contextから
4,096 output reserveと1,976 safety marginを引いた最大125,000 tokenであり、20M全体を一度に
attentionへ載せる意味ではありません。materialization modeはsource rebuildだけで、KV stateをdiskへ保存しません。
source storeのfilesystem free floorは256 GiBです。利用者試用中は次を確認し、異常時はManaged Context全体を停止します。

```bash
curl -sS http://127.0.0.1:9810/v1/context-status \
  -H "Authorization: Bearer ${LARM_API_TOKEN}" | jq

# systemd overrideまたはunit設定で LARM_CONTEXT_ENABLED=false としてdaemonをrestart
```

identity drift、source検証、quota、filesystem free floor、daemonのrelease/config/boot identityを観測します。
廃止判断とconsumer分離は[`../../specs/saaa-provider-runtime-remediation.html`](../../specs/saaa-provider-runtime-remediation.html)
を参照してください。

HTTP Provider canaryはsecret-free JSONをrepository外へ保存し、root管理の状態機械へ記録します。
consumer完了後、同じProvider世代の24時間soakが合格すると`complete`へ進みます。

```bash
umask 077
LARM_EXPECTED_RELEASE_COMMIT="${approved_commit}" \
  bun run smoke:http-provider-live > /srv/ai/logs/larm-canary/http-provider.json
sudo /usr/local/libexec/larm/record-larm-release-gate canary \
  /srv/ai/logs/larm-canary/http-provider.json
# ContextStill一件完了・成果一回保存・次job境界再評価の証跡を得た後だけ:
# sudo /usr/local/libexec/larm/record-larm-release-gate consumer \
#   /absolute/path/to/contextstill-consumer-evidence.json
# 同一release/config/bootで24時間、96 sample以上、失敗0、最大gap 30分以下となった後だけ:
# sudo /usr/local/libexec/larm/record-larm-release-gate soak \
#   /var/lib/larm/http-provider-soak/status.json
```

consumer証跡はcanaryと同じProvider世代を固定し、次のstrict JSONとします。`configurationRevision`と
`bootEpoch`が保存済みcanaryと一致しない証跡、手動・業務pauseの解除結果、二重保存は受理されません。

```json
{
  "schemaVersion": 1,
  "kind": "consumer-completion",
  "consumer": "contextstill",
  "desiredRelease": "<40桁commit>",
  "configurationRevision": "<64桁config revision>",
  "bootEpoch": "<canaryと同じepoch>",
  "jobIdSha256": "<64桁hash>",
  "result": "completed",
  "persistenceCount": 1,
  "nextBoundaryActivityRechecked": true,
  "observedAt": "2026-09-06T00:00:00Z"
}
```

`larm-http-provider-monitor.timer`は15分ごとにcatalog、JSON、SSEを実行し、
`/var/lib/larm/http-provider-soak/status.json`へ世代別の`sampleCount`、`failureCount`、
`durationSeconds`、`maxGapSeconds`をatomic保存します。失敗履歴は同じ世代内の後続成功では消えず、
release／config／bootのいずれかが変わった場合だけ新しいsoak windowを開始します。

The installer copies and enables Resident/control units but intentionally does not start or restart current units. It
stops, disables, and removes the obsolete `larm-native-qwen-provider.service` unit when present. On an
update, inspect the diff and restart only a changed service when its behavior must be applied;
do not use the first-install start command as a blanket restart. The installer always converges
`qwen-tts.service` and `larm-embedding.service` to disabled without stopping an active process.

`larm-daemon.service`はGit worktreeではなく`/srv/ai/apps/larm-current`を参照します。builderは
`/srv/ai/apps/larm-candidates/&lt;full-commit&gt;`でfrozen installと全gateを非特権実行し、modeを固定したtree
digestとconfig revisionをmanifestへ保存します。全gate後はdev dependencyを除去してproduction dependencyだけを
再installします。root activatorは`/etc/larm/release-signing.pub`だけを信頼し、
候補をroot所有releaseへcopy後にdigestを再検証します。`/health`、`/ready`、OpenAPI、model catalog、Activity、
Profile catalogの軽量contractが不一致なら前世代へ自動rollbackします。実推論は非特権の
`smoke:http-provider-live`が行います。
通常の署名済みrelease適用ではactivatorがdaemonを再起動するため、healthとrelease commitが一致して
readyなら追加のdaemon再起動やhost再起動は不要です。releaseは`bun install --production`で作るので、
daemonまたはProviderの起動scriptがimportするpackageは`dependencies`へ置き、dev dependencyだけに
置かないでください。

旧`release-larm.sh apply`はrollback期間の既存世代向け互換手段であり、新しい自動配備経路には使いません。
互換手段で切り替える場合も、release identityとcatalogの検証後に実ProviderへLLM JSON/SSE、
silence WAVによるASR、TTSのlive canaryを実行し、いずれかの失敗時は前世代へ自動rollbackします。
前世代へ戻す操作は、固定install済みrollback helperを使います。

```bash
sudo /usr/local/libexec/larm/rollback-larm-release
```

credential、model、journalはrelease directory外にあり、upgradeとrollbackで保持されます。dirty source、
暗黙HEAD、未署名intent、symlink escape、並行mutation、digest不一致、contract失敗は拒否します。

Artifact stage and activation are asynchronous. A Runtime with multiple artifacts requires all
of them to reach `succeeded` staging operations before activation. The complete polling example
is in [`../../apps/daemon/README.md`](../../apps/daemon/README.md).

推論trafficを切り替えないshadow比較と、明示confirmation付きfault matrixは次の順で実行します。

```bash
deploy/local-node/scripts/shadow-larm.sh
deploy/local-node/scripts/fault-larm.sh plan
# Reviewして対象を選んだ後だけ:
# sudo env LARM_FAULT_CONFIRM=local-node-attended deploy/local-node/scripts/fault-larm.sh daemon-restart
```

Do not reboot this dual-boot host as part of deployment automation. A reboot can select
Windows and make the node unavailable. Reboot only as an explicit, attended operation.

## Roll back LARM without touching Resident providers

```bash
sudo /usr/local/libexec/larm/rollback-larm-release
systemctl is-active llama-server.service qwen-asr.service whisper-asr.service voicevox-tts.service
```

This rollback does not remove `/etc/larm/larm.env`, artifact staging data, journals, or any model.
Before the Gateway-only cutover, the existing direct Provider ports remain available. After that
cutover, use LARM release rollback first; restoring a single direct Provider and limited CIDR is a
separate attended network rollback. Removing a first-install unit or artifact data is a separate
destructive operator decision and is not part of the rollback command above.

After a successful canary, save aggregate timing, memory, error, queue, config revision, and boot
epoch in a new Spec HTML document. Do not commit prompts, transcripts, audio, credentials, raw model
data, or unredacted logs.

日常の性能切り分けには、release commit一致を要求するSLO canaryとは別に診断benchmarkを使います。
既定ではHTTP JSON、HTTP SSE、ASR、TTSの単体系列と、各LLM応答形式を
音声2系統と同時発射するmixed系列を順番に実行します。Resident Providerは停止・再起動せず、
warmupは最初の要求を集計から除くだけです。

```bash
set -a
source /etc/larm/larm.env
set +a
bun run perf:diagnostic
```

固定fixtureと外部証跡を使う場合は、`LARM_PERF_AUDIO_FILE`へ絶対パス、`LARM_PERF_OUTPUT`へ既存でない
repository外の絶対パスを指定します。反復数は`LARM_PERF_ITERATIONS`、warmup数は
`LARM_PERF_WARMUPS`、系列は`LARM_PERF_SCENARIOS`で変更できます。選択肢は
`llm,llm-sse,asr,tts,mixed,mixed-sse`です。HTTP JSONとSSEのfirst token、全体latency、
output tokens/secを同じProviderに対して比較します。

評価専用のOpenAI互換ASRをproduction Bindingの代わりに測る場合は、loopback上の
`POST /v1/audio/transcriptions`を`LARM_PERF_ASR_URL`へ指定します。ASR-onlyではAllocationを作らず、
mixedではLLMとTTSを通常Allocationへ固定し、外部ASRと同時発射します。識別子は
`LARM_PERF_ASR_ROUTE`、`LARM_PERF_ASR_RUNTIME`、`LARM_PERF_ASR_RELEASE`でreportへ固定します。
外部URLはcredential、query、fragmentを含まないHTTP loopbackだけを受理します。

## SLO calibration and network convergence

`deploy/local-node/slo.yaml` is deliberately `uncalibrated` until all four production series have been
measured. That state always fails the comparator. Calibration uses a repository-external raw and
summary path; the summary contains only aggregate identity and metrics. Evidence files are created
with atomic no-overwrite publication and mode 0600, including comparator output. LLM samples require
a valid nonstreaming JSON completion, STT requires non-empty JSON text, and telemetry is sampled
continuously while each series runs. A failed run still publishes its bounded raw error codes and
partial samples before exiting nonzero; it never emits a passing aggregate summary.
`llm-realtime`はOpenAI互換HTTP SSEの最初のcontent deltaをTTFBとします。
`llm-normal`は非streaming HTTP JSONを測ります。

```bash
evidence_dir=/srv/ai/logs/larm-calibration/$(date -u +%Y%m%dT%H%M%SZ)
install -d -m 0700 "${evidence_dir}"
LARM_BENCHMARK_OUTPUT="${evidence_dir}/raw.json" \
LARM_BENCHMARK_SUMMARY="${evidence_dir}/summary.json" \
LARM_BENCHMARK_COMMIT="$(git rev-parse HEAD)" \
LARM_BENCHMARK_SERIES=all \
LARM_BENCHMARK_AUDIO_FILE=/path/to/non-sensitive.wav \
bun run deploy/local-node/scripts/benchmark-larm.ts
```

Before the final cutover, run `network-converge.sh plan`. An apply is accepted only when UFW is
readable, all Provider listeners are already loopback-only, every Provider allow rule is an exact
LAN-CIDR candidate, and `LARM_NETWORK_CONFIRM` equals the displayed digest. Rollback restores one
reviewed port and an IPv4 `/24`–`/32` only; first restore that Provider's operator-backed-up unit and
verify its network listener, then use `rollback-plan` and its separate confirmation digest. If a
multi-rule apply or its post-check fails, the tool restores every rule it already removed and reports
explicitly if that compensation is incomplete.

### Audio8 と VOICEVOX の一時比較

標準の `tts-default` と複合プロファイルの日本語 `tts` は Audio8 を選択します。
Audio8 は warm 最低数 1、VOICEVOX は 0、両方とも解放後の待機時間 0 です。
`tts-voicevox` は元の VOICEVOX を明示選択する復帰用プロファイルとして残します。
Audio8 はユーザーサービス、内部待受先は 127.0.0.1:8097 です。
gfx1151 では `TORCH_ROCM_AOTRITON_ENABLE_EXPERIMENTAL=1` で memory-efficient Attention を有効にします。
計算経路変更前の生成用コンパイルキャッシュを再利用しないよう、
`TORCHINDUCTOR_CACHE_DIR=/srv/ai/cache/audio8-tts/inductor-aotriton-gfx1151` を使います。
モデル・codec・参照 codes は起動時にメモリへ読み込みますが、計算のコンパイルと初回準備は
最初の明示的な合成時に行います。health や claim は合成を行いません。

準備済みの Audio8 モデルと検証済み ROCm 環境があるホストでは、
`bash deploy/local-node/scripts/prepare-audio8-runtime.sh` で独立した実行環境と参照声を準備できます。
比較は `python3 -B deploy/local-node/scripts/compare-audio8-voicevox.py --output /srv/ai/results/larm/tts/audio8-voicevox-next`
で行います。このコマンドは Audio8 を一時起動し、同じ文章を両 API で生成し、終了時に Audio8 を停止します。
既存 VOICEVOX は停止せず、音声と試聴ページは指定した外部ディレクトリへ保存します。

両方とも `/v1/audio/speech` で 24 kHz mono PCM16 の WAV／PCM を返します。
Audio8 は 150 文字までです。voice 省略時は `audio8-ja-butler-v1` を使います。
これは選択済みの候補7を参照とし、音程を変えない1.43倍のテンポ、胸の厚みを足すEQ
（160 Hz +4.5 dB、300 Hz +2.5 dB）、各段の音量調整を含む固定presetです。
`speed=1` はこの選択した声のpresetをそのまま使う意味で、1.43を再度掛けません。
`audio8-ja-01`／`audio8-ja-02` も明示選択でき、この2声は従来どおり後処理なしです。
女性声 `audio8-ja-feminine-clear-v1`（Audio8 女性・透明感・1.35倍速）も明示選択できます。
女性声には音程を変えない1.35倍のテンポと音量調整を適用します。低音EQは使わず、既定声は執事のままです。
声一覧は女性声を `feminine`、執事を `masculine` として返します。
eumenesでは会話Profileを変えずに「声」の選択欄から選びます。
`/health` は `default_voice`、`default_output_preset`、`default_output_processing` を返します。

公開する調整は引き続き speed=1、pitch_scale=0、intonation_scale=1 に限定します。
未対応の調整や stream=true は明示的に拒否します。既定声の後処理には FFmpeg の
atempo／equalizer が必要です。準備コマンドはこの依存と固定参照のchecksumを確認し、
`/srv/ai/models/Edge0/audio8-ja-voices-v4` に参照bankを作成します。元のbankは保持します。
参照07の元試聴ディレクトリを移した場合は `AUDIO8_SELECTED_VOICE_SAMPLES` で指定します。
女性声の準備済みbankを移した場合は `AUDIO8_FEMININE_VOICE_BANK` で指定します。
準備コマンドは音声生成を行わず、各参照の固定transcriptとchecksumを検証して取り込みます。

正式な LARM リリースへ組み込む際の増分登録は `install-audio8-service.sh` で行えますが、
LARM daemon と同じユーザーで実行します。この登録はサービスの有効化・起動を行いません。
既存 Connection は再取得し、新しい descriptor の model と voice を使用してください。
VOICEVOX の数値話者 ID や speed 調整値は Audio8 に引き継げません。

## Unlimited-SVG

`bun run deploy/local-node/scripts/prepare-unlimited-svg.ts --install` prepares the pinned Q8_0 model, BF16 projector, HIP engine with separate encoder/decoder attention settings, and a static user systemd unit outside the source tree. It does not enable a resident worker. LARM starts it only for `imageVectorization` / `vectorization` and stops it after release or idle timeout. Use the claimed `/v1/images/vectorize` endpoint and Provider bearer. The typed request, SVG restrictions, benchmark evidence, and live smoke command are documented in [the Spec HTML](../../specs/unlimited-svg-on-demand-api-2026-12-06.html).
