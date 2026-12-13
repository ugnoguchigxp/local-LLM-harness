import type {
  LlamaSwapRuntimeDefinition,
  ProviderInstance,
  ProviderRevision,
  RuntimeDefinition,
  ServiceState,
} from "@larm/core";
import { deriveStatus, isLlamaSwapRuntime, providerInstanceId } from "@larm/core";
import {
  LifecycleError,
  type ProviderInstanceHealth,
  type RuntimeBackend,
  type RuntimeHealth,
} from "./types";
import { responseTextLimited } from "./http";

const HEALTH_OK = /"status"\s*:\s*"ok"/;

export type LlamaSwapHttpResponse = {
  ok: boolean;
  status: number;
  body: string;
};

export type LlamaSwapRequest = (
  url: string,
  init?: { method?: string; timeoutMs?: number; signal?: AbortSignal },
) => Promise<LlamaSwapHttpResponse>;

export type LlamaSwapBackendOptions = {
  onModelLoad?: (runtime: string, state: "loading" | "loaded" | "failed") => void;
  probeTimeoutMs?: number;
  readyTimeoutMs?: number;
  sleep?: (ms: number) => Promise<void>;
  request?: LlamaSwapRequest;
};

export type LlamaSwapProcess = {
  model: string;
  state: string;
};

function throwIfAborted(signal?: AbortSignal): void {
  if (signal?.aborted) {
    throw signal.reason instanceof Error
      ? signal.reason
      : new Error("runtime start was cancelled");
  }
}

export function parseRunning(body: string): LlamaSwapProcess[] {
  return parseRunningObservation(body) ?? [];
}

function parseRunningObservation(body: string): LlamaSwapProcess[] | undefined {
  let parsed: unknown;
  try {
    parsed = JSON.parse(body) as unknown;
  } catch {
    return undefined;
  }
  if (!parsed || typeof parsed !== "object") {
    return undefined;
  }
  const record = parsed as { running?: unknown; model?: unknown; state?: unknown };
  if (Array.isArray(record.running)) {
    const processes: LlamaSwapProcess[] = [];
    for (const item of record.running) {
      if (!item || typeof item !== "object") return undefined;
      const row = item as { model?: unknown; state?: unknown };
      if (typeof row.model !== "string") return undefined;
      processes.push({ model: row.model, state: typeof row.state === "string" ? row.state : "unknown" });
    }
    return processes;
  }
  if (typeof record.model === "string") {
    return [
      {
        model: record.model,
        state: typeof record.state === "string" ? record.state : "unknown",
      },
    ];
  }
  return undefined;
}

export function joinListen(listen: string, path: string): string {
  const base = listen.replace(/\/$/, "");
  const suffix = path.startsWith("/") ? path : `/${path}`;
  return `${base}${suffix}`;
}

function mapProcessState(state: string | undefined): {
  service: ServiceState;
  listening: boolean;
} {
  if (state === undefined) {
    return { service: "Stopped", listening: false };
  }
  switch (state) {
    case "ready":
    case "starting":
      return { service: "Running", listening: true };
    case "stopping":
      return { service: "Unknown", listening: false };
    case "stopped":
    case "shutdown":
      return { service: "Stopped", listening: false };
    default:
      return { service: "Unknown", listening: false };
  }
}

export class LlamaSwapBackend implements RuntimeBackend {
  private readonly onModelLoad?: LlamaSwapBackendOptions["onModelLoad"];
  private readonly runtimes: Map<string, LlamaSwapRuntimeDefinition>;
  private readonly probeTimeoutMs: number;
  private readonly readyTimeoutMs: number;
  private readonly sleep: (ms: number) => Promise<void>;
  private readonly request: LlamaSwapRequest;
  private readonly instances = new Map<string, {
    instance: ProviderInstance;
    runtime: LlamaSwapRuntimeDefinition;
  }>();
  private readonly generations = new Map<string, number>();

  constructor(runtimes: RuntimeDefinition[], options: LlamaSwapBackendOptions = {}) {
    this.onModelLoad = options.onModelLoad;
    this.runtimes = new Map(
      runtimes.filter(isLlamaSwapRuntime).map((runtime) => [runtime.id, runtime]),
    );
    this.probeTimeoutMs = options.probeTimeoutMs ?? 1500;
    this.readyTimeoutMs = options.readyTimeoutMs ?? 300_000;
    this.sleep = options.sleep ?? ((ms) => new Promise((resolve) => setTimeout(resolve, ms)));
    this.request = options.request ?? defaultRequest;
  }

