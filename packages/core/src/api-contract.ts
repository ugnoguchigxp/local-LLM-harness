import { videoGenerationRequestSchema, videoJobSchema, videoArtifactSchema, videoListSchema } from "./video";
import { imageImportReceiptSchema } from "./image-import";
import { doclingDocumentSchema, doclingDocumentListSchema, doclingDocumentWriteSchema, doclingFileCapabilitySchema,
  doclingDocumentPatchSchema, doclingDocumentCopySchema, doclingFolderCreateSchema, doclingFolderPatchSchema,
  doclingFolderCopySchema, doclingFolderSchema, doclingDeletedSchema, doclingLibrarySchema,
  doclingOperationSchema, doclingOperationResultSchema } from "./docling-documents";
import { meshRetryRequestSchema, meshAssetSchema, meshAssetListSchema, meshGenerationRequestSchema, meshJobSchema, meshAssetPatchSchema } from "./mesh";
import { decisionDatasetSchema, decisionTrainingJobSchema, decisionTrainingRequestSchema, decisionAdapterDetailSchema } from "./decision-general";
import { chatInputContractSchema, chatInputTokenCountSchema } from "./chat-input";
import { localServiceListSchema, localServiceStatusSchema, localServiceLeaseSchema, localServiceLeaseRequestSchema, localServiceRenewSchema } from "./local-service";
import { z } from "zod";
import { computeEnvironmentSchema, computeJobSchema, computeRequestSchema, computeReceiptSchema } from "./compute";
import { monitoringSnapshotSchema, monitoringEventsSchema, monitoringErrorSchema, monitoringJsonSchema } from "./monitoring";
import {
  SUCCESS_SCHEMA_BY_OPERATION,
  SUCCESS_STATUSES_BY_OPERATION,
} from "./api-operations";
export { API_OPERATIONS } from "./api-operations";
import { createOpenApiPaths } from "./api-openapi-paths";
import {
  contextListSchema,
  contextRuntimeStatusSchema,
  contextStatusSchema,
  publicContextDescriptorSchema,
  publicContextOperationSchema,
  publicContextViewSchema,
} from "./context-contract";
export {
  contextListSchema,
  contextRuntimeStatusSchema,
  contextStatusSchema,
  publicContextDescriptorSchema,
  publicContextOperationSchema,
  publicContextViewSchema,
} from "./context-contract";
import {
  audioSpeechRequestSchema,
  audioVoiceDiscoverySchema,
  audioVoiceListSchema,
  audioVoiceSchema,
  audioVoiceStyleSchema,
  chatCompletionRequestSchema,
  chatCompletionResponseFormatSchema,
  type AudioSpeechRequest,
  type AudioVoice,
  type AudioVoiceList,
} from "./openai-contract";

export {
  audioSpeechRequestSchema,
  audioVoiceDiscoverySchema,
  audioVoiceListSchema,
  audioVoiceSchema,
  audioVoiceStyleSchema,
  chatCompletionRequestSchema,
  chatCompletionResponseFormatSchema,
  type AudioSpeechRequest,
  type AudioVoice,
  type AudioVoiceList,
} from "./openai-contract";

