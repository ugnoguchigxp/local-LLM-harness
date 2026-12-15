import { expect, test } from "bun:test";
import { gzipSync } from "node:zlib";
import {
  parseAgentConnectionCatalog,
  saaaServiceHarnessSchema,
  type Registry,
} from "@larm/core";
import type { RuntimeBackend, RuntimeHealth } from "@larm/backends";
import { createApp, type AppDeps } from "./app";
import { ControlPlane } from "./controller";
import { speechWebsocket } from "./speech-socket";
import { Observer } from "./observer";

const runtime = (
  id: string,
  capability: string,
  protocol: Registry["runtimes"][number]["protocol"],
  port: number,
) => ({
  id,
  capability: [capability],
  protocol,
  backend: "systemd" as const,
  node: "local-node",
  policy: { class: "resident" as const },
  ...(id === "voicevox" ? { speech: { style: true,
    speed: { minimum: 0.5, maximum: 2, default: 1 },
    pitch_scale: { minimum: -0.15, maximum: 0.15, default: 0 },
    intonation_scale: { minimum: 0, maximum: 2, default: 1 } } } : {}),
  resources: {
    estimatedMemoryGB: 1,
    maxConcurrentRequests: 1,
    maxQueuedRequests: 0,
    queueTimeoutMs: 100,
  },
  deployment: {
    service: `${id}.service`,
    healthPort: port,
    endpoint: `http://127.0.0.1:${port}`,
  },
});

const registry: Registry = {
  nodes: [{
    id: "local-node",
    endpoint: "http://127.0.0.1",
    resources: { memoryTotalGB: 128, reservedMemoryGB: 16 },
  }],
  runtimes: [
    runtime("qwen-general", "llm.general", "openai.chat-completions.v1", 8080),
    runtime("qwen-asr", "speech.stt", "openai.audio-transcriptions.v1", 8081),
    runtime("voicevox", "speech.tts", "openai.audio-speech.v1", 8084),
    { ...runtime("audio8", "speech.tts", "openai.audio-speech.v1", 8095), speech: {
      style: false, speed: { minimum: 1, maximum: 1, default: 1 },
      pitch_scale: { minimum: 0, maximum: 0, default: 0 }, intonation_scale: { minimum: 1, maximum: 1, default: 1 } } },
    runtime("qwen-tts", "speech.tts.expressive", "openai.audio-speech.v1", 8082),
  ],
  profiles: [],
  routes: [
    { id: "llm-default", capabilities: ["llm.general"], explicitOnly: false, candidates: [{ runtime: "qwen-general", purpose: "primary" }] },
    { id: "stt-default", capabilities: ["speech.stt"], explicitOnly: false, candidates: [{ runtime: "qwen-asr", purpose: "primary" }] },
    { id: "stt-qwen", capabilities: ["speech.stt"], explicitOnly: true, candidates: [{ runtime: "qwen-asr", purpose: "primary" }] },
    { id: "tts-audio8", capabilities: ["speech.tts"], explicitOnly: true, candidates: [{ runtime: "audio8", purpose: "primary" }] },
    { id: "tts-default", capabilities: ["speech.tts"], explicitOnly: false, candidates: [{ runtime: "voicevox", purpose: "primary" }] },
    { id: "tts-expressive", capabilities: ["speech.tts.expressive"], explicitOnly: true, candidates: [{ runtime: "qwen-tts", purpose: "primary" }] },
  ],
};

const speechAgentCatalog = parseAgentConnectionCatalog({
  version: 1,
  defaultAgentProfile: "voice",
  audiences: {
    loopback: { network: "loopback", baseUrl: "http://127.0.0.1:9810/v1" },
  },
  agentProfiles: {
    voice: {
      description: "Default speech provider",
      providers: [{
        name: "tts",
        capability: "speech.tts",
        route: "tts-default",
        publicModel: "voicevox-core",
        readiness: "tts-speech",
      }],
    },
    audio8: {
      description: "Temporary Audio8 speech provider",
      providers: [{ name: "tts", capability: "speech.tts", route: "tts-audio8",
        publicModel: "audio8-tts-realistic-0.6b", readiness: "tts-speech" }],
    },
    expressive: {
      description: "Expressive speech provider",
      providers: [{ name: "tts", capability: "speech.tts.expressive", route: "tts-expressive",
        publicModel: "qwen3-tts-expressive", readiness: "tts-speech" }],
    },
    asr: {
      description: "Explicit ASR provider",
      providers: [{
        name: "asr",
        capability: "speech.stt",
        route: "stt-qwen",
        publicModel: "qwen3-asr-1.7b",
        readiness: "stt-transcription",
      }],
    },
  },
}, registry);

