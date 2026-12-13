import type { Context, Hono } from "hono";
import { upgradeWebSocket, websocket } from "hono/bun";
import type { WSContext } from "hono/ws";
import type { AgentConnectionController } from "./agent-connection-controller";
import type { GatewayRouteOptions } from "./app-gateway-ingress";

const path = "/v1/audio/speech/stream";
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
  private pending: string[] = [];
  private pendingBytes = 0;
  private ready = false;
  terminal?: string;

  constructor(readonly id: string, readonly model: string, private send: Send) {}

  forward(raw: string) {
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
    const url = new URL(path, endpoint);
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
            if (!this.ready || !(data instanceof ArrayBuffer) || data.byteLength % 2) return failed();
            this.send(data);
            return;
          }
          let event;
          try { event = JSON.parse(data); } catch { return failed(); }
          if (event?.id !== this.id) return failed();
          if (event.type === "ready" && !this.ready && event.sample_rate === 24000 &&
              event.channels === 1 && event.format === "s16le" && event.model === this.model) {
            this.ready = true;
            this.send(data);
            for (const message of this.pending) upstream.send(message);
            this.pending = [];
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
  app.get(path, async (c, next) => {
    if (c.req.header("upgrade")?.toLowerCase() !== "websocket") return c.body(null, 426);
    const auth = c.req.header("authorization");
    if (auth?.startsWith("Bearer larm_conn_v1.")) {
      try {
        if (connections?.verifyProviderToken(auth.slice(7)).provider.protocol !== "openai.audio-speech.v1") {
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
            protocol: "openai.audio-speech.v1", upstreamPath: path, bodyMode: "none",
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
          if (typeof raw !== "string") return ws.close(1003);
          let message;
          try { message = JSON.parse(raw); } catch { return ws.close(1008); }
          const id = message?.id;
          if (typeof id !== "string" || !/^[\w.-]{1,128}$/.test(id)) return ws.close(1008);
          if (message.type === "start") {
            if (active) return ws.send(JSON.stringify({ type: "error", id, code: "busy" }));
            if (typeof message.model !== "string" || !message.model) return ws.close(1008);
            if (message.sample_rate !== undefined && message.sample_rate !== 24000) {
              return ws.send(JSON.stringify({ type: "error", id, code: "unsupported_sample_rate" }));
            }
            active = new Turn(id, message.model, data => ws.send(data));
            active.forward(raw);
            void start(active, ws);
          } else if (active && active.id === id && ["text", "finish", "flush", "cancel"].includes(message.type)) {
            active.forward(raw);
          } else ws.send(JSON.stringify({ type: "error", id, code: "invalid_state" }));
        },
      };
    })(c, next);
  });
}
