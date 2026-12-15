import type { Context, Hono } from "hono";
import { upgradeWebSocket, websocket } from "hono/bun";
import type { WSContext } from "hono/ws";
import type { AgentConnectionController } from "./agent-connection-controller";
import type { GatewayRouteOptions } from "./app-gateway-ingress";

const speechPath = "/v1/audio/speech/stream";
const transcriptionPath = "/v1/audio/transcriptions/stream";
const maxBytes = 65536;
export const speechWebsocket = {
  ...websocket, maxPayloadLength: maxBytes, idleTimeout: 60,
  backpressureLimit: 96000, closeOnBackpressureLimit: true,
};

type Dispatch = (c: Context, route: GatewayRouteOptions) => Promise<Response>;
type Send = (data: string | ArrayBuffer) => void;

// An idle client has no upstream, model lease or execution slot. Each start
// runs through the same allocation admission and teardown as an HTTP request.
export interface SpeechChannel {
  model: string;
  signal: AbortSignal;
  run(endpoint: string, signal: AbortSignal, valid: () => boolean): Promise<void>;
}

class Turn implements SpeechChannel {
  readonly controller = new AbortController();
  readonly signal = this.controller.signal;
  private upstream?: WebSocket;
  private pending: (string | ArrayBuffer)[] = [];
  private pendingBytes = 0;
  private ready = false;
  terminal?: string;

  private revision = 0;
  private inputClosed = false;

  constructor(readonly id: string, readonly model: string, private send: Send,
    readonly transcription: boolean) {}

  audio(data: ArrayBuffer) {
    if (!this.transcription || !this.ready || this.inputClosed || !data.byteLength
      || data.byteLength > maxBytes || data.byteLength % 2) return false;
    this.forward(data);
    return true;
  }

  control(type: string, raw: string) {
    if (this.transcription) {
      if (type === "cancel" && !this.ready) {
        this.terminal = JSON.stringify({ type: "cancelled", id: this.id });
        this.controller.abort();
        return true;
      }
      if (!["commit", "finish", "cancel"].includes(type) || (this.inputClosed && type !== "cancel")) return false;
      this.inputClosed = true;
    } else if (!["text", "finish", "flush", "cancel"].includes(type)) return false;
    this.forward(raw);
    return true;
  }

  forward(raw: string | ArrayBuffer) {
    if (this.terminal) return;
    if (this.upstream?.readyState === WebSocket.OPEN && this.ready) {
      if (this.upstream.bufferedAmount > maxBytes) return this.controller.abort();
      this.upstream.send(raw);
    } else {
      this.pendingBytes += Buffer.byteLength(raw);
      if (this.pendingBytes > maxBytes) return this.controller.abort();
      this.pending.push(raw);
    }
  }

  async run(endpoint: string, signal: AbortSignal, valid: () => boolean) {
    const url = new URL(this.transcription ? transcriptionPath : speechPath, endpoint);
    url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
    signal.throwIfAborted();
    const upstream = this.upstream = new WebSocket(url);
    upstream.binaryType = "arraybuffer";
    const check = setInterval(() => {
      if (!valid()) this.controller.abort();
    }, 500);
    const close = () => upstream.close();
    signal.addEventListener("abort", close, { once: true });
    try {
      await new Promise<void>((resolve, reject) => {
        const failed = () => reject(new Error("speech provider disconnected"));
        upstream.onclose = upstream.onerror = failed;
        upstream.onopen = () => {
          if (signal.aborted || !valid()) return failed();
          upstream.send(this.pending.shift()!);
        };
        upstream.onmessage = ({ data }) => {
          if (this.terminal || signal.aborted || this.signal.aborted) return;
          if (typeof data !== "string") {
            if (this.transcription || !this.ready || !(data instanceof ArrayBuffer) || data.byteLength % 2) return failed();
            this.send(data);
            return;
          }
          let event;
          try { event = JSON.parse(data); } catch { return failed(); }
          if (event?.id !== this.id) return failed();
          if (event.type === "ready" && !this.ready && event.sample_rate === (this.transcription ? 16000 : 24000) &&
              event.channels === 1 && event.format === "s16le" && event.model === this.model) {
            this.ready = true;
            this.send(data);
            for (const message of this.pending) upstream.send(message);
            this.pending = [];
          } else if (this.transcription && this.ready && ["partial", "correction"].includes(event.type)) {
            if (!Number.isSafeInteger(event.revision) || event.revision <= this.revision
              || typeof event.text !== "string" || Buffer.byteLength(data) > maxBytes) return failed();
            this.revision = event.revision;
            this.send(data);
          } else if (["done", "cancelled", "error"].includes(event.type)) {
            // Delay the terminal until the execution gate has released the slot.
            this.terminal = data;
            resolve();
          } else failed();
        };
      });
    } finally {
      clearInterval(check);
      signal.removeEventListener("abort", close);
      close();
    }
  }
}

