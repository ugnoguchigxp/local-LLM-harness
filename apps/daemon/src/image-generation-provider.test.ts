import { expect, test } from "bun:test";
import { MediaVariantManager } from "@larm/backends";
import { imageModelConfigSchema } from "@larm/core";
import modelConfig from "../../../config/local-node/image-models.json";
import { ImageGenerationProvider } from "./image-generation-provider";

const models = imageModelConfigSchema.parse(modelConfig);
for (const model of Object.values(models.models)) model.modelRevision = "b".repeat(40);

test("shared worker selection and request-specific stop verification handle later workloads", async () => {
  for (const path of ["providers/image-model-router.test.py", "providers/native-image-cli.test.py", "scripts/verify-image-model-live.test.py"]) {
    const child = Bun.spawn(["python3", "-B",
      new URL(`../../../deploy/local-node/${path}`, import.meta.url).pathname,
    ], { stdout: "pipe", stderr: "pipe" });
    const [stdout, stderr, exitCode] = await Promise.all([
      new Response(child.stdout).text(), new Response(child.stderr).text(), child.exited,
    ]);
    expect({ exitCode, output: exitCode === 0 ? "" : stdout + stderr }).toEqual({ exitCode: 0, output: "" });
  }
});

const imageArtifact = (model: string, steps: number) => ({ id: "image_test", createdAt: new Date().toISOString(),
  format: "webp", mimeType: "image/webp", width: 512, height: 512, hasAlpha: false, bytes: 10,
  sha256: "a".repeat(64), contentUrl: "/v1/image-artifacts/image_test/content", model, modelRevision: "b".repeat(40), seed: 0, steps });

test("explicit model selection routes and stops each worker before returning, with H3 the configured default", async () => {
  const calls: string[] = [];
  const manager = new MediaVariantManager({ script: "unused", idleTtlMs: { image: 0, music: 0 },
    run: async (action, variant) => { calls.push(`${action}:${variant}`); },
  });
  const provider = new ImageGenerationProvider("http://qwen.test", manager, models, async (url, init) => {
    const input = JSON.parse(String(init.body));
    const h3 = input.model !== "qwen-image-2.1-turbo";
    expect(url.origin).toBe("http://qwen.test");
    return Response.json({ object: "image_generation", status: "succeeded", durationMs: 1,
      artifact: imageArtifact(h3 ? "AtomicChat/MiniMax-H3-Image-GGUF" : "AtomicChat/Qwen-Image-2.1-Turbo-GGUF", h3 ? 6 : 8) });
  }, async () => true);
  try {
    for (const input of [{}, { model: "minimax-h3-image" as const, steps: 6 as const },
      { model: "qwen-image-2.1-turbo" as const }]) {
      const result = await provider.generate({ prompt: "A photograph", ...input });
      expect(manager.isOccupied()).toBe(false);
      expect(result.artifact.steps).toBe(input.model !== "qwen-image-2.1-turbo" ? 6 : 8);
    }
    expect(calls).toEqual(["start:image", "stop:image", "start:image", "stop:image", "start:image", "stop:image"]);
  } finally { await manager.close(); }
});

test("unconfigured secondary fails before allocation; retired FLUX is rejected", async () => {
  const { Hono } = await import("hono");
  const { registerImageGenerationRoutes } = await import("./routes/image-generations");
  const calls: string[] = [];
  const manager = new MediaVariantManager({ script: "unused", idleTtlMs: { image: 0, music: 0 },
    run: async (action) => { calls.push(action); } });
  const config = structuredClone(models); delete config.models["qwen-image-2.1-turbo"];
  const provider = new ImageGenerationProvider("http://image.test", manager, config, async () => {
    throw new Error("must not submit");
  }, undefined, () => { calls.push("workload"); return () => {}; });
  const app = new Hono(); registerImageGenerationRoutes(app, provider);
  try {
    for (const [model, status] of [["qwen-image-2.1-turbo", 503], ["flux-3-image-klein", 400]] as const) {
      const response = await app.request("/v1/images/generations", { method: "POST",
        headers: { "content-type": "application/json" }, body: JSON.stringify({ prompt: "A photograph", model }) });
      expect(response.status).toBe(status);
    }
    expect(calls).toEqual([]);
  } finally { await manager.close(); }
});