  async list(): Promise<RuntimeHealth[]> {
    const listeners = new Map<string, Promise<Map<string, LlamaSwapProcess> | undefined>>();
    return Promise.all([...this.runtimes.values()].map(async runtime => {
      const listen = runtime.deployment.listen.replace(/\/$/, "");
      let processes = listeners.get(listen);
      if (!processes) {
        processes = this.running(listen).then(rows => rows && new Map(rows.map(row => [row.model, row])));
        listeners.set(listen, processes);
      }
      return await this.healthFromRunning(runtime, await processes);
    }));
  }

  async health(runtimeId: string, signal?: AbortSignal): Promise<RuntimeHealth> {
    const runtime = this.runtimes.get(runtimeId);
    if (!runtime) {
      return {
        runtimeId,
        service: "NotFound",
        listening: false,
        healthOk: false,
        busy: false,
        detail: "runtime is not registered with this backend",
      };
    }

    const processes = await this.running(runtime.deployment.listen, signal);
    throwIfAborted(signal);
    return await this.healthFromRunning(runtime, processes && new Map(processes.map(row => [row.model, row])), signal);
  }

  private async healthFromRunning(
    runtime: LlamaSwapRuntimeDefinition, processes: ReadonlyMap<string, LlamaSwapProcess> | undefined, signal?: AbortSignal,
  ): Promise<RuntimeHealth> {
    const runtimeId = runtime.id;
    if (processes === undefined) {
      return {
        runtimeId,
        service: "Unknown",
        listening: false,
        healthOk: false,
        busy: false,
        detail: "llama-swap is unreachable",
        observationStatus: "error",
      };
    }

    const process = processes.get(runtime.deployment.modelId);
    const mapped = mapProcessState(process?.state);
    if (process?.state !== "ready") {
      return {
        runtimeId,
        service: mapped.service,
        listening: mapped.listening,
        healthOk: false,
        busy: false,
        detail: process ? `llama-swap state ${process.state}` : "model is not running",
        ...(!process || ["stopped", "shutdown"].includes(process.state) ? { modelLoadState: "unloaded" as const }
          : process.state === "starting" ? { modelLoadState: "loading" as const } : {}),
      };
    }

    const healthUrl = this.upstreamHealthUrl(runtime);
    const [plain, slot] = await Promise.all([
      this.probeHealth(healthUrl, false, signal),
      this.probeHealth(healthUrl, true, signal),
    ]);
    return {
      runtimeId,
      service: "Running",
      listening: true,
      healthOk: plain.ok,
      busy: slot.status === 503,
      httpStatus: plain.status,
      detail: plain.detail,
      modelLoadState: "loaded",
    };
  }

  async ensure(runtime: RuntimeDefinition, signal?: AbortSignal): Promise<RuntimeHealth> {
    if (!isLlamaSwapRuntime(runtime)) {
      throw new LifecycleError("start_failed", `${runtime.id} is not a llama-swap runtime`);
    }
    this.assertControllable(runtime, "ensure");
    throwIfAborted(signal);
    this.runtimes.set(runtime.id, runtime);
    await this.loadObserved(runtime, signal);
    throwIfAborted(signal);
    return this.health(runtime.id, signal);
  }

  async listInstances(): Promise<ProviderInstanceHealth[]> {
    return Promise.all([...this.instances.keys()].map((id) => this.healthInstance(id)));
  }

