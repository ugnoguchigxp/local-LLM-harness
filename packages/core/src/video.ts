import { z } from "zod";

export const VIDEO_MODEL = "hyperflow-h3-flash" as const;
export const videoIdSchema = z.string().regex(/^video_[a-f0-9]{32}$/);
/** Only the canvas, duration and schedule accepted on the local node are advertised. */
export const videoGenerationRequestSchema = z.object({
  model: z.literal(VIDEO_MODEL).default(VIDEO_MODEL),
  prompt: z.string().trim().min(1).max(8192),
  title: z.string().trim().min(1).max(256).default("Generated video"),
  width: z.literal(480).default(480), height: z.literal(480).default(480),
  durationSeconds: z.literal(5).default(5), steps: z.literal(4).default(4),
  seed: z.number().int().min(0).max(2147483647).default(42),
}).strict();
export type VideoGenerationRequest = z.infer<typeof videoGenerationRequestSchema>;
export type VideoGenerationRequestInput = z.input<typeof videoGenerationRequestSchema>;
export const videoEncodingSchema = z.object({
  container: z.literal("webm"), videoCodec: z.literal("av1"), audioCodec: z.literal("opus"),
  crf: z.literal(24), preset: z.literal(6), pixelFormat: z.literal("yuv420p10le"),
  audioBitrate: z.literal(96000), audioSampleRate: z.literal(48000),
  conversionSeconds: z.number().finite().nonnegative(),
}).strict();
const videoArtifactBaseSchema = z.object({
  modelRevision: z.string().regex(/^[a-f0-9]{40}$/), engineSha256: z.string().regex(/^[a-f0-9]{64}$/), quantization: z.literal("Q4_K_M"),
  id: videoIdSchema, model: z.literal(VIDEO_MODEL), title: z.string().max(256),
  createdAt: z.string().datetime(), width: z.literal(480), height: z.literal(480),
  durationSeconds: z.literal(5), fps: z.literal(24), frames: z.literal(120),
  seed: z.number().int(), steps: z.literal(4),
  bytes: z.number().int().positive().max(64 * 1024 ** 2), sha256: z.string().regex(/^[a-f0-9]{64}$/),
  contentUrl: z.string(), metadataUrl: z.string(),
}).strict();
/** Existing MP4 records remain valid; new videos use balanced AV1/Opus. */
export const videoArtifactSchema = z.discriminatedUnion("mimeType", [
  videoArtifactBaseSchema.extend({ mimeType: z.literal("video/mp4") }),
  videoArtifactBaseSchema.extend({ mimeType: z.literal("video/webm"), encoding: videoEncodingSchema }),
]);
export type VideoArtifact = z.infer<typeof videoArtifactSchema>;
export const videoJobSchema = z.object({
  jobId: videoIdSchema, status: z.enum(["queued", "running", "completed", "failed", "cancelled"]),
  phase: z.enum(["queued", "starting", "generating", "stopping", "completed", "failed", "cancelled"]),
  createdAt: z.string().datetime(), updatedAt: z.string().datetime(),
  statusUrl: z.string(), eventsUrl: z.string(), result: videoArtifactSchema.optional(),
  error: z.object({ code: z.string(), message: z.string() }).strict().optional(),
}).strict();
export type VideoJob = z.infer<typeof videoJobSchema>;
export const videoListSchema = z.object({ videos: z.array(videoArtifactSchema) }).strict();
