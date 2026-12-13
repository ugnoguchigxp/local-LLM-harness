import { z } from "zod";
import { imageArtifactIdSchema, imageArtifactFormatSchema } from "./image-artifact";

// Historical records outlive model retirement and must not use the live selection enum.
const recordedRequestSchema = z.object({
  prompt: z.string().min(1).max(8192),
  model: z.string().min(1).max(256).optional(),
  width: z.number().int().positive().max(16_384).optional(),
  height: z.number().int().positive().max(16_384).optional(),
  steps: z.number().int().positive().max(1000).optional(),
  seed: z.number().int().nonnegative().max(Number.MAX_SAFE_INTEGER).optional(),
  format: imageArtifactFormatSchema.optional(),
}).strict();

export const imageGenerationRecordSchema = z.object({
  version: z.literal(1),
  artifactId: imageArtifactIdSchema,
  createdAt: z.string().datetime(),
  artifactSha256: z.string().regex(/^[a-f0-9]{64}$/),
  request: recordedRequestSchema,
  model: z.string().min(1).max(256),
  modelRevision: z.string().min(1).max(256),
  runtime: z.object({
    engine: z.string().min(1).max(256),
    diffusionModelFile: z.string().min(1).max(256).optional(),
    textEncoderFile: z.string().min(1).max(256).optional(),
    vaeFile: z.string().min(1).max(256).optional(),
    promptPreparationModelFile: z.string().min(1).max(256).optional(),
    promptPreparationModelSha256: z.string().regex(/^[a-f0-9]{64}$/).optional(),
    promptPreparationEngineRevision: z.string().regex(/^[a-f0-9]{40}$/).optional(),
  }).strict().optional(),
  inference: z.object({
    prompt: z.string().min(1).max(8192),
    width: z.number().int().positive().max(16_384),
    height: z.number().int().positive().max(16_384),
    seed: z.number().int().nonnegative().max(Number.MAX_SAFE_INTEGER),
    steps: z.number().int().positive(),
    sampler: z.string().min(1).max(128),
    cfgScale: z.number().finite(),
    sigmas: z.array(z.number().finite()).min(2).max(1024).optional(),
  }).strict(),
}).strict();

export const imageArtifactGenerationSchema = z.object({
  artifactId: imageArtifactIdSchema,
  generation: imageGenerationRecordSchema.nullable(),
}).strict();

export type ImageGenerationRecord = z.infer<typeof imageGenerationRecordSchema>;
export type ImageArtifactGeneration = z.infer<typeof imageArtifactGenerationSchema>;
