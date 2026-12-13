import type { ControlEvent } from "./controller";

export type ExecutionPolicy = {
  maxConcurrentRequests: number;
  maxQueuedRequests: number;
  queueTimeoutMs: number;
};

export class ExecutionGateError extends Error {
  constructor(
    readonly code: "queue_full" | "queue_timeout" | "request_cancelled" | "draining" | "runtime_quarantined" | "exclusive_execution",
    message: string,
    readonly retryAfterSeconds?: number,
  ) {
    super(message);
    this.name = "ExecutionGateError";
  }
}

type Partition = { name: string; slots: number; weight?: number };
type QueueEntry = {
  resolve: (release: () => void) => void;
  reject: (error: ExecutionGateError) => void;
  signal: AbortSignal;
  policy: ExecutionPolicy;
  partition?: Partition;
  queuedAt: number;
  deadline: number;
  priority: number;
  timeout: ReturnType<typeof setTimeout>;
  onAbort: () => void;
};

type RuntimeGate = { active: number; partitions: Map<string, number>; queue: QueueEntry[] };
type ExclusiveEntry = { runtime: string; request: QueueEntry; phase: "pending" | "active" };
type QueueStages = { contextPool: number; runtime: number; exclusive: number };

export class ExecutionGate {
  private readonly runtimes = new Map<string, RuntimeGate>();
  private readonly quarantinedRuntimes = new Set<string>();
  private draining = false;
  private exclusive?: ExclusiveEntry;

  constructor(
    private readonly options: {
      now?: () => number;
      onEvent?: (event: ControlEvent) => void;
      onState?: (runtime: string, state: { active: number; queued: number }, wait: QueueStages) => void;
    } = {},
  ) {}

  beginDrain(): void {
    this.draining = true;
    const error = new ExecutionGateError("draining", "execution gate is draining");
    if (this.exclusive?.phase === "pending") this.cancelExclusive(this.exclusive, error);
    for (const [runtime, state] of this.runtimes) {
      for (const entry of state.queue.splice(0)) this.reject(runtime, entry, error);
      this.emitState(runtime);
    }
  }

  quarantineRuntime(runtime: string): void {
    this.quarantinedRuntimes.add(runtime);
    const error = this.quarantineError(runtime);
    if (this.exclusive?.runtime === runtime && this.exclusive.phase === "pending") this.cancelExclusive(this.exclusive, error);
    for (const entry of this.runtimes.get(runtime)?.queue.splice(0) ?? []) this.reject(runtime, entry, error);
    this.emitState(runtime);
  }

  clearRuntimeQuarantine(runtime: string): void {
    if (this.quarantinedRuntimes.delete(runtime)) {
      this.emit("execution_request", runtime, "runtime_quarantine_cleared");
    }
  }

  isRuntimeQuarantined(runtime: string): boolean {
    return this.quarantinedRuntimes.has(runtime);
  }

  async acquire(runtime: string, policy: ExecutionPolicy, signal: AbortSignal, priority = 0, onQueued?: () => void): Promise<() => void> {
    return await this.acquireRequest(runtime, policy, signal, priority, undefined, onQueued);
  }

  async acquirePartition(runtime: string, partition: string, slots: number, policy: ExecutionPolicy, signal: AbortSignal, priority = 0, weight = 1, onQueued?: () => void): Promise<() => void> {
    if (!Number.isSafeInteger(weight) || weight < 1 || weight > Math.min(slots, policy.maxConcurrentRequests)) {
      throw new RangeError("execution requires more slots than the runtime or context pool supports");
    }
    return await this.acquireRequest(runtime, policy, signal, priority, { name: partition, slots, weight }, onQueued);
  }

  private async acquireRequest(runtime: string, policy: ExecutionPolicy, signal: AbortSignal, priority: number, partition?: Partition, onQueued?: () => void): Promise<() => void> {
    this.assertAvailable(runtime, signal);
    const state = this.state(runtime);
    if (this.hasCapacity(state, policy, partition)) return this.start(runtime, state, "started", partition, priority);
    if (state.queue.length >= policy.maxQueuedRequests) {
      this.emit("execution_request", runtime, "queue_full");
      throw new ExecutionGateError("queue_full", `runtime ${runtime} execution queue is full`, this.retryAfter(policy));
    }
    return await new Promise<() => void>((resolve, reject) => {
      const cancel = (error: ExecutionGateError) => {
        const index = state.queue.indexOf(entry);
        if (index < 0) return;
        state.queue.splice(index, 1);
        this.reject(runtime, entry, error);
        this.emitState(runtime);
      };
      const entry = this.waiter(policy, signal, priority, resolve, reject, cancel, partition);
      state.queue.push(entry);
      try { onQueued?.(); } catch { /* Observation only. */ }
      state.queue.sort((left, right) => right.priority - left.priority);
      this.emit("execution_request", runtime, "queued");
      this.emitState(runtime);
    });
  }

