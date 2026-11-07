import { z } from "zod";

export const doclingDocumentIdSchema = z.string().regex(/^wiki-[a-f0-9]{32}$/);
const digest = z.string().regex(/^[a-f0-9]{64}$/);
const etag = z.string().regex(/^"[a-f0-9]{64}"$/);
const content = z.string().max(8 * 1024 * 1024).describe("Opaque UTF-8 text, maximum 8 MiB in bytes; preserve all line endings and whitespace");
export const doclingDocumentSummarySchema = z.object({
  id: doclingDocumentIdSchema, namespace: z.string(), path: z.string(), title: z.string(),
  etag, markdownSha256: digest, recoverySha256: digest, contentDigest: digest,
}).strict();
export const doclingDocumentSchema = doclingDocumentSummarySchema.extend({ markdown: z.string(), recovery: z.string() });
export const doclingDocumentListSchema = z.object({
  documents: z.array(doclingDocumentSummarySchema).max(100), namespaces: z.array(z.string()),
  nextCursor: doclingDocumentIdSchema.nullable(),
}).strict();
export const doclingDocumentWriteSchema = z.union([
  z.object({ namespace: z.string().min(1).max(256), path: z.string().min(1).max(512),
    title: z.string().min(1).max(4096), markdown: content, recovery: content }).strict(),
  z.object({ title: z.string().min(1).max(4096).optional(), markdown: content, recovery: content }).strict(),
]);
export const doclingFileCapabilitySchema = z.object({
  contractVersion: z.literal("larm.docling-files.v1"), basePath: z.literal("/v1/docling/documents"),
  requiresDocling: z.literal(false), methods: z.array(z.enum(["GET", "PUT"])),
  create: z.string(), update: z.string(), recovery: z.string(), contentDigest: z.string(),
  maxRequestBytes: z.literal(20 * 1024 * 1024), maxMarkdownBytes: z.literal(8 * 1024 * 1024),
  maxRecoveryBytes: z.literal(8 * 1024 * 1024), maxPageSize: z.literal(100),
}).strict();
export type DoclingDocument = z.infer<typeof doclingDocumentSchema>;
export type DoclingDocumentSummary = z.infer<typeof doclingDocumentSummarySchema>;
