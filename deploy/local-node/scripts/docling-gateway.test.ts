import { expect, test } from "bun:test";
import { startDoclingGateway } from "./docling-gateway";

test("retired Wiki operations return 410 without ensuring, renewing or extending Docling", async () => {
  let calls = 0;
  const noCall = async () => { calls++; throw new Error("must not start"); };
  const gateway = startDoclingGateway({ port: 0, endpoint: "http://127.0.0.1:28766", idleSeconds: 1, renewSeconds: 0.01 },
    { ensure: noCall, renew: noCall, resolve: noCall, release: noCall });
  try {
    const base = `http://127.0.0.1:${gateway.server.port}`;
    for (const path of ["/api/wiki", "/api/wiki/catalog", "/api/wiki/import", "/api/wiki/sources/wiki-123/markdown", "/api/%77iki/catalog"]) {
      for (const method of ["GET", "POST", "PUT", "DELETE"]) {
        const response = await fetch(base + path, { method });
        expect(response.status).toBe(410);
        expect((await response.json() as { documentsPath: string }).documentsPath).toBe("/v1/docling/documents");
      }
    }
    await Bun.sleep(30);
    expect(calls).toBe(0);
  } finally { await gateway.close(); }
});
