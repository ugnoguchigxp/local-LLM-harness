import { writeFileSync } from "node:fs";
import { routerHarness } from "./harness";

// This launches only an isolated LARM daemon. The endpoint must be an already
// running evaluation Provider; the harness cannot manage production services.
const endpoint = process.env.ROUTER_EVALUATION_ENDPOINT ?? "http://127.0.0.1:18097";
const output = process.env.ROUTER_EVALUATION_OUTPUT;
if (!output || !output.startsWith("/srv/ai/evidence/")) throw new Error("an external evidence output path is required");
const harness = await routerHarness(endpoint);
let session: Awaited<ReturnType<typeof harness.connect>> | undefined;
try {
  session = await harness.connect();
  const provider = session.provider;
  const criteria = Object.fromEntries(Array.from({ length: 128 }, (_, i) => [`t${i}.redirect:music.create`, "音楽・効果音を新しく作る"]));
  const request = { model: provider.model, state: { text: "違う、音楽を作ってほしい", previous_user: "音楽をつくって", previous_agent: "曲を流しますね。" },
    questions: { route: { type: "choice", instructions: "利用者の今の発言を、どこへ渡すか選んでください", criteria } } };
  const started = performance.now();
  const response = await harness.request("/v1/systemone", request, provider.credential.token);
  const elapsedMs = performance.now() - started;
  if (!response.ok) throw new Error(`Router evaluation failed ${response.status}`);
  const body = await response.json() as any;
  if (JSON.stringify(Object.keys(body.answers.route.probabilities)) !== JSON.stringify(Object.keys(criteria))) throw new Error("criterion coverage/order mismatch");
  const sum = Object.values(body.answers.route.probabilities).reduce((s: number, p) => s + (p as number), 0);
  if (Math.abs(sum - 1) > 1e-4 || body.truncated !== false) throw new Error("invalid Router probability output");
  const extract = await harness.request("/v1/systemone", { model: provider.model, state: { text: "鎌倉の天気" }, questions: {
    fields: { type: "extract", instructions: "場所", schema: { type: "object", required: ["place"], properties: { place: { type: "string" } } } },
  } }, provider.credential.token);
  if (extract.status !== 400 || ((await extract.json()) as any).error?.code !== "unsupported_question_type") throw new Error("extract fallback contract mismatch");
  const rawCall = (criteria: string) => fetch(provider.endpoint, { method: "POST", headers: {
    authorization: `Bearer ${provider.credential.token}`, "content-type": "application/json" },
    body: `{"model":"${provider.model}","state":{"text":"作曲して"},"questions":{"route":{"type":"choice","instructions":"担当を選ぶ","criteria":{${criteria}}}}}` });
  const numeric = await rawCall('"2":"音楽を作る","1":"音楽を作る"');
  const numericBody = await numeric.text();
  if (numeric.status !== 200 || numericBody.indexOf('"2":') >= numericBody.indexOf('"1":')) throw new Error("integer candidate order changed on the wire");
  const duplicate = await rawCall('"same":"音楽を作る","same":"音楽を作る"');
  if (duplicate.status !== 400) throw new Error("duplicate candidate was silently dropped");
  writeFileSync(output, JSON.stringify({ profile: "eumenes-router", isolated_daemon: true,
    criteria: 128, status: response.status, elapsed_ms_single_call: elapsedMs, probability_sum: sum,
    model: body.model, head_revision: body.routing.head_revision, calibration_revision: body.routing.calibration_revision,
    calibration_status: body.routing.calibration_status, extract_status: extract.status,
    integer_id_wire_order_preserved: true, duplicate_criteria_status: duplicate.status }, null, 2) + "\n", { flag: "wx", mode: 0o600 });
  console.log("Router evaluation discovery/connection/claim, 128 criteria and extract rejection verified");
} finally {
  await session?.close(); harness.close();
}
