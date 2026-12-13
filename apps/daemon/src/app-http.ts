import { providerStartupPolicy, type Allocation, type AllocationRequest, type ClusterState, type Registry } from "@larm/core";
import { createHash } from "node:crypto";
import { readBodyLimited, RequestBodyError } from "./http-body";

export function errorBody(code: string, message: string) {
  return { error: { code, message } };
}

export function openAiErrorBody(code: string, message: string, param: string | null = null) {
  return {
    error: {
      message,
      type: "invalid_request_error",
      param,
      code,
    },
  };
}

export function publicRuntime(runtime: Registry["runtimes"][number]) {
  return {
    id: runtime.id,
    capability: runtime.capability,
    protocol: runtime.protocol,
    policy: { class: runtime.policy.class },
    startupPolicy: providerStartupPolicy(runtime),
  };
}

export function publicClusterState(state: ClusterState) {
  return {
    generatedAt: state.generatedAt,
    online: state.node.online,
    runtimes: state.runtimes.map((runtime) => ({
      id: runtime.id,
      status: runtime.status,
      class: runtime.class,
      capability: runtime.capability,
      observedAt: runtime.observedAt,
      ...(runtime.health ? { health: { ok: runtime.health.ok } } : {}),
    })),
  };
}

export function inspectionRuntime(runtime: Registry["runtimes"][number]) {
  return {
    id: runtime.id,
    capability: runtime.capability,
    protocol: runtime.protocol,
    ...(runtime.embedding ? { embedding: runtime.embedding } : {}),
    backend: runtime.backend,
    node: runtime.node,
    policy: runtime.policy,
    resources: runtime.resources,
    ...(runtime.contextPools ? { contextPools: runtime.contextPools } : {}),
    ...(runtime.promptRetention ? { promptRetention: runtime.promptRetention } : {}),
    deployment: runtime.deployment,
  };
}

export function publicAllocation(allocation: Allocation) {
  return {
    ...allocation,
    bindings: allocation.bindings.map(({
      endpoint: _endpoint,
      providerRevision: _providerRevision,
      instanceId: _instanceId,
      instanceGeneration: _instanceGeneration,
      ...binding
    }) => binding),
  };
}

export async function readJson(c: { req: { raw: Request } }, maxBytes: number): Promise<unknown> {
  let body: Uint8Array;
  try {
    body = await readBodyLimited(c.req.raw, maxBytes);
  } catch (err) {
    if (err instanceof RequestBodyError) {
      throw err;
    }
    throw new RequestBodyError("bad_request", "request body could not be read", 400);
  }
  try {
    return JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(body));
  } catch {
    throw new RequestBodyError("bad_request", "request body must be valid UTF-8 JSON", 400);
  }
}

export function normalizedAllocationRequestHash(request: AllocationRequest): string {
  const normalized = {
    ...request,
    requirements: [...request.requirements].sort((left, right) => {
      const leftKey = `${left.capability}\0${left.route}`;
      const rightKey = `${right.capability}\0${right.route}`;
      return leftKey < rightKey ? -1 : leftKey > rightKey ? 1 : 0;
    }),
  };
  return createHash("sha256").update(JSON.stringify(normalized)).digest("hex");
}
