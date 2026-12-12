import { expect, test } from "bun:test";
import { promptRetentionPolicySchema, type AgentProviderProfile, type Registry } from "@larm/core";
import type { ControlPlane } from "./controller";
import { ExecutionGate } from "./execution-gate";
import { SemanticReadiness } from "./semantic-readiness";

function fixture(protocol: AgentProviderProfile["protocol"], capability: string) {
  let status: "HOT" | "BUSY" = "HOT";
  let generation = 1;
  const embeddingSpace = protocol === "larm.embedding.v1" ? {
    contractVersion: "larm-embedding.v1" as const,
    workload: "embedding" as const,
    model: {
      id: "intfloat/multilingual-e5-small",
      revision: "614241f622f53c4eeff9890bdc4f31cfecc418b3",
      artifactDigest: "6".repeat(64),
    },
    dimension: 384,
    inputTypes: ["query", "passage"] as ["query", "passage"],
    prefixes: { query: "query: ", passage: "passage: " },
    normalization: "l2" as const,
    tokenization: {
      kind: "sentencepiece-bpe",
      tokenizerDigest: "0".repeat(64),
      maxTokens: 512,
      truncation: "end" as const,
      pooling: "mean" as const,
    },
  } : undefined;
  const runtime = {
    id: "provider-runtime",
    capability: [capability],
    protocol,
    ...(embeddingSpace ? { embedding: embeddingSpace } : {}),
    backend: "systemd" as const,
    node: "node",
    policy: { class: "resident" as const },
    resources: {
      estimatedMemoryGB: 1,
      maxConcurrentRequests: 1,
      maxQueuedRequests: 0,
      queueTimeoutMs: 10,
    },
    deployment: {
      service: "provider.service",
      healthPort: 8080,
      endpoint: "http://127.0.0.1:8080",
      backendEndpoint: "http://127.0.0.1:8080",
    },
  };
  const registry = {
    nodes: [{
      id: "node",
      displayName: "node",
      endpoint: "http://127.0.0.1",
      resources: { memoryTotalGB: 8, reservedMemoryGB: 1 },
    }],
    runtimes: [runtime],
    profiles: [],
    routes: [],
  } satisfies Registry;
  const control = {
    getBootEpoch: () => "epoch-test",
    resolveAllocation: () => ({
      status: 200 as const,
      body: {
        capability,
        route: "provider-route",
        runtime: runtime.id,
        node: "node",
        endpoint: "http://127.0.0.1:8080",
        status,
        candidateRank: 1,
        fallback: false,
        selectionReason: "primary-live",
        release: "release-1",
        instanceId: `instance-${generation}`,
        instanceGeneration: generation,
      },
    }),
  } as unknown as ControlPlane;
  const provider: AgentProviderProfile = {
    name: "provider",
    capability,
    supportedCapabilities: [capability],
    route: "provider-route",
    publicModel: "public-model",
    protocol,
    readiness: protocol === "openai.chat-completions.v1"
      ? "llm-inference"
      : protocol === "openai.audio-transcriptions.v1"
      ? "stt-transcription"
      : protocol === "larm.embedding.v1"
      ? "embedding"
      : protocol === "larm.system-one.v1"
      ? "system-one"
      : "tts-speech",
    ...(embeddingSpace ? { embeddingSpace } : {}),
  };
  return { registry, control, provider, setStatus: (value: "HOT" | "BUSY") => { status = value; }, replace: () => { generation++; } };
}

test("generation changes discard late probes, and aliases share checks by generation", async () => {
  const { registry, control, provider, replace } = fixture("openai.audio-transcriptions.v1", "speech.stt");
  const first = Promise.withResolvers<Response>();
  let probes = 0;
  const semantic = new SemanticReadiness({
    getRegistry: () => registry, control, executionGate: new ExecutionGate(), timeoutMs: 5_000,
    fetchImpl: async () => ++probes === 1 ? await first.promise : Response.json({ text: "decoded" }),
  });
  const input = { allocationId: "one", provider };
  const old = semantic.check(input);
  replace();
  first.resolve(Response.json({ text: "decoded" }));
  expect(await old).toMatchObject({ ready: false, reason: "binding_changed" });
  const [current, alias] = await Promise.all([
    semantic.check(input),
    semantic.check({ ...input, provider: { ...provider, name: "alias" } }),
  ]);
  expect(current).toMatchObject({ ready: true, name: provider.name });
  expect(alias).toMatchObject({ ready: true, name: "alias" });
  expect(probes).toBe(2);
});

