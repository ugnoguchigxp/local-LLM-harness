import type { Hono } from "hono";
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
    requiresDocling: false, methods: ["GET", "PUT"],
    create: "PUT with If-None-Match: * and a client-generated wiki-<uuid hex> ID",
    update: "PUT with the exact If-Match ETag", recovery: "opaque UTF-8 string",
    maxRequestBytes: DOCLING_REQUEST_BYTES, maxMarkdownBytes: 8 * 1024 * 1024,
    maxRecoveryBytes: 8 * 1024 * 1024, maxPageSize: 100,
    contentDigest: "sha256(ascii(markdownSha256 + LF + recoverySha256))",
  }));
  const run = async (request: Parameters<DoclingFiles["execute"]>[0]) => {
    try {
      const result = await options.files!.execute(request);
      const value = await result.json() as { etag?: string };
      const headers = new Headers({ "content-type": "application/json", "cache-control": "no-store" });
      if (result.ok && value.etag) headers.set("etag", value.etag);
      return new Response(JSON.stringify(value), { status: result.status, headers });
    } catch {
      return Response.json({ error: { code: request.method === "PUT" ? "save_outcome_unknown" : "storage_unavailable" } },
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
}