test("shared worker missing H3 assets return image_model_unavailable after cleanup without fallback", async () => {
  const { Hono } = await import("hono");
  const { registerImageGenerationRoutes } = await import("./routes/image-generations");
  const calls: string[] = [];
  let posts = 0;
  const manager = new MediaVariantManager({ script: "unused", idleTtlMs: { image: 0, music: 0 },
    run: async (action, variant) => { calls.push(`${action}:${variant}`); },
  });
  const provider = new ImageGenerationProvider("http://image.test", manager, models, async () => {
    posts++;
    return Response.json({ error: "image_model_unavailable", message: "private host asset path" }, { status: 503 });
  });
  const app = new Hono(); registerImageGenerationRoutes(app, provider);
  try {
    const response = await app.request("/v1/images/generations", { method: "POST",
      headers: { "content-type": "application/json" }, body: JSON.stringify({ prompt: "A cat", model: "minimax-h3-image" }) });
    expect(response.status).toBe(503);
    const body = await response.json();
    expect(body).toMatchObject({ error: { code: "image_model_unavailable" } });
    expect(JSON.stringify(body)).not.toContain("private host asset path");
    expect(posts).toBe(1);
    expect(calls).toEqual(["start:image", "stop:image"]);
    expect(manager.isOccupied()).toBe(false);
  } finally { await manager.close(); }
});

test("worker metadata must match the selected model and output before success; mismatch stops without resubmission", async () => {
  for (const model of ["qwen-image-2.1-turbo", "minimax-h3-image"] as const) {
    const h3 = model === "minimax-h3-image";
    const good = imageArtifact(h3 ? "AtomicChat/MiniMax-H3-Image-GGUF" : "AtomicChat/Qwen-Image-2.1-Turbo-GGUF", h3 ? 6 : 8);
    for (const bad of [
      { model: h3 ? "AtomicChat/Qwen-Image-2.1-Turbo-GGUF" : "AtomicChat/MiniMax-H3-Image-GGUF" },
      { model: undefined }, { modelRevision: undefined }, { modelRevision: "main" },
      { steps: h3 ? 8 : 6 }, { steps: undefined }, { seed: 42 }, { seed: undefined },
      { width: 768 }, { height: 768 }, { format: "png", mimeType: "image/png" },
      { contentUrl: "/v1/image-artifacts/image_other/content" },
    ]) {
      const calls: string[] = [];
      let posts = 0;
      let verified = false;
      const manager = new MediaVariantManager({ script: "unused", idleTtlMs: { image: 0, music: 0 },
        run: async (action, variant) => { calls.push(`${action}:${variant}`); },
      });
      const provider = new ImageGenerationProvider("http://qwen.test", manager, models, async () => {
        posts++;
        return Response.json({ object: "image_generation", status: "succeeded", artifact: { ...good, ...bad }, durationMs: 1 });
      }, async () => { verified = true; return true; });
      try {
        await expect(provider.generate({ prompt: "A cat", model })).rejects.toThrow("metadata does not match");
        expect(posts).toBe(1);
        expect(verified).toBe(false);
        const variant = "image";
        expect(calls).toEqual([`start:${variant}`, `stop:${variant}`]);
        expect(manager.isOccupied()).toBe(false);
      } finally { await manager.close(); }
    }
  }
});

test("oversized worker metadata is bounded and cancelled before releasing the worker", async () => {
  for (const declared of [false, true]) {
    let cancelled = false;
    let posts = 0;
    const manager = new MediaVariantManager({ script: "unused", idleTtlMs: { image: 0, music: 0 }, run: async () => {} });
    const provider = new ImageGenerationProvider("http://image.test", manager, models, async () => {
      posts++;
      return new Response(new ReadableStream({
        start(controller) { controller.enqueue(new Uint8Array(64 * 1024 + 1)); },
        cancel() { cancelled = true; },
      }), { headers: declared ? { "content-length": String(64 * 1024 + 1) } : {} });
    });
    try {
      await expect(provider.generate({ prompt: "A cat" })).rejects.toThrow("size limit");
      expect(cancelled).toBe(true);
      expect(posts).toBe(1);
      expect(manager.isOccupied()).toBe(false);
    } finally { await manager.close(); }
  }
});

