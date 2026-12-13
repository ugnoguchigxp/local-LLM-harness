import {
  compileProviderRevision,
  managedWarmPolicy,
  type ProviderInstance,
  type RuntimeReleaseDefinition,
  type RuntimeDefinition,
} from "@larm/core";
import { LifecycleError, type RuntimeBackend } from "@larm/backends";
import { withAbort } from "./http-body";
import { ProviderRequestAdmissionError } from "./provider-request-admission";

type RefKind = "allocation" | "request" | "mutation";

type ManagedInstance = {
  instance: ProviderInstance;
  runtime: RuntimeDefinition;
  refs: Record<RefKind, Set<string>>;
  warmRefs: number;
  idleDeadline?: string;
  idleTimer?: ReturnType<typeof setTimeout>;
  stopWhenIdle?: boolean;
  stopFailures?: number;
};

type EnsureFlight = {
  runtimeId: string;
  revision: string;
  controller: AbortController;
  promise: Promise<ManagedInstance>;
  settled: boolean;
  waiters: Set<symbol>;
};

export type ProviderInstanceInspection = {
  instance: ProviderInstance;
  refs: Record<RefKind, number>;
  warmRefs: number;
  idleDeadline?: string;
};

export class ProviderInstanceManager {
  private readonly stopping = new Map<string, Promise<boolean>>();
  private closed = false;
  private retainedRuntimes = new Set<string>();
  private readonly profileManagedRuntimes = new Set<string>();

  retainUntilNextProfile(runtimeIds: string[], managedRuntimeIds = runtimeIds): void {
    this.retainedRuntimes = new Set(runtimeIds);
    for (const id of managedRuntimeIds) this.profileManagedRuntimes.add(id);
    for (const record of this.byId.values()) {
      if (this.retainedRuntimes.has(record.runtime.id)) this.cancelIdle(record);
    }
  }

  isRetained(runtimeId: string): boolean { return this.retainedRuntimes.has(runtimeId); }
  isProfileManaged(runtimeId: string): boolean { return this.profileManagedRuntimes.has(runtimeId); }
  retainedRuntimeIds(): string[] { return [...this.retainedRuntimes].sort(); }

  private releaseProfileWarmFloor(record: ManagedInstance): void {
    record.warmRefs = record.runtime.policy.swapGroup && this.isProfileManaged(record.runtime.id)
      ? 0 : Math.max(record.warmRefs, managedWarmPolicy(record.runtime).minInstances);
  }

  rollbackRetained(runtimeIds: string[]): void {
    const previous = this.retainedRuntimes;
    this.retainUntilNextProfile(runtimeIds);
    for (const record of this.byId.values()) {
      if (!previous.has(record.runtime.id) || this.isRetained(record.runtime.id)) continue;
      this.releaseProfileWarmFloor(record);
      this.scheduleIfIdle(record);
    }
  }

  async releaseRetained(nextRuntimeIds: string[], managedRuntimeIds = nextRuntimeIds): Promise<void> {
    const previous = this.retainedRuntimes;
    this.retainUntilNextProfile(nextRuntimeIds, managedRuntimeIds);
    for (const record of [...this.byId.values()]) {
      if ((!previous.has(record.runtime.id) && !this.isProfileManaged(record.runtime.id)) || this.isRetained(record.runtime.id)) continue;
      this.releaseProfileWarmFloor(record);
      record.stopWhenIdle = true;
      this.cancelIdle(record);
      await this.stopIfIdle(record.instance.id, record.instance.generation);
    }
  }
  private readonly byRevision = new Map<string, ManagedInstance>();
  private readonly byId = new Map<string, ManagedInstance>();
  private readonly managedRuntimeIds = new Set<string>();
  private readonly ensures = new Map<string, EnsureFlight>();

  constructor(
    private readonly backend: RuntimeBackend,
    private readonly options: {
      now?: () => number;
      idleTtlMs?: number;
      withStartup?: <T>(runtime: RuntimeDefinition, signal: AbortSignal | undefined, work: () => Promise<T>) => Promise<T>;
      onEvent?: (name: string, labels: Record<string, string>) => void;
    } = {},
  ) {}

