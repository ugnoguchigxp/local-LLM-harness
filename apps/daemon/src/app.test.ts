import { Observability } from "./observability";
import { ComputeManager } from "./compute/manager";
import { COMPUTE_LIMITS, computeEnvironmentSchema } from "@larm/core";
import { LarmClient } from "../../../packages/client/src/index";
import { InMemorySpanExporter } from "@opentelemetry/sdk-trace-base";
import { expect, test } from "bun:test";
import {
  API_OPERATIONS,
  RURI_CONTEXT_MODEL,
  RURI_CONTEXT_NETWORK,
  RURI_CONTEXT_SCENARIO,
  agentConnectionClaimSchema,
  agentProviderEndpoint,
  agentConnectionHealthSchema,
  clusterStateSchema,
  inspectionProviderInstanceListSchema,
  inspectionRuntimeListSchema,
  publicClusterStateSchema,
  publicAgentConnectionSchema,
  publicAgentProfileListV3Schema,
  meshGenerationRequestSchema,
  loadAgentConnectionCatalogForRegistry,
  loadRegistry,
  parseAgentConnectionCatalog,
  personalStateSubjectDigest,
  runtimeListSchema,
  type Registry,
  type RouteShadowComparison,
} from "@larm/core";
import { ArtifactStoreError, type RuntimeBackend, type RuntimeHealth } from "@larm/backends";
import { createApp, publicRuntime, type AppDeps, type FetchLike } from "./app";
import type { ArtifactManager, ArtifactOperation } from "./artifact-manager";
import { ControlPlane, type ControlEvent, type ControlPlaneOptions } from "./controller";
import { MetricsRegistry, RequestTracker } from "./metrics";
import { Observer } from "./observer";
import { ModelBroker } from "./model-broker";
import type { RuntimeReleaseManager } from "./runtime-release-manager";
import type {
  InferenceAuditFinish,
  InferenceAuditStart,
} from "./inference-audit";
import type { PersonalStateController } from "./personal-state-controller";
import { GatewayLifecycle } from "./gateway-lifecycle";
import { verifyGatewayStartup } from "./gateway-startup";
import type { ImageArtifactManager } from "./image-artifact-manager";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";

// These catalog/lifecycle fixtures use stub engines without native KV state.
// Retention authentication and forwarding have their own integration fixture.
function loadStubRegistry(configDir: string): Registry {
  const registry = loadRegistry(configDir);
  for (const runtime of registry.runtimes) { delete runtime.promptRetention; delete runtime.contextPools; delete runtime.textInput; }
  return registry;
}

const registry: Registry = {
  nodes: [
    {
      id: "ai395-01",
      displayName: "test",
      endpoint: "http://127.0.0.1",
      resources: { memoryTotalGB: 128, reservedMemoryGB: 16 },
    },
  ],
  runtimes: [
    {
      id: "qwen-general",
      capability: ["llm.general", "llm.reasoning"],
      protocol: "openai.chat-completions.v1",
      backend: "systemd",
      node: "ai395-01",
      policy: { class: "resident" },
      resources: { estimatedMemoryGB: 24, maxConcurrentRequests: 1, maxQueuedRequests: 1, queueTimeoutMs: 100 },
      deployment: {
        service: "llama-server.service",
        healthPort: 8080,
        endpoint: "http://127.0.0.1:8080",
        backendEndpoint: "http://127.0.0.1:8080",
      },
    },
    {
      id: "qwen-worker",
      capability: ["llm.general", "llm.reasoning"],
      protocol: "openai.chat-completions.v1",
      backend: "systemd",
      node: "ai395-01",
      policy: { class: "preferred" },
      resources: {
        estimatedMemoryGB: 24,
        maxConcurrentAllocations: 1,
        maxConcurrentRequests: 1,
        maxQueuedRequests: 1,
        queueTimeoutMs: 100,
      },
      deployment: {
        service: "qwen-tts.service",
        healthPort: 8082,
        endpoint: "http://127.0.0.1:8082",
        backendEndpoint: "http://127.0.0.1:8082",
      },
    },
  ],
  profiles: [
    { id: "default", require: ["llm.general"] },
    { id: "meeting", require: ["llm.general", "speech.stt"] },
  ],
  routes: [
    {
      id: "llm-default",
      capabilities: ["llm.general", "llm.reasoning"],
      explicitOnly: false,
      candidates: [
        { runtime: "qwen-general", purpose: "primary" },
        { runtime: "qwen-worker", purpose: "fallback" },
      ],
    },
    {
      id: "llm-speed",
      capabilities: ["llm.general"],
      explicitOnly: true,
      candidates: [
        { runtime: "qwen-worker", purpose: "primary" },
        { runtime: "qwen-general", purpose: "fallback" },
      ],
    },
  ],
};

const agentConnectionCatalog = parseAgentConnectionCatalog({
  version: 1,
  defaultAgentProfile: "coding",
  audiences: {
    loopback: { network: "loopback", baseUrl: "http://127.0.0.1:9810/v1" },
  },
  agentProfiles: {
    coding: {
      description: "Test coding provider",
      providers: [{
        name: "llm",
        capability: "llm.general",
        route: "llm-default",
        publicModel: "test-model",
        readiness: "llm-inference",
        contextWindow: {
          maxTokens: 65_536,
          outputReserveTokens: 4_096,
          safetyMarginTokens: 1_976,
        },
      }],
    },
  },
  profileSelectors: { "ornith1.5Strix-vision": { agentProfile: "coding" } },
}, registry);

const dynamicAgentConnectionCatalog = parseAgentConnectionCatalog({
  version: 1,
  defaultAgentProfile: "coding",
  audiences: {
    remote: { network: "host-private", baseUrl: "request-origin" },
  },
  agentProfiles: {
    coding: {
      description: "Test coding provider",
      providers: [{
        name: "llm",
        capability: "llm.general",
        route: "llm-default",
        publicModel: "test-model",
        readiness: "llm-inference",
        contextWindow: {
          maxTokens: 65_536,
          outputReserveTokens: 4_096,
          safetyMarginTokens: 1_976,
        },
      }],
    },
  },
  profileSelectors: { "ornith1.5Strix-vision": { agentProfile: "coding" } },
}, registry);

const explicitAgentConnectionCatalog = parseAgentConnectionCatalog({
  version: 1,
  defaultAgentProfile: "coding",
  audiences: {
    loopback: { network: "loopback", baseUrl: "http://127.0.0.1:9810/v1" },
  },
  agentProfiles: {
    coding: {
      description: "Default coding provider",
      providers: [{
        name: "llm",
        capability: "llm.general",
        route: "llm-default",
        publicModel: "test-model",
        readiness: "llm-inference",
      }],
    },
    speed: {
      description: "Explicit speed provider",
      providers: [{
        name: "llm",
        capability: "llm.general",
        route: "llm-speed",
        publicModel: "speed-model",
        readiness: "llm-inference",
      }],
    },
  },
  profileSelectors: {
    "ornith1.5Strix-vision": { agentProfile: "coding" },
    contextStill: { agentProfile: "speed" },
    "SAAA-gemma4-26b": { agentProfile: "coding" },
  },
}, registry);

const idleSaaaAgentConnectionCatalog = parseAgentConnectionCatalog({
  version: 1,
  defaultAgentProfile: "coding",
  audiences: {
    loopback: { network: "loopback", baseUrl: "http://127.0.0.1:9810/v1" },
  },
  agentProfiles: {
    coding: {
      description: "Default coding provider",
      providers: [{
        name: "llm",
        capability: "llm.general",
        route: "llm-default",
        publicModel: "test-model",
        readiness: "llm-inference",
      }],
    },
    saaa: {
      description: "Idle-released SAAA provider",
      schedulingPriority: 4_000,
      idleRelease: {
        enabled: true,
        idleSeconds: 1,
        activityProtocols: ["openai.chat-completions.v1"],
      },
      providers: [{
        name: "llm",
        capability: "llm.general",
        route: "llm-speed",
        publicModel: "saaa-test-model",
        readiness: "llm-inference",
      }],
    },
  },
  profileSelectors: {
    "ornith1.5Strix-vision": { agentProfile: "coding" },
    contextStill: { agentProfile: "coding" },
    "SAAA-gemma4-26b": { agentProfile: "saaa" },
  },
}, registry);

const agentApiToken = "agent-api-token";
const agentSigningKey = new Uint8Array(32).fill(7);

function agentHeaders(extra: Record<string, string> = {}): Record<string, string> {
  return {
    authorization: `Bearer ${agentApiToken}`,
    ...extra,
  };
}

function validLlmSemanticProbeResponse(init?: RequestInit): Response {
  const raw = init?.body instanceof Uint8Array
    ? new TextDecoder().decode(init.body)
    : String(init?.body);
  const body = JSON.parse(raw) as { model: string; stream?: boolean };
  if (body.stream === true) {
    return new Response([
      `data: ${JSON.stringify({
        id: "chatcmpl-probe",
        object: "chat.completion.chunk",
        created: 1,
        model: body.model,
        choices: [{ index: 0, delta: { content: "0" }, finish_reason: null }],
      })}\n\n`,
      `data: ${JSON.stringify({
        id: "chatcmpl-probe",
        object: "chat.completion.chunk",
        created: 1,
        model: body.model,
        choices: [{ index: 0, delta: {}, finish_reason: "stop" }],
      })}\n\n`,
      "data: [DONE]\n\n",
    ].join(""), { headers: { "content-type": "text/event-stream; charset=utf-8" } });
  }
  return Response.json({
    id: "chatcmpl-probe",
    object: "chat.completion",
    created: 1,
    model: body.model,
    choices: [{ index: 0, message: { role: "assistant", content: "0" }, finish_reason: "stop" }],
    usage: { prompt_tokens: 1, completion_tokens: 1, total_tokens: 2 },
  });
}

function validSemanticWavResponse(): Response {
  const bytes = new Uint8Array(46);
  const view = new DataView(bytes.buffer);
  const write = (offset: number, value: string) => {
    for (let index = 0; index < value.length; index += 1) bytes[offset + index] = value.charCodeAt(index);
  };
  write(0, "RIFF");
  view.setUint32(4, 38, true);
  write(8, "WAVE");
  write(12, "fmt ");
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, 16_000, true);
  view.setUint32(28, 32_000, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  write(36, "data");
  view.setUint32(40, 2, true);
  return new Response(bytes, { headers: { "content-type": "audio/wav" } });
}

async function validAgentProviderSemanticResponse(input: string | URL | Request, init?: RequestInit): Promise<Response> {
  const url = new URL(input instanceof Request ? input.url : input.toString());
  const path = url.pathname;
  if (path.endsWith("/tokenize")) return Response.json({ contractVersion: "llama-chat-token-count.v1", promptTokens: 20, textTokens: 20, imageTokens: 0, imageCount: 0, engineBuild: "fixture" });
  if (path.endsWith("/v1/chat/completions")) return validLlmSemanticProbeResponse(init);
  if (path.endsWith("/v1/audio/transcriptions")) return Response.json({ text: "" });
  if (path.endsWith("/v1/audio/speech")) return validSemanticWavResponse();
  if (path.endsWith("/health")) {
    return Response.json({
      ready: true,
      modelLoaded: true,
      service: "embeddingd",
      activeRequests: 0,
      queueDepth: 0,
    });
  }
  if (path.endsWith("/v1/systemone")) {
    const request = JSON.parse(String(init?.body)) as { model: string; questions: Record<string, { criteria: Record<string, string> }> };
    if (request.model === RURI_CONTEXT_MODEL) {
      return Response.json({ model: request.model, truncated: false,
        routing: { head_revision: "fixture", calibration_revision: "unfitted-temperature-1-v1",
          network: RURI_CONTEXT_NETWORK, scenario: RURI_CONTEXT_SCENARIO, precision: "fp32" },
        answers: Object.fromEntries(Object.entries(request.questions).map(([name, question]) => {
          const labels = Object.keys(question.criteria);
          return [name, { type: "choice", choice: labels[0], confidence: 1 / labels.length,
            probabilities: Object.fromEntries(labels.map(label => [label, 1 / labels.length])),
            scores: Object.fromEntries(labels.map(label => [label, .2])) }];
        })), usage: { input_tokens: 12, output_tokens: 0 } });
    }
    return Response.json({
      model: request.model,
      answers: { emotion: {
        type: "choice", choice: "none",
        probabilities: { none: 0.9, warmth: 0.1 }, confidence: 0.8,
      } },
      usage: { input_tokens: 12, output_tokens: 0 },
    });
  }
  if (path.endsWith("/embed")) {
    const body = JSON.parse(
      init?.body instanceof Uint8Array ? new TextDecoder().decode(init.body) : String(init?.body),
    ) as { type: "query" | "passage" };
    return Response.json({
      embeddings: [[1, ...Array.from({ length: url.port === "44513" ? 511 : 383 }, () => 0)]],
      dimension: url.port === "44513" ? 512 : 384,
      count: 1,
      type: body.type,
      normalize: true,
      queueWaitMs: 0,
      encodeMs: 1,
    });
  }
  return Response.json({ error: { message: `unexpected semantic endpoint ${path}` } }, { status: 500 });
}

function probe(
  id: string,
  live: boolean,
): RuntimeHealth {
  return {
    runtimeId: id,
    service: live ? "Running" : "Stopped",
    listening: live,
    healthOk: live,
    busy: false,
    httpStatus: live ? 200 : undefined,
  };
}

function stubBackend(probes: Map<string, RuntimeHealth>, log: { ensure: string[]; stop: string[] }): RuntimeBackend {
  return {
    list: async () => [...probes.values()],
    health: async (id) => probes.get(id) ?? probe(id, false),
    ensure: async (runtime) => {
      log.ensure.push(runtime.id);
      probes.set(runtime.id, probe(runtime.id, true));
      return probes.get(runtime.id)!;
    },
    stop: async (id) => {
      log.stop.push(id);
      probes.set(id, probe(id, false));
    },
  };
}

test("CPU compute authenticates, advertises v3 discovery and supports Eumenes client lifecycle", async () => {
  const root = await mkdtemp(join(tmpdir(), "larm-compute-api-"));
  const manager = new ComputeManager({ root, executor: {
    environment: async () => computeEnvironmentSchema.parse({ protocol: "larm.compute.v1", python: "test", packages: [], accelerators: [],
      limits: COMPUTE_LIMITS, environmentRevision: "test", sandbox: { kind: "bubblewrap", network: false, gpu: false,
        subprocesses: false, userThreads: false, memoryAccounting: "address_space" } }),
    execute: async () => ({ value: 2, stdout: "", stderr: "", stdoutTruncated: false, stderrTruncated: false,
      artifacts: [{ name: "table.json", mime: "application/json", data: Buffer.from("[1,2]") }] }),
  } });
  await manager.initialize();
  try {
    const { app, log } = await makeApp(true, false, {}, { apiToken: agentApiToken,
      connectionSigningKey: agentSigningKey, agentConnectionCatalog, computeManager: manager, computePublicOrigin: "https://control.example.invalid" });
    expect((await app.request("/v1/compute/environment")).status).toBe(401);
    expect((await app.request("/v1/compute/environment", { headers: { authorization: "Bearer larm_conn_v1.invalid" } })).status).toBe(401);
    for (const query of ["", "?profile=ornith1.5Strix-vision"]) {
      const discovery = publicAgentProfileListV3Schema.parse(await (await app.request(`/v3/agent-profiles${query}`, { headers: agentHeaders() })).json());
      expect(discovery.profiles[0]!.services.some(service => service.protocol === "larm.compute.v1" && service.url === "https://control.example.invalid/v1/compute")).toBe(true);
    }
    const client = new LarmClient({ baseUrl: "http://larm.test", apiToken: agentApiToken, fetch: async (input, init) => app.request(String(input), init) });
    expect((await client.compute.environment()).protocol).toBe("larm.compute.v1");
    const receipt = await client.compute.submit({ code: "result=1+1" }, "stable-tool-execution");
    expect(await client.compute.submit({ code: "result=1+1" }, "stable-tool-execution")).toEqual(receipt);
    await expect(client.compute.submit({ code: "result=3" }, "stable-tool-execution")).rejects.toMatchObject({ code: "request_conflict", status: 409 });
    let job = await client.compute.get(receipt.jobId);
    for (let i = 0; i < 100 && job.status !== "completed"; i++) { await Bun.sleep(2); job = await client.compute.get(receipt.jobId); }
    expect(job.result?.value).toBe(2);
    const artifact = await client.compute.artifact(job.jobId, job.result!.artifacts[0]!.id);
    expect(artifact.headers.get("x-content-type-options")).toBe("nosniff");
    expect(artifact.headers.get("content-disposition")).toStartWith("attachment;");
    expect(await artifact.json()).toEqual([1, 2]);
    expect((await client.compute.cancel(job.jobId)).status).toBe("completed");
    expect(await client.compute.delete(job.jobId)).toBeUndefined();
    await expect(client.compute.get(job.jobId)).rejects.toMatchObject({ code: "job_expired", status: 410 });
    const invalid = await app.request("/v1/compute/jobs", { method: "POST", headers: { ...agentHeaders(), "content-type": "application/json" }, body: "{}" });
    expect(invalid.status).toBe(400); expect((await invalid.json() as { error: { code: string } }).error.code).toBe("invalid_request");
    expect(log.ensure).toEqual([]); expect(log.stop).toEqual([]);
  } finally { await manager.close(); await rm(root, { recursive: true, force: true }); }
});

test("disabled CPU compute requires explicit Control auth even in development", async () => {
  const { app } = await makeApp(true);
  expect((await app.request("/v1/compute/environment")).status).toBe(503);
});

async function makeApp(
  generalHot: boolean,
  workerHot = false,
  controlOptions: ControlPlaneOptions = {},
  appOptions: Omit<Partial<AppDeps>, "registry" | "getState" | "control"> = {},
  testRegistry = registry,
) {
  const probes = new Map<string, RuntimeHealth>([
    ["qwen-general", probe("qwen-general", generalHot)],
    ["qwen-worker", probe("qwen-worker", workerHot)],
  ]);
  const log = { ensure: [] as string[], stop: [] as string[] };
  const backend = stubBackend(probes, log);
  const observer = new Observer(testRegistry, backend, { now: controlOptions.now });
  await observer.tick();
  const control = new ControlPlane(testRegistry, backend, observer, {
    idleTtlMs: 0,
    random: () => "fixed",
    onRouteShadowComparison: () => undefined,
    ...controlOptions,
  });
  const app = createApp({
    registry: testRegistry,
    getState: () => observer.getState(),
    control,
    ...appOptions,
  });
  return { app, control, log, observer, probes };
}

test("GET /health", async () => {
  const { app } = await makeApp(true);
  const res = await app.request("/health");
  expect(res.status).toBe(200);
  expect(await res.json()).toEqual({
    status: "ok",
    ready: true,
    version: "test",
    releaseCommit: "development",
    configRevision: "test",
    bootEpoch: "epoch-local",
  });
  expect(res.headers.get("x-larm-boot-epoch")).toBe("epoch-local");
});

test("provider instance reconciliation warms residents and adopts observed workers", async () => {
  const { control, log } = await makeApp(true, true, { idleTtlMs: 60_000 });
  expect(control.isRuntimeTransitioning("qwen-worker")).toBeFalse();
  expect(control.getActiveAllocationCount()).toBe(0);
  await control.reconcileProviderInstances();
  expect(log.ensure).toContain("qwen-general");
  expect(control.getProviderInstances().some((instance) => instance.instance.runtimeId === "qwen-worker")).toBeTrue();
});

test("claim request validation emits a reasoned rejection event", async () => {
  const events: ControlEvent[] = [];
  const { app } = await makeApp(true, false, {}, {
    apiToken: agentApiToken,
    connectionSigningKey: agentSigningKey,
    agentConnectionCatalog,
    onEvent: (event) => events.push(event),
  });
  const headers = {
    authorization: `Bearer ${agentApiToken}`,
    "content-type": "application/json",
  };

  const forbiddenIdempotency = await app.request("/v1/agent-connections/not-real/claim", {
    method: "POST",
    headers: { ...headers, "idempotency-key": "claim-must-not-be-idempotent" },
    body: JSON.stringify({ format: "openai-provider-v1" }),
  });
  expect(forbiddenIdempotency.status).toBe(400);
  expect(await forbiddenIdempotency.json()).toEqual({
    error: { code: "invalid_request", message: "claim does not accept Idempotency-Key" },
  });

  const invalidBody = await app.request("/v1/agent-connections/not-real/claim", {
    method: "POST",
    headers,
    body: JSON.stringify({}),
  });
  expect(invalidBody.status).toBe(400);
  expect(await invalidBody.json()).toEqual({
    error: { code: "invalid_request", message: "invalid claim request" },
  });
  expect(events.filter((event) => event.name === "agent_connection_claim_rejected")).toEqual([
    {
      name: "agent_connection_claim_rejected",
      labels: { status: "400", providers: "0", reason: "idempotency_key_forbidden" },
    },
    {
      name: "agent_connection_claim_rejected",
      labels: { status: "400", providers: "0", reason: "invalid_body" },
    },
  ]);
});

test("v3 public profile selectors return exact provider and service endpoints with models", async () => {
  const configDir = join(import.meta.dir, "../../../config/local-node");
  const productionRegistry = loadStubRegistry(configDir);
  const productionCatalog = loadAgentConnectionCatalogForRegistry(configDir, productionRegistry);
  const probes = new Map<string, RuntimeHealth>();
  const log = { ensure: [] as string[], stop: [] as string[] };
  const backend = stubBackend(probes, log);
  const observer = new Observer(productionRegistry, backend);
  await observer.tick();
  const control = new ControlPlane(productionRegistry, backend, observer, {
    idleTtlMs: 0,
    random: () => "selector-e2e",
    onRouteShadowComparison: () => undefined,
  });
  const app = createApp({
    registry: productionRegistry,
    getState: () => observer.getState(),
    control,
    apiToken: agentApiToken,
    allowAnonymousAgentConnections: true,
    connectionSigningKey: agentSigningKey,
    agentConnectionCatalog: productionCatalog,
  });
  const server = Bun.serve({ hostname: "127.0.0.1", port: 0, fetch: app.fetch });
  const baseUrl = `http://127.0.0.1:${server.port}`;

  const expected = {
    "ruri-user-intent": {
      id: "ruri-user-intent",
      providers: [{ name: "system-one", endpoint: "/v1/systemone", model: "in" }],
      services: [],
    },
    contextStill: {
      id: "contextstill-background",
      providers: [
        { name: "asr", endpoint: "/v1/audio/transcriptions", model: "granite-speech-4.1-2b" },
        { name: "embedding", endpoint: "/v1/embed", model: "ruri-v3-130m" },
        { name: "llm", endpoint: "/v1/chat/completions", model: "ornith1.5-strix-contextstill" },
        { name: "system-one", endpoint: "/v1/systemone", model: "laya-multilingual" },
        { name: "tts", endpoint: "/v1/audio/speech", model: "voicevox-core" },
        { name: "tts-english", endpoint: "/v1/audio/speech", model: "kitten-tts-nano-0.8-fp32" },
      ],
      services: [],
    },
    "SAAA-w-Image": {
      id: "saaa-conversation-gemma4-26b-voice",
      providers: [
        { name: "asr", endpoint: "/v1/audio/transcriptions", model: "granite-speech-4.1-2b" },
        { name: "embedding", endpoint: "/v1/embed", model: "ruri-v3-130m" },
        { name: "llm", endpoint: "/v1/chat/completions", model: "gemma4-26b-a4b" },
        { name: "system-one", endpoint: "/v1/systemone", model: "ruri-v3-30m-speaking-attitude" },
        { name: "tts", endpoint: "/v1/audio/speech", model: "voicevox-core" },
        { name: "tts-english", endpoint: "/v1/audio/speech", model: "kitten-tts-nano-0.8-fp32" },
      ],
      services: [{ name: "mesh", endpoint: "/v1/3d/generations", model: "trellis2-4b" }, { name: "image", endpoint: "/v1/images/generations", model: "minimax-h3-image" }],
    },
    "SAAA-w-music": {
      id: "saaa-conversation-gemma4-26b-voice",
      providers: [
        { name: "asr", endpoint: "/v1/audio/transcriptions", model: "granite-speech-4.1-2b" },
        { name: "embedding", endpoint: "/v1/embed", model: "ruri-v3-130m" },
        { name: "llm", endpoint: "/v1/chat/completions", model: "gemma4-26b-a4b" },
        { name: "system-one", endpoint: "/v1/systemone", model: "ruri-v3-30m-speaking-attitude" },
        { name: "tts", endpoint: "/v1/audio/speech", model: "voicevox-core" },
        { name: "tts-english", endpoint: "/v1/audio/speech", model: "kitten-tts-nano-0.8-fp32" },
      ],
      services: [{ name: "mesh", endpoint: "/v1/3d/generations", model: "trellis2-4b" }, { name: "music", endpoint: "/v1/music/generations", model: "auto" }],
    },
    "ornith1.5Strix-vision": {
      id: "ornith1.5Strix-vision",
      providers: [
        { name: "asr", endpoint: "/v1/audio/transcriptions", model: "granite-speech-4.1-2b" },
        { name: "embedding", endpoint: "/v1/embed", model: "ruri-v3-130m" },
        { name: "llm", endpoint: "/v1/chat/completions", model: "ornith-1.5-strix-lean" },
        { name: "system-one", endpoint: "/v1/systemone", model: "ruri-v3-30m-speaking-attitude" },
        { name: "tts", endpoint: "/v1/audio/speech", model: "voicevox-core" },
        { name: "tts-english", endpoint: "/v1/audio/speech", model: "kitten-tts-nano-0.8-fp32" },
      ],
      services: [],
    },
    "ornith1.5Strix-game": {
      id: "ornith1.5Strix-game",
      providers: [
        { name: "asr", endpoint: "/v1/audio/transcriptions", model: "granite-speech-4.1-2b" },
        { name: "embedding", endpoint: "/v1/embed", model: "ruri-v3-130m" },
        { name: "game-decision", endpoint: "/v1/systemone", model: "d1-3b-game" },
        { name: "llm", endpoint: "/v1/chat/completions", model: "ornith-1.5-strix-lean" },
        { name: "system-one", endpoint: "/v1/systemone", model: "ruri-v3-30m-speaking-attitude" },
        { name: "tts", endpoint: "/v1/audio/speech", model: "voicevox-core" },
        { name: "tts-english", endpoint: "/v1/audio/speech", model: "kitten-tts-nano-0.8-fp32" },
      ],
      services: [],
    },
  } as const;

  try {
    // Control services must be discoverable from the saved origin without any
    // Connection, including while selecting an unrelated conversation Profile.
    for (const path of ["/v3/agent-profiles", "/v3/agent-profiles?profile=ornith1.5Strix-vision"]) {
      const catalog = publicAgentProfileListV3Schema.parse(await (await fetch(baseUrl + path)).json());
      expect(catalog.services).toHaveLength(4);
      expect(catalog.services.find(s => s.capability === "media.video.generate")).toMatchObject({ model: "hyperflow-h3-flash", endpoint: "/v1/videos/generations" });
      expect(catalog.services.filter((s) => s.capability === "media.mesh.generate")).toHaveLength(1);
      const mesh = catalog.services.find((s) => s.capability === "media.mesh.generate" && s.protocol === "larm.mesh-generation.v1")!;
      const image = catalog.services.find((s) => s.capability === "media.image.generate" && s.protocol === "larm.image-generation.v1")!;
      if (!("model" in mesh) || !("model" in image)) throw new Error("media services require model identifiers");
      expect(mesh.url).toBe(`${baseUrl}/v1/3d/generations`);
      expect(mesh.description).toContain("512"); expect(mesh.description).toContain("12 steps");
      expect(mesh.description).toContain("imageModel"); expect(mesh.description).toContain("20 MiB");
      expect(catalog.services.every((s) => s.description && new URL(s.url).origin === baseUrl)).toBe(true);
      expect(meshGenerationRequestSchema.safeParse({ model: mesh.model, source: { type: "prompt", prompt: "ロボット", imageModel: image.model }, resolution: 512 }).success).toBe(true);
    }
    expect(log.ensure).toEqual([]);
    for (const [requestedProfile, selected] of Object.entries(expected)) {
      const requestUrl = new URL("/v3/agent-profiles", baseUrl);
      requestUrl.searchParams.set("profile", requestedProfile);
      const response = await fetch(requestUrl);
      expect(response.status).toBe(200);
      const body = await response.json() as {
        requestedProfile: string;
        profiles: Array<{
          id: string;
          providers: Array<{ name: string; endpoint: string; model: string }>;
          services: Array<{ name: string; endpoint: string; model: string }>;
        }>;
      };
      expect(body.requestedProfile).toBe(requestedProfile);
      expect(body.profiles).toHaveLength(1);
      expect(body.profiles[0]!.id).toBe(selected.id);
      expect(body.profiles[0]!.providers.map(({ name, endpoint, model }) => ({ name, endpoint, model })))
        .toEqual([...selected.providers]);
      expect(body.profiles[0]!.services.map(({ name, endpoint, model }) => ({ name, endpoint, model })))
        .toEqual([...selected.services]);
      const advertised = publicAgentProfileListV3Schema.parse(body);
      for (const service of advertised.profiles[0]!.services) expect(service.url).toBe(new URL(service.endpoint, baseUrl).toString());
    }
    for (const retired of ["deep-reasoning-35b", "saaa-qwen38", "saaa-conversation-gemma4",
      "saaa-conversation-ornith15-image", "saaa-conversation-ornith15-music",
      "contextstill-decision-default-canary", "backchannelLfm25Jp", "backchannelGemma3"]) {
      expect((await fetch(`${baseUrl}/v3/agent-profiles?profile=${retired}`)).status).toBe(404);
    }
    expect((await fetch(`${baseUrl}/v3/agent-profiles?profile=unknown`)).status).toBe(404);
    expect((await fetch(`${baseUrl}/v3/agent-profiles?profile=SAAA&profile=contextStill`)).status).toBe(400);
    expect((await fetch(`${baseUrl}/v3/agent-profiles?profile=SAAA&extra=true`)).status).toBe(400);
  } finally {
    server.stop(true);
  }
});

