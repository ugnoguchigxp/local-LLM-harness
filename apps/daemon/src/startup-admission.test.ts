import { expect, test } from "bun:test";
import type { AdmissionResult } from "@larm/core";
import { StartupAdmission } from "./startup-admission";
import { StartupGate } from "./startup-gate";

test("memory wait releases the physical startup gate and retries reclamation", async () => {
  const gate = new StartupGate();
  const firstWait = Promise.withResolvers<void>();
  const resume = Promise.withResolvers<void>();
  const calls: string[] = [];
  let recoveries = 0;
  const admission = new StartupAdmission({
    gate, refresh: async () => {},
    reclaim: async () => { recoveries++; },
    onEvent: event => calls.push(`${event.name}:${event.labels?.target}`),
    retry: async () => {
      firstWait.resolve();
      await resume.promise;
    },
  });
  const signal = new AbortController().signal;
  const evaluate = (): AdmissionResult => recoveries < 2
    ? { ok: false, reason: "live_memory_exhausted", message: "fixture memory pressure", nodes: [] }
    : { ok: true, nodes: [] };
  const llm = admission.run("llm", evaluate, signal, async () => { calls.push("load:llm"); });
  await firstWait.promise;
  await admission.run("tts", () => ({ ok: true, nodes: [] }), signal, async () => { calls.push("load:tts"); });
  expect(calls).toContain("load:tts");
  expect(calls).not.toContain("load:llm");
  resume.resolve();
  await llm;
  expect(recoveries).toBe(2);
  expect(calls.filter(value => value === "startup_resource_wait:llm")).toHaveLength(1);
  expect(calls).toContain("load:llm");
});

test("cancellation during an earlier physical load prevents the queued worker from starting", async () => {
  const gate = new StartupGate();
  const release = await gate.acquire();
  const controller = new AbortController();
  const admission = new StartupAdmission({ gate, refresh: async () => {}, reclaim: async () => {}, onEvent: () => {} });
  let started = false;
  const queued = admission.run("tts", () => ({ ok: true, nodes: [] }), controller.signal, async () => { started = true; });
  controller.abort(new Error("cancelled"));
  await expect(queued).rejects.toThrow("cancelled");
  release();
  expect(started).toBe(false);
});