export {
  apiOperationGovernance,
  apiOperationLifecycle,
  apiOperationPolicy,
  compatibilityApiOperation,
  type ApiLifecycleClass,
  type ApiOperationGovernance,
  type ApiOperationAuthority,
  type ApiOperationOwner,
} from "./api-lifecycle";
import {
  allocationRenewRequestSchema,
  allocationRequestSchema,
  allocationResolveRequestSchema,
  deploymentPolicySchema,
  prepareRequestSchema,
  releaseRequestSchema,
  resolveRequestSchema,
} from "./api-schema";
import {
  agentConnectionClaimRequestSchema,
  agentConnectionClaimSchema,
  agentConnectionHealthSchema,
  agentConnectionRenewRequestSchema,
  agentConnectionRequestSchema,
  agentProviderHealthSchema,
  publicAgentConnectionSchema,
  publicAgentProfileListSchema,
  publicAgentProfileListV1Schema,
  publicAgentProfileListV3Schema,
} from "./agent-connection";
import { embeddingRequestSchema, embeddingResponseSchema } from "./embedding";
import { systemOneRequestSchema, systemOneResponseSchema } from "./system-one";
import { visualPerceptionRequestSchema, visualPerceptionResponseSchema } from "./visual-perception";
import { imageVectorizationRequestSchema, imageVectorizationResponseSchema, imageVectorizationV2RequestSchema, imageVectorizationV2ResponseSchema } from "./image-vectorization";
import {
  musicArtifactMetadataSchema,
  musicFavoriteListSchema,
  musicFavoriteSchema,
  musicGenerationJobSchema,
  musicGenerationRequestSchema,
  musicProviderListSchema,
  musicTrackSchema,
  musicTrackListSchema,
  musicTagListSchema,
} from "./music";
import {
  imageArtifactDeleteSchema,
  imageArtifactListSchema,
  imageArtifactSchema,
  imageGenerationRequestSchema,
  imageGenerationResponseSchema,
} from "./image-artifact";
import { imageArtifactGenerationSchema, imageGenerationRecordSchema } from "./image-generation-history";
import {
  clusterStateSchema,
  runtimeDefinitionSchema,
} from "./schema";
import {
  saaaAsrHealthSchema,
  saaaServiceHarnessSchema,
} from "./service-harness";
import { serviceActivitySchema } from "./service-activity";
import { openAiModelListSchema } from "./openai-model-catalog";
import { contextRegistrationRequestSchema, contextViewRequestSchema } from "./context";
import {
  httpProviderSoakEvidenceSchema,
  publicRuntimeReleaseSchema,
  releaseConvergenceStatusSchema,
  runtimeDeploymentPlanSchema,
  runtimeDeploymentSchema,
  runtimeReleaseListSchema,
  runtimeReleasePlanRequestSchema,
  runtimeReleaseSelectionSchema,
  type HttpProviderSoakEvidence,
  type PublicRuntimeRelease,
  type ReleaseConvergenceStatus,
  type RuntimeDeployment,
  type RuntimeDeploymentPlan,
  type RuntimeReleasePlanRequest,
  type RuntimeReleaseSelection,
} from "./runtime-release-contract";
export {
  httpProviderSoakEvidenceSchema,
  publicRuntimeReleaseSchema,
  releaseConvergenceStatusSchema,
  runtimeDeploymentPlanSchema,
  runtimeDeploymentSchema,
  runtimeReleaseListSchema,
  runtimeReleasePlanRequestSchema,
  runtimeReleaseSelectionSchema,
  type HttpProviderSoakEvidence,
  type PublicRuntimeRelease,
  type ReleaseConvergenceStatus,
  type RuntimeDeployment,
  type RuntimeDeploymentPlan,
  type RuntimeReleasePlanRequest,
  type RuntimeReleaseSelection,
} from "./runtime-release-contract";
import {
  canonicalMeasurementReceiptSchema,
  canonicalMeasurementRequestSchema,
  forgetOperationSchema,
  forgetRequestSchema,
  generationAttemptSchema,
  personalStateCapabilitySchema,
  personalStateViewRequestSchema,
  personalStateViewReceiptSchema,
  sourceProvisionReceiptSchema,
} from "./personal-state";

import {
  errorDetailSchema,
  publicRuntimeSchema,
  runtimeListSchema,
  publicRuntimeSnapshotSchema,
  publicClusterStateSchema,
  inspectionRuntimeListSchema,
  inspectionProviderInstanceListSchema,
  errorResponseSchema,
  daemonHealthSchema,
  readinessSchema,
  publicAllocationBindingSchema,
  publicAllocationSchema,
  allocationResolveResponseSchema,
  legacyPrepareResponseSchema,
  legacyResolveResponseSchema,
  legacyReleaseResponseSchema,
  controlOperationSchema,
  artifactOperationSchema,
  type ControlOperation,
  type PublicAllocation,
} from "./api-control-contract";
export {
  errorDetailSchema,
  publicRuntimeSchema,
  runtimeListSchema,
  publicRuntimeSnapshotSchema,
  publicClusterStateSchema,
  inspectionRuntimeListSchema,
  inspectionProviderInstanceListSchema,
  errorResponseSchema,
  daemonHealthSchema,
  readinessSchema,
  publicAllocationBindingSchema,
  publicAllocationSchema,
  allocationResolveResponseSchema,
  legacyPrepareResponseSchema,
  legacyResolveResponseSchema,
  legacyReleaseResponseSchema,
  controlOperationSchema,
  artifactOperationSchema,
  type ControlOperation,
  type PublicAllocation,
} from "./api-control-contract";

