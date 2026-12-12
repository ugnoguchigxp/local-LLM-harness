import { expect, test } from "bun:test";
import { deriveStatus, compileProviderRevision, type SystemdRuntimeDefinition } from "@larm/core";
import { SystemdBackend, parseSystemctlState, systemdInvocation } from "./systemd";

function definition(
  port: number,
  cls: "resident" | "preferred" = "preferred",
): SystemdRuntimeDefinition {
  return {
    id: cls === "resident" ? "qwen-asr" : "qwen-tts",
    capability: [cls === "resident" ? "speech.stt" : "speech.tts.expressive"],
    protocol: cls === "resident"
      ? "openai.audio-transcriptions.v1"
      : "openai.audio-speech.v1",
    backend: "systemd",
    node: "local-node",
    policy: { class: cls },
    resources: { estimatedMemoryGB: 5, maxConcurrentRequests: 1, maxQueuedRequests: 0, queueTimeoutMs: 100 },
    deployment: {
      service: `${cls === "resident" ? "qwen-asr" : "qwen-tts"}.service`,
      healthPort: port,
      endpoint: `http://127.0.0.1:${port}`,
    },
  };
}

test("systemd user scope selects the daemon account bus without changing system defaults", () => {
  expect(systemdInvocation("start", "worker.service")).toEqual({ args: ["start", "worker.service"], options: {} });
  if (process.getuid?.() === 0) {
    expect(() => systemdInvocation("start", "worker.service", "user")).toThrow();
  } else {
    const invocation = systemdInvocation("start", "worker.service", "user");
    expect(invocation.args).toEqual(["--user", "start", "worker.service"]);
    expect(invocation.options.env?.DBUS_SESSION_BUS_ADDRESS).toBe(`unix:path=/run/user/${process.getuid?.()}/bus`);
  }
});

test("systemd user scope follows the runtime through health, start and instance stop", async () => {
  const server = Bun.serve({ port: 0, fetch: () => Response.json({ status: "ok" }) });
  const runtime = definition(server.port!); runtime.deployment.scope = "user";
  const calls: string[] = [];
  let serviceState: "Running" | "Stopped" = "Running";
  const backend = new SystemdBackend([runtime], {
    queryService: async (_name, scope) => { calls.push(`query:${scope}`); return serviceState; },
    control: { start: async (_name, _signal, scope) => { calls.push(`start:${scope}`); },
      stop: async (_name, scope) => { calls.push(`stop:${scope}`); serviceState = "Stopped"; } },
  });
  try {
    await backend.ensure(runtime);
    const revision = compileProviderRevision({ runtime, runtimeRelease: "vision-v1" });
    const instance = await backend.ensureInstance(revision, runtime);
    await backend.stopInstance(instance.id); await backend.stop(runtime.id);
    expect(calls).toContain("query:user"); expect(calls.filter(c => c === "start:user")).toHaveLength(2);
    expect(calls.filter(c => c === "stop:user")).toHaveLength(2);
  } finally { server.stop(true); }
});

test("parseSystemctlState maps systemd states", () => {
  expect(parseSystemctlState("active\n", "", 0)).toBe("Running");
  expect(parseSystemctlState("activating\n", "", 3)).toBe("Running");
  expect(parseSystemctlState("inactive\n", "", 3)).toBe("Stopped");
  expect(parseSystemctlState("failed\n", "", 3)).toBe("Stopped");
  expect(parseSystemctlState("unknown\n", "Unit x.service could not be found", 4)).toBe(
    "NotFound",
  );
});

test("health accepts healthy status from a running systemd service", async () => {
  const server = Bun.serve({
    port: 0,
    fetch() {
      return Response.json({ status: "healthy" });
    },
  });
  try {
    const backend = new SystemdBackend([definition(server.port!)], {
      queryService: async () => "Running",
    });
    const health = await backend.health("qwen-tts");
    expect(health.service).toBe("Running");
    expect(health.listening).toBe(true);
    expect(health.healthOk).toBe(true);
  } finally {
    server.stop(true);
  }
});

test("health accepts an embedding daemon ready response", async () => {
  const server = Bun.serve({
    port: 0,
    fetch() {
      return Response.json({ ready: true, modelLoaded: true, service: "embeddingd" });
    },
  });
  try {
    const backend = new SystemdBackend([definition(server.port!)], {
      queryService: async () => "Running",
    });
    expect((await backend.health("qwen-tts")).healthOk).toBe(true);
  } finally {
    server.stop(true);
  }
});

test("preferred systemd runtime starts and stops through systemctl control", async () => {
  const actions: string[] = [];
  const server = Bun.serve({
    port: 0,
    fetch() {
      return Response.json({ status: "ok" });
    },
  });
  const runtime = definition(server.port!);
  try {
    const backend = new SystemdBackend([runtime], {
      queryService: async () => "Running",
      control: {
        start: async (service) => {
          actions.push(`start:${service}`);
        },
        stop: async (service) => {
          actions.push(`stop:${service}`);
        },
      },
      sleep: async () => undefined,
    });
    const health = await backend.ensure(runtime);
    expect(health.healthOk).toBe(true);
    await backend.stop(runtime.id);
    expect(actions).toEqual(["start:qwen-tts.service", "stop:qwen-tts.service"]);
  } finally {
    server.stop(true);
  }
});