test("embedding checks verify the advertised space and report live upstream saturation", async () => {
  const { registry, control, provider } = fixture("larm.embedding.v1", "embedding.test");
  const space = structuredClone(provider.embeddingSpace!);
  let activeRequests = 0;
  let infers = 0;
  const semantic = new SemanticReadiness({
    getRegistry: () => registry, control, executionGate: new ExecutionGate(), timeoutMs: 1000,
    fetchImpl: async (value, init) => {
      if (String(value).endsWith("/health")) return Response.json({
        embeddingSpace: space, ready: true, modelLoaded: true, service: "embeddingd", activeRequests, queueDepth: 0,
        maxConcurrentRequests: 1, maxQueuedRequests: 0, queueTimeoutMs: 10,
      });
      infers++;
      const req = JSON.parse(String(init?.body));
      return Response.json({
        embeddings: [[1, ...Array(383).fill(0)]], count: 1, dimension: 384, normalize: true, type: req.type, queueWaitMs: 0, encodeMs: 1,
      });
    },
  });
  const input = { allocationId: "one", provider };
  expect(await semantic.check(input)).toMatchObject({ ready: true, acceptingRequests: true });
  activeRequests = 1;
  expect(await semantic.check(input)).toMatchObject({ ready: true, acceptingRequests: false, capacity: { activeRequests: 1 } });
  expect(infers).toBe(2);
  space.model.revision = "f".repeat(40);
  expect(await semantic.check(input)).toMatchObject({ ready: false, acceptingRequests: false });
});

test("System One readiness sends and validates a fixed Japanese typed decision", async () => {
  const { registry, control, provider } = fixture("larm.system-one.v1", "decision.system-one");
  let observed: unknown;
  const readiness = new SemanticReadiness({
    control,
    getRegistry: () => registry,
    executionGate: new ExecutionGate(),
    timeoutMs: 100,
    fetchImpl: async (_input, init) => {
      observed = JSON.parse(String(init?.body));
      return Response.json({
        model: "public-model",
        answers: {
          emotion: {
            type: "choice",
            choice: "none",
            probabilities: { none: 0.9, warmth: 0.1 },
            confidence: 0.8,
          },
        },
        usage: { input_tokens: 12, output_tokens: 0 },
      });
    },
  });
  expect(await readiness.check({ allocationId: "alloc", provider })).toMatchObject({
    ready: true,
    probe: { protocol: "larm.system-one.v1", validated: true },
  });
  expect(observed).toMatchObject({
    model: "public-model",
    state: { response: "設定画面を開いてください。" },
    questions: { emotion: { type: "choice" } },
  });
});

function embeddingResponse(type: "query" | "passage", dimension = 384): Response {
  return Response.json({
    embeddings: [[1, ...Array.from({ length: dimension - 1 }, () => 0)]],
    dimension,
    count: 1,
    type,
    normalize: true,
    queueWaitMs: 0,
    encodeMs: 1,
  });
}