test("E2E: explicit Ornith profile provide returns every live provider over a real HTTP listener", async () => {
  const catalogRevision = "e".repeat(64);
  const configDir = join(import.meta.dir, "../../../config/local-node");
  const productionRegistry = loadStubRegistry(configDir);
  const productionCatalog = loadAgentConnectionCatalogForRegistry(configDir, productionRegistry);
  const liveRuntimeIds = new Set([
    "ornith15-strix-conversation",
    "granite-asr",
    "kittentts-nano",
    "ruri-system-one",
    "voicevox-tts",
    "ruri-v3-130m",
  ]);
  const probes = new Map(productionRegistry.runtimes.map((runtime) => [
    runtime.id,
    probe(runtime.id, liveRuntimeIds.has(runtime.id)),
  ]));
  const log = { ensure: [] as string[], stop: [] as string[] };
  const backend = stubBackend(probes, log);
  const observer = new Observer(productionRegistry, backend);
  await observer.tick();
  const control = new ControlPlane(productionRegistry, backend, observer, {
    idleTtlMs: 0,
    random: () => "profile-provide-e2e",
    onRouteShadowComparison: () => undefined,
    getCatalogRevision: () => catalogRevision,
  });
  let appFetch: (request: Request) => Response | Promise<Response> = () => new Response(null, { status: 503 });
  const server = Bun.serve({
    hostname: "127.0.0.1",
    port: 0,
    fetch: (request) => appFetch(request),
  });
  const baseUrl = `http://127.0.0.1:${server.port}`;
  const catalog = structuredClone(productionCatalog);
  catalog.audiences.find((audience) => audience.id === "same-host")!.baseUrl = `${baseUrl}/v1`;
  const app = createApp({
    registry: productionRegistry,
    getState: () => observer.getState(),
    control,
    apiToken: agentApiToken,
    connectionSigningKey: agentSigningKey,
    agentConnectionCatalog: catalog,
    getConfigRevision: () => catalogRevision,
    gatewayFetch: validAgentProviderSemanticResponse,
  });
  appFetch = app.fetch;

  try {
    const discoveryResponse = await fetch(`${baseUrl}/v3/agent-profiles?profile=ornith1.5Strix-vision`, {
      headers: agentHeaders(),
    });
    expect(discoveryResponse.status).toBe(200);
    const discovery = await discoveryResponse.json() as { catalogRevision: string };

    const createResponse = await fetch(`${baseUrl}/v1/agent-connections`, {
      method: "POST",
      headers: agentHeaders({
        "content-type": "application/json",
        "idempotency-key": "saaa-profile-provide-e2e",
        prefer: "wait=3",
      }),
      body: JSON.stringify({
        profile: "ornith1.5Strix-vision",
        expectedCatalogRevision: discovery.catalogRevision,
        audience: "same-host",
        client: "saaa-e2e",
        ttlSeconds: 300,
        allowFallback: false,
        deploymentPolicy: "existing-only",
      }),
    });
    expect(createResponse.status).toBe(201);
    expect(createResponse.headers.get("preference-applied")).toBe("wait=3");
    const connection = publicAgentConnectionSchema.parse(await createResponse.json());
    expect(createResponse.headers.get("location")).toBe(`/v1/agent-connections/${connection.id}`);
    expect(connection).toMatchObject({
      profile: "ornith1.5Strix-vision",
      agentProfile: "ornith1.5Strix-vision",
      catalogRevision: discovery.catalogRevision,
      status: "ready",
      services: [],
    });
    expect(connection.providers.find((provider) => provider.name === "llm")?.startupPolicy)
      .toEqual({ minWarmInstances: 1, idleTtlSeconds: 60 });
    expect(connection.providers.map((provider) => ({
      name: provider.name,
      endpoint: provider.endpoint,
      model: provider.model,
      readiness: provider.readiness,
      claimable: provider.claimable,
    }))).toEqual(catalog.profiles.find(profile => profile.id === "ornith1.5Strix-vision")!.providers.map(provider => ({
      name: provider.name, endpoint: agentProviderEndpoint(provider.protocol), model: provider.publicModel,
      readiness: "ready", claimable: true,
    })));
    expect(log.ensure).toEqual([]);

    const getResponse = await fetch(`${baseUrl}/v1/agent-connections/${connection.id}`, {
      headers: agentHeaders(),
    });
    expect(getResponse.status).toBe(200);
    expect(publicAgentConnectionSchema.parse(await getResponse.json())).toEqual(connection);

    const healthResponse = await fetch(`${baseUrl}/v1/agent-connections/${connection.id}/health`, {
      headers: agentHeaders(),
    });
    expect(healthResponse.status).toBe(200);
    expect(await healthResponse.json()).toMatchObject({
      status: "ready",
      ready: true,
      acceptingRequests: true,
      providers: [
        { name: "asr", ready: true },
        { name: "embedding", ready: true },
        { name: "llm", ready: true },
        { name: "system-one", ready: true },
        { name: "tts", ready: true },
        { name: "tts-english", ready: true },
      ],
    });

    const claimResponse = await fetch(`${baseUrl}/v1/agent-connections/${connection.id}/claim`, {
      method: "POST",
      headers: agentHeaders({ "content-type": "application/json" }),
      body: JSON.stringify({ format: "openai-provider-v1" }),
    });
    expect(claimResponse.status).toBe(200);
    const claim = agentConnectionClaimSchema.parse(await claimResponse.json());
    expect(claim.providers.map((provider) => provider.name)).toEqual([
      "asr",
      "embedding",
      "llm",
      "system-one",
      "tts",
      "tts-english",
    ]);

    const providerHealth = await fetch(claim.providers[0]!.health.url, {
      headers: { authorization: `Bearer ${claim.providers[0]!.credential.token}` },
    });
    expect(providerHealth.status).toBe(200);

    const releaseResponse = await fetch(`${baseUrl}/v1/agent-connections/${connection.id}`, {
      method: "DELETE",
      headers: agentHeaders(),
    });
    expect(releaseResponse.status).toBe(204);

    const subsetResponse = await fetch(`${baseUrl}/v1/agent-connections`, {
      method: "POST",
      headers: agentHeaders({
        "content-type": "application/json",
        "idempotency-key": "saaa-profile-backchannel-subset-e2e",
        prefer: "wait=3",
      }),
      body: JSON.stringify({
        profile: "ornith1.5Strix-vision",
        expectedCatalogRevision: discovery.catalogRevision,
        audience: "same-host",
        client: "ornith-llm-subset-e2e",
        providers: ["llm"],
        ttlSeconds: 300,
        allowFallback: false,
        deploymentPolicy: "existing-only",
      }),
    });
    expect(subsetResponse.status).toBe(201);
    const subset = publicAgentConnectionSchema.parse(await subsetResponse.json());
    expect(subset.providers.map((provider) => provider.name)).toEqual(["llm"]);

    const subsetClaimResponse = await fetch(`${baseUrl}/v1/agent-connections/${subset.id}/claim`, {
      method: "POST",
      headers: agentHeaders({ "content-type": "application/json" }),
      body: JSON.stringify({ format: "openai-provider-v1" }),
    });
    expect(subsetClaimResponse.status).toBe(200);
    const subsetClaim = agentConnectionClaimSchema.parse(await subsetClaimResponse.json());
    expect(subsetClaim.providers.map((provider) => provider.name)).toEqual(["llm"]);
    expect((await fetch(`${baseUrl}/v1/agent-connections/${subset.id}`, {
      method: "DELETE",
      headers: agentHeaders(),
    })).status).toBe(204);

    for (const provider of ["missing", "sentence-language"]) {
      const unknownSubsetResponse = await fetch(`${baseUrl}/v1/agent-connections`, {
        method: "POST",
        headers: agentHeaders({
          "content-type": "application/json",
          "idempotency-key": `saaa-profile-unknown-subset-${provider}-e2e`,
        }),
        body: JSON.stringify({
          profile: "ornith1.5Strix-vision",
          audience: "same-host",
          providers: [provider],
        }),
      });
      expect(unknownSubsetResponse.status).toBe(400);
      expect(await unknownSubsetResponse.json()).toMatchObject({
        error: { code: "unknown_connection_provider" },
      });
    }

    expect((await fetch(claim.providers[0]!.health.url, {
      headers: { authorization: `Bearer ${claim.providers[0]!.credential.token}` },
    })).status).toBe(401);
  } finally {
    server.stop(true);
  }
});

test("E2E: Gemma releases to ContextStill and then preempts its Ornith runtime during replacement", async () => {
  const catalogRevision = "f".repeat(64);
  const configDir = join(import.meta.dir, "../../../config/local-node");
  const productionRegistry = loadStubRegistry(configDir);
  const productionCatalog = loadAgentConnectionCatalogForRegistry(configDir, productionRegistry);
  const initiallyLive = new Set(productionRegistry.runtimes.filter(runtime =>
    runtime.id !== "ornith15-strix-conversation"
    && (runtime.policy.class === "resident" || (runtime.policy.warm?.minInstances ?? 0) > 0)
  ).map(runtime => runtime.id));
  const probes = new Map(productionRegistry.runtimes.map((runtime) => [
    runtime.id,
    probe(runtime.id, initiallyLive.has(runtime.id)),
  ]));
  const log = { ensure: [] as string[], stop: [] as string[] };
  const backend = stubBackend(probes, log);
  const observer = new Observer(productionRegistry, backend);
  await observer.tick();
  const control = new ControlPlane(productionRegistry, backend, observer, {
    idleTtlMs: 0,
    pollIntervalMs: 1,
    providerSwitchHoldMs: 0,
    getCatalogRevision: () => catalogRevision,
  });
  let appFetch: (request: Request) => Response | Promise<Response> = () => new Response(null, { status: 503 });
  const server = Bun.serve({
    hostname: "127.0.0.1",
    port: 0,
    fetch: (request) => appFetch(request),
  });
  const baseUrl = `http://127.0.0.1:${server.port}`;
  const catalog = structuredClone(productionCatalog);
  catalog.audiences.find((audience) => audience.id === "same-host")!.baseUrl = `${baseUrl}/v1`;
  const app = createApp({
    registry: productionRegistry,
    getState: () => observer.getState(),
    control,
    apiToken: agentApiToken,
    connectionSigningKey: agentSigningKey,
    agentConnectionCatalog: catalog,
    getConfigRevision: () => catalogRevision,
    gatewayFetch: validAgentProviderSemanticResponse,
    connectionPollIntervalMs: 1,
  });
  appFetch = app.fetch;

  let createSequence = 0;
  const createConnection = async (profile: "SAAA-gemma4-26b" | "contextStill" | "embeddingCanary") => {
    createSequence += 1;
    const response = await fetch(`${baseUrl}/v1/agent-connections`, {
      method: "POST",
      headers: agentHeaders({
        "content-type": "application/json",
        "idempotency-key": `resource-replacement-${profile}-${createSequence}`,
        prefer: "wait=3",
      }),
      body: JSON.stringify({
        profile,
        expectedCatalogRevision: catalogRevision,
        audience: "same-host",
        client: `${profile.toLowerCase()}-e2e`,
        ttlSeconds: 300,
        allowFallback: false,
        deploymentPolicy: "existing-only",
      }),
    });
    expect([201, 202]).toContain(response.status);
    return publicAgentConnectionSchema.parse(await response.json());
  };
  const claimConnection = async (
    connection: { id: string },
    format: "openai-provider-v1" | "larm-embedding-provider-v1" = "openai-provider-v1",
  ) => {
    const response = await fetch(`${baseUrl}/v1/agent-connections/${connection.id}/claim`, {
      method: "POST",
      headers: agentHeaders({ "content-type": "application/json" }),
      body: JSON.stringify({ format }),
    });
    expect(response.status).toBe(200);
    return agentConnectionClaimSchema.parse(await response.json());
  };
  const infer = async (claim: ReturnType<typeof agentConnectionClaimSchema.parse>) => {
    const provider = claim.providers.find((candidate) => candidate.name === "llm")!;
    const response = await fetch(`${provider.baseUrl}/chat/completions`, {
      method: "POST",
      headers: {
        authorization: `Bearer ${provider.credential.token}`,
        "content-type": "application/json",
      },
      body: JSON.stringify({
        model: provider.model,
        messages: [{ role: "user", content: "resource replacement e2e" }],
        max_tokens: 4,
      }),
    });
    const body = await response.json();
    expect({ status: response.status, body }).toMatchObject({
      status: 200,
      body: {
        model: provider.model,
        choices: [{ message: { content: "0" } }],
      },
    });
  };
  const embed = async (claim: ReturnType<typeof agentConnectionClaimSchema.parse>) => {
    const provider = claim.providers.find((candidate) => candidate.name === "embedding")!;
    const response = await fetch(`${provider.baseUrl}/embed`, {
      method: "POST",
      headers: {
        authorization: `Bearer ${provider.credential.token}`,
        "content-type": "application/json",
      },
      body: JSON.stringify({
        texts: ["shared resident embedding"],
        type: "query",
        normalize: true,
        priority: "normal",
      }),
    });
    expect(response.status).toBe(200);
    expect(await response.json()).toMatchObject({ dimension: 512, count: 1, type: "query" });
  };
  const release = async (connection: { id: string }) => {
    const response = await fetch(`${baseUrl}/v1/agent-connections/${connection.id}`, {
      method: "DELETE",
      headers: agentHeaders(),
    });
    expect(response.status).toBe(204);
    await control.flush();
  };

  try {
    const embedding = await createConnection("embeddingCanary");
    const embeddingClaim = await claimConnection(embedding, "larm-embedding-provider-v1");
    await embed(embeddingClaim);

    const firstSaaa = await createConnection("SAAA-gemma4-26b");
    expect(firstSaaa).toMatchObject({ profile: "SAAA-gemma4-26b", status: "ready" });
    const firstSaaaClaim = await claimConnection(firstSaaa);
    await infer(firstSaaaClaim);
    await release(firstSaaa);

    const contextStill = await createConnection("contextStill");
    expect(contextStill).toMatchObject({ profile: "contextStill", status: "ready" });
    expect(log.ensure).toContain("ornith15-strix-conversation");
    expect(log.ensure).toContain("laya-system-one");
    const contextClaim = await claimConnection(contextStill);
    await infer(contextClaim);

    const secondSaaa = await createConnection("SAAA-gemma4-26b");
    expect(secondSaaa).toMatchObject({ profile: "SAAA-gemma4-26b", status: "ready" });
    await control.flush();

    const preempted = await fetch(`${baseUrl}/v1/agent-connections/${contextStill.id}`, {
      headers: agentHeaders(),
    });
    expect(preempted.status).toBe(200);
    expect(await preempted.json()).toMatchObject({
      status: "failed",
      error: {
        code: "foreground_preempted",
        message: "request stopped because a higher-priority foreground task requires the provider",
      },
    });
    expect(log.stop).toContain("ornith15-strix-conversation");

    const contextLlm = contextClaim.providers.find((provider) => provider.name === "llm")!;
    const revokedContext = await fetch(`${contextLlm.baseUrl}/chat/completions`, {
      method: "POST",
      headers: {
        authorization: `Bearer ${contextLlm.credential.token}`,
        "content-type": "application/json",
      },
      body: JSON.stringify({ model: contextLlm.model, messages: [] }),
    });
    expect(revokedContext.status).toBe(401);

    const secondSaaaClaim = await claimConnection(secondSaaa);
    await infer(secondSaaaClaim);
    await embed(embeddingClaim);
    expect(log.stop).not.toContain("ruri-v3-130m");
    await release(secondSaaa);
    await embed(embeddingClaim);
    await release(embedding);
  } finally {
    server.stop(true);
  }
});

test("generated image artifact APIs list, describe, stream, and delete files", async () => {
  const root = await mkdtemp(join(tmpdir(), "larm-image-api-"));
  const path = join(root, "image.webp");
  const body = new Uint8Array([0x52, 0x49, 0x46, 0x46]);
  await writeFile(path, body);
  let deleted = false;
  const image = {
    id: "image_01",
    createdAt: "2026-09-24T01:02:03.000Z",
    format: "webp" as const,
    mimeType: "image/webp" as const,
    width: 512,
    height: 512,
    hasAlpha: false,
    bytes: body.byteLength,
    sha256: "a".repeat(64),
    contentUrl: "/v1/image-artifacts/image_01/content",
  };
  const manager = {
    list: async () => ({
      images: deleted ? [] : [image],
      totalBytes: deleted ? 0 : body.byteLength,
      maxBytes: 20_000_000_000,
      targetBytes: 18_000_000_000,
    }),
    get: async (id: string) => !deleted && id === image.id ? image : undefined,
    content: async (id: string) => !deleted && id === image.id ? {
      path,
      filename: "image.webp",
      mimeType: "image/webp" as const,
      bytes: body.byteLength,
      sha256: image.sha256,
    } : undefined,
    delete: async (id: string) => {
      if (deleted || id !== image.id) return false;
      deleted = true;
      return true;
    },
  } as unknown as ImageArtifactManager;
  try {
    const { app } = await makeApp(true, false, {}, { imageArtifactManager: manager });
    const list = await app.request("/v1/image-artifacts");
    expect(list.status).toBe(200);
    expect(await list.json()).toMatchObject({ images: [{ id: image.id }] });
    expect((await app.request(`/v1/image-artifacts/${image.id}`)).status).toBe(200);
    const content = await app.request(image.contentUrl);
    expect(content.status).toBe(200);
    expect(content.headers.get("content-type")).toBe("image/webp");
    expect(new Uint8Array(await content.arrayBuffer())).toEqual(body);
    const removed = await app.request(`/v1/image-artifacts/${image.id}`, { method: "DELETE" });
    expect(removed.status).toBe(200);
    expect(await removed.json()).toEqual({ id: image.id, deleted: true });
    expect((await app.request(`/v1/image-artifacts/${image.id}`)).status).toBe(404);
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test("generated image artifact APIs fail closed when storage is unavailable", async () => {
  const { app } = await makeApp(true);
  expect((await app.request("/v1/image-artifacts")).status).toBe(503);
  expect((await app.request("/v1/image-artifacts/missing")).status).toBe(503);
  expect((await app.request("/v1/image-artifacts/missing/content")).status).toBe(503);
  expect((await app.request("/v1/image-artifacts/missing/generation")).status).toBe(503);
  expect((await app.request("/v1/image-artifacts/missing", { method: "DELETE" })).status).toBe(503);
});

test("image prompt history requires the Control bearer and never starts a Provider", async () => {
  let reads = 0;
  const imageArtifactManager = { generation: async (id: string) => {
    reads++; return { artifactId: id, generation: null };
  } } as unknown as ImageArtifactManager;
  const { app } = await makeApp(true, false, {}, { apiToken: "history-control-test", imageArtifactManager });
  const path = "/v1/image-artifacts/image_01/generation";
  expect((await app.request(path)).status).toBe(401);
  expect((await app.request(path, { headers: { authorization: "Bearer wrong" } })).status).toBe(401);
  expect(reads).toBe(0);
  const response = await app.request(path, { headers: { authorization: "Bearer history-control-test" } });
  expect(response.status).toBe(200);
  expect(response.headers.get("cache-control")).toBe("private, no-store");
  expect(await response.json()).toEqual({ artifactId: "image_01", generation: null });
  expect(reads).toBe(1);
});

test("GET /v1/release-convergence exposes only strict root-authored convergence state", async () => {
  const status = {
    schemaVersion: 1 as const,
    operationId: "a".repeat(64),
    desiredRelease: "b".repeat(40),
    observedRelease: "b".repeat(40),
    stage: "contract_verified" as const,
    result: "succeeded" as const,
    reason: null,
    updatedAt: "2026-09-06T12:00:00.000Z",
  };
  const configured = (await makeApp(true, false, {}, {
    getReleaseConvergenceStatus: () => status,
  })).app;
  const response = await configured.request("/v1/release-convergence");
  expect(response.status).toBe(200);
  expect(response.headers.get("cache-control")).toBe("no-store");
  expect(await response.json()).toEqual(status);

  const unavailable = (await makeApp(true)).app;
  expect((await unavailable.request("/v1/release-convergence")).status).toBe(503);
  const invalid = (await makeApp(true, false, {}, {
    getReleaseConvergenceStatus: () => ({ ...status, unexpected: "field" }),
  })).app;
  expect((await invalid.request("/v1/release-convergence")).status).toBe(503);
});

test("GET /v1/activity reports HTTP work without exposing internals", async () => {
  const tracker = new RequestTracker();
  const metrics = new MetricsRegistry();
  const events: ControlEvent[] = [];
  const finishHttp = tracker.begin();
  const { app, control } = await makeApp(true, false, {}, {
    requestTracker: tracker,
    metrics,
    now: () => Date.parse("2026-09-05T17:45:00.000Z"),
    onEvent: (event) => events.push(event),
  });

  const activeResponse = await app.request("/v1/activity");
  expect(activeResponse.status).toBe(200);
  expect(activeResponse.headers.get("cache-control")).toBe("no-store");
  expect(activeResponse.headers.get("retry-after")).toBe("1");
  expect(await activeResponse.json()).toEqual({
    contractVersion: "larm-service-activity.v1",
    state: "active",
    activeWorkloads: 1,
    observedAt: "2026-09-05T17:45:00.000Z",
    validForMs: 1_000,
    retryAfterMs: 1_000,
    reservationGuaranteed: false,
    bootEpoch: "epoch-local",
    configRevision: "test",
  });
  expect(events.at(-1)).toMatchObject({
    name: "service_activity_observed_state_changed",
    labels: { state: "active" },
    value: 1,
  });
  expect(metrics.render()).toContain("larm_service_activity_observed_active_workloads 1");
  expect(metrics.render()).toContain('larm_service_activity_observation_seconds_count{state="active"} 1');
  await app.request("/v1/activity");
  expect(events).toHaveLength(1);

  finishHttp();
  const idleResponse = await app.request("/v1/activity");
  expect(idleResponse.headers.has("retry-after")).toBeFalse();
  expect(await idleResponse.json()).toMatchObject({ state: "idle", activeWorkloads: 0 });
  expect(events.at(-1)).toMatchObject({
    name: "service_activity_observed_state_changed",
    labels: { state: "idle" },
    value: 0,
  });

  control.beginDrain();
  const drainingResponse = await app.request("/v1/activity");
  expect(drainingResponse.status).toBe(200);
  expect(drainingResponse.headers.get("retry-after")).toBe("1");
  expect(await drainingResponse.json()).toMatchObject({ state: "draining", activeWorkloads: 0 });
  expect(events.at(-1)).toMatchObject({
    name: "service_activity_observed_state_changed",
    labels: { state: "draining" },
    value: 0,
  });
});

test("service activity is fail-closed, rejects query input, and follows agent API auth", async () => {
  const unavailable = (await makeApp(true)).app;
  const unavailableResponse = await unavailable.request("/v1/activity");
  expect(unavailableResponse.status).toBe(503);
  expect(unavailableResponse.headers.get("cache-control")).toBe("no-store");
  expect(unavailableResponse.headers.get("retry-after")).toBe("1");

  const tracker = new RequestTracker();
  const secured = (await makeApp(true, false, {}, {
    apiToken: "secret",
    requestTracker: tracker,
  })).app;
  const unauthorized = await secured.request("/v1/activity");
  expect(unauthorized.status).toBe(401);
  expect(unauthorized.headers.get("cache-control")).toBe("no-store");
  expect((await secured.request("/v1/activity?profile=contextstill-background", {
    headers: { authorization: "Bearer secret" },
  })).status).toBe(400);
  expect((await secured.request(new Request("http://localhost/v1/activity", {
    method: "GET",
    headers: { authorization: "Bearer secret" },
    body: "not-allowed",
  }))).status).toBe(400);

  const anonymous = (await makeApp(true, false, {}, {
    apiToken: "secret",
    allowAnonymousAgentConnections: true,
    requestTracker: tracker,
  })).app;
  expect((await anonymous.request("/v1/activity")).status).toBe(200);
});

test("service activity observes a live Gateway request until its response closes", async () => {
  const tracker = new RequestTracker();
  let markUpstreamStarted: (() => void) | undefined;
  const upstreamStarted = new Promise<void>((resolve) => {
    markUpstreamStarted = resolve;
  });
  let releaseUpstream: (() => void) | undefined;
  const upstreamReleased = new Promise<void>((resolve) => {
    releaseUpstream = resolve;
  });
  const { app, control } = await makeApp(true, false, {}, {
    requestTracker: tracker,
    gatewayFetch: async () => {
      markUpstreamStarted?.();
      await upstreamReleased;
      return Response.json({ choices: [] });
    },
  });
  const created = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-default" }],
    }),
  });
  const allocationId = ((await created.json()) as { id: string }).id;
  const gatewayResponse = app.request("/v1/chat/completions", {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "x-larm-allocation-id": allocationId,
    },
    body: JSON.stringify({ model: "test", messages: [] }),
  });
  await upstreamStarted;
  expect(await (await app.request("/v1/activity")).json()).toMatchObject({
    state: "active",
    activeWorkloads: 1,
  });
  releaseUpstream?.();
  await (await gatewayResponse).body?.cancel();
  await Bun.sleep(0);
  expect(await (await app.request("/v1/activity")).json()).toMatchObject({
    state: "idle",
    activeWorkloads: 0,
  });
});

