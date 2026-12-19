import { createHash } from "node:crypto";
import {
  getRuntime,
  inspectEmbeddingResponse,
  inspectOpenAiChatCompletionJson,
  inspectOpenAiChatCompletionSse,
  inspectSystemOneResponse,
  inspectVisualPerceptionResponse,
  inspectImageVectorizationResponse,
  visualPerceptionProbe,
  imageVectorizationProbe,
  type EmbeddingRequest,
  type AgentProviderHealth,
  type AgentProviderProfile,
  type Registry,
  type SystemOneRequest,
  isRouterModel,
  RURI_CONTEXT_MODEL,
  systemOneApiInfo,
} from "@larm/core";
import type { ControlPlane } from "./controller";
import type { ExecutionGate } from "./execution-gate";
import type { FetchLike } from "./gateway";
import { withAbort } from "./http-body";

export type SemanticProbeInput = {
  allocationId: string;
  provider: AgentProviderProfile;
};

type CachedProbe = {
  health: AgentProviderHealth;
  expiresAt: number;
  successful: boolean;
};

const JSON_LIMIT = 65_536;

type ProbeFormat = "json" | "sse" | "default" | "query" | "passage";

function systemOneProbe(model: string, capability: string): SystemOneRequest {
  if (model === RURI_CONTEXT_MODEL) return systemOneApiInfo(model)!.requestExample as SystemOneRequest;
  if (isRouterModel(model)) {
    return { model, state: { text: "明日の天気を教えてください。", previous_user: "", previous_agent: "" }, questions: { route: {
      type: "choice", instructions: "利用者の発言をどこへ渡すか選んでください",
      criteria: { "conversation.respond": "雑談や気持ちに返事する", "weather.forecast": "今日・明日・明後日の天気を調べる" },
    } } };
  }
  if (model === "in" || model === "ruri-v3-30m-user-intent-v1") {
    return { model, state: { text: "明日の天気を調べてください。", previous_agent: null }, questions: { intent: {
      type: "choice", instructions: "最新のユーザー発言の意図を分類してください",
      criteria: { request: "依頼", chat: "会話", followup: "作業への返答", noise: "雑音", incomplete: "発話途中" },
    } } };
  }
  if (capability === "decision.general") {
    return { model, state: { approved: true }, questions: { approved: { type: "noul", instructions: "Is approved true?" } } };
  }
  if (capability === "decision.game") {
    return { model, state: { player_x: 1, target_x: 3 }, questions: { action: {
      type: "choice", instructions: "Move toward target_x. Right increases x; left decreases x.",
      criteria: { left: "Move left", right: "Move right", wait: "Do not move" },
    } } };
  }
  return {
    model,
    state: { response: "設定画面を開いてください。" },
    questions: {
      emotion: {
        type: "choice",
        instructions: "現在の回答をアシスタント自身が話す表情と声色を選んでください",
        criteria: {
          none: "通常。事実・操作手順の説明",
          warmth: "親しみ。挨拶・感謝・温かい声かけ",
          joy: "喜び。達成や良い知らせを一緒に喜ぶ",
          empathy: "寄り添い。穏やかな気遣い・安心",
          curiosity: "興味。相手の話の続きを知りたい",
          surprise: "驚き。予想外の出来事への反応",
        },
      },
    },
  };
}

type EmbeddingCapacity = NonNullable<AgentProviderHealth["capacity"]>;

function cancelResponseBody(response: Response, reason: string): void {
  void response.body?.cancel(new Error(reason)).catch(() => undefined);
}

function digest(value: unknown): string {
  return createHash("sha256").update(JSON.stringify(value)).digest("hex");
}

async function responseBytes(
  response: Response,
  limit: number,
  signal: AbortSignal,
): Promise<Uint8Array> {
  const length = Number(response.headers.get("content-length"));
  if (Number.isFinite(length) && length > limit) {
    cancelResponseBody(response, "response_too_large");
    throw new Error("response_too_large");
  }
  if (!response.body) return new Uint8Array();
  const reader = response.body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  try {
    while (true) {
      const next = await withAbort(reader.read(), signal);
      if (next.done) break;
      total += next.value.byteLength;
      if (total > limit) throw new Error("response_too_large");
      chunks.push(next.value);
    }
  } catch (error) {
    await reader.cancel(error).catch(() => undefined);
    throw error;
  } finally {
    reader.releaseLock();
  }
  const result = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    result.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return result;
}