async function makeSpeechApp(options: Partial<AppDeps>, registryForTest = registry, catalog = speechAgentCatalog) {
  const health = (id: string): RuntimeHealth => ({
    runtimeId: id,
    service: "Running",
    listening: true,
    healthOk: true,
    busy: false,
    httpStatus: 200,
  });
  const backend: RuntimeBackend = {
    list: async () => registryForTest.runtimes.map((candidate) => health(candidate.id)),
    health: async (id) => health(id),
    ensure: async (candidate) => health(candidate.id),
    stop: async () => undefined,
  };
  const observer = new Observer(registryForTest, backend);
  await observer.tick();
  const control = new ControlPlane(registryForTest, backend, observer, {
    bootEpoch: "epoch-speech",
    random: () => crypto.randomUUID(),
  });
  return createApp({
    registry: registryForTest,
    getState: () => observer.getState(),
    control,
    identity: {
      version: "test",
      releaseCommit: "development",
      configRevision: "test",
      bootEpoch: "epoch-speech",
    },
    agentConnectionCatalog: catalog,
    ...options,
  });
}

async function allocate(app: ReturnType<typeof createApp>, requirements: object[], token?: string) {
  const response = await app.request("/v1/allocations", {
    method: "POST",
    headers: { "content-type": "application/json", ...(token ? { authorization: `Bearer ${token}` } : {}) },
    body: JSON.stringify({ requirements }),
  });
  expect(response.status).toBe(200);
  return ((await response.json()) as { id: string }).id;
}

test("streaming ASR reports invalid gzip and expanded size limits as request errors", async () => {
  const app = await makeSpeechApp({ speechMaxBodyBytes: 1024, gatewayFetch: async (_url, init) => {
    await new Response(init?.body).bytes();
    return Response.json({ text: "" });
  } });
  for (const [body, status] of [[Buffer.from("invalid gzip"), 400], [gzipSync("a".repeat(2048)), 413]] as const) {
    const response = await app.request("/v1/audio/transcriptions", {
      method: "POST", headers: { "content-encoding": "gzip", "content-type": "multipart/form-data; boundary=asr" }, body,
    });
    expect(response.status).toBe(status);
    await response.body?.cancel();
  }
});

test("Service Harness advertises batch ASR on the request origin without requiring Bearer", async () => {
  const app = await makeSpeechApp({ apiToken: "control-token" });
  const response = await app.request("http://provider.test:9810/v1/services");
  expect(response.status).toBe(200);
  expect(response.headers.get("cache-control")).toBe("no-store");
  expect(saaaServiceHarnessSchema.parse(await response.json())).toEqual({
    contractVersion: "saaa-service-harness.v2",
    revision: "test",
    services: [{
      capability: "asr",
      protocol: "openai.audio-transcriptions.v1",
      baseUrl: "http://provider.test:9810/v1",
      model: "qwen3-asr-1.7b",
      language: "auto",
      healthUrl: "http://provider.test:9810/v1/services/asr/health",
    }],
  });
  const health = await app.request("http://provider.test:9810/v1/services/asr/health");
  expect(health.status).toBe(200);
  expect(await health.json()).toEqual({ status: "ok", model: "qwen3-asr-1.7b" });
});

test("Service Harness authentication switch requires Bearer only when enabled", async () => {
  const app = await makeSpeechApp({
    apiToken: "control-token",
    serviceHarnessAuthEnabled: true,
  });
  expect((await app.request("/v1/services")).status).toBe(401);
  expect((await app.request("/v1/services", {
    headers: { authorization: "Bearer wrong" },
  })).status).toBe(401);
  expect((await app.request("/v1/services", {
    headers: { authorization: "Bearer control-token" },
  })).status).toBe(200);
  expect((await app.request("/v1/audio/transcriptions", {
    method: "POST",
    body: "audio",
  })).status).toBe(401);
});

test("Service Harness batch ASR proxies without an allocation when authentication is off", async () => {
  let target = "";
  let uploaded = "";
  const app = await makeSpeechApp({
    apiToken: "control-token",
    gatewayFetch: async (input, init) => {
      target = String(input);
      uploaded = await new Response(init?.body).text();
      return Response.json({ text: "到達しました" });
    },
  });
  const response = await app.request("/v1/audio/transcriptions", {
    method: "POST",
    headers: { "content-type": "multipart/form-data; boundary=test" },
    body: "--test\r\ncontent\r\n--test--\r\n",
  });
  expect(response.status).toBe(200);
  expect(await response.json()).toEqual({ text: "到達しました" });
  expect(target).toBe("http://127.0.0.1:8081/v1/audio/transcriptions");
  expect(uploaded).toContain("content");
  expect((await app.request("/v1/audio/transcriptions", {
    method: "POST",
    headers: { "x-larm-allocation-id": "alloc_existing" },
    body: "audio",
  })).status).toBe(401);
  expect((await app.request("/v1/audio/transcriptions", {
    method: "POST",
    headers: { authorization: "Bearer wrong" },
    body: "audio",
  })).status).toBe(401);
});