export const metricsResponseSchema = z.string();
export const upstreamJsonResponseSchema = z.record(z.string(), z.unknown());
export const openApiDocumentSchema = z.object({
  openapi: z.literal("3.1.0"),
  info: z.object({ title: z.string().min(1), version: z.string().min(1) }).strict(),
  servers: z.array(z.object({ url: z.string().min(1) }).strict()),
  paths: z.record(z.string(), z.unknown()),
  components: z.object({
    securitySchemes: z.record(z.string(), z.unknown()),
    schemas: z.record(z.string(), z.unknown()),
  }).strict(),
}).strict();


function jsonSchema(schema: z.ZodType): Record<string, unknown> {
  const generated = z.toJSONSchema(schema) as Record<string, unknown>;
  delete generated.$schema;
  return generated;
}

export function createOpenApiDocument(version: string): Record<string, unknown> {
  const meshJson = (schema: z.ZodType) => z.toJSONSchema(schema, { io: "input" });
  const schemas = {
    VideoGenerationRequest: jsonSchema(videoGenerationRequestSchema), VideoJob: jsonSchema(videoJobSchema), VideoArtifact: jsonSchema(videoArtifactSchema), VideoList: jsonSchema(videoListSchema),
    MeshAsset: meshJson(meshAssetSchema), MeshAssetList: meshJson(meshAssetListSchema),
    AdmissionDrainRequest: { type: "object", additionalProperties: false },
    AdmissionDrainResponse: { type: "object", additionalProperties: false, required: ["state", "activeRequests"], properties: {
      state: { const: "draining" }, activeRequests: { type: ["integer", "null"], minimum: 0 },
    } },
    MeshRetryRequest: meshJson(meshRetryRequestSchema), MeshGenerationRequest: meshJson(meshGenerationRequestSchema), MeshJob: meshJson(meshJobSchema), MeshAssetPatch: meshJson(meshAssetPatchSchema),
    LocalServiceList: jsonSchema(localServiceListSchema),
    DoclingFileCapabilities: jsonSchema(doclingFileCapabilitySchema),
    DoclingDocument: jsonSchema(doclingDocumentSchema),
    DoclingDocumentList: jsonSchema(doclingDocumentListSchema),
    DoclingDocumentWrite: jsonSchema(doclingDocumentWriteSchema),
    DoclingDocumentPatch: jsonSchema(doclingDocumentPatchSchema), DoclingDocumentCopy: jsonSchema(doclingDocumentCopySchema),
    DoclingFolderCreate: jsonSchema(doclingFolderCreateSchema), DoclingFolderPatch: jsonSchema(doclingFolderPatchSchema),
    DoclingFolderCopy: jsonSchema(doclingFolderCopySchema), DoclingFolder: jsonSchema(doclingFolderSchema),
    DoclingDeleted: jsonSchema(doclingDeletedSchema), DoclingLibrary: jsonSchema(doclingLibrarySchema),
    DoclingOperation: jsonSchema(doclingOperationSchema), DoclingOperationResult: jsonSchema(doclingOperationResultSchema),
    LocalServiceStatus: jsonSchema(localServiceStatusSchema),
    LocalServiceLease: jsonSchema(localServiceLeaseSchema),
    LocalServiceLeaseRequest: jsonSchema(localServiceLeaseRequestSchema),
    LocalServiceRenewRequest: jsonSchema(localServiceRenewSchema),
    LocalServiceStopRequest: { type: "object", additionalProperties: false },
    Empty: { type: "object" },
    ErrorResponse: jsonSchema(errorResponseSchema),
    Health: jsonSchema(daemonHealthSchema),
    Readiness: jsonSchema(readinessSchema),
    ServiceActivity: jsonSchema(serviceActivitySchema),
    MonitoringSnapshot: monitoringJsonSchema(monitoringSnapshotSchema),
    MonitoringEvents: monitoringJsonSchema(monitoringEventsSchema),
    MonitoringError: monitoringJsonSchema(monitoringErrorSchema),
    Runtime: jsonSchema(publicRuntimeSchema),
    RuntimeList: jsonSchema(runtimeListSchema),
    PublicClusterState: jsonSchema(publicClusterStateSchema),
    InspectionRuntime: jsonSchema(runtimeDefinitionSchema),
    InspectionRuntimeList: jsonSchema(inspectionRuntimeListSchema),
    InspectionClusterState: jsonSchema(clusterStateSchema),
    InspectionProviderInstanceList: jsonSchema(inspectionProviderInstanceListSchema),
    AllocationRequest: jsonSchema(allocationRequestSchema),
    Allocation: jsonSchema(publicAllocationSchema),
    AllocationRenewRequest: jsonSchema(allocationRenewRequestSchema),
    AllocationResolveRequest: jsonSchema(allocationResolveRequestSchema),
    AllocationResolveResponse: jsonSchema(allocationResolveResponseSchema),
    ContextStatus: jsonSchema(contextStatusSchema),
    ContextRegistrationRequest: jsonSchema(contextRegistrationRequestSchema),
    ContextDescriptor: jsonSchema(publicContextDescriptorSchema),
    ContextList: jsonSchema(contextListSchema),
    ContextViewRequest: jsonSchema(contextViewRequestSchema),
    ContextView: jsonSchema(publicContextViewSchema),
    ContextOperation: jsonSchema(publicContextOperationSchema),
    PersonalStateCapability: jsonSchema(personalStateCapabilitySchema),
    SourceProvisionReceipt: jsonSchema(sourceProvisionReceiptSchema),
    CanonicalMeasurementRequest: jsonSchema(canonicalMeasurementRequestSchema),
    CanonicalMeasurementReceipt: jsonSchema(canonicalMeasurementReceiptSchema),
    PersonalStateViewRequest: jsonSchema(personalStateViewRequestSchema),
    PersonalStateViewReceipt: jsonSchema(personalStateViewReceiptSchema),
    GenerationAttempt: jsonSchema(generationAttemptSchema),
    ForgetRequest: jsonSchema(forgetRequestSchema),
    ForgetOperation: jsonSchema(forgetOperationSchema),
    AgentConnectionRequest: jsonSchema(agentConnectionRequestSchema),
    AgentConnectionRenewRequest: jsonSchema(agentConnectionRenewRequestSchema),
    AgentConnectionClaimRequest: jsonSchema(agentConnectionClaimRequestSchema),
    AgentProfileListV1: jsonSchema(publicAgentProfileListV1Schema),
    AgentProfileList: jsonSchema(publicAgentProfileListSchema),
    AgentProfileListV3: jsonSchema(publicAgentProfileListV3Schema),
    ServiceHarness: jsonSchema(saaaServiceHarnessSchema),
    AsrServiceHealth: jsonSchema(saaaAsrHealthSchema),
    AgentConnection: jsonSchema(publicAgentConnectionSchema),
    AgentConnectionHealth: jsonSchema(agentConnectionHealthSchema),
    AgentProviderHealth: jsonSchema(agentProviderHealthSchema),
    AgentConnectionClaim: jsonSchema(agentConnectionClaimSchema),
    LegacyPrepareResponse: jsonSchema(legacyPrepareResponseSchema),
    LegacyResolveResponse: jsonSchema(legacyResolveResponseSchema),
    LegacyReleaseResponse: jsonSchema(legacyReleaseResponseSchema),
    Metrics: jsonSchema(metricsResponseSchema),
    OpenApiDocument: jsonSchema(openApiDocumentSchema),
    ChatCompletionRequest: jsonSchema(chatCompletionRequestSchema),
    ChatInputContract: jsonSchema(chatInputContractSchema),
    ChatInputTokenCount: jsonSchema(chatInputTokenCountSchema),
    AudioSpeechRequest: jsonSchema(audioSpeechRequestSchema),
    AudioVoiceList: jsonSchema(audioVoiceListSchema),
    AudioVoiceDiscovery: jsonSchema(audioVoiceDiscoverySchema),
    EmbeddingRequest: jsonSchema(embeddingRequestSchema),
    EmbeddingResponse: jsonSchema(embeddingResponseSchema),
    DecisionDataset: jsonSchema(decisionDatasetSchema),
    DecisionDatasetList: jsonSchema(z.object({ datasets: z.array(decisionDatasetSchema) }).strict()),
    DecisionTrainingJob: jsonSchema(decisionTrainingJobSchema),
    DecisionTrainingRequest: jsonSchema(decisionTrainingRequestSchema),
    ComputeEnvironment: jsonSchema(computeEnvironmentSchema),
    ComputeJob: jsonSchema(computeJobSchema),
    ComputeRequest: jsonSchema(computeRequestSchema),
    ComputeReceipt: jsonSchema(computeReceiptSchema),
    DecisionAdapter: jsonSchema(decisionAdapterDetailSchema),
    DecisionAdapterList: jsonSchema(z.object({ adapters: z.array(decisionAdapterDetailSchema) }).strict()),
    DecisionDeleted: jsonSchema(z.object({ deleted: z.literal(true) }).strict()),
    VisualPerceptionRequest: jsonSchema(visualPerceptionRequestSchema),
    VisualPerceptionResponse: jsonSchema(visualPerceptionResponseSchema),
    ImageVectorizationV2Request: jsonSchema(imageVectorizationV2RequestSchema),
    ImageVectorizationV2Response: jsonSchema(imageVectorizationV2ResponseSchema),
    ImageVectorizationRequest: jsonSchema(imageVectorizationRequestSchema),
    ImageVectorizationResponse: jsonSchema(imageVectorizationResponseSchema),
    SystemOneRequest: jsonSchema(systemOneRequestSchema),
    SystemOneResponse: jsonSchema(systemOneResponseSchema),
    MusicTrack: jsonSchema(musicTrackSchema),
    MusicTrackList: jsonSchema(musicTrackListSchema),
    MusicTagList: jsonSchema(musicTagListSchema),
    MusicGenerationRequest: jsonSchema(musicGenerationRequestSchema),
    MusicGenerationJob: jsonSchema(musicGenerationJobSchema),
    MusicProviderList: jsonSchema(musicProviderListSchema),
    MusicArtifactMetadata: jsonSchema(musicArtifactMetadataSchema),
    MusicFavorite: jsonSchema(musicFavoriteSchema),
    MusicFavoriteList: jsonSchema(musicFavoriteListSchema),
    ImageArtifact: jsonSchema(imageArtifactSchema),
    ImageArtifactGeneration: jsonSchema(imageArtifactGenerationSchema),
    ImageGenerationRecord: jsonSchema(imageGenerationRecordSchema),
    ImageImportReceipt: jsonSchema(imageImportReceiptSchema),
    ImageGenerationRequest: jsonSchema(imageGenerationRequestSchema),
    ImageGenerationResponse: jsonSchema(imageGenerationResponseSchema),
    ImageArtifactList: jsonSchema(imageArtifactListSchema),
    ImageArtifactDelete: jsonSchema(imageArtifactDeleteSchema),
    OpenAiModelList: jsonSchema(openAiModelListSchema),
    UpstreamJson: jsonSchema(upstreamJsonResponseSchema),
    ServerSentEvents: {
      type: "string",
      description: "OpenAI-compatible Server-Sent Events, terminated by data: [DONE]",
    },
    Binary: { type: "string", format: "binary" },
    ControlOperation: jsonSchema(controlOperationSchema),
    ReleaseConvergenceStatus: jsonSchema(releaseConvergenceStatusSchema),
    ArtifactOperation: jsonSchema(artifactOperationSchema),
    RuntimeReleaseList: jsonSchema(runtimeReleaseListSchema),
    RuntimeReleaseSelection: jsonSchema(runtimeReleaseSelectionSchema),
    RuntimeReleasePlanRequest: jsonSchema(runtimeReleasePlanRequestSchema),
    RuntimeDeployment: jsonSchema(runtimeDeploymentSchema),
    RuntimeDeploymentPlan: jsonSchema(runtimeDeploymentPlanSchema),
    PrepareRequest: jsonSchema(prepareRequestSchema),
    ResolveRequest: jsonSchema(resolveRequestSchema),
    ReleaseRequest: jsonSchema(releaseRequestSchema),
  };
  const paths = createOpenApiPaths();
  return {
    openapi: "3.1.0",
    info: { title: "LARM API", version },
    servers: [{ url: "/" }],
    paths,
    components: {
      securitySchemes: {
        localServiceBearer: { type: "http", scheme: "bearer", description: "Scoped local service consumer token" },
        localServiceManagementBearer: { type: "http", scheme: "bearer", description: "Management token, distinct from consumer token" },
        bearerAuth: { type: "http", scheme: "bearer" },
        providerBearer: {
          type: "http",
          scheme: "bearer",
          description: "Scoped larm_conn_v1 provider credential",
        },
        managementToken: { type: "apiKey", in: "header", name: "x-larm-management-token" },
      },
      schemas,
    },
  };
}
