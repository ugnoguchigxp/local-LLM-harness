import { DecisionError } from "./decision-manager";
import { prepareLlamaChatRequest, LlamaChatRequestError } from "@larm/backends";
import { claimUsageRequest, UsageProtectionError } from "./usage-coordinator";
import { AudioObservation } from "./audio-observation";
import { requestObservation } from "./observability";
import { ChatInputError, validateChatImages, chatCompletionRequestSchema, type AgentProviderContextWindow } from "@larm/core";
import { prepareChatInput } from "./chat-input-gateway";
import {
  audioVoiceDiscoverySchema,
  inferenceStatistics,
  inspectEmbeddingResponse,
  inspectOpenAiChatCompletionJson,
  inspectOpenAiTranscriptionJson,
  inspectSystemOneResponse,
  inspectVisualPerceptionResponse,
  inspectImageVectorizationResponse,
  type VisualPerceptionRequest,
  type ImageVectorizationRequest,
  type ImageVectorizationV2Request,
  isOpenAiSpeechMediaType,
  OpenAiChatCompletionSseInspector,
  OpenAiChatCompletionSseNormalizer,
  type RuntimeDefinition,
  type RuntimeProtocol,
  type EmbeddingRequest,
  type EmbeddingSpace,
  type SystemOneRequest,
} from "@larm/core";
import type { ControlEvent } from "./controller";
import {
  ExecutionGate,
  ExecutionGateError,
} from "./execution-gate";
import {
  limitedRequestStream,
  readBodyLimited,
  RequestBodyError,
  withAbort,
} from "./http-body";
import type { MetricsRegistry, RequestTracker } from "./metrics";
import type {
  InferenceAuditCaptureSession,
  InferenceAuditRecorder,
} from "./inference-audit";
import { AllocationLifecycleError } from "./allocation-lifecycle";

export type GatewayFetchRequestInit = RequestInit & {
  /** Bun-specific socket idle timeout. LARM owns the whole-request deadline. */
  timeout?: number | boolean;
};

export type FetchLike = (
  input: string | URL | Request,
  init?: GatewayFetchRequestInit,
) => Promise<Response>;

export type GatewayBinding = {
  endpoint: string;
  runtime: string;
};

export class GatewayRequestPreparationError extends Error {
  constructor(
    readonly status: number,
    readonly code: string,
    message: string,
  ) {
    super(message);
    this.name = "GatewayRequestPreparationError";
  }
}

type Revalidation =
  | { ok: true; binding: GatewayBinding }
  | { ok: false; status: number; body: unknown; headers?: ConstructorParameters<typeof Headers>[0] };

export type GatewayProxyOptions = {
  request: Request;
  allocationId: string;
  protocol: RuntimeProtocol;
  upstreamPath: string;
  runtime: RuntimeDefinition;
  bodyMode: "buffered" | "stream" | "none";
  requestBody?: Uint8Array;
  chatInputWindow?: AgentProviderContextWindow;
  countChatInputOnly?: boolean;
  contextTokens?: number;
  prepareRequestBody?: (body: Uint8Array, signal: AbortSignal) => Promise<Uint8Array>;
  prepareUpstreamHeaders?: (binding: GatewayBinding, requestId: string, signal: AbortSignal, metadata: { promptCacheKey?: string; contextTokens?: number }) => Promise<Headers>;
  maxBodyBytes: number;
  timeoutMs: number;
  bootEpoch: string;
  executionGate: ExecutionGate;
  revalidate: () => Revalidation;
  fetchImpl?: FetchLike;
  speechSocket?: import("./speech-socket").SpeechChannel;
  metrics?: MetricsRegistry;
  requestTracker?: RequestTracker;
  lifecycleSignal?: AbortSignal;
  attemptSignal?: AbortSignal;
  requestId?: string;
  priority?: number;
  exclusiveExecution?: boolean;
  now?: () => number;
  random?: () => string;
  onEvent?: (event: ControlEvent) => void;
  inferenceAuditMode?: "off" | "metadata" | "full-required";
  inferenceAuditRecorder?: InferenceAuditRecorder;
  auditContext?: {
    capability: string;
    route: string;
    runtimeRelease?: string;
    configRevision: string;
    personalState?: {
      subjectDigest: string;
      attemptId: string;
      viewId?: string;
      requestDigest: string;
      sourceDigests: string[];
      dataEpoch: number;
    };
  };
  responseFormat?: "sse";
  validateChatResponse?: boolean;
  validateTranscriptionResponse?: boolean;
  validateSpeechResponse?: boolean;
  validateVoiceCatalogResponse?: boolean;
  validateEmbeddingResponse?: {
    request: EmbeddingRequest;
    space: EmbeddingSpace;
  };
  validateVisualPerceptionResponse?: { request: VisualPerceptionRequest };
  validateImageVectorizationResponse?: { request: ImageVectorizationRequest | ImageVectorizationV2Request };
  validateSystemOneResponse?: { request: SystemOneRequest; transform?: (response: import("@larm/core").SystemOneResponse) => import("@larm/core").SystemOneResponse };
  expectedSpeechFormat?: string;
  expectedModel?: string;
  maxResponseBytes?: number;
  errorFormat?: "larm" | "openai";
  onFinish?: () => void | Promise<void>;
  onTerminal?: (result: { outcome: string; upstreamStatus?: number }) => void | Promise<void>;
  onForwarded?: () => void | Promise<void>;
};

const RESPONSE_HEADERS = [
  "cache-control",
  "content-disposition",
  "content-length",
  "content-type",
  "retry-after",
  "x-audio-sample-format",
  "x-audio-sample-rate",
  "x-voicevox-credit",
];

function jsonResponse(
  body: unknown,
  status: number,
  headers: ConstructorParameters<typeof Headers>[0] = {},
): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "content-type": "application/json; charset=UTF-8",
      ...Object.fromEntries(new Headers(headers)),
    },
  });
}

type UpstreamTransportFailure = "timeout" | "connection_closed" | "aborted" | "unknown";

function errorProperties(error: unknown): { name?: string; code?: string; message?: string; cause?: unknown } {
  if (!error || typeof error !== "object") return {};
  const value = error as { name?: unknown; code?: unknown; message?: unknown; cause?: unknown };
  return {
    ...(typeof value.name === "string" ? { name: value.name } : {}),
    ...(typeof value.code === "string" ? { code: value.code } : {}),
    ...(typeof value.message === "string" ? { message: value.message } : {}),
    ...(value.cause === undefined ? {} : { cause: value.cause }),
  };
}

function classifyUpstreamTransportFailure(error: unknown): UpstreamTransportFailure {
  let current: unknown = error;
  const seen = new Set<unknown>();
  for (let depth = 0; current !== undefined && current !== null && depth < 4; depth += 1) {
    if (seen.has(current)) break;
    seen.add(current);
    const properties = errorProperties(current);
    const name = properties.name?.toLowerCase() ?? "";
    const code = properties.code?.toUpperCase() ?? "";
    const message = properties.message?.toLowerCase() ?? "";
    if (
      name.includes("timeout")
      || code === "ETIMEDOUT"
      || code === "UND_ERR_HEADERS_TIMEOUT"
      || code === "UND_ERR_BODY_TIMEOUT"
      || message.includes("timed out")
      || message.includes("timeout")
    ) {
      return "timeout";
    }
    if (
      code === "CONNECTIONCLOSED"
      || code === "ECONNRESET"
      || code === "ECONNREFUSED"
      || code === "EHOSTUNREACH"
      || code === "ENETUNREACH"
      || code === "EPIPE"
      || message.includes("connection closed")
      || message.includes("socket connection was closed")
    ) {
      return "connection_closed";
    }
    if (name === "aborterror" || code === "ABORT_ERR") return "aborted";
    current = properties.cause;
  }
  return "unknown";
}

