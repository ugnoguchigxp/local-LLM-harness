import { z } from "zod";

export const imageModelIdSchema = z.enum(["minimax-h3-image", "qwen-image-2.1-turbo"]);
export type ImageModelId = z.infer<typeof imageModelIdSchema>;

const revision = z.string().regex(/^[a-f0-9]{40}$/);
export const imageModelRuntimeSchema = z.object({
  backend: z.enum(["sdcpp-cli", "sdcpp-http"]),
  engine: z.string().min(1).max(1024),
  model: z.string().min(1).max(1024),
  encoder: z.string().min(1).max(1024),
  vae: z.string().min(1).max(1024),
  modelSource: z.string().min(1).max(256),
  modelRevision: revision,
  engineRevision: revision,
  encoderRevision: revision.optional(),
  vaeRevision: revision.optional(),
  steps: z.union([z.literal(6), z.literal(8)]),
  alignment: z.number().int().min(8).max(256),
  minimumAvailableMemoryGiB: z.number().finite().positive(),
  cfgScale: z.number().finite().positive(),
  sigmas: z.array(z.number().finite().nonnegative()).min(2).max(65),
  engineArguments: z.array(z.string().max(1024)).max(32),
  minimumGenerationArea: z.number().int().min(0).max(2048 ** 2).optional(),
  maximumGenerationEdge: z.number().int().min(1280).max(2048).optional(),
  promptPreparation: z.object({
    engine: z.string().startsWith("/").max(1024),
    model: z.string().startsWith("/").max(1024),
    engineRevision: revision,
    modelSha256: z.string().regex(/^[a-f0-9]{64}$/),
    timeoutSeconds: z.number().int().min(1).max(120),
  }).strict().optional(),
}).strict().superRefine((model, ctx) => {
  if (model.sigmas.length !== model.steps + 1) ctx.addIssue({ code: "custom", path: ["sigmas"], message: "sigma count must match steps" });
  if (model.maximumGenerationEdge !== undefined && model.maximumGenerationEdge % model.alignment !== 0) {
    ctx.addIssue({ code: "custom", path: ["maximumGenerationEdge"], message: "generation edge must match alignment" });
  }
});

export const imageModelConfigSchema = z.object({
  version: z.literal(1),
  defaultModel: imageModelIdSchema,
  models: z.partialRecord(imageModelIdSchema, imageModelRuntimeSchema),
}).strict().superRefine((config, ctx) => {
  if (!config.models[config.defaultModel]) ctx.addIssue({ code: "custom", path: ["defaultModel"], message: "primary image model must be configured" });
});

export type ImageModelConfig = z.infer<typeof imageModelConfigSchema>;