test("standard Bearer transcription resolves its model without an allocation header", async () => {
  let target = "";
  let internalHeader: string | null = "unexpected";
  let uploadedModel = "";
  const app = await makeSpeechApp({
    apiToken: "control-token",
    gatewayFetch: async (input, init) => {
      target = String(input);
      internalHeader = new Headers(init?.headers).get("x-larm-allocation-id");
      const request = new Response(init?.body, {
        headers: { "content-type": new Headers(init?.headers).get("content-type") ?? "" },
      });
      uploadedModel = String((await request.formData()).get("model"));
      return Response.json({ text: "", language: "" });
    },
  });
  const form = new FormData();
  form.append("model", "qwen3-asr-1.7b");
  form.append("file", new Blob(["audio"], { type: "audio/wav" }), "sample.wav");
  const response = await app.request("/v1/audio/transcriptions", {
    method: "POST",
    headers: { authorization: "Bearer control-token" },
    body: form,
  });

  expect(response.status).toBe(200);
  expect(await response.json()).toEqual({ text: "" });
  expect(target).toBe("http://127.0.0.1:8081/v1/audio/transcriptions");
  expect(uploadedModel).toBe("qwen3-asr-1.7b");
  expect(internalHeader).toBeNull();
});

test("standard transcription rejects a successful upstream response with an invalid public contract", async () => {
  const app = await makeSpeechApp({
    apiToken: "control-token",
    gatewayFetch: async () => Response.json({ transcript: "wrong field" }),
  });
  const form = new FormData();
  form.append("model", "qwen3-asr-1.7b");
  form.append("file", new Blob(["audio"], { type: "audio/wav" }), "sample.wav");
  const response = await app.request("/v1/audio/transcriptions", {
    method: "POST",
    headers: { authorization: "Bearer control-token" },
    body: form,
  });

  expect(response.status).toBe(502);
  expect(await response.json()).toEqual({
    error: expect.objectContaining({ code: "upstream_response_invalid", type: "server_error" }),
  });
});

test("standard Bearer speech resolves its model and rejects a model for another protocol", async () => {
  const targets: string[] = [];
  const app = await makeSpeechApp({
    apiToken: "control-token",
    gatewayFetch: async (input) => {
      targets.push(String(input));
      return new Response("RIFF", { headers: { "content-type": "audio/wav" } });
    },
  });
  const response = await app.request("/v1/audio/speech", {
    method: "POST",
    headers: {
      authorization: "Bearer control-token",
      "content-type": "application/json",
    },
    body: JSON.stringify({ model: "voicevox-core", input: "こんにちは", voice: "1" }),
  });
  expect(response.status).toBe(200);
  expect(await response.text()).toBe("RIFF");
  expect(targets).toEqual(["http://127.0.0.1:8084/v1/audio/speech"]);

  const mismatch = await app.request("/v1/audio/speech", {
    method: "POST",
    headers: {
      authorization: "Bearer control-token",
      "content-type": "application/json",
    },
    body: JSON.stringify({ model: "qwen3-asr-1.7b", input: "wrong endpoint" }),
  });
  expect(mismatch.status).toBe(404);
  expect(await mismatch.json()).toEqual({
    error: expect.objectContaining({ code: "model_not_found", param: "model" }),
  });
  expect(targets).toHaveLength(1);
});

test("standard speech forwards bounded VOICEVOX style and prosody controls", async () => {
  let forwarded: unknown;
  const app = await makeSpeechApp({
    apiToken: "control-token",
    gatewayFetch: async (_input, init) => {
      forwarded = JSON.parse(await new Response(init?.body).text());
      return new Response("RIFF", { headers: { "content-type": "audio/wav" } });
    },
  });
  const response = await app.request("/v1/audio/speech", {
    method: "POST",
    headers: {
      authorization: "Bearer control-token",
      "content-type": "application/json",
    },
    body: JSON.stringify({
      model: "voicevox-core",
      input: "こんにちは",
      voice: "Shikoku_Metan",
      style: "sweet",
      speed: 1.1,
      pitch_scale: 0.03,
      intonation_scale: 1.2,
      response_format: "wav",
    }),
  });

  expect(response.status).toBe(200);
  expect(forwarded).toEqual({
    model: "voicevox-core",
    input: "こんにちは",
    voice: "Shikoku_Metan",
    style: "sweet",
    speed: 1.1,
    pitch_scale: 0.03,
    intonation_scale: 1.2,
    response_format: "wav",
  });
});

