import { isOnDemandRequest } from "./on-demand-execution";
import { apiOperationGovernance, apiOperationLifecycle, apiOperationPolicy } from "./api-lifecycle";
import { API_OPERATIONS, SUCCESS_SCHEMA_BY_OPERATION, SUCCESS_STATUSES_BY_OPERATION } from "./api-operations";
import { agentProfileSelectorIdSchema } from "./agent-connection";

export function createOpenApiPaths(): Record<string, Record<string, unknown>> {
  const paths: Record<string, Record<string, unknown>> = {};
  for (const [method, path, operationId] of API_OPERATIONS) {
    const monitoring = path.startsWith("/v1/monitoring/");
    const successSchema = SUCCESS_SCHEMA_BY_OPERATION[operationId];
    const requestSchema = (() => {
      if (operationId === "createVideoGeneration") return "VideoGenerationRequest";
      if (operationId === "writeDoclingDocument") return "DoclingDocumentWrite";
      if (operationId === "patchDoclingDocument") return "DoclingDocumentPatch";
      if (operationId === "copyDoclingDocument") return "DoclingDocumentCopy";
      if (operationId === "createDoclingFolder") return "DoclingFolderCreate";
      if (operationId === "moveDoclingFolder") return "DoclingFolderPatch";
      if (operationId === "copyDoclingFolder") return "DoclingFolderCopy";
      if (operationId === "operateDoclingLibrary") return "DoclingOperation";
      if (operationId === "drainAdmission") return "AdmissionDrainRequest";
      if (operationId === "createComputeJob") return "ComputeRequest";
      if (operationId === "ensureLocalService") return "LocalServiceLeaseRequest";
      if (operationId === "renewLocalServiceLease") return "LocalServiceRenewRequest";
      if (operationId === "stopLocalService") return "LocalServiceStopRequest";
      if (operationId === "createAllocation") return "AllocationRequest";
      if (operationId === "renewAllocation") return "AllocationRenewRequest";
      if (operationId === "resolveAllocation") return "AllocationResolveRequest";
      if (operationId === "createContext") return "ContextRegistrationRequest";
      if (operationId === "createContextView") return "ContextViewRequest";
      if (operationId === "createContextMeasurement") return "CanonicalMeasurementRequest";
      if (operationId === "createContextViewV2") return "PersonalStateViewRequest";
      if (operationId === "createContextForgetOperation") return "ForgetRequest";
      if (operationId === "createAgentConnection") return "AgentConnectionRequest";
      if (operationId === "createChatCompletion" || operationId === "countChatInputTokens") return "ChatCompletionRequest";
      if (operationId === "createSpeech") return "AudioSpeechRequest";
      if (operationId === "createEmbedding") return "EmbeddingRequest";
      if (operationId === "createDecisionTrainingJob") return "DecisionTrainingRequest";
      if (operationId === "createSystemOneDecision") return "SystemOneRequest";
      if (operationId === "createVisualPerception") return "VisualPerceptionRequest";
      if (operationId === "createImageVectorizationV2") return "ImageVectorizationV2Request";
      if (operationId === "createImageVectorization") return "ImageVectorizationRequest";
      if (operationId === "retryMeshGeneration") return "MeshRetryRequest";
      if (operationId === "createMeshGeneration") return "MeshGenerationRequest";
      if (operationId === "updateMeshAsset") return "MeshAssetPatch";
      if (operationId === "createMusicGeneration") return "MusicGenerationRequest";
      if (operationId === "createImageGeneration") return "ImageGenerationRequest";
      if (operationId === "claimAgentConnection") return "AgentConnectionClaimRequest";
      if (operationId === "renewAgentConnection") return "AgentConnectionRenewRequest";
      if (operationId === "planRuntimeDeployment") return "RuntimeReleasePlanRequest";
      if (operationId === "activateRuntimeDeployment") return "RuntimeReleaseSelection";
      if (operationId === "prepareLegacyLease") return "PrepareRequest";
      if (operationId === "resolveLegacyLease") return "ResolveRequest";
      if (operationId === "releaseLegacyLease") return "ReleaseRequest";
      return undefined;
    })();
    const management = operationId === "drainAdmission" || operationId === "retryMeshGeneration" || path.startsWith("/v1/artifacts/")
      || path.startsWith("/v1/artifact-operations/")
      || path.startsWith("/v1/runtime-releases")
      || path.startsWith("/v1/deployments/")
      || path.startsWith("/v1/inspection/");
    const publicOperation = operationId === "getHealth" || operationId === "getReadiness";
    const optionalAgentBearerOperation = operationId === "listAgentProfilesV1"
      || operationId === "listAgentProfiles"
      || operationId === "listAgentProfilesV3"
      || operationId === "getServiceActivity"
      || operationId === "createAgentConnection"
      || operationId === "getAgentConnection"
      || operationId === "getAgentConnectionHealth"
      || operationId === "claimAgentConnection"
      || operationId === "renewAgentConnection"
      || operationId === "releaseAgentConnection";
    const configurableServiceBearerOperation = operationId === "listServices"
      || operationId === "getAsrServiceHealth"
      || operationId === "createTranscription";
    const providerBearerOperation = operationId === "getAgentProviderHealth"
      || operationId === "createChatCompletion"
      || operationId === "createTranscription"
      || operationId === "createSpeech" || operationId === "streamSpeech" || operationId === "listVoices"
      || operationId === "createContext";
    const providerOnlyOperation = operationId === "countChatInputTokens" || operationId === "createEmbedding" || operationId === "createSystemOneDecision" || operationId === "createVisualPerception" || (operationId === "createImageVectorization" || operationId === "createImageVectorizationV2")
      || operationId === "getPersonalStateCapability"
      || operationId === "provisionContextSource"
      || operationId === "getContextSourceOperation"
      || operationId === "createContextMeasurement"
      || operationId === "getContextMeasurement"
      || operationId === "createContextViewV2"
      || operationId === "getContextViewV2"
      || operationId === "getGenerationAttempt"
      || operationId === "cancelGenerationAttempt"
      || operationId === "createContextForgetOperation"
      || operationId === "getContextForgetOperation";
    const successContent = (() => {
      if (operationId === "getVideoContent") return Object.fromEntries(["video/webm", "video/mp4"].map(mime => [mime, { schema: { $ref: "#/components/schemas/Binary" } }]));
      if (operationId === "getComputeArtifact") return Object.fromEntries(["image/png", "image/svg+xml", "text/csv", "application/json"].map(mime => [mime, { schema: { $ref: "#/components/schemas/Binary" } }]));
      if (operationId === "getMetrics") {
        return { "text/plain": { schema: { $ref: "#/components/schemas/Metrics" } } };
      }
      if (operationId === "createChatCompletion") {
        return {
          "application/json": { schema: { $ref: "#/components/schemas/UpstreamJson" } },
          "text/event-stream": { schema: { $ref: "#/components/schemas/ServerSentEvents" } },
        };
      }
      if (operationId === "streamSpeech") return undefined;
      if (operationId === "createSpeech") {
        return {
          "audio/wav": { schema: { $ref: "#/components/schemas/Binary" } },
          "audio/pcm": { schema: { $ref: "#/components/schemas/Binary" } },
          "audio/mpeg": { schema: { $ref: "#/components/schemas/Binary" } },
          "application/octet-stream": { schema: { $ref: "#/components/schemas/Binary" } },
        };
      }
      if (operationId === "getMeshAssetContent") return { "model/gltf-binary": { schema: { $ref: "#/components/schemas/Binary" } } };
      if (operationId === "getMeshAssetPreview") return { "text/html": { schema: { type: "string" } } };
      if (operationId === "getMeshAssetSource") return { "image/png": { schema: { $ref: "#/components/schemas/Binary" } }, "image/webp": { schema: { $ref: "#/components/schemas/Binary" } } };
      if (operationId === "getMeshGenerationEvents" || operationId === "getMusicGenerationEvents") {
        return {
          "text/event-stream": { schema: { $ref: "#/components/schemas/ServerSentEvents" } },
        };
      }
      if (operationId === "getMusicGenerationAudio" || operationId === "getMusicFavoriteAudio" || operationId === "getMusicTrackAudio") {
        return {
          "audio/ogg": { schema: { $ref: "#/components/schemas/Binary" } },
          "audio/wav": { schema: { $ref: "#/components/schemas/Binary" } },
          "audio/flac": { schema: { $ref: "#/components/schemas/Binary" } },
          "audio/mpeg": { schema: { $ref: "#/components/schemas/Binary" } },
        };
      }
      if (operationId === "getImageArtifactContent") {
        return {
          "image/webp": { schema: { $ref: "#/components/schemas/Binary" } },
          "image/png": { schema: { $ref: "#/components/schemas/Binary" } },
        };
      }
      if (
        operationId === "releaseAgentConnection"
        || operationId === "deleteContext"
        || operationId === "unfavoriteMusicGeneration"
        || operationId === "deleteMeshAsset"
        || operationId === "deleteMusicTrack"
      ) return undefined;
      return { "application/json": { schema: { $ref: `#/components/schemas/${successSchema}` } } };
    })();
    const activityNoStoreHeader = operationId === "getServiceActivity" || monitoring
      ? {
        description: "Activity snapshots and errors must not be cached",
        schema: { type: "string", const: "no-store" },
      }
      : undefined;
    const activityHeaders = activityNoStoreHeader
      ? {
        "Cache-Control": activityNoStoreHeader,
        "Retry-After": {
          description: "Whole seconds before polling again; present for active, draining, and unavailable states",
          schema: { type: "integer", minimum: 1 },
        },
      }
      : undefined;
    const success = {
      description: operationId === "streamSpeech" ? "Switching Protocols" : "Success",
      ...(path.startsWith("/v1/docling/") && !["deleteDoclingDocument", "deleteDoclingFolder", "listDoclingDocuments", "getDoclingFileCapabilities"].includes(operationId) ? { headers: {
        ETag: { description: "Strong validator of this article, folder subtree or namespace library snapshot; send unchanged as If-Match to the corresponding operation",
          schema: { type: "string", pattern: '^"[a-f0-9]{64}"$' } },
      } } : {}),
      ...(successContent && !["releaseLocalServiceLease", "stopLocalService", "deleteVideo"].includes(operationId) ? { content: successContent } : {}),
      ...(activityHeaders ? { headers: activityHeaders } : {}),
    };
    const lifecycle = apiOperationLifecycle(path, operationId);
    paths[path] ??= {};
    paths[path]![method] = {
      operationId,
      ...(operationId === "streamSpeech" ? {
        description: "Upgrade to WebSocket using the speech Bearer. Send JSON start with id, model and voice. After ready, send text with the same id, then flush, finish or cancel. Receive mono 24 kHz signed 16-bit little-endian PCM binary frames. Wait for done, cancelled or error before a new start.",
      } : operationId === "createSpeech" ? {
        description: "Submit complete text. For a streaming provider set stream to true and response_format to pcm for incremental 24 kHz mono s16le audio.",
      } : {}),
      ...(path.startsWith("/v1/compute/") ? {
        description: "CPU-only Python calculation. Control Bearer required, no Provider claim. One job, 1 CPU, 60s maximum, 2GiB address space; no network, GPU, child processes or user-created threads. Idempotency is scoped to the Control token. Results expire 24h after terminal state; deleted receipts remain until 7 days after admission. No automatic POST retries. DELETE cancels active work or deletes terminal results; POST cancel preserves completed results.",
        parameters: [
          ...[...path.matchAll(/\{([^}]+)\}/g)].map(m => ({ name: m[1], in: "path", required: true, schema: { type: "string", format: "uuid" } })),
          ...(operationId === "createComputeJob" ? [{ name: "Idempotency-Key", in: "header", required: true,
            schema: { type: "string", pattern: "^[A-Za-z0-9._:-]{1,128}$" } }] : []),
        ],
      } : {}),
      ...(operationId === "countChatInputTokens" ? {
        description: "Count the complete claimed LLM Chat Completions input, including template, tools, history and image embeddings, without running inference or retaining the payload. Use the same Provider bearer and model as inference. Returns fits=false for a context budget excess; generation rechecks the budget. This is not an inference reservation or an idempotency receipt. Context views and generation-attempt headers are not accepted; supply the complete messages.",
      } : operationId === "getImageArtifactGeneration" ? {
        description: "Retrieve the saved generation request and effective inference prompt/parameters for an existing image, without starting a model. Control Bearer required. generation=null means no recorded prompt (legacy or imported image); it is never inferred from pixels. Unknown image returns 404. Corrupt or unavailable SQLite history returns 503 image_generation_history_unavailable. Images are published only after their generation record is committed. Image deletion and pool pruning remove the corresponding history. Response is private, no-store.",
      } : operationId === "createImageGeneration" ? {
        description: "Synchronous on-demand image generation. Omitted model selects the configured primary (local-node: minimax-h3-image, 6 steps); model=qwen-image-2.1-turbo explicitly selects the secondary (8 steps) on this same endpoint. FLUX is retired and rejected. An unavailable selected model returns 503 image_model_unavailable. Defaults: 512x512, seed 0, WebP. Width and height independently accept any integer from 100 through 1280. Generation rounds each axis up to model alignment (H3: 64, Qwen: 32) and resizes to the exact requested output dimensions; PNG is optional. Control starts and loads the selected model, stores the artifact, and stops the worker before returning 200. Explicit model selection never falls back to a different model. steps, when present, must match the selected model. Read artifacts[0] or artifact; contentUrl is relative to Control and remains available after worker shutdown. Discover this service from the catalog and call with the Control bearer; Agent Connection creation, readiness polling, renewal and Provider credentials are not required. Connection status and providers[].readiness describe the selected Providers, not this service. A media conflict returns 409 media_variant_busy. Worker startup failure returns 503 image_generation_failed; image startup health polling is limited to 60 seconds by default and detects a worker exit immediately, with bounded control lock and cleanup time in addition. The generation deadline is 900 seconds; expiration returns 504 image_generation_timeout after cleanup. Shutdown failure returns 503 worker_stop_failed. Cold startup is included in request latency; do not automatically resubmit POST.",
      } : operationId === "createMusicGeneration" ? {
        description: "Returns a 202 job. instrumental=true selects Stable Audio Small Music; instrumental=false (legacy default) or lyrics selects ACE-Step Normal. task=sound-effect or model=stable-audio-3-small-sfx selects Stable Audio Small SFX. model=auto and legacy ACE aliases use task routing; XL is unavailable. Stable musical controls are prompt hints. durationSeconds accepts fractional seconds: Stable Music/SFX 1 through 120, ACE-Step 1 through 600. Omitted durations default to 120 for instrumental music, 5 for sound effects, and 180 for vocals; explicit values are never shortened. An explicit Stable Music model defaults to instrumental unless instrumental=false is supplied, which is rejected. GET /v1/music/providers includes per-model task, default duration and duration limits. Completed tracks are stored indefinitely by default and listed or searched at GET /v1/music/tracks. Default output is Ogg Opus at a target 128 kbps with variable bitrate (VBR) and 48 kHz; mp3, wav, and flac remain explicit options. Opus is encoded from ACE-Step temporary float32 WAV or Stable Audio in-memory PCM16 WAV; intermediates are deleted on success or failure. Control starts the model on demand; poll the job or follow events. Completed means the artifact is stored and the worker stopped. Download result.audioUrl relative to Control. Submit once; polling does not start a model.",
      } : {}),
      ...(lifecycle.classification === "compatibility" ? { deprecated: true } : {}),
      "x-larm-lifecycle": lifecycle,
      "x-larm-governance": apiOperationGovernance(path, operationId),
      "x-larm-policy": apiOperationPolicy(path, operationId),
      security: path.startsWith("/v1/management/local-services/") ? [{ localServiceManagementBearer: [] }]
        : path.startsWith("/v1/docling/") ? [{ bearerAuth: [] }, { localServiceBearer: [] }]
        : /^\/v1\/local-service/.test(path) ? [{ localServiceBearer: [] }]
        : publicOperation ? [] : management
        ? [{ bearerAuth: [], managementToken: [] }]
        : providerOnlyOperation
        ? [{ providerBearer: [] }]
        : configurableServiceBearerOperation
        ? [{}, { bearerAuth: [] }, ...(operationId === "createTranscription"
          ? [{ providerBearer: [] }]
          : [])]
        : optionalAgentBearerOperation
        ? [{}, { bearerAuth: [] }]
        : providerBearerOperation
        ? [{ bearerAuth: [] }, { providerBearer: [] }]
        : [{ bearerAuth: [] }],
      ...(monitoring ? {
        description: "Read-only saved observations. Partial sensor failures return 200 with per-value status and original observedAt. Events retain up to ten minutes in this daemon boot; 409 resets the stream, 410 detects expired or lost history. Never loads a model, creates a connection, or renews a lease.",
        parameters: [{ name: "contractVersion", in: "query", required: false, schema: { type: "string", const: "larm-monitoring.v1" } },
          ...(operationId === "getMonitoringEvents" ? [{ name: "cursor", in: "query", required: false, schema: { type: "string", minLength: 1, maxLength: 1024 } },
            { name: "limit", in: "query", required: false, schema: { type: "integer", minimum: 1, maximum: 1000, default: 500 } }] : [])],
      } : operationId === "getPersonalStateCapability"
        ? {
          parameters: [{
            name: "X-LARM-Allocation-ID",
            in: "header",
            required: true,
            schema: { type: "string", minLength: 1, maxLength: 192 },
          }, {
            name: "X-LARM-Runtime",
            in: "header",
            required: true,
            schema: { type: "string", minLength: 1, maxLength: 128 },
          }],
        }
        : operationId === "createChatCompletion"
        ? {
          parameters: [{
            name: "X-LARM-Exclusive-Execution",
            in: "header",
            required: false,
            description: "Set to true for a management-authorized request that drains active execution and excludes all other runtimes until completion.",
            schema: { type: "string", const: "true" },
          }, {
            name: "X-LARM-Management-Token",
            in: "header",
            required: false,
            description: "Required when X-LARM-Exclusive-Execution is true.",
            schema: { type: "string", minLength: 1 },
          }],
        }
        : operationId === "listMusicTracks" || operationId === "listMusicFavorites" || operationId === "listMusicTags"
        ? {
          parameters: [
            ...(operationId !== "listMusicTags" ? [
              { name: "q", in: "query", required: false, description: "Case-insensitive words matched against title, prompt, lyrics and tags; all words must match.", schema: { type: "string", maxLength: 512 } },
              { name: "tags", in: "query", required: false, description: "Comma-separated exact tags; all tags must match after Unicode normalization and case folding. Discover tags and track counts at GET /v1/music/tags.", schema: { type: "string", maxLength: 512 } },
            ] : []),
            ...(operationId === "listMusicTracks" ? [
              { name: "sort", in: "query", required: false, description: "Sort by creation time or keyword relevance. Relevance weights title and tags above prompt and lyrics; ties use newest creation time.", schema: { type: "string", enum: ["createdAt", "relevance"], default: "createdAt" } },
              { name: "order", in: "query", required: false, schema: { type: "string", enum: ["asc", "desc"], default: "desc" } },
              { name: "favorite", in: "query", required: false, schema: { type: "string", enum: ["true", "false"] } },
            ] : []),
            { name: "limit", in: "query", required: false, schema: { type: "integer", minimum: 1, maximum: 100, default: 50 } },
            { name: "cursor", in: "query", required: false, description: "Continue with nextCursor from this endpoint and preserve search and ordering settings. Restart tag pagination after library changes because tag counts are live.", schema: { type: "string", minLength: 1, maxLength: 8192 } },
          ],
        }
        : operationId === "listVoices"
        ? {
          parameters: [{
            name: "model",
            in: "query",
            required: true,
            schema: { type: "string", minLength: 1 },
          }],
        }
        : operationId === "listAgentProfilesV3"
        ? {
          parameters: [{
            name: "profile",
            in: "query",
            required: false,
            description: "Resolve a public consumer profile selector and return its concrete agent profile, providers, and optional services.",
            schema: {
              type: "string",
              minLength: 1,
              maxLength: 128,
              pattern: "^[a-zA-Z0-9][a-zA-Z0-9._-]*$",
              enum: agentProfileSelectorIdSchema.options,
            },
          }, {
            name: "contextCapacity",
            in: "query",
            required: false,
            description: "Include default and selectable context sizes. Choices may require fallback.",
            schema: { type: "string", enum: ["true"] },
          }],
        }
        : operationId === "provisionContextSource"
        ? {
          parameters: [{
            name: "X-LARM-Source-Incarnation",
            in: "header",
            required: true,
            schema: { type: "string", pattern: "^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$" },
          }, {
            name: "X-LARM-Allocation-ID",
            in: "header",
            required: true,
            schema: { type: "string", minLength: 1, maxLength: 192 },
          }, {
            name: "X-LARM-Runtime",
            in: "header",
            required: true,
            schema: { type: "string", minLength: 1, maxLength: 128 },
          }, {
            name: "X-LARM-Source-Digest",
            in: "header",
            required: true,
            schema: { type: "string", pattern: "^[a-f0-9]{64}$" },
          }],
        }
        : operationId === "listContexts"
        ? {
          parameters: [{
            name: "cursor",
            in: "query",
            required: false,
            schema: { type: "string", minLength: 1, maxLength: 512 },
          }, {
            name: "limit",
            in: "query",
            required: false,
            schema: { type: "integer", minimum: 1, maximum: 500, default: 100 },
          }],
        }
        : ((operationId === "createAgentConnection"
        || operationId === "renewAgentConnection"
        || operationId === "createContext"
        || operationId === "createContextView"
        || operationId === "createContextViewV2"
        || operationId === "deleteContext")
        ? {
          parameters: [{
            name: "Idempotency-Key",
            in: "header",
            required: true,
            schema: { type: "string", pattern: "^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$" },
          }, ...(operationId === "createAgentConnection"
            ? [{
              name: "Prefer",
              in: "header",
              required: false,
              description: "Bounded readiness wait, formatted as wait=N where N is 1 through 300 seconds",
              schema: { type: "string", pattern: "^wait=([1-9][0-9]{0,2})$" },
            }, {
              name: "X-LARM-Connection-Idempotency",
              in: "header",
              required: false,
              description: "Use expiring replay entries for additional demand on an existing connection.",
              schema: { type: "string", enum: ["demand-v1"] },
            }]
            : operationId === "renewAgentConnection" ? [{
              name: "X-LARM-Renewal-Idempotency",
              in: "header",
              required: false,
              description: "Retain successful renewal results for the configured idempotency TTL.",
              schema: { type: "string", enum: ["ttl-v1"] },
            }]
            : [])],
        }
        : {})),
      ...(operationId === "ensureLocalService" ? {
        parameters: [{ name: "Idempotency-Key", in: "header", required: true,
          schema: { type: "string", minLength: 1, maxLength: 192 } }],
      } : {}),
      ...(path.startsWith("/v1/decision/") ? {
        description: "Control Bearer required. Data states, questions and labels are never logged. All mutations require Idempotency-Key (1-128 visible ASCII bytes). Dataset JSONL upload is limited to 8 MiB and 2000 examples, with task-exclusive train/calibration/eval splits; train and eval are required. One asynchronous training job at a time. Frozen d1 log-probability heads are immutable, resident in CPU memory (total 16 MiB), and selected through adapter:{id,version} and questionSet:{id,version} on the single inference endpoint. Dataset deletion is blocked while training. Interrupted jobs fail on restart. Calibration rows are reported, never fitted. Deleting an adapter immediately revokes inference, including in-flight results. Feature extraction waits for foreground idle and resumes the same job after preemption; phase waiting_for_idle reports this wait.",
        ...(method !== "get" ? { parameters: [
          ...[...path.matchAll(/\{([^}]+)\}/g)].map(m => ({ name: m[1], in: "path", required: true, schema: { type: "string" } })),
          { name: "Idempotency-Key", in: "header", required: true, schema: { type: "string", minLength: 1, maxLength: 128 } },
        ] } : {}),
      } : {}),
      ...(operationId === "createDecisionDataset" ? {
        requestBody: { required: true, content: { "application/x-ndjson": { schema: { type: "string", maxLength: 8388608 } } } },
      } : {}),
      ...(operationId === "provisionContextSource"
        ? {
          requestBody: {
            required: true,
            content: { "text/plain; charset=utf-8": { schema: { type: "string" } } },
          },
        }
        : requestSchema
        ? {
          requestBody: {
            required: true,
            content: { "application/json": { schema: { $ref: `#/components/schemas/${requestSchema}` } } },
          },
        }
        : {}),
      ...(operationId === "createMeshGeneration" ? { parameters: [{ name: "Idempotency-Key", in: "header", required: true, schema: { type: "string", format: "uuid" } }], description: "Durable asynchronous TRELLIS.2 512 job. Same key and body returns the same job; different body is 409. No automatic regeneration after interruption or asset deletion." } : {}),
      ...(operationId === "createVideoGeneration" ? { parameters: [{ name: "Idempotency-Key", in: "header", required: true, schema: { type: "string", format: "uuid" } }], description: "Primary video generation: HyperFlow H3 Flash FL2VA Q4_K_M. Text to 480x480, five seconds, 24fps, four steps. Engine output is automatically encoded directly to balanced WebM: AV1 10-bit CRF24/preset6 and Opus 96kbps/48kHz stereo. New artifacts have mimeType video/webm and encoding settings including conversionSeconds; saved legacy MP4 artifacts keep video/mp4. Use result.mimeType and the content response rather than assuming a file extension. Approximately nine minutes on the verified AI Max+ 395. Returns a durable 202 job; poll statusUrl or follow eventsUrl. Completed means WebM saved and worker shutdown confirmed. Same UUID and request replay the original job; changed request is 409. No automatic regeneration after restart or deletion. Admission is node-exclusive from acceptance through cleanup: other on-demand work or active local-service leases cause 409 on_demand_busy, and new on-demand execution is rejected while video runs. Memory still uses fresh telemetry and the existing safety floor, not a model-size reservation. Failure to confirm shutdown quarantines execution. GET status, cancellation and saved artifacts remain accessible. No reference images or other dimensions/durations yet." } : {}),
      ...(path.startsWith("/v1/videos/") && path.includes("{id}") ? { parameters: [{ name: "id", in: "path", required: true, schema: { type: "string", pattern: "^video_[a-f0-9]{32}$" } }, ...(operationId === "getVideoContent" ? [{ name: "Range", in: "header", schema: { type: "string" } }] : [])] } : {}),
      ...(operationId === "listMeshAssets" ? { parameters: [
        ...["q", "tags", "cursor"].map((name) => ({ name, in: "query", schema: { type: "string" } })),
        { name: "sort", in: "query", schema: { type: "string", enum: ["createdAt", "relevance"], default: "createdAt" } },
        { name: "order", in: "query", schema: { type: "string", enum: ["asc", "desc"], default: "desc" } },
        { name: "limit", in: "query", schema: { type: "integer", minimum: 1, maximum: 100, default: 20 } },
      ] } : {}),
      ...(["getMeshAssetContent", "getMeshAssetSource"].includes(operationId) ? { parameters: [
        { name: "Range", in: "header", schema: { type: "string" } }, { name: "If-Range", in: "header", schema: { type: "string" } }, { name: "If-None-Match", in: "header", schema: { type: "string" } },
      ] } : {}),
      ...(path.startsWith("/v1/3d/") && path.includes("{id}") ? {
        parameters: [
          { name: "id", in: "path", required: true, schema: { type: "string", pattern: path.includes("/generations/") ? "^meshjob_[a-f0-9]{32}$" : "^mesh_[a-f0-9]{32}$" } },
          ...(operationId === "retryMeshGeneration" ? [{ name: "Idempotency-Key", in: "header", required: true, schema: { type: "string", format: "uuid" } }] : []),
          ...(["getMeshAssetContent", "getMeshAssetSource"].includes(operationId) ? [
            { name: "Range", in: "header", schema: { type: "string" } }, { name: "If-Range", in: "header", schema: { type: "string" } }, { name: "If-None-Match", in: "header", schema: { type: "string" } },
          ] : []),
        ],
      } : {}),
      ...(operationId === "importImageArtifact" ? {
        description: "CPU-only static image import, no Provider or GPU acquisition. Exactly one multipart file (JPEG/PNG/WebP), <=16 MiB (16777216 bytes), each edge <=2000px (4,000,000 pixels). Output <=20 MiB. JPEG/PNG: EXIF orientation applied and metadata removed, saved as PNG. WebP: decoded validation and container metadata removal, compressed image payload preserved, no recompression; non-identity EXIF orientation rejected (orient before upload). No resizing. Idempotency-Key UUID is requestId (case normalized); scope is the Control bearer principal. Same key and original file bytes replays, different bytes 409. Poll statusUrl; 202 has Location and Retry-After. Receipts retained 7 days, expired keys return 410 and are never reused. Deleted artifacts replay succeeded/deleted=true without recreation. Failed imports do not rerun with the same key. After confirmed failure use a new UUID only for an intentional retry. Multipart or auth rejection before admission has no receipt; GET 404 means retry the same bytes and key. External URLs/host paths/extra fields rejected; filenames never persisted.",
        parameters: [{ name: "Idempotency-Key", in: "header", required: true, schema: { type: "string", format: "uuid" } }],
        requestBody: { required: true, content: { "multipart/form-data": { schema: { type: "object", additionalProperties: false, required: ["file"], properties: { file: { type: "string", format: "binary", description: "One static JPEG/PNG/WebP, matching part Content-Type, <=16777216 bytes, <=2000px per edge" } } }, encoding: { file: { contentType: "image/jpeg, image/png, image/webp" } } } } },
      } : {}),
      ...(operationId === "getImageImport" ? { description: "Read a durable receipt using the same Control bearer and the upload UUID. Does not start or retry work. 404: no admitted receipt (safe to resend same key/bytes); 410: expired key, do not automatically issue a new key. Failed receipt is HTTP 200 here.", parameters: [{ name: "requestId", in: "path", required: true, schema: { type: "string", format: "uuid" } }] } : {}),
      ...(path.startsWith("/v1/docling/") ? {
        description: "Resident file-only Markdown library; never ensure or renew Docling/OCR/LLM or write SQLite/indexes. Existing GET/PUT contracts are retained. PUT create requires If-None-Match: *; every other mutation requires an exact quoted strong If-Match (428 missing/weak/wildcard/multiple; 412 mismatch). Document PATCH changes path/title, preserving ID and exact Markdown/recovery. POST copy requires client-selected destination ID; copies preserve opaque bytes. Folder ETags cover descendants; folder DELETE requires recursive=true for nonempty trees. Batch move/copy/delete requires a namespace library ETag from GET /library and commits the entire selection atomically; a selected folder includes its descendants. No overwrites, cross-namespace moves, database writes, or independent history. 100 selections, 500 expanded items, 20 MiB copied Markdown+recovery aggregate. Unsupported non-Markdown descendants cause 409 without changes. Linux atomic manifest-directory exchange publishes WikiFiles and folder metadata together; recovery completes cleanup before success. DELETE has no body, returns 200 {id,deleted:true} only after current body/recovery removal and durable readback; 404 not_found when absent, 403 outside allowed namespace. On disconnect/5xx never automatically retry: GET the same ID and inspect current state. A 404 establishes current absence, not a deletion receipt. Reconcile copies by the client ID; descendant IDs are prefix plus first32hex SHA256(ASCII(newRootId + LF + sourceId)). GET /capabilities discovers paths and limits. 20 MiB JSON, 8 MiB each Markdown/recovery, identity encoding only. For PUT unknown outcomes compare contentDigest plus title. No content normalization or link rewriting.",
        parameters: [
          ...(path.includes("{id}") ? [{ name: "id", in: "path", required: true, schema: { type: "string", pattern: path.includes("/folders/") ? "^folder-[a-f0-9]{32}$" : "^wiki-[a-f0-9]{32}$" } }] : []),
          ...(operationId === "writeDoclingDocument" ? [
            { name: "If-Match", in: "header", description: "Required for update; mutually exclusive with If-None-Match", schema: { type: "string", pattern: '^"[a-f0-9]{64}"$' } },
            { name: "If-None-Match", in: "header", description: "Required for create; mutually exclusive with If-Match", schema: { type: "string", const: "*" } },
          ] : []),
          ...(operationId === "createDoclingFolder" ? [{ name: "If-None-Match", in: "header", required: true, schema: { type: "string", const: "*" } }] : []),
          ...(method !== "get" && !["writeDoclingDocument", "createDoclingFolder"].includes(operationId) ? [
            { name: "If-Match", in: "header", required: true, description: operationId === "operateDoclingLibrary" ? "Namespace library ETag from GET /library" : path.includes("/folders/") ? "Folder subtree ETag" : "Document ETag", schema: { type: "string", pattern: '^"[a-f0-9]{64}"$' } },
          ] : []),
          ...(operationId === "deleteDoclingFolder" ? [{ name: "recursive", in: "query", schema: { type: "boolean", default: false }, description: "Required true to delete a folder containing documents or subfolders" }] : []),
          ...(operationId === "getDoclingLibrary" ? [
            { name: "namespace", in: "query", required: true, schema: { type: "string" } },
            { name: "path", in: "query", schema: { type: "string", default: "" }, description: "Exact folder path; empty string means namespace root" },
            { name: "sort", in: "query", schema: { type: "string", enum: ["id-asc", "updated-desc"], default: "id-asc" }, description: "Sort all direct children before pagination. updated-desc sorts persisted updatedAt descending, ties by ID ascending, missing dates last. Discover capabilities.updatedAt=true and librarySort containing updated-desc. Unknown sort is 400 invalid_sort." },
            { name: "limit", in: "query", schema: { type: "integer", minimum: 1, maximum: 100, default: 100 } },
            { name: "cursor", in: "query", schema: { type: "string", pattern: "^(wiki|folder)-[a-f0-9]{32}$" }, description: "Pass nextCursor unchanged with the same namespace, path and sort. In updated-desc mode it anchors the position in the full sorted list, not an ID range. Missing anchor is 400 invalid_cursor. No snapshot across concurrent changes; restart if etag changes." },
          ] : []),
          ...(operationId === "listDoclingDocuments" ? [
            { name: "limit", in: "query", schema: { type: "integer", minimum: 1, maximum: 100, default: 100 } },
            { name: "cursor", in: "query", schema: { type: "string", pattern: "^wiki-[a-f0-9]{32}$" } },
          ] : []),
        ],
      } : {}),
      responses: {
        ...Object.fromEntries(SUCCESS_STATUSES_BY_OPERATION[operationId].map((status) => [status, success])),
        ...(path.startsWith("/v1/docling/") ? Object.fromEntries([
          ["400", "invalid_input, invalid_id, invalid_path, invalid_pagination, invalid_sort, invalid_cursor, body_not_allowed or overlapping_selection"],
          ["401", "unauthorized"], ["403", "service_not_allowed or namespace_not_allowed"],
          ["404", "not_found (new mutations/folders); existing document GET/PUT retains document_not_found"],
          ["409", "path_exists, invalid_destination, folder_not_empty or unsupported_items"],
          ["412", "etag_mismatch"], ["413", "body_too_large, content_too_large or operation_too_large"],
          ["415", "json_required or identity_encoding_required"], ["428", "precondition_required"],
          ["503", "storage_unavailable, save_outcome_unknown, delete_outcome_unknown or operation_outcome_unknown; reconcile current state without automatic mutation replay"],
        ].map(([status, description]) => [status, { description, content: { "application/json": { schema: { $ref: "#/components/schemas/ErrorResponse" } } } }])) : {}),
        ...(operationId === "deleteComputeJob" ? { "204": { description: "Terminal calculation and artifacts deleted" } } : {}),
        ...(operationId === "getReadiness"
          ? { "503": { description: "Not ready", content: successContent } }
          : {}),
        ...(operationId === "getAgentConnectionHealth" || operationId === "getAgentProviderHealth"
          ? { "503": { description: "Semantic provider not ready", content: successContent } }
          : {}),
        ...(operationId === "createAgentConnection"
          ? { "503": { description: "Memory admission refused (resource_exhausted), or connection reached a terminal readiness failure", content: { "application/json": { schema: { oneOf: [{ $ref: "#/components/schemas/ErrorResponse" }, { $ref: "#/components/schemas/AgentConnection" }] } } } } }
          : {}),
        ...(operationId === "createAllocation" ? { "503": {
          description: "resource_exhausted: memory admission refused; reason distinguishes static reservation and live headroom. Retry after capacity changes; no estimated Retry-After.",
          content: { "application/json": { schema: { $ref: "#/components/schemas/ErrorResponse" } } },
        } } : {}),
        ...(operationId === "createImageGeneration" ? Object.fromEntries([
          ["409", "media_variant_busy: another media workload owns capacity"],
          ["503", "resource_exhausted (memory admission; retry after capacity changes), image_model_unavailable, image_generation_failed or worker_stop_failed"],
          ["504", "image_generation_timeout: generation deadline exceeded, cleanup completed"],
        ].map(([status, description]) => [status!, { description, content: { "application/json": { schema: { $ref: "#/components/schemas/ErrorResponse" } } } }])) : {}),
        ...(operationId === "getImageArtifactGeneration" ? {
          "404": { description: "Image artifact not found", content: { "application/json": { schema: { $ref: "#/components/schemas/ErrorResponse" } } } },
          "503": { description: "image_generation_history_unavailable or storage not configured", content: { "application/json": { schema: { $ref: "#/components/schemas/ErrorResponse" } } } },
        } : {}),
        ...(operationId === "getServiceActivity"
          ? {
            "503": {
              description: "Activity tracking unavailable",
              headers: activityHeaders,
              content: {
                "application/json": { schema: { $ref: "#/components/schemas/ErrorResponse" } },
              },
            },
          }
          : {}),
        ...(operationId === "importImageArtifact" ? Object.fromEntries(["400", "413", "415", "422", "503", "507"].map(status => [status, { description: "Rejected before admission (ErrorResponse), or durable failed import receipt", content: { "application/json": { schema: { oneOf: [{ $ref: "#/components/schemas/ErrorResponse" }, { $ref: "#/components/schemas/ImageImportReceipt" }] } } } }])) : {}),
        "4XX": {
          description: "Client error",
          ...(activityNoStoreHeader ? { headers: { "Cache-Control": activityNoStoreHeader } } : {}),
          content: { "application/json": { schema: { $ref: monitoring ? "#/components/schemas/MonitoringError" : "#/components/schemas/ErrorResponse" } } },
        },
        "5XX": {
          description: "Service error",
          ...(activityNoStoreHeader ? { headers: { "Cache-Control": activityNoStoreHeader } } : {}),
          content: { "application/json": { schema: { $ref: monitoring ? "#/components/schemas/MonitoringError" : "#/components/schemas/ErrorResponse" } } },
        },
      },
    };
    if (isOnDemandRequest(method.toUpperCase(), path) || operationId === "createVideoGeneration") {
      const operation = paths[path]![method] as { responses: Record<string, { description: string; content?: unknown; headers?: unknown }> };
      const previous = operation.responses["409"];
      operation.responses["409"] = {
        ...previous,
        description: `${previous?.description ? previous.description + "; " : ""}on_demand_busy: exclusive video execution or another active workload owns the node`,
        headers: { "Retry-After": { schema: { type: "string" }, description: "Retry delay in seconds; do not resubmit an accepted video job" } },
        content: { "application/json": { schema: { $ref: "#/components/schemas/ErrorResponse" } } },
      };
    }
  }
  return paths;
}
