import { z } from "zod";
import { SaxesParser } from "saxes";

export const imageVectorizationRequestSchema = z.object({
  model: z.string().min(1).max(128),
  image: z.string().max(5_600_000).regex(/^data:image\/(?:png|jpeg|webp);base64,[A-Za-z0-9+/]+={0,2}$/),
  maxNewTokens: z.number().int().min(16).max(30_000).default(8192),
  temperature: z.number().finite().min(0).max(1).default(0),
}).strict();

const elements = new Set(["svg", "g", "path", "rect", "circle", "ellipse", "line", "polyline", "polygon", "text", "tspan",
  "defs", "linearGradient", "radialGradient", "stop", "clipPath", "mask", "pattern", "title", "desc", "use"]);
const svgNamespace = "http://www.w3.org/2000/svg";

/** A bounded, static SVG subset: no active content, embedded images, or external resources. */
export function isStaticSvg(svg: string): boolean {
  if (Buffer.byteLength(svg) > 2 * 1024 * 1024) return false;
  let count = 0, depth = 0, valid = true;
  const parser = new SaxesParser({ xmlns: true });
  const reject = () => { throw new Error("invalid_svg"); };
  parser.on("doctype", reject);
  parser.on("processinginstruction", reject);
  parser.on("opentag", tag => {
    if (++count > 10_000 || ++depth > 64 || !elements.has(tag.local) || tag.uri !== svgNamespace
      || (count === 1 && tag.local !== "svg")) reject();
    for (const attr of Object.values(tag.attributes)) {
      if (/^on/i.test(attr.local) || (attr.uri && !["http://www.w3.org/2000/xmlns/", "http://www.w3.org/XML/1998/namespace", "http://www.w3.org/1999/xlink"].includes(attr.uri))) reject();
      if (attr.uri === "http://www.w3.org/2000/xmlns/" && ![svgNamespace, "http://www.w3.org/1999/xlink", "http://www.w3.org/XML/1998/namespace"].includes(attr.value)) reject();
      if (attr.local === "base" || (attr.local === "href" && !/^#[A-Za-z_][\w:.-]*$/.test(attr.value))) reject();
      const css = attr.value.replace(/url\(\s*['"]?#[A-Za-z_][\w:.-]*['"]?\s*\)/gi, "");
      if (/url\s*\(|expression\s*\(|@|\\/i.test(css)) reject();
    }
  });
  parser.on("closetag", () => { depth--; });
  parser.on("error", () => { valid = false; });
  try { parser.write(svg).close(); } catch { return false; }
  return valid && count > 1 && depth === 0;
}

const ms = z.number().finite().nonnegative();
export const imageVectorizationResponseSchema = z.object({
  contractVersion: z.literal("larm.image-vectorization.v1"),
  model: z.string().min(1).max(128),
  modelRevision: z.string().regex(/^[a-f0-9]{40}$/),
  svg: z.string().min(1).max(2 * 1024 * 1024),
  image: z.object({ width: z.number().int().positive().max(8192), height: z.number().int().positive().max(8192),
    orientation: z.literal("exif-normalized") }).strict(),
  truncated: z.literal(false),
  usage: z.object({ inputTokens: z.number().int().positive().max(32768), outputTokens: z.number().int().positive().max(30000) }).strict(),
  timings: z.object({ preprocessMs: ms, inferenceMs: ms, promptMs: ms, generationMs: ms,
    tokensPerSecond: ms, totalMs: ms }).strict(),
  execution: z.object({ backend: z.literal("llama.cpp"), llmDevice: z.literal("ROCm0"), visionDevice: z.literal("ROCm0"),
    quantization: z.literal("Q8_0"), projector: z.literal("BF16"), imageSize: z.literal(2048),
    flashAttention: z.boolean(), visionFlashAttention: z.literal(false) }).strict(),
}).strict();
export type ImageVectorizationRequest = z.infer<typeof imageVectorizationRequestSchema>;
export type ImageVectorizationResponse = z.infer<typeof imageVectorizationResponseSchema>;

export function inspectImageVectorizationResponse(value: unknown, request: ImageVectorizationRequest):
  { ok: true; response: ImageVectorizationResponse } | { ok: false } {
  const parsed = imageVectorizationResponseSchema.safeParse(value);
  if (!parsed.success || parsed.data.model !== request.model || parsed.data.usage.outputTokens > request.maxNewTokens
    || parsed.data.image.width * parsed.data.image.height > 4_194_304 || !isStaticSvg(parsed.data.svg)) return { ok: false };
  return { ok: true, response: parsed.data };
}

export function imageVectorizationProbe(model: string): ImageVectorizationRequest {
  return { model, image: "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAIAAAACACAIAAABMXPacAAACPUlEQVR4nO3dy04jURAE0Tbi/3/ZLEpqIfEwxr4ZeeWINfLU1OmyWQzM5Xq9Hsb1Rg/w6gkAJwCcAHACwAkAJwCcAHACwAkAJwCcAHACwAkAJwCcAHACwAkAJwCcAHACwAkAJwCcAHACwAkAJwCcAHACwAkAJwDcOz3A/V0uN75gq5942ATg5tJ/+uJ6jG6Au/b++yu0SrQCPL76b1+wj6EP4Omr//riTQxl3wUt3X74T/lbNRcQXkrNKXRcAPVIFpxCAQC7BdqABqD//vgMKEDD9iduEg6gZ/sTNA8E0Lb9iZiKAOjc/hSfjf4QfvniAM2P/5SdMAvQv/0pOKdvQXBBgF0e/yk1rRcAlwLY6/GfIjN7AXACwEUAdnz/mdZP7gXACQAnANx6gH0/AKbF83sBcALACQAnAJwAcALACQAnAJwAcALArQco+Df4D7V4fi8ATgA4AeAiAPt+DKyf3AuAEwAuBbDju1BkZi8ALgiw1xGkpvUC4LIAuxxBcM74BfQbZCf0LQiOAGg+gvhs0AV0GhBTcW9BbQbQPOhnQI8BNwn9IdxggM5AAxy0Af0EFAAc3Bbo7R9Fv7RvdhH7YYKC1U8dF3CW2UvN9o+iCzhbegpNq5/6AKanM/StfmoFmM6t/Vuide9n3QBnn/fo/x8At9V+b1b2XdDrJQCcAHACwAkAJwCcAHACwAkAJwCcAHACwAkAJwCcAHACwAkAJwCcAHACwAkAJwCcAHACwAkAJwCcAHACwAkAJwDcB1GDXhPLJFSdAAAAAElFTkSuQmCC", maxNewTokens: 1024, temperature: 0 };
}