  async ensureInstance(
    revision: ProviderRevision,
    runtime: RuntimeDefinition,
    signal?: AbortSignal,
  ): Promise<ProviderInstance> {
    if (!isLlamaSwapRuntime(runtime) || revision.backend !== "llama-swap") {
      throw new LifecycleError("start_failed", `${runtime.id} is not a llama-swap revision`);
    }
    if (revision.runtimeId !== runtime.id) {
      throw new LifecycleError("start_failed", "provider revision does not match runtime");
    }
    const existing = [...this.instances.values()].find(
      (record) => record.instance.revision === revision.revision,
    );
    if (existing) {
      const health = await this.health(runtime.id, signal);
      const status = deriveStatus({ ...health, startingGraceExpired: false });
      existing.instance.status = status;
      if (status === "HOT" || status === "BUSY") return existing.instance;
      if (status === "STARTING") {
        await this.waitHealthy(runtime, signal);
        existing.instance.status = "HOT";
        return existing.instance;
      }
      if (status !== "COLD") {
        throw new LifecycleError("start_failed", `cannot confirm that runtime ${runtime.id} has stopped`);
      }
    }
    const conflicting = [...this.instances.values()].find(
      (record) => record.instance.runtimeId === runtime.id,
    );
    if (conflicting && conflicting !== existing) {
      throw new LifecycleError(
        "revision_conflict",
        `runtime ${runtime.id} already has a different provider revision`,
      );
    }
    throwIfAborted(signal);
    this.runtimes.set(runtime.id, runtime);
    await this.loadObserved(runtime, signal);
    throwIfAborted(signal);
    const generation = (this.generations.get(runtime.id) ?? 0) + 1;
    this.generations.set(runtime.id, generation);
    const instance: ProviderInstance = {
      id: providerInstanceId(revision, generation),
      runtimeId: runtime.id,
      revision: revision.revision,
      generation,
      node: runtime.node,
      endpoint: runtime.deployment.endpoint,
      backendEndpoint: runtime.deployment.backendEndpoint ?? runtime.deployment.endpoint,
      status: "HOT",
      createdAt: new Date().toISOString(),
    };
    if (existing) this.instances.delete(existing.instance.id);
    this.instances.set(instance.id, { instance, runtime });
    return instance;
  }

  async healthInstance(instanceId: string): Promise<ProviderInstanceHealth> {
    const record = this.instances.get(instanceId);
    if (!record) {
      throw new LifecycleError("access_denied", `provider instance ${instanceId} is unknown`);
    }
    const health = await this.health(record.runtime.id);
    const status = deriveStatus({ ...health, startingGraceExpired: false });
    record.instance.status = status;
    return { ...record.instance, ...health, status };
  }

  async drainInstance(instanceId: string, signal?: AbortSignal): Promise<void> {
    throwIfAborted(signal);
    if (!this.instances.has(instanceId)) {
      throw new LifecycleError("access_denied", `provider instance ${instanceId} is unknown`);
    }
  }

  async stopInstance(instanceId: string): Promise<void> {
    const record = this.instances.get(instanceId);
    if (!record) return;
    await this.unload(record.runtime);
    const processes = await this.running(record.runtime.deployment.listen);
    const state = processes?.find(process => process.model === record.runtime.deployment.modelId)?.state;
    if (!processes || (state !== undefined && mapProcessState(state).service !== "Stopped")) {
      throw new LifecycleError("stop_failed", `cannot confirm that runtime ${record.runtime.id} has stopped`);
    }
    this.instances.delete(instanceId);
  }

  async stop(runtimeId: string): Promise<void> {
    const runtime = this.runtimes.get(runtimeId);
    if (!runtime) {
      throw new LifecycleError("stop_failed", `runtime ${runtimeId} is not registered`);
    }
    this.assertControllable(runtime, "stop");
    await this.unload(runtime);
  }

  private async unload(runtime: LlamaSwapRuntimeDefinition): Promise<void> {
    const url = joinListen(
      runtime.deployment.listen,
      `/api/models/unload/${encodeURIComponent(runtime.deployment.modelId)}`,
    );
    try {
      const response = await this.request(url, {
        method: "POST",
        timeoutMs: this.readyTimeoutMs,
      });
      if (!response.ok && response.status !== 404) {
        throw new LifecycleError(
          "stop_failed",
          `llama-swap unload ${runtime.deployment.modelId} returned ${response.status}: ${response.body.slice(0, 200)}`,
        );
      }
    } catch (err) {
      if (err instanceof LifecycleError) {
        throw err;
      }
      const detail = err instanceof Error ? err.message : String(err);
      throw new LifecycleError("stop_failed", detail);
    }
  }

  private assertControllable(runtime: RuntimeDefinition, action: string): void {
    if (runtime.policy.class === "resident") {
      throw new LifecycleError(
        "resident_protected",
        `refusing to ${action} resident runtime ${runtime.id}`,
      );
    }
  }

