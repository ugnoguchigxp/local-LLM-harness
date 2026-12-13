import busboy from "busboy";
import { IMAGE_IMPORT_MAX_BYTES } from "@larm/core";
import { ImageImportError as MultipartError } from "./image-import-validation";

/** Preserve the declared part MIME; Bun's FormData parser infers it from filenames. */
export function parseImageMultipart(body: Uint8Array, contentType: string): Promise<{ bytes: Buffer; mimeType: string }> {
  return new Promise((resolve, reject) => {
    const invalid = () => new MultipartError("invalid_multipart", "multipart/form-data must contain exactly one file field and no other fields", 400);
    let parser: ReturnType<typeof busboy>;
    try {
      parser = busboy({ headers: { "content-type": contentType },
        limits: { files: 1, fields: 0, parts: 2, fileSize: IMAGE_IMPORT_MAX_BYTES + 1, headerPairs: 16 } });
    } catch { reject(invalid()); return; }
    let failure: MultipartError | undefined;
    let mimeType: string | undefined;
    let total = 0;
    const chunks: Buffer[] = [];
    parser.on("file", (name, file, info) => {
      if (name !== "file") failure = invalid();
      mimeType = info.mimeType;
      file.on("data", (chunk: Buffer) => {
        total += chunk.length;
        if (total > IMAGE_IMPORT_MAX_BYTES) failure = new MultipartError("image_too_large", "image exceeds 16 MiB", 413);
        if (!failure) chunks.push(chunk);
      });
      file.on("limit", () => { failure = new MultipartError("image_too_large", "image exceeds 16 MiB", 413); });
      file.on("error", () => { failure = invalid(); });
    });
    for (const event of ["filesLimit", "fieldsLimit", "partsLimit"] as const) {
      parser.on(event, () => { failure = invalid(); });
    }
    parser.on("error", () => { failure = invalid(); });
    parser.on("close", () => {
      if (failure || !mimeType) reject(failure ?? invalid());
      else resolve({ bytes: Buffer.concat(chunks, total), mimeType });
    });
    parser.end(body);
  });
}

import { ImageImportError } from "@larm/backends";

/** Bun's multipart File.type may be inferred from the filename instead of the
 * part header. Read the declaration from the wire; never use an extension. The
 * caller separately validates that FormData contains exactly one file part. */
export function imagePartMimeType(body: Uint8Array, contentType: string, fileBytes?: Uint8Array): string {
  const boundaries = [...contentType.matchAll(/(?:^|;)\s*boundary=(?:"([^"\r\n]{1,70})"|([^;\s\r\n]{1,70}))(?=\s*(?:;|$))/gi)];
  if (boundaries.length !== 1) throw new ImageImportError("invalid_image_multipart", 400);
  const boundary = boundaries[0]![1] ?? boundaries[0]![2]!;
  if (!/^[0-9A-Za-z'()+_,./:=? -]{1,70}$/.test(boundary) || boundary.endsWith(" ")) throw new ImageImportError("invalid_image_multipart", 400);
  const bytes = Buffer.from(body.buffer, body.byteOffset, body.byteLength);
  const prefix = Buffer.from(`--${boundary}\r\n`);
  if (!bytes.subarray(0, prefix.length).equals(prefix)) throw new ImageImportError("invalid_image_multipart", 400);
  const end = bytes.indexOf("\r\n\r\n", prefix.length);
  if (end < 0 || end - prefix.length > 16 * 1024) throw new ImageImportError("invalid_image_multipart", 400);
  const closing = Buffer.from(`\r\n--${boundary}--`);
  const trailer = bytes.subarray(-2).equals(Buffer.from("\r\n")) ? 2 : 0;
  const contentEnd = bytes.length - closing.length - trailer;
  if (contentEnd < end + 4 || !bytes.subarray(contentEnd, contentEnd + closing.length).equals(closing)) throw new ImageImportError("invalid_image_multipart", 400);
  const payload = bytes.subarray(end + 4, contentEnd);
  if (payload.includes(Buffer.from(`\r\n--${boundary}\r\n`)) || fileBytes && !payload.equals(fileBytes)) throw new ImageImportError("invalid_image_multipart", 400);
  const lines = bytes.subarray(prefix.length, end).toString("latin1").split("\r\n");
  if (lines.some(line => !/^[!#$%&'*+.^_`|~0-9A-Za-z-]+:[^\r\n]*$/.test(line))) throw new ImageImportError("invalid_image_multipart", 400);
  const declarations = lines.filter(line => /^content-type:/i.test(line));
  if (declarations.length !== 1) throw new ImageImportError("unsupported_image_format", 415);
  const mime = declarations[0]!.slice(declarations[0]!.indexOf(":") + 1).trim().toLowerCase();
  if (!["image/jpeg", "image/png", "image/webp"].includes(mime)) throw new ImageImportError("unsupported_image_format", 415);
  return mime;
}
