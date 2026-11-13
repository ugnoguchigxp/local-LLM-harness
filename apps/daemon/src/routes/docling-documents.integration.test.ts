import { expect, test } from "bun:test";
import { Hono } from "hono";
import { mkdtemp, writeFile, readFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { DoclingFileSocket } from "@larm/backends";
import { registerDoclingDocumentRoutes } from "./docling-documents";

const python = process.env.LARM_DOCLING_TEST_PYTHON, release = process.env.LARM_DOCLING_TEST_RELEASE;
test.skipIf(!python || !release)("real HTTP -> LARM routes -> Unix socket -> deployed WikiFiles roundtrip", async () => {
  const root = await mkdtemp(join(tmpdir(), "larm-docling-http-"));
  const data = join(root, "data"), socket = join(root, "worker.sock");
  const env = { ...process.env, PYTHONPATH: `${release}/site-packages`, DOCLING_ENV_FILE: "/dev/null", PYTHONDONTWRITEBYTECODE: "1", DOCLING_DATA_DIR: data };
  const bootstrap = Bun.spawn([python!, "-c", "from pathlib import Path; import sys; from docling_desk.knowledge.files import WikiFiles; WikiFiles(Path(sys.argv[1])).publish({})", data], { env, stdout: "pipe", stderr: "pipe" });
  expect(await bootstrap.exited).toBe(0);
  await writeFile(join(root, "binding.json"), JSON.stringify({ dataDir: data, namespaces: ["eumenes"], files: {} }));
  const worker = Bun.spawn([python!, resolve("deploy/local-node/docling-files/worker.py"), "--socket", socket, "--binding", join(root, "binding.json")], { env, stdout: "pipe", stderr: "pipe" });
  const app = new Hono();
  const token = "fixture-token-" + "x".repeat(40);
  registerDoclingDocumentRoutes(app, { files: new DoclingFileSocket(socket), apiToken: token });
  const server = Bun.serve({ hostname: "127.0.0.1", port: 0, fetch: app.fetch });
  const base = `http://127.0.0.1:${server.port}/v1/docling/documents`, headers = { authorization: `Bearer ${token}`, "content-type": "application/json" };
  try {
    let ready = false;
    for (let i = 0; i < 100; i++) {
      if (worker.exitCode !== null) throw new Error("file worker exited");
      const result = await fetch(base, { headers });
      if (result.ok) { ready = true; break; }
      await Bun.sleep(20);
    }
    expect(ready).toBe(true);
    const id = "wiki-" + "e".repeat(32);
    const value = { namespace: "eumenes", path: "完全一致.md", title: "日本語", markdown: "# 日本語\r\n\r\n末尾  \r\n", recovery: '{ "plate": [{"bold":true}], "original": "取込原文\\r\\n" }\r\n' };
    const created = await fetch(`${base}/${id}`, { method: "PUT", headers: { ...headers, "if-none-match": "*" }, body: JSON.stringify(value) });
    expect(created.status).toBe(201);
    const etag = created.headers.get("etag")!;
    const saved = await created.json() as typeof value & { id: string; etag: string; contentDigest: string };
    expect(saved).toMatchObject({ ...value, id });
    expect(await (await fetch(`${base}/${id}`, { headers })).json()).toEqual(saved);
    const replacements = await Promise.all(["一\r\n", "二\r\n"].map(markdown => fetch(`${base}/${id}`, {
      method: "PUT", headers: { ...headers, "if-match": etag }, body: JSON.stringify({ markdown, recovery: value.recovery }),
    })));
    expect(replacements.map(r => r.status).sort()).toEqual([200, 412]);
    const updated = await (await fetch(`${base}/${id}`, { headers })).json() as typeof saved;
    expect(updated.id).toBe(id);
    expect(updated.recovery).toBe(value.recovery);
    expect(updated.etag).not.toBe(etag);
    const cryptoDigest = (value: string) => new Bun.CryptoHasher("sha256").update(value).digest("hex");
    expect(updated.contentDigest).toBe(cryptoDigest(cryptoDigest(updated.markdown) + "\n" + cryptoDigest(updated.recovery)));
    const listed = await (await fetch(base, { headers })).json() as { namespaces: string[]; documents: { id: string }[] };
    expect(listed.namespaces).toEqual(["eumenes"]);
    expect(listed.documents.map(d => d.id)).toEqual([id]);
    expect([...new Bun.Glob("**/*.sqlite*").scanSync(data)]).toEqual([]);
    expect((await readFile(`/proc/${worker.pid}/task/${worker.pid}/children`, "utf8")).trim()).toBe("");
  } finally {
    await server.stop(true); worker.kill(); await worker.exited;
    expect(await new Response(worker.stdout).text()).toBe("");
    expect(await new Response(worker.stderr).text()).toBe("");
    await rm(root, { recursive: true, force: true });
  }
}, 15_000);
