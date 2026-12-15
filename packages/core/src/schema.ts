import { speechControlsSchema } from "./speech-controls";
import { z } from "zod";
import { reasoningPolicySchema } from "./reasoning";
import { chatInputPolicySchema, textChatInputPolicySchema } from "./chat-input";
import { promptRetentionPolicySchema } from "./prompt-retention";
import { embeddingSpaceSchema } from "./embedding";
import { runtimeContextPolicySchema } from "./context";

const identifierSchema = z.string().min(1).max(128).regex(/^[a-zA-Z0-9][a-zA-Z0-9._-]*$/);
const httpUrlSchema = z.string().url().refine((value) => {
  try {
    const url = new URL(value);
    return (url.protocol === "http:" || url.protocol === "https:")
      && url.username === ""
      && url.password === ""
      && url.search === ""
      && url.hash === "";
  } catch {
    return false;
  }
}, "must use http or https without credentials, query, or fragment");

export const runtimeClassSchema = z.enum(["resident", "preferred", "elastic"]);
export const backendKindSchema = z.enum(["llama-swap", "systemd"]);
export const routeCandidatePurposeSchema = z.enum(["primary", "fallback"]);
export const runtimeProtocolSchema = z.enum([
  "openai.chat-completions.v1",
  "openai.audio-transcriptions.v1",
  "openai.audio-speech.v1",
  "larm.embedding.v1",
  "larm.system-one.v1",
  "larm.visual-perception.v1",
  "larm.image-vectorization.v1",
  "larm.image-vectorization.v2",
]);

export const runtimeStatusSchema = z.enum([
  "COLD",
  "STARTING",
  "HOT",
  "BUSY",
  "STOPPING",
  "FAILED",
]);

export const serviceStateSchema = z.enum([
  "Running",
  "Stopped",
  "NotFound",
  "Unknown",
]);

const uniqueStringList = z
  .array(identifierSchema)
  .min(1)
  .max(64)
  .refine((items) => new Set(items).size === items.length, "items must be unique");

export const nodeResourcesSchema = z.object({
  memoryTotalGB: z.number().positive(),
  reservedMemoryGB: z.number().nonnegative(),
}).strict().refine(
  (resources) => resources.reservedMemoryGB <= resources.memoryTotalGB,
  { message: "reservedMemoryGB must not exceed memoryTotalGB", path: ["reservedMemoryGB"] },
);

export const nodeDefinitionSchema = z.object({
  id: identifierSchema,
  displayName: z.string().max(256).optional(),
  endpoint: httpUrlSchema,
  resources: nodeResourcesSchema,
}).strict();

export const contextPoolsSchema = z.object({
  defaultTokens: z.number().int().min(1).max(1_000_000),
  pools: z.array(z.object({ maxTokens: z.number().int().min(1).max(1_000_000), slots: z.number().int().min(1).max(256) }).strict()).min(1).max(16),
}).strict().superRefine((value, context) => {
  if (!value.pools.some(pool => pool.maxTokens === value.defaultTokens)
    || new Set(value.pools.map(pool => pool.maxTokens)).size !== value.pools.length) {
    context.addIssue({ code: "custom", message: "context pools need unique capacities and an explicit default pool" });
  }
});

