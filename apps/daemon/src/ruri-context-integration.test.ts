import { expect, test } from "bun:test";
import { routerHarness } from "../../../benchmarks/router/harness";
import { RURI_CONTEXT_MODEL, RURI_CONTEXT_NETWORK, RURI_CONTEXT_SCENARIO, publicAgentConnectionSchema,
  systemOneApiInfo, systemOneRequestSchema } from "@larm/core";

test("GPU context scoring requires explicit selection while ordinary conversation retains expression", async () => {
  let calls = 0, badIdentity = false;
  const peer = Bun.serve({ hostname: "127.0.0.1", port: 0, fetch: async request => {
    calls++;
    const body = await request.json() as any;
    return Response.json({ model: body.model, truncated: false, usage: { input_tokens: 10, output_tokens: 0 },
      routing: { head_revision: "fixture", calibration_revision: "unfitted-temperature-1-v1",
        network: badIdentity ? "unknown" : RURI_CONTEXT_NETWORK, scenario: RURI_CONTEXT_SCENARIO, precision: "fp32" },
      answers: Object.fromEntries(Object.entries(body.questions).map(([key, question]: [string, any]) => {
        const labels = Object.keys(question.criteria);
        return [key, { type: "choice", choice: labels[0], confidence: 1 / labels.length,
          probabilities: Object.fromEntries(labels.map(label => [label, 1 / labels.length])),
          scores: Object.fromEntries(labels.map(label => [label, .2])) }];
      })) });
  } });
  const harness = await routerHarness(`http://127.0.0.1:${peer.port}`, "ruri");
  let session: Awaited<ReturnType<typeof harness.connect>> | undefined;
  try {
    const discovery = await (await harness.request("/v3/agent-profiles?profile=lfm2.5")).json() as any;
    expect(discovery.profiles[0].providers.some((p: any) => p.name === "context-judgment")).toBe(false);
    expect(discovery.profiles[0].providers.find((p: any) => p.name === "system-one")).toMatchObject({
      model: "ruri-v3-30m-speaking-attitude", capability: "decision.system-one" });
    expect(discovery.profiles[0].providers.map((p: any) => p.name)).toEqual([
      "asr", "embedding", "llm", "system-one", "tts", "tts-english",
    ]);
    const alias = await (await harness.request("/v3/agent-profiles?profile=ornith1.5Strix")).json() as any;
    expect(alias.profiles[0].providers.some((p: any) => p.name === "context-judgment")).toBe(false);
    const explicit = await (await harness.request("/v3/agent-profiles?profile=ruri-context")).json() as any;
    expect(explicit.profiles[0].providers).toMatchObject([{ name: "context-judgment", model: RURI_CONTEXT_MODEL,
      capability: "decision.context", api: { network: RURI_CONTEXT_NETWORK, precision: "fp32", method: "POST" } }]);
    session = await harness.connect(["context-judgment"], "ruri-context");
    expect(session.connection.agentProfile).toBe("ruri-context");
    expect(session.providers.map((p: any) => p.name)).toEqual(["context-judgment"]);
    expect(publicAgentConnectionSchema.safeParse(session.connection).success).toBe(true);
    expect(session.connection.providers[0].api).toEqual(systemOneApiInfo(RURI_CONTEXT_MODEL));
    const provider = session.provider;
    expect(provider).toMatchObject({ model: RURI_CONTEXT_MODEL, description: expect.any(String), api: systemOneApiInfo(RURI_CONTEXT_MODEL) });
    const input = structuredClone(provider.api.requestExample);
    expect(systemOneRequestSchema.safeParse(input).success).toBe(true);
    const infer = (body: unknown) => harness.request("/v1/systemone", body, provider.credential.token);
    expect((await infer(input)).status).toBe(200);
    const before = calls;
    for (const invalid of [{ ...input, network: "/tmp/arbitrary" }, { ...input, network: "ruri-conv20-s0-fp32-v1" }, { ...input, scenario: "train" },
      { ...input, state: { text: "a".repeat(401) } }, { ...input, state: { text: "test", previous_agent: "history" } },
      { ...input, model: "in" }, { ...input, model: "ruri-v3-30m-speaking-attitude" }]) expect((await infer(invalid)).status).toBe(400);
    expect(calls).toBe(before);
    badIdentity = true;
    expect((await infer(input)).status).toBe(502);
    badIdentity = false;
    await session.close(); session = undefined;
    expect((await infer(input)).status).toBe(401);
  } finally { await session?.close(); harness.close(); peer.stop(true); }
}, 10_000);

test("Ruri API metadata and new selectors do not extend legacy model requests", () => {
  const input = systemOneApiInfo(RURI_CONTEXT_MODEL)!.requestExample;
  expect(systemOneRequestSchema.safeParse({ ...input, model: "em" }).success).toBe(false);
  expect(systemOneRequestSchema.safeParse({ ...input, questions: Object.fromEntries(Array.from({ length: 9 }, (_, i) => [String(i), (input.questions as any).route])) }).success).toBe(false);
});