function silenceWav(): Uint8Array {
  const dataBytes = 8_000;
  const buffer = new ArrayBuffer(44 + dataBytes);
  const bytes = new Uint8Array(buffer);
  const view = new DataView(buffer);
  const text = (offset: number, value: string) => {
    for (let index = 0; index < value.length; index += 1) bytes[offset + index] = value.charCodeAt(index);
  };
  text(0, "RIFF");
  view.setUint32(4, 36 + dataBytes, true);
  text(8, "WAVE");
  text(12, "fmt ");
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, 16_000, true);
  view.setUint32(28, 32_000, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  text(36, "data");
  view.setUint32(40, dataBytes, true);
  return bytes;
}

function validTranscription(value: unknown): boolean {
  return typeof value === "object" && value !== null && !Array.isArray(value)
    && typeof (value as Record<string, unknown>).text === "string"
    && ((value as Record<string, unknown>).text as string).length <= 4_096;
}

function mediaType(response: Response): string | undefined {
  return response.headers.get("content-type")?.split(";", 1)[0]?.trim().toLowerCase();
}

function rejectResponseBody(response: Response, reason: string): false {
  cancelResponseBody(response, reason);
  return false;
}

export class SemanticReadiness {
  private readonly cache = new Map<string, CachedProbe>();
  private readonly inFlight = new Map<string, Promise<AgentProviderHealth>>();

  constructor(private readonly options: {
    control: ControlPlane;
    getRegistry: () => Registry;
    executionGate: ExecutionGate;
    timeoutMs: number;
    promptRetentionKey?: string;
    fetchImpl?: FetchLike;
    now?: () => number;
  }) {}

  peek(input: SemanticProbeInput): AgentProviderHealth | undefined {
    const resolved = this.resolve(input);
    if (!resolved.ok) return undefined;
    const cached = this.cache.get(resolved.key);
    if (!cached || cached.expiresAt <= this.now()) return undefined;
    return this.withExecutionCapacity(
      { ...cached.health, probe: cached.health.probe ? { ...cached.health.probe, cached: true } : undefined },
      resolved.runtime!,
    );
  }

  async check(input: SemanticProbeInput): Promise<AgentProviderHealth> {
    const resolved = this.resolve(input);
    if (!resolved.ok) return resolved.health;
    const cached = this.cache.get(resolved.key);
    if (cached && cached.expiresAt > this.now()) {
      if (resolved.busy && cached.successful) {
        return this.withExecutionCapacity({
          ...cached.health,
          acceptingRequests: false,
          probe: cached.health.probe ? { ...cached.health.probe, cached: true } : undefined,
        }, resolved.runtime!);
      }
      if (resolved.busy) {
        return this.failure(input.provider, "provider_busy");
      }
      return this.withExecutionCapacity({
        ...cached.health,
        probe: cached.health.probe ? { ...cached.health.probe, cached: true } : undefined,
      }, resolved.runtime!);
    }
    if (resolved.busy) {
      return this.remember(resolved.key, this.failure(input.provider, "provider_busy"), false);
    }
    const pending = this.inFlight.get(resolved.key);
    if (pending) return await pending;
    const task = this.probe(input, resolved).finally(() => this.inFlight.delete(resolved.key));
    this.inFlight.set(resolved.key, task);
    return await task;
  }

