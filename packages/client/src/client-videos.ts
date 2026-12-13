import { videoGenerationRequestSchema, videoJobSchema, videoListSchema, videoIdSchema,
  type VideoGenerationRequestInput } from "@larm/core";
import { delay } from "./client-helpers";
import { LarmApiError } from "./errors";

const videoEventTimeoutMs = 25 * 60_000;

export class ClientVideos {
  constructor(private readonly request: (path: string, init?: RequestInit, timeoutMs?: number) => Promise<Response>) {}
  async generate(input: VideoGenerationRequestInput, idempotencyKey: string, signal?: AbortSignal) {
    return videoJobSchema.parse(await (await this.request("/v1/videos/generations", { method: "POST", signal,
      headers: { "content-type": "application/json", "idempotency-key": idempotencyKey }, body: JSON.stringify(videoGenerationRequestSchema.parse(input)) })).json());
  }
  async job(id: string, signal?: AbortSignal) { return videoJobSchema.parse(await (await this.request(`/v1/videos/generations/${videoIdSchema.parse(id)}`, { signal })).json()); }
  async cancel(id: string, signal?: AbortSignal) { return videoJobSchema.parse(await (await this.request(`/v1/videos/generations/${videoIdSchema.parse(id)}`, { method: "DELETE", signal })).json()); }
  async list(signal?: AbortSignal) { return videoListSchema.parse(await (await this.request("/v1/videos", { signal })).json()); }
  content(id: string, signal?: AbortSignal) { return this.request(`/v1/videos/generations/${videoIdSchema.parse(id)}/content`, { signal }); }
  async events(id: string, signal?: AbortSignal) {
    const path = `/v1/videos/generations/${videoIdSchema.parse(id)}/events`;
    const controller = new AbortController();
    const deadline = Date.now() + videoEventTimeoutMs;
    const subscription = AbortSignal.any([
      controller.signal, AbortSignal.timeout(videoEventTimeoutMs), ...(signal ? [signal] : []),
    ]);
    const connect = () => this.request(path, {
      signal: subscription, headers: { accept: "text/event-stream" },
    }, Math.max(1, deadline - Date.now()));
    const response = await connect();
    if (!response.body) return response;
    let reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
    let buffer = "";
    let lastEvent: string | undefined;
    const encoder = new TextEncoder();
    const body = new ReadableStream<Uint8Array>({
      async pull(stream) {
        while (!subscription.aborted) {
          const separator = /\r?\n\r?\n/.exec(buffer);
          if (separator) {
            const event = buffer.slice(0, separator.index);
            buffer = buffer.slice(separator.index + separator[0].length);
            if (event === lastEvent) continue;
            if (/^event:/m.test(event)) lastEvent = event;
            stream.enqueue(encoder.encode(event + "\n\n"));
            if (/^event: (completed|failed|cancelled)\r?$/m.test(event)) {
              stream.close();
              await reader.cancel().catch(() => {});
            }
            return;
          }
          const chunk = await reader.read().catch(() => undefined);
          if (chunk && !chunk.done) {
            buffer += chunk.value;
            if (buffer.length > 256 * 1024) {
              await reader.cancel().catch(() => {});
              throw new Error("video event exceeded the maximum frame size");
            }
            continue;
          }
          reader.releaseLock();
          buffer = "";
          for (;;) {
            await delay(250, subscription);
            try {
              const resumed = await connect();
              if (!resumed.body) continue;
              reader = resumed.body.pipeThrough(new TextDecoderStream()).getReader();
              break;
            } catch (error) {
              subscription.throwIfAborted();
              if (error instanceof LarmApiError && error.status < 500 && error.status !== 429) throw error;
            }
          }
        }
        subscription.throwIfAborted();
      },
      async cancel(reason) {
        controller.abort(reason);
        await reader.cancel(reason).catch(() => {});
      },
    });
    return new Response(body, { status: response.status, statusText: response.statusText, headers: response.headers });
  }
  async delete(id: string, signal?: AbortSignal) { await this.request(`/v1/videos/${videoIdSchema.parse(id)}`, { method: "DELETE", signal }); }
}
