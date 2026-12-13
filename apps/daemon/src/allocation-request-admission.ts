import type { ServiceMemoryReservation } from "@larm/core";
import {
  admittedAllocation,
  getRuntime,
  type Allocation,
  type AllocationRequest,
  type AllocationBinding,
  type ClusterState,
  type Registry,
  type RuntimeReleaseDefinition,
} from "@larm/core";
import {
  planAllocationCapacity,
  type AllocationCapacityPlan,
} from "./allocation-admission-planner";
import {
  resolveAllocationBindings,
  type AllocationBindingResolution,
  type AllocationRuntimeConstraints,
} from "./allocation-binding-resolver";
import { hasAllocationResourceConflict } from "./allocation-admission";
import { planAllocationPreemption } from "./allocation-preemption";

type BindingFailure = Extract<AllocationBindingResolution, { ok: false }>;
type CapacityFailure = Extract<AllocationCapacityPlan, { ok: false }>;
type AdmissionFailure = BindingFailure | CapacityFailure | {
  ok: false;
  result: {
    status: 409;
    body: { error: { code: "runtime_transition_in_progress" | "deployment_in_progress"; message: string } };
  };
};

export type AllocationRequestAdmission =
  | AdmissionFailure
  | {
    ok: true;
    bindings: AllocationBinding[];
    capabilities: string[];
    runtimeIds: string[];
    waiting: boolean;
    victims: readonly Allocation[];
  };

export function planAllocationRequestAdmission(input: {
  registry: Registry;
  request: AllocationRequest;
  runtimeConstraints?: AllocationRuntimeConstraints;
  getState: () => ClusterState;
  getAllocations: () => Allocation[];
  isLifecycleReserved: (runtimeId: string) => boolean;
  isRuntimeMutating?: (runtimeId: string) => boolean | undefined;
  providerSwitchHoldUntil: (runtimeIds: string[], priority: number) => number | undefined;
  lowerPriorityConflicts: (priority: number, runtimeIds: string[], allocations: readonly Allocation[]) => Allocation[];
  getRuntimeRelease?: (runtimeId: string) => string | undefined;
  getRuntimeReleaseDefinition?: (runtimeId: string) => RuntimeReleaseDefinition | undefined;
  serviceReservations?: readonly ServiceMemoryReservation[];
  requireFreshTelemetry: boolean;
  telemetryMaxAgeMs: number;
  now: () => number;
  onRejected: (reason: string, route?: string) => void;
}): AllocationRequestAdmission {
  const bindingResolution = resolveAllocationBindings({
    registry: input.registry,
    state: input.getState(),
    request: input.request,
    runtimeConstraints: input.runtimeConstraints,
    getRuntimeRelease: input.getRuntimeRelease,
    getRuntimeReleaseDefinition: input.getRuntimeReleaseDefinition,
    onRejected: input.onRejected,
  });
  if (!bindingResolution.ok) return bindingResolution;

  const runtimeIds = [...new Set(bindingResolution.bindings.map((binding) => binding.runtime))];
  const lifecycleRuntimeIds = new Set(runtimeIds);
  for (const runtimeId of runtimeIds) {
    const swapGroup = getRuntime(input.registry, runtimeId)?.policy.swapGroup;
    if (!swapGroup) continue;
    for (const peer of input.registry.runtimes) {
      if (peer.policy.swapGroup === swapGroup) lifecycleRuntimeIds.add(peer.id);
    }
  }
  const transitioningRuntime = [...lifecycleRuntimeIds].find(input.isLifecycleReserved);
  const priority = input.request.priority ?? 0;
  const waitsForCapacity = input.request.capacityPolicy === "wait";
  const providerSwitchHoldUntil = input.providerSwitchHoldUntil(runtimeIds, priority);
  const allocations = input.getAllocations();
  const conflicts = (remaining: readonly Allocation[]) => hasAllocationResourceConflict(
    input.registry, remaining, runtimeIds, allocation => admittedAllocation(allocation.status), false,
  );
  const conflictsWithAdmitted = conflicts(allocations);
  if (transitioningRuntime && !(waitsForCapacity && conflictsWithAdmitted)) {
    input.onRejected("runtime_transition_in_progress");
    return {
      ok: false,
      result: {
        status: 409,
        body: {
          error: {
            code: "runtime_transition_in_progress",
            message: `runtime ${transitioningRuntime} is changing lifecycle state`,
          },
        },
      },
    };
  }
  const mutatingRuntime = [...lifecycleRuntimeIds].find((runtimeId) =>
    input.isRuntimeMutating?.(runtimeId)
  );
  if (mutatingRuntime) {
    input.onRejected("deployment_in_progress");
    return {
      ok: false,
      result: {
        status: 409,
        body: {
          error: {
            code: "deployment_in_progress",
            message: `runtime ${mutatingRuntime} is being updated`,
          },
        },
      },
    };
  }

  const state = input.getState();
  const { result: capacityPlan, victims } = planAllocationPreemption(
    allocations,
    () => transitioningRuntime || providerSwitchHoldUntil !== undefined
      ? [] : input.lowerPriorityConflicts(priority, runtimeIds, allocations),
    remaining => planAllocationCapacity({
    registry: input.registry,
    state,
    allocations: remaining,
    runtimeIds,
    priority,
    capacityPolicy: waitsForCapacity ? "wait" : "reject",
    conflictsWithAdmitted: conflicts(remaining),
    transitioningRuntime,
    providerSwitchHoldUntil,
    serviceReservations: input.serviceReservations,
    requireFreshTelemetry: input.requireFreshTelemetry,
    telemetryMaxAgeMs: input.telemetryMaxAgeMs,
    ...(input.requireFreshTelemetry ? { now: input.now() } : {}),
    }),
    result => result.ok && !result.waiting,
  );
  if (!capacityPlan.ok) {
    input.onRejected(capacityPlan.reason);
    return capacityPlan;
  }
  return {
    ok: true,
    bindings: bindingResolution.bindings,
    capabilities: bindingResolution.capabilities,
    runtimeIds,
    waiting: capacityPlan.waiting,
    victims,
  };
}
