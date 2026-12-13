import { createHash, randomUUID } from "node:crypto";
import { mkdir, readdir, rename, rm, statfs, realpath, open } from "node:fs/promises";
import { join } from "node:path";
import { z } from "zod";
import { videoGenerationRequestSchema, videoJobSchema, videoArtifactSchema, videoEncodingSchema, type VideoJob,
  type VideoGenerationRequest, type OnDemandExecution } from "@larm/core";
import { MediaVariantStopError, type MediaVariantManager } from "@larm/backends";
import { durableJson, safeFile, syncDirectory } from "./mesh-store";

export class VideoError extends Error {
  constructor(readonly code: string, readonly status: 400 | 409 | 503 | 507, message: string) { super(message); }
}
const recordSchema = z.object({ key: z.string().uuid(), hash: z.string(), request: videoGenerationRequestSchema, job: videoJobSchema, cancelRequested: z.boolean().optional() });
type Record = z.infer<typeof recordSchema>;
const terminal = (job: VideoJob) => ["completed", "failed", "cancelled"].includes(job.status);
const hash = (value: Uint8Array | string) => createHash("sha256").update(value).digest("hex");

export class VideoManager {
  private records = new Map<string, Record>();
  private keys = new Map<string, Record>();
  private listeners = new Map<string, Set<(job: VideoJob) => void>>();
  private active?: { id: string; abort: AbortController; done: Promise<void> };
  private tail = Promise.resolve();
  private closed = false;
  private ready = false;
  constructor(private readonly options: {
    root: string; endpoint: string; variants: MediaVariantManager; execution: OnDemandExecution;
    beginWorkload?: () => () => void; admission?: () => void;
    fetchImpl?: typeof fetch; timeoutMs?: number; maxBytes?: number;
  }) {}
  private directory(id: string) { return join(this.options.root, "jobs", id); }
  private outputName(mimeType: "video/mp4" | "video/webm") { return mimeType === "video/webm" ? "output.webm" : "output.mp4"; }
  private async removeOutput(id: string) {
    for (const name of ["output.mp4", "output.webm", "metadata.json"]) await rm(join(this.directory(id), name), { force: true });
    await syncDirectory(this.directory(id));
  }
  private save(r: Record) { return durableJson(join(this.directory(r.job.jobId), "record.json"), r); }
  private serial<T>(work: () => Promise<T>): Promise<T> {
    const result = this.tail.then(work); this.tail = result.then(() => {}, () => {}); return result;
  }
  async initialize(): Promise<void> {
    const jobs = join(this.options.root, "jobs");
    const work = join(this.options.root, "work");
    const quarantine = join(this.options.root, "quarantine");
    for (const directory of [jobs, work, quarantine]) await mkdir(directory, { recursive: true, mode: 0o700 });
    if (await realpath(this.options.root) !== this.options.root) throw new Error("video storage must be a real directory");
    for (const directory of [jobs, work, quarantine]) if (await realpath(directory) !== directory) throw new Error("unsafe video storage");
    for (const name of await readdir(work)) {
      if (/^stage-video_[a-f0-9]{32}$/.test(name)) await rm(join(work, name), { recursive: true, force: true });
    }
    for (const id of await readdir(jobs)) {
      if (!/^video_[a-f0-9]{32}$/.test(id)) continue;
      let data: Buffer;
      try {
        data = await safeFile(this.options.root, join(this.directory(id), "record.json"), 128 * 1024);
      } catch (error) {
        if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
        await rename(this.directory(id), join(quarantine, `${id}-${randomUUID()}`));
        await syncDirectory(quarantine);
        await syncDirectory(jobs);
        continue;
      }
      const r = recordSchema.parse(JSON.parse(data.toString()));
      r.key = r.key.toLowerCase();
      if (r.job.jobId !== id || this.keys.has(r.key)) throw new Error("invalid video journal");
      if (!terminal(r.job) || r.job.error?.code === "worker_stop_failed") {
        if (!this.options.variants.available) {
          this.options.execution.quarantine();
          r.job = { ...r.job, status: "failed", phase: "failed", error: { code: "worker_stop_failed", message: "video worker shutdown is unconfirmed" } };
        } else if (r.cancelRequested) {
          r.job = { ...r.job, status: "cancelled", phase: "cancelled", result: undefined, error: { code: "cancelled", message: "cancellation recovered after confirmed worker stop" } };
        } else if (r.job.result && r.job.status !== "cancelled") {
          const content = await safeFile(this.options.root, join(this.directory(id), this.outputName(r.job.result.mimeType)), 64 * 1024 ** 2);
          if (hash(content) !== r.job.result.sha256) throw new Error("video recovery hash mismatch");
          r.job = { ...r.job, status: "completed", phase: "completed", error: undefined };
        } else r.job = { ...r.job, status: "failed", phase: "failed", error: { code: "generation_interrupted", message: "generation interrupted by restart; no automatic regeneration" } };
        r.job.updatedAt = new Date().toISOString(); await this.save(r);
      }
      if (r.job.error?.code !== "worker_stop_failed") {
        if (r.job.status !== "completed") await this.removeOutput(id);
        await rm(join(work, id), { recursive: true, force: true });
      }
      this.records.set(id, r); this.keys.set(r.key, r);
    }
    this.ready = true;
  }
  get(id: string) { const r = this.records.get(id); return r ? structuredClone(r.job) : undefined; }
  list() { return { videos: [...this.records.values()].filter(r => r.job.status === "completed" && r.job.result).map(r => structuredClone(r.job.result!)).reverse() }; }
  artifact(id: string, kind: "content" | "metadata") {
    const r = this.records.get(id);
    if (r?.job.status !== "completed" || !r.job.result) return undefined;
    return { path: join(this.directory(id), kind === "content" ? this.outputName(r.job.result.mimeType) : "metadata.json"), metadata: r.job.result };
  }
  subscribe(id: string, listener: (job: VideoJob) => void) {
    const set = this.listeners.get(id) ?? new Set(); set.add(listener); this.listeners.set(id, set);
    return () => { set.delete(listener); if (!set.size) this.listeners.delete(id); };
  }
  private emit(job: VideoJob) {
    for (const listener of this.listeners.get(job.jobId) ?? []) try { listener(structuredClone(job)); } catch {}
  }
  private async update(r: Record, patch: Partial<VideoJob>, request = r.request) {
    const job = videoJobSchema.parse({ ...r.job, ...patch, updatedAt: new Date().toISOString() });
    await this.save({ ...r, request, job });
    r.job = job;
    r.request = request;
    this.emit(job);
  }

