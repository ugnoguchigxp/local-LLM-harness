import { expect, test } from "bun:test";
import {
  compileProviderRevision,
  deriveStatus,
  type LlamaSwapRuntimeDefinition,
  type RuntimeDefinition,
} from "@larm/core";
import { LlamaSwapBackend, parseRunning } from "./llama-swap";
import { LifecycleError } from "./types";

function definition(listen: string, cls: "resident" | "preferred" = "preferred"): LlamaSwapRuntimeDefinition {
  return {
    id: cls === "resident" ? "qwen-general" : "qwen-worker",
    capability: ["llm.general"],
    protocol: "openai.chat-completions.v1",
    backend: "llama-swap",
    node: "ai395-01",
    policy: { class: cls },
    resources: { estimatedMemoryGB: 24, maxConcurrentRequests: 1, maxQueuedRequests: 0, queueTimeoutMs: 100 },
    deployment: {
      modelId: cls === "resident" ? "qwen-general" : "qwen-worker",
      listen,
      endpoint: listen,
      backendEndpoint: `${listen}/upstream/${cls === "resident" ? "qwen-general" : "qwen-worker"}`,
    },
  };
}

function fakeSwap(options: {
  states: Map<string, string>;
  loads?: string[];
  unloads?: string[];
  busy?: boolean;
}) {
  const loads = options.loads ?? [];
  const unloads = options.unloads ?? [];
  const server = Bun.serve({
    port: 0,
    fetch(req) {
      const url = new URL(req.url);
      if (url.pathname === "/running") {
        const running = [...options.states.entries()]
          .filter(([, state]) => state !== "stopped")
          .map(([model, state]) => ({ model, state }));
        return Response.json({ running });
      }
      const loadMatch = url.pathname.match(/^\/api\/models\/load\/([^/]+)$/);
      if (loadMatch && req.method === "POST") {
        const id = decodeURIComponent(loadMatch[1] ?? "");
        loads.push(id);
        options.states.set(id, "ready");
        return new Response("OK");
      }
      const unloadMatch = url.pathname.match(/^\/api\/models\/unload\/([^/]+)$/);
      if (unloadMatch && req.method === "POST") {
        const id = decodeURIComponent(unloadMatch[1] ?? "");
        unloads.push(id);
        options.states.set(id, "stopped");
        return new Response("OK");
      }
      const healthMatch = url.pathname.match(/^\/upstream\/([^/]+)\/health$/);
      if (healthMatch) {
        const id = decodeURIComponent(healthMatch[1] ?? "");
        if (options.states.get(id) !== "ready") {
          return new Response("loading", { status: 503 });
        }
        if (url.searchParams.get("fail_on_no_slot") === "true" && options.busy) {
          return new Response("no slot", { status: 503 });
        }
        return Response.json({ status: "ok" });
      }
      return new Response("no", { status: 404 });
    },
  });
  return { server, loads, unloads, listen: `http://127.0.0.1:${server.port}` };
}

test("parseRunning accepts array and legacy single-object shapes", () => {
  expect(parseRunning(`{"running":[{"model":"qwen-worker","state":"ready"}]}`)).toEqual([
    { model: "qwen-worker", state: "ready" },
  ]);
  expect(parseRunning(`{"model":"qwen-worker","state":"starting"}`)).toEqual([
    { model: "qwen-worker", state: "starting" },
  ]);
  expect(parseRunning("{}")).toEqual([]);
});

test("observation shares one running response per listener and observes again on the next tick", async () => {
  const calls = new Map<string, number>();
  const first = "http://127.0.0.1:8083", second = "http://127.0.0.1:8084";
  const runtimes = Array.from({ length: 21 }, (_, index) => ({
    ...definition(index === 20 ? second : first), id: `runtime-${index}`,
  }));
  const backend = new LlamaSwapBackend(runtimes, { request: async url => {
    calls.set(url, (calls.get(url) ?? 0) + 1);
    return { ok: true, status: 200, body: JSON.stringify({ running: [] }) };
  } });
  expect(await backend.list()).toHaveLength(21);
  expect([...calls.values()]).toEqual([1, 1]);
  await backend.list();
  expect([...calls.values()]).toEqual([2, 2]);
});

