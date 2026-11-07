import { expect, test } from "bun:test";
import { Hono } from "hono";
import { registerDoclingDocumentRoutes } from "./docling-documents";
import { createAppRequestPolicy } from "../app-request-policy";
import type { AppDeps } from "../app-types";
import type { DoclingFileRequest } from "@larm/backends";

const id = "wiki-" + "a".repeat(32), base = "/v1/docling/documents";
const token = "a".repeat(40), scoped = "b".repeat(40), privateToken = "c".repeat(40);
const headers = { authorization: `Bearer ${token}`, "content-type": "application/json" };
function fixture(execute: (request: DoclingFileRequest) => Promise<Response>) {
  const app = new Hono();
  app.use("*", createAppRequestPolicy({ apiToken: token } as AppDeps,
    { bootEpoch: "fixture", configRevision: "fixture", version: "fixture", releaseCommit: "fixture" }));
  registerDoclingDocumentRoutes(app, { files: { execute }, apiToken: token,
    principals: [{ id: "eumenes", token: scoped, services: ["docling-desk"] }, { id: "other", token: privateToken, services: ["private"] }] });
  return app;
}

test("document routes enforce existing LARM auth, service scope and conditional writes", async () => {
  const calls: DoclingFileRequest[] = [];
  const app = fixture(async request => { calls.push(request); return Response.json({ id, etag: '"' + "a".repeat(64) + '"', ...request.value as object }); });
  expect((await app.request(base)).status).toBe(401);
  expect((await app.request(base, { headers: { authorization: `Bearer ${privateToken}` } })).status).toBe(403);
  expect((await app.request(base, { headers: { authorization: `Bearer ${scoped}` } })).status).toBe(200);
  expect((await app.request("/v1/docling/capabilities", { headers })).status).toBe(200);
  const body = { namespace: "eumenes", path: "日記.md", title: "日記", markdown: "日本語\r\n", recovery: '{ "bold": true }\r\n' };
  const response = await app.request(`${base}/${id}`, { method: "PUT", headers: { ...headers, "if-none-match": "*" }, body: JSON.stringify(body) });
  expect(response.status).toBe(200);
  expect(response.headers.get("etag")).toBe('"' + "a".repeat(64) + '"');
  expect(calls.at(-1)).toMatchObject({ method: "PUT", sid: id, none_match: "*", value: body });
  expect((await response.json() as typeof body).markdown).toBe(body.markdown);
  expect((await app.request(`${base}?limit=0`, { headers })).status).toBe(400);
  expect((await app.request(`${base}/${id}`, { method: "DELETE", headers })).status).toBe(404);
});

test("invalid UTF-8 and excess transport bytes fail before the file adapter", async () => {
  let calls = 0;
  const app = fixture(async () => { calls++; return Response.json({}); });
  expect((await app.request(`${base}/${id}`, { method: "PUT", headers, body: new Uint8Array([0xff, 0xfe]) })).status).toBe(400);
  expect((await app.request(`${base}/${id}`, { method: "PUT", headers: { ...headers, "content-encoding": "gzip" }, body: "{}" })).status).toBe(415);
  expect((await app.request(`${base}/${id}`, { method: "PUT", headers: { ...headers, "content-length": String(21 * 1024 ** 2) }, body: "{}" })).status).toBe(413);
  expect(calls).toBe(0);
});

test("a lost worker response is unknown and is never retried", async () => {
  let calls = 0;
  const app = fixture(async () => { calls++; throw new Error("transport lost after commit"); });
  const response = await app.request(`${base}/${id}`, { method: "PUT", headers, body: "{}" });
  expect(response.status).toBe(503);
  expect(await response.json()).toEqual({ error: { code: "save_outcome_unknown" } });
  expect(calls).toBe(1);
});