  private resolve(input: SemanticProbeInput):
    | { ok: true; key: string; endpoint: string; runtime: ReturnType<typeof getRuntime>; release?: string; busy: boolean }
    | { ok: false; health: AgentProviderHealth } {
    const result = this.options.control.resolveAllocation(input.allocationId, input.provider.capability);
    if (result.status !== 200) {
      const error = result.body as { error?: { code?: string } };
      const reason = error.error?.code === "stale_state" ? "stale_state" : "allocation_inactive";
      return { ok: false, health: this.failure(input.provider, reason) };
    }
    const binding = result.body;
    if (binding.route !== input.provider.route) {
      return { ok: false, health: this.failure(input.provider, "binding_changed") };
    }
    const runtime = getRuntime(this.options.getRegistry(), binding.runtime);
    if (!runtime || runtime.protocol !== input.provider.protocol) {
      return { ok: false, health: this.failure(input.provider, "binding_changed") };
    }
    const key = digest({
      epoch: this.options.control.getBootEpoch(),
      runtime: runtime.id,
      release: binding.release ?? "",
      runtimeContract: digest(runtime),
      protocol: input.provider.protocol,
      publicModel: input.provider.publicModel,
      bindingRevision: digest({
        capability: binding.capability,
        route: binding.route,
        runtime: binding.runtime,
        node: binding.node,
        endpoint: binding.endpoint,
        candidateRank: binding.candidateRank,
        fallback: binding.fallback,
        selectionReason: binding.selectionReason,
        release: binding.release ?? "",
      }),
    });
    return {
      ok: true,
      key,
      endpoint: binding.endpoint,
      runtime,
      release: binding.release,
      busy: binding.status === "BUSY",
    };
  }

  private async probe(
    input: SemanticProbeInput,
    resolved: Extract<ReturnType<SemanticReadiness["resolve"]>, { ok: true }>,
  ): Promise<AgentProviderHealth> {
    const abort = new AbortController();
    const timeout = setTimeout(() => abort.abort(new Error("semantic probe timeout")), this.options.timeoutMs);
    timeout.unref?.();
    // TTS readiness observes service state; it must never synthesize or take an
    // inference slot away from a consumer's explicit speech request.
    const isSpeech = input.provider.protocol === "openai.audio-speech.v1";
    const release = isSpeech ? () => {} : this.options.executionGate.tryAcquire(
      resolved.runtime!.id,
      resolved.runtime!.resources,
      abort.signal,
    );
    if (!release) {
      clearTimeout(timeout);
      const previous = this.cache.get(resolved.key);
      if (resolved.busy && previous?.successful && previous.expiresAt > this.now()) {
        return {
          ...previous.health,
          acceptingRequests: false,
          probe: previous.health.probe ? { ...previous.health.probe, cached: true } : undefined,
        };
      }
      return this.remember(resolved.key, this.failure(input.provider, "provider_busy"), false);
    }
    const startedAt = this.now();
    try {
      const upstreamCapacity = input.provider.protocol === "larm.embedding.v1"
        ? await this.embeddingCapacity(resolved.endpoint, resolved.runtime!, abort.signal)
        : undefined;
      if (input.provider.protocol === "larm.embedding.v1" && !upstreamCapacity) {
        return this.remember(resolved.key, this.failure(input.provider, "invalid_response"), false);
      }
      const formats = input.provider.protocol === "openai.chat-completions.v1"
        ? ["json", "sse"] as const
        : input.provider.protocol === "larm.embedding.v1"
          ? ["query", "passage"] as const
        : ["default"] as const;
      const privateKvProbe = input.provider.protocol === "openai.chat-completions.v1"
        && Boolean(resolved.runtime?.promptRetention && resolved.runtime.contextPools)
        && await this.supportsPrivateKvProbe(resolved.endpoint, abort.signal);
      for (const format of formats) {
        const response = await withAbort(
          this.send(input.provider, resolved.endpoint, abort.signal, format,
            resolved.runtime?.reasoning?.readinessDisableThinking === true,
            privateKvProbe),
          abort.signal,
        );
        if (!response.ok) {
          cancelResponseBody(response, "semantic probe upstream status");
          const reason = [400, 404, 405, 422].includes(response.status)
            ? "provider_contract_mismatch"
            : "upstream_status";
          return this.remember(resolved.key, this.failure(input.provider, reason), false);
        }
        const valid = await this.validate(input.provider, response, abort.signal, format);
        if (!valid) {
          return this.remember(resolved.key, this.failure(input.provider, "invalid_response"), false);
        }
      }
      const observedAt = new Date(this.now()).toISOString();
      const health = this.withExecutionCapacity({
        name: input.provider.name,
        capability: input.provider.capability,
        ready: true,
        acceptingRequests: !resolved.busy,
        probe: {
          kind: isSpeech ? "health-check" : "semantic-inference",
          protocol: input.provider.protocol,
          ...(resolved.release ? { release: resolved.release } : {}),
          latencyMs: Math.max(0, this.now() - startedAt),
          validated: true,
          cached: false,
          observedAt,
        },
      }, resolved.runtime!, isSpeech ? 0 : 1);
      return this.remember(resolved.key, health, true);
    } catch (error) {
      const reason = abort.signal.aborted ? "probe_timeout" : "invalid_response";
      return this.remember(resolved.key, this.failure(input.provider, reason), false);
    } finally {
      clearTimeout(timeout);
      release();
    }
  }

