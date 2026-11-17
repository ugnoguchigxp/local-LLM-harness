import { expect, test } from "bun:test";
import { Hono } from "hono";
import { registerDoclingDocumentRoutes } from "./docling-documents";
import { createAppRequestPolicy } from "../app-request-policy";
import type { AppDeps } from "../app-types";
import type { DoclingFileRequest } from "@larm/backends";
import { doclingFileCapabilitySchema } from "@larm/core";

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
  expect((await app.request(`${base}/${id}`, { method: "DELETE", headers })).status).toBe(428);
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

test("delete requires a strong exact precondition, auth and an empty body before dispatch", async () => {
  const calls: DoclingFileRequest[] = [];
  const app = fixture(async request => { calls.push(request); return Response.json({ id, deleted: true }); });
  const etag = '"' + "a".repeat(64) + '"';
  expect((await app.request(`${base}/${id}`, { method: "DELETE" })).status).toBe(401);
  expect((await app.request(`${base}/${id}`, { method: "DELETE", headers: { authorization: `Bearer ${privateToken}` } })).status).toBe(403);
  for (const match of [undefined, "*", "W/" + etag, etag + ", " + etag]) {
    expect((await app.request(`${base}/${id}`, { method: "DELETE", headers: { ...headers, ...(match ? { "if-match": match } : {}) } })).status).toBe(428);
  }
  expect((await app.request(`${base}/invalid`, { method: "DELETE", headers: { ...headers, "if-match": etag } })).status).toBe(400);
  expect((await app.request(`${base}/${id}`, { method: "DELETE", headers: { ...headers, "if-match": etag }, body: "{}" })).status).toBe(400);
  expect(calls).toEqual([]);
  const response = await app.request(`${base}/${id}`, { method: "DELETE", headers: { authorization: `Bearer ${scoped}`, "if-match": etag } });
  expect(response.status).toBe(200);
  expect(response.headers.get("cache-control")).toBe("no-store");
  expect(await response.json()).toEqual({ id, deleted: true });
  expect(calls).toEqual([{ resource: "documents", method: "DELETE", sid: id, value: undefined, match: etag, none_match: undefined, recursive: false }]);
});

test("capabilities advertise the extended library and unknown outcomes never replay mutations", async () => {
  let calls = 0;
  const app = fixture(async () => { calls++; throw new Error("private detail must not escape"); });
  const capability = doclingFileCapabilitySchema.parse(await (await app.request("/v1/docling/capabilities", { headers })).json());
  expect(capability.methods).toEqual(["GET", "PUT", "PATCH", "POST", "DELETE"]);
  expect(capability.maxBatchItems).toBe(100);
  expect(capability.updatedAt).toBe(true);
  expect(capability.librarySort).toEqual(["id-asc", "updated-desc"]);
  const etag = '"' + "a".repeat(64) + '"';
  for (const [method, path, body, code] of [
    ["DELETE", `${base}/${id}`, undefined, "delete_outcome_unknown"],
    ["PATCH", `${base}/${id}`, JSON.stringify({ path: "new.md" }), "operation_outcome_unknown"],
    ["POST", `${base}/${id}/copy`, JSON.stringify({ id, path: "copy.md" }), "operation_outcome_unknown"],
    ["POST", "/v1/docling/operations", "{}", "operation_outcome_unknown"],
  ] as const) {
    const response = await app.request(path, { method, headers: { ...headers, "if-match": etag }, body });
    expect(response.status).toBe(503);
    expect(await response.json()).toEqual({ error: { code } });
  }
  expect(calls).toBe(4);
});

test("library and folder routes carry logical paths and conditions to the file-only adapter", async () => {
  const calls: DoclingFileRequest[] = [];
  const etag = '"' + "a".repeat(64) + '"', folder = "folder-" + "b".repeat(32);
  const app = fixture(async request => { calls.push(request); return Response.json({ etag }); });
  expect((await app.request("/v1/docling/library?namespace=eumenes&path=notes&limit=2", { headers })).headers.get("etag")).toBe(etag);
  expect(calls.at(-1)).toMatchObject({ resource: "library", namespace: "eumenes", path: "notes", limit: 2 });
  expect(calls.at(-1)?.sort).toBe("id-asc");
  expect((await app.request(`/v1/docling/library?namespace=eumenes&path=notes&sort=updated-desc&cursor=${id}`, { headers })).status).toBe(200);
  expect(calls.at(-1)).toMatchObject({ sort: "updated-desc", after: id, path: "notes" });
  const count = calls.length;
  for (const query of ["sort=updated-asc", "sort=", "sort=updated-desc&limit=101", "sort=updated-desc&cursor=invalid"]) {
    expect((await app.request(`/v1/docling/library?namespace=eumenes&${query}`, { headers })).status).toBe(400);
  }
  expect(calls.length).toBe(count);
  expect((await app.request(`/v1/docling/folders/${folder}`, { method: "PUT", headers: { ...headers, "if-none-match": "*" }, body: JSON.stringify({ namespace: "eumenes", path: "notes" }) })).status).toBe(200);
  expect(calls.at(-1)).toMatchObject({ resource: "folders", method: "PUT", sid: folder, none_match: "*" });
  expect((await app.request(`/v1/docling/folders/${folder}?recursive=true`, { method: "DELETE", headers: { ...headers, "if-match": etag } })).status).toBe(200);
  expect(calls.at(-1)).toMatchObject({ resource: "folders", method: "DELETE", recursive: true });
});