test("model load monitoring records short failures and excludes cancelled late results", async () => {
  const runtime = definition("http://fixture");
  const states: string[] = [];
  const failing = new LlamaSwapBackend([runtime], { onModelLoad: (_id, state) => states.push(state), request: async () => ({ ok: false, status: 500, body: "PRIVATE upstream response" }) });
  await expect(failing.ensure(runtime)).rejects.toBeInstanceOf(LifecycleError);
  expect(states).toEqual(["loading", "failed"]);
  let finish!: () => void; const blocked = new Promise<void>(resolve => { finish = resolve; });
  let entered!: () => void; const started = new Promise<void>(resolve => { entered = resolve; });
  const cancelledStates: string[] = [], abort = new AbortController();
  const cancelled = new LlamaSwapBackend([runtime], { onModelLoad: (_id, state) => cancelledStates.push(state), request: async (_url, init) => {
    if (init?.method === "POST") { entered(); await blocked; return { ok: true, status: 200, body: "ok" }; }
    return { ok: true, status: 200, body: JSON.stringify({ running: [{ model: "qwen-worker", state: "ready" }] }) };
  } });
  const pending = cancelled.ensure(runtime, abort.signal); await started; abort.abort(new Error("caller cancelled")); finish();
  await expect(pending).rejects.toThrow(); expect(cancelledStates).toEqual(["loading"]);
});

test("HOT when llama-swap reports ready and upstream health is ok", async () => {
  const fake = fakeSwap({ states: new Map([["qwen-worker", "ready"]]) });
  try {
    const backend = new LlamaSwapBackend([definition(fake.listen)]);
    const probe = await backend.health("qwen-worker");
    expect(probe.healthOk).toBe(true);
    expect(probe.listening).toBe(true);
    expect(deriveStatus({ ...probe, startingGraceExpired: false })).toBe("HOT");
  } finally {
    fake.server.stop(true);
  }
});

test("BUSY when upstream fail_on_no_slot is 503", async () => {
  const fake = fakeSwap({
    states: new Map([["qwen-worker", "ready"]]),
    busy: true,
  });
  try {
    const backend = new LlamaSwapBackend([definition(fake.listen)]);
    const probe = await backend.health("qwen-worker");
    expect(probe.busy).toBe(true);
    expect(probe.healthOk).toBe(true);
    expect(deriveStatus({ ...probe, startingGraceExpired: false })).toBe("BUSY");
  } finally {
    fake.server.stop(true);
  }
});

test("STARTING when llama-swap reports starting", async () => {
  const fake = fakeSwap({ states: new Map([["qwen-worker", "starting"]]) });
  try {
    const backend = new LlamaSwapBackend([definition(fake.listen)]);
    const probe = await backend.health("qwen-worker");
    expect(probe.healthOk).toBe(false);
    expect(deriveStatus({ ...probe, startingGraceExpired: false })).toBe("STARTING");
  } finally {
    fake.server.stop(true);
  }
});

test("unreachable llama-swap cannot confirm that the runtime is cold", async () => {
  const backend = new LlamaSwapBackend([definition("http://127.0.0.1:1")], {
    probeTimeoutMs: 200,
  });
  const probe = await backend.health("qwen-worker");
  expect(probe.service).toBe("Unknown");
  expect(probe.detail).toBe("llama-swap is unreachable");
  expect(deriveStatus({ ...probe, startingGraceExpired: false })).toBe("FAILED");
});

test("an incomplete running response cannot confirm that a model has stopped", async () => {
  const backend = new LlamaSwapBackend([definition("http://127.0.0.1:8083")], {
    request: async () => ({ ok: true, status: 200, body: '{"running":[null]}' }),
  });
  expect(await backend.health("qwen-worker")).toMatchObject({ service: "Unknown", healthOk: false });
});

test("COLD when the model is not in /running", async () => {
  const fake = fakeSwap({ states: new Map() });
  try {
    const backend = new LlamaSwapBackend([definition(fake.listen)]);
    const probe = await backend.health("qwen-worker");
    expect(probe.service).toBe("Stopped");
    expect(deriveStatus({ ...probe, startingGraceExpired: false })).toBe("COLD");
  } finally {
    fake.server.stop(true);
  }
});

