import { expect, test } from "bun:test";
import { createHash, randomUUID } from "node:crypto";
import { mkdir, mkdtemp, readFile, rename, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { OnDemandBusyError, OnDemandExecution, videoGenerationRequestSchema, videoJobSchema } from "@larm/core";
import { MediaVariantManager } from "@larm/backends";
import { VideoManager } from "./video-manager";
import { Hono } from "hono";
import { registerVideoRoutes } from "./routes/videos";
import { onDemandPolicy, isOnDemandRequest } from "./on-demand-policy";

const pause = () => { let resolve!: () => void; const promise = new Promise<void>(r => { resolve = r; }); return { promise, resolve }; };
async function until(check: () => boolean | Promise<boolean>) { for (let i = 0; i < 300; i++) { if (await check()) return; await Bun.sleep(5); } throw new Error("condition timed out"); }
async function fixture(options: { stop?: () => Promise<void>; timeoutMs?: number;
  fetch?: (signal: AbortSignal, init: RequestInit & { timeout?: number | boolean }) => Promise<void> } = {}) {
  const root = await mkdtemp(join(tmpdir(), "larm-video-")), execution = new OnDemandExecution(), calls: string[] = [];
  const variants = new MediaVariantManager({ script: "unused", idleTtlMs: { image: 0, music: 0, video: 0 }, run: async (action, variant) => {
    calls.push(`${action}:${variant}`); if (action === "stop") await options.stop?.();
  } });
  const data = Buffer.from("video fixture payload");
  const manager = new VideoManager({ root, endpoint: "http://127.0.0.1:8120", variants, execution, timeoutMs: options.timeoutMs,
    fetchImpl: (async (_input: unknown, init?: RequestInit) => {
      if (options.fetch) await options.fetch(init!.signal!, init!);
      const request = JSON.parse(String(init!.body));
      await mkdir(join(root, "work", request.jobId), { recursive: true });
      await writeFile(join(root, "work", request.jobId, "output.webm"), data);
      return Response.json({ modelRevision: "a".repeat(40), engineSha256: "b".repeat(64), quantization: "Q4_K_M",
        mimeType: "video/webm", encoding: { container: "webm", videoCodec: "av1", audioCodec: "opus", crf: 24, preset: 6,
          pixelFormat: "yuv420p10le", audioBitrate: 96000, audioSampleRate: 48000, conversionSeconds: 2.2 },
        bytes: data.length, sha256: createHash("sha256").update(data).digest("hex") });
    }) as typeof fetch,
  }); await manager.initialize();
  const app = new Hono();
  app.use("*", async (c, next) => { if (c.req.header("authorization") !== "Bearer test") return c.json({ error: "unauthorized" }, 401); await next(); });
  app.onError((e, c) => e instanceof OnDemandBusyError ? c.json({ error: { code: e.code } }, 409) : c.json({ error: String(e) }, 500));
  app.use("*", onDemandPolicy(execution)); registerVideoRoutes(app, manager);
  for (const path of ["/v1/images/generations", "/v1/music/generations", "/v1/chat/completions", "/v1/audio/speech", "/v1/embed", "/v1/compute/jobs", "/v1/local-services/docling-desk/leases"]) app.post(path, c => c.json({ accepted: true }));
  const request = (path: string, init: RequestInit = {}) => app.request(path, { ...init, headers: { authorization: "Bearer test", ...init.headers } });
  return { manager, root, calls, execution, data, variants, request,
    close: async () => { await manager.close().catch(() => {}); await variants.close().catch(() => {}); await rm(root, { recursive: true, force: true }); } };
}

test("WebM completion and node admission wait for stop; encoding metadata, MIME and ranges agree", async () => {
  const stop = pause(), f = await fixture({ stop: () => stop.promise }), key = randomUUID();
  try {
    const submitted = await f.request("/v1/videos/generations", { method: "POST", headers: { "content-type": "application/json", "idempotency-key": key }, body: JSON.stringify({ prompt: "A runner" }) });
    expect(submitted.status).toBe(202); const job = videoJobSchema.parse(await submitted.json());
    await until(() => f.calls.includes("stop:video"));
    expect(f.manager.get(job.jobId)?.phase).toBe("stopping");
    expect(f.manager.artifact(job.jobId, "content")).toBeUndefined();
    for (const path of ["/v1/images/generations", "/v1/music/generations", "/v1/chat/completions", "/v1/audio/speech", "/v1/embed", "/v1/compute/jobs", "/v1/local-services/docling-desk/leases"]) {
      expect((await f.request(path, { method: "POST" })).status).toBe(409);
    }
    expect((await f.request(job.statusUrl)).status).toBe(200);
    stop.resolve(); await until(() => f.manager.get(job.jobId)?.status === "completed");
    await until(() => !f.execution.snapshot().exclusive);
    const result = f.manager.get(job.jobId)!.result!;
    expect(result).toMatchObject({ mimeType: "video/webm", encoding: { videoCodec: "av1", audioCodec: "opus", crf: 24, conversionSeconds: 2.2 } });
    const range = await f.request(result.contentUrl, { headers: { range: "bytes=2-5" } });
    expect(range.status).toBe(206); expect(await range.text()).toBe(f.data.subarray(2, 6).toString());
    expect(range.headers.get("content-type")).toBe("video/webm");
    expect(range.headers.get("content-disposition")).toBe(`inline; filename="${job.jobId}.webm"`);
    const metadata = await (await f.request(result.metadataUrl)).json();
    expect(metadata).toMatchObject({ mimeType: "video/webm", encoding: { crf: 24, conversionSeconds: 2.2 }, request: { prompt: "A runner" } });
    const invalid = await f.request(result.contentUrl, { headers: { range: "bytes=-0" } }); expect(invalid.status).toBe(416);
    expect((await f.request(result.contentUrl, { headers: { authorization: "Bearer wrong" } })).status).toBe(401);
    expect((await f.request("/v1/images/generations", { method: "POST" })).status).toBe(200);
    expect((await f.manager.create({ prompt: "A runner" }, key)).jobId).toBe(job.jobId);
    await expect(f.manager.create({ prompt: "different" }, key)).rejects.toMatchObject({ code: "idempotency_conflict" });
    await f.manager.delete(job.jobId);
    expect((await f.manager.create({ prompt: "A runner" }, key)).error?.code).toBe("deleted");
    expect(f.calls.filter(c => c === "start:video")).toHaveLength(1);
  } finally { stop.resolve(); await f.close(); }
});

test("cancellation keeps exclusion until worker shutdown, then allows the next request", async () => {
  const stop = pause(), started = pause();
  const f = await fixture({ stop: () => stop.promise, fetch: signal => new Promise((_resolve, reject) => {
    started.resolve(); signal.addEventListener("abort", () => reject(signal.reason), { once: true });
  }) });
  try {
    const job = await f.manager.create({ prompt: "cancel" }, randomUUID()); await started.promise;
    const cancelled = f.manager.cancel(job.jobId); await until(() => f.calls.includes("stop:video"));
    expect(() => f.execution.enter()).toThrow(OnDemandBusyError);
    stop.resolve(); expect((await cancelled)?.status).toBe("cancelled");
    expect(() => f.execution.enter()()).not.toThrow();
  } finally { stop.resolve(); await f.close(); }
});

test("cancel committed during worker shutdown wins over the provisional video result", async () => {
  const stopping = pause();
  const f = await fixture({ stop: () => stopping.promise });
  try {
    const job = await f.manager.create({ prompt: "cancel while stopping" }, randomUUID());
    await until(() => f.calls.includes("stop:video"));
    const cancelling = f.manager.cancel(job.jobId);
    const record = join(f.root, "jobs", job.jobId, "record.json");
    await until(async () => (await Bun.file(record).json()).cancelRequested === true);
    stopping.resolve();
    expect((await cancelling)?.status).toBe("cancelled");
    expect(f.manager.artifact(job.jobId, "content")).toBeUndefined();
    expect(await Bun.file(join(f.root, "jobs", job.jobId, "metadata.json")).exists()).toBe(false);
  } finally { stopping.resolve(); await f.close(); }
});

test("silent video worker uses the job deadline and still stops on timeout", async () => {
  let observed = false;
  const f = await fixture({ timeoutMs: 40, fetch: (signal, init) => {
    expect(init.timeout).toBe(false); expect(signal.aborted).toBe(false); observed = true;
    return new Promise((_resolve, reject) => signal.addEventListener("abort", () => reject(signal.reason), { once: true }));
  } });
  try {
    const job = await f.manager.create({ prompt: "silent worker" }, randomUUID());
    await until(() => f.manager.get(job.jobId)?.status === "failed");
    await until(() => !f.execution.snapshot().exclusive);
    expect(observed).toBe(true);
    expect(f.manager.get(job.jobId)?.error?.code).toBe("generation_timeout");
    expect(f.calls).toEqual(["start:video", "stop:video"]);
    expect(() => f.execution.enter()()).not.toThrow();
  } finally { await f.close(); }
});

test("failed worker shutdown quarantines admission and preserves private output", async () => {
  const f = await fixture({ stop: async () => { throw new Error("stop refused"); } });
  try {
    const job = await f.manager.create({ prompt: "keep private" }, randomUUID());
    await until(() => f.manager.get(job.jobId)?.status === "failed");
    expect(f.manager.get(job.jobId)?.error?.code).toBe("worker_stop_failed");
    expect(f.manager.artifact(job.jobId, "content")).toBeUndefined();
    expect(() => f.execution.enter()).toThrow(OnDemandBusyError);
    expect((await readFile(join(f.root, "jobs", job.jobId, "output.webm"))).equals(f.data)).toBe(true);
  } finally { await f.close(); }
});

test("busy existing work rejects video before starting, and unsupported dimensions fail validation", async () => {
  const f = await fixture(), finish = f.execution.enter();
  try {
    await expect(f.manager.create({ prompt: "wait" }, randomUUID())).rejects.toBeInstanceOf(OnDemandBusyError);
    expect(f.calls).toEqual([]);
    expect(videoGenerationRequestSchema.safeParse({ prompt: "x", width: 1280 }).success).toBe(false);
    expect(videoGenerationRequestSchema.safeParse({ prompt: "x", durationSeconds: 15 }).success).toBe(false);
    expect(videoGenerationRequestSchema.safeParse({ prompt: "x", model: "pika" }).success).toBe(false);
    for (const path of ["/v1/agent-connections", "/v1/context-views", "/v1/decision/training-jobs", "/v1/allocations/a/resolve"]) expect(isOnDemandRequest("POST", path)).toBe(true);
    expect(isOnDemandRequest("DELETE", "/v1/videos/generations/x")).toBe(false);
  } finally { finish(); await f.close(); }
});

test("restart fails interrupted jobs without replaying inference", async () => {
  const f = await fixture();
  try {
    const id = `video_${"a".repeat(32)}`, key = randomUUID(), now = new Date().toISOString();
    const request = videoGenerationRequestSchema.parse({ prompt: "interrupted" });
    await mkdir(join(f.root, "jobs", id));
    await writeFile(join(f.root, "jobs", id, "record.json"), JSON.stringify({ key, request,
      hash: createHash("sha256").update(JSON.stringify(request)).digest("hex"),
      job: { jobId: id, status: "running", phase: "generating", createdAt: now, updatedAt: now,
        statusUrl: `/v1/videos/generations/${id}`, eventsUrl: `/v1/videos/generations/${id}/events` } }));
    await f.manager.initialize();
    expect(f.manager.get(id)?.error?.code).toBe("generation_interrupted");
    expect((await f.manager.create(request, key)).jobId).toBe(id); expect(f.calls).toEqual([]);
  } finally { await f.close(); }
});

test("restart preserves saved videos beside incomplete journals and finishes deleted file cleanup", async () => {
  const f = await fixture();
  const key = randomUUID(), deletedKey = randomUUID();
  let reopened: VideoManager | undefined;
  try {
    const saved = await f.manager.create({ prompt: "keep" }, key);
    await until(() => !f.execution.snapshot().exclusive);
    const deleted = await f.manager.create({ prompt: "remove" }, deletedKey);
    await until(() => !f.execution.snapshot().exclusive);
    await f.manager.delete(deleted.jobId);
    await f.manager.close();
    const dir = join(f.root, "jobs", deleted.jobId);
    await writeFile(join(dir, "output.webm"), f.data);
    await writeFile(join(dir, "metadata.json"), "{}");
    await mkdir(join(f.root, "jobs", `video_${"a".repeat(32)}`));
    reopened = new VideoManager({ root: f.root, endpoint: "http://127.0.0.1", variants: f.variants, execution: f.execution });
    await reopened.initialize();
    expect(reopened.list().videos.map(video => video.id)).toEqual([saved.jobId]);
    expect((await reopened.create({ prompt: "remove" }, deletedKey)).error?.code).toBe("deleted");
    expect(await Bun.file(join(dir, "output.webm")).exists()).toBe(false);
    expect(await Bun.file(join(dir, "metadata.json")).exists()).toBe(false);
    expect(f.calls.filter(call => call === "start:video")).toHaveLength(2);
  } finally { await reopened?.close(); await f.close(); }
});

test("a thousand deleted video receipts preserve replay without filling storage admission", async () => {
  const f = await fixture();
  let reopened: VideoManager | undefined;
  const key = randomUUID();
  try {
    const job = await f.manager.create({ prompt: "deleted source" }, key);
    await until(() => !f.execution.snapshot().exclusive);
    await f.manager.delete(job.jobId);
    await f.manager.close();
    const template = await Bun.file(join(f.root, "jobs", job.jobId, "record.json")).json();
    for (let start = 0; start < 999; start += 50) {
      const count = Math.min(50, 999 - start);
      await Promise.all(Array.from({ length: count }, async (_, offset) => {
        const id = `video_${(start + offset).toString(16).padStart(32, "0")}`;
        const directory = join(f.root, "jobs", id);
        await mkdir(directory);
        await writeFile(join(directory, "record.json"), JSON.stringify({
          ...template, key: randomUUID(), job: {
            ...template.job, jobId: id, statusUrl: `/v1/videos/generations/${id}`, eventsUrl: `/v1/videos/generations/${id}/events`,
          },
        }));
      }));
    }
    reopened = new VideoManager({
      root: f.root, endpoint: "http://127.0.0.1", variants: f.variants, execution: f.execution,
      fetchImpl: (async (_input: unknown, _init?: RequestInit) => new Response(null, { status: 503 })) as typeof fetch,
    });
    await reopened.initialize();
    expect(reopened.list().videos).toEqual([]);
    expect((await reopened.create({ prompt: "deleted source" }, key)).jobId).toBe(job.jobId);
    expect((await reopened.create({ prompt: "new demand" }, randomUUID())).status).toBe("queued");
  } finally { await reopened?.close(); await f.close(); }
}, 20_000);

test("restart preserves cancellation intent after an unconfirmed stop", async () => {
  const f = await fixture();
  try {
    const id = `video_${"c".repeat(32)}`, key = randomUUID(), now = new Date().toISOString();
    const request = videoGenerationRequestSchema.parse({ prompt: "cancelled before shutdown" });
    await mkdir(join(f.root, "jobs", id));
    await writeFile(join(f.root, "jobs", id, "record.json"), JSON.stringify({ key, request, cancelRequested: true,
      hash: createHash("sha256").update(JSON.stringify(request)).digest("hex"),
      job: { jobId: id, status: "failed", phase: "failed", createdAt: now, updatedAt: now,
        statusUrl: `/v1/videos/generations/${id}`, eventsUrl: `/v1/videos/generations/${id}/events`, error: { code: "worker_stop_failed", message: "unconfirmed" } } }));
    await f.manager.initialize();
    expect(f.manager.get(id)?.status).toBe("cancelled"); expect(f.manager.list().videos).toEqual([]);
    expect(f.calls).toEqual([]);
  } finally { await f.close(); }
});

test.each(["video/mp4", "video/webm"] as const)("stopping %s receipts recover their idempotency, content type and bytes", async (mimeType) => {
  const f = await fixture(), key = randomUUID();
  let restored: VideoManager | undefined;
  try {
    const job = await f.manager.create({ prompt: "legacy video" }, key);
    await until(() => f.manager.get(job.jobId)?.status === "completed"); await f.manager.close();
    const directory = join(f.root, "jobs", job.jobId), recordPath = join(directory, "record.json");
    const record = JSON.parse(await readFile(recordPath, "utf8"));
    const filename = mimeType === "video/webm" ? "output.webm" : "output.mp4";
    record.job.result.mimeType = mimeType; record.job.status = "running"; record.job.phase = "stopping";
    if (mimeType === "video/mp4") {
      delete record.job.result.encoding;
      await rename(join(directory, "output.webm"), join(directory, filename));
    }
    await writeFile(recordPath, JSON.stringify(record));
    await writeFile(join(directory, "metadata.json"), JSON.stringify({ ...record.job.result, request: record.request }));
    restored = new VideoManager({ root: f.root, endpoint: "http://unused", variants: f.variants, execution: f.execution });
    await restored.initialize();
    const replay = await restored.create({ prompt: "legacy video" }, key);
    expect(replay.jobId).toBe(job.jobId); expect(replay.status).toBe("completed"); expect(replay.result?.mimeType).toBe(mimeType);
    const app = new Hono(); registerVideoRoutes(app, restored);
    const content = await app.request(replay.result!.contentUrl);
    expect(content.headers.get("content-type")).toBe(mimeType);
    expect(content.headers.get("content-disposition")).toBe(`inline; filename="${job.jobId}.${mimeType === "video/webm" ? "webm" : "mp4"}"`);
    expect(Buffer.from(await content.arrayBuffer()).equals(f.data)).toBe(true);
    expect(restored.list().videos[0]?.mimeType).toBe(mimeType);
    await restored.delete(job.jobId);
    expect(await Bun.file(join(directory, filename)).exists()).toBe(false);
    expect((await restored.create({ prompt: "legacy video" }, key)).error?.code).toBe("deleted");
    expect(f.calls.filter(c => c === "start:video")).toHaveLength(1);
  } finally { await restored?.close(); await f.close(); }
});

test("streaming requests retain their execution lease until consumed", async () => {
  const execution = new OnDemandExecution(), app = new Hono(), end = pause();
  app.use("*", onDemandPolicy(execution));
  app.post("/v1/chat/completions", () => new Response(new ReadableStream({ async start(controller) {
    controller.enqueue(new TextEncoder().encode("data: token\n\n")); await end.promise; controller.close();
  } }), { headers: { "content-type": "text/event-stream" } }));
  const response = await app.request("/v1/chat/completions", { method: "POST" });
  expect(() => execution.exclusive()).toThrow(OnDemandBusyError);
  end.resolve(); await response.text(); expect(() => execution.exclusive()()).not.toThrow();
});
