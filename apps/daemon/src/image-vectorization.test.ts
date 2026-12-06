import { expect, test } from "bun:test";
import { randomBytes, randomUUID } from "node:crypto";
import { loadRegistry, loadAgentConnectionCatalogForRegistry, imageVectorizationProbe, type ProviderInstance } from "@larm/core";
import type { RuntimeBackend, RuntimeHealth } from "@larm/backends";
import { LarmClient, LarmApiError, type ImageVectorizationAgentProvider } from "../../../packages/client/src/index";
import { createApp } from "./app";
import { ControlPlane } from "./controller";
import { Observer } from "./observer";

test("vectorization Provider discovery, actual-image readiness, scoped validation, upstream failures and revocation", async () => {
  const directory = new URL("../../../config/local-node", import.meta.url).pathname;
  const registry = loadRegistry(directory);
  const catalog = loadAgentConnectionCatalogForRegistry(directory, registry);
  const runtime = registry.runtimes.find(r => r.id === "unlimited-svg")!;
  let mode = "valid", seenImages = 0;
  let enter: () => void = () => {}, resume: () => void = () => {};
  let hold = Promise.resolve();
  const peer = Bun.serve({ hostname: "127.0.0.1", port: 0, fetch: async req => {
    const b = await req.json() as any;
    expect(b.image).toStartWith("data:image/png;base64,"); seenImages++;
    const activeMode = b.maxNewTokens === 1024 ? "valid" : mode;
    if (activeMode === "hold") { enter(); await hold; }
    if (activeMode === "text") return new Response("wrong", { headers: { "content-type": "text/plain" } });
    if (activeMode === "json") return new Response("{broken", { headers: { "content-type": "application/json" } });
    if (activeMode === "large") return Response.json({ svg: "a".repeat(8 * 1024 * 1024) });
    if (activeMode === "busy") return Response.json({ error: { code: "provider_busy", message: "provider_busy" } }, { status: 429 });
    return Response.json({ contractVersion: "larm.image-vectorization.v1", model: activeMode === "wrong" ? "wrong" : b.model,
      modelRevision: "a".repeat(40), image: { width: 128, height: 128, orientation: "exif-normalized" },
      svg: activeMode === "unsafe" ? '<svg xmlns="http://www.w3.org/2000/svg"><script/></svg>' : '<svg xmlns="http://www.w3.org/2000/svg"><circle r="20"/></svg>',
      truncated: activeMode === "truncated", usage: { inputTokens: 1060, outputTokens: 100 },
      timings: { preprocessMs: 1, inferenceMs: 8, promptMs: 5, generationMs: 2, tokensPerSecond: 200, totalMs: 10 },
      execution: { backend: "llama.cpp", llmDevice: "ROCm0", visionDevice: "ROCm0", quantization: "Q8_0", projector: "BF16", imageSize: 2048, flashAttention: true, visionFlashAttention: false } });
  } });
  runtime.deployment.endpoint = `http://127.0.0.1:${peer.port}`;
  const health = (): RuntimeHealth => ({ runtimeId: runtime.id, service: "Running", listening: true, healthOk: true, busy: false });
  const stopped: string[] = [];
  let instance: ProviderInstance;
  const backend: RuntimeBackend = {
    list: async () => [health()], health: async () => health(), ensure: async () => health(), stop: async id => { stopped.push(id); },
    ensureInstance: async revision => {
      instance = { id: "vision-instance", runtimeId: runtime.id, revision: revision.revision, generation: 1, node: runtime.node,
        endpoint: runtime.deployment.endpoint, backendEndpoint: runtime.deployment.endpoint, status: "HOT", createdAt: new Date().toISOString() };
      return instance;
    },
    healthInstance: async () => ({ ...instance, ...health() }),
    drainInstance: async () => {}, stopInstance: async () => { stopped.push(runtime.id); },
  };
  const observer = new Observer(registry, backend); await observer.tick();
  const control = new ControlPlane(registry, backend, observer, { idleTtlMs: 60_000, pollIntervalMs: 1 });
  const apiToken = randomUUID();
  let clock = Date.now();
  const app = createApp({ registry, getState: () => observer.getState(), control, apiToken,
    now: () => clock,
    connectionSigningKey: randomBytes(32), promptRetentionKey: randomBytes(32).toString("hex"),
    agentConnectionCatalog: catalog, connectionPollIntervalMs: 1, gatewayFetch: fetch, providerProbeTimeoutMs: 3000 });
  const server = Bun.serve({ hostname: "127.0.0.1", port: 0, fetch: app.fetch });
  const base = `http://127.0.0.1:${server.port}`;
  catalog.audiences.find(a => a.id === "same-host")!.baseUrl = `${base}/v1`;
  const client = new LarmClient({ baseUrl: base, apiToken });
  let id: string | undefined;
  try {
    const list = await client.listAgentProfilesV3("imageVectorization");
    expect(list.profiles[0]?.providers[0]).toMatchObject({ protocol: "larm.image-vectorization.v1", endpoint: "/v1/images/vectorize" });
    const created = await client.createAgentConnection({ profile: "imageVectorization", audience: "same-host", ttlSeconds: 300 });
    id = created.id;
    const ready = await client.waitForAgentConnection(created, { timeoutMs: 3000, pollIntervalMs: 1 });
    const claim = await client.claimAgentConnection(ready.id);
    const provider = claim.providers[0] as ImageVectorizationAgentProvider;
    expect(provider.apiStyle).toBe("larm-image-vectorization");
    expect(seenImages).toBeGreaterThan(0);
    clock += 11_000;
    expect(await client.getAgentConnection(ready.id)).toMatchObject({ status: "ready",
      providers: [{ name: "vectorization", readiness: "ready", claimable: false }] });
    const beforeReclaim = seenImages;
    expect((await client.claimAgentConnection(ready.id)).providers[0]?.apiStyle).toBe("larm-image-vectorization");
    expect(seenImages).toBeGreaterThan(beforeReclaim);
    expect((await client.getAgentConnection(ready.id)).providers[0]?.claimable).toBe(true);
    const input = { ...imageVectorizationProbe(provider.model), maxNewTokens: 2048 };
    expect((await client.vectorize(provider, input)).svg).toContain("<circle");
    const raw = (body: unknown, token = provider.credential.token) => fetch(provider.endpoint, {
      method: "POST", headers: { authorization: `Bearer ${token}`, "content-type": "application/json" }, body: JSON.stringify(body),
    });
    const before = seenImages;
    expect((await raw({ ...input, model: "other" })).status).toBe(400);
    expect((await raw({ ...input, image: "https://example.com/image.png" })).status).toBe(400);
    expect((await raw({...input,prompt:"override"})).status).toBe(400);
    expect((await raw(input, apiToken)).status).toBeGreaterThanOrEqual(400);
    const invalidJson = await fetch(provider.endpoint, { method: "POST", headers: { authorization: `Bearer ${provider.credential.token}`, "content-type": "application/json" }, body: "{broken" });
    expect(invalidJson.status).toBe(400);
    expect(seenImages).toBe(before);
    for (const failure of ["text", "json", "large", "wrong", "unsafe", "truncated"]) {
      mode = failure;
      await expect(client.vectorize(provider, input)).rejects.toBeInstanceOf(LarmApiError);
    }
    mode = "busy";
    await expect(client.vectorize(provider, input)).rejects.toMatchObject({ status: 429 });
    mode = "hold";
    const entered = new Promise<void>(resolve => { enter = resolve; });
    hold = new Promise<void>(resolve => { resume = resolve; });
    const pending = client.vectorize(provider, input);
    await entered;
    const stopsBefore = stopped.length;
    clock += 61_000;
    expect((await client.getAgentConnection(ready.id)).status).toBe("ready");
    expect(stopped).toHaveLength(stopsBefore);
    resume();
    expect((await pending).svg).toContain("<circle");
    await client.releaseAgentConnection(id); id = undefined;
    await Bun.sleep(0);
    expect(stopped).toContain(runtime.id);
    expect((await raw(input)).status).toBe(401);
    expect(await fetch(`${base}/v1/images/vectorize`, { method: "POST", body: "{}" }).then(r => r.status)).toBe(401);
  } finally {
    resume();
    if (id) await client.releaseAgentConnection(id).catch(() => {});
    control.beginDrain(); await control.flush(); server.stop(true); peer.stop(true);
  }
}, 10_000);

