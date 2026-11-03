import { z } from "zod";

export const RURI_CONTEXT_MODEL = "eumenes-ruri-context-v1";
export const RURI_CONTEXT_NETWORK = "ruri-conv20-structure-v1-s0-fp32-v1";
export const RURI_CONTEXT_SCENARIO = "tool-routing-v1";
const characters = (max: number) => z.string().refine(value => Array.from(value).length <= max);
export const ruriContextStateSchema = z.object({ text: characters(400).refine(value => value.trim().length > 0) }).strict();
export const ruriContextCriteriaSchema = z.record(
  z.string().min(1).max(96).regex(/^[A-Za-z0-9.:_-]+$/),
  characters(4096).refine(value => value.trim().length > 0),
).refine(value => Object.keys(value).length >= 1 && Object.keys(value).length <= 128);

export const systemOneApiInfoSchema = z.object({
  version: z.literal("ruri-context-api.v1"),
  method: z.literal("POST"),
  path: z.literal("/v1/systemone"),
  contentType: z.literal("application/json"),
  scenario: z.literal(RURI_CONTEXT_SCENARIO),
  network: z.literal(RURI_CONTEXT_NETWORK),
  precision: z.literal("fp32"),
  inputFormat: z.literal("latest-text-card-pair.v1"),
  limits: z.object({ textCharacters: z.literal(400), pairTokens: z.literal(512),
    totalCriteria: z.literal(128), questions: z.literal(8), concurrentRequests: z.literal(1) }).strict(),
  requestExample: z.record(z.string(), z.unknown()),
  responseFields: z.array(z.string()),
  notes: z.array(z.string()),
}).strict();

export function systemOneApiInfo(model: string): z.infer<typeof systemOneApiInfoSchema> | undefined {
  if (model !== RURI_CONTEXT_MODEL) return undefined;
  return {
    version: "ruri-context-api.v1", method: "POST", path: "/v1/systemone", contentType: "application/json",
    scenario: RURI_CONTEXT_SCENARIO, network: RURI_CONTEXT_NETWORK, precision: "fp32",
    inputFormat: "latest-text-card-pair.v1",
    limits: { textCharacters: 400, pairTokens: 512, totalCriteria: 128, questions: 8, concurrentRequests: 1 },
    requestExample: { model, scenario: RURI_CONTEXT_SCENARIO, network: RURI_CONTEXT_NETWORK,
      state: { text: "明日の天気を調べてください。" }, questions: { route: {
        type: "choice", instructions: "候補ツールとの関連度を評価する",
        criteria: { "weather.forecast": "今日・明日・明後日の天気を調べる", "music.create": "音楽や効果音を新しく作る" },
      } } },
    responseFields: ["answers.*.choice", "answers.*.scores", "answers.*.probabilities", "routing.network",
      "routing.precision", "routing.inference_ms", "routing.calibration_status"],
    notes: [
      "endpoint・model・Bearer credentialは同じclaimの値を使用する。scenario/network省略時はここに記載した固定版を使用する。",
      "stateは最新のtextだけ。履歴・images・学習要求・任意のモデルパスは受け付けない。",
      "instructionsは説明用でモデル入力には加えない。モデル入力は最新textと各criteriaの説明文の組。",
      "全候補を独立sigmoidで採点する。choiceは最大スコアの候補で、ツール実行の許可ではない。",
      "calibration_status=provisional-unfitted。probabilitiesは候補間softmaxで、正解率やツール利用の確率ではない。",
      "依頼と参照を区別する63文を追加学習し、conversation.respondの正例8文も含む。ただし追加学習文での会話の最上位一致は0/8。会話へ戻す閾値は未校正で、利用側が評価する。別のツール有無分類器は呼ばない。",
      "超過入力は400で拒否し、黙って切り捨てない。推論中は503 resource_exhausted。未知のscenario/networkは400。",
    ],
  };
}
