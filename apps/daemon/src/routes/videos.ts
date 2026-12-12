import type { Hono } from "hono";
import { videoGenerationRequestSchema, videoIdSchema } from "@larm/core";
import { errorBody, readJson } from "../app-http";
import { VideoError, type VideoManager } from "../video-manager";

export function registerVideoRoutes(app: Hono, manager?: VideoManager): void {
  app.post("/v1/videos/generations", async c => {
    if (!manager) return c.json(errorBody("not_configured", "video generation is not configured"), 503);
    const parsed = videoGenerationRequestSchema.safeParse(await readJson(c, 32 * 1024));
    if (!parsed.success) return c.json(errorBody("invalid_video_request", "video supports text prompts, 480x480, five seconds and four steps"), 400);
    try {
      const job = await manager.create(parsed.data, c.req.header("idempotency-key") ?? "");
      c.header("location", job.statusUrl); c.header("retry-after", "2");
      return c.json(job, 202);
    } catch (error) {
      if (error instanceof VideoError) return c.json(errorBody(error.code, error.message), error.status);
      throw error;
    }
  });
  app.get("/v1/videos", c => manager ? c.json(manager.list()) : c.json(errorBody("not_configured", "video generation is not configured"), 503));
  app.get("/v1/videos/generations/:id", c => {
    c.header("cache-control", "no-store");
    const job = manager?.get(c.req.param("id"));
    return job ? c.json(job) : c.json(errorBody("not_found", "video job not found"), 404);
  });
  app.delete("/v1/videos/generations/:id", async c => {
    const job = await manager?.cancel(c.req.param("id"));
    return job ? c.json(job) : c.json(errorBody("not_found", "video job not found"), 404);
  });
  app.delete("/v1/videos/:id", async c => {
    try { return await manager?.delete(c.req.param("id")) ? c.body(null, 204) : c.json(errorBody("not_found", "video not found"), 404); }
    catch (error) { if (error instanceof VideoError) return c.json(errorBody(error.code, error.message), error.status); throw error; }
  });
  app.get("/v1/videos/generations/:id/events", c => {
    const id = c.req.param("id"), initial = manager?.get(id);
    if (!initial || !manager) return c.json(errorBody("not_found", "video job not found"), 404);
    let unsubscribe: (() => void) | undefined;
    let heartbeat: ReturnType<typeof setInterval> | undefined;
    const cleanup = () => {
      unsubscribe?.();
      if (heartbeat) clearInterval(heartbeat);
    };
    const encoder = new TextEncoder();
    return new Response(new ReadableStream<Uint8Array>({
      start(controller) {
        const send = (job: typeof initial) => {
          controller.enqueue(encoder.encode(`event: ${job.status}\ndata: ${JSON.stringify(job)}\n\n`));
          if (["completed", "failed", "cancelled"].includes(job.status)) { cleanup(); controller.close(); }
        };
        unsubscribe = manager.subscribe(id, send);
        heartbeat = setInterval(() => controller.enqueue(encoder.encode(": heartbeat\n\n")), 15_000);
        heartbeat.unref?.();
        send(manager.get(id) ?? initial);
      }, cancel: cleanup,
    }), { headers: { "content-type": "text/event-stream; charset=utf-8", "cache-control": "no-store", "x-accel-buffering": "no" } });
  });
  for (const kind of ["content", "metadata"] as const) app.get(`/v1/videos/generations/:id/${kind}`, c => {
    if (!videoIdSchema.safeParse(c.req.param("id")).success) return c.json(errorBody("not_found", "video not found"), 404);
    const artifact = manager?.artifact(c.req.param("id"), kind);
    if (!artifact) return c.json(errorBody("not_found", "completed video not found"), 404);
    const file = Bun.file(artifact.path);
    c.header("cache-control", "private, no-store"); c.header("content-type", kind === "content" ? artifact.metadata.mimeType : "application/json");
    if (kind === "metadata") return c.body(file.stream());
    c.header("content-disposition", `inline; filename="${artifact.metadata.id}.${artifact.metadata.mimeType === "video/webm" ? "webm" : "mp4"}"`);
    c.header("accept-ranges", "bytes");
    const range = c.req.header("range");
    if (!range) { c.header("content-length", String(file.size)); return c.body(file.stream()); }
    const match = /^bytes=(\d*)-(\d*)$/.exec(range);
    const a = match?.[1] ? Number(match[1]) : undefined, b = match?.[2] ? Number(match[2]) : undefined;
    const start = a ?? (b === undefined ? NaN : Math.max(0, file.size - b)), end = a === undefined ? file.size - 1 : Math.min(b ?? file.size - 1, file.size - 1);
    if (!match || !Number.isSafeInteger(start) || !Number.isSafeInteger(end) || start < 0 || start >= file.size || end < start) {
      c.header("content-range", `bytes */${file.size}`); return c.body(null, 416);
    }
    c.status(206); c.header("content-range", `bytes ${start}-${end}/${file.size}`); c.header("content-length", String(end - start + 1));
    return c.body(file.slice(start, end + 1).stream().pipeThrough(new TransformStream()));
  });
}