test("embedding readiness validates capacity plus query and passage canaries", async () => {
  const { registry, control, provider } = fixture(
    "larm.embedding.v1",
    "embedding.multilingual-e5-small",
  );
  const requests: Array<{ path: string; body?: unknown; redirect?: RequestInit["redirect"] }> = [];
  const readiness = new SemanticReadiness({
    control,
    getRegistry: () => registry,
    executionGate: new ExecutionGate(),
    timeoutMs: 100,
    fetchImpl: async (input, init) => {
      const path = new URL(String(input)).pathname;
      requests.push({
        path,
        ...(init?.body ? { body: JSON.parse(String(init.body)) as unknown } : {}),
        redirect: init?.redirect,
      });
      if (path === "/health") {
        return Response.json({
          ready: true,
          modelLoaded: true,
          service: "embeddingd",
          activeRequests: 0,
          queueDepth: 0,
        });
      }
      const body = JSON.parse(String(init?.body)) as { type: "query" | "passage" };
      return embeddingResponse(body.type);
    },
  });
  expect(await readiness.check({ allocationId: "alloc", provider })).toMatchObject({
    ready: true,
    acceptingRequests: true,
    capacity: {
      ready: true,
      activeRequests: 0,
      maxConcurrentRequests: 1,
      queueDepth: 0,
      maxQueuedRequests: 0,
      queueTimeoutMs: 10,
      retryAfterMs: 0,
      completionGuaranteed: false,
    },
    probe: { protocol: "larm.embedding.v1", validated: true },
  });
  expect(requests).toEqual([
    { path: "/health", redirect: "manual" },
    {
      path: "/embed",
      redirect: "manual",
      body: { texts: ["readiness query"], type: "query", normalize: true, priority: "low" },
    },
    {
      path: "/embed",
      redirect: "manual",
      body: { texts: ["readiness passage"], type: "passage", normalize: true, priority: "low" },
    },
  ]);

  let embedCalls = 0;
  const mismatch = new SemanticReadiness({
    control,
    getRegistry: () => registry,
    executionGate: new ExecutionGate(),
    timeoutMs: 100,
    fetchImpl: async (input) => {
      if (new URL(String(input)).pathname === "/health") {
        return Response.json({
          ready: true,
          modelLoaded: true,
          service: "embeddingd",
          activeRequests: 0,
          queueDepth: 0,
        });
      }
      embedCalls += 1;
      return embeddingResponse(embedCalls === 1 ? "query" : "query");
    },
  });
  expect(await mismatch.check({ allocationId: "alloc", provider })).toMatchObject({
    ready: false,
    reason: "invalid_response",
  });
});

function validLlmProbeResponse(init?: RequestInit): Response {
  const body = JSON.parse(String(init?.body)) as { stream?: boolean };
  if (body.stream === true) {
    return new Response([
      'data: {"id":"chatcmpl-probe","object":"chat.completion.chunk","created":1,"model":"public-model","choices":[{"index":0,"delta":{"content":"0"},"finish_reason":null}]}\n\n',
      'data: {"id":"chatcmpl-probe","object":"chat.completion.chunk","created":1,"model":"public-model","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n',
      "data: [DONE]\n\n",
    ].join(""), { headers: { "content-type": "text/event-stream; charset=utf-8" } });
  }
  return Response.json({
    id: "chatcmpl-probe",
    object: "chat.completion",
    created: 1,
    model: "public-model",
    choices: [{ index: 0, message: { role: "assistant", content: "0" }, finish_reason: "stop" }],
    usage: { prompt_tokens: 1, completion_tokens: 1, total_tokens: 2 },
  });
}

test("STT semantic probe sends the fixed 8,044-byte silence WAV", async () => {
  const { registry, control, provider } = fixture("openai.audio-transcriptions.v1", "speech.stt");
  let calls = 0;
  const readiness = new SemanticReadiness({
    control,
    getRegistry: () => registry,
    executionGate: new ExecutionGate(),
    timeoutMs: 100,
    fetchImpl: async (_input, init) => {
      calls += 1;
      const form = init?.body as FormData;
      expect(form.getAll("model")).toEqual(["public-model"]);
      const file = form.get("file") as File;
      expect(file.type).toBe("audio/wav");
      expect((await file.arrayBuffer()).byteLength).toBe(8_044);
      return Response.json({ text: "" });
    },
  });
  expect(await readiness.check({ allocationId: "alloc", provider })).toMatchObject({
    ready: true,
    probe: { validated: true, cached: false },
  });
  expect((await readiness.check({ allocationId: "alloc", provider })).probe?.cached).toBeTrue();
  expect(calls).toBe(1);
});