  private async load(runtime: LlamaSwapRuntimeDefinition, signal?: AbortSignal): Promise<void> {
    const loadUrl = joinListen(
      runtime.deployment.listen,
      `/api/models/load/${encodeURIComponent(runtime.deployment.modelId)}`,
    );
    try {
      const response = await this.request(loadUrl, {
        method: "POST",
        timeoutMs: this.readyTimeoutMs,
        signal,
      });
      if (response.ok) {
        return;
      }
      if (response.status !== 404 && response.status !== 405) {
        throw new LifecycleError(
          "start_failed",
          `llama-swap load ${runtime.deployment.modelId} returned ${response.status}: ${response.body.slice(0, 200)}`,
        );
      }
    } catch (err) {
      throwIfAborted(signal);
      if (err instanceof LifecycleError) {
        throw err;
      }
    }

    const warmUrl = this.upstreamHealthUrl(runtime);
    try {
      await this.request(warmUrl, { timeoutMs: this.readyTimeoutMs, signal });
    } catch (err) {
      throwIfAborted(signal);
      const detail = err instanceof Error ? err.message : String(err);
      throw new LifecycleError("start_failed", `failed to warm ${runtime.id}: ${detail}`);
    }
  }

  private async waitHealthy(
    runtime: LlamaSwapRuntimeDefinition,
    signal?: AbortSignal,
  ): Promise<void> {
    const deadline = Date.now() + this.readyTimeoutMs;
    while (Date.now() < deadline) {
      throwIfAborted(signal);
      const probe = await this.health(runtime.id, signal);
      if (probe.healthOk) {
        return;
      }
      await this.sleep(Math.min(2000, this.probeTimeoutMs));
      throwIfAborted(signal);
    }
    throw new LifecycleError(
      "start_failed",
      `${runtime.id} did not become healthy within ${this.readyTimeoutMs}ms`,
    );
  }

  private async loadObserved(runtime: LlamaSwapRuntimeDefinition, signal?: AbortSignal): Promise<void> {
    const emit = (state: "loading" | "loaded" | "failed") => { try { this.onModelLoad?.(runtime.id, state); } catch { /* Observation only. */ } };
    emit("loading");
    try { await this.load(runtime, signal); await this.waitHealthy(runtime, signal); throwIfAborted(signal); emit("loaded"); }
    catch (e) { if (!signal?.aborted) emit("failed"); throw e; }
  }

  private async running(
    listen: string,
    signal?: AbortSignal,
  ): Promise<LlamaSwapProcess[] | undefined> {
    try {
      const response = await this.request(joinListen(listen, "/running"), {
        timeoutMs: this.probeTimeoutMs,
        signal,
      });
      if (!response.ok) {
        return undefined;
      }
      return parseRunningObservation(response.body);
    } catch {
      throwIfAborted(signal);
      return undefined;
    }
  }

  private upstreamHealthUrl(runtime: LlamaSwapRuntimeDefinition): string {
    if (runtime.deployment.backendEndpoint) {
      return joinListen(runtime.deployment.backendEndpoint, "/health");
    }
    return joinListen(
      runtime.deployment.listen,
      `/upstream/${encodeURIComponent(runtime.deployment.modelId)}/health`,
    );
  }

  private async probeHealth(
    healthUrl: string,
    failOnNoSlot: boolean,
    signal?: AbortSignal,
  ): Promise<{ ok: boolean; status?: number; detail?: string }> {
    const separator = healthUrl.includes("?") ? "&" : "?";
    const url = failOnNoSlot ? `${healthUrl}${separator}fail_on_no_slot=true` : healthUrl;
    try {
      const response = await this.request(url, {
        timeoutMs: this.probeTimeoutMs,
        signal,
      });
      return {
        ok: response.ok && HEALTH_OK.test(response.body),
        status: response.status,
        detail: response.body.slice(0, 200),
      };
    } catch (err) {
      throwIfAborted(signal);
      const detail = err instanceof Error ? err.message : String(err);
      return { ok: false, detail };
    }
  }
}

async function defaultRequest(
  url: string,
  init: { method?: string; timeoutMs?: number; signal?: AbortSignal } = {},
): Promise<LlamaSwapHttpResponse> {
  const timeoutSignal = AbortSignal.timeout(init.timeoutMs ?? 1500);
  const response = await fetch(url, {
    method: init.method ?? "GET",
    signal: init.signal
      ? AbortSignal.any([init.signal, timeoutSignal])
      : timeoutSignal,
  });
  return {
    ok: response.ok,
    status: response.status,
    body: await responseTextLimited(response),
  };
}