  hasRuntime(runtimeId: string): boolean {
    return [...this.byId.values()].some((record) => record.instance.runtimeId === runtimeId);
  }

  hasManagedRuntime(runtimeId: string): boolean {
    // Retired runtimes must rebind even when an old probe still reports HOT.
    return this.managedRuntimeIds.has(runtimeId);
  }

  isCurrentInstance(instanceId: string): boolean {
    const record = this.byId.get(instanceId);
    return Boolean(record && !record.stopFailures && !this.ensures.has(record.instance.revision) && this.isCurrent(record));
  }

  async reclaimIdle(runtimeId: string): Promise<boolean> {
    const records = [...this.byId.values()].filter(record => record.runtime.id === runtimeId);
    if (this.isRetained(runtimeId) || [...this.ensures.values()].some(f => f.runtimeId === runtimeId)) return false;
    if (records.some(record => record.runtime.policy.class === "resident"
      || managedWarmPolicy(record.runtime).minInstances > 0
      || this.referenceCount(record) > 0 || record.warmRefs > 0)) return false;
    for (const record of records) {
      this.cancelIdle(record);
      if (!await this.stopIfIdle(record.instance.id, record.instance.generation)) return false;
    }
    return true;
  }

  retainExisting(
    runtimeId: string,
    allocationId: string,
    providerRevision?: string,
  ): ProviderInstance | undefined {
    const record = [...this.byId.values()].find(
      (item) => item.instance.runtimeId === runtimeId
        && !this.stopping.has(item.instance.id)
        && !item.stopFailures
        && !this.ensures.has(item.instance.revision)
        && ["STARTING", "HOT", "BUSY"].includes(item.instance.status)
        && (!providerRevision || item.instance.revision === providerRevision),
    );
    if (!record) return undefined;
    this.cancelIdle(record);
    record.stopWhenIdle = false;
    record.refs.allocation.add(allocationId);
    this.emit("provider_instance_reused", record);
    return record.instance;
  }