const runtimeShared = {
  speech: speechControlsSchema.optional(),
  transcriptionStream: z.literal(true).optional(),
  capability: uniqueStringList,
  protocol: runtimeProtocolSchema,
  context: runtimeContextPolicySchema.optional(),
  embedding: embeddingSpaceSchema.optional(),
  chatInput: chatInputPolicySchema.optional(),
  chatCompatibility: z.literal("qwen38-tool-choice-v1").optional(),
  textInput: textChatInputPolicySchema.optional(),
  reasoning: reasoningPolicySchema.optional(),
  promptRetention: promptRetentionPolicySchema.optional(),
  contextPools: contextPoolsSchema.optional(),
  artifacts: uniqueStringList.optional(),
  node: identifierSchema,
  policy: z.object({
    class: runtimeClassSchema,
    lifecycle: z.literal("managed").optional(),
    warm: z.object({
      minInstances: z.number().int().min(0).max(1),
      idleTtlSeconds: z.number().int().min(0).max(86_400),
    }).strict().optional(),
    swapGroup: identifierSchema.optional(),
  }).strict(),
  resources: z.object({
    estimatedMemoryGB: z.number().positive(),
    startupMemory: z.enum(["cpu", "accelerator"]).optional(),
    maxConcurrentAllocations: z.number().int().positive().optional(),
    maxConcurrentRequests: z.number().int().min(1).max(256),
    maxQueuedRequests: z.number().int().min(0).max(10_000),
    queueTimeoutMs: z.number().int().min(1).max(3_600_000),
  }).strict(),
};

export const llamaSwapDeploymentSchema = z.object({
  chatAdapter: z.literal("llama-reasoning-budget-v1").optional(),
  modelId: identifierSchema,
  listen: httpUrlSchema,
  endpoint: httpUrlSchema,
  backendEndpoint: httpUrlSchema.optional(),
}).strict();

export const systemdDeploymentSchema = z.object({
  scope: z.enum(["system", "user"]).optional(),
  service: z.string().max(256).regex(/^[a-zA-Z0-9][a-zA-Z0-9_.@:-]*\.service$/),
  healthPort: z.number().int().min(1).max(65535),
  healthPath: z.string().min(1).max(256).startsWith("/").optional(),
  endpoint: httpUrlSchema,
  backendEndpoint: httpUrlSchema.optional(),
}).strict();

export const llamaSwapRuntimeYamlSchema = z.object({
  backend: z.literal("llama-swap"),
  ...runtimeShared,
  deployment: llamaSwapDeploymentSchema,
}).strict();

export const systemdRuntimeYamlSchema = z.object({
  backend: z.literal("systemd"),
  ...runtimeShared,
  deployment: systemdDeploymentSchema,
}).strict();

export const runtimeYamlSchema = z.discriminatedUnion("backend", [
  llamaSwapRuntimeYamlSchema,
  systemdRuntimeYamlSchema,
]);

export const llamaSwapRuntimeDefinitionSchema = llamaSwapRuntimeYamlSchema.extend({
  id: identifierSchema,
});

export const systemdRuntimeDefinitionSchema = systemdRuntimeYamlSchema.extend({
  id: identifierSchema,
});

export const runtimeDefinitionSchema = z.discriminatedUnion("backend", [
  llamaSwapRuntimeDefinitionSchema,
  systemdRuntimeDefinitionSchema,
]);

export const workloadProfileSchema = z.object({
  id: identifierSchema,
  require: uniqueStringList,
}).strict();

export const runtimeSnapshotHealthSchema = z.object({
  httpStatus: z.number().optional(),
  ok: z.boolean(),
  detail: z.string().optional(),
}).strict();

export const runtimeSnapshotSchema = z.object({
  id: identifierSchema,
  status: runtimeStatusSchema,
  class: runtimeClassSchema,
  capability: uniqueStringList,
  node: identifierSchema,
  backend: backendKindSchema,
  endpoint: httpUrlSchema,
  backendEndpoint: httpUrlSchema.optional(),
  service: z.string().min(1).max(256).optional(),
  observedAt: z.string().datetime(),
  health: runtimeSnapshotHealthSchema.optional(),
}).strict();