test("matching PNG output, non-default dimensions and seed remain valid for each model", async () => {
  for (const model of ["qwen-image-2.1-turbo", "minimax-h3-image"] as const) {
    const h3 = model === "minimax-h3-image";
    const manager = new MediaVariantManager({ script: "unused", idleTtlMs: { image: 0, music: 0 }, run: async () => {} });
    const provider = new ImageGenerationProvider("http://image.test", manager, models, async () => Response.json({
      object: "image_generation", status: "succeeded", durationMs: 1,
      artifact: { ...imageArtifact(h3 ? "AtomicChat/MiniMax-H3-Image-GGUF" : "AtomicChat/Qwen-Image-2.1-Turbo-GGUF", h3 ? 6 : 8),
        width: 100, height: 777, seed: 42, format: "png", mimeType: "image/png" },
    }));
    try {
      const result = await provider.generate({ model, prompt: "A cat", width: 100, height: 777, seed: 42, format: "png" });
      expect(result.artifact).toMatchObject({ width: 100, height: 777, seed: 42, format: "png" });
      expect(manager.isOccupied()).toBe(false);
    } finally { await manager.close(); }
  }
});

test("a stalled worker metadata stream is cancelled on deadline and releases capacity", async () => {
  const reading = Promise.withResolvers<void>();
  const abort = new AbortController();
  let cancelled = false;
  const manager = new MediaVariantManager({ script: "unused", idleTtlMs: { image: 0, music: 0 }, run: async () => {} });
  const provider = new ImageGenerationProvider("http://image.test", manager, models, async () => new Response(new ReadableStream({
    pull() { reading.resolve(); }, cancel() { cancelled = true; },
  })));
  const generation = provider.generate({ prompt: "A cat" }, abort.signal).catch(error => error);
  try {
    await reading.promise;
    abort.abort(new DOMException("deadline", "TimeoutError"));
    expect((await generation).name).toBe("TimeoutError");
    expect(cancelled).toBe(true);
    expect(manager.isOccupied()).toBe(false);
  } finally { abort.abort(); await manager.close(); }
});

test("a shared image worker receives explicit H3 intent on the existing endpoint", async () => {
  const calls: string[] = [];
  const manager = new MediaVariantManager({ script: "unused", idleTtlMs: { image: 0, music: 0 },
    run: async (action, variant) => { calls.push(`${action}:${variant}`); },
  });
  const provider = new ImageGenerationProvider("http://image.test", manager, models, async (url, init) => {
    expect(url.origin).toBe("http://image.test");
    expect(JSON.parse(String(init.body))).toMatchObject({ model: "minimax-h3-image" });
    return Response.json({ object: "image_generation", status: "succeeded", durationMs: 1,
      artifact: imageArtifact("AtomicChat/MiniMax-H3-Image-GGUF", 6) });
  });
  try {
    const result = await provider.generate({ prompt: "A cat", model: "minimax-h3-image" });
    expect(result.artifact.steps).toBe(6);
    expect(calls).toEqual(["start:image", "stop:image"]);
  } finally { await manager.close(); }
});

test("Qwen and H3 cannot overlap and a failed H3 request releases only its own worker", async () => {
  const submitted = Promise.withResolvers<void>();
  const finish = Promise.withResolvers<void>();
  const calls: string[] = [];
  const manager = new MediaVariantManager({ script: "unused", idleTtlMs: { image: 0, music: 0 },
    run: async (action, variant) => { calls.push(`${action}:${variant}`); },
  });
  const provider = new ImageGenerationProvider("http://qwen.test", manager, models, async () => {
    submitted.resolve(); await finish.promise; throw new Error("failed image job");
  }, undefined);
  try {
    const generation = provider.generate({ prompt: "A photograph", model: "minimax-h3-image" }).catch(error => error);
    await submitted.promise;
    const { MediaVariantBusyError } = await import("@larm/backends");
    for (const variant of ["image", "music", "mesh", "stable-audio"] as const) {
      await expect(manager.acquire(variant)).rejects.toBeInstanceOf(MediaVariantBusyError);
    }
    finish.resolve();
    expect((await generation).message).toBe("failed image job");
    expect(calls).toEqual(["start:image", "stop:image"]);
    await (await manager.acquire("image"))();
    expect(manager.isOccupied()).toBe(false);
  } finally { finish.resolve(); await manager.close(); }
});