test("speech rejects out-of-range controls and VOICEVOX-only fields on other models", async () => {
  let calls = 0;
  const app = await makeSpeechApp({
    apiToken: "control-token",
    gatewayFetch: async () => {
      calls += 1;
      return new Response("RIFF", { headers: { "content-type": "audio/wav" } });
    },
  });
  const request = (body: object) => app.request("/v1/audio/speech", {
    method: "POST",
    headers: {
      authorization: "Bearer control-token",
      "content-type": "application/json",
    },
    body: JSON.stringify(body),
  });

  const range = await request({ model: "voicevox-core", input: "test", pitch_scale: 0.2 });
  expect(range.status).toBe(400);
  expect(await range.json()).toEqual({
    error: expect.objectContaining({ code: "invalid_request", param: "pitch_scale" }),
  });

  const speed = await request({ model: "voicevox-core", input: "test", speed: 2.1 });
  expect(speed.status).toBe(400);
  expect(await speed.json()).toEqual({
    error: expect.objectContaining({ code: "invalid_request", param: "speed" }),
  });

  const unsupported = await request({
    model: "qwen3-tts-expressive",
    input: "test",
    intonation_scale: 1.2,
  });
  expect(unsupported.status).toBe(400);
  expect(await unsupported.json()).toEqual({
    error: expect.objectContaining({ code: "unsupported_parameter", param: "intonation_scale" }),
  });
  expect(calls).toBe(0);
});

test("standard speech rejects an upstream media type that disagrees with response_format", async () => {
  const app = await makeSpeechApp({
    apiToken: "control-token",
    gatewayFetch: async () => Response.json({ error: "not audio" }),
  });
  const response = await app.request("/v1/audio/speech", {
    method: "POST",
    headers: {
      authorization: "Bearer control-token",
      "content-type": "application/json",
    },
    body: JSON.stringify({ model: "voicevox-core", input: "こんにちは", response_format: "wav" }),
  });

  expect(response.status).toBe(502);
  expect(await response.json()).toEqual({
    error: expect.objectContaining({ code: "upstream_response_format_mismatch", type: "server_error" }),
  });
});

test("standard Bearer voice discovery resolves the model from the query without a GET body", async () => {
  let target = "";
  let method = "";
  let body: RequestInit["body"] = "unexpected";
  const app = await makeSpeechApp({
    apiToken: "control-token",
    gatewayFetch: async (input, init) => {
      target = String(input);
      method = init?.method ?? "";
      body = init?.body;
      return Response.json({ voices: [{ id: "Kasukabe_Tsumugi", name: "Kasukabe_Tsumugi" }] });
    },
  });

  const response = await app.request("/v1/audio/voices?model=voicevox-core", {
    headers: { authorization: "Bearer control-token" },
  });

  expect(response.status).toBe(200);
  expect(await response.json()).toEqual({
    voices: [{ id: "Kasukabe_Tsumugi", name: "Kasukabe_Tsumugi" }],
  });
  expect(target).toBe("http://127.0.0.1:8084/v1/audio/voices?model=voicevox-core");
  expect(method).toBe("GET");
  expect(body).toBeUndefined();
});

test("voice discovery rejects an invalid upstream catalog", async () => {
  const app = await makeSpeechApp({
    apiToken: "control-token",
    gatewayFetch: async () => Response.json({ voices: [{ name: "missing-id" }] }),
  });
  const response = await app.request("/v1/audio/voices?model=voicevox-core", {
    headers: { authorization: "Bearer control-token" },
  });
  expect(response.status).toBe(502);
  expect(await response.json()).toEqual({
    error: expect.objectContaining({ code: "upstream_response_invalid" }),
  });
});

test("standard Bearer voice discovery requires exactly one model query parameter", async () => {
  const app = await makeSpeechApp({
    apiToken: "control-token",
    gatewayFetch: async () => Response.json({ voices: [] }),
  });
  const headers = { authorization: "Bearer control-token" };

  const missing = await app.request("/v1/audio/voices", { headers });
  expect(missing.status).toBe(400);
  expect(await missing.json()).toEqual({
    error: expect.objectContaining({ code: "invalid_request", param: "model" }),
  });

  const duplicate = await app.request(
    "/v1/audio/voices?model=voicevox-core&model=voicevox-core",
    { headers },
  );
  expect(duplicate.status).toBe(400);

  const unexpected = await app.request(
    "/v1/audio/voices?model=voicevox-core&extra=true",
    { headers },
  );
  expect(unexpected.status).toBe(400);
});

