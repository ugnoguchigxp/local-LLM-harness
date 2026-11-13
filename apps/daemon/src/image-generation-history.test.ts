import { afterEach, expect, test } from "bun:test";
import { Database } from "bun:sqlite";
import { createHash } from "node:crypto";
import { mkdtemp, mkdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { Hono } from "hono";
import { createOpenApiDocument, imageArtifactGenerationSchema, type ImageGenerationRecord } from "@larm/core";
import { ImageArtifactManager } from "./image-artifact-manager";
import { registerImageArtifactRoutes } from "./routes/image-artifacts";

const roots: string[] = [];
const managers: ImageArtifactManager[] = [];
afterEach(async () => {
  for (const manager of managers.splice(0)) manager.close();
  await Promise.all(roots.splice(0).map(root => rm(root, { recursive: true, force: true })));
});

async function fixture() {
  const root = await mkdtemp(join(tmpdir(), "larm-image-history-")); roots.push(root);
  const id = "image_history";
  const directory = join(root, "2026", "11", id);
  await mkdir(directory, { recursive: true });
  const bytes = new Uint8Array([1, 2, 3, 4]);
  const metadata = { id, createdAt: "2026-11-12T00:00:00.000Z", format: "png", mimeType: "image/png",
    file: "image.png", width: 1201, height: 777, hasAlpha: false, bytes: bytes.length,
    sha256: createHash("sha256").update(bytes).digest("hex"),
    model: "leejet/flux-3-image-klein-GGUF", modelRevision: "a".repeat(40), seed: 42, steps: 16 };
  await writeFile(join(directory, metadata.file), bytes);
  await writeFile(join(directory, "metadata.json"), JSON.stringify(metadata));
  const record: ImageGenerationRecord = { version: 1, artifactId: id, createdAt: metadata.createdAt,
    artifactSha256: metadata.sha256, model: metadata.model, modelRevision: metadata.modelRevision,
    request: { prompt: "  青い猫\n'quoted'; --  ", model: "flux-3-image-klein", width: 1201, height: 777, seed: 42, format: "png" },
    inference: { prompt: "A detailed illustration of a blue cat.", width: 1216, height: 784, seed: 42, steps: 16,
      sampler: "euler", cfgScale: 1 } };
  const manager = new ImageArtifactManager(root); managers.push(manager); await manager.initialize();
  const app = new Hono(); registerImageArtifactRoutes(app, manager);
  const path = `/v1/image-artifacts/${id}/generation`;
  return { root, id, directory, metadata, record, manager, app, path };
}

async function writeFromPython(root: string, record: ImageGenerationRecord) {
  const provider = new URL("../../../deploy/local-node/providers/qwen-image21-turbo-provider.py", import.meta.url).pathname;
  const child = Bun.spawn(["python3", "-B", "-c", `
import importlib.util,json,sys
from pathlib import Path
spec=importlib.util.spec_from_file_location("native",sys.argv[1])
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
record=json.load(sys.stdin)
db=module.open_generation_history(Path(sys.argv[2]))
db.execute("INSERT INTO image_generations VALUES(?,?)",(record["artifactId"],json.dumps(record,ensure_ascii=False)))
db.commit();db.close()
`, provider, root], { stdin: "pipe", stdout: "pipe", stderr: "pipe", env: { ...process.env, PYTHONDONTWRITEBYTECODE: "1" } });
  child.stdin.write(JSON.stringify(record));
  await child.stdin.end();
  const [code, stderr] = await Promise.all([child.exited, new Response(child.stderr).text()]);
  expect({ code, stderr }).toEqual({ code: 0, stderr: "" });
}

function savedRows(root: string): number {
  const db = new Database(join(root, "generation.sqlite3"), { readonly: true });
  try { return db.query<{ n: number }, []>("SELECT count(*) AS n FROM image_generations").get()!.n; }
  finally { db.close(); }
}

test("Python history survives reopening and exposes the original request separately from effective inference", async () => {
  const f = await fixture(); await writeFromPython(f.root, f.record); f.manager.close();
  const manager = new ImageArtifactManager(f.root); managers.push(manager); await manager.initialize();
  const app = new Hono(); registerImageArtifactRoutes(app, manager);
  const response = await app.request(f.path);
  expect(response.status).toBe(200);
  expect(response.headers.get("cache-control")).toBe("private, no-store");
  expect(imageArtifactGenerationSchema.parse(await response.json())).toEqual({ artifactId: f.id, generation: f.record });
  expect(JSON.stringify(await manager.list())).not.toContain("青い猫");
  expect(JSON.stringify(await manager.get(f.id))).not.toContain("青い猫");
});

test("legacy/imported images have null history; a missing image has 404 even if an orphan row exists", async () => {
  const f = await fixture();
  expect(await (await f.app.request(f.path)).json()).toEqual({ artifactId: f.id, generation: null });
  await writeFromPython(f.root, { ...f.record, artifactId: "image_orphan" });
  expect(await (await f.app.request(f.path)).json()).toEqual({ artifactId: f.id, generation: null });
  expect((await f.app.request("/v1/image-artifacts/image_orphan/generation")).status).toBe(404);
});

test("deleted images and pool-evicted images lose their generation rows", async () => {
  const f = await fixture(); await writeFromPython(f.root, f.record);
  expect(await f.manager.delete(f.id)).toBe(true); expect(savedRows(f.root)).toBe(0);
  expect((await f.app.request(f.path)).status).toBe(404);
  const g = await fixture(); await writeFromPython(g.root, g.record); g.manager.close();
  const manager = new ImageArtifactManager(g.root, { maxBytes: 1000, targetBytes: 0 }); managers.push(manager);
  const result = await manager.prune(900);
  expect(result.removedArtifactIds).toEqual([g.id]); expect(savedRows(g.root)).toBe(0);
});

test("corrupt, mismatched and unsupported history is 503 without leaking prompts; saved content remains readable", async () => {
  for (const change of ["bad-json", "wrong-hash", "future-version"]) {
    const f = await fixture(); await writeFromPython(f.root, f.record);
    const db = new Database(join(f.root, "generation.sqlite3"));
    if (change === "future-version") db.exec("PRAGMA user_version=2");
    else db.query("UPDATE image_generations SET record_json=?").run(change === "bad-json" ? "private-prompt-invalid-json"
      : JSON.stringify({ ...f.record, artifactSha256: "0".repeat(64) }));
    db.close();
    const response = await f.app.request(f.path);
    expect(response.status).toBe(503); expect(response.headers.get("cache-control")).toBe("private, no-store");
    const body = await response.text(); expect(body).toContain("image_generation_history_unavailable");
    expect(body).not.toContain("private-prompt"); expect(body).not.toContain(f.root);
    expect(await f.manager.content(f.id)).toBeDefined();
    if (change === "future-version") {
      await expect(f.manager.delete(f.id)).rejects.toThrow("history is unavailable");
      expect(await f.manager.get(f.id)).toBeDefined();
      expect((await f.app.request(`/v1/image-artifacts/${f.id}`, { method: "DELETE" })).status).toBe(503);
      f.manager.close();
      const reopened = new ImageArtifactManager(f.root); managers.push(reopened);
      expect((await reopened.initialize()).remainingArtifacts).toBe(1);
      expect(await reopened.content(f.id)).toBeDefined();
    }
  }
});

test("history lookup is published in OpenAPI as a nullable generation record", () => {
  const document = createOpenApiDocument("test") as any;
  const operation = document.paths["/v1/image-artifacts/{id}/generation"].get;
  expect(operation.operationId).toBe("getImageArtifactGeneration");
  expect(operation.responses["200"].content["application/json"].schema.$ref).toBe("#/components/schemas/ImageArtifactGeneration");
  expect(operation.responses["503"]).toBeDefined();
});