  async acquireExclusive(runtime: string, policy: ExecutionPolicy, signal: AbortSignal, priority = 0, onQueued?: () => void): Promise<() => void> {
    this.assertAvailable(runtime, signal);
    return await new Promise<() => void>((resolve, reject) => {
      const request = this.waiter(policy, signal, priority, resolve, reject, error => this.cancelExclusive(entry, error));
      const entry: ExclusiveEntry = { runtime, request, phase: "pending" };
      if (this.totals().active > 0) { try { onQueued?.(); } catch { /* Observation only. */ } }
      this.exclusive = entry;
      this.emit("execution_request", runtime, "exclusive_pending", undefined, priority);
      this.emitState(runtime);
      this.promoteExclusive();
    });
  }

  tryAcquire(runtime: string, policy: ExecutionPolicy, signal: AbortSignal, partition?: Partition): (() => void) | undefined {
    if (this.draining || this.exclusive || this.quarantinedRuntimes.has(runtime) || signal.aborted) return undefined;
    const state = this.state(runtime);
    if (!this.hasCapacity(state, policy, partition)) {
      this.emit("execution_request", runtime, "probe_busy");
      return undefined;
    }
    return this.start(runtime, state, "probe_started", partition);
  }

  snapshot(runtime: string): { active: number; queued: number } {
    const state = this.runtimes.get(runtime);
    const exclusive = this.exclusive?.runtime === runtime && this.exclusive.phase === "pending" ? 1 : 0;
    return { active: state?.active ?? 0, queued: (state?.queue.length ?? 0) + exclusive };
  }

  queueStages(runtime: string): QueueStages {
    const exclusive = this.exclusive?.runtime === runtime && this.exclusive.phase === "pending" ? 1 : 0;
    const state = this.runtimes.get(runtime);
    let contextPool = 0;
    for (const item of state?.queue ?? []) {
      if (item.partition && (state!.partitions.get(item.partition.name) ?? 0) + (item.partition.weight ?? 1) > item.partition.slots) contextPool++;
    }
    return { contextPool, runtime: (state?.queue.length ?? 0) - contextPool, exclusive };
  }

  /** No timers, promotions or admission changes. Includes the exclusive waiter. */
  monitoringSnapshot(runtime: string): { active: number; queued: number; oldestQueueWaitMs: number | null } {
    const state = this.runtimes.get(runtime);
    const waits = state?.queue.map(entry => entry.queuedAt) ?? [];
    if (this.exclusive?.runtime === runtime && this.exclusive.phase === "pending") waits.push(this.exclusive.request.queuedAt);
    return { active: state?.active ?? 0, queued: waits.length, oldestQueueWaitMs: waits.length ? Math.max(0, this.now() - Math.min(...waits)) : null };
  }

  totals(): { active: number; queued: number } {
    let active = 0;
    let queued = this.exclusive?.phase === "pending" ? 1 : 0;
    for (const state of this.runtimes.values()) {
      active += state.active;
      queued += state.queue.length;
    }
    return { active, queued };
  }

  private state(runtime: string): RuntimeGate {
    let state = this.runtimes.get(runtime);
    if (!state) {
      state = { active: 0, partitions: new Map(), queue: [] };
      this.runtimes.set(runtime, state);
    }
    return state;
  }

  private hasCapacity(state: RuntimeGate, policy: ExecutionPolicy, partition?: Partition): boolean {
    const weight = partition?.weight ?? 1;
    return state.active + weight <= policy.maxConcurrentRequests
      && (!partition || (state.partitions.get(partition.name) ?? 0) + weight <= partition.slots);
  }

  private start(runtime: string, state: RuntimeGate, result: string, partition?: Partition, priority?: number): () => void {
    const weight = partition?.weight ?? 1;
    state.active += weight;
    if (partition) state.partitions.set(partition.name, (state.partitions.get(partition.name) ?? 0) + weight);
    this.emit("execution_request", runtime, result, undefined, priority);
    this.emitState(runtime);
    let released = false;
    return () => {
      if (released) return;
      released = true;
      state.active -= weight;
      if (partition) {
        const active = state.partitions.get(partition.name)! - weight;
        if (active) state.partitions.set(partition.name, active);
        else state.partitions.delete(partition.name);
      }
      this.emit("execution_request", runtime, "completed");
      if (this.exclusive) this.promoteExclusive();
      else this.promote(runtime, state);
      this.emitState(runtime);
    };
  }

  private promote(runtime: string, state: RuntimeGate): void {
    if (this.draining || this.exclusive || this.quarantinedRuntimes.has(runtime)) return;
    for (let index = 0; index < state.queue.length;) {
      const entry = state.queue[index]!;
      const error = this.pendingError(entry);
      if (!error && !this.hasCapacity(state, entry.policy, entry.partition)) {
        index++;
        continue;
      }
      state.queue.splice(index, 1);
      if (error) {
        this.reject(runtime, entry, error);
        continue;
      }
      this.clearWaiter(entry);
      this.emit("execution_queue_seconds", runtime, "started", (this.now() - entry.queuedAt) / 1_000);
      entry.resolve(this.start(runtime, state, "started", entry.partition, entry.priority));
    }
  }