test("native image startup handles process exits, live listeners and media TIME_WAIT without inference", async () => {
  const child = Bun.spawn(["python3", "-B",
    new URL("../../../deploy/local-node/providers/qwen-image21-turbo-provider.test.py", import.meta.url).pathname,
    "TurboProviderTest.test_occupied_engine_port_is_not_taken_over",
    "TurboProviderTest.test_restart_accepts_closed_engine_connections_in_time_wait",
    "TurboProviderTest.test_audio_time_wait_cannot_break_the_native_reuseport_listener",
    "TurboProviderTest.test_native_exit_including_zero_fails_startup_with_exit_status",
  ], { stdout: "pipe", stderr: "pipe" });
  const [stdout, stderr, exitCode] = await Promise.all([
    new Response(child.stdout).text(), new Response(child.stderr).text(), child.exited,
  ]);
  expect({ exitCode, output: exitCode === 0 ? "" : stdout + stderr }).toEqual({ exitCode: 0, output: "" });
});

test("cancellation during cold startup does not submit an image and releases the media reservation", async () => {
  const started = Promise.withResolvers<void>();
  const finish = Promise.withResolvers<void>();
  const abort = new AbortController();
  let submitted = false;
  const manager = new MediaVariantManager({
    script: "unused", idleTtlMs: { image: 60_000, music: 60_000 },
    run: async () => { started.resolve(); await finish.promise; },
  });
  const provider = new ImageGenerationProvider("http://image.test", manager, models, (async () => {
    submitted = true;
    return new Response();
  }));
  try {
    const generation = provider.generate({ prompt: "test" }, abort.signal);
    await started.promise;
    abort.abort(new Error("cancelled"));
    finish.resolve();
    await expect(generation).rejects.toThrow("cancelled");
    expect(submitted).toBe(false);
    (await manager.acquire("music"))();
  } finally {
    manager.close();
  }
});

test("upstream errors cancel the response body and release the media reservation", async () => {
  let cancelled = false;
  const manager = new MediaVariantManager({
    script: "unused", idleTtlMs: { image: 60_000, music: 60_000 }, run: async () => {},
  });
  const provider = new ImageGenerationProvider("http://image.test", manager, models, (async () => new Response(
    new ReadableStream({ cancel() { cancelled = true; } }), { status: 503 },
  )));
  try {
    await expect(provider.generate({ prompt: "test" })).rejects.toThrow("HTTP 503");
    expect(cancelled).toBe(true);
    (await manager.acquire("music"))();
  } finally {
    manager.close();
  }
});

test("arbitrary requested dimensions pass through and return only after worker shutdown", async () => {
  const stopping = Promise.withResolvers<void>();
  const stopped = Promise.withResolvers<void>();
  let posts = 0;
  const manager = new MediaVariantManager({ script: "unused", idleTtlMs: { image: 0, music: 0 },
    run: async (action) => { if (action === "stop") { stopping.resolve(); await stopped.promise; } },
  });
  const artifact = { ...imageArtifact("AtomicChat/Qwen-Image-2.1-Turbo-GGUF", 8), width: 1200, height: 777 };
  const provider = new ImageGenerationProvider("http://image.test", manager, models, async (_input, init) => {
    posts++;
    expect(JSON.parse(init.body as string)).toMatchObject({ width: 1200, height: 777 });
    return Response.json({ object: "image_generation", status: "succeeded", artifact, durationMs: 1 });
  }, async () => true);
  let completed = false;
  const generation = provider.generate({ prompt: "test", model: "qwen-image-2.1-turbo", width: 1200, height: 777 })
    .then((result) => { completed = true; return result; });
  await stopping.promise;
  expect(completed).toBe(false);
  expect(posts).toBe(1);
  stopped.resolve();
  const result = await generation;
  expect(result.artifacts).toEqual([result.artifact]);
  await manager.close();
});

