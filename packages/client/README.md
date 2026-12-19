# @larm/client

OpenAI互換HTTP APIと、管理・高度用途向けAllocation lifecycleを扱う参照TypeScript clientです。Route判断、暗黙fallback、
release選択、Cloud fallbackは行いません。Idempotency-Key、poll、renew、boot epoch変更、timeout、
AbortSignal、確実なreleaseを一か所で扱います。pollの全体期限は進行中のHTTPにも適用し、処理と
releaseが両方失敗した場合は双方を含む`AggregateError`を返します。

音楽・画像・LLM・TTS・ASR・Embeddingの対象APIでは、4 KiB以上の文字列本文とASRのWAV・PCM multipartを、
元より小さくなる場合にgzipで送信します。旧LARMへ接続するときは`requestCompression: false`を指定してください。
応答のgzip交渉・逐次展開は標準fetchが担当します。独自fetchにも同じ動作が必要です。
SSEとWAV・PCM応答は途中から展開できます。PNG・JPEG・Opusなどの圧縮済みメディアと判断APIは再圧縮しません。
詳しくは[双方向HTTP圧縮の契約](../../specs/http-media-compression-2026-10-17.html)を参照してください。

音楽・画像などを直接fetchする場合も、公開helperで同じ送信圧縮を利用できます。

```ts
import { compressLarmMediaRequest } from "@larm/client";

const path = "/v1/images/generations";
const init = await compressLarmMediaRequest(path, {
  method: "POST",
  headers: { "content-type": "application/json", authorization: `Bearer ${token}` },
  body: JSON.stringify(imageRequest),
  signal,
});
const response = await fetch(`${baseUrl}${path}`, init);
```

```ts
import { LarmClient } from "@larm/client";

const larm = new LarmClient({
  baseUrl: "http://127.0.0.1:9810",
  apiToken: process.env.LARM_API_TOKEN,
});
for await (const event of larm.streamChatCompletion({
  model: "ornith-1.5-strix-lean",
  messages: [{ role: "user", content: "hello" }],
})) {
  // 検証済みdeltaをUIや句単位TTSへ即時に渡す。
}
```

音声を含む完全な例は[`../../examples/voice-client.ts`](../../examples/voice-client.ts)を参照してください。
API tokenとmanagement tokenは別設定で、通常requestへmanagement tokenを送信しません。daemonのboot
epochが変わった場合は自動retryせず`LarmEpochChangedError`を返します。標準HTTP consumerは重複副作用を
確認してから次requestを新規送信し、legacy Allocation利用者だけが再Allocationします。

移行期間の管理・rollback用途として、Profile一覧、Connection作成・poll、semantic health、claim、renew、releaseも型付きで
提供します。claimされた短期tokenはLARM clientの任意な長期control tokenと混ぜず、返された
`baseUrl`と`model`へそのまま設定します。Agent Connection lifecycleは`apiToken`を省略でき、Clientは
その場合Authorization headerを送りません。新しいSAAA／ContextStill consumerはこのlifecycleを使わず、通常の
Allocation、Gateway、管理APIは引き続き認証必須です。`getHealth()`と`getReadiness()`もAuthorization
headerを送らず、host到達不能とhost非readyを分離します。最後に観測したresponse headerは
`observedConfigRevision`と`observedBootEpoch`で確認できます。

Agent Connection作成時の`providers`は任意です。省略時はProfile全体を準備し、指定時はそのProviderだけを
allocate、semantic probe、claimします。たとえばSAAAの単発LLM実行は`providers: ["llm"]`、短い応答だけなら
`providers: ["backchannel"]`を指定すると、無関係なProviderのbusy状態にreadyが阻害されません。

```ts
const gatewayUrl = process.env.LARM_BASE_URL;
if (!gatewayUrl) throw new Error("LARM_BASE_URL must come from host discovery or operator configuration");
const larm = new LarmClient({
  baseUrl: gatewayUrl,
  apiToken: process.env.LARM_API_TOKEN,
});

const health = await larm.getHealth();
const readiness = await larm.getReadiness();
if (health.status !== "ok" || readiness.status !== "ready") {
  throw new Error("LARM is not ready");
}

const models = await larm.listOpenAiModels();
if (!models.data.some(({ id }) => id === "ornith-1.5-strix-lean")) {
  throw new Error("Requested public model is not available");
}
for await (const event of larm.streamChatCompletion({
  model: "ornith-1.5-strix-lean",
  messages: [{ role: "user", content: "hello" }],
})) {
  // iteratorはUTF-8境界、chunk schema、finish、data: [DONE]をfail closedで検証する。
}

```