test("TTS readiness never synthesizes, including after cache expiry and concurrent checks", async () => {
  for (const capability of ["speech.tts", "speech.tts.english", "speech.tts.expressive"]) {
    const { registry, control, provider } = fixture("openai.audio-speech.v1", capability);
    const requests: string[] = [];
    const executionGate = new ExecutionGate();
    let clock = 1_000;
    const readiness = new SemanticReadiness({
      control, getRegistry: () => registry, executionGate, timeoutMs: 100, now: () => clock,
      fetchImpl: async (input, init) => {
        requests.push(String(input));
        expect(new URL(String(input)).pathname).toBe("/health");
        expect(init?.method).toBe("GET");
        expect(init?.body).toBeUndefined();
        expect(init?.redirect).toBe("manual");
        expect(executionGate.snapshot("provider-runtime").active).toBe(0);
        return Response.json({ ready: true, status: "ok", model: "public-model" });
      },
    });
    const input = { allocationId: "alloc", provider };
    const checks = await Promise.all([readiness.check(input), readiness.check(input)]);
    for (const health of checks) expect(health).toMatchObject({
      ready: true, acceptingRequests: true, probe: { kind: "health-check", validated: true },
    });
    expect(requests).toHaveLength(1);
    expect(readiness.peek(input)?.probe?.kind).toBe("health-check");
    expect((await readiness.check(input)).probe?.cached).toBeTrue();
    clock += 10_001;
    expect((await readiness.check(input)).ready).toBeTrue();
    expect(requests).toHaveLength(2);
  }
});

test("TTS readiness accepts service health, rejects unhealthy or malformed responses without a synthesis fallback", async () => {
  for (const [body, ready] of [
    [{ status: "healthy" }, true],
    [{ ready: true }, true],
    [{ status: "healthy", backend: { ready: false } }, true], // lazy loading is allowed
    [{ ready: false, status: "healthy" }, false],
    [{ ready: true, status: "starting" }, false],
    [{ ready: true, model: "wrong-model" }, false],
    [{ ready: "true" }, false],
    [{}, false], [null, false], [[], false],
  ] as const) {
    const { registry, control, provider } = fixture("openai.audio-speech.v1", "speech.tts");
    let calls = 0;
    const readiness = new SemanticReadiness({
      control, getRegistry: () => registry, executionGate: new ExecutionGate(), timeoutMs: 100,
      fetchImpl: async (input, init) => {
        calls += 1;
        expect(String(input)).toEndWith("/health");
        expect(init?.method).toBe("GET");
        return Response.json(body);
      },
    });
    expect((await readiness.check({ allocationId: "alloc", provider })).ready).toBe(ready);
    expect(calls).toBe(1);
  }
});

test("TTS health endpoint rejection is a contract mismatch without synthesis fallback", async () => {
  const { registry, control, provider } = fixture("openai.audio-speech.v1", "speech.tts");
  const readiness = new SemanticReadiness({
    control,
    getRegistry: () => registry,
    executionGate: new ExecutionGate(),
    timeoutMs: 100,
    fetchImpl: async () => Response.json(
      { error: { code: "invalid_model", message: "unsupported model" } },
      { status: 400 },
    ),
  });
  expect(await readiness.check({ allocationId: "alloc", provider })).toMatchObject({
    ready: false,
    reason: "provider_contract_mismatch",
  });
});

test("BUSY uses only a fresh successful cache and probe deadlines cannot stall", async () => {
  const { registry, control, provider, setStatus } = fixture("openai.chat-completions.v1", "llm.general");
  let calls = 0;
  const readiness = new SemanticReadiness({
    control,
    getRegistry: () => registry,
    executionGate: new ExecutionGate(),
    timeoutMs: 100,
    fetchImpl: async (_input, init) => {
      calls += 1;
      return validLlmProbeResponse(init);
    },
  });
  expect((await readiness.check({ allocationId: "alloc", provider })).acceptingRequests).toBeTrue();
  setStatus("BUSY");
  expect(await readiness.check({ allocationId: "alloc", provider })).toMatchObject({
    ready: true,
    acceptingRequests: false,
    probe: { cached: true },
  });
  expect(calls).toBe(2);

  const coldCache = new SemanticReadiness({
    control,
    getRegistry: () => registry,
    executionGate: new ExecutionGate(),
    timeoutMs: 100,
    fetchImpl: async () => { throw new Error("must not probe BUSY"); },
  });
  expect(await coldCache.check({ allocationId: "alloc", provider })).toMatchObject({
    ready: false,
    reason: "provider_busy",
  });

  setStatus("HOT");
  const stalled = new SemanticReadiness({
    control,
    getRegistry: () => registry,
    executionGate: new ExecutionGate(),
    timeoutMs: 5,
    fetchImpl: async () => await new Promise<Response>(() => undefined),
  });
  expect(await stalled.check({ allocationId: "alloc", provider })).toMatchObject({
    ready: false,
    reason: "probe_timeout",
  });
});

