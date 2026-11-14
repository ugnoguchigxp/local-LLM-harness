import { type OnDemandExecution } from "@larm/core";
import type { MiddlewareHandler } from "hono";

export function isOnDemandRequest(method: string, path: string): boolean {
  if (method === "GET") return path === "/v1/audio/voices" || /\/health$/.test(path) && path !== "/health" && path !== "/ready";
  if (method !== "POST") return false;
  if (["/prepare", "/resolve", "/v1/allocations", "/v1/agent-connections"].includes(path)) return true;
  if (/^\/v1\/(?:allocations\/[^/]+\/resolve|agent-connections\/[^/]+\/claim|local-services\/[^/]+\/leases)$/.test(path)) return true;
  return /^\/v[12]\/(?:chat\/completions(?:\/input-tokens)?|audio\/(?:speech|transcriptions)|embed|systemone|vision\/perceive|images\/generations|music\/generations|3d\/generations(?:\/[^/]+\/retry)?|compute\/jobs|decision\/training-jobs|contexts|context-views|context-sources|context-measurements|context-forget-operations)$/.test(path);
}

export function onDemandPolicy(execution: OnDemandExecution): MiddlewareHandler {
  return async (c, next) => {
    if (!isOnDemandRequest(c.req.method, c.req.path)) return next();
    const release = execution.enter(); let deferred = false;
    try {
      await next();
      if (!c.error && c.res.body && c.res.headers.get("content-type")?.includes("text/event-stream")) {
        const response = c.res, reader = response.body!.getReader(); deferred = true;
        c.res = new Response(new ReadableStream({
          async pull(controller) { try { const chunk = await reader.read(); if (chunk.done) { release(); controller.close(); } else controller.enqueue(chunk.value); } catch (error) { release(); controller.error(error); } },
          async cancel(reason) { try { await reader.cancel(reason); } finally { release(); } },
        }), response);
      }
    } finally { if (!deferred) release(); }
  };
}