  private async publishRecord(record: Record): Promise<void> {
    const id = record.job.jobId;
    const work = join(this.options.root, "work");
    const stage = join(work, `stage-${id}`);
    await mkdir(stage, { mode: 0o700 });
    try {
      await durableJson(join(stage, "record.json"), record);
      await rename(stage, this.directory(id));
      try {
        await syncDirectory(join(this.options.root, "jobs"));
        await syncDirectory(work);
      } catch (error) {
        this.ready = false;
        throw error;
      }
    } finally {
      await rm(stage, { recursive: true, force: true });
    }
  }
  async create(value: unknown, key: string): Promise<VideoJob> {
    const request = videoGenerationRequestSchema.parse(value);
    const parsed = z.string().uuid().safeParse(key);
    if (!parsed.success) throw new VideoError("invalid_idempotency_key", 400, "Idempotency-Key must be a UUID");
    key = parsed.data.toLowerCase(); const digest = hash(JSON.stringify(request));
    return this.serial(async () => {
      const previous = this.keys.get(key);
      if (previous) {
        if (previous.hash !== digest) throw new VideoError("idempotency_conflict", 409, "key is already used for a different video request");
        return structuredClone(previous.job);
      }
      if (!this.ready || this.closed || !this.options.variants.available) throw new VideoError("video_unavailable", 503, "video generation is unavailable");
      this.options.admission?.();
      const releaseExclusive = this.options.execution.exclusive();
      let finish: (() => void) | undefined;
      let committed = false;
      try {
        const disk = await statfs(this.options.root);
        const usage = [...this.records.values()].reduce((sum, r) => sum + (r.job.result?.bytes ?? 0), 0);
        const saved = [...this.records.values()].filter(r => r.job.status === "completed" && r.job.result).length;
        if (saved >= 1000 || usage + 64 * 1024 ** 2 > (this.options.maxBytes ?? 10 * 1024 ** 3) || disk.bavail * disk.bsize < 2 * 1024 ** 3) {
          throw new VideoError("video_storage_full", 507, "video storage is full; delete saved videos before generating");
        }
        const id = `video_${randomUUID().replaceAll("-", "")}`, now = new Date().toISOString();
        const r: Record = { key, hash: digest, request, job: { jobId: id, status: "queued", phase: "queued", createdAt: now, updatedAt: now,
          statusUrl: `/v1/videos/generations/${id}`, eventsUrl: `/v1/videos/generations/${id}/events` } };
        finish = this.options.beginWorkload?.();
        await this.publishRecord(r);
        this.records.set(id, r); this.keys.set(key, r);
        const abort = new AbortController();
        const done = Promise.resolve().then(() => this.run(r, abort.signal)).catch(error => {
          this.ready = false; this.options.execution.quarantine(); throw error;
        }).finally(() => {
          finish?.(); releaseExclusive(); this.active = undefined;
        });
        this.active = { id, abort, done }; committed = true;
        void done.catch(() => { this.ready = false; this.options.execution.quarantine(); console.error("video journal failure; new on-demand work quarantined"); });
        return structuredClone(r.job);
      } finally { if (!committed) { finish?.(); releaseExclusive(); } }
    });
  }
  private async run(r: Record, abort: AbortSignal) {
    const signal = AbortSignal.any([abort, AbortSignal.timeout(this.options.timeoutMs ?? 1_200_000)]);
    let release: (() => Promise<void>) | undefined, failure: unknown;
    try {
      await this.serial(() => this.update(r, { status: "running", phase: "starting" }));
      signal.throwIfAborted();
      release = await this.options.variants.acquire("video", signal);
      await this.serial(() => this.update(r, { phase: "generating" }));
      const response = await (this.options.fetchImpl ?? fetch)(new URL("/v1/generations", this.options.endpoint), {
        // The worker is silent throughout inference. Use the job's abort/deadline,
        // rather than Bun's shorter default socket idle timeout.
        method: "POST", headers: { "content-type": "application/json" }, redirect: "error", signal, timeout: false,
        body: JSON.stringify({ ...r.request, jobId: r.job.jobId }),
      });
      if (!response.ok) { await response.body?.cancel(); throw new Error(`video worker returned HTTP ${response.status}`); }
      const reader = response.body?.getReader(); if (!reader) throw new Error("empty video worker response");
      const chunks: Uint8Array[] = []; let size = 0;
      try { for (;;) { const c = await reader.read(); if (c.done) break; size += c.value.length; if (size > 64 * 1024) throw new Error("oversized video worker response"); chunks.push(c.value); } }
      finally { await reader.cancel().catch(() => {}); reader.releaseLock(); }
      const metadata = z.object({ modelRevision: z.string().regex(/^[a-f0-9]{40}$/), engineSha256: z.string().regex(/^[a-f0-9]{64}$/), quantization: z.literal("Q4_K_M"),
        mimeType: z.literal("video/webm"), encoding: videoEncodingSchema,
        bytes: z.number().int().positive(), sha256: z.string().regex(/^[a-f0-9]{64}$/) }).strict().parse(JSON.parse(Buffer.concat(chunks).toString()));
      signal.throwIfAborted();
      const data = await safeFile(this.options.root, join(this.options.root, "work", r.job.jobId, "output.webm"), 64 * 1024 ** 2);
      if (data.length !== metadata.bytes || hash(data) !== metadata.sha256) throw new Error("video artifact verification failed");
      const result = videoArtifactSchema.parse({ ...metadata, id: r.job.jobId, model: r.request.model, title: r.request.title,
        createdAt: r.job.createdAt, width: 480, height: 480, durationSeconds: 5, fps: 24, frames: 120,
        seed: r.request.seed, steps: 4, contentUrl: `/v1/videos/generations/${r.job.jobId}/content`,
        metadataUrl: `/v1/videos/generations/${r.job.jobId}/metadata` });
      const output = await open(join(this.directory(r.job.jobId), "output.webm"), "wx", 0o600);
      try { await output.writeFile(data); await output.sync(); } finally { await output.close(); }
      await syncDirectory(this.directory(r.job.jobId));
      await durableJson(join(this.directory(r.job.jobId), "metadata.json"), { ...result, request: r.request });
      await this.serial(() => this.update(r, { phase: "stopping", result }));
      signal.throwIfAborted();
    } catch (error) {
      failure = error;
      if (!signal.aborted) console.error(JSON.stringify({ event: "video_execution_failed", jobId: r.job.jobId,
        name: error instanceof Error ? error.name : "unknown",
        code: error && typeof error === "object" && "code" in error && typeof error.code === "string" ? error.code : undefined }));
    }
    finally {
      try { await release?.(); }
      catch (error) { failure = error; this.options.execution.quarantine(); }
      await this.serial(async () => {
      if (failure instanceof MediaVariantStopError || !this.options.variants.available) {
        this.options.execution.quarantine();
        await this.update(r, { status: "failed", phase: "failed", error: { code: "worker_stop_failed", message: "video worker shutdown is unconfirmed; on-demand execution quarantined" } });
      } else if (failure || signal.aborted || r.cancelRequested) {
        const cancelled = r.cancelRequested === true || abort.aborted;
        await this.update(r, { status: cancelled ? "cancelled" : "failed", phase: cancelled ? "cancelled" : "failed", result: undefined,
          error: { code: cancelled ? "cancelled" : signal.aborted ? "generation_timeout" : "video_generation_failed", message: cancelled ? "video generation cancelled" : "video generation failed" } });
        await this.removeOutput(r.job.jobId);
      } else await this.update(r, { status: "completed", phase: "completed" });
      });
      if (this.options.variants.available) await rm(join(this.options.root, "work", r.job.jobId), { recursive: true, force: true });
    }
  }
  async cancel(id: string) {
    const active = await this.serial(async () => {
      const r = this.records.get(id);
      if (!r || terminal(r.job) || this.active?.id !== id) return undefined;
      const active = this.active;
      if (!r.cancelRequested) {
        await this.save({ ...r, cancelRequested: true });
        r.cancelRequested = true;
      }
      active.abort.abort();
      return active;
    });
    await active?.done;
    return this.get(id);
  }
  async delete(id: string): Promise<boolean> {
    return await this.serial(async () => {
      const r = this.records.get(id); if (!r) return false;
      if (!terminal(r.job) || r.job.error?.code === "worker_stop_failed") throw new VideoError("video_busy", 409, "cancel video and confirm worker shutdown before deletion");
      if (r.job.error?.code !== "deleted") {
        const redacted = { ...r.request, prompt: "(deleted)", title: "Deleted video" };
        await this.update(r, { status: "cancelled", phase: "cancelled", result: undefined, error: { code: "deleted", message: "saved video deleted" } }, redacted);
      }
      await this.removeOutput(id);
      return true;
    });
  }
  async close() { this.closed = true; if (this.active) { const active = this.active; active.abort.abort(); await active.done; } }
}