test("operator admission drain preserves active inference and rejects new mutations", async () => {
  let started!: () => void, finish!: () => void;
  const active = new Promise<void>(resolve => { started = resolve; });
  const released = new Promise<void>(resolve => { finish = resolve; });
  const tracker = new RequestTracker();
  const { app, control } = await makeApp(true, false, {}, {
    apiToken: "secret", managementToken: "manage", requestTracker: tracker,
    gatewayFetch: async () => { started(); await released; return Response.json({ choices: [] }); },
  });
  const headers = { authorization: "Bearer secret", "content-type": "application/json" };
  const operator = { ...headers, "x-larm-management-token": "manage" };
  const drain = (body = "{}", withManagement = true, query = "") => app.request(`/v1/management/drain${query}`, {
    method: "POST", headers: withManagement ? operator : headers, body,
  });
  expect((await drain("{}", false)).status).toBe(403);
  expect((await drain('{"extra":true}')).status).toBe(400);
  expect((await drain("[]")).status).toBe(400);
  expect((await drain("{}", true, "?force=true")).status).toBe(400);
  expect((await app.request("/v1/management/drain", { method: "POST", body: "{}" })).status).toBe(401);
  const allocation = await (await app.request("/v1/allocations", {
    method: "POST", headers, body: JSON.stringify({ requirements: [{ capability: "llm.general", route: "llm-default" }] }),
  })).json() as { id: string };
  const response = app.request("/v1/chat/completions", { method: "POST",
    headers: { ...headers, "x-larm-allocation-id": allocation.id },
    body: JSON.stringify({ model: "test", messages: [] }),
  });
  await active;
  expect(await (await drain()).json()).toEqual({ state: "draining", activeRequests: 1 });
  expect(control.isDraining()).toBeFalse(); // No active allocation or inference is aborted.
  expect((await app.request("/ready")).status).toBe(503);
  expect((await app.request("/v1/allocations", { method: "POST", headers, body: "{}" })).status).toBe(503);
  finish();
  expect((await response).status).toBe(200);
  await (await response).body?.cancel();
  expect(await (await drain()).json()).toEqual({ state: "draining", activeRequests: 0 });
  expect(await (await app.request("/v1/activity", { headers })).json()).toMatchObject({ state: "draining", activeWorkloads: 0 });
  const noManagement = (await makeApp(true, false, {}, { apiToken: "secret" })).app;
  expect((await noManagement.request("/v1/management/drain", { method: "POST", headers, body: "{}" })).status).toBe(403);
});

test("GET /openapi.json exposes the machine-readable v1 contract", async () => {
  const { app } = await makeApp(true);
  const response = await app.request("/openapi.json");
  expect(response.status).toBe(200);
  const document = await response.json() as {
    openapi: string;
    paths: Record<string, Record<string, {
      security?: Array<Record<string, unknown>>;
      responses?: Record<string, unknown>;
    }>>;
  };
  expect(document.openapi).toBe("3.1.0");
  expect(document.paths["/v1/allocations"]).toBeDefined();
  expect(document.paths["/v1/runtime-releases"]).toBeDefined();
  expect(document.paths["/v1/models"]?.get?.security).toEqual([{ bearerAuth: [] }]);
  expect(document.paths["/v1/models"]?.get?.responses?.["200"]).toEqual(
    expect.objectContaining({
      content: {
        "application/json": {
          schema: { $ref: "#/components/schemas/OpenAiModelList" },
        },
      },
    }),
  );
});

test("OpenAPI operation inventory cannot drift from daemon routes", async () => {
  const { app } = await makeApp(true);
  const actual = app.routes
    .filter((route) => route.method !== "ALL")
    .map((route) => `${route.method.toLowerCase()} ${route.path.replace(/:([a-zA-Z]+)/g, "{$1}")}`)
    .sort();
  const declared = API_OPERATIONS
    .map(([method, path]) => `${method} ${path}`)
    .sort();
  expect(actual).toEqual(declared);
});

test("allocation pins catalog generation and active runtime release", async () => {
  const { app } = await makeApp(true, false, {
    getCatalogRevision: () => "catalog-r2",
    getRuntimeRelease: () => "qwen-general-r1",
  });
  const response = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-default" }],
      deploymentPolicy: "existing-only",
      allowFallback: false,
      ttlSeconds: 30,
    }),
  });
  expect(response.status).toBe(200);
  expect(await response.json()).toMatchObject({
    catalogRevision: "catalog-r2",
    bindings: [{ release: "qwen-general-r1" }],
  });
});

test("GET /runtimes lists registry definitions", async () => {
  const { app } = await makeApp(true);
  const res = await app.request("/runtimes");
  expect(res.status).toBe(200);
  const body = runtimeListSchema.parse(await res.json());
  expect(body.runtimes.map((r) => r.id)).toEqual(["qwen-general", "qwen-worker"]);
  expect(body.runtimes[0]?.policy.class).toBe("resident");
  expect(body.runtimes[1]?.policy.class).toBe("preferred");
  expect(body.runtimes[0]?.startupPolicy).toEqual({ minWarmInstances: 1, idleTtlSeconds: 60 });
  expect(body.runtimes[1]?.startupPolicy).toEqual({ minWarmInstances: 0, idleTtlSeconds: 60 });
  expect(body.runtimes[0]).not.toHaveProperty("backend");
  expect(body.runtimes[0]).not.toHaveProperty("node");
  expect(body.runtimes[0]).not.toHaveProperty("resources");
  expect(body.runtimes[0]).not.toHaveProperty("deployment");
});

test("public runtime omits management-only swap group metadata", () => {
  const runtime = registry.runtimes[1]!;
  expect(publicRuntime({
    ...runtime,
    policy: { ...runtime.policy, swapGroup: "qwen-worker-slot" },
  })).toEqual({
    id: "qwen-worker",
    capability: ["llm.general", "llm.reasoning"],
    protocol: "openai.chat-completions.v1",
    policy: { class: "preferred" },
    startupPolicy: { minWarmInstances: 0, idleTtlSeconds: 60 },
  });
});

test("GET /runtimes/:id 404", async () => {
  const { app } = await makeApp(true);
  const res = await app.request("/runtimes/does-not-exist");
  expect(res.status).toBe(404);
  expect(await res.json()).toEqual({
    error: { code: "not_found", message: "runtime does-not-exist is not in the registry" },
  });
});

test("GET /state exposes only capability-centered state", async () => {
  const { app } = await makeApp(true);
  const res = await app.request("/state");
  expect(res.status).toBe(200);
  const body = publicClusterStateSchema.parse(await res.json());
  expect(body.runtimes.find((r) => r.id === "qwen-general")?.status).toBe("HOT");
  expect(body).not.toHaveProperty("node");
  expect(body.runtimes[0]).not.toHaveProperty("endpoint");
  expect(body.runtimes[0]).not.toHaveProperty("backend");
  expect(body.runtimes[0]?.health).not.toHaveProperty("detail");
  expect(res.headers.get("cache-control")).toBe("no-store");
});

test("ordinary API bearer observes public cold state without management access or starting a runtime", async () => {
  const { app, log } = await makeApp(false, false, {}, { apiToken: "consumer", managementToken: "manage" });
  const headers = { authorization: "Bearer consumer" };
  expect((await app.request("/state")).status).toBe(401);
  const state = await app.request("/state", { headers });
  expect(state.status).toBe(200);
  expect(state.headers.get("cache-control")).toBe("no-store");
  const body = publicClusterStateSchema.parse(await state.json());
  expect(body.online).toBe(true);
  expect(body.runtimes.find(r => r.id === "qwen-general")).toMatchObject({ status: "COLD", observedAt: expect.any(String) });
  expect((await app.request("/runtimes/qwen-general", { headers })).status).toBe(200);
  expect((await app.request("/v1/inspection/runtimes", { headers })).status).toBe(403);
  expect(log.ensure).toEqual([]);
  expect(log.stop).toEqual([]);
});

test("management inspection preserves full runtime and state detail", async () => {
  const { app } = await makeApp(true, false, {}, { managementToken: "manage" });
  const headers = { "x-larm-management-token": "manage" };
  const runtimesResponse = await app.request("/v1/inspection/runtimes", { headers });
  expect(runtimesResponse.status).toBe(200);
  const runtimes = inspectionRuntimeListSchema.parse(await runtimesResponse.json());
  expect(runtimes.runtimes[0]?.deployment.endpoint).toBe("http://127.0.0.1:8080");
  expect(runtimes.runtimes[0]?.backend).toBe("systemd");

  const stateResponse = await app.request("/v1/inspection/state", { headers });
  expect(stateResponse.status).toBe(200);
  const state = clusterStateSchema.parse(await stateResponse.json());
  expect(state.node.id).toBe("ai395-01");
  expect(state.runtimes[0]?.endpoint).toBe("http://127.0.0.1:8080");

  const instancesResponse = await app.request("/v1/inspection/provider-instances", { headers });
  expect(instancesResponse.status).toBe(200);
  expect(inspectionProviderInstanceListSchema.parse(await instancesResponse.json())).toEqual({
    instances: [],
  });
});

test("management inspection fails closed without management credentials", async () => {
  const { app } = await makeApp(true, false, {}, { managementToken: "manage" });
  for (const path of [
    "/v1/inspection/runtimes",
    "/v1/inspection/runtimes/qwen-general",
    "/v1/inspection/state",
    "/v1/inspection/provider-instances",
  ]) {
    expect((await app.request(path)).status).toBe(403);
  }
});

test("POST /prepare is ready when resident already covers the profile", async () => {
  const { app } = await makeApp(true);
  const res = await app.request("/prepare", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ profile: "default" }),
  });
  expect(res.status).toBe(200);
  const body = (await res.json()) as { leaseId: string; ready: boolean };
  expect(body.ready).toBe(true);
  expect(body.leaseId.startsWith("lease_")).toBe(true);
});

test("compatibility API metrics count successful and failed requests by stable operation id", async () => {
  const metrics = new MetricsRegistry();
  const { app } = await makeApp(true, false, {}, { metrics });
  const success = await app.request("/prepare", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ profile: "default" }),
  });
  const failure = await app.request("/prepare", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ profile: "missing-profile" }),
  });

  expect(success.status).toBe(200);
  expect(failure.status).toBe(404);
  expect(metrics.render()).toContain('larm_compatibility_api_requests_total{operation="prepareLegacyLease",outcome="2xx"} 1');
  expect(metrics.render()).toContain('larm_compatibility_api_requests_total{operation="prepareLegacyLease",outcome="4xx"} 1');
});

test("compatibility API metrics include requests rejected before route handling", async () => {
  const metrics = new MetricsRegistry();
  const { app } = await makeApp(true, false, {}, { apiToken: "secret", metrics });
  const response = await app.request("/prepare", { method: "POST" });
  expect(response.status).toBe(401);
  expect(metrics.render()).toContain('larm_compatibility_api_requests_total{operation="prepareLegacyLease",outcome="4xx"} 1');
});

test("POST /prepare 409 when profile needs missing capabilities", async () => {
  const { app } = await makeApp(true);
  const res = await app.request("/prepare", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ profile: "meeting" }),
  });
  expect(res.status).toBe(409);
});

test("POST /prepare 202 ensures worker when resident is COLD", async () => {
  const { app, control, log } = await makeApp(false);
  const res = await app.request("/prepare", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ capabilities: ["llm.general"] }),
  });
  expect(res.status).toBe(202);
  const body = (await res.json()) as { operationId: string; ready: boolean };
  expect(body.ready).toBe(false);
  await control.flush();
  expect(log.ensure).toEqual(["qwen-worker"]);
  const op = await app.request(`/operations/${body.operationId}`);
  expect(op.status).toBe(200);
  expect(((await op.json()) as { ready: boolean }).ready).toBe(true);
});

test("direct legacy prepare keeps completed operation history bounded", async () => {
  const directRegistry: Registry = { ...registry, routes: [] };
  const probes = new Map<string, RuntimeHealth>([
    ["qwen-general", probe("qwen-general", false)],
    ["qwen-worker", probe("qwen-worker", false)],
  ]);
  const log = { ensure: [] as string[], stop: [] as string[] };
  const backend = stubBackend(probes, log);
  const observer = new Observer(directRegistry, backend);
  await observer.tick();
  let sequence = 0;
  const control = new ControlPlane(directRegistry, backend, observer, {
    historyLimit: 1,
    idleTtlMs: 0,
    random: () => String(++sequence),
  });

  const first = await control.prepare({ capabilities: ["llm.general"] });
  expect(first.status).toBe(202);
  const firstBody = first.body as { leaseId: string; operationId: string };
  await control.flush();
  expect(control.getOperation(firstBody.operationId)?.status).toBe("succeeded");
  await control.release(firstBody.leaseId);
  await control.flush();
  await backend.stop("qwen-worker");
  await observer.tick();

  const second = await control.prepare({ capabilities: ["llm.general"] });
  expect(second.status).toBe(202);
  const secondBody = second.body as { operationId: string };
  await control.flush();
  expect(control.getOperation(firstBody.operationId)).toBeUndefined();
  expect(control.getOperation(secondBody.operationId)?.status).toBe("succeeded");
  expect(log.ensure).toEqual(["qwen-worker", "qwen-worker"]);
});

test("POST /resolve returns the HOT resident endpoint", async () => {
  const { app } = await makeApp(true);
  const res = await app.request("/resolve", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ capability: "llm.general" }),
  });
  expect(res.status).toBe(200);
  expect(await res.json()).toEqual({
    runtime: "qwen-general",
    node: "ai395-01",
    endpoint: "http://127.0.0.1:8080",
    status: "HOT",
  });
});

test("POST /resolve is 503 when nothing is HOT", async () => {
  const { app } = await makeApp(false);
  const res = await app.request("/resolve", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ capability: "llm.general" }),
  });
  expect(res.status).toBe(503);
});

test("legacy resolve and v1 allocation fail closed on stale observation", async () => {
  let now = Date.now();
  const { app } = await makeApp(true, false, {
    now: () => now,
    stateMaxAgeMs: 5,
  });
  now += 60_000;

  const resolved = await app.request("/resolve", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ capability: "llm.general" }),
  });
  expect(resolved.status).toBe(503);
  expect(await resolved.json()).toEqual({
    error: expect.objectContaining({ code: "stale_state" }),
  });

  const allocated = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-default" }],
    }),
  });
  expect(allocated.status).toBe(503);
  expect(await allocated.json()).toEqual({
    error: expect.objectContaining({ code: "stale_state" }),
  });
});

test("POST /resolve reports route shadow differences without changing legacy behavior", async () => {
  const comparisons: RouteShadowComparison[] = [];
  const { app } = await makeApp(false, false, {
    onRouteShadowComparison: (comparison) => comparisons.push(comparison),
  });
  const res = await app.request("/resolve", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ capability: "llm.general" }),
  });

  expect(res.status).toBe(503);
  expect(comparisons).toEqual([
    {
      capability: "llm.general",
      route: "llm-default",
      legacyRuntime: undefined,
      routeRuntime: "qwen-worker",
      legacyOutcome: "error:not_ready",
      routeOutcome: "runtime:qwen-worker",
      matches: false,
    },
  ]);
});

test("v1 allocation binds the resident default and resolves a fixed endpoint", async () => {
  const { app } = await makeApp(true);
  const created = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-default" }],
      client: "ambient",
      ttlSeconds: 120,
    }),
  });
  expect(created.status).toBe(200);
  const allocation = (await created.json()) as {
    id: string;
    status: string;
    bindings: { runtime: string; endpoint?: string }[];
  };
  expect(allocation.status).toBe("ready");
  expect(allocation.bindings).toEqual([
    expect.objectContaining({ runtime: "qwen-general" }),
  ]);
  expect(allocation.bindings[0]?.endpoint).toBeUndefined();

  const resolved = await app.request(`/v1/allocations/${allocation.id}/resolve`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ capability: "llm.general" }),
  });
  expect(resolved.status).toBe(200);
  expect(await resolved.json()).toEqual(expect.objectContaining({
    runtime: "qwen-general",
    endpoint: "http://127.0.0.1:8080",
  }));

  const released = await app.request(`/v1/allocations/${allocation.id}`, {
    method: "DELETE",
  });
  expect(released.status).toBe(200);
  expect((await released.json()) as { status: string }).toEqual(
    expect.objectContaining({ status: "released" }),
  );
});

test("instance-aware backend adopts a HOT runtime before an allocation becomes ready", async () => {
  const probes = new Map<string, RuntimeHealth>([
    ["qwen-general", probe("qwen-general", true)],
    ["qwen-worker", probe("qwen-worker", true)],
  ]);
  let ensures = 0;
  let instanceStops = 0;
  const lifecycleLog = { ensure: [] as string[], stop: [] as string[] };
  const backend: RuntimeBackend = {
    ...stubBackend(probes, lifecycleLog),
    ensureInstance: async (revision, runtime) => {
      ensures += 1;
      return {
        id: `instance-${ensures}`,
        runtimeId: runtime.id,
        revision: revision.revision,
        generation: ensures,
        node: runtime.node,
        endpoint: runtime.deployment.endpoint,
        backendEndpoint: runtime.deployment.backendEndpoint ?? runtime.deployment.endpoint,
        status: "HOT",
        createdAt: new Date(0).toISOString(),
      };
    },
    stopInstance: async () => { instanceStops += 1; },
  };
  const observer = new Observer(registry, backend);
  await observer.tick();
  const control = new ControlPlane(registry, backend, observer, {
    random: () => "instance-aware",
    idleTtlMs: 0,
  });
  const app = createApp({ registry, getState: () => observer.getState(), control });
  const created = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-speed" }],
      ttlSeconds: 120,
    }),
  });
  expect(created.status).toBe(202);
  const publicPending = (await created.json()) as { bindings: Record<string, unknown>[] };
  expect(publicPending.bindings[0]).not.toHaveProperty("providerRevision");
  expect(publicPending.bindings[0]).not.toHaveProperty("instanceId");
  expect(publicPending.bindings[0]).not.toHaveProperty("instanceGeneration");
  await control.flush();
  const allocation = control.getAllocations()[0]!;
  expect(allocation.status).toBe("ready");
  expect(allocation.bindings[0]).toMatchObject({
    instanceId: "instance-1",
    instanceGeneration: 1,
  });
  expect(allocation.bindings[0]?.providerRevision).toMatch(/^[a-f0-9]{64}$/);
  expect(ensures).toBe(1);
  const instanceId = control.retainProviderRequest(
    allocation.id,
    "llm.general",
    "request-active",
  );
  await control.releaseAllocation(allocation.id);
  expect(await control.reconcileOrphanedPreferred()).toEqual([]);
  expect(lifecycleLog.stop).toEqual([]);
  control.releaseProviderRequest(instanceId, "request-active");
  await Bun.sleep(0);
  expect(instanceStops).toBe(1);
});

test("v1 explicit speed allocation starts and pins the preferred runtime", async () => {
  const { app, control, log } = await makeApp(true, false);
  const created = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-speed" }],
      ttlSeconds: 120,
    }),
  });
  expect(created.status).toBe(202);
  const allocation = (await created.json()) as { id: string; operationId: string; status: string };
  expect(allocation.status).toBe("pending");
  await control.flush();
  expect(log.ensure).toEqual(["qwen-worker"]);

  const current = await app.request(`/v1/allocations/${allocation.id}`);
  expect(current.status).toBe(200);
  expect(await current.json()).toEqual(expect.objectContaining({
    status: "ready",
    bindings: [expect.objectContaining({ runtime: "qwen-worker" })],
  }));
  const operation = await app.request(`/v1/operations/${allocation.operationId}`);
  expect(await operation.json()).toEqual(expect.objectContaining({
    kind: "allocation",
    status: "succeeded",
    ready: true,
    phase: "runtime-ready",
  }));
});

test("allow-listed allocation chains deployment before runtime startup", async () => {
  const deployed: { runtime: string; allocation?: string }[] = [];
  const { app, control, log } = await makeApp(true, false, {
    deploymentCoordinator: {
      ensureRuntime: async (runtime, allocation) => {
        deployed.push({ runtime, allocation });
      },
    },
  }, { managementToken: "manage" });
  const created = await app.request("/v1/allocations", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "x-larm-management-token": "manage",
    },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-speed" }],
      deploymentPolicy: "allow-listed",
    }),
  });
  const allocation = (await created.json()) as { id: string; operationId: string };
  expect(created.status).toBe(202);
  await control.flush();
  expect(deployed).toEqual([{ runtime: "qwen-worker", allocation: allocation.id }]);
  expect(log.ensure).toEqual(["qwen-worker"]);
  const current = await app.request(`/v1/allocations/${allocation.id}`);
  expect(await current.json()).toEqual(
    expect.objectContaining({ status: "ready" }),
  );
});

test("allow-listed allocation preserves artifact failure codes", async () => {
  const { app, control } = await makeApp(true, false, {
    deploymentCoordinator: {
      ensureRuntime: async () => {
        throw new ArtifactStoreError("checksum_mismatch", "artifact verification failed");
      },
    },
  }, { managementToken: "manage" });
  const created = await app.request("/v1/allocations", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "x-larm-management-token": "manage",
    },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-speed" }],
      deploymentPolicy: "allow-listed",
    }),
  });
  const allocation = (await created.json()) as { id: string };
  expect(created.status).toBe(202);
  await control.flush();
  const current = await app.request(`/v1/allocations/${allocation.id}`);
  expect(await current.json()).toEqual(expect.objectContaining({
    status: "failed",
    error: expect.objectContaining({ code: "checksum_mismatch" }),
  }));
});

test("allow-listed deployment is cancelled at the allocation startup deadline", async () => {
  const { app, control } = await makeApp(true, false, {
    startupTimeoutMs: 5,
    deploymentCoordinator: {
      ensureRuntime: async (_runtime, _allocation, _phase, signal) => {
        await new Promise<void>((_resolve, reject) => {
          const cancel = () => reject(signal?.reason ?? new Error("cancelled"));
          if (signal?.aborted) {
            cancel();
          } else {
            signal?.addEventListener("abort", cancel, { once: true });
          }
        });
      },
    },
  }, { managementToken: "manage" });
  const created = await app.request("/v1/allocations", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "x-larm-management-token": "manage",
    },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-speed" }],
      deploymentPolicy: "allow-listed",
    }),
  });
  const allocation = (await created.json()) as { id: string; operationId: string };
  await control.flush();
  expect(await (await app.request(`/v1/allocations/${allocation.id}`)).json()).toEqual(
    expect.objectContaining({
      status: "failed",
      error: expect.objectContaining({ code: "startup_timeout" }),
    }),
  );
  expect(await (await app.request(`/v1/operations/${allocation.operationId}`)).json()).toEqual(
    expect.objectContaining({ status: "timed_out" }),
  );
});

test("allow-listed allocation requires the deployment management token", async () => {
  const { app, control } = await makeApp(true, false, {
    deploymentCoordinator: { ensureRuntime: async () => undefined },
  }, { managementToken: "manage" });
  const body = JSON.stringify({
    requirements: [{ capability: "llm.general", route: "llm-speed" }],
    deploymentPolicy: "allow-listed",
  });
  expect((await app.request("/v1/allocations", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body,
  })).status).toBe(403);
  expect((await app.request("/v1/allocations", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "x-larm-management-token": "manage",
    },
    body,
  })).status).toBe(202);
  await control.flush();
});

test("deployment APIs fail closed when no management token is configured", async () => {
  const operation = {
    id: "artifact_op_disabled",
    kind: "stage",
    artifactId: "tiny-model",
    status: "pending",
    createdAt: "2026-08-28T00:00:00.000Z",
  } as ArtifactOperation;
  const artifactManager = {
    stage: () => operation,
    getOperation: () => operation,
  } as unknown as ArtifactManager;
  const { app } = await makeApp(true, false, {
    deploymentCoordinator: { ensureRuntime: async () => undefined },
  }, { artifactManager });

  expect((await app.request("/v1/artifacts/tiny-model/stage", {
    method: "POST",
  })).status).toBe(503);
  expect((await app.request("/v1/allocations", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-speed" }],
      deploymentPolicy: "allow-listed",
    }),
  })).status).toBe(503);
});

test("releasing a pending deployment cancels startup before backend ensure", async () => {
  let deploymentStarted!: () => void;
  let finishDeployment!: () => void;
  const started = new Promise<void>((resolve) => {
    deploymentStarted = resolve;
  });
  const deployment = new Promise<void>((resolve) => {
    finishDeployment = resolve;
  });
  const { app, control, log } = await makeApp(true, false, {
    deploymentCoordinator: {
      ensureRuntime: async () => {
        deploymentStarted();
        await deployment;
      },
    },
  }, { managementToken: "manage" });
  const created = await app.request("/v1/allocations", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "x-larm-management-token": "manage",
    },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-speed" }],
      deploymentPolicy: "allow-listed",
    }),
  });
  const allocation = (await created.json()) as { id: string; operationId: string };
  await started;
  expect((await app.request(`/v1/allocations/${allocation.id}`, {
    method: "DELETE",
  })).status).toBe(200);
  finishDeployment();
  await control.flush();

  expect(log.ensure).toEqual([]);
  expect(await (await app.request(`/v1/allocations/${allocation.id}`)).json()).toEqual(
    expect.objectContaining({ status: "released" }),
  );
  expect(await (await app.request(`/v1/operations/${allocation.operationId}`)).json()).toEqual(
    expect.objectContaining({ status: "cancelled" }),
  );
});

test("v1 allocation requires explicit fallback permission", async () => {
  const { app } = await makeApp(false, false);
  const created = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-default" }],
      allowFallback: false,
    }),
  });
  expect(created.status).toBe(409);
  expect(await created.json()).toEqual({
    error: expect.objectContaining({ code: "fallback_not_allowed" }),
  });
});

test("v1 allocation renewal and expiry are bounded and observable", async () => {
  let now = Date.now() + 1_000;
  const { app } = await makeApp(true, false, { now: () => now });
  const created = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-default" }],
      ttlSeconds: 1,
    }),
  });
  const allocation = (await created.json()) as { id: string };
  const renewed = await app.request(`/v1/allocations/${allocation.id}/renew`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ttlSeconds: 2 }),
  });
  expect(renewed.status).toBe(200);
  now += 2_001;
  const expired = await app.request(`/v1/allocations/${allocation.id}`);
  expect(expired.status).toBe(200);
  expect(await expired.json()).toEqual(expect.objectContaining({ status: "expired" }));
});