test("standard Bearer speech accepts parameterized PCM media types", async () => {
  const app = await makeSpeechApp({
    apiToken: "control-token",
    gatewayFetch: async () => new Response(new Uint8Array([0, 1]), {
      headers: {
        "content-type": "audio/pcm;rate=24000;channels=1;format=s16le",
        "x-audio-sample-rate": "24000",
        "x-audio-sample-format": "s16le",
      },
    }),
  });
  const response = await app.request("/v1/audio/speech", {
    method: "POST",
    headers: {
      authorization: "Bearer control-token",
      "content-type": "application/json",
    },
    body: JSON.stringify({
      model: "voicevox-core",
      input: "接続を確認しました。",
      voice: "Kasukabe_Tsumugi",
      response_format: "pcm",
    }),
  });

  expect(response.status).toBe(200);
  expect(response.headers.get("content-type")).toBe("audio/pcm;rate=24000;channels=1;format=s16le");
  expect(response.headers.get("x-audio-sample-rate")).toBe("24000");
  expect(response.headers.get("x-audio-sample-format")).toBe("s16le");
  expect(new Uint8Array(await response.arrayBuffer())).toEqual(new Uint8Array([0, 1]));
});

test("standard Bearer speech supplies the fixed PCM metadata when upstream omits it", async () => {
  const app = await makeSpeechApp({
    apiToken: "control-token",
    gatewayFetch: async () => new Response(new Uint8Array([0, 0, 1, 0]), {
      headers: { "content-type": "audio/pcm" },
    }),
  });
  const response = await app.request("/v1/audio/speech", {
    method: "POST",
    headers: { authorization: "Bearer control-token", "content-type": "application/json" },
    body: JSON.stringify({ model: "voicevox-core", input: "test", response_format: "pcm" }),
  });
  expect(response.status).toBe(200);
  expect(response.headers.get("content-type")).toBe("audio/pcm;rate=24000;channels=1;format=s16le");
  expect(response.headers.get("x-audio-sample-rate")).toBe("24000");
  expect(response.headers.get("x-audio-sample-format")).toBe("s16le");
  expect(new Uint8Array(await response.arrayBuffer())).toEqual(new Uint8Array([0, 0, 1, 0]));
});

test("STT gateway streams multipart bytes to the allocated transcription runtime", async () => {
  let target = "";
  let uploaded = "";
  let contentType = "";
  const app = await makeSpeechApp({
    gatewayFetch: async (input, init) => {
      target = String(input);
      contentType = new Headers(init?.headers).get("content-type") ?? "";
      uploaded = await new Response(init?.body).text();
      return Response.json({ text: "こんにちは" });
    },
  });
  const allocationId = await allocate(app, [
    { capability: "speech.stt", route: "stt-default" },
  ]);
  const response = await app.request("/v1/audio/transcriptions", {
    method: "POST",
    headers: {
      "content-type": "multipart/form-data; boundary=test",
      "x-larm-allocation-id": allocationId,
    },
    body: "--test\r\ncontent\r\n--test--\r\n",
  });
  expect(response.status).toBe(200);
  expect(await response.json()).toEqual({ text: "こんにちは" });
  expect(target).toBe("http://127.0.0.1:8081/v1/audio/transcriptions");
  expect(contentType).toContain("boundary=test");
  expect(uploaded).toContain("content");
});

test("STT gateway rejects a chunked body that crosses the streaming limit", async () => {
  const app = await makeSpeechApp({
    speechMaxBodyBytes: 4,
    gatewayFetch: async (_input, init) => {
      await new Response(init?.body).arrayBuffer();
      return Response.json({ text: "unexpected" });
    },
  });
  const allocationId = await allocate(app, [
    { capability: "speech.stt", route: "stt-default" },
  ]);
  const response = await app.request("/v1/audio/transcriptions", {
    method: "POST",
    headers: { "x-larm-allocation-id": allocationId },
    body: new ReadableStream({
      start(controller) {
        controller.enqueue(new TextEncoder().encode("123"));
        controller.enqueue(new TextEncoder().encode("45"));
        controller.close();
      },
    }),
  });
  expect(response.status).toBe(413);
  expect(await response.json()).toEqual({
    error: expect.objectContaining({ code: "body_too_large" }),
  });
});

