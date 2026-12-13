import { type OnDemandExecution } from "@larm/core";
import type { MiddlewareHandler } from "hono";

export { isOnDemandRequest } from "@larm/core";
import { isOnDemandRequest } from "@larm/core";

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
