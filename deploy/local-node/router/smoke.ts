import { randomUUID } from "node:crypto";
import { readFileSync, writeFileSync } from "node:fs";
import { isDeepStrictEqual } from "node:util";

const base = process.env.LARM_BASE_URL ?? "http://127.0.0.1:9810";
const token = process.env.LARM_API_TOKEN;
const output = process.env.LARM_ROUTER_SMOKE_OUTPUT;
const phase = process.env.LARM_ROUTER_SMOKE_PHASE ?? "after";
if (!token || !output?.startsWith("/srv/ai/evidence/")) throw new Error("control credential and external evidence path required");
async function request(path: string, body?: unknown, bearer = token!, method = body === undefined ? "GET" : "POST") {
  return fetch(base + path, { method, headers: { authorization: `Bearer ${bearer}`, "content-type": "application/json",
    ...(path.endsWith("/claim") ? {} : { "idempotency-key": randomUUID() }) }, ...(body === undefined ? {} : { body: JSON.stringify(body) }) });
}
async function json(response: Response) {
  if (!response.ok) throw new Error(`smoke request failed ${response.status}`);
  return await response.json() as any;
}
async function connect(profile: string) {
  let connection = await json(await request("/v1/agent-connections", { profile, audience: "same-host", providers: ["system-one"], ttlSeconds: 600 }));
  const id = connection.id;
  try {
    for (let attempt = 0; connection.status !== "ready"; attempt++) {
      if (attempt > 600 || ["failed", "released", "expired"].includes(connection.status)) throw new Error("smoke connection failed readiness");
      await Bun.sleep(100); connection = await json(await request(`/v1/agent-connections/${id}`));
    }
    const claim = await json(await request(`/v1/agent-connections/${id}/claim`, { format: "openai-provider-v1" }));
    const provider = claim.providers.find((p: any) => p.name === "system-one");
    if (!provider) throw new Error("missing claimed Provider");
    return { provider, release: () => request(`/v1/agent-connections/${id}`, undefined, token!, "DELETE") };
  } catch (error) {
    await request(`/v1/agent-connections/${id}`, undefined, token!, "DELETE"); throw error;
  }
}
const result: any = { phase, checkedAt: new Date().toISOString(), legacy: {} };
result.release = await json(await request("/health"));
for (const [name, profile, state, criteria] of [
  ["intent", "ruri-user-intent", { text: "明日の鎌倉の天気を教えてください。", previous_agent: null },
    { request: "依頼", chat: "会話", followup: "作業への返答", noise: "雑音", incomplete: "発話途中" }],
  ["attitude", "ornith1.5Strix", { current_chunk: "設定画面を開いてください。" },
    { none: "通常", warmth: "親しみ", joy: "喜び", empathy: "寄り添い", curiosity: "興味", surprise: "驚き" }],
] as const) {
  const session = await connect(profile);
  try {
    const body = { model: session.provider.model, state, questions: { [name]: { type: "choice", instructions: name === "intent" ? "最新のユーザー発言の意図を分類してください" : "現在の回答をアシスタント自身が話す表情と声色", criteria } } };
    const response = await json(await request("/v1/systemone", body, session.provider.credential.token));
    if (response.model !== session.provider.model || !response.answers[name]?.choice) throw new Error("legacy contract mismatch");
    result.legacy[name] = { model: response.model, answers: response.answers, usage: response.usage,
      head_revision: response.routing?.head_revision, calibration_revision: response.routing?.calibration_revision };
  } finally { await session.release(); }
}
if (phase !== "before") {
  const discovery = await json(await request("/v3/agent-profiles?profile=eumenes-router"));
  if (!discovery.profiles.some((p: any) => p.providers.some((v: any) => v.name === "system-one" && v.protocol === "larm.system-one.v1"))) throw new Error("Router discovery mismatch");
  const session = await connect("eumenes-router");
  const provider = session.provider;
  const criteria = Object.fromEntries(Array.from({ length: 128 }, (_, i) => [`t${i}.redirect:music.create`, "音楽や効果音を新しく作る"]));
  const body = { model: provider.model, state: { text: "違う、再生ではなく作曲してほしい", previous_user: "音楽をつくって", previous_agent: "曲を流しますね。" },
    questions: { route: { type: "choice", instructions: "利用者の発言をどこへ渡すか選ぶ", criteria } } };
  try {
    const started = performance.now();
    const response = await json(await request("/v1/systemone", body, provider.credential.token));
    const elapsed = performance.now() - started;
    const answer = response.answers.route;
    if (JSON.stringify(Object.keys(answer.probabilities)) !== JSON.stringify(Object.keys(criteria))
      || Math.abs(Object.values(answer.probabilities).reduce((s: number, p) => s + Number(p), 0) - 1) > 1e-4
      || response.truncated !== false || !response.routing.head_revision || !response.routing.calibration_revision) throw new Error("Router coverage/revision mismatch");
    const extraction = await request("/v1/systemone", { ...body, questions: { fields: { type: "extract", instructions: "場所", schema: {
      type: "object", required: ["place"], properties: { place: { type: "string" } } } } } }, provider.credential.token);
    if (extraction.status !== 400 || ((await extraction.json()) as any).error?.code !== "unsupported_question_type") throw new Error("extract rejection mismatch");
    result.router = { model: response.model, head_revision: response.routing.head_revision, calibration_revision: response.routing.calibration_revision,
      calibration_status: response.routing.calibration_status, criteria: 128, probability_sum: Object.values(answer.probabilities).reduce((s: number, p) => s + Number(p), 0), elapsed_ms: elapsed, extract_status: extraction.status };
  } finally { await session.release(); }
  const revoked = await request("/v1/systemone", body, provider.credential.token);
  if (revoked.status !== 401) throw new Error(`released Router credential returned ${revoked.status}`);
  result.router.revoked_status = revoked.status;
  if (process.env.LARM_ROUTER_SMOKE_BASELINE) {
    const baseline = JSON.parse(readFileSync(process.env.LARM_ROUTER_SMOKE_BASELINE, "utf8"));
    if (!isDeepStrictEqual(result.legacy, baseline.legacy)) throw new Error("legacy model or answer drift after deployment");
    result.legacy_identical_to_before = true;
  }
}
writeFileSync(output, JSON.stringify(result, null, 2) + "\n", { flag: "wx", mode: 0o600 });
console.log(`Router ${phase} smoke passed; no request bodies or credentials written`);