test("STT gateway rejects an upstream that cancels the request upload early", async () => {
  const app = await makeSpeechApp({
    gatewayFetch: async (_input, init) => {
      await (init?.body as ReadableStream<Uint8Array>).cancel(new Error("upload rejected"));
      return Response.json({ text: "incomplete" });
    },
  });
  const allocationId = await allocate(app, [
    { capability: "speech.stt", route: "stt-default" },
  ]);
  const response = await app.request("/v1/audio/transcriptions", {
    method: "POST",
    headers: { "x-larm-allocation-id": allocationId },
    body: "audio-bytes",
  });
  expect(response.status).toBe(502);
  expect(await response.json()).toEqual({
    error: expect.objectContaining({ code: "request_upload_incomplete" }),
  });
});

test("TTS gateway uses explicit capability selection and preserves provider headers", async () => {
  const targets: string[] = [];
  const app = await makeSpeechApp({
    gatewayFetch: async (input) => {
      targets.push(String(input));
      return new Response("RIFF", {
        status: 200,
        headers: {
          "content-type": "audio/wav",
          "x-voicevox-credit": "VOICEVOX%3A%E6%98%A5%E6%97%A5%E9%83%A8%E3%81%A4%E3%82%80%E3%81%8E",
        },
      });
    },
  });
  const allocationId = await allocate(app, [
    { capability: "speech.tts", route: "tts-default" },
    { capability: "speech.tts.expressive", route: "tts-expressive" },
  ]);
  const ambiguous = await app.request("/v1/audio/speech", {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "x-larm-allocation-id": allocationId,
    },
    body: JSON.stringify({ model: "request-cannot-route", input: "test" }),
  });
  expect(ambiguous.status).toBe(409);

  const normal = await app.request("/v1/audio/speech", {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "x-larm-allocation-id": allocationId,
      "x-larm-capability": "speech.tts",
    },
    body: JSON.stringify({ model: "qwen-tts", input: "test" }),
  });
  expect(await normal.text()).toBe("RIFF");
  expect(normal.headers.get("x-voicevox-credit")).toContain("VOICEVOX");
  expect(targets).toEqual(["http://127.0.0.1:8084/v1/audio/speech"]);

  const unsupported = await app.request("/v1/audio/speech", {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "x-larm-allocation-id": allocationId,
      "x-larm-capability": "speech.tts.expressive",
    },
    body: JSON.stringify({ model: "voicevox-core", input: "test", pitch_scale: 0.03 }),
  });
  expect(unsupported.status).toBe(400);
  expect(await unsupported.json()).toEqual({
    error: expect.objectContaining({ code: "unsupported_parameter", param: "pitch_scale" }),
  });
  expect(targets).toHaveLength(1);
});

test("speech gateway preserves provider 429 and Retry-After", async () => {
  const app = await makeSpeechApp({
    gatewayFetch: async () => Response.json(
      { error: { code: "provider_busy" } },
      { status: 429, headers: { "retry-after": "2" } },
    ),
  });
  const allocationId = await allocate(app, [
    { capability: "speech.tts", route: "tts-default" },
  ]);
  const response = await app.request("/v1/audio/speech", {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "x-larm-allocation-id": allocationId,
    },
    body: JSON.stringify({ model: "voicevox-core", input: "test" }),
  });
  expect(response.status).toBe(429);
  expect(response.headers.get("retry-after")).toBe("2");
});

test.each([
  { status: 422, error: { code: "speech_text_unprocessable", message: "VOICEVOX could not analyze input text", param: "input" }, retryAfter: undefined },
  { status: 503, error: { code: "speech_provider_unavailable", message: "Synthesizer is starting" }, retryAfter: "1" },
])("speech gateway preserves provider $status and retry semantics", async ({ status, error, retryAfter }) => {
  const app = await makeSpeechApp({
    gatewayFetch: async () => Response.json(
      { error },
      { status, headers: retryAfter ? { "retry-after": retryAfter } : {} },
    ),
  });
  const allocationId = await allocate(app, [{ capability: "speech.tts", route: "tts-default" }]);
  const response = await app.request("/v1/audio/speech", {
    method: "POST",
    headers: { "content-type": "application/json", "x-larm-allocation-id": allocationId },
    body: JSON.stringify({ model: "voicevox-core", input: "。" }),
  });
  expect(response.status).toBe(status);
  expect(response.headers.get("retry-after")).toBe(retryAfter ?? null);
  expect(await response.json()).toEqual({ error });
});


