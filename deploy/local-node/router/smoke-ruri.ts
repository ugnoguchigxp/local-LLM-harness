import { randomUUID } from "node:crypto";
import { readFileSync, writeFileSync } from "node:fs";
import { agentConnectionClaimSchema, publicAgentConnectionSchema, RURI_CONTEXT_NETWORK,
  RURI_CONTEXT_MODEL, publicAgentProfileListV3Schema } from "../../../packages/core/src/index";

const base = process.env.LARM_BASE_URL ?? "http://127.0.0.1:9810";
const output = process.env.LARM_RURI_SMOKE_OUTPUT;
if (!output?.startsWith("/srv/ai/evidence/")) throw new Error("external evidence output required");
const env = readFileSync("/etc/larm/larm.env", "utf8");
const controlToken = env.match(/^LARM_API_TOKEN=(.+)$/m)?.[1]?.replace(/^["']|["']$/g, "");
if (!controlToken) throw new Error("control credential unavailable");
async function request(path: string, body?: unknown, token = controlToken!, method = body === undefined ? "GET" : "POST") {
  return fetch(base + path, { method, headers: { authorization: `Bearer ${token}`, "content-type": "application/json",
    ...(path.endsWith("/claim") ? {} : { "idempotency-key": randomUUID() }) }, ...(body === undefined ? {} : { body: JSON.stringify(body) }) });
}
async function json(response: Response) {
  if (!response.ok) throw new Error(`smoke HTTP status ${response.status}`);
  return await response.json() as any;
}
const result: Record<string, unknown> = { observedAt: new Date().toISOString() };
result.release = await json(await request("/health"));
const profile = process.env.LARM_RURI_SMOKE_PROFILE ?? "lfm2.5";
if (!["lfm2.5", "ornith1.5Strix"].includes(profile)) throw new Error("normal conversation profile required");
const discovery = await json(await request(`/v3/agent-profiles?profile=${profile}`));
publicAgentProfileListV3Schema.parse(discovery);
const discovered = discovery.profiles[0].providers.find((p: any) => p.name === "context-judgment");
if (discovered?.api?.network !== RURI_CONTEXT_NETWORK || discovered.model !== RURI_CONTEXT_MODEL) throw new Error("discovery metadata mismatch");
let connection = await json(await request("/v1/agent-connections", {
  profile, audience: "same-host", providers: ["context-judgment", "system-one"], ttlSeconds: 600,
}));
const id = connection.id;
let token: string | undefined;
try {
  publicAgentConnectionSchema.parse(connection);
  if (connection.agentProfile !== "lfm2.5"
    || connection.providers.find((p: any) => p.name === "context-judgment")?.api?.network !== RURI_CONTEXT_NETWORK) throw new Error("normal profile context API information missing");
  for (let attempt = 0; connection.status !== "ready"; attempt++) {
    if (attempt > 120 || ["failed", "released", "expired"].includes(connection.status)) throw new Error("Ruri connection failed readiness");
    await Bun.sleep(500);
    connection = await json(await request(`/v1/agent-connections/${id}`));
  }
  const claim = await json(await request(`/v1/agent-connections/${id}/claim`, { format: "openai-provider-v1" }));
  agentConnectionClaimSchema.parse(claim);
  const provider = claim.providers.find((p: any) => p.name === "context-judgment");
  const expression = claim.providers.find((p: any) => p.name === "system-one");
  if (!expression || expression.model !== "ruri-v3-30m-speaking-attitude") throw new Error("expression Provider lost");
  if (JSON.stringify(provider.api) !== JSON.stringify(discovered.api) || provider.model !== RURI_CONTEXT_MODEL) throw new Error("claim API information mismatch");
  token = provider.credential.token;
  const { credential, ...publicProvider } = provider;
  result.provider = publicProvider;
  const response = await json(await request("/v1/systemone", provider.api.requestExample, token));
  if (response.routing?.network !== RURI_CONTEXT_NETWORK || response.routing.precision !== "fp32"
    || response.routing.calibration_status !== "provisional-unfitted" || !response.answers.route.scores) throw new Error("inference identity mismatch");
  result.inference = response;
  const { network: _network, ...defaultNetworkRequest } = provider.api.requestExample;
  const defaultNetworkResponse = await json(await request("/v1/systemone", defaultNetworkRequest, token));
  if (defaultNetworkResponse.routing?.network !== RURI_CONTEXT_NETWORK) throw new Error("default network differs from claim");
  result.defaultNetwork = defaultNetworkResponse.routing.network;
  result.connectionApiIncluded = true;
  result.profile = profile;
  result.canonicalProfile = connection.agentProfile;
  result.expression = await json(await request("/v1/systemone", { model: expression.model,
    state: { current_chunk: "こんにちは。お話を聞かせてください。" }, questions: { emotion: {
      type: "choice", instructions: "現在の回答をアシスタント自身が話す表情と声色",
      criteria: { none: "通常", warmth: "親しみ", joy: "喜び", empathy: "寄り添い", curiosity: "興味", surprise: "驚き" },
    } } }, expression.credential.token));
  const invalid = await request("/v1/systemone", { ...provider.api.requestExample, network: "/tmp/unknown" }, token);
  if (invalid.status !== 400) throw new Error("unregistered network accepted");
  result.unregisteredNetworkStatus = invalid.status;
  const previousNetwork = await request("/v1/systemone", { ...provider.api.requestExample, network: "ruri-conv20-s0-fp32-v1" }, token);
  if (previousNetwork.status !== 400) throw new Error("previous network silently executes a different model");
  result.previousNetworkStatus = previousNetwork.status;
} finally {
  await json(await request(`/v1/agent-connections/${id}`, undefined, controlToken, "DELETE"));
}
if (token) {
  const revoked = await request("/v1/systemone", discovered.api.requestExample, token);
  if (revoked.status !== 401) throw new Error("released credential accepted");
  result.releasedCredentialStatus = revoked.status;
}
result.ok = true;
writeFileSync(output, JSON.stringify(result, null, 2) + "\n", { mode: 0o600 });
console.log(JSON.stringify({ ok: true, model: RURI_CONTEXT_MODEL, network: RURI_CONTEXT_NETWORK,
  profile, provider: "context-judgment", expressionProvider: "system-one", apiInfoIncluded: true, precision: "fp32", output }));