  async acquire(
    runtime: RuntimeDefinition,
    allocationId: string,
    runtimeRelease?: string | RuntimeReleaseDefinition,
    signal?: AbortSignal,
  ): Promise<ProviderInstance> {
    const revision = typeof runtimeRelease === "string" || runtimeRelease === undefined
      ? compileProviderRevision({ runtime, runtimeRelease })
      : compileProviderRevision({ runtime, release: runtimeRelease });
    for (;;) {
      signal?.throwIfAborted();
      let record = this.byRevision.get(revision.revision);
      const retirement = record && this.stopping.get(record.instance.id);
      if (retirement) {
        // A stop already sent to the backend cannot be undone by a healthy old
        // listener. Wait for retirement, then resolve the revision again.
        await (signal ? withAbort(retirement, signal) : retirement);
        continue;
      }
      let recovering: ManagedInstance | undefined;
      if (record?.stopFailures) {
        if (!await this.stopIfIdle(record.instance.id, record.instance.generation)) {
          throw new LifecycleError("revision_conflict", `runtime ${runtime.id} has an unconfirmed stop`);
        }
        continue;
      }
      if (record && this.ensures.has(revision.revision)) {
        record = undefined;
      } else if (record && this.backend.healthInstance && this.backend.ensureInstance) {
        let observed;
        try {
          const health = this.backend.healthInstance(record.instance.id);
          observed = await (signal ? withAbort(health, signal) : health);
        } catch (error) {
          if (!this.isCurrent(record)) continue;
          throw error;
        }
        if (!this.isCurrent(record)) continue;
        if (this.ensures.has(revision.revision)) continue;
        signal?.throwIfAborted();
        if (observed.service === "Stopped" && observed.status === "COLD") {
          recovering = record;
          record = undefined;
        } else if (!["STARTING", "HOT", "BUSY"].includes(observed.status)) {
          throw new LifecycleError("start_failed", `cannot confirm a healthy or stopped instance for runtime ${runtime.id}`);
        } else {
          record.instance.status = observed.status;
        }
      }
      if (record?.instance.status === "FAILED" && this.referenceCount(record) === 0 && record.warmRefs === 0) {
        this.cancelIdle(record);
        if (await this.stopIfIdle(record.instance.id, record.instance.generation)) {
          record = undefined;
        }
      }
      if (record && !["STARTING", "HOT", "BUSY"].includes(record.instance.status)) {
        throw new LifecycleError(
          "revision_conflict",
          `runtime ${runtime.id} revision ${revision.revision.slice(0, 12)} is ${record.instance.status}`,
        );
      }
      if (!record) {
        const conflictingFlight = [...this.ensures.values()].find(
          (item) => item.runtimeId === runtime.id && item.revision !== revision.revision,
        );
        if (conflictingFlight) {
          throw new LifecycleError(
            "revision_conflict",
            `runtime ${runtime.id} is starting a different revision`,
          );
        }
        const conflicting = [...this.byId.values()].find(
          (item) => item.instance.runtimeId === runtime.id
            && item.instance.revision !== revision.revision,
        );
        if (conflicting) {
          if (this.referenceCount(conflicting) > 0 || conflicting.warmRefs > 0) {
            throw new LifecycleError(
              "revision_conflict",
              `runtime ${runtime.id} still has references to revision ${conflicting.instance.revision.slice(0, 12)}`,
            );
          }
          this.cancelIdle(conflicting);
          if (!await this.stopIfIdle(conflicting.instance.id, conflicting.instance.generation)) {
            throw new LifecycleError(
              "revision_conflict",
              `runtime ${runtime.id} could not retire its previous revision`,
            );
          }
        }

        let flight = this.ensures.get(revision.revision);
        if (!flight) {
          if (recovering) this.cancelIdle(recovering);
          const controller = new AbortController();
          let createdFlight!: EnsureFlight;
          const promise = (async () => {
            const load = () => this.backend.ensureInstance
              ? this.backend.ensureInstance(revision, runtime, controller.signal)
              : this.ensureLegacy(revision.revision, runtime, controller.signal);
            const instance = await (this.options.withStartup?.(runtime, controller.signal, load) ?? load());
            const created: ManagedInstance = {
              instance,
              runtime,
              refs: { allocation: new Set(), request: new Set(), mutation: new Set() },
              warmRefs: 0,
            };
            if (recovering?.instance.id === instance.id) {
              // The backend re-observed the original service alive before loading.
              recovering.instance = instance;
              return recovering;
            }
            if (recovering) {
              this.byId.delete(recovering.instance.id);
              created.warmRefs = recovering.warmRefs;
            }
            this.byRevision.set(revision.revision, created);
            this.byId.set(instance.id, created);
            this.managedRuntimeIds.add(runtime.id);
            this.emit("provider_instance_ensured", created);
            return created;
          })().finally(() => {
            createdFlight.settled = true;
            if (this.ensures.get(revision.revision) === createdFlight) {
              this.ensures.delete(revision.revision);
            }
            const current = this.byRevision.get(revision.revision);
            if (current && createdFlight.waiters.size === 0) this.scheduleIfIdle(current);
          });
          createdFlight = {
            runtimeId: runtime.id,
            revision: revision.revision,
            controller,
            promise,
            settled: false,
            waiters: new Set(),
          };
          flight = createdFlight;
          this.ensures.set(revision.revision, flight);
        }

        const waiter = Symbol(allocationId);
        flight.waiters.add(waiter);
        let completed = false;
        try {
          record = await this.waitForFlight(flight, signal);
          completed = true;
        } finally {
          flight.waiters.delete(waiter);
          if (!flight.settled && flight.waiters.size === 0) {
            flight.controller.abort(new Error("provider ensure has no remaining waiters"));
          } else if (!completed && flight.waiters.size === 0) {
            const orphan = this.byRevision.get(flight.revision);
            if (orphan) this.scheduleIfIdle(orphan);
          }
        }
      }
      if (!this.isCurrent(record)) continue;
      signal?.throwIfAborted();
      this.cancelIdle(record);
      record.stopWhenIdle = false;
      record.refs.allocation.add(allocationId);
      return record.instance;
    }
  }