  private promoteExclusive(): void {
    const entry = this.exclusive;
    if (!entry || entry.phase !== "pending" || this.totals().active !== 0) return;
    const error = this.quarantinedRuntimes.has(entry.runtime) ? this.quarantineError(entry.runtime) : this.pendingError(entry.request);
    if (error) {
      this.cancelExclusive(entry, error);
      return;
    }
    this.clearWaiter(entry.request);
    entry.phase = "active";
    const state = this.state(entry.runtime);
    state.active++;
    this.emit("execution_queue_seconds", entry.runtime, "exclusive_started", (this.now() - entry.request.queuedAt) / 1_000);
    this.emit("execution_request", entry.runtime, "exclusive_started", undefined, entry.request.priority);
    this.emitState(entry.runtime);
    let released = false;
    entry.request.resolve(() => {
      if (released) return;
      released = true;
      state.active--;
      this.exclusive = undefined;
      this.emit("execution_request", entry.runtime, "exclusive_completed");
      this.emitState(entry.runtime);
      this.resumePromotions();
    });
  }

  private cancelExclusive(entry: ExclusiveEntry, error: ExecutionGateError): void {
    if (this.exclusive !== entry || entry.phase !== "pending") return;
    this.exclusive = undefined;
    this.reject(entry.runtime, entry.request, error);
    this.emitState(entry.runtime);
    this.resumePromotions();
  }

  private resumePromotions(): void {
    for (const [runtime, state] of this.runtimes) {
      if (!state.queue.length) continue;
      this.promote(runtime, state);
      this.emitState(runtime);
    }
  }

  private waiter(policy: ExecutionPolicy, signal: AbortSignal, priority: number, resolve: QueueEntry["resolve"],
    reject: QueueEntry["reject"], cancel: (error: ExecutionGateError) => void, partition?: Partition): QueueEntry {
    const queuedAt = this.now();
    const onAbort = () => cancel(this.cancellationError());
    const timeout = setTimeout(() => cancel(this.timeoutError(policy)), policy.queueTimeoutMs);
    timeout.unref?.();
    signal.addEventListener("abort", onAbort, { once: true });
    return { policy, signal, priority, resolve, reject, queuedAt, deadline: queuedAt + policy.queueTimeoutMs, onAbort, timeout, partition };
  }

  private clearWaiter(entry: QueueEntry): void {
    clearTimeout(entry.timeout);
    entry.signal.removeEventListener("abort", entry.onAbort);
  }

  private reject(runtime: string, entry: QueueEntry, error: ExecutionGateError): void {
    this.clearWaiter(entry);
    entry.reject(error);
    this.emit("execution_request", runtime, error.code === "request_cancelled" ? "cancelled" : error.code);
  }

  private pendingError(entry: QueueEntry): ExecutionGateError | undefined {
    if (entry.signal.aborted) return this.cancellationError();
    if (this.now() >= entry.deadline) return this.timeoutError(entry.policy);
  }

  private assertAvailable(runtime: string, signal: AbortSignal): void {
    if (this.draining) throw new ExecutionGateError("draining", "execution gate is draining");
    if (this.quarantinedRuntimes.has(runtime)) throw this.quarantineError(runtime);
    if (signal.aborted) throw this.cancellationError();
    if (this.exclusive) {
      throw new ExecutionGateError("exclusive_execution", `exclusive execution is reserved by runtime ${this.exclusive.runtime}`, 1);
    }
  }

  private cancellationError(): ExecutionGateError {
    return new ExecutionGateError("request_cancelled", "request was cancelled while waiting");
  }

  private quarantineError(runtime: string): ExecutionGateError {
    return new ExecutionGateError("runtime_quarantined", `runtime ${runtime} is quarantined pending backend stop confirmation`);
  }

  private timeoutError(policy: ExecutionPolicy): ExecutionGateError {
    return new ExecutionGateError("queue_timeout", `execution queue wait exceeded ${policy.queueTimeoutMs}ms`, this.retryAfter(policy));
  }

  private retryAfter(policy: ExecutionPolicy): number {
    return Math.max(1, Math.ceil(policy.queueTimeoutMs / 1_000));
  }

  private emit(name: string, runtime: string, result: string, value?: number, priority?: number): void {
    this.options.onEvent?.({ name, labels: { runtime, result, ...(priority === undefined ? {} : { priority: String(priority) }) }, value });
  }

  private emitState(runtime: string): void {
    this.options.onState?.(runtime, this.snapshot(runtime), this.queueStages(runtime));
  }

  private now(): number {
    return this.options.now?.() ?? performance.now();
  }
}