test("v2 trace discovery, SDK, scoped gateway, semantic readiness and release", async () => {
  const directory = new URL("../../../config/local-node", import.meta.url).pathname;
  const registry = loadRegistry(directory);
  const catalog = loadAgentConnectionCatalogForRegistry(directory, registry);
  const runtime = registry.runtimes.find(r => r.id === "vtracer")!;
  let mode = "valid", seenImages = 0;
  let enter: () => void = () => {}, resume: () => void = () => {};
  let hold = Promise.resolve();
  const peer = Bun.serve({ hostname: "127.0.0.1", port: 0, fetch: async req => {
    const b = await req.json() as any;
    expect(b.image).toStartWith("data:image/png;base64,"); seenImages++;
    const activeMode = mode;
    if (activeMode === "hold") { enter(); await hold; }
    if (activeMode === "text") return new Response("wrong", { headers: { "content-type": "text/plain" } });
    if (activeMode === "json") return new Response("{broken", { headers: { "content-type": "application/json" } });
    if (activeMode === "large") return Response.json({ svg: "a".repeat(8 * 1024 * 1024) });
    if (activeMode === "busy") return Response.json({ error: { code: "provider_busy", message: "provider_busy" } }, { status: 429 });
    const {traceFixture}=await import("../../../packages/core/src/image-vectorization-fixtures");
    const result=traceFixture();
    return Response.json({...result,model:activeMode==="wrong"?"wrong":b.model,
      svg:activeMode==="unsafe"?'<svg xmlns="http://www.w3.org/2000/svg"><script/></svg>':result.svg,
      truncated:activeMode==="truncated"});
  } });
  runtime.deployment.endpoint = `http://127.0.0.1:${peer.port}`;
  const health = (): RuntimeHealth => ({ runtimeId: runtime.id, service: "Running", listening: true, healthOk: true, busy: false });
  const stopped: string[] = [];
  let instance: ProviderInstance;
  const backend: RuntimeBackend = {
    list: async () => [health()], health: async () => health(), ensure: async () => health(), stop: async id => { stopped.push(id); },
    ensureInstance: async revision => {
      instance = { id: "vision-instance", runtimeId: runtime.id, revision: revision.revision, generation: 1, node: runtime.node,
        endpoint: runtime.deployment.endpoint, backendEndpoint: runtime.deployment.endpoint, status: "HOT", createdAt: new Date().toISOString() };
      return instance;
    },
    healthInstance: async () => ({ ...instance, ...health() }),
    drainInstance: async () => {}, stopInstance: async () => { stopped.push(runtime.id); },
  };
  const observer = new Observer(registry, backend); await observer.tick();
  const control = new ControlPlane(registry, backend, observer, { idleTtlMs: 60_000, pollIntervalMs: 1 });
  const apiToken = randomUUID();
  let clock = Date.now();
  const app = createApp({ registry, getState: () => observer.getState(), control, apiToken,
    now: () => clock,
    connectionSigningKey: randomBytes(32), promptRetentionKey: randomBytes(32).toString("hex"),
    agentConnectionCatalog: catalog, connectionPollIntervalMs: 1, gatewayFetch: fetch, providerProbeTimeoutMs: 3000 });
  const server = Bun.serve({ hostname: "127.0.0.1", port: 0, fetch: app.fetch });
  const base = `http://127.0.0.1:${server.port}`;
  catalog.audiences.find(a => a.id === "same-host")!.baseUrl = `${base}/v1`;
  const client = new LarmClient({ baseUrl: base, apiToken });
  let id: string | undefined;
  try {
    const list = await client.listAgentProfilesV3("imageVectorizationTrace");
    expect(list.profiles[0]?.providers[0]).toMatchObject({ protocol: "larm.image-vectorization.v2", endpoint: "/v2/images/vectorize" });
    const created = await client.createAgentConnection({ profile: "imageVectorizationTrace", audience: "same-host", ttlSeconds: 300 });
    id = created.id;
    const ready = await client.waitForAgentConnection(created, { timeoutMs: 3000, pollIntervalMs: 1 });
    const claim = await client.claimAgentConnection(ready.id);
    const provider = claim.providers[0] as ImageVectorizationAgentProvider;
    expect(provider.apiStyle).toBe("larm-image-vectorization");
    expect(seenImages).toBeGreaterThan(0);
    clock += 11_000;
    expect(await client.getAgentConnection(ready.id)).toMatchObject({ status: "ready",
      providers: [{ name: "vectorization", readiness: "ready", claimable: false }] });
    const beforeReclaim = seenImages;
    expect((await client.claimAgentConnection(ready.id)).providers[0]?.apiStyle).toBe("larm-image-vectorization");
    expect(seenImages).toBeGreaterThan(beforeReclaim);
    expect((await client.getAgentConnection(ready.id)).providers[0]?.claimable).toBe(true);
    const input = {model:"vtracer" as const,image:imageVectorizationProbe("vtracer").image};
    expect((await client.vectorizeV2(provider, input)).svg).toContain("<circle");
    const raw = (body: unknown, token = provider.credential.token) => fetch(provider.endpoint, {
      method: "POST", headers: { authorization: `Bearer ${token}`, "content-type": "application/json" }, body: JSON.stringify(body),
    });
    const before = seenImages;
    expect((await raw({ ...input, model: "other" })).status).toBe(400);
    expect((await raw({ ...input, image: "https://example.com/image.png" })).status).toBe(400);
    expect((await raw({...input,prompt:"override"})).status).toBe(400);
    expect((await raw(input, apiToken)).status).toBeGreaterThanOrEqual(400);
    const invalidJson = await fetch(provider.endpoint, { method: "POST", headers: { authorization: `Bearer ${provider.credential.token}`, "content-type": "application/json" }, body: "{broken" });
    expect(invalidJson.status).toBe(400);
    expect(seenImages).toBe(before);
    for (const failure of ["text", "json", "large", "wrong", "unsafe", "truncated"]) {
      mode = failure;
      await expect(client.vectorizeV2(provider, input)).rejects.toBeInstanceOf(LarmApiError);
    }
    mode = "busy";
    await expect(client.vectorizeV2(provider, input)).rejects.toMatchObject({ status: 429 });
    mode = "hold";
    const entered = new Promise<void>(resolve => { enter = resolve; });
    hold = new Promise<void>(resolve => { resume = resolve; });
    const pending = client.vectorizeV2(provider, input);
    await entered;
    const stopsBefore = stopped.length;
    clock += 61_000;
    expect((await client.getAgentConnection(ready.id)).status).toBe("ready");
    expect(stopped).toHaveLength(stopsBefore);
    resume();
    expect((await pending).svg).toContain("<circle");
    await client.releaseAgentConnection(id); id = undefined;
    await Bun.sleep(0);
    expect(stopped).toContain(runtime.id);
    expect((await raw(input)).status).toBe(401);
    expect(await fetch(`${base}/v2/images/vectorize`, { method: "POST", body: "{}" }).then(r => r.status)).toBe(401);
  } finally {
    resume();
    if (id) await client.releaseAgentConnection(id).catch(() => {});
    control.beginDrain(); await control.flush(); server.stop(true); peer.stop(true);
  }
}, 10_000);