  retainRequest(instanceId: string, requestId: string): void {
    const record = this.required(instanceId);
    if (this.stopping.has(instanceId) || record.instance.status === "STOPPING") throw new ProviderRequestAdmissionError("provider_draining");
    this.cancelIdle(record);
    record.refs.request.add(requestId);
  }

  async ensureWarm(
    runtime: RuntimeDefinition,
    runtimeRelease?: string | RuntimeReleaseDefinition,
    signal?: AbortSignal,
  ): Promise<ProviderInstance | undefined> {
    const policy = managedWarmPolicy(runtime);
    if (policy.minInstances < 1) return undefined;
    const ref = `warm:${runtime.id}`;
    const instance = await this.acquire(runtime, ref, runtimeRelease, signal);
    const record = this.required(instance.id);
    record.refs.allocation.delete(ref);
    record.warmRefs = policy.minInstances;
    return instance;
  }

  releaseRequest(instanceId: string, requestId: string): void {
    const record = this.byId.get(instanceId);
    if (!record) return;
    record.refs.request.delete(requestId);
    this.scheduleIfIdle(record);
  }

  retainMutation(instanceId: string, mutationId: string): void {
    const record = this.required(instanceId);
    if (this.stopping.has(instanceId) || record.instance.status === "STOPPING") throw new ProviderRequestAdmissionError("provider_draining");
    this.cancelIdle(record);
    record.refs.mutation.add(mutationId);
  }

  releaseMutation(instanceId: string, mutationId: string): void {
    const record = this.byId.get(instanceId);
    if (!record) return;
    record.refs.mutation.delete(mutationId);
    this.scheduleIfIdle(record);
  }

  releaseAllocation(allocationId: string, immediateIdle = false): void {
    for (const record of this.byId.values()) {
      if (!record.refs.allocation.delete(allocationId)) continue;
      if (immediateIdle && record.warmRefs === 0) record.stopWhenIdle = true;
      this.scheduleIfIdle(record);
    }
  }

  inspect(): ProviderInstanceInspection[] {
    return [...this.byId.values()].map((record) => ({
      instance: { ...record.instance },
      refs: {
        allocation: record.refs.allocation.size,
        request: record.refs.request.size,
        mutation: record.refs.mutation.size,
      },
      warmRefs: record.warmRefs,
      idleDeadline: record.idleDeadline,
    }));
  }

  close(): void {
    this.closed = true;
    for (const record of this.byId.values()) this.cancelIdle(record);
  }

  private async ensureLegacy(
    revision: string,
    runtime: RuntimeDefinition,
    signal?: AbortSignal,
  ): Promise<ProviderInstance> {
    await this.backend.ensure(runtime, signal);
    return {
      id: `pinst-${runtime.id}-${revision.slice(0, 12)}-1`,
      runtimeId: runtime.id,
      revision,
      generation: 1,
      node: runtime.node,
      endpoint: runtime.deployment.endpoint,
      backendEndpoint: runtime.deployment.backendEndpoint ?? runtime.deployment.endpoint,
      status: "HOT",
      createdAt: new Date(this.now()).toISOString(),
    };
  }

  private required(instanceId: string): ManagedInstance {
    const record = this.byId.get(instanceId);
    if (!record) throw new Error(`provider instance ${instanceId} is not managed`);
    return record;
  }

  private isCurrent(record: ManagedInstance): boolean {
    return this.byRevision.get(record.instance.revision) === record
      && !this.stopping.has(record.instance.id);
  }

