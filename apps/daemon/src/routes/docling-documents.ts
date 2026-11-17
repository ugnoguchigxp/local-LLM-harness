import type { Hono, Context } from "hono";
import type { DoclingFiles } from "@larm/backends";
import { secretMatches } from "../app-auth";
import { readBodyLimited, RequestBodyError } from "../http-body";
import type { LocalServicePrincipal } from "./local-services";

export const DOCLING_DOCUMENTS_PATH = "/v1/docling/documents";
export const DOCLING_REQUEST_BYTES = 20 * 1024 * 1024;

export function registerDoclingDocumentRoutes(app: Hono, options: {
  files?: DoclingFiles; apiToken?: string; principals?: LocalServicePrincipal[];
}) {
  const base = DOCLING_DOCUMENTS_PATH;
  app.use("/v1/docling/*", async (c, next) => {
    c.header("cache-control", "no-store");
    const authorization = c.req.header("authorization");
    const shared = options.apiToken && secretMatches(authorization, `Bearer ${options.apiToken}`);
    const scoped = options.principals?.find(p => secretMatches(authorization, `Bearer ${p.token}`));
    if (!shared && !scoped) return c.json({ error: { code: "unauthorized" } }, 401);
    if (!shared && !scoped?.services.includes("docling-desk")) return c.json({ error: { code: "service_not_allowed" } }, 403);
    if (!options.files) return c.json({ error: { code: "docling_files_disabled" } }, 503);
    await next();
  });
  app.get("/v1/docling/capabilities", c => c.json({
    contractVersion: "larm.docling-files.v1", basePath: base,
    requiresDocling: false, methods: ["GET", "PUT", "PATCH", "POST", "DELETE"],
    create: "PUT with If-None-Match: * and a client-generated wiki-<uuid hex> ID",
    update: "PUT with the exact If-Match ETag", recovery: "opaque UTF-8 string",
    maxRequestBytes: DOCLING_REQUEST_BYTES, maxMarkdownBytes: 8 * 1024 * 1024,
    maxRecoveryBytes: 8 * 1024 * 1024, maxPageSize: 100,
    contentDigest: "sha256(ascii(markdownSha256 + LF + recoverySha256))",
    delete: "DELETE with the exact strong If-Match ETag; no body; no automatic retries",
    libraryPath: "/v1/docling/library", foldersPath: "/v1/docling/folders",
    operationsPath: "/v1/docling/operations",
    libraryOperations: ["rename", "move", "copy", "delete", "recursive-delete"],
    maxBatchItems: 100, maxAffectedItems: 500, maxCopyBytes: DOCLING_REQUEST_BYTES,
    folderCopyIds: "Descendant ID prefix + first 32 hex of sha256(ascii(newRootId + LF + sourceId))",
    updatedAt: true, librarySort: ["id-asc", "updated-desc"],
  }));
  const run = async (request: Parameters<DoclingFiles["execute"]>[0]) => {
    try {
      const result = await options.files!.execute(request);
      const value = await result.json() as { etag?: string };
      const headers = new Headers({ "content-type": "application/json", "cache-control": "no-store" });
      if (result.ok && value.etag) headers.set("etag", value.etag);
      return new Response(JSON.stringify(value), { status: result.status, headers });
    } catch {
      const code = request.method === "PUT" ? "save_outcome_unknown" : request.method === "DELETE" ? "delete_outcome_unknown"
        : request.method === "GET" ? "storage_unavailable" : "operation_outcome_unknown";
      return Response.json({ error: { code } },
        { status: 503, headers: { "cache-control": "no-store" } });
    }
  };
  app.get(base, c => {
    const after = c.req.query("cursor"), limit = c.req.query("limit");
    if ((after !== undefined && !/^wiki-[a-f0-9]{32}$/.test(after))
      || (limit !== undefined && (!/^\d{1,3}$/.test(limit) || +limit < 1 || +limit > 100))) {
      return c.json({ error: { code: "invalid_pagination" } }, 400);
    }
    return run({ method: "GET", after, limit: limit === undefined ? 100 : +limit });
  });
  app.get(`${base}/:id`, c => run({ method: "GET", sid: c.req.param("id") }));
  app.put(`${base}/:id`, async c => {
    if (c.req.header("content-encoding") && c.req.header("content-encoding")?.toLowerCase() !== "identity") {
      return c.json({ error: { code: "identity_encoding_required" } }, 415);
    }
    if (!c.req.header("content-type")?.match(/^application\/json(?:\s*;|$)/i)) return c.json({ error: { code: "json_required" } }, 415);
    let value: unknown;
    try {
      const bytes = await readBodyLimited(c.req.raw, DOCLING_REQUEST_BYTES, c.req.raw.signal);
      value = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes));
    } catch (error) {
      if (error instanceof RequestBodyError) return c.json({ error: { code: error.code } }, error.status);
      return c.json({ error: { code: "invalid_input" } }, 400);
    }
    return run({ method: "PUT", sid: c.req.param("id"), value,
      match: c.req.header("if-match"), none_match: c.req.header("if-none-match") });
  });
  const strong = /^"[a-f0-9]{64}"$/;
  const mutation = async (c: Context, resource: "documents" | "folders" | "operations", method: "PUT" | "PATCH" | "COPY" | "DELETE" | "POST") => {
    const sid = c.req.param("id"), match = c.req.header("if-match"), none_match = c.req.header("if-none-match");
    if (resource !== "operations" && !new RegExp(`^${resource === "folders" ? "folder" : "wiki"}-[a-f0-9]{32}$`).test(sid ?? "")) {
      return c.json({ error: { code: "invalid_id" } }, 400);
    }
    if (method === "PUT" ? none_match !== "*" || match !== undefined : !match || !strong.test(match) || none_match !== undefined) {
      return c.json({ error: { code: "precondition_required" } }, 428);
    }
    if (c.req.header("content-encoding") && c.req.header("content-encoding")?.toLowerCase() !== "identity") {
      return c.json({ error: { code: "identity_encoding_required" } }, 415);
    }
    const recursive = c.req.query("recursive");
    if (recursive !== undefined && (resource !== "folders" || method !== "DELETE" || !["true", "false"].includes(recursive))) {
      return c.json({ error: { code: "invalid_input" } }, 400);
    }
    let value: unknown;
    try {
      if (method === "DELETE") {
        try { await readBodyLimited(c.req.raw, 0, c.req.raw.signal); }
        catch { return c.json({ error: { code: "body_not_allowed" } }, 400); }
      } else {
        if (!c.req.header("content-type")?.match(/^application\/json(?:\s*;|$)/i)) return c.json({ error: { code: "json_required" } }, 415);
        const bytes = await readBodyLimited(c.req.raw, DOCLING_REQUEST_BYTES, c.req.raw.signal);
        value = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes));
      }
    } catch (error) {
      if (error instanceof RequestBodyError) return c.json({ error: { code: error.code } }, error.status);
      return c.json({ error: { code: "invalid_input" } }, 400);
    }
    return run({ resource, method, sid, value, match, none_match, recursive: recursive === "true" });
  };
  app.patch(`${base}/:id`, c => mutation(c, "documents", "PATCH"));
  app.post(`${base}/:id/copy`, c => mutation(c, "documents", "COPY"));
  app.delete(`${base}/:id`, c => mutation(c, "documents", "DELETE"));
  app.get("/v1/docling/library", c => {
    const after = c.req.query("cursor"), limit = c.req.query("limit");
    const sort = c.req.query("sort") ?? "id-asc";
    if (sort !== "id-asc" && sort !== "updated-desc") return c.json({ error: { code: "invalid_sort" } }, 400);
    if ((after !== undefined && !/^(?:wiki|folder)-[a-f0-9]{32}$/.test(after))
      || (limit !== undefined && (!/^\d{1,3}$/.test(limit) || +limit < 1 || +limit > 100))) {
      return c.json({ error: { code: "invalid_pagination" } }, 400);
    }
    return run({ method: "GET", resource: "library", namespace: c.req.query("namespace"),
      path: c.req.query("path") ?? "", after, limit: limit === undefined ? 100 : +limit, sort });
  });
  const folders = "/v1/docling/folders/:id";
  app.get(folders, c => run({ method: "GET", resource: "folders", sid: c.req.param("id") }));
  app.put(folders, c => mutation(c, "folders", "PUT"));
  app.patch(folders, c => mutation(c, "folders", "PATCH"));
  app.post(`${folders}/copy`, c => mutation(c, "folders", "COPY"));
  app.delete(folders, c => mutation(c, "folders", "DELETE"));
  app.post("/v1/docling/operations", c => mutation(c, "operations", "POST"));
}