test("invalid Turbo requests including dimension bounds are rejected before starting a worker", async () => {
  const { Hono } = await import("hono");
  const { registerImageGenerationRoutes } = await import("./routes/image-generations");
  const calls: string[] = [];
  const manager = new MediaVariantManager({ script: "unused", idleTtlMs: { image: 0, music: 0 },
    run: async (action, variant) => { calls.push(`${action}:${variant}`); },
  });
  const provider = new ImageGenerationProvider("http://image.test", manager, models, async () => {
    throw new Error("invalid input must not reach inference");
  });
  const app = new Hono(); registerImageGenerationRoutes(app, provider);
  try {
    for (const invalid of [{ model: "qwen-image-2.1" }, { model: "flux-3-image-klein" }, { steps: 8 }, { model: "qwen-image-2.1-turbo", steps: 6 }, { steps: 40 }, { width: 99 }, { width: 1281 },
      { height: 99 }, { height: 1281 }, { width: 100.5 }, { height: true }]) {
      const result = await app.request("/v1/images/generations", { method: "POST",
        headers: { "content-type": "application/json" }, body: JSON.stringify({ prompt: "A portrait", ...invalid }) });
      expect(result.status).toBe(400);
    }
    expect(calls).toEqual([]);
  } finally { await manager.close(); }
});

test("a worker exit returns 503, logs a terminal event without input, and allows a later request", async () => {
  const { Hono } = await import("hono");
  const { registerImageGenerationRoutes } = await import("./routes/image-generations");
  const calls: string[] = [];
  const events: unknown[] = [];
  let fail = true;
  let submitted = 0;
  const manager = new MediaVariantManager({ script: "unused", idleTtlMs: { image: 0, music: 0 },
    run: async (action, variant) => {
      calls.push(`${action}:${variant}`);
      if (action === "start" && fail) throw new Error("image worker exited before becoming healthy (state=failed)");
    },
  });
  const provider = new ImageGenerationProvider("http://image.test", manager, models, async () => {
    submitted++;
    throw new Error("upstream failed");
  });
  const app = new Hono(); registerImageGenerationRoutes(app, provider, event => events.push(event));
  const request = () => app.request("/v1/images/generations", { method: "POST",
    headers: { "content-type": "application/json" }, body: JSON.stringify({ prompt: "private-input-marker" }) });
  try {
    const response = await request();
    expect(response.status).toBe(503);
    expect(await response.json()).toMatchObject({ error: { code: "image_generation_failed" } });
    expect(submitted).toBe(0);
    expect(calls).toEqual(["start:image", "stop:image"]);
    expect(manager.isOccupied()).toBe(false);
    expect(events).toMatchObject([
      { name: "image_generation_started" },
      { name: "image_generation_completed", labels: { status: "503", outcome: "image_generation_failed" } },
    ]);
    expect(JSON.stringify(events)).not.toContain("private-input-marker");
    fail = false;
    expect((await request()).status).toBe(503);
    expect(submitted).toBe(1);
    expect(manager.isOccupied()).toBe(false);
  } finally { await manager.close(); }
});

test("image deadline errors return structured 504 after cleanup", async () => {
  const { Hono } = await import("hono");
  const { registerImageGenerationRoutes } = await import("./routes/image-generations");
  const manager = new MediaVariantManager({ script: "unused", idleTtlMs: { image: 0, music: 0 }, run: async () => {} });
  const provider = new ImageGenerationProvider("http://image.test", manager, models, async () => {
    throw new DOMException("deadline", "TimeoutError");
  });
  const app = new Hono(); registerImageGenerationRoutes(app, provider);
  try {
    const response = await app.request("/v1/images/generations", { method: "POST",
      headers: { "content-type": "application/json" }, body: JSON.stringify({ prompt: "test" }) });
    expect(response.status).toBe(504);
    expect(await response.json()).toMatchObject({ error: { code: "image_generation_timeout" } });
    expect(manager.isOccupied()).toBe(false);
  } finally { await manager.close(); }
});