test("Audio8 uses the same speech endpoint and accepts only declared neutral controls on both gateway paths", async () => {
  const targets: string[] = [];
  const app = await makeSpeechApp({ apiToken: "control-token", gatewayFetch: async (url) => {
    targets.push(String(url));
    return new Response("PCM", { headers: { "content-type": "audio/pcm;rate=24000;channels=1;format=s16le" } });
  } });
  const body = { model: "audio8-tts-realistic-0.6b", input: "こんにちは", response_format: "pcm", speed: 1, pitch_scale: 0, intonation_scale: 1 };
  const direct = (extra: object) => app.request("/v1/audio/speech", { method: "POST", headers: {
    authorization: "Bearer control-token", "content-type": "application/json" }, body: JSON.stringify({ ...body, ...extra }) });
  const directResponse = await direct({});
  expect(directResponse.status).toBe(200);
  await directResponse.arrayBuffer();
  const unsupported = await direct({ intonation_scale: 1.2 });
  expect(unsupported.status).toBe(400);
  expect(await unsupported.json()).toMatchObject({ error: { code: "unsupported_parameter", param: "intonation_scale" } });
  const allocationId = await allocate(app, [{ capability: "speech.tts", route: "tts-audio8" }], "control-token");
  const allocated = (extra: object) => app.request("/v1/audio/speech", { method: "POST", headers: {
    "content-type": "application/json", "authorization": "Bearer control-token", "x-larm-allocation-id": allocationId }, body: JSON.stringify({ ...body, ...extra }) });
  const allocatedResponse = await allocated({});
  expect(allocatedResponse.status).toBe(200);
  await allocatedResponse.arrayBuffer();
  expect((await allocated({ pitch_scale: .03 })).status).toBe(400);
  expect(targets).toEqual(["http://127.0.0.1:8095/v1/audio/speech", "http://127.0.0.1:8095/v1/audio/speech"]);
});

test("speech sockets authorize each turn, share the HTTP slot and deliver PCM before finish", async () => {
  let forwardedBearer = false;
  const upstream = Bun.serve({
    hostname: "127.0.0.1", port: 0,
    fetch(req, server) {
      forwardedBearer ||= req.headers.has("authorization");
      if (!server.upgrade(req)) return new Response(null, { status: 400 });
    },
    websocket: {
      message(ws, raw) {
        const { id, type, model } = JSON.parse(String(raw));
        if (type === "start") ws.send(JSON.stringify({ id, model, type: "ready", sample_rate: 24000, channels: 1, format: "s16le" }));
        if (type === "text") ws.send(new Uint8Array([1, 2]));
        if (type === "finish" || type === "cancel") ws.send(JSON.stringify({ id, type: type === "finish" ? "done" : "cancelled" }));
      },
    },
  });
  const config: Registry = {
    ...registry,
    runtimes: [...registry.runtimes, {
      ...runtime("miyabi", "speech.tts", "openai.audio-speech.v1", upstream.port!),
      speech: { style: true, stream: true, duplex: true },
    }],
    routes: [...registry.routes, { id: "tts-miyabi", capabilities: ["speech.tts"], explicitOnly: true,
      candidates: [{ runtime: "miyabi", purpose: "primary" }] }],
  };
  const model = "miyabi-tts";
  const catalog = parseAgentConnectionCatalog({
    version: 1, defaultAgentProfile: "other",
    audiences: { loopback: { network: "loopback", baseUrl: "http://127.0.0.1:9810/v1" } },
    agentProfiles: {
      tts: { description: "Miyabi", providers: [{ name: "tts", capability: "speech.tts", route: "tts-miyabi", publicModel: model, readiness: "tts-speech" }] },
      other: { description: "VOICEVOX", providers: [{ name: "tts", capability: "speech.tts", route: "tts-default", publicModel: "voicevox-core", readiness: "tts-speech" }] },
    },
  }, config);
  const app = await makeSpeechApp({ apiToken: "control" }, config, catalog);
  const server = Bun.serve({ hostname: "127.0.0.1", port: 0, fetch: app.fetch, websocket: speechWebsocket });
  const url = new URL("/v1/audio/speech/stream", server.url);
  const headers = { Authorization: "Bearer control" };
  try {
    expect((await fetch(url)).status).toBe(401);
    expect((await fetch(url, { headers })).status).toBe(426);
    const allocation = await allocate(app, [{ capability: "speech.tts", route: "tts-miyabi" }], "control");
    url.protocol = "ws:";
    for (const extra of [{}, { "x-larm-allocation-id": allocation }] as Record<string, string>[]) {
      const ws = new WebSocket(url, { headers: { ...headers, ...extra } });
      ws.binaryType = "arraybuffer";
      const receive = () => new Promise<any>((resolve, reject) => {
        ws.onmessage = ({ data }) => resolve(typeof data === "string" ? JSON.parse(data) : new Uint8Array(data));
        ws.onclose = () => reject(new Error("socket closed early"));
      });
      const send = (type: string, fields: object = {}) => {
        const response = receive();
        ws.send(JSON.stringify({ type, id: "a", ...fields }));
        return response;
      };
      await new Promise<void>((resolve, reject) => {
        ws.onopen = () => resolve();
        ws.onerror = () => reject(new Error("upgrade failed"));
      });
      try {
        if (!("x-larm-allocation-id" in extra)) {
          expect(await send("start", { model: "voicevox-core" })).toMatchObject({ type: "error" });
        }
        expect(await send("start", { model })).toMatchObject({ type: "ready" });
        expect(await send("text", { text: "こんにちは。" })).toEqual(new Uint8Array([1, 2]));
        const busy = await app.request("/v1/audio/speech", { method: "POST", headers: {
          ...headers, ...extra, "content-type": "application/json",
        }, body: JSON.stringify({ model, input: "確認" }) });
        expect(busy.status).toBe(429);
        expect(await send("cancel")).toMatchObject({ type: "cancelled" });
        expect(await send("start", { model })).toMatchObject({ type: "ready" });
        expect(await send("finish")).toMatchObject({ type: "done" });
      } finally { ws.close(); }
    }
    expect(forwardedBearer).toBe(false);
  } finally {
    server.stop(true);
    upstream.stop(true);
  }
});