ContextStillの標準接続は公開selector `contextStill` を指定し、claim応答の接続情報を使います。
`contextstill-background` の `llm` はOrnith 1.5 STRIX_LEANに解決し、`system-one` はLaya、`embedding` はRuriを使います。
LLMを呼ぶ前にProfileの公開ドキュメントから `contextWindow` を読み、実modelのtokenizerでsystem prompt、tool schema、
履歴、検索結果、入力本文の合計を計測して出力に必要な枠を確保します。

Qwen 3.8のNightWorkerとContextStill 64K・128Kの専用Profileは提供を終了しました。
固定モデル名を保存していたconsumerは、使用するProfileとProviderの接続情報を再取得してください。

## SAAA Provider選択

SAAAは対象Agent Profileを作成し、必要なProvider subsetを指定します。特定のモデル、内部runtime、portを
clientへ固定せず、claimで返された`model`、`baseUrl`、短期credential、context windowを使用します。
次は、claimで`qwen3.8`が返された場合の通常Chat例です。

```ts
for await (const event of larm.streamChatCompletion({
  model: "qwen3.8",
  messages: [{ role: "user", content: "hello" }],
})) {
  // 実体のruntimeはLARMが要求とpolicyから解決する。
}
```

snapshotを実際に利用する場合は、事前に明示Allocationを取得し、`createContext()`と
`createContextView()`で同じAllocationへsourceとViewをbindしてから、
`chatWithContext(allocation.id, view.id, body, "llm.coding")`を使用します。Viewは一回だけconsumeされます。
ContextStillではこの経路を選ばず、従来どおり`qwen-agent-worker`を使用します。

```ts
async function runContextStillJob(): Promise<void> {
  const activity = await larm.getServiceActivity().catch(() => undefined);
  if (!activity || activity.state !== "idle" || activity.activeWorkloads !== 0) {
    return; // fail closed。retryAfterMs以降にqueueを再確認する。
  }

  const response = await larm.createChatCompletion({
    model: "qwen-agent-worker",
    messages: [{ role: "user", content: "background job" }],
    stream: false,
  });
  await response.json();
}
```

`openai.chat-completions.v1` Providerは要求形式を維持します。`stream: false`または省略時はJSON、
`stream: true`時は`text/event-stream`です。SSEを選んだ場合は`[DONE]`まで読み、response bodyを
閉じてください。claimの`streaming` fieldやAgent ConnectionはHTTP SSEを使用するためには必要ありません。

### Claimed LLM image input

The on-demand `lfm3-vl-2b` selector exposes the same claimed Chat Completions image-input contract. It runs one request at a time with an 8192-token context and uses CPU. After the connection is released and the provider is idle, it is eligible for shutdown after 60 seconds. It does not implement the separate visual-perception detection or segmentation API.

The `visualPerception` selector also uses LFM3-VL for on-demand image descriptions through `client.perceive`. Use the claimed provider's `model` and `task: "describe"`. Detection, OCR, grounding and mask tasks are not supported by this provider; continue to use the dedicated object-recognition and OCR services for those functions.

Read the LLM Provider's `chatInput` in v3 discovery and claim. It advertises JPEG,
PNG and uncompressed BMP data URLs, raw-image dimensions and bytes, request and
history image counts, token counting, and the configured inference-audit payload
retention. The current retained Ornith profile is `ornith1.5Strix`; do not request
the retired `ornith1.5Strix-64k` selector.

A backend can call `client.countChatInputTokens(chatRequest, provider.credential.token)`
before inference. It uses the same complete `messages`, tools and `max_tokens` as
Chat Completions. `promptTokens` includes image embeddings; `textTokens` includes
role/template/tool tokens. Check `fits` and `inputBudgetTokens`, then submit the
same request to the claimed Provider. Generation counts again and rejects an
excess with `context_budget_exceeded`; the preflight is not a capacity reservation.
The count-only operation does not retain the request payload and never generates
an answer. No automatic retry is made for this POST or for inference.

Send images as ordered `content` parts with `type: "image_url"` and
`image_url.url: "data:image/png;base64,..."` in user messages. Text parts are optional.
Read saved bytes in your backend; authenticated consumer image URLs and upload IDs
are not accepted by this contract. Resend necessary history image parts on each
request. Do EXIF orientation correction, color management and alpha compositing
in the consumer when those are needed: the Provider reads encoded pixels and
converts to RGB, discarding alpha. Credentials stay in the consumer backend.