test("resident systemd runtime is lifecycle protected", async () => {
  const runtime = definition(1, "resident");
  const backend = new SystemdBackend([runtime], {
    queryService: async () => "Running",
    control: {
      start: async () => {
        throw new Error("should not start");
      },
      stop: async () => {
        throw new Error("should not stop");
      },
    },
  });
  await expect(backend.ensure(runtime)).rejects.toMatchObject({ code: "resident_protected" });
  await expect(backend.stop(runtime.id)).rejects.toMatchObject({ code: "resident_protected" });
});

test("instance lifecycle starts and stops a resident revision under warm-policy control", async () => {
  const actions: string[] = [];
  let serviceState: "Running" | "Stopped" = "Stopped";
  const server = Bun.serve({ port: 0, fetch: () => Response.json({ status: "ok" }) });
  try {
    const runtime = definition(server.port!, "resident");
    const backend = new SystemdBackend([runtime], {
      queryService: async () => serviceState,
      control: {
        start: async (service) => { actions.push(`start:${service}`); serviceState = "Running"; },
        stop: async (service) => { actions.push(`stop:${service}`); serviceState = "Stopped"; },
      },
      sleep: async () => undefined,
    });
    const revision = compileProviderRevision({ runtime, runtimeRelease: "asr-r1" });
    const instance = await backend.ensureInstance(revision, runtime);
    const replacement = compileProviderRevision({ runtime, runtimeRelease: "asr-r2" });
    await expect(backend.ensureInstance(replacement, runtime)).rejects.toMatchObject({
      code: "revision_conflict",
    });
    await backend.stopInstance(instance.id);
    expect(actions).toEqual(["start:qwen-asr.service", "stop:qwen-asr.service"]);
  } finally {
    server.stop(true);
  }
});

test("systemd recovers the same revision only after confirming an external stop", async () => {
  const server = Bun.serve({ port: 0, fetch: () => Response.json({ status: "ok" }) });
  const runtime = definition(server.port!);
  let service: "Running" | "Stopped" | "Unknown" = "Stopped";
  let starts = 0, stops = 0;
  const backend = new SystemdBackend([runtime], {
    queryService: async () => service,
    control: {
      start: async () => { starts++; service = "Running"; },
      stop: async () => { stops++; service = "Stopped"; },
    },
  });
  try {
    const revision = compileProviderRevision({ runtime });
    const first = await backend.ensureInstance(revision, runtime);
    service = "Unknown";
    await expect(backend.ensureInstance(revision, runtime)).rejects.toMatchObject({ code: "start_failed" });
    expect(starts).toBe(1);
    service = "Stopped";
    const next = await backend.ensureInstance(revision, runtime);
    expect(next.generation).toBe(first.generation + 1);
    expect(starts).toBe(2);
    await backend.stopInstance(first.id);
    expect(stops).toBe(0);
    await backend.stopInstance(next.id);
    expect(stops).toBe(1);
  } finally { server.stop(true); }
});

test("ensure stops before health polling when caller cancellation follows start", async () => {
  const runtime = definition(1);
  const controller = new AbortController();
  const reason = new Error("allocation expired");
  let starts = 0;
  let receivedSignal: AbortSignal | undefined;
  const backend = new SystemdBackend([runtime], {
    control: {
      start: async (_service, signal) => {
        starts += 1;
        receivedSignal = signal;
        controller.abort(reason);
      },
      stop: async () => undefined,
    },
  });
  await expect(backend.ensure(runtime, controller.signal)).rejects.toBe(reason);
  expect(starts).toBe(1);
  expect(receivedSignal).toBe(controller.signal);
});


test("a stopped systemd runtime cannot borrow a different worker's healthy listener", async () => {
  let requests = 0;
  const server = Bun.serve({ port: 0, fetch: () => { requests++; return Response.json({ ready: true }); } });
  const runtime = definition(server.port!);
  try {
    for (const service of ["Stopped", "Unknown", "NotFound"] as const) {
      const backend = new SystemdBackend([runtime], { queryService: async () => service });
      const health = await backend.health(runtime.id);
      expect(health).toMatchObject({ service, listening: false, healthOk: false, busy: false });
      expect(deriveStatus({ ...health, startingGraceExpired: false })).toBe(service === "Stopped" ? "COLD" : "FAILED");
    }
    expect(requests).toBe(0);
    const backend = new SystemdBackend([runtime], { queryService: async () => "Stopped",
      control: { start: async () => {}, stop: async () => {} }, readyTimeoutMs: 5, sleep: async () => { await Bun.sleep(6); } });
    await expect(backend.ensure(runtime)).rejects.toMatchObject({ code: "start_failed" });
    await expect(backend.ensureInstance(compileProviderRevision({ runtime }), runtime)).rejects.toMatchObject({ code: "start_failed" });
    expect(requests).toBe(0);
  } finally { server.stop(true); }
});