test("ASR socket routes PCM and corrections through authorized direct and allocated turns", async () => {
  let bytes = 0;
  let credential = false;
  const model = "qwen3-asr-1.7b";
  const path = "/v1/audio/transcriptions/stream";
  const provider = Bun.serve({
    hostname: "127.0.0.1", port: 0,
    fetch(req, server) {
      credential ||= req.headers.has("authorization");
      if (new URL(req.url).pathname !== path || !server.upgrade(req)) return new Response(null, { status: 400 });
    },
    websocket: {
      message(ws, raw) {
        if (typeof raw !== "string") {
          bytes += raw.byteLength;
          ws.send(JSON.stringify({ id: "a", type: "partial", revision: 1, text: "三十" }));
          return;
        }
        const { id, type } = JSON.parse(raw);
        if (type === "start") ws.send(JSON.stringify({ id, model, type: "ready", sample_rate: 16000, channels: 1, format: "s16le" }));
        if (type === "cancel") ws.send(JSON.stringify({ id, type: "cancelled" }));
        if (type === "finish" || type === "commit") ws.send(JSON.stringify({ id, type: "done", text: "三十分" }));
      },
    },
  });
  const config: Registry = { ...registry, runtimes: registry.runtimes.map(r => r.id === "qwen-asr"
    ? { ...runtime("qwen-asr", "speech.stt", "openai.audio-transcriptions.v1", provider.port!), transcriptionStream: true } : r) };
  const app = await makeSpeechApp({ apiToken: "control" }, config);
  const server = Bun.serve({ hostname: "127.0.0.1", port: 0, fetch: app.fetch, websocket: speechWebsocket });
  const url = new URL(path, server.url);
  const headers = { Authorization: "Bearer control" };
  try {
    expect((await fetch(url)).status).toBe(401);
    expect((await fetch(url, { headers })).status).toBe(426);
    const allocation = await allocate(app, [{ capability: "speech.stt", route: "stt-qwen" }], "control");
    url.protocol = "ws:";
    for (const extra of [{}, { "x-larm-allocation-id": allocation }] as Record<string, string>[]) {
      const ws = new WebSocket(url, { headers: { ...headers, ...extra } });
      await new Promise<void>((resolve, reject) => {
        ws.onopen = () => resolve();
        ws.onerror = () => reject(new Error("upgrade refused"));
      });
      const exchange = (type: string, sample_rate = 16000) => new Promise<unknown>((resolve, reject) => {
        ws.onmessage = ({ data }) => resolve(JSON.parse(String(data)));
        ws.onclose = () => reject(new Error("unexpected close"));
        ws.send(type === "pcm" ? new Uint8Array(640) : JSON.stringify({ type, model, id: "a", sample_rate }));
      });
      try {
        expect(await exchange("start", 24000)).toMatchObject({ type: "error", code: "unsupported_sample_rate" });
        expect(await exchange("start")).toMatchObject({ type: "ready", sample_rate: 16000 });
        expect(await exchange("pcm")).toMatchObject({ type: "partial", text: "三十" });
        expect(await exchange("commit")).toMatchObject({ type: "done", text: "三十分" });
        expect(await exchange("start")).toMatchObject({ type: "ready" });
        expect(await exchange("cancel")).toEqual({ type: "cancelled", id: "a" });
      } finally { ws.close(); }
    }
    expect(bytes).toBe(1280);
    expect(credential).toBe(false);
  } finally {
    server.stop(true);
    provider.stop(true);
  }
});