test("image memory admission returns the common contract without starting or forwarding", async () => {
  const { Hono } = await import("hono");
  const { MediaVariantResourceError } = await import("@larm/backends");
  const { errorResponseSchema } = await import("@larm/core");
  const { registerImageGenerationRoutes } = await import("./routes/image-generations");
  let starts = 0, submissions = 0;
  const variants = new MediaVariantManager({ script: "unused", idleTtlMs: { image: 0, music: 0 }, beforeStart: () => {
    throw new MediaVariantResourceError("memory_exhausted", "needs 32 GiB", [{ node: "n",
      usableMemoryGB: 112, committedMemoryGB: 102, incrementalMemoryGB: 32, availableMemoryGB: 10 }]);
  }, run: async () => { starts++; } });
  const provider = new ImageGenerationProvider("http://image.test", variants, models, async () => { submissions++; throw new Error("must not submit"); });
  const app = new Hono(); registerImageGenerationRoutes(app, provider);
  try {
    const response = await app.request("/v1/images/generations", { method: "POST",
      headers: { "content-type": "application/json" }, body: JSON.stringify({ prompt: "test" }) });
    expect(response.status).toBe(503);
    expect(response.headers.get("retry-after")).toBeNull();
    expect(errorResponseSchema.parse(await response.json()).error).toMatchObject({
      code: "resource_exhausted", reason: "memory_exhausted", resource: "memory", retry: "after_capacity_change",
      admission: [{ incrementalMemoryGB: 32, availableMemoryGB: 10 }],
    });
    expect(starts).toBe(0); expect(submissions).toBe(0);
    expect(variants.isOccupied()).toBe(false);
  } finally { await variants.close(); }
});

test("an omitted model uses configuration even when Qwen is selected as primary", async () => {
  const config = structuredClone(models); config.defaultModel = "qwen-image-2.1-turbo";
  const manager = new MediaVariantManager({ script: "unused", idleTtlMs: { image: 0, music: 0 }, run: async () => {} });
  const provider = new ImageGenerationProvider("http://image.test", manager, config, async () => Response.json({
    object: "image_generation", status: "succeeded", durationMs: 1,
    artifact: imageArtifact("AtomicChat/Qwen-Image-2.1-Turbo-GGUF", 8),
  }));
  try {
    expect((await provider.generate({ prompt: "A cat", steps: 8 })).artifact.steps).toBe(8);
  } finally { await manager.close(); }
});

test("worker memory refusal maps to the common resource contract after cleanup", async () => {
  const { Hono } = await import("hono");
  const { registerImageGenerationRoutes } = await import("./routes/image-generations");
  const manager = new MediaVariantManager({ script: "unused", idleTtlMs: { image: 0, music: 0 }, run: async () => {} });
  const provider = new ImageGenerationProvider("http://image.test", manager, models, async () => Response.json({
    error: "image_resource_exhausted", message: "private native detail",
  }, { status: 503 }));
  const app = new Hono(); registerImageGenerationRoutes(app, provider);
  try {
    const response = await app.request("/v1/images/generations", { method: "POST",
      headers: { "content-type": "application/json" }, body: JSON.stringify({ prompt: "A cat" }) });
    expect(response.status).toBe(503);
    expect(await response.json()).toMatchObject({ error: { code: "resource_exhausted", reason: "live_memory_exhausted" } });
    expect(manager.isOccupied()).toBe(false);
  } finally { await manager.close(); }
});

test("3D prompt images follow the primary or explicit secondary without fixing their steps", async () => {
  const { OnDemandMeshProvider } = await import("./mesh-provider");
  const { meshGenerationRequestSchema } = await import("@larm/core");
  const manager = new MediaVariantManager({ script: "unused", idleTtlMs: { image: 0, music: 0 }, run: async () => {} });
  const submitted: Record<string, unknown>[] = [];
  const image = new ImageGenerationProvider("http://image.test", manager, models, async (_url, init) => {
    const input = JSON.parse(String(init.body)); submitted.push(input);
    const model = models.models[input.model === "qwen-image-2.1-turbo" ? "qwen-image-2.1-turbo" : models.defaultModel]!;
    return Response.json({ object: "image_generation", status: "succeeded", durationMs: 1,
      artifact: { ...imageArtifact(model.modelSource, model.steps), width: 768, height: 768, seed: 42,
        format: "png", mimeType: "image/png" } });
  });
  const mesh = new OnDemandMeshProvider(manager, "http://mesh.test", image);
  try {
    for (const imageModel of [undefined, "qwen-image-2.1-turbo"]) {
      const request = meshGenerationRequestSchema.parse({ source: { type: "prompt", prompt: "A robot", imageModel } });
      expect(await mesh.image(request, new AbortController().signal)).toBe("image_test");
      expect(submitted.at(-1)?.model).toBe(imageModel);
      expect(submitted.at(-1)?.steps).toBeUndefined();
    }
  } finally { await manager.close(); }
});