test("concurrent semantic health checks share one fixed-binding probe", async () => {
  const { registry, control, provider } = fixture("openai.chat-completions.v1", "llm.general");
  let resolveFetch!: (response: Response) => void;
  const response = new Promise<Response>((resolve) => { resolveFetch = resolve; });
  let calls = 0;
  const readiness = new SemanticReadiness({
    control,
    getRegistry: () => registry,
    executionGate: new ExecutionGate(),
    timeoutMs: 100,
    fetchImpl: async (_input, init) => {
      calls += 1;
      if ((JSON.parse(String(init?.body)) as { stream?: boolean }).stream === true) {
        return validLlmProbeResponse(init);
      }
      return await response;
    },
  });
  const first = readiness.check({ allocationId: "alloc-a", provider });
  const second = readiness.check({ allocationId: "alloc-b", provider });
  expect(calls).toBe(1);
  resolveFetch(Response.json({
    id: "chatcmpl-probe",
    object: "chat.completion",
    created: 1,
    model: "public-model",
    choices: [{ index: 0, message: { role: "assistant", content: "0" }, finish_reason: "stop" }],
    usage: { prompt_tokens: 1, completion_tokens: 1, total_tokens: 2 },
  }));
  expect((await first).ready).toBeTrue();
  expect((await second).ready).toBeTrue();
  expect(calls).toBe(2);
});

test("only local retained context pools receive the authenticated non-activity probe marker", async () => {
  const { registry, control, provider } = fixture("openai.chat-completions.v1", "llm.general");
  const configured: Registry = { ...registry, runtimes: [{ ...registry.runtimes[0]!,
    backend: "llama-swap", deployment: { modelId: "fixture", listen: "http://engine", endpoint: "http://engine" },
    promptRetention: promptRetentionPolicySchema.parse({}),
    contextPools: { defaultTokens: 131072, pools: [{ maxTokens: 200000, slots: 1 }, { maxTokens: 131072, slots: 2 }] },
  }] };
  const advertised = { larm_prompt_cache: { authenticated: true },
    larm_on_demand_kv: { enabled: true, idleReleaseMs: 300000 } };
  const scenarios = [
    { current: configured, props: advertised, marked: true },
    { current: registry, props: advertised, marked: false },
    { current: configured, props: {}, marked: false }, // Original fixed engine.
    { current: configured, props: { ...advertised, larm_on_demand_kv: { enabled: false, idleReleaseMs: 300000 } }, marked: false },
    { current: configured, props: { ...advertised, larm_prompt_cache: { authenticated: false } }, marked: false },
    { current: configured, props: { ...advertised, larm_on_demand_kv: { enabled: true } }, marked: false },
    { current: configured, props: advertised, redirected: true, marked: false },
  ];
  for (const scenario of scenarios) {
    const headers: Headers[] = [];
    let propsCalls = 0;
    const readiness = new SemanticReadiness({ control, getRegistry: () => scenario.current, executionGate: new ExecutionGate(),
      timeoutMs: 100, promptRetentionKey: "b".repeat(64), fetchImpl: async (url, init) => {
        if (new URL(String(url)).pathname === "/props") {
          propsCalls += 1;
          expect(String(url)).toBe("http://127.0.0.1:8080/props");
          expect(init?.method).toBe("GET");
          expect(init?.redirect).toBe("error");
          expect(new Headers(init?.headers).get("x-larm-cache-key")).toBe("b".repeat(64));
          if (scenario.redirected) throw new TypeError("redirect rejected");
          return Response.json(scenario.props);
        }
        headers.push(new Headers(init?.headers));
        return validLlmProbeResponse(init);
      },
    });
    expect((await readiness.check({ allocationId: "alloc", provider })).ready).toBeTrue();
    expect(propsCalls).toBe(scenario.current === configured ? 1 : 0);
    expect(headers).toHaveLength(2);
    for (const sent of headers) {
      expect(sent.get("x-larm-kv-probe")).toBe(scenario.marked ? "1" : null);
      expect(sent.get("x-larm-cache-key")).toBe(scenario.marked ? "b".repeat(64) : null);
      expect(sent.has("x-larm-context-tokens")).toBeFalse();
    }
  }
});

