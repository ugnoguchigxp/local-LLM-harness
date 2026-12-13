import { MediaVariantResourceError, type MediaVariantManager } from "@larm/backends";
import { imageGenerationRequestSchema, imageGenerationResponseSchema, type ImageGenerationRequest, type ImageModelConfig } from "@larm/core";
import { withAbort } from "./http-body";

async function readWorkerJson(response: Response, signal: AbortSignal): Promise<unknown> {
  const reader = response.body?.getReader();
  if (!reader) throw new Error("image worker returned an empty response");
  const limit = 64 * 1024;
  try {
    if (Number(response.headers.get("content-length")) > limit) throw new Error("image worker response exceeds size limit");
    const chunks: Uint8Array[] = [];
    let size = 0;
    while (true) {
      const chunk = await withAbort(reader.read(), signal);
      if (chunk.done) break;
      size += chunk.value.byteLength;
      if (size > limit) throw new Error("image worker response exceeds size limit");
      chunks.push(chunk.value);
    }
    const bytes = new Uint8Array(size);
    let offset = 0;
    for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength; }
    return JSON.parse(new TextDecoder().decode(bytes));
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

export class ImageModelUnavailableError extends Error {
  constructor() { super("selected image model is not configured or its runtime assets are unavailable"); }
}

export class InvalidImageRequestError extends Error {}

export class ImageWorkerStopError extends Error {
  constructor(readonly artifact: unknown, cause: unknown) {
    super("image artifact saved but model worker shutdown failed", { cause });
  }
}

export class ImageGenerationProvider {
  constructor(private readonly endpoint: string, private readonly variants: MediaVariantManager,
    private readonly models: ImageModelConfig,
    private readonly fetchImpl: (input: URL, init: RequestInit) => Promise<Response> = fetch,
    private readonly verifyArtifact?: (id: string) => Promise<boolean>,
    private readonly beginWorkload?: () => () => void,
    private readonly onMonitoringTransition?: (id: string, state: string, reason?: string) => void) {}

  resolveModel(input: ImageGenerationRequest) { return input.model ?? this.models.defaultModel; }

  async generate(input: ImageGenerationRequest, signal?: AbortSignal) {
    const parsed = imageGenerationRequestSchema.safeParse(input);
    if (!parsed.success) throw new InvalidImageRequestError("invalid image generation request");
    input = parsed.data;
    const selected = this.models.models[this.resolveModel(input)];
    if (!selected) throw new ImageModelUnavailableError();
    if (input.steps !== undefined && input.steps !== selected.steps) throw new InvalidImageRequestError(`selected image model requires ${selected.steps} steps`);
    const monitoringId = `image-${crypto.randomUUID()}`;
    const observe = (state: string, reason?: string) => { try { this.onMonitoringTransition?.(monitoringId, state, reason); } catch { /* Observation only. */ } };
    const finish = this.beginWorkload?.();
    observe("started");
    try { const result = await this.generateTracked(input, signal); observe(signal?.aborted ? "cancelled" : "completed"); return result; }
    catch (e) { observe(signal?.aborted ? "cancelled" : "failed", "generation_failed"); throw e; }
    finally { finish?.(); }
  }

  private async generateTracked(input: ImageGenerationRequest, signal?: AbortSignal) {
    signal = AbortSignal.any([...(signal ? [signal] : []), AbortSignal.timeout(900_000)]);
    const selected = this.models.models[this.resolveModel(input)]!;
    const release = await this.variants.acquire("image", signal);
    let artifact: unknown;
    try {
      signal?.throwIfAborted();
      const response = await this.fetchImpl(new URL("/v1/generations", this.endpoint), {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(input),
        redirect: "error",
        signal,
      });
      if (!response.ok) {
        if (response.status === 503 && response.headers.get("content-type")?.includes("application/json")) {
          let error: unknown;
          try { error = await readWorkerJson(response, signal); }
          catch { signal.throwIfAborted(); }
          if (typeof error === "object" && error !== null && "error" in error && error.error === "image_model_unavailable") {
            throw new ImageModelUnavailableError();
          }
          if (typeof error === "object" && error !== null && "error" in error && error.error === "image_resource_exhausted") {
            throw new MediaVariantResourceError("live_memory_exhausted", "insufficient available memory for selected image model");
          }
        } else { await response.body?.cancel(); }
        throw new Error(`image provider returned HTTP ${response.status}`);
      }
      const result = imageGenerationResponseSchema.parse(await readWorkerJson(response, signal));
      const image = result.artifact;
      if (image.model !== selected.modelSource || image.modelRevision !== selected.modelRevision
        || image.steps !== selected.steps || image.width !== (input.width ?? 512) || image.height !== (input.height ?? 512)
        || image.format !== (input.format ?? "webp") || image.seed !== (input.seed ?? 0)
        || image.contentUrl !== `/v1/image-artifacts/${image.id}/content`) {
        throw new Error("generated image metadata does not match the requested model or output parameters");
      }
      if (this.verifyArtifact && !await this.verifyArtifact(result.artifact.id)) throw new Error("generated image artifact is not readable by Control");
      artifact = result.artifact;
      return { ...result, artifacts: [result.artifact] };
    } finally {
      try { await release(); }
      catch (error) { throw new ImageWorkerStopError(artifact, error); }
    }
  }
}
