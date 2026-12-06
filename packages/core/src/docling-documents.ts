import { z } from "zod";

export const doclingDocumentIdSchema = z.string().regex(/^wiki-[a-f0-9]{32}$/);
const digest = z.string().regex(/^[a-f0-9]{64}$/);
const etag = z.string().regex(/^"[a-f0-9]{64}"$/);
const updatedAt = z.iso.datetime({ offset: true })
  .describe("Persisted last modification time with timezone; omitted when unknown. GET never changes it.").optional();
const content = z.string().max(8 * 1024 * 1024).describe("Opaque UTF-8 text, maximum 8 MiB in bytes; preserve all line endings and whitespace");
export const doclingDocumentSummarySchema = z.object({
  id: doclingDocumentIdSchema, namespace: z.string(), path: z.string(), title: z.string(),
  etag, markdownSha256: digest, recoverySha256: digest, contentDigest: digest, updatedAt,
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
export const doclingFolderIdSchema = z.string().regex(/^folder-[a-f0-9]{32}$/);
const logicalPath = z.string().min(1).max(512).describe("Exact logical relative path, <=2048 UTF-8 bytes; no traversal, normalization or OS path");
export const doclingDocumentPatchSchema = z.object({ path: logicalPath.optional(), title: z.string().min(1).max(4096).optional() }).strict();
export const doclingDocumentCopySchema = z.object({ id: doclingDocumentIdSchema, path: logicalPath }).strict();
export const doclingFolderCreateSchema = z.object({ namespace: z.string().min(1).max(256), path: logicalPath }).strict();
export const doclingFolderPatchSchema = z.object({ path: logicalPath }).strict();
export const doclingFolderCopySchema = z.object({ id: doclingFolderIdSchema, path: logicalPath }).strict();
export const doclingFolderSchema = z.object({
  id: doclingFolderIdSchema, namespace: z.string(), path: logicalPath, name: z.string(), etag,
  updatedAt,
  documentCount: z.number().int().nonnegative(), folderCount: z.number().int().nonnegative(), hasUnsupportedEntries: z.boolean(),
}).strict();
export const doclingDeletedSchema = z.object({ id: z.union([doclingDocumentIdSchema, doclingFolderIdSchema]), deleted: z.literal(true) }).strict();
export const doclingLibrarySchema = z.object({
  namespace: z.string(), path: z.string(), etag,
  entries: z.array(z.union([doclingDocumentSummarySchema.extend({ kind: z.literal("document") }),
    doclingFolderSchema.extend({ kind: z.literal("folder") })])).max(100),
  nextCursor: z.union([doclingDocumentIdSchema, doclingFolderIdSchema]).nullable(),
}).strict();
const selection = z.union([
  z.object({ kind: z.literal("document"), id: doclingDocumentIdSchema }).strict(),
  z.object({ kind: z.literal("folder"), id: doclingFolderIdSchema }).strict(),
]);
export const doclingOperationSchema = z.union([
  z.object({ namespace: z.string(), action: z.literal("delete"), items: z.array(selection).min(1).max(100) }).strict(),
  z.object({ namespace: z.string(), action: z.literal("move"), items: z.array(z.union([
    z.object({ kind: z.literal("document"), id: doclingDocumentIdSchema, path: logicalPath }).strict(),
    z.object({ kind: z.literal("folder"), id: doclingFolderIdSchema, path: logicalPath }).strict(),
  ])).min(1).max(100) }).strict(),
  z.object({ namespace: z.string(), action: z.literal("copy"), items: z.array(z.union([
    z.object({ kind: z.literal("document"), id: doclingDocumentIdSchema, newId: doclingDocumentIdSchema, path: logicalPath }).strict(),
    z.object({ kind: z.literal("folder"), id: doclingFolderIdSchema, newId: doclingFolderIdSchema, path: logicalPath }).strict(),
  ])).min(1).max(100) }).strict(),
]);
export const doclingOperationResultSchema = z.object({
  namespace: z.string(), etag, items: z.array(z.union([
    z.object({ kind: z.enum(["document", "folder"]), id: z.string(), deleted: z.literal(true) }).strict(),
    z.object({ kind: z.enum(["document", "folder"]), id: z.string(), sourceId: z.string(), ids: z.record(z.string(), z.string()) }).strict(),
  ])),
}).strict();
export const doclingFileCapabilitySchema = z.object({
  contractVersion: z.literal("larm.docling-files.v1"), basePath: z.literal("/v1/docling/documents"),
  requiresDocling: z.literal(false), methods: z.array(z.enum(["GET", "PUT", "PATCH", "POST", "DELETE"])),
  create: z.string(), update: z.string(), recovery: z.string(), contentDigest: z.string(),
  maxRequestBytes: z.literal(20 * 1024 * 1024), maxMarkdownBytes: z.literal(8 * 1024 * 1024),
  maxRecoveryBytes: z.literal(8 * 1024 * 1024), maxPageSize: z.literal(100),
  delete: z.string(), libraryPath: z.literal("/v1/docling/library"), foldersPath: z.literal("/v1/docling/folders"),
  operationsPath: z.literal("/v1/docling/operations"), libraryOperations: z.array(z.enum(["rename", "move", "copy", "delete", "recursive-delete"])),
  maxBatchItems: z.literal(100), maxAffectedItems: z.literal(500), maxCopyBytes: z.literal(20 * 1024 * 1024), folderCopyIds: z.string(),
  updatedAt: z.literal(true).optional(), librarySort: z.array(z.enum(["id-asc", "updated-desc"])).optional(),
}).strict();
export type DoclingDocument = z.infer<typeof doclingDocumentSchema>;
export type DoclingDocumentSummary = z.infer<typeof doclingDocumentSummarySchema>;
