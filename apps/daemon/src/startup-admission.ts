import type { AdmissionResult } from "@larm/core";
import type { ControlEvent } from "./controller";
import type { StartupGate } from "./startup-gate";

export class StartupAdmission {
  constructor(private readonly options: {
    gate: StartupGate;
    refresh: () => Promise<unknown>;
    reclaim: (evaluate: () => AdmissionResult, signal: AbortSignal) => Promise<void>;
    onEvent: (event: ControlEvent) => void;
    retry?: (signal: AbortSignal) => Promise<void>;
  }) {}

  async acquire(name: string, evaluate: () => AdmissionResult, signal: AbortSignal): Promise<() => void> {
    let lastReason: string | undefined;
    let gateWaitMs = 0;
    const waitingSince = performance.now();
    for (;;) {
      const queuedAt = performance.now();
      const release = await this.options.gate.acquire(signal);
      gateWaitMs += performance.now() - queuedAt;
      let admission: AdmissionResult;
      try {
        signal.throwIfAborted();
        await this.options.refresh();
        signal.throwIfAborted();
        admission = evaluate();
      } catch (error) {
        release();
        throw error;
      }
      if (admission.ok) {
        this.options.onEvent({ name: "startup_gate_wait_seconds", labels: { target: name }, value: gateWaitMs / 1_000 });
        this.options.onEvent({ name: "startup_admission_seconds", labels: { target: name }, value: (performance.now() - waitingSince) / 1_000 });
        return release;
      }
      release();
      if (lastReason !== admission.reason) {
        lastReason = admission.reason;
        this.options.onEvent({ name: "startup_resource_wait", labels: { target: name, reason: lastReason } });
      }
      if (admission.reason === "live_memory_exhausted") {
        signal.throwIfAborted();
        await this.options.reclaim(evaluate, signal);
      }
      await (this.options.retry ?? retryStartupAdmission)(signal);
    }
  }

  async run<T>(name: string, evaluate: () => AdmissionResult, signal: AbortSignal, work: () => Promise<T>): Promise<T> {
    const release = await this.acquire(name, evaluate, signal);
    const started = performance.now();
    try {
      signal.throwIfAborted();
      try { return await work(); }
      finally {
        try { await this.options.refresh(); }
        catch { this.options.onEvent({ name: "startup_postload_observation_failed", labels: { target: name } }); }
      }
    } finally {
      release();
      this.options.onEvent({ name: "startup_load_seconds", labels: { target: name }, value: (performance.now() - started) / 1_000 });
    }
  }
}

function retryStartupAdmission(signal: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    const abort = () => { clearTimeout(timer); reject(signal.reason); };
    const timer = setTimeout(() => { signal.removeEventListener("abort", abort); resolve(); }, 250);
    signal.addEventListener("abort", abort, { once: true });
    if (signal.aborted) abort();
  });
}
