import { expect, test } from "bun:test";
import { routerHarness } from "../../../benchmarks/router/harness";

test("Router discovery, claim, scoped inference, validation, unsupported extraction and revocation", async () => {
  let busy = false, calls = 0, missing = false;
  const peer = Bun.serve({ hostname: "127.0.0.1", port: 0, fetch: async request => {
    calls++;
    const body = await request.json() as any;
    if (busy) return Response.json({ error: { code: "resource_exhausted" } }, { status: 503 });
    if (Object.values(body.questions).some((q: any) => q.type === "extract")) {
      return Response.json({ error: { code: "unsupported_question_type" } }, { status: 400 });
    }
    return Response.json({ model: body.model, truncated: false,
      answers: Object.fromEntries(Object.entries(body.questions).map(([id, q]: [string, any]) => {
        const ids = Object.keys(q.criteria);
        return [id, { type: "choice", choice: ids[0], confidence: 1 / ids.length,
          probabilities: Object.fromEntries((missing ? ids.slice(1) : ids).map(key => [key, 1 / ids.length])),
          scores: Object.fromEntries(ids.map(key => [key, .5])) }];
      })), routing: { head_revision: "fixture-v1", calibration_revision: "unfitted-v1" }, usage: { input_tokens: 200, output_tokens: 0 } });
  } });
  const harness = await routerHarness(`http://127.0.0.1:${peer.port}`);
  let session: Awaited<ReturnType<typeof harness.connect>> | undefined;
  try {
    const discovery = await (await harness.request("/v3/agent-profiles?profile=eumenes-router")).json() as any;
    expect(discovery.profiles[0].providers[0]).toMatchObject({ name: "system-one", capability: "decision.system-one", protocol: "larm.system-one.v1" });
    session = await harness.connect();
    const provider = session.provider;
    expect(provider.endpoint).toBe(`${harness.base}/v1/systemone`);
    const input = { model: provider.model, state: { text: "違う、作曲してほしい", previous_user: "音楽をつくって", previous_agent: "曲を流しますね。" },
      questions: { route: { type: "choice", instructions: "担当を選ぶ", criteria: Object.fromEntries(Array.from({ length: 128 }, (_, i) => [`t${i}.redirect:music.create`, "音楽を作る"])) } } };
    const infer = (value: unknown) => harness.request("/v1/systemone", value, provider.credential.token);
    const response = await infer(input);
    expect(response.status).toBe(200);
    const value = await response.json() as any;
    expect(Object.keys(value.answers.route.probabilities)).toEqual(Object.keys(input.questions.route.criteria));
    expect(Object.values(value.answers.route.probabilities).reduce((s: number, p) => s + (p as number), 0)).toBe(1);
    const before = calls;
    expect((await infer({ ...input, model: "in" })).status).toBe(400);
    expect((await infer({ ...input, state: { text: "あ".repeat(2001) } })).status).toBe(400);
    expect(calls).toBe(before);
    const extract = await infer({ ...input, questions: { fields: { type: "extract", instructions: "場所", schema: {
      type: "object", required: ["place"], properties: { place: { type: "string" } } } } } });
    expect(extract.status).toBe(400);
    expect(await extract.json()).toMatchObject({ error: { code: "unsupported_question_type" } });
    busy = true;
    const exhausted = await infer(input);
    expect(exhausted.status).toBe(503);
    expect(await exhausted.json()).toMatchObject({ error: { code: "resource_exhausted" } });
    busy = false; missing = true;
    expect((await infer(input)).status).toBe(502);
    await session.close(); session = undefined;
    expect((await infer(input)).status).toBe(401);
  } finally {
    await session?.close(); harness.close(); peer.stop(true);
  }
}, 10_000);