test("v1 admission enforces declared runtime allocation capacity", async () => {
  let sequence = 0;
  const { app, control } = await makeApp(true, false, {
    random: () => String(++sequence),
  });
  const request = () => app.request("/v1/allocations", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-speed" }],
      ttlSeconds: 120,
    }),
  });
  expect((await request()).status).toBe(202);
  await control.flush();
  const rejected = await request();
  expect(rejected.status).toBe(409);
  expect(await rejected.json()).toEqual({
    error: expect.objectContaining({ code: "resource_exhausted" }),
  });
});

test("an incompatible runtime combination leaves an existing allocation and active request alone", async () => {
  const config = structuredClone(registry);
  for (const runtime of config.runtimes) runtime.policy.swapGroup = "workers";
  const calls: string[] = [];
  const backend: RuntimeBackend = {
    list: async () => [probe("qwen-general", true), probe("qwen-worker", false)],
    health: async id => probe(id, id === "qwen-general"),
    ensure: async runtime => { calls.push(`start:${runtime.id}`); return probe(runtime.id, true); },
    stop: async id => { calls.push(`stop:${id}`); },
  };
  const observer = new Observer(config, backend);
  await observer.tick();
  const control = new ControlPlane(config, backend, observer);
  const requirement = { capability: "llm.general", route: "llm-default" };
  const options = { allowFallback: false, deploymentPolicy: "existing-only" as const, ttlSeconds: 60 };
  const existing = await control.allocate({ ...options, requirements: [requirement], priority: 0, capacityPolicy: "reject" });
  expect(existing.status).toBe(200);
  const id = (existing.body as { id: string }).id;
  const signal = control.getAllocationSignal(id);
  const requirements = [
    { capability: "llm.reasoning", route: "llm-default" },
    { capability: "llm.general", route: "llm-speed" },
  ];
  for (const capacityPolicy of ["reject", "wait"] as const) {
    const rejected = await control.allocate({ ...options, requirements, priority: 3000, capacityPolicy });
    expect(rejected).toMatchObject({ status: 409, body: { error: { code: "incompatible_runtimes" } } });
    expect(control.getAllocations().map(value => ({ id: value.id, status: value.status }))).toEqual([{ id, status: "ready" }]);
    expect(signal?.aborted).toBe(false);
  }
  await control.flush();
  expect(calls).toEqual([]);
  await control.releaseAllocation(id);
});

test("SAAA preempts ordinary foreground and background work and retains priority order", async () => {
  const priorityRegistry: Registry = {
    nodes: [{
      id: "local-node",
      endpoint: "http://127.0.0.1",
      resources: { memoryTotalGB: 100, reservedMemoryGB: 16 },
    }],
    profiles: [],
    runtimes: [
      {
        id: "resident",
        capability: ["llm.general"],
        protocol: "openai.chat-completions.v1",
        backend: "systemd",
        node: "local-node",
        policy: { class: "resident" },
        resources: {
          estimatedMemoryGB: 40,
          maxConcurrentRequests: 1,
          maxQueuedRequests: 1,
          queueTimeoutMs: 1_000,
        },
        deployment: {
          service: "resident.service",
          healthPort: 8080,
          endpoint: "http://127.0.0.1:8080",
        },
      },
      ...["contextstill", "nightworker", "foreground", "saaa"].map((id, index) => ({
        id,
        capability: ["llm.general"],
        protocol: "openai.chat-completions.v1" as const,
        backend: "llama-swap" as const,
        node: "local-node",
        policy: { class: "preferred" as const, swapGroup: "worker-slot" },
        resources: {
          estimatedMemoryGB: index === 3 ? 44 : 40,
          maxConcurrentAllocations: 1,
          maxConcurrentRequests: 1,
          maxQueuedRequests: 1,
          queueTimeoutMs: 1_000,
        },
        deployment: {
          modelId: id,
          listen: "http://127.0.0.1:8083",
          endpoint: `http://127.0.0.1:8083/upstream/${id}`,
        },
      })),
    ],
    routes: ["contextstill", "nightworker", "foreground", "saaa"].map((id) => ({
      id: `llm-${id}`,
      capabilities: ["llm.general"],
      explicitOnly: true,
      candidates: [{ runtime: id, purpose: "primary" as const }],
    })),
  };
  const probes = new Map<string, RuntimeHealth>([
    ["resident", probe("resident", true)],
    ["contextstill", probe("contextstill", true)],
    ["nightworker", probe("nightworker", false)],
    ["foreground", probe("foreground", false)],
    ["saaa", probe("saaa", false)],
  ]);
  const ensured: string[] = [];
  const backend: RuntimeBackend = {
    list: async () => [...probes.values()],
    health: async (id) => probes.get(id) ?? probe(id, false),
    ensure: async (runtime) => {
      ensured.push(runtime.id);
      for (const peer of ["contextstill", "nightworker", "foreground", "saaa"]) {
        probes.set(peer, probe(peer, peer === runtime.id));
      }
      return probes.get(runtime.id)!;
    },
    stop: async (id) => {
      probes.set(id, probe(id, false));
    },
  };
  let now = Date.now();
  const observer = new Observer(priorityRegistry, backend, { now: () => now });
  await observer.tick();
  const control = new ControlPlane(priorityRegistry, backend, observer, {
    startupTimeoutMs: 1_000,
    pollIntervalMs: 1,
    providerSwitchHoldMs: 300_000,
    now: () => now,
  });
  const request = (client: string, priority: number) => ({
    requirements: [{ capability: "llm.general", route: `llm-${client}` }],
    client,
    allowFallback: false,
    ttlSeconds: 600,
    deploymentPolicy: "existing-only" as const,
    priority,
    capacityPolicy: "wait" as const,
  });

  const contextStill = await control.allocate(request("contextstill", 1_000));
  const nightWorker = await control.allocate(request("nightworker", 2_000));
  expect(contextStill.body).toMatchObject({ status: "ready", priority: 1_000 });
  const contextStillId = (contextStill.body as { id: string }).id;
  const contextStillSignal = control.getAllocationSignal(contextStillId);
  const foreground = await control.allocate(request("foreground", 3_000));
  expect(nightWorker.body).toMatchObject({ status: "waiting", priority: 2_000 });
  expect(contextStillSignal?.aborted).toBeTrue();
  expect(control.getAllocation(contextStillId)).toMatchObject({
    status: "released",
    error: {
      code: "foreground_preempted",
      message: "request stopped because a higher-priority foreground task requires the provider",
    },
  });
  expect(foreground.body).toMatchObject({ status: "pending", priority: 3_000 });
  await control.flush();
  expect(ensured).toEqual(["foreground"]);
  const foregroundId = (foreground.body as { id: string }).id;
  const foregroundSignal = control.getAllocationSignal(foregroundId);
  expect(control.getAllocation(foregroundId)?.status).toBe("ready");

  const saaa = await control.allocate(request("saaa", 4_000));
  expect(foregroundSignal?.aborted).toBeTrue();
  expect(control.getAllocation(foregroundId)).toMatchObject({
    status: "released",
    error: {
      code: "foreground_preempted",
      message: "request stopped because a higher-priority foreground task requires the provider",
    },
  });
  expect(saaa.body).toMatchObject({ status: "pending", priority: 4_000 });
  await control.flush();
  expect(ensured).toEqual(["foreground", "saaa"]);
  expect(control.getAllocation((saaa.body as { id: string }).id)?.status).toBe("ready");
  expect(control.getAllocation((nightWorker.body as { id: string }).id)?.status).toBe("waiting");

  const lateForeground = await control.allocate({
    ...request("foreground", 3_000),
    capacityPolicy: "reject" as const,
  });
  expect(lateForeground.status).toBe(409);
  expect(lateForeground.body).toMatchObject({
    error: {
      code: "resource_exhausted",
      message: "a higher-priority allocation currently reserves the requested provider",
    },
  });
  const lateForegroundWaiter = await control.allocate(request("foreground", 3_000));
  expect(lateForegroundWaiter.body).toMatchObject({ status: "waiting", priority: 3_000 });
  await (control as unknown as { promoteWaitingAllocations(): Promise<void> })
    .promoteWaitingAllocations();
  expect(control.getAllocation((lateForegroundWaiter.body as { id: string }).id)?.status)
    .toBe("waiting");
  await control.releaseAllocation((lateForegroundWaiter.body as { id: string }).id);

  const lowerPriorityPreemption = await control.preemptAllocation(
    (saaa.body as { id: string }).id,
    3_000,
  );
  expect(lowerPriorityPreemption.status).toBe(409);
  expect(control.getAllocation((saaa.body as { id: string }).id)?.status).toBe("ready");

  await control.releaseAllocation((saaa.body as { id: string }).id);
  await control.flush();
  expect(ensured).toEqual(["foreground", "saaa"]);
  expect(control.getAllocation((nightWorker.body as { id: string }).id)?.status).toBe("waiting");

  now += 300_001;
  await (control as unknown as { promoteWaitingAllocations(): Promise<void> })
    .promoteWaitingAllocations();
  await control.flush();
  expect(ensured).toEqual(["foreground", "saaa", "nightworker"]);
  expect(control.getAllocation((nightWorker.body as { id: string }).id)?.status).toBe("ready");

  const finalContextStill = await control.allocate(request("contextstill", 1_000));
  expect(finalContextStill.body).toMatchObject({ status: "waiting" });
  control.beginDrain();
  await control.flush();
  expect(control.getAllocation((finalContextStill.body as { id: string }).id)?.status)
    .toBe("released");
  expect(ensured).toEqual(["foreground", "saaa", "nightworker"]);
});

test("SAAA exclusively reserves a resident single-slot runtime before request execution", async () => {
  const residentRegistry: Registry = {
    nodes: [{
      id: "local-node",
      endpoint: "http://127.0.0.1",
      resources: { memoryTotalGB: 100, reservedMemoryGB: 16 },
    }],
    profiles: [],
    runtimes: [{
      id: "ornith",
      capability: ["llm.general"],
      protocol: "openai.chat-completions.v1",
      backend: "systemd",
      node: "local-node",
      policy: { class: "resident" },
      resources: {
        estimatedMemoryGB: 40,
        maxConcurrentAllocations: 1,
        maxConcurrentRequests: 1,
        maxQueuedRequests: 16,
        queueTimeoutMs: 120_000,
      },
      deployment: {
        service: "ornith.service",
        healthPort: 8080,
        endpoint: "http://127.0.0.1:8080",
      },
    }],
    routes: [
      {
        id: "llm-default",
        capabilities: ["llm.general"],
        explicitOnly: false,
        candidates: [{ runtime: "ornith", purpose: "primary" }],
      },
      {
        id: "llm-saaa",
        capabilities: ["llm.general"],
        explicitOnly: true,
        candidates: [{ runtime: "ornith", purpose: "primary" }],
      },
    ],
  };
  const runtimeProbe = probe("ornith", true);
  const backend = stubBackend(new Map([["ornith", runtimeProbe]]), { ensure: [], stop: [] });
  const observer = new Observer(residentRegistry, backend);
  await observer.tick();
  const control = new ControlPlane(residentRegistry, backend, observer, {
    pollIntervalMs: 1,
    providerSwitchHoldMs: 0,
  });
  const request = (route: string, client: string, priority: number) => ({
    requirements: [{ capability: "llm.general", route }],
    client,
    allowFallback: false,
    ttlSeconds: 600,
    deploymentPolicy: "existing-only" as const,
    priority,
    capacityPolicy: "wait" as const,
  });

  const ordinary = await control.allocate(request("llm-default", "openai-http", 3_000));
  expect(ordinary.body).toMatchObject({ status: "ready", priority: 3_000 });
  const ordinaryId = (ordinary.body as { id: string }).id;
  const ordinarySignal = control.getAllocationSignal(ordinaryId);

  const saaa = await control.allocate(request("llm-saaa", "saaa-desktop", 4_000));
  expect(ordinarySignal?.aborted).toBeTrue();
  expect(control.getAllocation(ordinaryId)).toMatchObject({
    status: "released",
    error: { code: "foreground_preempted" },
  });
  expect(saaa.body).toMatchObject({ status: "ready", priority: 4_000 });

  const blockedOrdinary = await control.allocate(request("llm-default", "openai-http", 3_000));
  expect(blockedOrdinary.body).toMatchObject({ status: "waiting", priority: 3_000 });
});

test("control plane bounds active allocations even when runtime capacity is unbounded", async () => {
  const { app } = await makeApp(true, false, { maxActiveAllocations: 1 });
  const create = () => app.request("/v1/allocations", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-default" }],
    }),
  });
  expect((await create()).status).toBe(200);
  const full = await create();
  expect(full.status).toBe(503);
  expect(await full.json()).toEqual({
    error: expect.objectContaining({ code: "allocation_capacity" }),
  });
});

test("allocation admission rejects a runtime reserved for artifact mutation", async () => {
  const { app } = await makeApp(true, false, {
    isRuntimeMutating: (runtimeId) => runtimeId === "qwen-worker",
  });
  const response = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-speed" }],
    }),
  });
  expect(response.status).toBe(409);
  expect(await response.json()).toEqual({
    error: expect.objectContaining({ code: "deployment_in_progress" }),
  });
});

test("OpenAI-compatible model catalog uses standard bearer auth and hides runtime details", async () => {
  const { app } = await makeApp(true, false, {}, {
    apiToken: agentApiToken,
    agentConnectionCatalog,
  });

  expect((await app.request("/v1/models")).status).toBe(401);
  const response = await app.request("/v1/models", { headers: agentHeaders() });
  expect(response.status).toBe(200);
  expect(await response.json()).toEqual({
    object: "list",
    data: [{ id: "test-model", object: "model", created: 0, owned_by: "larm" }],
  });
  expect(JSON.stringify(await (await app.request("/v1/models", { headers: agentHeaders() })).json()))
    .not.toContain("qwen-general");
});

test("standard Chat Completions needs only bearer and model and releases its internal allocation", async () => {
  const upstream: { url?: string; body?: unknown; allocationHeader?: string | null } = {};
  const events: ControlEvent[] = [];
  const { app, control } = await makeApp(true, false, {}, {
    apiToken: agentApiToken,
    agentConnectionCatalog,
    onEvent: (event) => events.push(event),
    gatewayFetch: async (input, init) => {
      upstream.url = input.toString();
      upstream.body = JSON.parse(new TextDecoder().decode(init?.body as Uint8Array)) as unknown;
      upstream.allocationHeader = new Headers(init?.headers).get("x-larm-allocation-id");
      return Response.json({
        id: "chatcmpl-direct",
        object: "chat.completion",
        created: 1,
        model: "test-model",
        choices: [{
          index: 0,
          message: { role: "assistant", content: "ok" },
          finish_reason: "stop",
        }],
      });
    },
  });
  const response = await app.request("/v1/chat/completions", {
    method: "POST",
    headers: agentHeaders({ "content-type": "application/json" }),
    body: JSON.stringify({
      model: "test-model",
      messages: [{ role: "user", content: "hello" }],
    }),
  });

  expect(response.status).toBe(200);
  expect(await response.json()).toEqual(expect.objectContaining({
    object: "chat.completion",
    model: "test-model",
  }));
  await Bun.sleep(0);
  expect(upstream.url).toBe("http://127.0.0.1:8080/v1/chat/completions");
  expect(upstream.body).toEqual({
    model: "test-model",
    messages: [{ role: "user", content: "hello" }],
  });
  expect(upstream.allocationHeader).toBeNull();
  expect(control.getActiveAllocationCount()).toBe(0);
  expect(events).toContainEqual(expect.objectContaining({
    name: "model_broker_prepare_completed",
    labels: expect.objectContaining({ model: "test-model", runtime: "qwen-general" }),
  }));
});

test("exclusive Chat Completions requires the separate management credential", async () => {
  let upstreamCalls = 0;
  const { app } = await makeApp(true, false, {}, {
    apiToken: agentApiToken,
    managementToken: "manage",
    agentConnectionCatalog,
    gatewayFetch: async () => {
      upstreamCalls += 1;
      return Response.json({
        id: "chatcmpl-exclusive",
        object: "chat.completion",
        created: 1,
        model: "test-model",
        choices: [{
          index: 0,
          message: { role: "assistant", content: "OK" },
          finish_reason: "stop",
        }],
      });
    },
  });
  const request = (managementToken?: string) => app.request("/v1/chat/completions", {
    method: "POST",
    headers: agentHeaders({
      "content-type": "application/json",
      "x-larm-exclusive-execution": "true",
      ...(managementToken ? { "x-larm-management-token": managementToken } : {}),
    }),
    body: JSON.stringify({
      model: "test-model",
      messages: [{ role: "user", content: "Reply with OK." }],
    }),
  });

  expect((await request()).status).toBe(403);
  expect(upstreamCalls).toBe(0);
  const accepted = await request("manage");
  expect(accepted.status).toBe(200);
  await accepted.arrayBuffer();
  expect(upstreamCalls).toBe(1);
});

test("broker replaces a shared expired lease while the old handle is still open", async () => {
  let now = Date.now();
  const { control } = await makeApp(true, false, { now: () => now });
  const broker = new ModelBroker(control, agentConnectionCatalog, { now: () => now, leaseTtlSeconds: 2 });
  const first = await broker.acquire("test-model", "openai.chat-completions.v1");
  now += 2_100;
  const next = await broker.acquire("test-model", "openai.chat-completions.v1");
  try {
    expect(next.allocationId).not.toBe(first.allocationId);
    expect(first.lifecycleSignal?.aborted).toBe(true);
    expect(next.lifecycleSignal?.aborted).toBe(false);
    await first.close();
    expect(control.getAllocation(next.allocationId)?.status).toBe("ready");
  } finally { await next.close(); await first.close(); }
});

test("allocation renewals update the effective startup deadline within its absolute limit", async () => {
  const started = Promise.withResolvers<void>();
  const resume = Promise.withResolvers<void>();
  const epoch = Date.now();
  let now = epoch;
  const { control } = await makeApp(true, false, {
    now: () => now, startupTimeoutMs: 5_000,
    withStartup: async (_runtime, _signal, work) => { started.resolve(); await resume.promise; return await work(); },
  });
  try {
    const result = await control.allocate({
      requirements: [{ capability: "llm.general", route: "llm-speed" }],
      allowFallback: false, ttlSeconds: 1, deploymentPolicy: "existing-only", priority: 0, capacityPolicy: "reject",
    });
    if (result.status !== 202) throw new Error("expected pending allocation");
    const { id, operationId } = result.body;
    await started.promise;
    expect(control.getOperation(operationId!)?.deadlineAt).toBe(new Date(epoch + 1_000).toISOString());
    expect(control.renewAllocation(id, 20).status).toBe(200);
    expect(control.getOperation(operationId!)?.deadlineAt).toBe(new Date(epoch + 5_000).toISOString());
    now += 700;
    expect(control.renewAllocation(id, 1).status).toBe(200);
    expect(control.getOperation(operationId!)?.deadlineAt).toBe(new Date(epoch + 1_700).toISOString());
    now += 1_001;
    resume.resolve();
    await control.flush();
    expect(control.getOperation(operationId!)?.status).toBe("timed_out");
  } finally { resume.resolve(); control.beginDrain(); await control.flush(); }
});

test("Qwen 3.8 requests disable implicit thinking and normalize named tool choice", async () => {
  let upstreamBody: Record<string, unknown> | undefined;
  const qwenRegistry = structuredClone(registry);
  qwenRegistry.runtimes[0]!.chatCompatibility = "qwen38-tool-choice-v1";
  const { app } = await makeApp(true, false, {}, {
    gatewayFetch: async (_input, init) => {
      upstreamBody = JSON.parse(new TextDecoder().decode(init?.body as Uint8Array)) as Record<string, unknown>;
      return Response.json({
        id: "chatcmpl-tool",
        object: "chat.completion",
        created: 1,
        model: "qwen3.8",
        choices: [{
          index: 0,
          message: {
            role: "assistant",
            content: null,
            tool_calls: [{
              id: "call-read",
              type: "function",
              function: { name: "read_context", arguments: "{}" },
            }],
          },
          finish_reason: "tool_calls",
        }],
      });
    },
  }, qwenRegistry);
  const allocation = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ requirements: [{ capability: "llm.general", route: "llm-default" }] }),
  });
  const allocationId = ((await allocation.json()) as { id: string }).id;
  const tools = ["read_context", "lookup_status"].map((name) => ({
    type: "function",
    function: { name, parameters: { type: "object", properties: {} } },
  }));
  const response = await app.request("/v1/chat/completions", {
    method: "POST",
    headers: { "content-type": "application/json", "x-larm-allocation-id": allocationId },
    body: JSON.stringify({
      model: "qwen3.8",
      messages: [{ role: "user", content: "Call read_context." }],
      tools,
      tool_choice: { type: "function", function: { name: "read_context" } },
    }),
  });
  expect(response.status).toBe(200);
  await response.arrayBuffer();
  expect(upstreamBody).toMatchObject({
    model: "qwen3.8",
    chat_template_kwargs: { enable_thinking: false },
    tool_choice: "required",
    "speculative.n_max": 0,
    tools: [{ function: { name: "read_context" } }],
  });
  expect((upstreamBody?.tools as unknown[])).toHaveLength(1);

  const exact = await app.request("/v1/chat/completions", {
    method: "POST",
    headers: { "content-type": "application/json", "x-larm-allocation-id": allocationId },
    body: JSON.stringify({
      model: "qwen3.8",
      messages: [{ role: "user", content: "Reply with just OK." }],
      temperature: 0,
    }),
  });
  expect(exact.status).toBe(200);
  expect(upstreamBody).not.toHaveProperty("grammar");
  expect(upstreamBody).not.toHaveProperty("speculative.n_max");
});

test("Qwen 3.8 preserves explicit reasoning controls and rejects unknown named tools", async () => {
  let upstreamBody: Record<string, unknown> | undefined;
  const qwenRegistry = structuredClone(registry);
  qwenRegistry.runtimes[0]!.chatCompatibility = "qwen38-tool-choice-v1";
  const { app } = await makeApp(true, false, {}, {
    gatewayFetch: async (_input, init) => {
      upstreamBody = JSON.parse(new TextDecoder().decode(init?.body as Uint8Array)) as Record<string, unknown>;
      return Response.json({ choices: [{ message: { role: "assistant", content: "OK" }, finish_reason: "stop" }] });
    },
  }, qwenRegistry);
  const allocation = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ requirements: [{ capability: "llm.general", route: "llm-default" }] }),
  });
  const allocationId = ((await allocation.json()) as { id: string }).id;
  const headers = { "content-type": "application/json", "x-larm-allocation-id": allocationId };
  const reasoned = await app.request("/v1/chat/completions", {
    method: "POST",
    headers,
    body: JSON.stringify({ model: "qwen3.8", messages: [], reasoning_effort: "medium" }),
  });
  expect(reasoned.status).toBe(200);
  expect(upstreamBody).not.toHaveProperty("chat_template_kwargs");

  const invalid = await app.request("/v1/chat/completions", {
    method: "POST",
    headers,
    body: JSON.stringify({
      model: "qwen3.8",
      messages: [],
      tools: [{ type: "function", function: { name: "declared" } }],
      tool_choice: { type: "function", function: { name: "missing" } },
    }),
  });
  expect(invalid.status).toBe(400);
  expect(await invalid.json()).toMatchObject({ error: { code: "invalid_tool_choice" } });
});

test("standard Chat Completions preserves JSON Schema and disables Bun's upstream idle timeout", async () => {
  let upstreamBody: unknown;
  let upstreamTimeout: number | boolean | undefined;
  const responseFormat = {
    type: "json_schema",
    json_schema: {
      name: "procedure",
      strict: true,
      schema: {
        type: "object",
        required: ["steps"],
        properties: {
          steps: { type: "array", items: { type: "string" } },
        },
      },
    },
  };
  const { app } = await makeApp(true, false, {}, {
    apiToken: agentApiToken,
    agentConnectionCatalog,
    gatewayFetch: async (_input, init) => {
      upstreamBody = JSON.parse(new TextDecoder().decode(init?.body as Uint8Array)) as unknown;
      upstreamTimeout = init?.timeout;
      return Response.json({
        id: "chatcmpl-schema",
        object: "chat.completion",
        created: 1,
        model: "test-model",
        choices: [{
          index: 0,
          message: { role: "assistant", content: '{"steps":["done"]}' },
          finish_reason: "stop",
        }],
      });
    },
  });
  const request = {
    model: "test-model",
    messages: [{ role: "user", content: "return a procedure" }],
    max_tokens: 4_000,
    response_format: responseFormat,
  };

  const response = await app.request("/v1/chat/completions", {
    method: "POST",
    headers: agentHeaders({ "content-type": "application/json" }),
    body: JSON.stringify(request),
  });

  expect(response.status).toBe(200);
  expect(upstreamBody).toEqual(request);
  expect(upstreamTimeout).toBeFalse();
});

test("standard Chat Completions streams SSE and single-flights preferred model startup", async () => {
  const upstream = [
    'data: {"id":"chatcmpl-direct","object":"chat.completion.chunk","created":1,"model":"internal-worker.gguf","choices":[{"index":0,"delta":{"role":"assistant","content":null},"finish_reason":null}]}\n\n',
    'data: {"id":"chatcmpl-direct","object":"chat.completion.chunk","created":2,"model":"internal-worker.gguf","choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":null}]}\n\n',
    'data: {"id":"chatcmpl-direct","object":"chat.completion.chunk","created":2,"model":"internal-worker.gguf","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n',
    "data: [DONE]\n\n",
  ].join("");
  const expected = [
    'data: {"id":"chatcmpl-direct","object":"chat.completion.chunk","created":1,"model":"speed-model","choices":[{"index":0,"delta":{"role":"assistant","content":null},"finish_reason":null}]}\n\n',
    'data: {"id":"chatcmpl-direct","object":"chat.completion.chunk","created":1,"model":"speed-model","choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":null}]}\n\n',
    'data: {"id":"chatcmpl-direct","object":"chat.completion.chunk","created":1,"model":"speed-model","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n',
    "data: [DONE]\n\n",
  ].join("");
  const { app, control, log } = await makeApp(true, false, {}, {
    apiToken: agentApiToken,
    agentConnectionCatalog: explicitAgentConnectionCatalog,
    gatewayFetch: async () => new Response(upstream, {
      headers: { "content-type": "text/event-stream; charset=utf-8" },
    }),
  });
  const invoke = () => app.request("/v1/chat/completions", {
    method: "POST",
    headers: agentHeaders({ "content-type": "application/json" }),
    body: JSON.stringify({
      model: "speed-model",
      messages: [{ role: "user", content: "hello" }],
      stream: true,
    }),
  });

  const firstPending = invoke();
  const secondPending = invoke();
  const first = await firstPending;
  expect(first.headers.get("content-type")).toBe("text/event-stream; charset=utf-8");
  expect(await first.text()).toBe(expected);
  const second = await secondPending;
  expect(await second.text()).toBe(expected);
  await Bun.sleep(0);
  expect(log.ensure).toEqual(["qwen-worker"]);
  expect(control.getActiveAllocationCount()).toBe(0);
});