test("refuses to ensure or stop a resident runtime", async () => {
  const fake = fakeSwap({ states: new Map() });
  try {
    const runtime = definition(fake.listen, "resident");
    const backend = new LlamaSwapBackend([runtime]);
    await expect(backend.ensure(runtime)).rejects.toMatchObject({ code: "resident_protected" });
    await expect(backend.stop("qwen-general")).rejects.toBeInstanceOf(LifecycleError);
  } finally {
    fake.server.stop(true);
  }
});

test("ensure loads a preferred model and stop unloads it", async () => {
  const fake = fakeSwap({ states: new Map([["qwen-worker", "stopped"]]) });
  try {
    const runtime = definition(fake.listen);
    const backend = new LlamaSwapBackend([runtime], {
      readyTimeoutMs: 2000,
      sleep: async () => undefined,
    });
    const probe = await backend.ensure(runtime);
    expect(fake.loads).toEqual(["qwen-worker"]);
    expect(probe.healthOk).toBe(true);
    await backend.stop("qwen-worker");
    expect(fake.unloads).toEqual(["qwen-worker"]);
    const after = await backend.health("qwen-worker");
    expect(after.healthOk).toBe(false);
    expect(after.service).toBe("Stopped");
  } finally {
    fake.server.stop(true);
  }
});

test("instance lifecycle manages a resident revision without legacy protection", async () => {
  const states = new Map([["qwen-general", "stopped"]]);
  const fake = fakeSwap({ states });
  try {
    const runtime = definition(fake.listen, "resident");
    const backend = new LlamaSwapBackend([runtime], {
      readyTimeoutMs: 2_000,
      sleep: async () => undefined,
    });
    const revision = compileProviderRevision({ runtime, runtimeRelease: "resident-r1" });
    const instance = await backend.ensureInstance(revision, runtime);
    expect(instance.revision).toBe(revision.revision);
    expect((await backend.healthInstance(instance.id)).healthOk).toBeTrue();
    states.set("qwen-general", "stopped");
    const recovered = await backend.ensureInstance(revision, runtime);
    expect(recovered.id).not.toBe(instance.id);
    expect(recovered.generation).toBe(instance.generation + 1);
    expect(fake.loads).toEqual(["qwen-general", "qwen-general"]);
    const replacement = compileProviderRevision({ runtime, runtimeRelease: "resident-r2" });
    await expect(backend.ensureInstance(replacement, runtime)).rejects.toMatchObject({
      code: "revision_conflict",
    });
    await backend.stopInstance(instance.id);
    expect(fake.unloads).toEqual([]);
    await backend.stopInstance(recovered.id);
    expect(fake.unloads).toEqual(["qwen-general"]);
  } finally {
    fake.server.stop(true);
  }
});

test("ensure propagates caller cancellation to llama-swap requests", async () => {
  const runtime = definition("http://127.0.0.1:9");
  const controller = new AbortController();
  let requestSignal: AbortSignal | undefined;
  const backend = new LlamaSwapBackend([runtime], {
    request: async (_url, init) => {
      requestSignal = init?.signal;
      return await new Promise((_resolve, reject) => {
        init?.signal?.addEventListener(
          "abort",
          () => reject(init.signal?.reason ?? new Error("cancelled")),
          { once: true },
        );
      });
    },
  });
  const starting = backend.ensure(runtime, controller.signal);
  const reason = new Error("allocation released");
  controller.abort(reason);
  await expect(starting).rejects.toBe(reason);
  expect(requestSignal).toBe(controller.signal);
});

test("ignores systemd runtimes registered on this backend", async () => {
  const systemd: RuntimeDefinition = {
    id: "qwen-asr",
    capability: ["speech.stt"],
    protocol: "openai.audio-transcriptions.v1",
    backend: "systemd",
    node: "local-node",
    policy: { class: "resident" },
    resources: { estimatedMemoryGB: 5, maxConcurrentRequests: 1, maxQueuedRequests: 0, queueTimeoutMs: 100 },
    deployment: {
      service: "qwen-asr.service",
      healthPort: 8081,
      endpoint: "http://127.0.0.1:8081",
    },
  };
  const backend = new LlamaSwapBackend([systemd]);
  const listed = await backend.list();
  expect(listed).toEqual([]);
});