export const nodeTelemetrySchema = z.object({
  status: z.enum(["available", "unavailable"]),
  observedAt: z.string().datetime(),
  systemMemoryTotalBytes: z.number().int().nonnegative().optional(),
  systemMemoryAvailableBytes: z.number().int().nonnegative().optional(),
  acceleratorMemoryTotalBytes: z.number().int().nonnegative().optional(),
  acceleratorMemoryAvailableBytes: z.number().int().nonnegative().optional(),
  systemCpuUtilization: z.number().min(0).max(1).optional(),
  acceleratorBusyMaxPercent: z.number().min(0).max(100).optional(),
  source: z.string().min(1).max(64),
  detail: z.string().min(1).max(512).optional(),
}).strict().superRefine((value, context) => {
  if (
    value.status === "available"
    && (value.systemMemoryTotalBytes === undefined || value.systemMemoryAvailableBytes === undefined)
  ) {
    context.addIssue({
      code: "custom",
      message: "available telemetry requires system memory totals",
    });
  }
});

export const clusterStateSchema = z.object({
  generatedAt: z.string().datetime(),
  node: z.object({
    id: identifierSchema,
    displayName: z.string().optional(),
    online: z.boolean(),
    endpoint: httpUrlSchema,
    resources: nodeResourcesSchema,
    telemetry: nodeTelemetrySchema.optional(),
  }).strict(),
  runtimes: z.array(runtimeSnapshotSchema),
}).strict();

export const nodeYamlSchema = nodeDefinitionSchema.omit({ id: true });
export const profileYamlSchema = workloadProfileSchema.omit({ id: true });

export const routeCandidateSchema = z.object({
  runtime: identifierSchema,
  purpose: routeCandidatePurposeSchema,
}).strict();

const routeShared = {
  capabilities: uniqueStringList,
  explicitOnly: z.boolean().default(false),
  candidates: z.array(routeCandidateSchema).min(1).max(64),
};

export const routeYamlSchema = z.object(routeShared).strict();
export const routeDefinitionSchema = z.object({
  id: identifierSchema,
  ...routeShared,
}).strict();

export const nodesFileSchema = z.object({
  nodes: z.record(identifierSchema, nodeYamlSchema),
}).strict();

export const runtimesFileSchema = z.object({
  runtimes: z.record(identifierSchema, runtimeYamlSchema),
}).strict();

export const profilesFileSchema = z.object({
  profiles: z.record(identifierSchema, profileYamlSchema),
}).strict();

export const routesFileSchema = z.object({
  routes: z.record(identifierSchema, routeYamlSchema),
}).strict();

export type RuntimeClass = z.infer<typeof runtimeClassSchema>;
export type BackendKind = z.infer<typeof backendKindSchema>;
export type RouteCandidatePurpose = z.infer<typeof routeCandidatePurposeSchema>;
export type RuntimeProtocol = z.infer<typeof runtimeProtocolSchema>;
export type RuntimeStatus = z.infer<typeof runtimeStatusSchema>;
export type ServiceState = z.infer<typeof serviceStateSchema>;
export type NodeDefinition = z.infer<typeof nodeDefinitionSchema>;
export type LlamaSwapRuntimeDefinition = z.infer<typeof llamaSwapRuntimeDefinitionSchema>;
export type SystemdRuntimeDefinition = z.infer<typeof systemdRuntimeDefinitionSchema>;
export type RuntimeDefinition = z.infer<typeof runtimeDefinitionSchema>;
export type WorkloadProfile = z.infer<typeof workloadProfileSchema>;
export type RouteCandidate = z.infer<typeof routeCandidateSchema>;
export type RouteDefinition = z.infer<typeof routeDefinitionSchema>;
export type RuntimeSnapshot = z.infer<typeof runtimeSnapshotSchema>;
export type NodeTelemetry = z.infer<typeof nodeTelemetrySchema>;
export type ClusterState = z.infer<typeof clusterStateSchema>;

export function isLlamaSwapRuntime(
  runtime: RuntimeDefinition,
): runtime is LlamaSwapRuntimeDefinition {
  return runtime.backend === "llama-swap";
}

export function isSystemdRuntime(
  runtime: RuntimeDefinition,
): runtime is SystemdRuntimeDefinition {
  return runtime.backend === "systemd";
}