test("standard Chat Completions rejects personal-state attempt headers without an explicit allocation", async () => {
  let contacted = false;
  const { app, control } = await makeApp(true, false, {}, {
    apiToken: agentApiToken,
    agentConnectionCatalog,
    gatewayFetch: async () => {
      contacted = true;
      return Response.json({ unexpected: true });
    },
  });
  const response = await app.request("/v1/chat/completions", {
    method: "POST",
    headers: agentHeaders({
      "content-type": "application/json",
      "x-larm-attempt-id": "attempt-standard-1",
    }),
    body: JSON.stringify({
      model: "test-model",
      messages: [{ role: "user", content: "hello" }],
    }),
  });

  expect(response.status).toBe(400);
  expect(await response.json()).toEqual({
    error: {
      code: "allocation_required",
      message: "generation attempts require an explicit allocation or claimed provider",
    },
  });
  expect(contacted).toBeFalse();
  expect(control.getActiveAllocationCount()).toBe(0);
});

test("standard Chat Completions rejects an empty context-view header before provider contact", async () => {
  let contacted = false;
  const { app, control } = await makeApp(true, false, {}, {
    apiToken: agentApiToken,
    agentConnectionCatalog,
    gatewayFetch: async () => {
      contacted = true;
      return Response.json({ unexpected: true });
    },
  });
  const response = await app.request("/v1/chat/completions", {
    method: "POST",
    headers: agentHeaders({
      "content-type": "application/json",
      "x-larm-context-view-id": "",
    }),
    body: JSON.stringify({ model: "test-model", messages: [] }),
  });

  expect(response.status).toBe(400);
  expect(await response.json()).toEqual({
    error: { code: "context_request_invalid", message: "x-larm-context-view-id is invalid" },
  });
  expect(contacted).toBeFalse();
  expect(control.getActiveAllocationCount()).toBe(0);
});

test("standard Chat Completions rejects unknown models before allocation or upstream contact", async () => {
  let contacted = false;
  const { app, control } = await makeApp(true, false, {}, {
    apiToken: agentApiToken,
    agentConnectionCatalog,
    gatewayFetch: async () => {
      contacted = true;
      return Response.json({ unexpected: true });
    },
  });
  const response = await app.request("/v1/chat/completions", {
    method: "POST",
    headers: agentHeaders({ "content-type": "application/json" }),
    body: JSON.stringify({ model: "missing", messages: [] }),
  });
  expect(response.status).toBe(404);
  expect(await response.json()).toEqual({
    error: {
      message: "model missing is not available",
      type: "invalid_request_error",
      param: "model",
      code: "model_not_found",
    },
  });
  expect(contacted).toBeFalse();
  expect(control.getActiveAllocationCount()).toBe(0);
});

test("standard Chat Completions normalizes the internal JSON model name", async () => {
  const { app, control } = await makeApp(true, false, {}, {
    apiToken: agentApiToken,
    agentConnectionCatalog,
    gatewayFetch: async () => Response.json({
      id: "chatcmpl-drift",
      object: "chat.completion",
      created: 1,
      model: "internal-runtime-name",
      choices: [{
        index: 0,
        message: { role: "assistant", content: "must not escape" },
        finish_reason: "stop",
      }],
    }),
  });
  const response = await app.request("/v1/chat/completions", {
    method: "POST",
    headers: agentHeaders({ "content-type": "application/json" }),
    body: JSON.stringify({
      model: "test-model",
      messages: [{ role: "user", content: "hello" }],
    }),
  });

  expect(response.status).toBe(200);
  expect(await response.json()).toEqual({
    id: "chatcmpl-drift",
    object: "chat.completion",
    created: 1,
    model: "test-model",
    choices: [{
      index: 0,
      message: { role: "assistant", content: "must not escape" },
      finish_reason: "stop",
    }],
  });
  expect(control.getActiveAllocationCount()).toBe(0);
});

test("standard Chat Completions cancels an unreferenced cold start without leaking an allocation", async () => {
  const probes = new Map<string, RuntimeHealth>([
    ["qwen-general", probe("qwen-general", true)],
    ["qwen-worker", probe("qwen-worker", false)],
  ]);
  let ensureStarted!: () => void;
  const started = new Promise<void>((resolve) => {
    ensureStarted = resolve;
  });
  let startupCancelled = false;
  const backend: RuntimeBackend = {
    list: async () => [...probes.values()],
    health: async (id) => probes.get(id) ?? probe(id, false),
    ensure: async (_runtime, signal) => {
      ensureStarted();
      await new Promise<void>((_resolve, reject) => {
        const cancel = () => {
          startupCancelled = true;
          reject(signal?.reason ?? new Error("cancelled"));
        };
        if (signal?.aborted) cancel();
        else signal?.addEventListener("abort", cancel, { once: true });
      });
      throw new Error("unreachable");
    },
    stop: async () => undefined,
  };
  const observer = new Observer(registry, backend);
  await observer.tick();
  const control = new ControlPlane(registry, backend, observer, {
    idleTtlMs: 0,
    random: () => "cancelled",
    onRouteShadowComparison: () => undefined,
  });
  const app = createApp({
    registry,
    getState: () => observer.getState(),
    control,
    apiToken: agentApiToken,
    agentConnectionCatalog: explicitAgentConnectionCatalog,
    connectionPollIntervalMs: 1,
  });
  const abort = new AbortController();
  const pending = app.request("/v1/chat/completions", {
    method: "POST",
    headers: agentHeaders({ "content-type": "application/json" }),
    body: JSON.stringify({
      model: "speed-model",
      messages: [{ role: "user", content: "hello" }],
      stream: true,
    }),
    signal: abort.signal,
  });

  await started;
  abort.abort(new Error("client disconnected"));
  expect((await pending).status).toBe(400);
  await control.flush();
  expect(startupCancelled).toBeTrue();
  expect(control.getActiveAllocationCount()).toBe(0);
});

test("HTTP gateway streams OpenAI-compatible SSE in the requested format", async () => {
  const upstreamRequest: { accept?: string; body?: unknown } = {};
  const encoder = new TextEncoder();
  const expected = [
    'data: {"id":"chatcmpl-gateway","object":"chat.completion.chunk","created":1,"model":"local","choices":[{"index":0,"delta":{"content":"hel"},"finish_reason":null}]}\n\n',
    'data: {"id":"chatcmpl-gateway","object":"chat.completion.chunk","created":1,"model":"local","choices":[{"index":0,"delta":{"content":"lo"},"finish_reason":null}]}\n\n',
    'data: {"id":"chatcmpl-gateway","object":"chat.completion.chunk","created":1,"model":"local","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n',
    "data: [DONE]\n\n",
  ];
  const { app } = await makeApp(true, false, {}, {
    gatewayFetch: async (_input, init) => {
      upstreamRequest.accept = new Headers(init?.headers).get("accept") ?? undefined;
      upstreamRequest.body = JSON.parse(new TextDecoder().decode(init?.body as Uint8Array)) as unknown;
      return new Response(new ReadableStream<Uint8Array>({
        start(controller) {
          for (const event of expected) controller.enqueue(encoder.encode(event));
          controller.close();
        },
      }), {
        headers: { "content-type": "text/event-stream; charset=utf-8" },
      });
    },
  });
  const created = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-default" }],
    }),
  });
  const allocationId = ((await created.json()) as { id: string }).id;
  const response = await app.request("/v1/chat/completions", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "x-larm-allocation-id": allocationId,
    },
    body: JSON.stringify({
      model: "local",
      stream: true,
      messages: [{ role: "user", content: "secret prompt" }],
    }),
  });

  expect(response.status).toBe(200);
  expect(response.headers.get("content-type")).toBe("text/event-stream; charset=utf-8");
  expect(response.headers.get("cache-control")).toBe("no-cache, no-transform");
  expect(response.headers.get("x-accel-buffering")).toBe("no");
  expect(upstreamRequest.accept).toBe("text/event-stream");
  expect(upstreamRequest.body).toEqual({
    model: "local",
    stream: true,
    messages: [{ role: "user", content: "secret prompt" }],
  });
  expect(await response.text()).toBe(expected.join(""));
});

test("HTTP gateway fails an incomplete SSE EOF instead of recording success", async () => {
  const events: ControlEvent[] = [];
  const { app } = await makeApp(true, false, {}, {
    onEvent: (event) => events.push(event),
    gatewayFetch: async () => new Response(
      'data: {"id":"chatcmpl-partial","object":"chat.completion.chunk","created":1,"model":"local","choices":[{"index":0,"delta":{"content":"partial"},"finish_reason":null}]}\n\n',
      { headers: { "content-type": "text/event-stream" } },
    ),
  });
  const created = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-default" }],
    }),
  });
  const allocationId = ((await created.json()) as { id: string }).id;
  const response = await app.request("/v1/chat/completions", {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "x-larm-allocation-id": allocationId,
    },
    body: JSON.stringify({ model: "local", messages: [], stream: true }),
  });

  expect(response.status).toBe(200);
  await expect(response.text()).rejects.toThrow("missing_done");
  expect(events).toContainEqual(expect.objectContaining({
    name: "gateway_stream_protocol_error",
    labels: expect.objectContaining({ reason: "missing_done" }),
  }));
  expect(events).not.toContainEqual(expect.objectContaining({
    name: "gateway_stream_terminal_verified",
  }));
});

test("HTTP gateway rejects a successful non-SSE upstream response to a streaming chat", async () => {
  const { app } = await makeApp(true, false, {}, {
    gatewayFetch: async () => Response.json({ unexpected: true }),
  });
  const created = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-default" }],
    }),
  });
  const allocationId = ((await created.json()) as { id: string }).id;
  const response = await app.request("/v1/chat/completions", {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "x-larm-allocation-id": allocationId,
    },
    body: JSON.stringify({ model: "local", messages: [], stream: true }),
  });

  expect(response.status).toBe(502);
  expect(await response.json()).toEqual({
    error: {
      code: "upstream_response_format_mismatch",
      message: "upstream did not return text/event-stream for a streaming chat request",
    },
  });
});

test("HTTP gateway preserves an upstream JSON error for a streaming chat request", async () => {
  const { app } = await makeApp(true, false, {}, {
    gatewayFetch: async () => Response.json({
      error: { code: "provider_busy", message: "try later" },
    }, {
      status: 429,
      headers: { "retry-after": "2" },
    }),
  });
  const created = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-default" }],
    }),
  });
  const allocationId = ((await created.json()) as { id: string }).id;
  const response = await app.request("/v1/chat/completions", {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "x-larm-allocation-id": allocationId,
    },
    body: JSON.stringify({ model: "local", messages: [], stream: true }),
  });

  expect(response.status).toBe(429);
  expect(response.headers.get("content-type")).toStartWith("application/json");
  expect(response.headers.get("retry-after")).toBe("2");
  expect(await response.json()).toEqual({
    error: { code: "provider_busy", message: "try later" },
  });
});

test("full-required inference audit captures the exact gateway request and response", async () => {
  let started: InferenceAuditStart | undefined;
  let finished: InferenceAuditFinish | undefined;
  const responseChunks: Uint8Array[] = [];
  const { app } = await makeApp(true, false, {
    getCatalogRevision: () => "allocation-revision",
  }, {
    random: () => "audited",
    getConfigRevision: () => "newer-revision",
    inferenceAuditMode: "full-required",
    inferenceAuditRecorder: {
      begin: async (input) => {
        started = input;
        return {
          captureResponse: (chunk) => responseChunks.push(chunk.slice()),
          finalize: async (input) => {
            finished = input;
          },
        };
      },
    },
    gatewayFetch: async () => new Response('{"ok":true}', {
      headers: { "content-type": "application/json" },
    }),
  });
  const created = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-default" }],
    }),
  });
  const allocationId = ((await created.json()) as { id: string }).id;
  const body = '{"model":"local","messages":[{"role":"user","content":"exact secret"}]}';
  const response = await app.request("/v1/chat/completions", {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "x-larm-allocation-id": allocationId,
    },
    body,
  });
  expect(await response.text()).toBe('{"ok":true}');
  expect(new TextDecoder().decode(started?.requestBody)).toBe(body);
  expect(started).toMatchObject({
    requestId: "req_audited",
    allocationId,
    capability: "llm.general",
    route: "llm-default",
    runtime: "qwen-general",
    configRevision: "allocation-revision",
  });
  expect(new TextDecoder().decode(Buffer.concat(responseChunks))).toBe('{"ok":true}');
  expect(finished).toEqual({ outcome: "http_200", upstreamStatus: 200 });
});

test("response audit capture failure does not interrupt the client stream", async () => {
  const events: ControlEvent[] = [];
  let markedFailed = false;
  let finished: InferenceAuditFinish | undefined;
  const { app } = await makeApp(true, false, {}, {
    random: () => "capture-failure",
    onEvent: (event) => events.push(event),
    inferenceAuditMode: "full-required",
    inferenceAuditRecorder: {
      begin: async () => ({
        captureResponse: () => {
          throw new Error("audit buffer unavailable");
        },
        markResponseCaptureFailed: () => {
          markedFailed = true;
        },
        finalize: async (input) => {
          finished = input;
        },
      }),
    },
    gatewayFetch: async () => new Response("complete response", {
      headers: { "content-type": "text/plain" },
    }),
  });
  const created = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-default" }],
    }),
  });
  const allocationId = ((await created.json()) as { id: string }).id;
  const response = await app.request("/v1/chat/completions", {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "x-larm-allocation-id": allocationId,
    },
    body: '{"model":"local","messages":[]}',
  });

  expect(response.status).toBe(200);
  expect(await response.text()).toBe("complete response");
  expect(markedFailed).toBe(true);
  expect(finished).toEqual({ outcome: "http_200", upstreamStatus: 200 });
  expect(events).toContainEqual({
    name: "inference_audit_capture_failed",
    labels: { request: "req_capture-failure", phase: "response" },
  });
});

test("metadata audit mode emits lifecycle events without requiring payload storage", async () => {
  const events: ControlEvent[] = [];
  const { app } = await makeApp(true, false, {}, {
    random: () => "metadata-audit",
    onEvent: (event) => events.push(event),
    inferenceAuditMode: "metadata",
    gatewayFetch: async () => Response.json({ ok: true }),
  });
  const created = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-default" }],
    }),
  });
  const allocationId = ((await created.json()) as { id: string }).id;
  const response = await app.request("/v1/chat/completions", {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "x-larm-allocation-id": allocationId,
    },
    body: '{"model":"local","messages":[]}',
  });

  expect(response.status).toBe(200);
  expect(await response.json()).toEqual({ ok: true });
  expect(events).toContainEqual({
    name: "inference_audit_started",
    labels: { request: "req_metadata-audit", mode: "metadata" },
  });
  expect(events).toContainEqual({
    name: "inference_audit_completed",
    labels: { request: "req_metadata-audit", outcome: "http_200" },
  });
});

test("full-required inference audit fails closed before contacting the provider", async () => {
  let contacted = false;
  const { app } = await makeApp(true, false, {}, {
    inferenceAuditMode: "full-required",
    inferenceAuditRecorder: {
      begin: async () => {
        throw new Error("disk unavailable");
      },
    },
    gatewayFetch: async () => {
      contacted = true;
      return Response.json({ unexpected: true });
    },
  });
  const created = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-default" }],
    }),
  });
  const allocationId = ((await created.json()) as { id: string }).id;
  const response = await app.request("/v1/chat/completions", {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "x-larm-allocation-id": allocationId,
    },
    body: '{"model":"local","messages":[]}',
  });
  expect(response.status).toBe(503);
  expect(await response.json()).toEqual({
    error: expect.objectContaining({ code: "inference_audit_unavailable" }),
  });
  expect(contacted).toBe(false);
});

test("upstream transport timeouts are reported separately from provider unavailability", async () => {
  const events: ControlEvent[] = [];
  const transportTimeout = new Error("The operation timed out") as Error & { code: string };
  transportTimeout.name = "AbortError";
  transportTimeout.code = "ABORT_ERR";
  const { app, control } = await makeApp(true, false, {}, {
    apiToken: agentApiToken,
    agentConnectionCatalog,
    onEvent: (event) => events.push(event),
    gatewayFetch: async () => {
      throw new Error("fetch failed", { cause: transportTimeout });
    },
  });

  const response = await app.request("/v1/chat/completions", {
    method: "POST",
    headers: agentHeaders({ "content-type": "application/json" }),
    body: JSON.stringify({ model: "test-model", messages: [] }),
  });

  expect(response.status).toBe(504);
  expect(await response.json()).toEqual({
    error: expect.objectContaining({ code: "upstream_transport_timeout" }),
  });
  expect(events).toContainEqual({
    name: "gateway_upstream_fetch_failed",
    labels: expect.objectContaining({ reason: "timeout", runtime: "qwen-general" }),
  });
  expect(control.getActiveAllocationCount()).toBe(0);
});

test("gateway timeout cancels full-required audit materialization", async () => {
  let contacted = false;
  const tracker = new RequestTracker();
  const { app } = await makeApp(true, false, {}, {
    gatewayTimeoutMs: 5,
    requestTracker: tracker,
    inferenceAuditMode: "full-required",
    inferenceAuditRecorder: {
      begin: async (input) => await new Promise((resolve, reject) => {
        const rejectAbort = () => reject(input.signal?.reason ?? new Error("aborted"));
        if (input.signal?.aborted) rejectAbort();
        else input.signal?.addEventListener("abort", rejectAbort, { once: true });
      }),
    },
    gatewayFetch: async () => {
      contacted = true;
      return Response.json({ unexpected: true });
    },
  });
  const created = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-default" }],
    }),
  });
  const allocationId = ((await created.json()) as { id: string }).id;
  const response = await app.request("/v1/chat/completions", {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "x-larm-allocation-id": allocationId,
    },
    body: '{"model":"local","messages":[]}',
  });
  expect(response.status).toBe(504);
  expect(await response.json()).toEqual({
    error: expect.objectContaining({ code: "gateway_timeout" }),
  });
  expect(contacted).toBe(false);
  expect(tracker.count()).toBe(0);
});

test("v1 API enforces bearer auth when configured", async () => {
  const { app } = await makeApp(true, false, {}, { apiToken: "secret" });
  const body = JSON.stringify({
    requirements: [{ capability: "llm.general", route: "llm-default" }],
  });
  expect((await app.request("/v1/allocations", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body,
  })).status).toBe(401);
  expect((await app.request("/v1/allocations", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      authorization: "Bearer secret",
    },
    body,
  })).status).toBe(200);
  expect((await app.request("/state")).status).toBe(401);
  expect((await app.request("/health")).status).toBe(200);
});

test("health and chat stay not-ready until the listener lifecycle is verified", async () => {
  let state: import("./gateway-lifecycle").GatewayReadiness = {
    state: "starting",
    ready: false,
    changedAt: "2026-09-20T00:00:00.000Z",
    reason: "process_starting",
  };
  const { app } = await makeApp(true, false, {}, {
    getGatewayReadiness: () => state,
    startupProbeToken: "startup-probe-test-token",
  });
  const health = await app.request("/health");
  expect(health.status).toBe(503);
  expect(await health.json()).toMatchObject({
    status: "starting",
    ready: false,
    readiness: { reason: "process_starting" },
  });
  expect((await app.request("/ready")).status).toBe(503);
  const chat = await app.request("/v1/chat/completions", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: "{}",
  });
  expect(chat.status).toBe(503);
  expect(await chat.json()).toEqual({
    error: { code: "gateway_not_ready", message: "LARM Gateway is not ready" },
  });

  state = {
    state: "verifying",
    ready: false,
    changedAt: "2026-09-20T00:00:00.500Z",
    reason: "listener_bound",
  };
  expect((await app.request("/v1/chat/completions", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: "{}",
  })).status).toBe(503);
  expect((await app.request("/v1/chat/completions", {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "x-larm-startup-probe": "startup-probe-test-token",
    },
    body: "{}",
  })).status).toBe(400);

  state = {
    state: "ready",
    ready: true,
    changedAt: "2026-09-20T00:00:01.000Z",
    reason: "listener_verified",
  };
  expect((await app.request("/health")).status).toBe(200);
  expect((await app.request("/ready")).status).toBe(200);
});

test("E2E: the real TCP listener never publishes ready before chat works and survives rebind", async () => {
  const token = "e2e-api-token";
  const chatBody = JSON.stringify({
    model: "test-model",
    messages: [{ role: "user", content: "Reply with OK." }],
    max_tokens: 8,
    temperature: 0,
  });
  const makeGeneration = async (port: number) => {
    const lifecycle = new GatewayLifecycle({
      bootEpoch: `epoch-e2e-${port}`,
      configRevision: "revision-e2e",
    });
    const startupProbeToken = crypto.randomUUID();
    const { app } = await makeApp(true, false, {}, {
      apiToken: token,
      agentConnectionCatalog,
      getGatewayReadiness: () => lifecycle.snapshot(),
      startupProbeToken,
      gatewayFetch: async () => Response.json({
        id: "chatcmpl-e2e",
        object: "chat.completion",
        created: 1,
        model: "test-model",
        choices: [{
          index: 0,
          message: { role: "assistant", content: "OK" },
          finish_reason: "stop",
        }],
      }),
    });
    const server = Bun.serve({ hostname: "127.0.0.1", port, fetch: app.fetch });
    const baseUrl = `http://127.0.0.1:${server.port}`;
    lifecycle.listenerBound(baseUrl);
    return { lifecycle, startupProbeToken, server, baseUrl };
  };
  const requestChat = (baseUrl: string) => fetch(`${baseUrl}/v1/chat/completions`, {
    method: "POST",
    headers: {
      authorization: `Bearer ${token}`,
      "content-type": "application/json",
    },
    body: chatBody,
  });

  let generation = await makeGeneration(0);
  expect((await fetch(`${generation.baseUrl}/health`)).status).toBe(503);
  expect((await requestChat(generation.baseUrl)).status).toBe(503);
  await verifyGatewayStartup({
    baseUrl: generation.baseUrl,
    apiToken: token,
    model: "test-model",
    startupProbeToken: generation.startupProbeToken,
    timeoutMs: 5_000,
  });
  generation.lifecycle.listenerVerified();
  expect((await fetch(`${generation.baseUrl}/health`)).status).toBe(200);

  for (let index = 0; index < 100; index += 1) {
    const response = await requestChat(generation.baseUrl);
    expect(response.status).toBe(200);
    await response.body?.cancel();
  }

  const reboundPort = generation.server.port;
  if (reboundPort === undefined) throw new Error("E2E listener did not expose its bound port");
  generation.lifecycle.beginDrain("e2e_restart");
  expect((await fetch(`${generation.baseUrl}/health`)).status).toBe(503);
  expect((await requestChat(generation.baseUrl)).status).toBe(503);
  generation.server.stop(true);

  generation = await makeGeneration(reboundPort);
  expect((await fetch(`${generation.baseUrl}/health`)).status).toBe(503);
  await verifyGatewayStartup({
    baseUrl: generation.baseUrl,
    apiToken: token,
    model: "test-model",
    startupProbeToken: generation.startupProbeToken,
    timeoutMs: 5_000,
  });
  generation.lifecycle.listenerVerified();
  expect((await fetch(`${generation.baseUrl}/health`)).status).toBe(200);
  expect((await requestChat(generation.baseUrl)).status).toBe(200);
  generation.lifecycle.beginDrain("e2e_complete");
  generation.server.stop(true);
});

test("gateway rejects oversized requests before contacting upstream", async () => {
  let contacted = false;
  const { app } = await makeApp(true, false, {}, {
    gatewayMaxBodyBytes: 8,
    gatewayFetch: async () => {
      contacted = true;
      return new Response("unexpected");
    },
  });
  const created = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-default" }],
    }),
  });
  const allocationId = ((await created.json()) as { id: string }).id;
  const response = await app.request("/v1/chat/completions", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "x-larm-allocation-id": allocationId,
    },
    body: "123456789",
  });
  expect(response.status).toBe(413);
  expect(contacted).toBe(false);
});

test("control API rejects oversized JSON before schema processing", async () => {
  const { app } = await makeApp(true, false, {}, { controlMaxBodyBytes: 32 });
  const response = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ payload: "x".repeat(64) }),
  });
  expect(response.status).toBe(413);
  expect(await response.json()).toEqual({
    error: expect.objectContaining({ code: "body_too_large" }),
  });
});

test("gateway timeout releases request tracking even when fetch ignores abort", async () => {
  const tracker = new RequestTracker();
  const events: ControlEvent[] = [];
  const { app } = await makeApp(true, false, {}, {
    requestTracker: tracker,
    gatewayTimeoutMs: 5,
    onEvent: (event) => events.push(event),
    gatewayFetch: async () => await new Promise<Response>(() => undefined),
  });
  const created = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-default" }],
    }),
  });
  const allocationId = ((await created.json()) as { id: string }).id;
  const response = await app.request("/v1/chat/completions", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "x-larm-allocation-id": allocationId,
    },
    body: "{}",
  });
  expect(response.status).toBe(504);
  expect(tracker.count()).toBe(0);
  expect(events.at(-1)?.labels?.outcome).toBe("timeout");
});

test("gateway timeout terminates a stalled upstream response stream", async () => {
  const tracker = new RequestTracker();
  const events: ControlEvent[] = [];
  const { app } = await makeApp(true, false, {}, {
    requestTracker: tracker,
    gatewayTimeoutMs: 5,
    onEvent: (event) => events.push(event),
    gatewayFetch: async () => new Response(new ReadableStream({
      pull: async () => await new Promise<void>(() => undefined),
    }), {
      headers: { "content-type": "application/octet-stream" },
    }),
  });
  const created = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-default" }],
    }),
  });
  const allocationId = ((await created.json()) as { id: string }).id;
  const response = await app.request("/v1/chat/completions", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "x-larm-allocation-id": allocationId,
    },
    body: "{}",
  });
  expect(response.status).toBe(200);
  await expect(response.text()).rejects.toThrow("gateway timeout");
  expect(tracker.count()).toBe(0);
  expect(events.at(-1)?.labels?.outcome).toBe("timeout");
});

test("gateway timeout releases an unread upstream response stream", async () => {
  const tracker = new RequestTracker();
  const { app } = await makeApp(true, false, {}, {
    requestTracker: tracker,
    gatewayTimeoutMs: 5,
    gatewayFetch: async () => new Response(new ReadableStream({ start() {} }), {
      headers: { "content-type": "application/octet-stream" },
    }),
  });
  const created = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-default" }],
    }),
  });
  const allocationId = ((await created.json()) as { id: string }).id;
  const response = await app.request("/v1/chat/completions", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "x-larm-allocation-id": allocationId,
    },
    body: "{}",
  });
  expect(response.status).toBe(200);
  await Bun.sleep(10);
  expect(tracker.count()).toBe(0);
  await expect(response.text()).rejects.toThrow("gateway timeout");
});

test("allocation release cancels both active and queued gateway requests", async () => {
  let markStarted: (() => void) | undefined;
  const started = new Promise<void>((resolve) => {
    markStarted = resolve;
  });
  const { app } = await makeApp(true, false, {}, {
    gatewayFetch: async (_input, init) => {
      markStarted?.();
      return await new Promise<Response>((_resolve, reject) => {
        const signal = init?.signal;
        const cancel = () => reject(signal?.reason ?? new Error("cancelled"));
        if (signal?.aborted) cancel();
        else signal?.addEventListener("abort", cancel, { once: true });
      });
    },
  });
  const created = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-default" }],
    }),
  });
  const allocationId = ((await created.json()) as { id: string }).id;
  const invoke = () => app.request("/v1/chat/completions", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "x-larm-allocation-id": allocationId,
    },
    body: "{}",
  });
  const active = invoke();
  await started;
  const queued = invoke();
  await Bun.sleep(1);
  expect((await app.request(`/v1/allocations/${allocationId}`, { method: "DELETE" })).status)
    .toBe(200);
  const responses = await Promise.all([active, queued]);
  expect(responses.map((response) => response.status)).toEqual([409, 409]);
  for (const response of responses) {
    expect(await response.json()).toEqual({
      error: expect.objectContaining({ code: "allocation_not_ready" }),
    });
  }
});