export function registerSpeechSocket(app: Hono, handle: Dispatch, connections?: AgentConnectionController) {
  registerSocket(app, handle, false, connections);
  registerSocket(app, handle, true, connections);
}

function registerSocket(app: Hono, handle: Dispatch, transcription: boolean, connections?: AgentConnectionController) {
  const path = transcription ? transcriptionPath : speechPath;
  const protocol = transcription ? "openai.audio-transcriptions.v1" : "openai.audio-speech.v1";
  app.get(path, async (c, next) => {
    if (c.req.header("upgrade")?.toLowerCase() !== "websocket") return c.body(null, 426);
    const auth = c.req.header("authorization");
    if (auth?.startsWith("Bearer larm_conn_v1.")) {
      try {
        if (connections?.verifyProviderToken(auth.slice(7)).provider.protocol !== protocol) {
          return c.body(null, 403);
        }
      } catch { return c.body(null, 401); }
    }
    if (new URL(c.req.url).search) return c.body(null, 400);
    return upgradeWebSocket(() => {
      let active: Turn | undefined;
      const start = async (turn: Turn, ws: WSContext) => {
        let code = "unavailable";
        try {
          const res = await handle(c, {
            protocol, upstreamPath: path, bodyMode: "none",
            maxBodyBytes: 0, speechSocket: turn,
          });
          if (res.status === 429) code = "busy";
          else if (res.status === 401 || res.status === 403) code = "forbidden";
          else if (res.status < 500) code = "invalid_request";
          await res.body?.cancel();
        } catch { /* The client receives no internal error data. */ }
        finally {
          active = undefined;
          if (ws.readyState === 1) {
            ws.send(turn.terminal ?? JSON.stringify({ type: "error", id: turn.id, code }));
          }
        }
      };
      return {
        onClose() { active?.controller.abort(); },
        onMessage(event, ws) {
          const raw = event.data;
          if (typeof raw !== "string") {
            const pcm = raw instanceof ArrayBuffer ? raw
              : ArrayBuffer.isView(raw) ? new Uint8Array(raw.buffer, raw.byteOffset, raw.byteLength).slice().buffer : undefined;
            if (!pcm || !active?.audio(pcm)) ws.close(1003);
            return;
          }
          let message;
          try { message = JSON.parse(raw); } catch { return ws.close(1008); }
          const id = message?.id;
          if (typeof id !== "string" || !/^[\w.-]{1,128}$/.test(id)) return ws.close(1008);
          if (message.type === "start") {
            if (active) return ws.send(JSON.stringify({ type: "error", id, code: "busy" }));
            if (typeof message.model !== "string" || !message.model) return ws.close(1008);
            if (message.sample_rate !== undefined && message.sample_rate !== (transcription ? 16000 : 24000)) {
              return ws.send(JSON.stringify({ type: "error", id, code: "unsupported_sample_rate" }));
            }
            active = new Turn(id, message.model, data => ws.send(data), transcription);
            active.forward(raw);
            void start(active, ws);
          } else if (!active || active.id !== id || !active.control(message.type, raw)) {
            ws.send(JSON.stringify({ type: "error", id, code: "invalid_state" }));
          }
        },
      };
    })(c, next);
  });
}