  private referenceCount(record: ManagedInstance): number {
    return record.refs.allocation.size + record.refs.request.size + record.refs.mutation.size;
  }

  private scheduleIfIdle(record: ManagedInstance): void {
    if (this.closed || this.ensures.has(record.instance.revision)) return;
    if (this.isRetained(record.runtime.id)) return;
    if (this.referenceCount(record) > 0 || record.warmRefs > 0) return;
    this.cancelIdle(record);
    const configured = managedWarmPolicy(record.runtime, this.options.idleTtlMs).idleTtlSeconds * 1_000;
    const ttl = record.stopFailures ? Math.min(30_000, 500 * 2 ** (record.stopFailures - 1))
      : record.stopWhenIdle ? 0 : configured;
    const expectedGeneration = record.instance.generation;
    record.idleDeadline = new Date(this.now() + Math.max(0, ttl)).toISOString();
    const stop = () => void this.stopIfIdle(record.instance.id, expectedGeneration);
    if (ttl <= 0) return stop();
    record.idleTimer = setTimeout(stop, ttl);
    record.idleTimer.unref?.();
  }

  private stopIfIdle(instanceId: string, expectedGeneration: number): Promise<boolean> {
    const existing = this.stopping.get(instanceId);
    if (existing) return existing;
    const stopping = Promise.resolve().then(() => this.stopIfIdleOnce(instanceId, expectedGeneration))
      .finally(() => { if (this.stopping.get(instanceId) === stopping) this.stopping.delete(instanceId); });
    this.stopping.set(instanceId, stopping);
    return stopping;
  }

  private async stopIfIdleOnce(instanceId: string, expectedGeneration: number): Promise<boolean> {
    const record = this.byId.get(instanceId);
    if (!record) return true;
    if (this.isRetained(record.runtime.id)) return false;
    if (record.instance.generation !== expectedGeneration) return false;
    this.cancelIdle(record);
    if (this.referenceCount(record) > 0 || record.warmRefs > 0 || this.ensures.has(record.instance.revision)) return false;
    record.instance.status = "STOPPING";
    try {
      await this.backend.drainInstance?.(instanceId);
      if (
        this.referenceCount(record) > 0
        || this.isRetained(record.runtime.id)
        || record.warmRefs > 0
        || record.instance.generation !== expectedGeneration
      ) {
        record.instance.status = "HOT";
        return false;
      }
      if (this.backend.stopInstance) await this.backend.stopInstance(instanceId);
      else await this.backend.stop(record.runtime.id);
      this.byId.delete(instanceId);
      this.byRevision.delete(record.instance.revision);
      this.emit("provider_instance_stopped", record);
      return true;
    } catch {
      record.instance.status = "FAILED";
      record.stopFailures = Math.min(7, (record.stopFailures ?? 0) + 1);
      this.scheduleIfIdle(record);
      this.emit("provider_instance_stop_failed", record);
      return false;
    }
  }

  private async waitForFlight(
    flight: EnsureFlight,
    signal?: AbortSignal,
  ): Promise<ManagedInstance> {
    if (!signal) return await flight.promise;
    if (signal.aborted) throw signal.reason;
    return await new Promise<ManagedInstance>((resolve, reject) => {
      const aborted = () => reject(signal.reason ?? new Error("provider ensure cancelled"));
      signal.addEventListener("abort", aborted, { once: true });
      void flight.promise.then(resolve, reject).finally(() => {
        signal.removeEventListener("abort", aborted);
      });
    });
  }

  private cancelIdle(record: ManagedInstance): void {
    if (record.idleTimer) clearTimeout(record.idleTimer);
    record.idleTimer = undefined;
    record.idleDeadline = undefined;
  }

  private now(): number {
    return this.options.now?.() ?? Date.now();
  }

  private emit(name: string, record: ManagedInstance): void {
    this.options.onEvent?.(name, {
      runtime: record.instance.runtimeId,
      revision: record.instance.revision.slice(0, 12),
      generation: String(record.instance.generation),
    });
  }
}