export async function proxyGateway(options: GatewayProxyOptions): Promise<Response> {
  const usage = claimUsageRequest(options.request);
  if (usage) {
    const revalidate = options.revalidate;
    options = { ...options, revalidate: () => {
      try { usage.check(); }
      catch (error) {
        if (error instanceof UsageProtectionError) return { ok: false, status: 409, headers: { "retry-after": String(error.retryAfterSeconds) }, body: { error: { code: error.code, message: error.message, ...(options.errorFormat === "openai" ? { type: "invalid_request_error", param: null } : {}) } } };
        throw error;
      }
      return usage.run(revalidate);
    } };
  }
  const observation = requestObservation(options.request);
  const requestId = options.requestId ?? observation?.correlation["larm.request_id"] ?? `req_${(options.random ?? (() => crypto.randomUUID()))()}`;
  observation?.bind(options.runtime.id, options.protocol, requestId);
  observation?.attribute("larm.allocation_id", options.allocationId);
  if (options.auditContext) {
    observation?.attribute("larm.route", options.auditContext.route);
    observation?.attribute("larm.capability", options.auditContext.capability);
    if (options.auditContext.runtimeRelease) observation?.attribute("larm.runtime_release", options.auditContext.runtimeRelease);
  }
  const audioObservation = observation && options.protocol === "openai.audio-speech.v1" ? new AudioObservation() : undefined;
  let firstAudio = false;
  let upstreamStarted: number | undefined;
  let usagePerformed = false;
  const startedAt = options.now?.() ?? performance.now();
  const clientSignal = options.speechSocket?.signal ?? options.request.signal;
  const abort = new AbortController();
  let outcome = "pending";
  let timedOut = false;
  let bodyLimitError: RequestBodyError | undefined;
  let uploadError: unknown;
  let uploadCompletion = Promise.resolve();
  let releaseSlot: (() => void) | undefined;
  let slotAcquiredAt: number | undefined;
  let cancelUpstream: ((reason: unknown) => Promise<void>) | undefined;
  let upstreamStatus: number | undefined;
  let auditSession: InferenceAuditCaptureSession | undefined;
  let auditFinalization: Promise<void> | undefined;
  let auditResponseCaptureFailed = false;
  let auditMetadataStarted = false;
  let finished = false;
  const monitoringStarted = performance.now();
  let monitoringFirstBody = false;
  const monitorBody = () => {
    observation?.bodyReceived();
    if (!monitoringFirstBody) { monitoringFirstBody = true; options.onEvent?.({ name: "gateway_first_body_ms", labels: { runtime: options.runtime.id, request: requestId }, value: performance.now() - monitoringStarted }); }
  };
  const monitorEngine = (value: unknown) => {
    observation?.engine(value);
    const rate = inferenceStatistics(value).decode_tokens_per_second;
    if (rate !== undefined) options.onEvent?.({ name: "gateway_decode_rate", labels: { runtime: options.runtime.id, request: requestId }, value: rate });
  };
  const finishTracked = options.requestTracker?.begin() ?? (() => undefined);
  const abortFromClient = () => {
    outcome = "client_cancelled";
    const reason = clientSignal.reason ?? new Error("client disconnected");
    abort.abort(reason);
    void cancelUpstream?.(reason).catch(() => undefined);
  };
  const abortFromLifecycle = () => {
    outcome = "binding_invalidated";
    const reason = options.lifecycleSignal?.reason ?? new Error("allocation is no longer active");
    abort.abort(reason);
    void cancelUpstream?.(reason).catch(() => undefined);
  };
  const abortFromAttempt = () => {
    outcome = "attempt_cancelled";
    const reason = options.attemptSignal?.reason ?? new Error("generation attempt cancelled");
    abort.abort(reason);
    void cancelUpstream?.(reason).catch(() => undefined);
  };
  let timeout: ReturnType<typeof setTimeout>;
  const finish = () => {
    if (finished) {
      return;
    }
    finished = true;
    clearTimeout(timeout);
    clientSignal.removeEventListener("abort", abortFromClient);
    options.lifecycleSignal?.removeEventListener("abort", abortFromLifecycle);
    options.attemptSignal?.removeEventListener("abort", abortFromAttempt);
    const cleanup = observation?.operation("request_cleanup");
    let cleanupOutcome = "complete";
    const terminalAt = performance.now();
    const used = usagePerformed && bodyLimitError === undefined;
    const releaseExecution = releaseSlot;
    releaseSlot = undefined;
    const releaseObserved = () => {
      try { releaseExecution?.(); }
      finally {
        if (releaseExecution && slotAcquiredAt !== undefined) {
          cleanup?.measure("slot_hold", performance.now() - slotAcquiredAt);
          cleanup?.measure("post_response_slot_hold", performance.now() - terminalAt);
        }
      }
    };
    if (options.onTerminal) {
      void (async () => {
        const terminalEnd = cleanup?.stage("terminal_callback");
        try {
          const terminal = () => options.onTerminal!({ outcome, upstreamStatus });
          await (cleanup ? cleanup.run(terminal) : terminal());
        } catch {
          cleanupOutcome = "terminal_error";
          options.onEvent?.({
            name: "gateway_terminal_callback_failed",
            labels: { request: requestId },
          });
        } finally {
          terminalEnd?.();
          releaseObserved();
        }
        const finishEnd = options.onFinish ? cleanup?.stage("finish_callback") : undefined;
        try {
          const complete = () => options.onFinish?.();
          await (cleanup ? cleanup.run(complete) : complete());
        } catch {
          cleanupOutcome = "finish_error";
          options.onEvent?.({
            name: "gateway_finish_callback_failed",
            labels: { request: requestId },
          });
        } finally {
          finishEnd?.();
          finishTracked();
          usage?.finish(used);
          cleanup?.finish(cleanupOutcome);
        }
      })();
    } else {
      releaseObserved();
      const finishEnd = options.onFinish ? cleanup?.stage("finish_callback") : undefined;
      try {
        const result = options.onFinish ? (cleanup ? cleanup.run(() => options.onFinish!()) : options.onFinish()) : undefined;
        void Promise.resolve(result).catch(() => {
          cleanupOutcome = "finish_error";
          options.onEvent?.({
            name: "gateway_finish_callback_failed",
            labels: { request: requestId },
          });
        }).finally(() => { usage?.finish(used); finishEnd?.(); cleanup?.finish(cleanupOutcome); });
      } catch {
        usage?.finish(used);
        finishEnd?.(); cleanup?.finish("error");
        options.onEvent?.({
          name: "gateway_finish_callback_failed",
          labels: { request: requestId },
        });
      }
      finishTracked();
    }
    const audioSeconds = audioObservation?.durationSeconds();
    if (audioSeconds !== undefined && outcome.startsWith("http_2")) {
      observation?.attribute("larm.audio_seconds", audioSeconds);
      if (upstreamStarted !== undefined) observation?.attribute("larm.upstream_rtf", (performance.now() - upstreamStarted) / (audioSeconds * 1000));
    }
    observation?.finish(outcome);
    options.metrics?.record({
      name: "gateway_duration_seconds",
      labels: { runtime: options.runtime.id, protocol: options.protocol },
      value: Math.max(0, ((options.now?.() ?? performance.now()) - startedAt) / 1_000),
    });
    if (auditMetadataStarted) {
      options.onEvent?.({
        name: "inference_audit_completed",
        labels: { request: requestId, outcome },
      });
    }
    options.onEvent?.({
      name: "gateway_request_completed",
      labels: {
        request: requestId,
        allocation: options.allocationId,
        runtime: options.runtime.id,
        protocol: options.protocol,
        outcome,
      },
    });
  };
  const finalizeAudit = (): Promise<void> => {
    if (auditFinalization) return auditFinalization;
    if (!auditSession) return Promise.resolve();
    const finalOutcome = outcome;
    const finalUpstreamStatus = upstreamStatus;
    const auditEnd = observation?.stage("audit_finalize");
    auditFinalization = auditSession.finalize({
      outcome: finalOutcome,
      upstreamStatus: finalUpstreamStatus,
    }).then(() => {
      options.onEvent?.({
        name: "inference_audit_completed",
        labels: { request: requestId, outcome: finalOutcome },
      });
    }).catch(() => {
      options.onEvent?.({
        name: "inference_audit_capture_failed",
        labels: { request: requestId, phase: "finalize" },
      });
    });
    auditFinalization = auditFinalization.finally(() => auditEnd?.());
    return auditFinalization;
  };
  timeout = setTimeout(() => {
    timedOut = true;
    outcome = "timeout";
    const reason = new Error("gateway timeout");
    abort.abort(reason);
    void cancelUpstream?.(reason).catch(() => undefined);
    void finalizeAudit().finally(finish);
  }, options.timeoutMs);
  timeout.unref?.();
  const failure = async (
    code: string,
    message: string,
    status: number,
    result: string,
    headers?: ConstructorParameters<typeof Headers>[0],
  ): Promise<Response> => {
    outcome = result;
    observation?.attribute("http.response.status_code", status);
    options.metrics?.record({
      name: "gateway_request",
      labels: { runtime: options.runtime.id, protocol: options.protocol, result },
    });
    await finalizeAudit();
    finish();
    const body = options.errorFormat === "openai"
      ? {
        error: {
          message,
          type: status === 429 ? "rate_limit_error" : status >= 500 ? "server_error" : "invalid_request_error",
          param: null,
          code,
        },
      }
      : { error: { code, message } };
    return jsonResponse(body, status, {
      "x-request-id": requestId,
      "x-larm-boot-epoch": options.bootEpoch,
      ...Object.fromEntries(new Headers(headers)),
    });
  };
  const lifecycleFailure = async (): Promise<Response> => {
    const reason = options.lifecycleSignal?.reason;
    if (reason instanceof AllocationLifecycleError) {
      return await failure(
        reason.code,
        reason.message,
        reason.status,
        reason.code,
        {
          "retry-after": String(reason.retryAfterSeconds),
          "x-larm-preemption-reason": reason.code === "foreground_protected" ? "protected-consumer" : "higher-priority-foreground-task",
        },
      );
    }
    const invalidated = options.revalidate();
    if (!invalidated.ok) {
      outcome = "binding_invalidated";
      await finalizeAudit();
      finish();
      return jsonResponse(invalidated.body, invalidated.status, {
        ...Object.fromEntries(new Headers(invalidated.headers)),
        "x-request-id": requestId,
        "x-larm-boot-epoch": options.bootEpoch,
      });
    }
    return await failure(
      "allocation_inactive",
      "allocation is no longer active",
      409,
      "binding_invalidated",
    );
  };

  if (clientSignal.aborted) {
    abortFromClient();
  } else {
    clientSignal.addEventListener("abort", abortFromClient, { once: true });
  }
  if (options.lifecycleSignal?.aborted) {
    abortFromLifecycle();
  } else {
    options.lifecycleSignal?.addEventListener("abort", abortFromLifecycle, { once: true });
  }
  if (options.attemptSignal?.aborted) {
    abortFromAttempt();
  } else {
    options.attemptSignal?.addEventListener("abort", abortFromAttempt, { once: true });
  }
  options.onEvent?.({
    name: "gateway_request_started",
    labels: {
      request: requestId,
      allocation: options.allocationId,
      runtime: options.runtime.id,
      protocol: options.protocol,
    },
  });

  const contextPools = options.protocol === "openai.chat-completions.v1" ? options.runtime.contextPools : undefined;
  const contextTokens = contextPools ? options.contextTokens ?? contextPools.defaultTokens : undefined;
  const contextPool = contextPools?.pools.find(pool => pool.maxTokens === contextTokens);
  if (contextPools && (!contextPool || !options.chatInputWindow || contextTokens! > options.chatInputWindow.maxTokens)) {
    return failure("context_capacity_unavailable", "requested context capacity is not configured", 503, "context_capacity_unavailable");
  }
  if (contextPool && options.chatInputWindow) options = { ...options, chatInputWindow: { ...options.chatInputWindow, maxTokens: contextTokens! } };
  let slotWeight = 1;
  if (contextPool || options.runtime.chatCompatibility) {
    try {
      const body = options.requestBody ?? await readBodyLimited(options.request, options.maxBodyBytes, abort.signal);
      const chat = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(body)) as Record<string, unknown>;
      if (contextPool) {
        const count = chat.n === undefined ? 1 : chat.n;
        if (typeof count !== "number" || !Number.isSafeInteger(count) || count < 1
          || count > Math.min(contextPool.slots, options.runtime.resources.maxConcurrentRequests)) {
          return failure("invalid_request", "completion count exceeds this context pool capacity", 400, "invalid_request");
        }
        slotWeight = count;
      }
      if (options.runtime.chatCompatibility) prepareLlamaChatRequest(body, options.runtime);
      options = { ...options, requestBody: body };
    } catch (error) {
      if (timedOut) return failure("gateway_timeout", "gateway request timed out", 504, "timeout");
      if (options.lifecycleSignal?.aborted) return lifecycleFailure();
      if (error instanceof LlamaChatRequestError || error instanceof RequestBodyError) {
        return failure(error.code, error.message, error.status, error.code);
      }
      return failure("invalid_request", "request body must be valid chat JSON", 400, "invalid_request");
    }
  }
  const queueEnd = observation?.stage("execution_wait");
  const queueState = options.executionGate.snapshot(options.runtime.id);
  observation?.attribute("larm.queue_depth_at_arrival", queueState.queued);
  observation?.attribute("larm.active_at_arrival", queueState.active);
  try {
    releaseSlot = await (options.exclusiveExecution
      ? options.executionGate.acquireExclusive(
        options.runtime.id,
        options.runtime.resources,
        abort.signal,
        options.priority ?? 0,
        () => options.onEvent?.({ name: "gateway_request_queued", labels: { runtime: options.runtime.id, request: requestId } }),
      )
      : contextPool ? options.executionGate.acquirePartition(options.runtime.id, String(contextPool.maxTokens), contextPool.slots,
        options.runtime.resources, abort.signal, options.priority ?? 0, slotWeight,
        () => options.onEvent?.({ name: "gateway_request_queued", labels: { runtime: options.runtime.id, request: requestId } }))
      : options.executionGate.acquire(
        options.runtime.id,
        options.runtime.resources,
        abort.signal,
        options.priority ?? 0,
        () => options.onEvent?.({ name: "gateway_request_queued", labels: { runtime: options.runtime.id, request: requestId } }),
      ));
  } catch (error) {
    queueEnd?.();
    if (timedOut) {
      return failure("gateway_timeout", "gateway request timed out", 504, "timeout");
    }
    if (clientSignal.aborted) {
      return failure("request_cancelled", "client cancelled the request", 400, "client_cancelled");
    }
    if (options.attemptSignal?.aborted) {
      return failure("request_cancelled", "generation attempt was cancelled", 409, "attempt_cancelled");
    }
    if (options.lifecycleSignal?.aborted) {
      return lifecycleFailure();
    }
    if (error instanceof ExecutionGateError) {
      const status = error.code === "draining"
          || error.code === "runtime_quarantined"
          || error.code === "exclusive_execution"
        ? 503
        : 429;
      const headers = error.retryAfterSeconds
        ? { "retry-after": String(error.retryAfterSeconds) }
        : undefined;
      return failure(error.code, error.message, status, error.code, headers);
    }
    return failure("execution_unavailable", "execution slot could not be acquired", 503, "gate_error");
  }

  slotAcquiredAt = observation ? performance.now() : undefined;
  queueEnd?.();
  const readinessEnd = observation?.stage("binding_revalidation");
  const current = options.revalidate();
  readinessEnd?.();
  if (!current.ok) {
    outcome = "binding_invalidated";
    finish();
    return jsonResponse(current.body, current.status, {
      ...Object.fromEntries(new Headers(current.headers)),
      "x-request-id": requestId,
      "x-larm-boot-epoch": options.bootEpoch,
    });
  }
  if (current.binding.runtime !== options.runtime.id) {
    return failure(
      "binding_changed",
      "allocation binding changed while waiting for execution",
      409,
      "binding_changed",
    );
  }

  const prepareEnd = observation?.stage("request_preparation");
  let body: RequestInit["body"];
  let expectedSpeechFormat = options.expectedSpeechFormat;
  try {
    if (options.requestBody) {
      if (options.bodyMode !== "buffered") {
        throw new Error("a prepared request body requires buffered body mode");
      }
      body = options.requestBody;
    } else if (options.bodyMode === "buffered") {
      body = await readBodyLimited(options.request, options.maxBodyBytes, abort.signal);
    } else if (options.bodyMode === "stream") {
      const limited = limitedRequestStream(
        options.request,
        options.maxBodyBytes,
        abort.signal,
        (error) => {
          bodyLimitError = error;
          abort.abort(error);
        },
      );
      body = limited.body;
      uploadCompletion = limited.completion;
      void uploadCompletion.catch(() => undefined);
    }
    if (options.prepareRequestBody) {
      if (options.bodyMode !== "buffered" || !(body instanceof Uint8Array)) {
        throw new GatewayRequestPreparationError(
          400,
          "context_request_invalid",
          "context materialization requires a buffered request body",
        );
      }
      if (options.protocol === "openai.chat-completions.v1") prepareLlamaChatRequest(body, options.runtime);
      const contextEnd = observation?.stage("context_preparation");
      body = await options.prepareRequestBody(body, abort.signal);
      contextEnd?.();
    }
    if (options.protocol === "openai.chat-completions.v1" && body instanceof Uint8Array) {
      const chatFields = JSON.parse(new TextDecoder().decode(body)) as Record<string, unknown>;
      if (!chatCompletionRequestSchema.shape.prompt_cache_key.safeParse(chatFields?.prompt_cache_key).success) {
        throw new ChatInputError(400, "invalid_request");
      }
      if (contextPool && (chatFields.n === undefined ? 1 : chatFields.n) !== slotWeight) {
        throw new GatewayRequestPreparationError(400, "invalid_request", "completion count changed during request preparation");
      }
      body = prepareLlamaChatRequest(body, options.runtime);
      if (options.runtime.chatInput || options.runtime.textInput) {
        if (!options.chatInputWindow) throw new ChatInputError(503, "chat_input_contract_unavailable");
        const chatInputEnd = observation?.stage("chat_input");
        const checked = await withAbort(prepareChatInput({
          body, endpoint: current.binding.endpoint, policy: options.runtime.chatInput, textInput: options.runtime.textInput,
          window: options.chatInputWindow, runtime: options.runtime.id,
          runtimeRelease: options.auditContext?.runtimeRelease,
          configRevision: options.auditContext?.configRevision ?? "unknown",
          bootEpoch: options.bootEpoch, requestId, signal: abort.signal,
          fetchImpl: options.fetchImpl,
        }), abort.signal);
        chatInputEnd?.();
        body = checked.body;
        // Revalidate after preprocessing: an expired/replaced lease cannot forward inference.
        const after = options.revalidate();
        if (!after.ok) {
          outcome = "binding_invalidated";
          finish();
          return jsonResponse(after.body, after.status, { ...Object.fromEntries(new Headers(after.headers)), "x-request-id": requestId, "x-larm-boot-epoch": options.bootEpoch, "cache-control": "no-store" });
        }
        if (after.binding.runtime !== current.binding.runtime || after.binding.endpoint !== current.binding.endpoint) return failure("binding_changed", "allocation binding changed", 409, "binding_changed");
        if (options.countChatInputOnly) {
          usagePerformed = true;
          finish();
          return jsonResponse(checked.count, 200, { "x-request-id": requestId, "x-larm-boot-epoch": options.bootEpoch, "cache-control": "no-store" });
        }
        if (!checked.count.fits) throw new ChatInputError(400, "context_budget_exceeded");
      } else if (options.countChatInputOnly) {
        throw new ChatInputError(503, "chat_token_count_unavailable");
      } else if (!options.runtime.capability.includes("llm.vision")) {
        const untyped = JSON.parse(new TextDecoder().decode(body));
        if (Array.isArray(untyped?.messages)) validateChatImages(untyped, undefined);
      }
    }
    if (
      options.protocol === "openai.audio-speech.v1"
      && expectedSpeechFormat === undefined
      && body instanceof Uint8Array
    ) {
      const speech = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(body)) as unknown;
      if (speech && typeof speech === "object" && !Array.isArray(speech)) {
        const format = (speech as Record<string, unknown>).response_format;
        if (typeof format === "string") expectedSpeechFormat = format;
      }
    }
  } catch (error) {
    if (timedOut) {
      return failure("gateway_timeout", "gateway request timed out", 504, "timeout");
    }
    if (clientSignal.aborted) {
      return failure("request_cancelled", "client cancelled the request", 400, "client_cancelled");
    }
    if (options.attemptSignal?.aborted) {
      return failure("request_cancelled", "generation attempt was cancelled", 409, "attempt_cancelled");
    }
    if (options.lifecycleSignal?.aborted) {
      return lifecycleFailure();
    }
    if (error instanceof LlamaChatRequestError) return failure(error.code, error.message, error.status, error.code);
    if (error instanceof ChatInputError) {
      return failure(error.code, error.message, error.status, error.code);
    }
    if (error instanceof RequestBodyError) {
      return failure(error.code, error.message, error.status, error.code);
    }
    if (error instanceof GatewayRequestPreparationError) {
      return failure(error.code, error.message, error.status, error.code);
    }
    return failure("bad_request", "request body could not be read", 400, "bad_request");
  }

  if (
    options.protocol === "openai.chat-completions.v1"
    && options.inferenceAuditMode === "metadata"
  ) {
    auditMetadataStarted = true;
    options.onEvent?.({
      name: "inference_audit_started",
      labels: { request: requestId, mode: "metadata" },
    });
  }

  if (
    options.protocol === "openai.chat-completions.v1"
    && options.inferenceAuditMode === "full-required"
  ) {
    if (!options.inferenceAuditRecorder || !options.auditContext || !(body instanceof Uint8Array)) {
      options.onEvent?.({
        name: "inference_audit_capture_failed",
        labels: { request: requestId, phase: "begin" },
      });
      return failure(
        "inference_audit_unavailable",
        "required inference audit storage is unavailable",
        503,
        "audit_unavailable",
      );
    }
    const auditBeginEnd = observation?.stage("audit_begin");
    try {
      auditSession = await options.inferenceAuditRecorder.begin({
        requestId,
        allocationId: options.allocationId,
        capability: options.auditContext.capability,
        route: options.auditContext.route,
        runtime: options.runtime.id,
        ...(options.auditContext.runtimeRelease
          ? { runtimeRelease: options.auditContext.runtimeRelease }
          : {}),
        bootEpoch: options.bootEpoch,
        configRevision: options.auditContext.configRevision,
        ...(options.auditContext.personalState
          ? { personalState: options.auditContext.personalState }
          : {}),
        endpoint: current.binding.endpoint,
        requestBody: body,
        signal: abort.signal,
      });
      options.onEvent?.({
        name: "inference_audit_started",
        labels: { request: requestId },
      });
    } catch {
      options.onEvent?.({
        name: "inference_audit_capture_failed",
        labels: { request: requestId, phase: "begin" },
      });
      if (timedOut) {
        return failure("gateway_timeout", "gateway request timed out", 504, "timeout");
      }
      if (clientSignal.aborted) {
        return failure("request_cancelled", "client cancelled the request", 400, "client_cancelled");
      }
      if (options.attemptSignal?.aborted) {
        return failure("request_cancelled", "generation attempt was cancelled", 409, "attempt_cancelled");
      }
      if (options.lifecycleSignal?.aborted) {
        return lifecycleFailure();
      }
      return failure(
        "inference_audit_unavailable",
        "required inference audit storage is unavailable",
        503,
        "audit_unavailable",
      );
    } finally { auditBeginEnd?.(); }
  }

  prepareEnd?.();
  const headers = new Headers({
    // Local runtimes receive plain bodies; consumer-side compression is owned
    // by the HTTP boundary, avoiding decompressed-body/content-length drift.
    "accept-encoding": "identity",
    accept: options.responseFormat === "sse"
      ? "text/event-stream"
      : options.request.headers.get("accept") ?? "application/json",
    "content-type": options.request.headers.get("content-type") ?? "application/json",
    "x-request-id": requestId,
  });
  const forwardPreparationEnd = observation?.stage("forward_preparation");
  const endpoint = current.binding.endpoint.replace(/\/+$/, "");
  const target = `${endpoint}${options.upstreamPath}`;
  let upstream: Response;
  try {
    abort.signal.throwIfAborted();
    if (options.prepareUpstreamHeaders) {
      const chat = options.protocol === "openai.chat-completions.v1" && body instanceof Uint8Array
        ? JSON.parse(new TextDecoder().decode(body)) as { prompt_cache_key?: string | null } : undefined;
      const privateHeaders = await options.prepareUpstreamHeaders(current.binding, requestId, abort.signal,
        { ...(typeof chat?.prompt_cache_key === "string" ? { promptCacheKey: chat.prompt_cache_key } : {}), ...(contextPool ? { contextTokens: contextPool.maxTokens } : {}) });
      for (const [key, value] of privateHeaders) headers.set(key, value);
      abort.signal.throwIfAborted();
      const validated = options.revalidate();
      if (!validated.ok || validated.binding.endpoint !== current.binding.endpoint || validated.binding.runtime !== current.binding.runtime) {
        return failure("connection_invalidated", "provider binding changed during cache preparation", 409, "allocation_invalidated");
      }
    }
    if (contextPool) {
      if (!headers.has("x-larm-cache-key")) return failure("context_capacity_unavailable", "context pool authentication is unavailable", 503, "context_capacity_unavailable");
      headers.set("x-larm-context-tokens", String(contextPool.maxTokens));
    }
    await options.onForwarded?.();
    forwardPreparationEnd?.();
    if (options.speechSocket) {
      if (options.protocol !== "openai.audio-speech.v1" || !options.runtime.speech?.duplex) {
        return failure("unsupported_parameter", "this provider does not accept speech sockets", 400, "invalid_request");
      }
      // Each turn owns its lease and execution slot until the provider's
      // terminal event. Neither the bearer nor the client URL goes upstream.
      await withAbort(options.speechSocket.run(endpoint, abort.signal, () => {
        const live = options.revalidate();
        return live.ok && live.binding.runtime === current.binding.runtime
          && live.binding.endpoint === current.binding.endpoint;
      }), abort.signal);
      usagePerformed = true;
      outcome = "speech_socket_complete";
      finish();
      return new Response(null, { status: 204 });
    }
    const init: GatewayFetchRequestInit & { duplex?: "half" } = {
      method: options.request.method,
      headers,
      body,
      signal: abort.signal,
      redirect: "manual",
      // Bun otherwise applies a five-minute socket-idle timeout. A non-streaming
      // local LLM can legitimately send no response bytes for longer than that.
      // The gateway timer above remains the single whole-request deadline.
      timeout: false,
    };
    if (options.bodyMode === "stream" && body) {
      init.duplex = "half";
    }
    upstreamStarted = performance.now();
    options.onEvent?.({ name: "gateway_request_forwarded", labels: { runtime: options.runtime.id, request: requestId } });
    usagePerformed = true;
    observation?.startUpstream(headers);
    const headersEnd = observation?.stage("upstream_headers");
    const response = await withAbort((options.fetchImpl ?? fetch)(target, init), abort.signal);
    headersEnd?.();
    const uploadEnd = observation?.stage("upload_completion");
    try {
      await withAbort(uploadCompletion, abort.signal);
    } catch (error) {
      uploadError = error;
      await response.body?.cancel(error).catch(() => undefined);
      throw error;
    } finally { uploadEnd?.(); }
    upstream = response;
  } catch (error) {
    if (bodyLimitError) {
      return failure(bodyLimitError.code, bodyLimitError.message, bodyLimitError.status, bodyLimitError.code);
    }
    if (timedOut) {
      return failure("gateway_timeout", "upstream request timed out", 504, "timeout");
    }
    if (clientSignal.aborted) {
      return failure("request_cancelled", "client cancelled the request", 400, "client_cancelled");
    }
    if (options.attemptSignal?.aborted) {
      return failure("request_cancelled", "generation attempt was cancelled", 409, "attempt_cancelled");
    }
    if (options.lifecycleSignal?.aborted) {
      return lifecycleFailure();
    }
    if (uploadError) {
      return failure(
        "request_upload_incomplete",
        "upstream did not consume the complete request body",
        502,
        "upload_incomplete",
      );
    }
    const transportFailure = classifyUpstreamTransportFailure(error);
    const failureEvent: ControlEvent = {
      name: "gateway_upstream_fetch_failed",
      labels: {
        request: requestId,
        runtime: options.runtime.id,
        protocol: options.protocol,
        reason: transportFailure,
      },
    };
    options.metrics?.record(failureEvent);
    options.onEvent?.(failureEvent);
    if (transportFailure === "timeout") {
      return failure(
        "upstream_transport_timeout",
        "upstream transport timed out",
        504,
        "upstream_timeout",
      );
    }
    return failure("upstream_unavailable", "upstream request failed", 502, "upstream_error");
  }

  const bodyEnd = observation?.stage("upstream_body");
  const readUpstreamBody = async (limit: number) => {
    try {
      return await readBodyLimited(upstream as unknown as Request, limit, abort.signal, observation || options.onEvent ? monitorBody : undefined);
    } finally { bodyEnd?.(); observation?.endUpstream(); }
  };
  upstreamStatus = upstream.status;
  if (upstream.status >= 400 && upstream.status < 500) usagePerformed = false;
  observation?.attribute("http.response.status_code", upstream.status);
  options.metrics?.record({
    name: "gateway_ttfb_seconds",
    labels: {
      runtime: options.runtime.id,
      protocol: options.protocol,
      status: String(upstream.status),
    },
    value: ((options.now?.() ?? performance.now()) - startedAt) / 1_000,
  });
  if (upstream.status >= 300 && upstream.status < 400) {
    await upstream.body?.cancel(new Error("upstream redirect is forbidden")).catch(() => undefined);
    return failure(
      "upstream_redirect_forbidden",
      "upstream redirects are not allowed",
      502,
      "upstream_protocol_error",
    );
  }
  if (
    options.responseFormat === "sse"
    && upstream.ok
    && upstream.headers.get("content-type")?.split(";", 1)[0]?.trim().toLowerCase()
      !== "text/event-stream"
  ) {
    await upstream.body?.cancel(new Error("upstream did not return an SSE response")).catch(() => undefined);
    return failure(
      "upstream_response_format_mismatch",
      "upstream did not return text/event-stream for a streaming chat request",
      502,
      "upstream_protocol_error",
    );
  }
  if (
    options.validateSpeechResponse
    && options.protocol === "openai.audio-speech.v1"
    && upstream.ok
    && !isOpenAiSpeechMediaType(
      upstream.headers.get("content-type") ?? "",
      expectedSpeechFormat,
    )
  ) {
    await upstream.body?.cancel(new Error("upstream returned the wrong audio format")).catch(() => undefined);
    return failure(
      "upstream_response_format_mismatch",
      "upstream speech response media type does not match response_format",
      502,
      "upstream_protocol_error",
    );
  }
  outcome = `http_${upstream.status}`;
  options.metrics?.record({
    name: "gateway_request",
    labels: {
      runtime: options.runtime.id,
      protocol: options.protocol,
      status: String(upstream.status),
    },
  });

  const responseHeaders = new Headers({
    "x-request-id": requestId,
    "x-larm-boot-epoch": options.bootEpoch,
  });
  for (const name of RESPONSE_HEADERS) {
    const value = upstream.headers.get(name);
    if (value !== null) {
      responseHeaders.set(name, value);
    }
  }
  if (
    options.validateSpeechResponse
    && options.protocol === "openai.audio-speech.v1"
    && upstream.ok
    && expectedSpeechFormat?.toLowerCase() === "pcm"
  ) {
    responseHeaders.set("content-type", "audio/pcm;rate=24000;channels=1;format=s16le");
    responseHeaders.set("x-audio-sample-rate", "24000");
    responseHeaders.set("x-audio-sample-format", "s16le");
  }
  if (!responseHeaders.has("content-type")) {
    responseHeaders.set("content-type", "application/json");
  }
  if (options.responseFormat === "sse" && upstream.ok) {
    // The consumer transport applies compression before forbidding further
    // transformations by downstream proxies.
    responseHeaders.set("cache-control", "no-cache");
    responseHeaders.set("x-accel-buffering", "no");
  }
  if (
    options.validateVoiceCatalogResponse
    && options.protocol === "openai.audio-speech.v1"
    && upstream.ok
  ) {
    if (
      upstream.headers.get("content-type")?.split(";", 1)[0]?.trim().toLowerCase()
      !== "application/json"
    ) {
      await upstream.body?.cancel(new Error("upstream did not return JSON")).catch(() => undefined);
      return failure(
        "upstream_response_format_mismatch",
        "upstream did not return application/json for voice discovery",
        502,
        "upstream_protocol_error",
      );
    }
    let responseBody: Uint8Array;
    let parsed: unknown;
    try {
      responseBody = await readUpstreamBody(options.maxResponseBytes ?? 4 * 1024 * 1024);
      parsed = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(responseBody)) as unknown;
    } catch {
      return failure(
        "upstream_response_invalid",
        "upstream returned an invalid or oversized voice catalog",
        502,
        "upstream_protocol_error",
      );
    }
    if (!audioVoiceDiscoverySchema.safeParse(parsed).success) {
      return failure(
        "upstream_response_invalid",
        "upstream voice catalog does not match the public contract",
        502,
        "upstream_protocol_error",
      );
    }
    await finalizeAudit();
    finish();
    return new Response(responseBody, { status: upstream.status, headers: responseHeaders });
  }
  if (
    options.validateEmbeddingResponse
    && options.protocol === "larm.embedding.v1"
    && upstream.ok
  ) {
    if (
      upstream.headers.get("content-type")?.split(";", 1)[0]?.trim().toLowerCase()
      !== "application/json"
    ) {
      await upstream.body?.cancel(new Error("upstream did not return JSON")).catch(() => undefined);
      return failure(
        "upstream_response_format_mismatch",
        "upstream did not return application/json for an embedding request",
        502,
        "upstream_protocol_error",
      );
    }
    let responseBody: Uint8Array;
    let parsed: unknown;
    try {
      responseBody = await readUpstreamBody(options.maxResponseBytes ?? 2 * 1024 * 1024);
      parsed = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(responseBody)) as unknown;
    } catch {
      return failure(
        "upstream_response_invalid",
        "upstream returned an invalid or oversized embedding response",
        502,
        "upstream_protocol_error",
      );
    }
    const inspected = inspectEmbeddingResponse({
      value: parsed,
      request: options.validateEmbeddingResponse.request,
      space: options.validateEmbeddingResponse.space,
    });
    if (!inspected.ok) {
      return failure(
        "upstream_response_invalid",
        `upstream embedding response failed ${inspected.reason}`,
        502,
        "upstream_protocol_error",
      );
    }
    options.onEvent?.({
      name: "gateway_embedding_verified",
      labels: {
        request: requestId,
        runtime: options.runtime.id,
        modelRevision: options.validateEmbeddingResponse.space.model.revision,
        dimension: String(options.validateEmbeddingResponse.space.dimension),
        inputType: options.validateEmbeddingResponse.request.type,
      },
    });
    await finalizeAudit();
    finish();
    return new Response(responseBody, { status: upstream.status, headers: responseHeaders });
  }
  if (options.validateVisualPerceptionResponse && options.protocol === "larm.visual-perception.v1" && upstream.ok) {
    if (upstream.headers.get("content-type")?.split(";", 1)[0]?.trim().toLowerCase() !== "application/json") {
      await upstream.body?.cancel().catch(() => undefined);
      return failure("upstream_response_format_mismatch", "visual perception provider did not return JSON", 502, "upstream_protocol_error");
    }
    let responseBody: Uint8Array;
    let parsed: unknown;
    try {
      responseBody = await readUpstreamBody(8 * 1024 * 1024);
      parsed = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(responseBody)) as unknown;
    } catch {
      return failure("upstream_response_invalid", "invalid or oversized visual perception response", 502, "upstream_protocol_error");
    }
    if (!inspectVisualPerceptionResponse(parsed, options.validateVisualPerceptionResponse.request).ok) {
      return failure("upstream_response_invalid", "visual perception response does not match the request", 502, "upstream_protocol_error");
    }
    await finalizeAudit();
    finish();
    return new Response(responseBody, { status: upstream.status, headers: responseHeaders });
  }
  if (options.validateImageVectorizationResponse && (options.protocol === "larm.image-vectorization.v1" || options.protocol === "larm.image-vectorization.v2") && upstream.ok) {
    if (upstream.headers.get("content-type")?.split(";", 1)[0]?.trim().toLowerCase() !== "application/json") {
      await upstream.body?.cancel().catch(() => undefined);
      return failure("upstream_response_format_mismatch", "image vectorization provider did not return JSON", 502, "upstream_protocol_error");
    }
    let responseBody: Uint8Array;
    let parsed: unknown;
    try {
      responseBody = await readUpstreamBody(8 * 1024 * 1024);
      parsed = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(responseBody)) as unknown;
    } catch {
      return failure("upstream_response_invalid", "invalid or oversized image vectorization response", 502, "upstream_protocol_error");
    }
    if (!inspectImageVectorizationResponse(parsed, options.validateImageVectorizationResponse.request, options.protocol).ok) {
      return failure("upstream_response_invalid", "image vectorization response does not match the request", 502, "upstream_protocol_error");
    }
    await finalizeAudit();
    finish();
    return new Response(responseBody, { status: upstream.status, headers: responseHeaders });
  }
  if (options.validateSystemOneResponse && options.protocol === "larm.system-one.v1" && upstream.ok) {
    if (upstream.headers.get("content-type")?.split(";", 1)[0]?.trim().toLowerCase() !== "application/json") {
      await upstream.body?.cancel(new Error("upstream did not return JSON")).catch(() => undefined);
      return failure("upstream_response_format_mismatch", "upstream did not return application/json for a System One request", 502, "upstream_protocol_error");
    }
    let responseBody: Uint8Array;
    let parsed: unknown;
    try {
      responseBody = await readUpstreamBody(options.maxResponseBytes ?? 2 * 1024 * 1024);
      parsed = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(responseBody)) as unknown;
    } catch {
      return failure("upstream_response_invalid", "upstream returned an invalid or oversized System One response", 502, "upstream_protocol_error");
    }
    const inspected = inspectSystemOneResponse({ value: parsed, request: options.validateSystemOneResponse.request });
    if (!inspected.ok) {
      return failure("upstream_response_invalid", `upstream System One response failed ${inspected.reason}`, 502, "upstream_protocol_error");
    }
    if (options.validateSystemOneResponse.transform) {
      try {
        const transformed = options.validateSystemOneResponse.transform(inspected.response);
        responseBody = new TextEncoder().encode(JSON.stringify(transformed));
        responseHeaders.delete("content-length");
      } catch (error) {
        if (error instanceof DecisionError) return failure(error.code, error.code, error.status, "decision_adapter_rejected");
        return failure("decision_adapter_failed", "decision adapter failed", 502, "upstream_protocol_error");
      }
    }
    await finalizeAudit();
    finish();
    return new Response(responseBody, { status: upstream.status, headers: responseHeaders });
  }
  if (
    options.validateChatResponse
    && options.protocol === "openai.chat-completions.v1"
    && options.responseFormat !== "sse"
    && upstream.ok
  ) {
    if (
      upstream.headers.get("content-type")?.split(";", 1)[0]?.trim().toLowerCase()
      !== "application/json"
    ) {
      await upstream.body?.cancel(new Error("upstream did not return JSON")).catch(() => undefined);
      return failure(
        "upstream_response_format_mismatch",
        "upstream did not return application/json for a non-streaming chat request",
        502,
        "upstream_protocol_error",
      );
    }
    let responseBody: Uint8Array;
    let parsed: unknown;
    try {
      responseBody = await readUpstreamBody(options.maxResponseBytes ?? 16 * 1024 * 1024);
      parsed = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(responseBody)) as unknown;
    } catch {
      return failure(
        "upstream_response_invalid",
        "upstream returned an invalid or oversized chat completion",
        502,
        "upstream_protocol_error",
      );
    }
    monitorEngine(parsed);
    const inspected = inspectOpenAiChatCompletionJson(parsed);
    if (!inspected.ok) {
      return failure(
        "upstream_response_invalid",
        "upstream returned a chat completion that does not match the public contract",
        502,
        "upstream_protocol_error",
      );
    }
    if (options.expectedModel !== undefined) {
      (parsed as Record<string, unknown>).model = options.expectedModel;
      responseBody = new TextEncoder().encode(JSON.stringify(parsed));
      responseHeaders.set("content-length", String(responseBody.byteLength));
    }
    if (auditSession && !auditResponseCaptureFailed) {
      try {
        auditSession.captureResponse(responseBody);
      } catch {
        auditResponseCaptureFailed = true;
        try {
          auditSession.markResponseCaptureFailed?.();
        } catch {
          // Finalization remains isolated; response validation must not expose audit failures.
        }
        options.onEvent?.({
          name: "inference_audit_capture_failed",
          labels: { request: requestId, phase: "response" },
        });
      }
    }
    options.onEvent?.({
      name: "gateway_json_terminal_verified",
      labels: { request: requestId, runtime: options.runtime.id },
    });
    await finalizeAudit();
    finish();
    return new Response(responseBody, { status: upstream.status, headers: responseHeaders });
  }
  if (
    options.validateTranscriptionResponse
    && options.protocol === "openai.audio-transcriptions.v1"
    && upstream.ok
  ) {
    if (
      upstream.headers.get("content-type")?.split(";", 1)[0]?.trim().toLowerCase()
      !== "application/json"
    ) {
      await upstream.body?.cancel(new Error("upstream did not return JSON")).catch(() => undefined);
      return failure(
        "upstream_response_format_mismatch",
        "upstream did not return application/json for a transcription request",
        502,
        "upstream_protocol_error",
      );
    }
    let responseBody: Uint8Array;
    let parsed: unknown;
    try {
      responseBody = await readUpstreamBody(options.maxResponseBytes ?? 4 * 1024 * 1024);
      parsed = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(responseBody)) as unknown;
    } catch {
      return failure(
        "upstream_response_invalid",
        "upstream returned an invalid or oversized transcription",
        502,
        "upstream_protocol_error",
      );
    }
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      const transcription = parsed as Record<string, unknown>;
      if (
        transcription.language === null
        || (typeof transcription.language === "string" && transcription.language.trim().length === 0)
      ) {
        delete transcription.language;
        responseBody = new TextEncoder().encode(JSON.stringify(transcription));
        responseHeaders.set("content-length", String(responseBody.byteLength));
      }
    }
    const inputSeconds = (parsed as { duration?: unknown } | null)?.duration;
    if (typeof inputSeconds === "number" && Number.isFinite(inputSeconds) && inputSeconds > 0) {
      observation?.attribute("larm.audio_input_seconds", inputSeconds);
      if (upstreamStarted !== undefined) observation?.attribute("larm.upstream_rtf", (performance.now() - upstreamStarted) / (inputSeconds * 1000));
    }
    if (!inspectOpenAiTranscriptionJson(parsed).ok) {
      return failure(
        "upstream_response_invalid",
        "upstream transcription does not match the public contract",
        502,
        "upstream_protocol_error",
      );
    }
    options.onEvent?.({
      name: "gateway_json_terminal_verified",
      labels: { request: requestId, runtime: options.runtime.id },
    });
    await finalizeAudit();
    finish();
    return new Response(responseBody, { status: upstream.status, headers: responseHeaders });
  }
  if (!upstream.body) {
    bodyEnd?.(); observation?.endUpstream();
    await finalizeAudit();
    finish();
    return new Response(null, { status: upstream.status, headers: responseHeaders });
  }

  const statisticsChunks: Uint8Array[] | undefined = (observation || options.onEvent)
    && options.protocol === "openai.chat-completions.v1" && options.responseFormat !== "sse"
    && upstream.ok && responseHeaders.get("content-type")?.startsWith("application/json") ? [] : undefined;
  let statisticsBytes = 0;
  let statisticsOverflow = false;
  const reader = upstream.body.getReader();
  const sseInspector = options.responseFormat === "sse" && upstream.ok
    ? new OpenAiChatCompletionSseInspector(observation || options.onEvent ? monitorEngine : undefined)
    : undefined;
  const sseNormalizer = sseInspector && options.expectedModel !== undefined
    ? new OpenAiChatCompletionSseNormalizer(options.expectedModel)
    : undefined;
  if (sseNormalizer) responseHeaders.delete("content-length");
  let firstMeaningfulOutputObserved = false;
  let lastEnqueuedAt: number | undefined;
  const failStreamProtocol = async (
    controller: ReadableStreamDefaultController<Uint8Array>,
    reason: string,
  ): Promise<void> => {
    outcome = `stream_protocol_${reason}`;
    options.metrics?.record({
      name: "gateway_stream_protocol_error",
      labels: { runtime: options.runtime.id, reason },
    });
    options.onEvent?.({
      name: "gateway_stream_protocol_error",
      labels: { request: requestId, runtime: options.runtime.id, reason },
    });
    const error = new Error(`upstream SSE contract failed: ${reason}`);
    await reader.cancel(error).catch(() => undefined);
    await finalizeAudit();
    finish();
    controller.error(error);
  };
  const enqueueSseOutput = async (
    controller: ReadableStreamDefaultController<Uint8Array>,
    output: Uint8Array[],
  ): Promise<boolean> => {
    for (const bytes of output) {
      const progress = sseInspector?.push(bytes);
      if (progress && !progress.ok) {
        await failStreamProtocol(controller, progress.reason);
        return false;
      }
      if (progress?.ok && progress.deltas > 0 && !firstMeaningfulOutputObserved) {
        firstMeaningfulOutputObserved = true;
        observation?.measure("first_token", performance.now() - observation.started);
        const elapsed = Math.max(0, ((options.now?.() ?? performance.now()) - startedAt) / 1_000);
        options.metrics?.record({
          name: "gateway_first_meaningful_output_seconds",
          labels: { runtime: options.runtime.id, protocol: options.protocol },
          value: elapsed,
        });
        options.onEvent?.({
          name: "gateway_first_meaningful_output",
          labels: { request: requestId, runtime: options.runtime.id },
          value: elapsed,
        });
      }
      if (auditSession && !auditResponseCaptureFailed) {
        try {
          auditSession.captureResponse(bytes);
        } catch {
          auditResponseCaptureFailed = true;
          try {
            auditSession.markResponseCaptureFailed?.();
          } catch {
            // Finalization is already isolated; the client stream must continue.
          }
          options.onEvent?.({
            name: "inference_audit_capture_failed",
            labels: { request: requestId, phase: "response" },
          });
        }
      }
      controller.enqueue(bytes);
      if (observation) lastEnqueuedAt = performance.now();
    }
    return true;
  };
  let streamController: ReadableStreamDefaultController<Uint8Array> | undefined;
  cancelUpstream = async (reason) => {
    await reader.cancel(reason).catch(() => undefined);
    await finalizeAudit();
    finish();
    try { streamController?.error(reason); } catch { /* The stream may already be terminal. */ }
  };
  const stream = new ReadableStream<Uint8Array>({
    start(controller) { streamController = controller; },
    async pull(controller) {
      if (lastEnqueuedAt !== undefined) { observation?.measure("downstream_pull_gap", performance.now() - lastEnqueuedAt); lastEnqueuedAt = undefined; }
      try {
        abort.signal.throwIfAborted();
        const chunk = await withAbort(reader.read(), abort.signal);
        abort.signal.throwIfAborted();
        if (chunk.done) {
          bodyEnd?.(); observation?.endUpstream();
          if (statisticsChunks && !statisticsOverflow) {
            try {
              const bytes = new Uint8Array(statisticsBytes);
              let offset = 0;
              for (const chunk of statisticsChunks) { bytes.set(chunk, offset); offset += chunk.byteLength; }
              monitorEngine(JSON.parse(new TextDecoder().decode(bytes)));
            } catch { /* Optional statistics never validate or reject the legacy response. */ }
            statisticsChunks.length = 0;
          }
          if (sseNormalizer) {
            const normalized = sseNormalizer.finish();
            if (!normalized.ok) {
              await failStreamProtocol(controller, normalized.reason);
              return;
            }
            if (!await enqueueSseOutput(controller, normalized.output)) return;
          }
          const inspected = sseInspector?.finish();
          if (inspected && !inspected.ok) {
            await failStreamProtocol(controller, inspected.reason);
            return;
          }
          if (inspected?.ok) {
            if (options.expectedModel !== undefined && inspected.model !== options.expectedModel) {
              await failStreamProtocol(controller, "model_mismatch");
              return;
            }
            options.onEvent?.({
              name: "gateway_stream_terminal_verified",
              labels: { request: requestId, runtime: options.runtime.id },
            });
          }
          await finalizeAudit();
          finish();
          controller.close();
          return;
        }
        monitorBody();
        const received = observation ? performance.now() : undefined;
        if (statisticsChunks && !statisticsOverflow) {
          statisticsBytes += chunk.value.byteLength;
          if (statisticsBytes > 65536) { statisticsOverflow = true; statisticsChunks.length = 0; }
          else statisticsChunks.push(chunk.value.slice());
        }
        if (audioObservation?.push(chunk.value) && !firstAudio) {
          firstAudio = true;
          observation?.measure("first_playable_audio", performance.now() - upstreamStarted!);
        }
        const normalized = sseNormalizer?.push(chunk.value);
        if (normalized && !normalized.ok) {
          await failStreamProtocol(controller, normalized.reason);
          return;
        }
        const output = normalized?.output ?? [chunk.value];
        if (!await enqueueSseOutput(controller, output)) return;
        if (received !== undefined) observation?.relayed(received);
      } catch (error) {
        if (
          !timedOut
          && !clientSignal.aborted
          && !options.lifecycleSignal?.aborted
          && !options.attemptSignal?.aborted
        ) {
          outcome = "stream_error";
        }
        await reader.cancel(error).catch(() => undefined);
        await finalizeAudit();
        finish();
        controller.error(error);
      }
    },
    async cancel(reason) {
      if (!abort.signal.aborted) outcome = "client_cancelled";
      abort.abort(reason);
      try {
        await reader.cancel(reason);
      } finally {
        await finalizeAudit();
        finish();
      }
    },
  });
  if (abort.signal.aborted) void cancelUpstream(abort.signal.reason).catch(() => undefined);
  return new Response(stream, { status: upstream.status, headers: responseHeaders });
}
