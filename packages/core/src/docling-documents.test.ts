import { expect, test } from "bun:test";
import { createOpenApiDocument } from "./api-contract";
import { doclingOperationSchema } from "./docling-documents";

test("Docling OpenAPI specifies conditional deletes without body or a success ETag", () => {
  const document = createOpenApiDocument("fixture") as any;
  const operation = document.paths["/v1/docling/documents/{id}"].delete;
  expect(operation.operationId).toBe("deleteDoclingDocument");
  expect(operation.requestBody).toBeUndefined();
  expect(operation.parameters.find((p: any) => p.name === "If-Match")).toMatchObject({ required: true, in: "header", schema: { pattern: '^"[a-f0-9]{64}"$' } });
  expect(operation.responses["200"].content["application/json"].schema.$ref).toBe("#/components/schemas/DoclingDeleted");
  expect(operation.responses["200"].headers).toBeUndefined();
  for (const status of ["401", "403", "404", "412", "428", "503"]) expect(operation.responses[status]).toBeDefined();
  expect(operation.security).toEqual([{ bearerAuth: [] }, { localServiceBearer: [] }]);
  expect(document.paths["/v1/docling/folders/{id}"].delete.parameters.some((p: any) => p.name === "recursive")).toBe(true);
  expect(document.paths["/v1/docling/operations"].post.requestBody.content["application/json"].schema.$ref).toBe("#/components/schemas/DoclingOperation");
});

test("bulk operations require explicit scoped selections, destination IDs and no arbitrary commands", () => {
  const id = "wiki-" + "a".repeat(32);
  expect(doclingOperationSchema.safeParse({ namespace: "eumenes", action: "delete", items: [{ kind: "document", id }] }).success).toBe(true);
  expect(doclingOperationSchema.safeParse({ namespace: "eumenes", action: "copy", items: [{ kind: "document", id, path: "copy.md" }] }).success).toBe(false);
  expect(doclingOperationSchema.safeParse({ namespace: "eumenes", action: "delete", items: [{ kind: "document", id, command: "rm" }] }).success).toBe(false);
  expect(doclingOperationSchema.safeParse({ namespace: "eumenes", action: "delete", items: [] }).success).toBe(false);
});