test("allocation resolve fails closed when its fixed runtime is no longer live", async () => {
  const { app, observer, probes } = await makeApp(true);
  const created = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-default" }],
    }),
  });
  const allocationId = ((await created.json()) as { id: string }).id;
  probes.set("qwen-general", probe("qwen-general", false));
  await observer.tick();
  const resolved = await app.request(`/v1/allocations/${allocationId}/resolve`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ capability: "llm.general" }),
  });
  expect(resolved.status).toBe(503);
  expect(await resolved.json()).toEqual({
    error: expect.objectContaining({ code: "runtime_not_ready" }),
  });
});

test("generated identifiers remain unique when an injected random source repeats", async () => {
  const { app } = await makeApp(true);
  const allocate = async () => {
    const response = await app.request("/v1/allocations", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        requirements: [{ capability: "llm.general", route: "llm-default" }],
      }),
    });
    return (await response.json()) as { id: string };
  };
  const first = await allocate();
  const second = await allocate();
  expect(first.id).not.toBe(second.id);
});

test("allocation creation is idempotent and rejects key reuse with a different request", async () => {
  const { app } = await makeApp(true);
  const create = (route: string) => app.request("/v1/allocations", {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "idempotency-key": "ambient-turn-1",
    },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route }],
    }),
  });
  const responses = await Promise.all([create("llm-default"), create("llm-default")]);
  const bodies = await Promise.all(
    responses.map((response) => response.json() as Promise<{ id: string; bootEpoch: string }>),
  );
  expect(bodies[1]?.id).toBe(bodies[0]?.id);
  expect(responses.filter((response) =>
    response.headers.get("x-larm-idempotent-replay") === "true"
  )).toHaveLength(1);
  expect(bodies[0]?.bootEpoch).toBe("epoch-local");
  const conflict = await create("llm-speed");
  expect(conflict.status).toBe(409);
  expect(await conflict.json()).toEqual({
    error: expect.objectContaining({ code: "idempotency_conflict" }),
  });
});

test("allocation idempotency normalizes requirement order", async () => {
  const { app } = await makeApp(true);
  const create = (requirements: { capability: string; route: string }[]) =>
    app.request("/v1/allocations", {
      method: "POST",
      headers: {
        "content-type": "application/json",
        "idempotency-key": "ambient-multi-capability",
      },
      body: JSON.stringify({ requirements }),
    });
  const requirements = [
    { capability: "llm.general", route: "llm-default" },
    { capability: "llm.reasoning", route: "llm-default" },
  ];
  const first = await create(requirements);
  const second = await create([...requirements].reverse());
  const firstBody = (await first.json()) as { id: string };
  const secondBody = (await second.json()) as { id: string };
  expect(second.status).toBe(200);
  expect(second.headers.get("x-larm-idempotent-replay")).toBe("true");
  expect(secondBody.id).toBe(firstBody.id);
});

test("idempotency capacity fails closed without evicting live results", async () => {
  const { app } = await makeApp(true, false, {}, { idempotencyLimit: 1 });
  const create = (key: string) => app.request("/v1/allocations", {
    method: "POST",
    headers: { "content-type": "application/json", "idempotency-key": key },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-default" }],
    }),
  });
  const first = await create("capacity-one");
  const firstBody = (await first.json()) as { id: string };
  const full = await create("capacity-two");
  expect(full.status).toBe(503);
  expect(await full.json()).toEqual({
    error: expect.objectContaining({ code: "idempotency_capacity" }),
  });
  const replay = await create("capacity-one");
  expect(replay.status).toBe(200);
  expect(replay.headers.get("x-larm-idempotent-replay")).toBe("true");
  expect((await replay.json() as { id: string }).id).toBe(firstBody.id);
});

test("gateway and idempotency headers reject malformed identifiers", async () => {
  const { app } = await makeApp(true);
  const emptyKey = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "content-type": "application/json", "idempotency-key": "" },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-default" }],
    }),
  });
  expect(emptyKey.status).toBe(400);

  const invalidAllocation = await app.request("/v1/chat/completions", {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "x-larm-allocation-id": "alloc_epoch-local_bad:identifier",
    },
    body: "{}",
  });
  expect(invalidAllocation.status).toBe(400);

  const invalidCapability = await app.request("/v1/chat/completions", {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "x-larm-allocation-id": "alloc_epoch-local_missing",
      "x-larm-capability": "llm/general",
    },
    body: "{}",
  });
  expect(invalidCapability.status).toBe(400);
});

test("control API rejects invalid UTF-8 JSON", async () => {
  const { app } = await makeApp(true);
  const response = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: new Uint8Array([0xff]),
  });
  expect(response.status).toBe(400);
  expect(await response.json()).toEqual({
    error: expect.objectContaining({ code: "bad_request" }),
  });
});

test("control API rejects unknown request fields", async () => {
  const { app } = await makeApp(true);
  const response = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-default" }],
      runtime: "qwen-worker",
    }),
  });
  expect(response.status).toBe(400);
  expect(await response.json()).toEqual({
    error: expect.objectContaining({ code: "bad_request" }),
  });
});

test("allocation IDs from an earlier boot epoch fail with an explicit lifecycle error", async () => {
  const { app } = await makeApp(true);
  const response = await app.request("/v1/allocations/alloc_epoch-previous_123");
  expect(response.status).toBe(409);
  expect(await response.json()).toEqual({
    error: expect.objectContaining({ code: "allocation_epoch_expired" }),
  });
});

test("startup reconciliation stops only orphaned HOT preferred runtimes", async () => {
  const { control, log } = await makeApp(true, true);
  expect(await control.reconcileOrphanedPreferred()).toEqual(["qwen-worker"]);
  expect(log.stop).toEqual(["qwen-worker"]);
});

test("startup reconciliation preserves a preferred runtime required by a legacy lease", async () => {
  const { control, log } = await makeApp(true, true);
  const leases = (control as unknown as {
    legacyLeases: { add(lease: { id: string; capabilities: string[]; createdAt: string }): void };
  }).legacyLeases;
  leases.add({
    id: "legacy",
    capabilities: ["llm.general"],
    createdAt: new Date().toISOString(),
  });
  expect(await control.reconcileOrphanedPreferred()).toEqual([]);
  expect(log.stop).toEqual([]);
});

test("allocation fails closed while startup reconciliation is stopping its runtime", async () => {
  const probes = new Map<string, RuntimeHealth>([
    ["qwen-general", probe("qwen-general", true)],
    ["qwen-worker", probe("qwen-worker", true)],
  ]);
  let markStopStarted!: () => void;
  let releaseStop!: () => void;
  const stopStarted = new Promise<void>((resolve) => {
    markStopStarted = resolve;
  });
  const stopGate = new Promise<void>((resolve) => {
    releaseStop = resolve;
  });
  const backend = stubBackend(probes, { ensure: [], stop: [] });
  backend.stop = async (id) => {
    markStopStarted();
    await stopGate;
    probes.set(id, probe(id, false));
  };
  const observer = new Observer(registry, backend);
  await observer.tick();
  const control = new ControlPlane(registry, backend, observer, {
    random: () => "fixed",
  });
  const app = createApp({ registry, getState: () => observer.getState(), control });

  const reconciliation = control.reconcileOrphanedPreferred();
  await stopStarted;
  const allocation = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-speed" }],
    }),
  });
  expect(allocation.status).toBe(409);
  expect(await allocation.json()).toEqual({
    error: expect.objectContaining({ code: "runtime_transition_in_progress" }),
  });
  releaseStop();
  expect(await reconciliation).toEqual(["qwen-worker"]);
});

test("legacy lease is detached if its backing allocation expires", async () => {
  let now = Date.now();
  const { app, control } = await makeApp(true, false, { now: () => now });
  now = Date.now();
  expect((await app.request("/prepare", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ profile: "default" }),
  })).status).toBe(200);
  expect(control.getLeases()).toHaveLength(1);
  now += 86_400_001;
  control.getAllocations();
  expect(control.getLeases()).toHaveLength(0);
});

test("drain rejects new allocations and readiness", async () => {
  const operation = {
    id: "artifact_op_drain",
    kind: "stage",
    artifactId: "tiny-model",
    status: "pending",
    createdAt: "2026-08-28T00:00:00.000Z",
  } as ArtifactOperation;
  const artifactManager = { stage: () => operation } as unknown as ArtifactManager;
  const { app, control } = await makeApp(true, false, {}, {
    artifactManager,
    managementToken: "manage",
  });
  const allocated = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-default" }],
    }),
  });
  const allocationId = ((await allocated.json()) as { id: string }).id;
  control.beginDrain();
  expect((await app.request("/ready")).status).toBe(503);
  expect((await app.request("/v1/allocations", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-default" }],
    }),
  })).status).toBe(503);
  expect((await app.request("/v1/artifacts/tiny-model/stage", {
    method: "POST",
    headers: { "x-larm-management-token": "manage" },
  })).status).toBe(503);
  expect((await app.request(`/v1/allocations/${allocationId}/renew`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ ttlSeconds: 300 }),
  })).status).toBe(503);
  expect((await app.request(`/v1/allocations/${allocationId}/resolve`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ capability: "llm.general" }),
  })).status).toBe(503);
  expect((await app.request("/resolve", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ capability: "llm.general" }),
  })).status).toBe(503);
});

test("drain never schedules a new idle runtime stop", async () => {
  const { app, control, log } = await makeApp(true, true);
  const allocated = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      requirements: [{ capability: "llm.general", route: "llm-speed" }],
    }),
  });
  const allocationId = ((await allocated.json()) as { id: string }).id;
  control.beginDrain();
  expect((await app.request(`/v1/allocations/${allocationId}`, { method: "DELETE" })).status)
    .toBe(200);
  await control.flush();
  expect(log.stop).toEqual([]);
});

test("control flush waits for work enqueued by an in-flight task", async () => {
  const { control } = await makeApp(true);
  const order: string[] = [];
  const enqueue = (work: () => Promise<void>) => {
    (control as unknown as { enqueue: (task: () => Promise<void>) => void }).enqueue(work);
  };
  enqueue(async () => {
    order.push("first");
    enqueue(async () => {
      await Bun.sleep(1);
      order.push("second");
    });
  });
  await control.flush();
  expect(order).toEqual(["first", "second"]);
});

test("artifact deployment API requires the separate management token", async () => {
  const operation: ArtifactOperation = {
    id: "artifact_op_test",
    kind: "stage",
    artifactId: "tiny-model",
    status: "pending",
    createdAt: "2026-08-28T00:00:00.000Z",
  };
  const artifactManager = {
    stage: () => operation,
    activateRuntime: () => ({ ...operation, kind: "activate" as const }),
    rollbackRuntime: () => ({ ...operation, kind: "rollback" as const }),
    getOperation: (id: string) => id === operation.id ? operation : undefined,
  } as unknown as ArtifactManager;
  const { app } = await makeApp(true, false, {}, {
    artifactManager,
    managementToken: "manage",
  });
  expect((await app.request("/v1/artifacts/tiny-model/stage", {
    method: "POST",
  })).status).toBe(403);
  const staged = await app.request("/v1/artifacts/tiny-model/stage", {
    method: "POST",
    headers: { "x-larm-management-token": "manage" },
  });
  expect(staged.status).toBe(202);
  expect(await staged.json()).toEqual(operation);
  const fetched = await app.request(`/v1/artifact-operations/${operation.id}`, {
    headers: { "x-larm-management-token": "manage" },
  });
  expect(fetched.status).toBe(200);
});

test("runtime release APIs require management auth and preserve explicit release selection", async () => {
  const calls: unknown[][] = [];
  const releaseOperation: ArtifactOperation = {
    id: "artifact_op_release",
    kind: "activate",
    runtimeId: "qwen-worker",
    releaseId: "worker-r2",
    status: "pending",
    createdAt: "2026-08-28T00:00:00.000Z",
  };
  const runtimeReleaseManager = {
    listReleases: () => [{
      id: "worker-r2",
      runtime: "qwen-worker",
      artifacts: ["worker-artifact-r2"],
      providerConfigRevision: "config-r2",
      estimatedMemoryGB: 24,
      healthPath: "/health",
      default: false,
      digest: "a".repeat(64),
    }],
    getDeployment: () => ({
      runtime: "qwen-worker",
      activeRelease: "worker-r1",
      previousRelease: null,
      desiredRelease: "worker-r1",
      catalogRevision: "catalog",
    }),
    plan: async (...args: unknown[]) => {
      calls.push(args);
      return {
        runtime: "qwen-worker",
        release: "worker-r2",
        activeRelease: "worker-r1",
        artifacts: ["worker-artifact-r2"],
        allowed: true,
        blockers: [],
      };
    },
    activate: async (...args: unknown[]) => {
      calls.push(args);
      return releaseOperation;
    },
  } as unknown as RuntimeReleaseManager;
  const artifactManager = {} as ArtifactManager;
  const { app } = await makeApp(true, false, {}, {
    managementToken: "manage",
    artifactManager,
    runtimeReleaseManager,
  });
  expect((await app.request("/v1/runtime-releases")).status).toBe(403);
  const headers = {
    "content-type": "application/json",
    "x-larm-management-token": "manage",
  };
  const plan = await app.request("/v1/deployments/qwen-worker/plan", {
    method: "POST",
    headers,
    body: JSON.stringify({ release: "worker-r2" }),
  });
  expect(plan.status).toBe(200);
  const activated = await app.request("/v1/deployments/qwen-worker/activate", {
    method: "POST",
    headers,
    body: JSON.stringify({ release: "worker-r2", expectedActiveRelease: "worker-r1" }),
  });
  expect(activated.status).toBe(202);
  expect(calls).toEqual([
    ["qwen-worker", "worker-r2"],
    ["qwen-worker", "worker-r2", "worker-r1"],
  ]);
});

test("POST /release stops idle preferred worker", async () => {
  const { app, control, log } = await makeApp(true, true);
  const prepared = await app.request("/prepare", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ capabilities: ["llm.general"] }),
  });
  const leaseId = ((await prepared.json()) as { leaseId: string }).leaseId;
  const released = await app.request("/release", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ leaseId }),
  });
  expect(released.status).toBe(200);
  await control.flush();
  expect(log.stop).toEqual(["qwen-worker"]);
});

test("Agent Connection provider subset does not probe an unrelated busy provider", async () => {
  const subsetCatalog = parseAgentConnectionCatalog({
    version: 1,
    defaultAgentProfile: "conversation",
    audiences: {
      loopback: { network: "loopback", baseUrl: "http://127.0.0.1:9810/v1" },
    },
    agentProfiles: {
      conversation: {
        description: "Two independently selectable chat providers",
        providers: [
          {
            name: "llm",
            capability: "llm.reasoning",
            route: "llm-default",
            publicModel: "test-model",
            readiness: "llm-inference",
          },
          {
            name: "backchannel",
            capability: "llm.general",
            route: "llm-default",
            publicModel: "speed-model",
            readiness: "llm-inference",
          },
        ],
      },
    },
    profileSelectors: { "SAAA-gemma4-26b": { agentProfile: "conversation" } },
  }, registry);
  const probedModels: string[] = [];
  const { app } = await makeApp(true, true, {}, {
    apiToken: agentApiToken,
    connectionSigningKey: agentSigningKey,
    agentConnectionCatalog: subsetCatalog,
    gatewayFetch: async (_input, init) => {
      const raw = init?.body instanceof Uint8Array
        ? new TextDecoder().decode(init.body)
        : String(init?.body);
      const body = JSON.parse(raw) as { model: string };
      probedModels.push(body.model);
      if (body.model === "test-model") {
        return Response.json({ error: { message: "busy" } }, { status: 503 });
      }
      return validLlmSemanticProbeResponse(init);
    },
  });

  const response = await app.request("/v1/agent-connections", {
    method: "POST",
    headers: agentHeaders({
      "content-type": "application/json",
      "idempotency-key": "provider-subset-busy-isolation",
      prefer: "wait=3",
    }),
    body: JSON.stringify({
      profile: "SAAA-gemma4-26b",
      audience: "loopback",
      client: "subset-test",
      providers: ["backchannel"],
    }),
  });

  expect(response.status).toBe(201);
  const connection = publicAgentConnectionSchema.parse(await response.json());
  expect(connection.providers.map((provider) => provider.name)).toEqual(["backchannel"]);
  expect(probedModels.length).toBeGreaterThan(0);
  expect(new Set(probedModels)).toEqual(new Set(["speed-model"]));
});

test("agent connection claims a scoped OpenAI provider and revokes generations", async () => {
  const observed: Array<Record<string, unknown>> = [];
  const gatewayFetch: FetchLike = async (_input, init) => {
    const raw = init?.body instanceof Uint8Array
      ? new TextDecoder().decode(init.body)
      : String(init?.body);
    const value = JSON.parse(raw) as Record<string, unknown>;
    observed.push(value);
    if (value.max_tokens === 1) {
      const expected = {
        model: "test-model",
        messages: [{ role: "user", content: "0" }],
        temperature: 0,
        max_tokens: 1,
        stream: value.stream,
      };
      expect(value).toEqual(expected);
      return validLlmSemanticProbeResponse(init);
    }
    if (value.stream === true) {
      return new Response([
        'data: {"id":"chatcmpl-agent","object":"chat.completion.chunk","created":1,"model":"/models/internal.gguf","choices":[{"index":0,"delta":{"content":"done"},"finish_reason":null}]}\n\n',
        'data: {"id":"chatcmpl-agent","object":"chat.completion.chunk","created":1,"model":"/models/internal.gguf","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n',
        "data: [DONE]\n\n",
      ].join(""), {
        headers: { "content-type": "text/event-stream" },
      });
    }
    return Response.json({
      id: "chatcmpl-agent",
      object: "chat.completion",
      created: 1,
      model: "/models/internal.gguf",
      choices: [{
        index: 0,
        message: { role: "assistant", content: "done" },
        finish_reason: "stop",
      }],
      usage: { prompt_tokens: 1, completion_tokens: 1, total_tokens: 2 },
    });
  };
  const { app } = await makeApp(true, false, {}, {
    apiToken: agentApiToken,
    allowAnonymousAgentConnections: true,
    connectionSigningKey: agentSigningKey,
    agentConnectionCatalog,
    gatewayFetch,
    personalStateController: {
      capability: async (input: { principal: string; allocationId: string; runtime: string }) => ({
        contractVersion: "larm-personal-state.v1",
        bootEpoch: "00000000-0000-4000-8000-000000000001",
        subjectDigest: personalStateSubjectDigest(input.principal),
        allocationId: input.allocationId,
        runtime: input.runtime,
        release: "release-test",
        leaseEpoch: 1,
        leaseExpiresAt: "2026-09-13T00:10:00.000Z",
        credentialExpiresAt: "2026-09-13T00:10:00.000Z",
        tokenizerDigest: "a".repeat(64),
        chatTemplateDigest: "b".repeat(64),
        contextLimitTokens: 262_144,
        outputReserveTokens: 32_768,
        safetyMarginTokens: 4_096,
        sourceTokenLimit: 20_000_000,
        maxSourceBytes: 268_435_456,
        maxTotalSourceBytes: 549_755_813_888,
        maxMaterializedBytes: 268_435_456,
        scopes: [
          "context.source.provision",
          "context.measure",
          "context.view.create",
          "context.generate",
          "context.attempt.cancel",
          "context.forget",
          "context.operation.read",
        ],
      }),
    } as unknown as PersonalStateController,
  });

  const discovery = await app.request("/v3/agent-profiles", { headers: agentHeaders() });
  expect(discovery.status).toBe(200);
  expect(await discovery.json()).toMatchObject({
    contractVersion: "agent-connection.v3",
    profiles: [{
      id: "coding",
      providers: [{
        endpoint: "/v1/chat/completions",
        contextWindow: {
          maxTokens: 65_536,
          outputReserveTokens: 4_096,
          safetyMarginTokens: 1_976,
        },
      }],
    }],
  });

  const selectedDiscovery = await app.request(
    "/v3/agent-profiles?profile=coding",
    { headers: agentHeaders() },
  );
  expect(selectedDiscovery.status).toBe(200);
  const selectedBody = await selectedDiscovery.json() as { profiles: Array<{ id: string }> };
  expect(selectedBody.profiles).toHaveLength(1);
  expect(selectedBody.profiles[0]).toMatchObject({ id: "coding" });

  const missingDiscovery = await app.request(
    "/v3/agent-profiles?profile=missing",
    { headers: agentHeaders() },
  );
  expect(missingDiscovery.status).toBe(404);
  expect(await missingDiscovery.json()).toEqual({
    error: { code: "unknown_agent_profile", message: "agent profile missing does not exist" },
  });

  expect((await app.request(
    "/v3/agent-profiles?profile=coding&profile=speed",
    { headers: agentHeaders() },
  )).status).toBe(400);
  expect((await app.request(
    "/v3/agent-profiles?profile=coding&client=contextstill",
    { headers: agentHeaders() },
  )).status).toBe(400);

  const forgedProvider = await app.request("/v1/chat/completions", {
    method: "POST",
    headers: {
      authorization: "Bearer larm_conn_v1.forged",
      "content-type": "application/json",
    },
    body: "not-json",
  });
  expect(forgedProvider.status).toBe(401);

  const profiles = await app.request("/v2/agent-profiles", { headers: agentHeaders() });
  expect(profiles.status).toBe(200);
  expect(await profiles.json()).toMatchObject({
    contractVersion: "agent-connection.v2",
    defaultAgentProfile: "coding",
    profiles: [{
      id: "coding",
      canonicalProfile: "coding",
      selectionPolicy: "default",
      deprecated: false,
      providers: [{
        model: "test-model",
        supportedCapabilities: ["llm.general", "llm.reasoning"],
      }],
    }],
  });

  const create = await app.request("/v1/agent-connections", {
    method: "POST",
    headers: agentHeaders({
      "content-type": "application/json",
      "idempotency-key": "agent-create-1",
    }),
    body: JSON.stringify({ profile: "ornith1.5Strix-vision", audience: "loopback" }),
  });
  expect(create.status).toBe(201);
  const connection = publicAgentConnectionSchema.parse(await create.json());
  expect(connection.status).toBe("ready");
  expect(connection.agentProfile).toBe("coding");
  expect(connection.providers[0]?.claimable).toBeTrue();

  const unauthenticatedClaim = await app.request(`/v1/agent-connections/${connection.id}/claim`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ format: "openai-provider-v1" }),
  });
  expect(unauthenticatedClaim.status).toBe(403);
  expect((await app.request(`/v1/agent-connections/${connection.id}`)).status).toBe(403);
  expect((await app.request(`/v1/agent-connections/${connection.id}/health`)).status).toBe(403);
  expect((await app.request(`/v1/agent-connections/${connection.id}/renew`, {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "idempotency-key": "anonymous-renew-authenticated-connection",
    },
    body: JSON.stringify({ ttlSeconds: 600 }),
  })).status).toBe(403);
  expect((await app.request(`/v1/agent-connections/${connection.id}`, {
    method: "DELETE",
  })).status).toBe(403);

  const replay = await app.request("/v1/agent-connections", {
    method: "POST",
    headers: agentHeaders({
      "content-type": "application/json",
      "idempotency-key": "agent-create-1",
    }),
    body: JSON.stringify({ profile: "ornith1.5Strix-vision", audience: "loopback" }),
  });
  expect(replay.headers.get("x-larm-idempotent-replay")).toBe("true");
  expect((await replay.json() as { id: string }).id).toBe(connection.id);

  const claimResponse = await app.request(`/v1/agent-connections/${connection.id}/claim`, {
    method: "POST",
    headers: agentHeaders({ "content-type": "application/json" }),
    body: JSON.stringify({ format: "openai-provider-v1" }),
  });
  expect(claimResponse.status).toBe(200);
  const claim = agentConnectionClaimSchema.parse(await claimResponse.json());
  const credential = claim.providers[0]!.credential.token;
  expect(credential).toStartWith("larm_conn_v1.");
  expect(claim.providers[0]).not.toHaveProperty("streaming");
  expect(claim.contextControl).toMatchObject({
    contractVersion: "larm-personal-state.v1",
    scopes: [
      "context.source.provision",
      "context.measure",
      "context.view.create",
      "context.generate",
      "context.attempt.cancel",
      "context.forget",
      "context.operation.read",
    ],
  });

  const staticCredential = await app.request("/v1/personal-state/capability", {
    headers: agentHeaders({
      "x-larm-allocation-id": claim.allocationId,
      "x-larm-runtime": "qwen-general",
    }),
  });
  expect(staticCredential.status).toBe(401);
  const contextCapability = await app.request("/v1/personal-state/capability", {
    headers: {
      authorization: `Bearer ${credential}`,
      "x-larm-allocation-id": claim.allocationId,
      "x-larm-runtime": "qwen-general",
    },
  });
  expect(contextCapability.status).toBe(200);
  expect(await contextCapability.json()).toMatchObject({
    subjectDigest: claim.contextControl!.subjectDigest,
    allocationId: claim.allocationId,
  });

  const legacyContextList = await app.request("/v1/contexts", {
    headers: { authorization: `Bearer ${credential}` },
  });
  expect(legacyContextList.status).toBe(401);

  const ambiguousSourceEncoding = await app.request("/v1/context-sources", {
    method: "POST",
    headers: {
      authorization: `Bearer ${credential}`,
      "content-type": "text/plain",
      "x-larm-source-incarnation": "source-without-charset",
      "x-larm-allocation-id": claim.allocationId,
      "x-larm-runtime": "qwen-general",
      "x-larm-source-digest": "a".repeat(64),
    },
    body: "synthetic",
  });
  expect(ambiguousSourceEncoding.status).toBe(400);
  expect(ambiguousSourceEncoding.headers.get("cache-control")).toBe("no-store");
  expect(await ambiguousSourceEncoding.json()).toMatchObject({
    error: { code: "personal_state_request_invalid" },
  });

  const providerHealth = await app.request(claim.providers[0]!.health.url, {
    headers: { authorization: `Bearer ${credential}` },
  });
  expect(providerHealth.status).toBe(200);
  expect(await providerHealth.json()).toMatchObject({
    ready: true,
    acceptingRequests: true,
    capacity: {
      ready: true,
      activeRequests: 0,
      maxConcurrentRequests: 1,
      queueDepth: 0,
      maxQueuedRequests: 1,
      queueTimeoutMs: 100,
      retryAfterMs: 0,
      completionGuaranteed: false,
    },
  });

  const task = await app.request("/v1/chat/completions", {
    method: "POST",
    headers: {
      authorization: `Bearer ${credential}`,
      "content-type": "application/json",
    },
    body: JSON.stringify({
      model: "test-model",
      messages: [{ role: "user", content: "perform a real task" }],
      max_tokens: 4,
    }),
  });
  expect(task.status).toBe(200);
  expect(await task.json()).toMatchObject({
    model: "test-model",
    choices: [{ message: { content: "done" } }],
  });
  expect(observed).toHaveLength(3);

  const streamingTask = await app.request("/v1/chat/completions", {
    method: "POST",
    headers: {
      authorization: `Bearer ${credential}`,
      "content-type": "application/json",
    },
    body: JSON.stringify({
      model: "test-model",
      messages: [{ role: "user", content: "stream a real task" }],
      stream: true,
    }),
  });
  expect(streamingTask.status).toBe(200);
  expect(streamingTask.headers.get("content-type")).toBe("text/event-stream");
  const streamingBody = await streamingTask.text();
  expect(streamingBody).toEndWith("data: [DONE]\n\n");
  expect(streamingBody).toContain('"model":"test-model"');
  expect(streamingBody).not.toContain("/models/internal.gguf");
  expect(observed).toHaveLength(4);

  const wrongModel = await app.request("/v1/chat/completions", {
    method: "POST",
    headers: {
      authorization: `Bearer ${credential}`,
      "content-type": "application/json",
    },
    body: JSON.stringify({ model: "another-model", messages: [] }),
  });
  expect(wrongModel.status).toBe(400);
  expect(observed).toHaveLength(4);

  const renewedResponse = await app.request(`/v1/agent-connections/${connection.id}/renew`, {
    method: "POST",
    headers: agentHeaders({
      "content-type": "application/json",
      "idempotency-key": "agent-renew-1",
    }),
    body: JSON.stringify({ ttlSeconds: 600 }),
  });
  expect(renewedResponse.status).toBe(200);
  const revoked = await app.request("/v1/chat/completions", {
    method: "POST",
    headers: { authorization: `Bearer ${credential}`, "content-type": "application/json" },
    body: JSON.stringify({ model: "test-model", messages: [] }),
  });
  expect(revoked.status).toBe(401);

  const nextClaim = agentConnectionClaimSchema.parse(await (await app.request(
    `/v1/agent-connections/${connection.id}/claim`,
    {
      method: "POST",
      headers: agentHeaders({ "content-type": "application/json" }),
      body: JSON.stringify({ format: "openai-provider-v1" }),
    },
  )).json());
  expect(nextClaim.providers[0]!.credential.token).not.toBe(credential);

  const renewReplay = await app.request(`/v1/agent-connections/${connection.id}/renew`, {
    method: "POST",
    headers: agentHeaders({
      "content-type": "application/json",
      "idempotency-key": "agent-renew-1",
    }),
    body: JSON.stringify({ ttlSeconds: 600 }),
  });
  expect(renewReplay.status).toBe(200);
  expect(renewReplay.headers.get("x-larm-idempotent-replay")).toBe("true");
  const replayedClaim = agentConnectionClaimSchema.parse(await (await app.request(
    `/v1/agent-connections/${connection.id}/claim`,
    {
      method: "POST",
      headers: agentHeaders({ "content-type": "application/json" }),
      body: JSON.stringify({ format: "openai-provider-v1" }),
    },
  )).json());
  expect(replayedClaim.providers[0]!.credential.token).toBe(
    nextClaim.providers[0]!.credential.token,
  );

  const released = await app.request(`/v1/agent-connections/${connection.id}`, {
    method: "DELETE",
    headers: agentHeaders(),
  });
  expect(released.status).toBe(204);
  expect(await released.text()).toBe("");
  const releasedAgain = await app.request(`/v1/agent-connections/${connection.id}`, {
    method: "DELETE",
    headers: agentHeaders(),
  });
  expect(releasedAgain.status).toBe(204);
});