test("LLM semantic readiness requires both one-token JSON and OpenAI SSE", async () => {
  const { registry, control, provider } = fixture("openai.chat-completions.v1", "llm.general");
  const requests: Array<{ accept: string | null; body: unknown }> = [];
  const executionGate = new ExecutionGate();
  const valid = new SemanticReadiness({
    control,
    getRegistry: () => registry,
    executionGate,
    timeoutMs: 100,
    fetchImpl: async (_input, init) => {
      requests.push({
        accept: new Headers(init?.headers).get("accept"),
        body: JSON.parse(String(init?.body)) as unknown,
      });
      return validLlmProbeResponse(init);
    },
  });
  expect(await valid.check({ allocationId: "alloc", provider })).toMatchObject({
    ready: true,
    acceptingRequests: true,
    capacity: {
      activeRequests: 0,
      maxConcurrentRequests: 1,
      queueDepth: 0,
      maxQueuedRequests: 0,
      queueTimeoutMs: 10,
      retryAfterMs: 0,
      completionGuaranteed: false,
    },
    probe: { validated: true },
  });
  expect(requests).toEqual([
    {
      accept: "application/json",
      body: {
        model: "public-model",
        messages: [{ role: "user", content: "0" }],
        temperature: 0,
        max_tokens: 1,
        stream: false,
      },
    },
    {
      accept: "text/event-stream",
      body: {
        model: "public-model",
        messages: [{ role: "user", content: "0" }],
        temperature: 0,
        max_tokens: 1,
        stream: true,
      },
    },
  ]);

  const release = await executionGate.acquire(
    "provider-runtime",
    registry.runtimes[0]!.resources,
    new AbortController().signal,
  );
  expect(await valid.check({ allocationId: "alloc", provider })).toMatchObject({
    ready: true,
    acceptingRequests: false,
    capacity: {
      activeRequests: 1,
      maxConcurrentRequests: 1,
      queueDepth: 0,
      maxQueuedRequests: 0,
      queueTimeoutMs: 10,
      retryAfterMs: 10,
      completionGuaranteed: false,
    },
    probe: { cached: true },
  });
  release();

  for (const response of [
    new Response("data: not-json\n\ndata: [DONE]\n\n", {
      headers: { "content-type": "text/event-stream" },
    }),
    new Response('data: {"choices":[{"index":0,"delta":{"content":"0"}}]}\n\n', {
      headers: { "content-type": "text/event-stream" },
    }),
    Response.json({ unexpected: true }),
  ]) {
    let call = 0;
    const invalid = new SemanticReadiness({
      control,
      getRegistry: () => registry,
      executionGate: new ExecutionGate(),
      timeoutMs: 100,
      fetchImpl: async () => call++ === 0
        ? Response.json({
          id: "chatcmpl-probe",
          object: "chat.completion",
          created: 1,
          model: "public-model",
          choices: [{ index: 0, message: { role: "assistant", content: "0" }, finish_reason: "stop" }],
          usage: { prompt_tokens: 1, completion_tokens: 1, total_tokens: 2 },
        })
        : response,
    });
    expect(await invalid.check({ allocationId: "alloc", provider })).toMatchObject({
      ready: false,
      reason: "invalid_response",
    });
  }
});

test("semantic readiness rejects successful responses with mismatched media types and cancels their bodies", async () => {
  const { registry, control, provider } = fixture("openai.chat-completions.v1", "llm.general");
  let cancelled = false;
  const readiness = new SemanticReadiness({
    control,
    getRegistry: () => registry,
    executionGate: new ExecutionGate(),
    timeoutMs: 100,
    fetchImpl: async () => new Response(new ReadableStream({
      start(controller) {
        controller.enqueue(new TextEncoder().encode(JSON.stringify({
          id: "chatcmpl-probe",
          object: "chat.completion",
          created: 1,
          model: "public-model",
          choices: [{ index: 0, message: { role: "assistant", content: "0" }, finish_reason: "stop" }],
          usage: { prompt_tokens: 1, completion_tokens: 1, total_tokens: 2 },
        })));
      },
      cancel() {
        cancelled = true;
        return new Promise<void>(() => undefined);
      },
    }), { headers: { "content-type": "text/plain" } }),
  });
  expect(await readiness.check({ allocationId: "alloc", provider })).toMatchObject({
    ready: false,
    reason: "invalid_response",
  });
  expect(cancelled).toBeTrue();
});

