import { videoGenerationRequestSchema, videoJobSchema, videoListSchema, videoIdSchema,
  type VideoGenerationRequestInput } from "@larm/core";

export class ClientVideos {
  constructor(private readonly request: (path: string, init?: RequestInit) => Promise<Response>) {}
  async generate(input: VideoGenerationRequestInput, idempotencyKey: string, signal?: AbortSignal) {
    return videoJobSchema.parse(await (await this.request("/v1/videos/generations", { method: "POST", signal,
      headers: { "content-type": "application/json", "idempotency-key": idempotencyKey }, body: JSON.stringify(videoGenerationRequestSchema.parse(input)) })).json());
  }
  async job(id: string, signal?: AbortSignal) { return videoJobSchema.parse(await (await this.request(`/v1/videos/generations/${videoIdSchema.parse(id)}`, { signal })).json()); }
  async cancel(id: string, signal?: AbortSignal) { return videoJobSchema.parse(await (await this.request(`/v1/videos/generations/${videoIdSchema.parse(id)}`, { method: "DELETE", signal })).json()); }
  async list(signal?: AbortSignal) { return videoListSchema.parse(await (await this.request("/v1/videos", { signal })).json()); }
  content(id: string, signal?: AbortSignal) { return this.request(`/v1/videos/generations/${videoIdSchema.parse(id)}/content`, { signal }); }
  events(id: string, signal?: AbortSignal) { return this.request(`/v1/videos/generations/${videoIdSchema.parse(id)}/events`, { signal }); }
  async delete(id: string, signal?: AbortSignal) { await this.request(`/v1/videos/${videoIdSchema.parse(id)}`, { method: "DELETE", signal }); }
}