test("embedding Agent Connection claims, validates, renews, and releases a scoped provider", async () => {
  const embeddingSpace = {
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
  };
  const embeddingRegistry = structuredClone(registry);
  embeddingRegistry.runtimes.push({
    id: "embedding-runtime",
    capability: ["embedding.multilingual-e5-small"],
    protocol: "larm.embedding.v1",
    embedding: embeddingSpace,
    backend: "systemd",
    node: "ai395-01",
    policy: { class: "preferred" },
    resources: {
      estimatedMemoryGB: 1,
      maxConcurrentAllocations: 8,
      maxConcurrentRequests: 1,
      maxQueuedRequests: 4,
      queueTimeoutMs: 500,
    },
    deployment: {
      service: "larm-embedding.service",
      healthPort: 44512,
      healthPath: "/health",
      endpoint: "http://127.0.0.1:44512",
    },
  });
  embeddingRegistry.routes.push({
    id: "embedding-route",
    capabilities: ["embedding.multilingual-e5-small"],
    explicitOnly: true,
    candidates: [{ runtime: "embedding-runtime", purpose: "primary" }],
  });
  const catalog = parseAgentConnectionCatalog({
    version: 1,
    defaultAgentProfile: "coding",
    audiences: { loopback: { network: "loopback", baseUrl: "http://127.0.0.1:9810/v1" } },
    agentProfiles: {
      coding: {
        description: "Test coding provider",
        providers: [{
          name: "llm",
          capability: "llm.general",
          route: "llm-default",
          publicModel: "test-model",
          readiness: "llm-inference",
        }],
      },
      embedding: {
        description: "Test embedding provider",
        providers: [{
          name: "embedding",
          capability: "embedding.multilingual-e5-small",
          route: "embedding-route",
          publicModel: "multilingual-e5-small",
          readiness: "embedding",
        }],
      },
    },
    profileSelectors: {
      "ornith1.5Strix-vision": { agentProfile: "coding" },
      embeddingCanary: { agentProfile: "embedding" },
    },
  }, embeddingRegistry);
  const probes = new Map<string, RuntimeHealth>([
    ["qwen-general", probe("qwen-general", true)],
    ["qwen-worker", probe("qwen-worker", false)],
    ["embedding-runtime", probe("embedding-runtime", true)],
  ]);
  const log = { ensure: [] as string[], stop: [] as string[] };
  const backend = stubBackend(probes, log);
  const observer = new Observer(embeddingRegistry, backend);
  await observer.tick();
  const control = new ControlPlane(embeddingRegistry, backend, observer, {
    idleTtlMs: 0,
    random: () => "embedding-fixed",
    onRouteShadowComparison: () => undefined,
  });
  let responseMode: "valid" | "wrong-dimension" | "redirect" = "valid";
  const upstream: Array<{ path: string; body?: unknown }> = [];
  const gatewayFetch: FetchLike = async (input, init) => {
    expect(init?.redirect).toBe("manual");
    const path = new URL(String(input)).pathname;
    const body = init?.body ? JSON.parse(
      init.body instanceof Uint8Array ? new TextDecoder().decode(init.body) : String(init.body),
    ) as Record<string, unknown> : undefined;
    upstream.push({ path, ...(body ? { body } : {}) });
    if (path === "/health") {
      return Response.json({
        ready: true,
        modelLoaded: true,
        service: "embeddingd",
        activeRequests: 0,
        queueDepth: 0,
      });
    }
    if (responseMode === "redirect") {
      return new Response(null, { status: 307, headers: { location: "http://example.invalid/embed" } });
    }
    const type = body?.type === "passage" ? "passage" : "query";
    const dimension = responseMode === "wrong-dimension" ? 383 : 384;
    return Response.json({
      embeddings: [[1, ...Array.from({ length: dimension - 1 }, () => 0)]],
      dimension,
      count: 1,
      type,
      normalize: true,
      queueWaitMs: 0,
      encodeMs: 1,
    });
  };
  const app = createApp({
    registry: embeddingRegistry,
    getState: () => observer.getState(),
    control,
    apiToken: agentApiToken,
    connectionSigningKey: agentSigningKey,
    agentConnectionCatalog: catalog,
    gatewayFetch,
    personalStateController: {} as PersonalStateController,
  });

  const profiles = await app.request("/v3/agent-profiles", { headers: agentHeaders() });
  const profileBody = await profiles.json() as {
    contractVersion: string;
    profiles: Array<{ id: string; providers: unknown[] }>;
  };
  expect(profileBody.contractVersion).toBe("agent-connection.v3");
  expect(profileBody.profiles.find((profile) => profile.id === "embedding")).toMatchObject({
    id: "embedding",
    providers: [{
      protocol: "larm.embedding.v1",
      endpoint: "/v1/embed",
      embeddingSpace: { dimension: 384 },
    }],
  });

  const created = await app.request("/v1/agent-connections", {
    method: "POST",
    headers: agentHeaders({ "content-type": "application/json", "idempotency-key": "embed-create" }),
    body: JSON.stringify({
      profile: "embeddingCanary",
      audience: "loopback",
      ttlSeconds: 60,
    }),
  });
  expect(created.status).toBe(201);
  const connection = publicAgentConnectionSchema.parse(await created.json());
  expect(connection).toMatchObject({
    status: "ready",
    providers: [{ protocol: "larm.embedding.v1", claimable: true }],
  });
  expect(upstream.slice(0, 3).map((entry) => entry.path)).toEqual(["/health", "/embed", "/embed"]);

  const wrongFormat = await app.request(`/v1/agent-connections/${connection.id}/claim`, {
    method: "POST",
    headers: agentHeaders({ "content-type": "application/json" }),
    body: JSON.stringify({ format: "openai-provider-v1" }),
  });
  expect(wrongFormat.status).toBe(409);
  const claimResponse = await app.request(`/v1/agent-connections/${connection.id}/claim`, {
    method: "POST",
    headers: agentHeaders({ "content-type": "application/json" }),
    body: JSON.stringify({ format: "larm-embedding-provider-v1" }),
  });
  expect(claimResponse.status).toBe(200);
  const claim = agentConnectionClaimSchema.parse(await claimResponse.json());
  const provider = claim.providers[0]!;
  expect(provider).toMatchObject({
    apiStyle: "larm-embedding",
    endpoint: "http://127.0.0.1:9810/v1/embed",
    model: "multilingual-e5-small",
    embeddingSpace: {
      model: { revision: "614241f622f53c4eeff9890bdc4f31cfecc418b3" },
      dimension: 384,
    },
    capacity: { ready: true, queueDepth: 0, maxQueuedRequests: 4 },
  });
  const credential = provider.credential.token;
  expect(claim.contextControl).toBeUndefined();
  const embeddingCredentialPayload = JSON.parse(
    Buffer.from(credential.split(".")[1]!, "base64url").toString("utf8"),
  ) as Record<string, unknown>;
  expect(embeddingCredentialPayload).not.toHaveProperty("subject");
  expect(embeddingCredentialPayload).not.toHaveProperty("scopes");

  expect((await app.request("/v1/embed", {
    method: "POST",
    headers: agentHeaders({ "content-type": "application/json" }),
    body: JSON.stringify({ texts: ["blocked"], type: "query", normalize: true, priority: "normal" }),
  })).status).toBe(401);
  expect((await app.request("/v1/embed", {
    method: "POST",
    headers: { authorization: `Bearer ${credential}`, "content-type": "application/json" },
    body: JSON.stringify({ texts: ["missing type"], normalize: true, priority: "normal" }),
  })).status).toBe(400);

  const embedded = await app.request("/v1/embed", {
    method: "POST",
    headers: { authorization: `Bearer ${credential}`, "content-type": "application/json" },
    body: JSON.stringify({ texts: ["document"], type: "passage", normalize: true, priority: "normal" }),
  });
  expect(embedded.status).toBe(200);
  expect(await embedded.json()).toMatchObject({ dimension: 384, count: 1, type: "passage" });

  responseMode = "wrong-dimension";
  expect((await app.request("/v1/embed", {
    method: "POST",
    headers: { authorization: `Bearer ${credential}`, "content-type": "application/json" },
    body: JSON.stringify({ texts: ["query"], type: "query", normalize: true, priority: "low" }),
  })).status).toBe(502);
  responseMode = "redirect";
  expect((await app.request("/v1/embed", {
    method: "POST",
    headers: { authorization: `Bearer ${credential}`, "content-type": "application/json" },
    body: JSON.stringify({ texts: ["query"], type: "query", normalize: true, priority: "low" }),
  })).status).toBe(502);

  const released = await app.request(`/v1/agent-connections/${connection.id}`, {
    method: "DELETE",
    headers: agentHeaders(),
  });
  expect(released.status).toBe(204);
  await control.flush();
  expect(log.stop).toContain("embedding-runtime");
  expect((await app.request("/v1/embed", {
    method: "POST",
    headers: { authorization: `Bearer ${credential}`, "content-type": "application/json" },
    body: JSON.stringify({ texts: ["revoked"], type: "query", normalize: true, priority: "low" }),
  })).status).toBe(401);
});

test("Agent Connection creation resolves public profile selectors and returns selected services", async () => {
  const variantCatalog = structuredClone(explicitAgentConnectionCatalog);
  const speedProfile = variantCatalog.profiles.find((profile) => profile.id === "speed")!;
  variantCatalog.profiles.push(
    {
      ...structuredClone(speedProfile),
      id: "saaa-conversation-ornith15-image",
      canonicalProfile: "saaa-conversation-ornith15-image",
      schedulingPriority: 4_000,
      providers: structuredClone(speedProfile.providers).map((provider) => ({
        ...provider,
        publishModel: false,
      })),
    },
    {
      ...structuredClone(speedProfile),
      id: "saaa-conversation-ornith15-music",
      canonicalProfile: "saaa-conversation-ornith15-music",
      schedulingPriority: 4_000,
      providers: structuredClone(speedProfile.providers).map((provider) => ({
        ...provider,
        publishModel: false,
      })),
    },
  );
  variantCatalog.profileSelectors.push(
    {
      id: "SAAA-w-Image",
      agentProfile: "saaa-conversation-ornith15-image",
      services: [{
        name: "image",
        capability: "media.image.generate",
        protocol: "larm.image-generation.v1",
        endpoint: "/v1/images/generations",
        model: "qwen-image-2.1-turbo",
        description: "Generate photos and illustrations on demand; saved images outlive the worker.",
      }],
    },
    { id: "SAAA-w-music", agentProfile: "saaa-conversation-ornith15-music", services: [] },
  );
  const { app, control } = await makeApp(true, false, {}, {
    apiToken: agentApiToken,
    connectionSigningKey: agentSigningKey,
    agentConnectionCatalog: variantCatalog,
  });
  const profiles = await app.request("/v2/agent-profiles", { headers: agentHeaders() });
  expect(await profiles.json()).toMatchObject({
    defaultAgentProfile: "coding",
    profiles: [
      { id: "coding", selectionPolicy: "default" },
      { id: "speed", selectionPolicy: "explicit-only" },
      { id: "saaa-conversation-ornith15-image", selectionPolicy: "explicit-only" },
      { id: "saaa-conversation-ornith15-music", selectionPolicy: "explicit-only" },
    ],
  });
  const accepted = await app.request("/v1/agent-connections", {
    method: "POST",
    headers: agentHeaders({
      "content-type": "application/json",
      "idempotency-key": "explicit-speed-profile",
    }),
    body: JSON.stringify({
      profile: "contextStill",
      audience: "loopback",
    }),
  });
  expect(accepted.status).toBe(202);
  const acceptedConnection = publicAgentConnectionSchema.parse(await accepted.json());
  expect(acceptedConnection).toMatchObject({
    profile: "contextStill",
    agentProfile: "speed",
    providers: [{ endpoint: "/v1/chat/completions", model: "speed-model" }],
  });
  expect((await app.request(`/v1/agent-connections/${acceptedConnection.id}`, {
    method: "DELETE",
    headers: agentHeaders(),
  })).status).toBe(204);
  await control.flush();

  for (const agentProfile of [
    "saaa-conversation-ornith15-image",
    "saaa-conversation-ornith15-music",
  ]) {
    const variant = await app.request("/v1/agent-connections", {
      method: "POST",
      headers: agentHeaders({
        "content-type": "application/json",
        "idempotency-key": `explicit-${agentProfile}`,
      }),
      body: JSON.stringify({
        profile: agentProfile.endsWith("-image") ? "SAAA-w-Image" : "SAAA-w-music",
        audience: "loopback",
      }),
    });
    expect(variant.status).toBe(202);
    expect(await variant.json()).toMatchObject({
      agentProfile,
      services: agentProfile.endsWith("-image")
        ? [{ name: "image", endpoint: "/v1/images/generations", model: "qwen-image-2.1-turbo",
            url: "http://127.0.0.1:9810/v1/images/generations",
            description: "Generate photos and illustrations on demand; saved images outlive the worker." }]
        : [],
    });
  }
});

test("Agent Connection Prefer wait converges to ready and validates catalog revision", async () => {
  let semanticProbes = 0;
  const { app, log } = await makeApp(true, false, {}, {
    apiToken: agentApiToken,
    connectionSigningKey: agentSigningKey,
    agentConnectionCatalog,
    gatewayFetch: async (_input, init) => {
      semanticProbes += 1;
      if (semanticProbes === 1) {
        return Response.json({ error: { message: "warming" } }, { status: 503 });
      }
      return validLlmSemanticProbeResponse(init);
    },
  });
  const mismatch = await app.request("/v1/agent-connections", {
    method: "POST",
    headers: agentHeaders({
      "content-type": "application/json",
      "idempotency-key": "revision-mismatch",
    }),
    body: JSON.stringify({
      profile: "ornith1.5Strix-vision",
      expectedCatalogRevision: "0".repeat(64),
      audience: "loopback",
    }),
  });
  expect(mismatch.status).toBe(409);
  expect(await mismatch.json()).toMatchObject({ error: { code: "catalog_revision_mismatch" } });
  expect(log.ensure).toEqual([]);

  const response = await app.request("/v1/agent-connections", {
    method: "POST",
    headers: agentHeaders({
      "content-type": "application/json",
      "idempotency-key": "bounded-wait",
      prefer: "wait=2",
    }),
    body: JSON.stringify({ profile: "ornith1.5Strix-vision", audience: "loopback" }),
  });
  expect(response.status).toBe(201);
  expect(response.headers.get("preference-applied")).toBe("wait=2");
  expect(await response.json()).toMatchObject({ profile: "ornith1.5Strix-vision", status: "ready" });
  expect(semanticProbes).toBeGreaterThanOrEqual(2);
});

test("Agent Connection caps synchronous Prefer wait at three seconds", async () => {
  const { app } = await makeApp(true, false, {}, {
    apiToken: agentApiToken,
    connectionSigningKey: agentSigningKey,
    agentConnectionCatalog,
    gatewayFetch: async (_input, init) => validLlmSemanticProbeResponse(init),
  });
  const response = await app.request("/v1/agent-connections", {
    method: "POST",
    headers: agentHeaders({
      "content-type": "application/json",
      "idempotency-key": "bounded-long-wait",
      prefer: "wait=300",
    }),
    body: JSON.stringify({ profile: "ornith1.5Strix-vision", audience: "loopback" }),
  });
  expect(response.status).toBe(201);
  expect(response.headers.get("preference-applied")).toBe("wait=3");
});

test("equivalent SAAA creates reuse one non-terminal connection across idempotency keys", async () => {
  const { app } = await makeApp(true, true, {}, {
    apiToken: agentApiToken,
    connectionSigningKey: agentSigningKey,
    agentConnectionCatalog: idleSaaaAgentConnectionCatalog,
    gatewayFetch: async (_input, init) => validLlmSemanticProbeResponse(init),
  });
  const create = async (key: string) => {
    const response = await app.request("/v1/agent-connections", {
      method: "POST",
      headers: agentHeaders({ "content-type": "application/json", "idempotency-key": key }),
      body: JSON.stringify({
        profile: "SAAA-gemma4-26b",
        audience: "loopback",
        client: "saaa-desktop",
        ttlSeconds: 30,
      }),
    });
    expect(response.status).toBe(201);
    return publicAgentConnectionSchema.parse(await response.json());
  };
  const [first, second] = await Promise.all([create("saaa-single-1"), create("saaa-single-2")]);
  expect(second.id).toBe(first.id);
  expect(second.allocationId).toBe(first.allocationId);
});

test("one SAAA client session rejects conflicting active connection options", async () => {
  const { app } = await makeApp(true, true, {}, {
    apiToken: agentApiToken,
    connectionSigningKey: agentSigningKey,
    agentConnectionCatalog: idleSaaaAgentConnectionCatalog,
    gatewayFetch: async (_input, init) => validLlmSemanticProbeResponse(init),
  });
  const create = (key: string, ttlSeconds: number) => app.request("/v1/agent-connections", {
    method: "POST",
    headers: agentHeaders({ "content-type": "application/json", "idempotency-key": key }),
    body: JSON.stringify({
      profile: "SAAA-gemma4-26b",
      audience: "loopback",
      client: "saaa-desktop-conflict",
      ttlSeconds,
    }),
  });
  expect((await create("saaa-conflict-1", 30)).status).toBe(201);
  const conflicting = await create("saaa-conflict-2", 60);
  expect(conflicting.status).toBe(409);
  expect(await conflicting.json()).toMatchObject({
    error: { code: "connection_session_conflict" },
  });
});

test("SAAA auto releases after idle while health polling does not extend the deadline", async () => {
  const { app } = await makeApp(true, true, {}, {
    apiToken: agentApiToken,
    connectionSigningKey: agentSigningKey,
    agentConnectionCatalog: idleSaaaAgentConnectionCatalog,
    gatewayFetch: async (_input, init) => validLlmSemanticProbeResponse(init),
  });
  const createdResponse = await app.request("/v1/agent-connections", {
    method: "POST",
    headers: agentHeaders({ "content-type": "application/json", "idempotency-key": "saaa-idle" }),
    body: JSON.stringify({ profile: "SAAA-gemma4-26b", audience: "loopback", ttlSeconds: 30 }),
  });
  const created = publicAgentConnectionSchema.parse(await createdResponse.json());
  expect(created).toMatchObject({ status: "ready", phase: "ready" });
  expect(created.idleReleaseAt).toBeDefined();
  const claim = agentConnectionClaimSchema.parse(await (await app.request(
    `/v1/agent-connections/${created.id}/claim`,
    {
      method: "POST",
      headers: agentHeaders({ "content-type": "application/json" }),
      body: JSON.stringify({ format: "openai-provider-v1" }),
    },
  )).json());
  const credential = claim.providers[0]!.credential.token;
  await Bun.sleep(600);
  expect((await app.request(`/v1/agent-connections/${created.id}/health`, {
    headers: agentHeaders(),
  })).status).toBe(200);
  await Bun.sleep(550);
  const released = publicAgentConnectionSchema.parse(await (await app.request(
    `/v1/agent-connections/${created.id}`,
    { headers: agentHeaders() },
  )).json());
  expect(released).toMatchObject({
    status: "released",
    phase: "terminal",
    error: { code: "foreground_idle_timeout" },
  });
  const revoked = await app.request("/v1/chat/completions", {
    method: "POST",
    headers: { authorization: `Bearer ${credential}`, "content-type": "application/json" },
    body: JSON.stringify({ model: "saaa-test-model", messages: [] }),
  });
  expect(revoked.status).toBe(409);
  expect(await revoked.json()).toMatchObject({ error: { code: "connection_idle_released" } });
  const contextStill = await app.request("/v1/agent-connections", {
    method: "POST",
    headers: agentHeaders({ "content-type": "application/json", "idempotency-key": "context-after-idle" }),
    body: JSON.stringify({ profile: "contextStill", audience: "loopback", ttlSeconds: 30 }),
  });
  expect(contextStill.status).toBe(201);
  expect(await contextStill.json()).toMatchObject({ profile: "contextStill", status: "ready" });
});

test("foreground request completion restarts the SAAA idle deadline", async () => {
  const { app } = await makeApp(true, true, {}, {
    apiToken: agentApiToken,
    connectionSigningKey: agentSigningKey,
    agentConnectionCatalog: idleSaaaAgentConnectionCatalog,
    gatewayFetch: async (_input, init) => validLlmSemanticProbeResponse(init),
  });
  const created = publicAgentConnectionSchema.parse(await (await app.request("/v1/agent-connections", {
    method: "POST",
    headers: agentHeaders({ "content-type": "application/json", "idempotency-key": "saaa-active" }),
    body: JSON.stringify({ profile: "SAAA-gemma4-26b", audience: "loopback", ttlSeconds: 30 }),
  })).json());
  const claim = agentConnectionClaimSchema.parse(await (await app.request(
    `/v1/agent-connections/${created.id}/claim`,
    {
      method: "POST",
      headers: agentHeaders({ "content-type": "application/json" }),
      body: JSON.stringify({ format: "openai-provider-v1" }),
    },
  )).json());
  await Bun.sleep(600);
  const completion = await app.request("/v1/chat/completions", {
    method: "POST",
    headers: {
      authorization: `Bearer ${claim.providers[0]!.credential.token}`,
      "content-type": "application/json",
    },
    body: JSON.stringify({ model: "saaa-test-model", messages: [] }),
  });
  expect(completion.status).toBe(200);
  await completion.text();
  await Bun.sleep(550);
  const active = publicAgentConnectionSchema.parse(await (await app.request(
    `/v1/agent-connections/${created.id}`,
    { headers: agentHeaders() },
  )).json());
  expect(active.status).toBe("ready");
  expect(active.lastForegroundActivityAt).toBeDefined();
  await Bun.sleep(550);
  expect(await (await app.request(`/v1/agent-connections/${created.id}`, {
    headers: agentHeaders(),
  })).json()).toMatchObject({ status: "released", error: { code: "foreground_idle_timeout" } });
});

test("a selector name alone does not exclude ContextStill while the foreground connection is idle", async () => {
  const { app } = await makeApp(true, true, {}, {
    apiToken: agentApiToken,
    connectionSigningKey: agentSigningKey,
    agentConnectionCatalog: explicitAgentConnectionCatalog,
    gatewayFetch: async (_input, init) => validLlmSemanticProbeResponse(init),
  });
  const saaa = await app.request("/v1/agent-connections", {
    method: "POST",
    headers: agentHeaders({ "content-type": "application/json", "idempotency-key": "active-saaa" }),
    body: JSON.stringify({ profile: "SAAA-gemma4-26b", audience: "loopback" }),
  });
  expect(saaa.status).toBe(201);
  const contextStill = await app.request("/v1/agent-connections", {
    method: "POST",
    headers: agentHeaders({ "content-type": "application/json", "idempotency-key": "blocked-contextstill" }),
    body: JSON.stringify({ profile: "contextStill", audience: "loopback" }),
  });
  expect(contextStill.status).toBe(201);
  expect(await contextStill.json()).toMatchObject({ profile: "contextStill", status: "ready" });
});