test("semantic readiness cancels a response rejected by its declared size", async () => {
  const { registry, control, provider } = fixture("openai.chat-completions.v1", "llm.general");
  let cancelled = false;
  const readiness = new SemanticReadiness({
    control,
    getRegistry: () => registry,
    executionGate: new ExecutionGate(),
    timeoutMs: 100,
    fetchImpl: async () => new Response(new ReadableStream({
      start(controller) {
        controller.enqueue(new TextEncoder().encode("{}"));
      },
      cancel() {
        cancelled = true;
      },
    }), {
      headers: {
        "content-type": "application/json",
        "content-length": "65537",
      },
    }),
  });
  expect(await readiness.check({ allocationId: "alloc", provider })).toMatchObject({
    ready: false,
    reason: "invalid_response",
  });
  expect(cancelled).toBeTrue();
});

test("status-only polling cannot refresh an expired successful semantic probe", async () => {
  const { registry, control, provider } = fixture("openai.chat-completions.v1", "llm.coding");
  let clock = 1_000;
  let fetches = 0;
  const readiness = new SemanticReadiness({
    control,
    getRegistry: () => registry,
    executionGate: new ExecutionGate(),
    timeoutMs: 1_000,
    now: () => clock,
    fetchImpl: async (_url, init) => {
      fetches += 1;
      return validLlmProbeResponse(init);
    },
  });
  const input = { allocationId: "alloc", provider };
  expect((await readiness.check(input)).ready).toBeTrue();
  expect(fetches).toBe(2);
  clock += 10_000;
  // Connection GET uses peek; repeating GET must not be mistaken for a probe.
  for (let poll = 0; poll < 180; poll += 1) {
    expect(readiness.peek(input)).toBeUndefined();
    clock += 1_000;
  }
  expect(fetches).toBe(2);
  // Claim and health use check, which can recover without a true peek first.
  expect((await readiness.check(input)).ready).toBeTrue();
  expect(fetches).toBe(4);
  expect(readiness.peek(input)?.ready).toBeTrue();
});

test("game decision readiness validates the known action independently of model family", async () => {
  for (const choice of ["right", "left"]) {
    const { registry, control, provider } = fixture("larm.system-one.v1", "decision.game");
    provider.publicModel = "test-game-model";
    let observed: unknown;
    const readiness = new SemanticReadiness({ control, getRegistry: () => registry,
      executionGate: new ExecutionGate(), timeoutMs: 100,
      fetchImpl: async (_input, init) => {
        observed = JSON.parse(String(init?.body));
        return Response.json({ model: provider.publicModel,
          answers: { action: { type: "choice", choice, confidence: .9 } },
          usage: { input_tokens: 16, output_tokens: 0 } });
      } });
    expect((await readiness.check({ allocationId: "alloc", provider })).ready).toBe(choice === "right");
    expect(observed).toMatchObject({ state: { player_x: 1, target_x: 3 },
      questions: { action: { criteria: { left: "Move left", right: "Move right", wait: "Do not move" } } } });
  }
});

test("intent readiness uses user text and five intent labels instead of attitude", async () => {
  const { registry, control, provider } = fixture("larm.system-one.v1", "decision.system-one");
  provider.publicModel = "in";
  let observed: any;
  const readiness = new SemanticReadiness({ control, getRegistry: () => registry,
    executionGate: new ExecutionGate(), timeoutMs: 100,
    fetchImpl: async (_input, init) => {
      observed = JSON.parse(String(init?.body));
      return Response.json({ model: provider.publicModel, answers: { intent: {
        type: "choice", choice: "request", confidence: 0.8,
      } }, usage: { input_tokens: 20, output_tokens: 0 } });
    },
  });
  expect(await readiness.check({ allocationId: "alloc", provider })).toMatchObject({ ready: true, probe: { validated: true } });
  expect(observed.state).toEqual({ text: "明日の天気を調べてください。", previous_agent: null });
  expect(Object.keys(observed.questions.intent.criteria).sort()).toEqual(["chat", "followup", "incomplete", "noise", "request"]);
});