  private withExecutionCapacity(
    health: AgentProviderHealth,
    runtime: NonNullable<ReturnType<typeof getRuntime>>,
    excludeActive = 0,
  ): AgentProviderHealth {
    if (!health.ready) return health;
    const snapshot = this.options.executionGate.snapshot(runtime.id);
    const activeRequests = Math.max(0, snapshot.active - excludeActive);
    const queueDepth = snapshot.queued;
    const saturated = activeRequests >= runtime.resources.maxConcurrentRequests
      && queueDepth >= runtime.resources.maxQueuedRequests;
    return {
      ...health,
      acceptingRequests: health.acceptingRequests && !saturated,
      capacity: {
        ready: true,
        activeRequests,
        maxConcurrentRequests: runtime.resources.maxConcurrentRequests,
        queueDepth,
        maxQueuedRequests: runtime.resources.maxQueuedRequests,
        queueTimeoutMs: runtime.resources.queueTimeoutMs,
        retryAfterMs: saturated ? runtime.resources.queueTimeoutMs : 0,
        completionGuaranteed: false,
      },
    };
  }

  private async supportsPrivateKvProbe(endpoint: string, signal: AbortSignal): Promise<boolean> {
    if (!this.options.promptRetentionKey) return false;
    try {
      const response = await withAbort((this.options.fetchImpl ?? fetch)(`${endpoint.replace(/\/+$/, "")}/props`, {
        method: "GET",
        headers: { accept: "application/json", "x-larm-cache-key": this.options.promptRetentionKey },
        signal,
        redirect: "error",
      }), signal);
      if (!response.ok || mediaType(response) !== "application/json") {
        return rejectResponseBody(response, "private probe capability unavailable");
      }
      const props = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(
        await responseBytes(response, JSON_LIMIT, signal),
      ));
      return props?.larm_prompt_cache?.authenticated === true
        && props?.larm_on_demand_kv?.enabled === true
        && props?.larm_on_demand_kv?.idleReleaseMs === 300_000;
    } catch (error) {
      if (signal.aborted) throw error;
      // Fixed engines and earlier trial engines keep their existing probe contract.
      return false;
    }
  }

  private async send(
    provider: AgentProviderProfile,
    endpoint: string,
    signal: AbortSignal,
    format: ProbeFormat,
    disableThinking = false,
    privateKvProbe = false,
  ): Promise<Response> {
    const base = endpoint.replace(/\/+$/, "");
    if (provider.protocol === "openai.chat-completions.v1") {
      const stream = format === "sse";
      return await (this.options.fetchImpl ?? fetch)(`${base}/v1/chat/completions`, {
        method: "POST",
        headers: {
          "content-type": "application/json",
          accept: stream ? "text/event-stream" : "application/json",
          ...(privateKvProbe && this.options.promptRetentionKey ? {
            "x-larm-cache-key": this.options.promptRetentionKey,
            "x-larm-kv-probe": "1",
          } : {}),
        },
        body: JSON.stringify({
          model: provider.publicModel,
          messages: [{ role: "user", content: "0" }],
          temperature: 0,
          // Streaming parsers can buffer the first few generated tokens before emitting a delta.
          max_tokens: stream && !privateKvProbe ? 4 : 1,
          ...(disableThinking ? { chat_template_kwargs: { enable_thinking: false } } : {}),
          stream,
        }),
        signal,
        redirect: "manual",
      });
    }
    if (provider.protocol === "openai.audio-transcriptions.v1") {
      const form = new FormData();
      form.append("model", provider.publicModel);
      form.append("file", new Blob([silenceWav()], { type: "audio/wav" }), "probe.wav");
      return await (this.options.fetchImpl ?? fetch)(`${base}/v1/audio/transcriptions`, {
        method: "POST",
        headers: { accept: "application/json" },
        body: form,
        signal,
        redirect: "manual",
      });
    }
    if (provider.protocol === "larm.embedding.v1") {
      const request: EmbeddingRequest = {
        texts: [format === "passage" ? "readiness passage" : "readiness query"],
        type: format === "passage" ? "passage" : "query",
        normalize: true,
        priority: "low",
      };
      return await (this.options.fetchImpl ?? fetch)(`${base}/embed`, {
        method: "POST",
        headers: { "content-type": "application/json", accept: "application/json" },
        body: JSON.stringify(request),
        signal,
        redirect: "manual",
      });
    }
    if (provider.protocol === "larm.visual-perception.v1") {
      return await (this.options.fetchImpl ?? fetch)(`${base}/v1/vision/perceive`, {
        method: "POST", headers: { "content-type": "application/json", accept: "application/json" },
        body: JSON.stringify(visualPerceptionProbe(provider.publicModel)), signal, redirect: "manual",
      });
    }
    if ((provider.protocol === "larm.image-vectorization.v1" || provider.protocol === "larm.image-vectorization.v2")) {
      return await (this.options.fetchImpl ?? fetch)(`${base}${provider.protocol === "larm.image-vectorization.v2" ? "/v2/images/vectorize" : "/v1/images/vectorize"}`, {
        method: "POST", headers: { "content-type": "application/json", accept: "application/json" },
        body: JSON.stringify(provider.publicModel === "vtracer" ? {model:"vtracer",image:imageVectorizationProbe("vtracer").image} : imageVectorizationProbe(provider.publicModel)), signal, redirect: "manual",
      });
    }
    if (provider.protocol === "larm.system-one.v1") {
      return await (this.options.fetchImpl ?? fetch)(`${base}/v1/systemone`, {
        method: "POST",
        headers: { "content-type": "application/json", accept: "application/json" },
        body: JSON.stringify(systemOneProbe(provider.publicModel, provider.capability)),
        signal,
        redirect: "manual",
      });
    }
    if (provider.protocol !== "openai.audio-speech.v1") throw new Error("unsupported readiness protocol");
    return await (this.options.fetchImpl ?? fetch)(`${base}/health`, {
      method: "GET",
      headers: { accept: "application/json" },
      signal,
      redirect: "manual",
    });
  }

  private async validate(
    provider: AgentProviderProfile,
    response: Response,
    signal: AbortSignal,
    format: ProbeFormat,
  ): Promise<boolean> {
    if (provider.protocol === "openai.chat-completions.v1" && format === "sse") {
      if (mediaType(response) !== "text/event-stream") {
        return rejectResponseBody(response, "semantic probe content type mismatch");
      }
      const inspected = inspectOpenAiChatCompletionSse(await responseBytes(response, JSON_LIMIT, signal));
      return inspected.ok && inspected.deltas > 0;
    }
    if (mediaType(response) !== "application/json") {
      return rejectResponseBody(response, "semantic probe content type mismatch");
    }
    const bytes = await responseBytes(response, JSON_LIMIT, signal);
    let value: unknown;
    try {
      value = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes)) as unknown;
    } catch {
      return false;
    }
    if (provider.protocol === "openai.audio-speech.v1") {
      if (!value || typeof value !== "object" || Array.isArray(value)) return false;
      const health = value as Record<string, unknown>;
      if (health.model !== undefined && health.model !== provider.publicModel) return false;
      if (health.ready !== undefined && health.ready !== true) return false;
      if (health.status !== undefined && health.status !== "ok" && health.status !== "healthy") return false;
      return health.ready === true || health.status === "ok" || health.status === "healthy";
    }
    if (provider.protocol === "larm.embedding.v1") {
      if (!provider.embeddingSpace || (format !== "query" && format !== "passage")) return false;
      const request: EmbeddingRequest = {
        texts: [format === "passage" ? "readiness passage" : "readiness query"],
        type: format,
        normalize: true,
        priority: "low",
      };
      return inspectEmbeddingResponse({ value, request, space: provider.embeddingSpace }).ok;
    }
    if (provider.protocol === "larm.visual-perception.v1") {
      return inspectVisualPerceptionResponse(value, visualPerceptionProbe(provider.publicModel)).ok;
    }
    if ((provider.protocol === "larm.image-vectorization.v1" || provider.protocol === "larm.image-vectorization.v2")) {
      return inspectImageVectorizationResponse(value, imageVectorizationProbe(provider.publicModel), provider.protocol).ok;
    }
    if (provider.protocol === "larm.system-one.v1") {
      const inspected = inspectSystemOneResponse({ value, request: systemOneProbe(provider.publicModel, provider.capability) });
      return inspected.ok && (provider.capability !== "decision.game" || inspected.response.answers.action?.choice === "right");
    }
    if (provider.protocol !== "openai.chat-completions.v1") return validTranscription(value);
    const inspected = inspectOpenAiChatCompletionJson(value);
    return inspected.ok
      && inspected.textChoices > 0
      && inspected.completionTokens === 1;
  }

  private failure(provider: AgentProviderProfile, reason: AgentProviderHealth["reason"]): AgentProviderHealth {
    return {
      name: provider.name,
      capability: provider.capability,
      ready: false,
      acceptingRequests: false,
      reason,
    };
  }

  private async embeddingCapacity(
    endpoint: string,
    runtime: NonNullable<ReturnType<typeof getRuntime>>,
    signal: AbortSignal,
  ): Promise<EmbeddingCapacity | undefined> {
    const response = await withAbort((this.options.fetchImpl ?? fetch)(`${endpoint.replace(/\/+$/, "")}/health`, {
      method: "GET",
      headers: { accept: "application/json" },
      signal,
      redirect: "manual",
    }), signal);
    if (!response.ok || mediaType(response) !== "application/json") {
      cancelResponseBody(response, "embedding health contract failed");
      return undefined;
    }
    let value: unknown;
    try {
      value = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(
        await responseBytes(response, JSON_LIMIT, signal),
      )) as unknown;
    } catch {
      return undefined;
    }
    if (!value || typeof value !== "object" || Array.isArray(value)) return undefined;
    const health = value as Record<string, unknown>;
    if (
      health.ready !== true
      || health.modelLoaded !== true
      || health.service !== "embeddingd"
      || !Number.isInteger(health.activeRequests)
      || Number(health.activeRequests) < 0
      || Number(health.activeRequests) > 100_000
      || !Number.isInteger(health.queueDepth)
      || Number(health.queueDepth) < 0
      || Number(health.queueDepth) > 100_000
    ) return undefined;
    const activeRequests = Number(health.activeRequests);
    const queueDepth = Number(health.queueDepth);
    const saturated = activeRequests >= runtime.resources.maxConcurrentRequests
      && queueDepth >= runtime.resources.maxQueuedRequests;
    return {
      ready: true,
      activeRequests,
      maxConcurrentRequests: runtime.resources.maxConcurrentRequests,
      queueDepth,
      maxQueuedRequests: runtime.resources.maxQueuedRequests,
      queueTimeoutMs: runtime.resources.queueTimeoutMs,
      retryAfterMs: saturated ? runtime.resources.queueTimeoutMs : 0,
      completionGuaranteed: false,
    };
  }

  private remember(key: string, health: AgentProviderHealth, successful: boolean): AgentProviderHealth {
    this.cache.set(key, { health, successful, expiresAt: this.now() + (successful ? 10_000 : 1_000) });
    return health;
  }

  private now(): number {
    return this.options.now?.() ?? Date.now();
  }
}