test("agent connection derives a host-private claim from the request origin", async () => {
  const mediaCatalog = structuredClone(dynamicAgentConnectionCatalog);
  mediaCatalog.profileSelectors[0]!.services = [{
    name: "image", capability: "media.image.generate", protocol: "larm.image-generation.v1",
    endpoint: "/v1/images/generations", model: "qwen-image-2.1-turbo",
    description: "On-demand image generation; retrieve the saved artifact after completion.",
  }];
  const { app } = await makeApp(true, false, {}, {
    apiToken: agentApiToken,
    connectionSigningKey: agentSigningKey,
    agentConnectionCatalog: mediaCatalog,
    gatewayFetch: async (_input, init) => validLlmSemanticProbeResponse(init),
  });
  const create = await app.request("http://gnosis.local:9810/v1/agent-connections", {
    method: "POST",
    headers: agentHeaders({
      "content-type": "application/json",
      "idempotency-key": "dynamic-origin-create",
      "x-forwarded-host": "attacker.example",
      "x-forwarded-proto": "https",
    }),
    body: JSON.stringify({ profile: "ornith1.5Strix-vision", audience: "remote" }),
  });
  expect(create.status).toBe(201);
  const connection = publicAgentConnectionSchema.parse(await create.json());
  expect(connection.services).toMatchObject([{
    endpoint: "/v1/images/generations", url: "http://gnosis.local:9810/v1/images/generations",
    description: "On-demand image generation; retrieve the saved artifact after completion.",
  }]);
  const claimedSnapshot = await app.request(`/v1/agent-connections/${connection.id}`, { headers: agentHeaders() });
  expect(publicAgentConnectionSchema.parse(await claimedSnapshot.json()).services).toEqual(connection.services);
  const claimResponse = await app.request(`/v1/agent-connections/${connection.id}/claim`, {
    method: "POST",
    headers: agentHeaders({ "content-type": "application/json" }),
    body: JSON.stringify({ format: "openai-provider-v1" }),
  });
  const claim = agentConnectionClaimSchema.parse(await claimResponse.json());
  expect(claim.services).toEqual(connection.services);
  expect(claim.providers[0]).toMatchObject({
    scheme: "http",
    host: "gnosis.local",
    port: 9810,
    baseUrl: "http://gnosis.local:9810/v1",
    contextWindow: {
      maxTokens: 65_536,
      outputReserveTokens: 4_096,
      safetyMarginTokens: 1_976,
    },
    health: {
      url: `http://gnosis.local:9810/v1/agent-connections/${connection.id}/providers/llm/health`,
    },
    configuration: {
      fields: { baseURL: "http://gnosis.local:9810/v1", model: "test-model" },
    },
  });

  const conflictingOrigin = await app.request("http://192.168.50.23:9810/v1/agent-connections", {
    method: "POST",
    headers: agentHeaders({
      "content-type": "application/json",
      "idempotency-key": "dynamic-origin-create",
    }),
    body: JSON.stringify({ profile: "ornith1.5Strix-vision", audience: "remote" }),
  });
  expect(conflictingOrigin.status).toBe(409);
  expect(await conflictingOrigin.json()).toMatchObject({ error: { code: "idempotency_conflict" } });
});

test("host-private request-origin audiences reject loopback ingress", async () => {
  const { app, log } = await makeApp(true, false, {}, {
    apiToken: agentApiToken,
    connectionSigningKey: agentSigningKey,
    agentConnectionCatalog: dynamicAgentConnectionCatalog,
  });
  const response = await app.request("http://127.0.0.1:9810/v1/agent-connections", {
    method: "POST",
    headers: agentHeaders({
      "content-type": "application/json",
      "idempotency-key": "loopback-origin-rejected",
    }),
    body: JSON.stringify({ profile: "ornith1.5Strix-vision", audience: "remote" }),
  });
  expect(response.status).toBe(409);
  expect(await response.json()).toMatchObject({ error: { code: "connection_audience_unavailable" } });
  expect(log.ensure).toEqual([]);
});

test("agent semantic health rejects an HTTP-alive model that does not complete exactly one token", async () => {
  let probes = 0;
  const { app } = await makeApp(true, false, {}, {
    apiToken: agentApiToken,
    connectionSigningKey: agentSigningKey,
    agentConnectionCatalog,
    gatewayFetch: async () => {
      probes += 1;
      return Response.json({
        choices: [{ index: 0, message: { role: "assistant", content: "alive" } }],
        usage: { completion_tokens: 2 },
      });
    },
  });
  const created = await app.request("/v1/agent-connections", {
    method: "POST",
    headers: agentHeaders({
      "content-type": "application/json",
      "idempotency-key": "bad-semantic-model",
    }),
    body: JSON.stringify({ profile: "ornith1.5Strix-vision", audience: "loopback" }),
  });
  expect(created.status).toBe(202);
  const connection = publicAgentConnectionSchema.parse(await created.json());
  expect(connection.status).toBe("probing");
  const health = await app.request(`/v1/agent-connections/${connection.id}/health`, {
    headers: agentHeaders(),
  });
  expect(health.status).toBe(503);
  expect(health.headers.get("cache-control")).toBe("no-store");
  expect(agentConnectionHealthSchema.parse(await health.json())).toMatchObject({
    ready: false,
    providers: [{ reason: "invalid_response" }],
  });
  expect(probes).toBe(1);
});

test("agent connection fails immediately when a provider rejects the fixed readiness request", async () => {
  let probes = 0;
  const { app } = await makeApp(true, false, {}, {
    apiToken: agentApiToken,
    connectionSigningKey: agentSigningKey,
    agentConnectionCatalog,
    gatewayFetch: async () => {
      probes += 1;
      return Response.json({ error: { code: "invalid_model" } }, { status: 400 });
    },
  });
  const created = await app.request("/v1/agent-connections", {
    method: "POST",
    headers: agentHeaders({
      "content-type": "application/json",
      "idempotency-key": "provider-contract-mismatch",
    }),
    body: JSON.stringify({ profile: "ornith1.5Strix-vision", audience: "loopback" }),
  });
  expect(created.status).toBe(503);
  expect(publicAgentConnectionSchema.parse(await created.json())).toMatchObject({
    status: "failed",
    error: { code: "provider_contract_mismatch" },
  });
  expect(probes).toBe(1);
});

test("agent connection endpoints fail closed when API or signing credentials are absent", async () => {
  const withoutApi = await makeApp(true, false, {}, {
    connectionSigningKey: agentSigningKey,
    agentConnectionCatalog,
  });
  expect((await withoutApi.app.request("/v1/agent-profiles")).status).toBe(503);
  expect((await withoutApi.app.request("/v2/agent-profiles")).status).toBe(503);
  const withoutSigning = await makeApp(true, false, {}, {
    apiToken: agentApiToken,
    agentConnectionCatalog,
  });
  expect((await withoutSigning.app.request("/v1/agent-profiles", {
    headers: agentHeaders(),
  })).status).toBe(503);
});

test("anonymous Agent Connection lifecycle still issues a scoped provider credential", async () => {
  const { app } = await makeApp(true, false, {}, {
    apiToken: agentApiToken,
    allowAnonymousAgentConnections: true,
    connectionSigningKey: agentSigningKey,
    agentConnectionCatalog,
    gatewayFetch: async (_input, init) => validLlmSemanticProbeResponse(init),
    personalStateController: {} as PersonalStateController,
  });

  expect((await app.request("/v1/agent-profiles")).status).toBe(200);
  expect((await app.request("/v2/agent-profiles")).status).toBe(200);
  expect((await app.request("/v1/agent-profiles", {
    headers: { authorization: "Bearer invalid" },
  })).status).toBe(401);
  expect((await app.request("/runtimes")).status).toBe(401);
  const createdResponse = await app.request("/v1/agent-connections", {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "idempotency-key": "anonymous-create-1",
    },
    body: JSON.stringify({ profile: "ornith1.5Strix-vision", audience: "loopback" }),
  });
  expect(createdResponse.status).toBe(201);
  const created = publicAgentConnectionSchema.parse(await createdResponse.json());
  expect((await app.request(`/v1/agent-connections/${created.id}`, {
    headers: agentHeaders(),
  })).status).toBe(403);
  expect((await app.request(`/v1/agent-connections/${created.id}`)).status).toBe(200);
  expect((await app.request(`/v1/agent-connections/${created.id}/health`)).status).toBe(200);
  expect((await app.request(`/v1/agent-connections/${created.id}/renew`, {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "idempotency-key": "anonymous-renew-1",
    },
    body: JSON.stringify({ ttlSeconds: 600 }),
  })).status).toBe(200);
  const claimResponse = await app.request(`/v1/agent-connections/${created.id}/claim`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ format: "openai-provider-v1" }),
  });
  expect(claimResponse.status).toBe(200);
  const claim = agentConnectionClaimSchema.parse(await claimResponse.json());
  const credential = claim.providers[0]!.credential.token;
  expect(credential).toStartWith("larm_conn_v1.");
  expect(claim.contextControl).toBeUndefined();
  const credentialPayload = JSON.parse(
    Buffer.from(credential.split(".")[1]!, "base64url").toString("utf8"),
  ) as Record<string, unknown>;
  expect(credentialPayload).not.toHaveProperty("subject");
  expect(credentialPayload).not.toHaveProperty("scopes");
  expect((await app.request(claim.providers[0]!.health.url)).status).toBe(401);
  expect((await app.request(claim.providers[0]!.health.url, {
    headers: { authorization: `Bearer ${credential}` },
  })).status).toBe(200);
  expect((await app.request(`/v1/agent-connections/${created.id}`, {
    method: "DELETE",
  })).status).toBe(204);
});

test("LLM foreground fences ContextStill while independent audio leaves its background LLM running", async () => {
  const configDir = join(import.meta.dir, "../../../config/local-node");
  const production = loadStubRegistry(configDir);
  const catalog = loadAgentConnectionCatalogForRegistry(configDir, production);
  // This fixture exercises execution-only exclusion. Demand retention is
  // exercised separately with the configured idle policy enabled.
  for (const profile of catalog.profiles) profile.idleRelease = undefined;
  const probes = new Map(production.runtimes.map(runtime => [runtime.id, probe(runtime.id,
    runtime.policy.class === "resident" || (runtime.policy.warm?.minInstances ?? 0) > 0)]));
  const log = { ensure: [] as string[], stop: [] as string[] };
  const observer = new Observer(production, stubBackend(probes, log));
  await observer.tick();
  const control = new ControlPlane(production, stubBackend(probes, log), observer, { pollIntervalMs: 1, providerSwitchHoldMs: 0 });
  const events: string[] = [];
  let backgroundStarted!: () => void;
  let backgroundStart = new Promise<void>(resolve => { backgroundStarted = resolve; });
  const foregroundReleases: (() => void)[] = [];
  let foregroundStarts = 0;
  const app = createApp({ registry: production, getState: () => observer.getState(), control,
    apiToken: agentApiToken, connectionSigningKey: agentSigningKey, agentConnectionCatalog: catalog,
    connectionPollIntervalMs: 1,
    gatewayFetch: async (input, init) => {
      const path = new URL(input instanceof Request ? input.url : input.toString()).pathname;
      if (path.endsWith("/v1/chat/completions")) {
        const body = JSON.parse(init?.body instanceof Uint8Array ? new TextDecoder().decode(init.body) : String(init?.body));
        const text = body.messages[0]?.content;
        if (text === "background-work") {
          events.push("background-started"); backgroundStarted();
          return await new Promise<Response>((_resolve, reject) => {
            const abort = () => { events.push("background-aborted"); reject(init?.signal?.reason); };
            if (init?.signal?.aborted) abort(); else init?.signal?.addEventListener("abort", abort, { once: true });
          });
        }
        if (text === "foreground-work") {
          events.push("foreground-started"); foregroundStarts += 1;
          await new Promise<void>(resolve => { foregroundReleases.push(resolve); });
        }
      }
      if (path.endsWith("/v1/audio/transcriptions") && init?.body instanceof ReadableStream) {
        await new Response(init.body).arrayBuffer();
      }
      return await validAgentProviderSemanticResponse(input, init);
    },
  });
  const owned = new Set<string>();
  let sequence = 0;
  const create = async (profile: "contextStill" | "lfm2.5") => app.request("/v1/agent-connections", {
    method: "POST", headers: agentHeaders({ "content-type": "application/json", "idempotency-key": `exclusive-${++sequence}`, prefer: "wait=3" }),
    body: JSON.stringify({ profile, audience: "same-host", client: `exclusive-${sequence}`, ttlSeconds: 300,
      ...(profile === "contextStill" ? { providers: ["llm"] } : {}), deploymentPolicy: "existing-only", allowFallback: false }),
  });
  const ready = async (profile: "contextStill" | "lfm2.5") => {
    const response = await create(profile); expect(response.status).toBe(201);
    const connection = publicAgentConnectionSchema.parse(await response.json()); owned.add(connection.id);
    const claim = agentConnectionClaimSchema.parse(await (await app.request(`/v1/agent-connections/${connection.id}/claim`, {
      method: "POST", headers: agentHeaders({ "content-type": "application/json" }), body: JSON.stringify({ format: "openai-provider-v1" }),
    })).json());
    return { connection, claim };
  };
  const chat = (claim: ReturnType<typeof agentConnectionClaimSchema.parse>, text: string) => {
    const provider = claim.providers.find(provider => provider.name === "llm")!;
    return app.request("/v1/chat/completions", { method: "POST", headers: { authorization: `Bearer ${provider.credential.token}`, "content-type": "application/json" },
      body: JSON.stringify({ model: provider.model, messages: [{ role: "user", content: text }], max_tokens: 8 }),
    });
  };
  try {
    const foreground = await ready("lfm2.5");
    expect(foreground.claim.providers.some(provider => provider.name === "context-judgment")).toBe(false);
    expect(log.ensure).not.toContain("ruri-context");
    const background = await ready("contextStill");
    const bg = chat(background.claim, "background-work"); await backgroundStart;
    const fg1 = chat(foreground.claim, "foreground-work");
    for (let i = 0; i < 1000 && foregroundStarts < 1; i++) await Bun.sleep(1);
    expect(foregroundStarts).toBe(1);
    expect(events.slice(0, 3)).toEqual(["background-started", "background-aborted", "foreground-started"]);
    const aborted = await bg; expect(aborted.status).toBe(409);
    expect(await aborted.json()).toMatchObject({ error: { code: "foreground_preempted" } });
    expect(control.getAllocation(background.connection.allocationId)).toMatchObject({ status: "released" });
    const blocked = await create("contextStill"); expect(blocked.status).toBe(409);
    expect(blocked.headers.get("retry-after")).toBe("1");
    expect(await blocked.json()).toMatchObject({ error: { code: "provider_conflict" } });
    const fg2 = chat(foreground.claim, "foreground-work");
    for (let i = 0; i < 1000 && foregroundStarts < 2; i++) await Bun.sleep(1);
    expect(foregroundStarts).toBe(2);
    foregroundReleases[0]!(); const completed1 = await fg1; expect(completed1.status).toBe(200); await completed1.text();
    expect((await create("contextStill")).status).toBe(409);
    foregroundReleases[1]!(); const completed2 = await fg2; expect(completed2.status).toBe(200); await completed2.text();
    const resumed = await ready("contextStill");
    backgroundStart = new Promise(resolve => { backgroundStarted = resolve; });
    const bg2 = chat(resumed.claim, "background-work");
    await backgroundStart;
    const asr = foreground.claim.providers.find(provider => provider.name === "asr")!;
    const form = new FormData(); form.set("model", asr.model); form.set("file", new Blob([await validSemanticWavResponse().arrayBuffer()], { type: "audio/wav" }), "silence.wav");
    const transcription = await app.request("/v1/audio/transcriptions", { method: "POST", headers: { authorization: `Bearer ${asr.credential.token}` }, body: form });
    expect(transcription.status).toBe(200); await transcription.text();
    expect(events.filter(event => event === "background-aborted").length).toBe(1);
    expect(control.getAllocation(resumed.connection.allocationId)?.status).toBe("ready");
    // Audio does not abort an unrelated LLM; explicit cleanup closes this request.
    await app.request(`/v1/agent-connections/${resumed.connection.id}`, { method: "DELETE", headers: agentHeaders() });
    const aborted2 = await bg2; expect(aborted2.status).toBe(401); await aborted2.text();
    expect(events.filter(event => event === "background-aborted").length).toBe(2);
    expect(control.getAllocation(resumed.connection.allocationId)).toMatchObject({ status: "released" });
    const again = await ready("contextStill");
    expect(again.connection.id).not.toBe(background.connection.id);
    for (const runtime of ["ornith15-strix-conversation", "granite-asr", "voicevox-tts", "kittentts-nano"]) expect(log.stop).not.toContain(runtime);
    expect(control.getAllocation(foreground.connection.allocationId)?.status).toBe("ready");
  } finally {
    foregroundReleases.forEach(release => release());
    for (const id of owned) await app.request(`/v1/agent-connections/${id}`, { method: "DELETE", headers: agentHeaders() });
    control.beginDrain();
  }
});

test("claimed image preflight exposes exact contract and retention and never bypasses model or bearer scope", async () => {
  const dir=join(import.meta.dir,"../../../config/local-node");
  const production=loadStubRegistry(dir);const catalog=loadAgentConnectionCatalogForRegistry(dir,production);
  const live = new Set(["ornith15-strix-conversation", "granite-asr", "kittentts-nano", "ruri-system-one", "voicevox-tts", "ruri-v3-130m"]);
  const probes=new Map(production.runtimes.map(runtime=>[runtime.id,probe(runtime.id,live.has(runtime.id))]));
  const log={ensure:[] as string[],stop:[] as string[]};const observer=new Observer(production,stubBackend(probes,log));await observer.tick();
  const control=new ControlPlane(production,stubBackend(probes,log),observer,{idleTtlMs:0});
  let countCalls=0;let promptTokens=20;
  const app=createApp({registry:production,getState:()=>observer.getState(),control,apiToken:agentApiToken,connectionSigningKey:agentSigningKey,agentConnectionCatalog:catalog,
    inferenceAuditMode:"full-required",inferenceAuditRetentionMs:604800000,
    gatewayFetch:async(input,init)=>{
      if(String(input).endsWith("/tokenize")){countCalls++;return Response.json({contractVersion:"llama-chat-token-count.v1",promptTokens,textTokens:promptTokens,imageTokens:0,imageCount:0,engineBuild:"fixture"});}
      return validAgentProviderSemanticResponse(input,init);
    }});
  const discovery=publicAgentProfileListV3Schema.parse(await (await app.request("/v3/agent-profiles?profile=ornith1.5Strix-vision",{headers:agentHeaders()})).json());
  const createdResponse=await app.request("/v1/agent-connections",{method:"POST",headers:agentHeaders({"content-type":"application/json","idempotency-key":"chat-count-contract",prefer:"wait=3"}),body:JSON.stringify({profile:"ornith1.5Strix-vision",audience:"same-host",providers:["llm"],client:"input-count-fixture",ttlSeconds:300,allowFallback:false,deploymentPolicy:"existing-only"})});
  expect(createdResponse.status).toBe(201);const connection=publicAgentConnectionSchema.parse(await createdResponse.json());
  try {
    const claimed=agentConnectionClaimSchema.parse(await (await app.request(`/v1/agent-connections/${connection.id}/claim`,{method:"POST",headers:agentHeaders({"content-type":"application/json"}),body:JSON.stringify({format:"openai-provider-v1"})})).json());
    const provider=claimed.providers.find(p=>p.name==="llm")!;
    if(provider.protocol!=="openai.chat-completions.v1")throw new Error("fixture protocol mismatch");
    expect(provider.chatInput).toEqual(discovery.profiles[0]!.providers.find(p=>p.name==="llm")!.chatInput);
    expect(provider.chatInput).toEqual(connection.providers[0]!.chatInput);
    expect(provider.chatInput!.retention).toMatchObject({inferenceAudit:"full-required",requestPayloadStored:true,maxRetentionSeconds:604800,tokenCountPayloadStored:false});
    const body={model:provider.model,messages:[{role:"user",content:"fixture"}],max_tokens:32};
    const headers={authorization:`Bearer ${provider.credential.token}`,"content-type":"application/json"};
    const requestCount=(value:unknown,auth=headers)=>app.request("/v1/chat/completions/input-tokens",{method:"POST",headers:auth,body:JSON.stringify(value)});
    const result=await requestCount(body);expect(result.status).toBe(200);expect((await result.json() as {fits:boolean}).fits).toBe(true);expect(result.headers.get("cache-control")).toBe("no-store");
    const calls=countCalls;
    expect((await requestCount({...body,model:"other-model"})).status).toBe(400);
    expect((await requestCount(body,{authorization:`Bearer ${agentApiToken}`,"content-type":"application/json"})).status).toBe(401);
    expect(countCalls).toBe(calls);
    promptTokens=300000;
    const excess=await requestCount(body);expect(excess.status).toBe(200);expect((await excess.json() as {fits:boolean}).fits).toBe(false);
    const inference=await app.request("/v1/chat/completions",{method:"POST",headers,body:JSON.stringify(body)});
    expect(inference.status).toBe(400);expect(await inference.json()).toMatchObject({error:{code:"context_budget_exceeded"}});
  } finally {await app.request(`/v1/agent-connections/${connection.id}`,{method:"DELETE",headers:agentHeaders()});}
});


for (const hot of [true, false]) test(`observability covers Broker resolution, admission, readiness for ${hot ? "warm" : "cold"} runtime`, async () => {
  const exporter = new InMemorySpanExporter();
  const metrics = new MetricsRegistry();
  const observability = new Observability(metrics, { exporter, sampleRatio: 1 });
  const { app, control, log } = await makeApp(hot, false, { pollIntervalMs: 1 }, {
    observability, metrics, agentConnectionCatalog: hot ? agentConnectionCatalog : explicitAgentConnectionCatalog, connectionPollIntervalMs: 1,
    gatewayFetch: async () => Response.json({ id: "chatcmpl-observation", object: "chat.completion", created: 1, model: "test-model", choices: [{ index: 0, message: { role: "assistant", content: "ok" }, finish_reason: "stop" }], usage: { prompt_tokens: 10, completion_tokens: 1, total_tokens: 11 }, timings: { prompt_ms: 2, predicted_ms: 3, cache_n: 9 } }),
  });
  try {
    const response = await app.request("/v1/chat/completions", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ model: hot ? "test-model" : "speed-model", messages: [{ role: "user", content: "fixture" }] }) });
    if (!response.ok) throw new Error(await response.text());
    expect(response.status).toBe(200);
    await response.text();
    await observability.provider.forceFlush();
    const spans = exporter.getFinishedSpans();
    for (const stage of ["ingress", "model_resolution", "allocation_admission", "allocation_acquire", "runtime_readiness", "broker_acquire", "execution_wait", "upstream_headers"]) {
      expect(spans.some(span => span.name === `larm.${stage}`)).toBe(true);
    }
    const root = spans.find(span => span.name === "larm.request")!;
    expect(root.attributes["larm.engine.cached_tokens"]).toBe(9);
    expect(root.attributes["larm.engine.prefill_ms"]).toBe(2);
    expect(root.attributes["larm.engine.decode_ms"]).toBe(3);
    expect(log.ensure).toHaveLength(hot ? 0 : 1);
    if (hot) expect(root.attributes["larm.initial_allocation_state"]).toBe("ready");
  } finally { control.beginDrain(); await control.flush(); await observability.shutdown(); }
});

test("game decision claims retain capability and forward inline images through the scoped gateway", async () => {
  const configDir = join(import.meta.dir, "../../../config/local-node");
  const production = loadStubRegistry(configDir);
  const catalog = loadAgentConnectionCatalogForRegistry(configDir, production);
  const probes = new Map(production.runtimes.map(runtime => [runtime.id, probe(runtime.id, runtime.id === "d1-system-one")]));
  const log = { ensure: [] as string[], stop: [] as string[] };
  const backend = stubBackend(probes, log);
  const observer = new Observer(production, backend);
  await observer.tick();
  const control = new ControlPlane(production, backend, observer, { idleTtlMs: 0 });
  let observed: unknown;
  const app = createApp({ registry: production, getState: () => observer.getState(), control,
    apiToken: agentApiToken, connectionSigningKey: agentSigningKey, agentConnectionCatalog: catalog,
    gatewayFetch: async (_input, init) => {
      observed = JSON.parse(init?.body instanceof Uint8Array ? new TextDecoder().decode(init.body) : String(init?.body));
      return Response.json({ model: "d1-3b-game", answers: { action: { type: "choice", choice: "right", confidence: .9 } },
        usage: { input_tokens: 64, output_tokens: 0 } });
    } });
  const created = await app.request("/v1/agent-connections", { method: "POST",
    headers: agentHeaders({ "content-type": "application/json", prefer: "wait=3", "idempotency-key": "d1-claim-capability-regression" }),
    body: JSON.stringify({ profile: "ornith1.5Strix-game", audience: "same-host", providers: ["game-decision"] }) });
  expect(created.status).toBe(201);
  const connection = publicAgentConnectionSchema.parse(await created.json());
  try {
    expect(connection.status).toBe("ready");
    const response = await app.request(`/v1/agent-connections/${connection.id}/claim`, { method: "POST",
      headers: agentHeaders({ "content-type": "application/json" }), body: JSON.stringify({ format: "openai-provider-v1" }) });
    expect(response.status).toBe(200);
    const claim = agentConnectionClaimSchema.parse(await response.json());
    expect(claim.providers).toHaveLength(1);
    const provider = claim.providers[0]!;
    expect(provider).toMatchObject({ name: "game-decision", capability: "decision.game", apiStyle: "larm-system-one", model: "d1-3b-game" });
    const body = { model: provider.model, state: null, images: ["data:image/png;base64,YQ=="],
      questions: { action: { type: "choice", instructions: "Move toward target", criteria: { left: "left", right: "right" } } } };
    const inference = await app.request("/v1/systemone", { method: "POST",
      headers: { authorization: `Bearer ${provider.credential.token}`, "content-type": "application/json" }, body: JSON.stringify(body) });
    expect(inference.status).toBe(200);
    expect(await inference.json()).toMatchObject({ answers: { action: { choice: "right" } } });
    expect(observed).toEqual(body);
  } finally {
    await app.request(`/v1/agent-connections/${connection.id}`, { method: "DELETE", headers: agentHeaders() });
  }
});


test("mesh library remains protected by Control credentials when discovery is anonymous", async () => {
  const { app } = await makeApp(true, false, {}, { apiToken: agentApiToken, allowAnonymousAgentConnections: true });
  expect((await app.request("/v1/3d/assets")).status).toBe(401);
  expect((await app.request("/v1/3d/assets", { headers: { authorization: "Bearer larm_conn_v1.invalid" } })).status).toBe(401);
  expect((await app.request("/v1/3d/assets", { headers: agentHeaders() })).status).toBe(503);
});

test("image imports require Control auth, reject Provider credentials, and never acquire a runtime", async () => {
  const key = "9bcfdd0f-d2ee-4551-8080-761c04e634cc";
  const receipt = { requestId: key, status: "pending", createdAt: "2026-10-18T00:00:00.000Z", expiresAt: "2026-10-25T00:00:00.000Z", statusUrl: `/v1/image-imports/${key}` };
  let calls = 0;
  const manager = { ready: true, import: async () => { calls++; return { status: 202, receipt }; }, receipt: async () => receipt } as unknown as import("./image-import-manager").ImageImportManager;
  const { app, log } = await makeApp(true, false, {}, { apiToken: "control", imageImportManager: manager });
  const upload = (token?: string) => {
    const body = new FormData(); body.append("file", new Blob(["pixels"], { type: "image/webp" }), "private.webp");
    return app.request("/v1/image-artifacts/imports", { method: "POST", headers: { ...(token ? { authorization: `Bearer ${token}` } : {}), "idempotency-key": key }, body });
  };
  expect((await upload()).status).toBe(401); expect((await upload("larm_conn_v1.fake")).status).toBe(401);
  expect((await upload("control")).status).toBe(202); expect(calls).toBe(1);
  expect((await app.request(receipt.statusUrl)).status).toBe(401);
  expect((await app.request(receipt.statusUrl, { headers: { authorization: "Bearer control" } })).status).toBe(200);
  expect(log.ensure).toHaveLength(0);
  const missingAuthConfig = (await makeApp(true, false, {}, { imageImportManager: manager })).app;
  expect((await missingAuthConfig.request(receipt.statusUrl)).status).toBe(503);
});
