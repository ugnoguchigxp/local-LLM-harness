import { speechWebsocket } from "./speech-socket";
import { VideoManager } from "./video-manager";
import { OnDemandExecution } from "@larm/core";
import { StartupGate } from "./startup-gate";
import { StartupAdmission } from "./startup-admission";
import { DoclingFileSocket } from "@larm/backends";
import { admitLiveMemory, admitRuntimeStartupMemory } from "@larm/core";
import { pythonImageNormalizer } from "@larm/backends";
import { ImageImportManager } from "./image-import-manager";
import { MediaVariantBusyError, MediaVariantResourceError } from "@larm/backends";
import { MeshManager } from "./mesh-manager";
import { MeshStore } from "./mesh-store";
import { OnDemandMeshProvider } from "./mesh-provider";
import { agentPrincipal } from "./agent-connection-controller";
import { observabilityFromEnvironment } from "./observability";
import { LocalUsageRetentionStore } from "@larm/backends";
import { startProcessMetrics } from "./process-metrics";
import { MonitoringService } from "./monitoring";
import { LinuxMonitoringSampler, KernelMonitoringReader } from "@larm/backends";
import { LocalServiceManager } from "./local-service-manager";
import { z } from "zod";
import { parseLocalServices, ServiceResourceLedger, ServiceMemoryAdmissionError, primaryNode } from "@larm/core";
import { LocalServiceSystemdBackend, SystemdProcessBackend, LocalServiceRoutingBackend, LocalServiceFileJournal } from "@larm/backends";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { parse } from "yaml";
import { LARM_VERSION, imageModelConfigSchema, mediaPolicySchema, validateMediaPolicyPorts } from "@larm/core";
import {
  createRuntimeBackend,
  LocalArtifactStore,
  LocalRuntimeReleaseStateStore,
  LinuxNodeTelemetry,
  LocalInferenceAuditStore,
  LocalContextMetadataStore,
  LocalContextSourceStore,
  LlamaContextTokenizer,
  LlamaContextSlotEraseAdapter,
  LocalPersonalStateJournal,
  MediaVariantManager,
} from "@larm/backends";
import { createAppComponents } from "./app";
import { ArtifactManager } from "./artifact-manager";
import { parseDaemonConfig } from "./config";
import { ControlPlane, type ControlEvent } from "./controller";
import { MetricsRegistry, RequestTracker, publishNodeTelemetry } from "./metrics";
import { Observer } from "./observer";
import { createBootEpoch, loadReleaseCommit } from "./identity";
import { ExecutionGate } from "./execution-gate";
import { RuntimeReleaseManager } from "./runtime-release-manager";
import { loadCatalogGeneration } from "./catalog-generation";
import { MutationCoordinator } from "./mutation-coordinator";
import {
  FileInferenceAuditRecorder,
  loadInferenceAuditKey,
} from "./inference-audit";
import { ContextController } from "./context-controller";
import { PersonalStateController } from "./personal-state-controller";
import { GatewayLifecycle, type GatewayLifecycleState } from "./gateway-lifecycle";
import { gatewayStartupVerificationIntent, verifyGatewayStartup } from "./gateway-startup";
import { AceStepMusicProvider, MusicGenerationManager, OnDemandMusicProvider } from "./music-manager";
import { RoutedMusicProvider } from "./music-routing";
import { StableAudioMusicProvider } from "./stable-audio-provider";
import { ImageArtifactManager } from "./image-artifact-manager";
import { ImageGenerationProvider } from "./image-generation-provider";
import { ComputeManager } from "./compute/manager";
import { LinuxCpuComputeExecutor } from "@larm/backends";

const config = parseDaemonConfig();
const catalogGeneration = loadCatalogGeneration({
  configDir: config.configDir,
  artifactManifestPath: config.artifactManifestPath,
  releaseCatalogPath: config.releaseCatalogPath,
});
const { registry, artifacts, releases: runtimeReleases } = catalogGeneration;
const identity = {
  version: LARM_VERSION,
  releaseCommit: loadReleaseCommit(process.env.LARM_RELEASE_MANIFEST),
  configRevision: catalogGeneration.revision,
  bootEpoch: createBootEpoch(),
};

const monitoring = new MonitoringService(registry, identity.bootEpoch, {
  startedAt: new Date(Date.now() - process.uptime() * 1000).toISOString(),
  startedMonotonic: performance.now() - process.uptime() * 1000,
  sampler: new LinuxMonitoringSampler({ nodeId: primaryNode(registry.nodes, registry.runtimes).id, artifacts }),
  kernel: new KernelMonitoringReader(),
});

const backend = createRuntimeBackend(registry.runtimes, { llamaSwap: { onModelLoad: (runtime, state) => monitoring.capture({ name: "runtime_model_load", labels: { runtime, state } }) } });
const serviceLedger = new ServiceResourceLedger();
let localServiceManager: LocalServiceManager | undefined;
let localServicePrincipals: { id: string; token: string; services: string[] }[] | undefined;
const metrics = new MetricsRegistry();
const observability = observabilityFromEnvironment(metrics);
const stopProcessMetrics = observability ? startProcessMetrics(metrics) : () => {};
const observer = new Observer(registry, backend, {
  graceMs: config.graceMs,
  telemetry: new LinuxNodeTelemetry({ utilization: observability !== undefined }),
  onTelemetry: telemetry => publishNodeTelemetry(metrics, telemetry),
});
const startupGate = new StartupGate();
const onDemandExecution = new OnDemandExecution();
const startupAdmission = new StartupAdmission({
  gate: startupGate,
  refresh: async () => {
    try { await observer.refresh(); }
    catch (error) { observer.invalidate(); throw error; }
  },
  reclaim: (evaluateAdmission, signal) => control.reclaimMemory({ evaluateAdmission, signal }),
  onEvent: event => observeEvent(event),
});
function evaluateStartupMemory(node: string, accelerator: boolean) {
  return admitLiveMemory({ state: observer.getState(), node, now: Date.now(),
    maxAgeMs: config.telemetryMaxAgeMs, accelerator,
    safetyFloorBytes: (registry.nodes.find(n => n.id === node)?.resources.reservedMemoryGB ?? 16) * 1024 ** 3 });
}
const requestTracker = new RequestTracker();
const mutationCoordinator = new MutationCoordinator(observability);
let control: ControlPlane;
const writeEvent = (event: ControlEvent) => {
  monitoring.capture(event);
  console.log(JSON.stringify({
    timestamp: new Date().toISOString(),
    event: event.name,
    ...event.labels,
    ...(event.value === undefined ? {} : { value: event.value }),
  }));
};
const gatewayStates: GatewayLifecycleState[] = ["starting", "verifying", "ready", "draining", "failed"];
const gatewayLifecycle = new GatewayLifecycle({
  bootEpoch: identity.bootEpoch,
  configRevision: identity.configRevision,
  onTransition: (transition) => {
    for (const state of gatewayStates) {
      metrics.setGauge("gateway_readiness", { state }, transition.to === state ? 1 : 0);
    }
    writeEvent({
      name: "gateway_readiness_transition",
      labels: {
        from: transition.from,
        to: transition.to,
        reason: transition.reason,
        bootEpoch: transition.bootEpoch,
        configRevision: transition.configRevision,
        ...(transition.listener ? { listener: transition.listener } : {}),
      },
    });
  },
});
metrics.setGauge("gateway_readiness", { state: "starting" }, 1);
writeEvent({
  name: "daemon_starting",
  labels: {
    bootEpoch: identity.bootEpoch,
    configRevision: identity.configRevision,
    releaseCommit: identity.releaseCommit,
  },
});
let inferenceAuditStore: LocalInferenceAuditStore | undefined;
let inferenceAuditRecorder: FileInferenceAuditRecorder | undefined;
if (config.inferenceAuditMode === "full-required") {
  const key = await loadInferenceAuditKey(config.inferenceAuditKeyFile);
  inferenceAuditStore = new LocalInferenceAuditStore({
    root: config.inferenceAuditRoot,
    key,
    retentionMs: config.inferenceAuditRetentionMs,
    maxBytes: config.inferenceAuditMaxBytes,
    minFreeBytes: config.inferenceAuditMinFreeBytes,
    maxResponseBytes: config.inferenceAuditMaxResponseBytes,
  });
  key.fill(0);
  await inferenceAuditStore.initialize();
  const initialPrune = await inferenceAuditStore.prune();
  writeEvent({
    name: "inference_audit_pruned",
    labels: {
      expired: String(initialPrune.expired),
      capacity: String(initialPrune.capacity),
      interrupted: String(initialPrune.interrupted),
    },
  });
  inferenceAuditRecorder = new FileInferenceAuditRecorder({
    store: inferenceAuditStore,
    materializationTimeoutMs: config.inferenceAuditMaterializationTimeoutMs,
  });
}
const observeEvent = (event: ControlEvent) => {
  metrics.record(event);
  if (event.name.startsWith("allocation_")) {
    metrics.setGauge(
      "active_allocations",
      {},
      control?.getActiveAllocationCount() ?? 0,
    );
  }
  writeEvent(event);
};
const executionGate = new ExecutionGate({
  onEvent: observeEvent,
  onState: (runtime, state, stages) => {
    metrics.setGauge("execution_active", { runtime }, state.active);
    metrics.setGauge("execution_queued", { runtime }, state.queued);
    metrics.setGauge("execution_queued_context_pool", { runtime }, stages.contextPool);
    metrics.setGauge("execution_queued_runtime", { runtime }, stages.runtime);
    metrics.setGauge("execution_queued_exclusive", { runtime }, stages.exclusive);
  },
});
const artifactStore = new LocalArtifactStore({
  stagingRoot: config.artifactStagingRoot,
  rollbackRoot: config.artifactRollbackRoot,
  stateRoot: config.artifactStateRoot,
});
let artifactManager: ArtifactManager;
let runtimeReleaseManager: RuntimeReleaseManager;
control = new ControlPlane(registry, backend, observer, {
  beginProviderWorkload: () => onDemandExecution.enter(),
  admitOnDemand: () => onDemandExecution.check(),
  observability,
  bootEpoch: identity.bootEpoch,
  idleTtlMs: config.idleTtlMs,
  startupTimeoutMs: config.startupTimeoutMs,
  pollIntervalMs: config.pollIntervalMs,
  historyLimit: config.historyLimit,
  maxActiveAllocations: config.activeAllocationLimit,
  stateMaxAgeMs: config.stateMaxAgeMs,
  withStartup: (runtime, signal, work) => {
    const finish = onDemandExecution.enter();
    const bounded = signal ?? AbortSignal.timeout(config.startupTimeoutMs);
    const node = registry.nodes.find(item => item.id === runtime.node)!;
    return startupAdmission.run(runtime.id, () => admitRuntimeStartupMemory({
      runtime, node, state: observer.getState(), now: Date.now(), maxAgeMs: config.telemetryMaxAgeMs,
    }), bounded, work).finally(finish);
  },
  requireFreshTelemetry: true,
  telemetryMaxAgeMs: config.telemetryMaxAgeMs,
  getCatalogRevision: () => catalogGeneration.revision,
  getRuntimeRelease: (runtimeId) => runtimeReleaseManager?.getActiveRelease(runtimeId),
  getRuntimeReleaseDefinition: (runtimeId) => {
    const active = runtimeReleaseManager?.getActiveRelease(runtimeId);
    return active ? runtimeReleases.find((release) => release.id === active) : undefined;
  },
  isRuntimeMutating: (runtimeId) => artifactManager?.isRuntimeMutating(runtimeId) ?? false,
  onEvent: observeEvent,
  deploymentCoordinator: {
    ensureRuntime: (runtimeId, allocationId, onPhase, signal) =>
      artifactManager.ensureRuntime(runtimeId, allocationId, onPhase, signal),
  },
});
if (config.localServicesEnabled) {
  const definitions = parseLocalServices(parse(readFileSync(config.localServicesFile, "utf8")), registry.nodes.map(n => n.id));
  if (definitions.some(d => d.node !== registry.nodes[0]?.id)) throw new Error("local services only support the local host");
  localServicePrincipals = z.array(z.object({ id: z.string().min(1).max(128), token: z.string().min(32).max(4096), services: z.array(z.string()).min(1) }).strict()).min(1).max(100).parse(JSON.parse(readFileSync(config.localServicesPrincipals, "utf8")));
  if (new Set(localServicePrincipals.map(p => p.id)).size !== localServicePrincipals.length || new Set(localServicePrincipals.map(p => p.token)).size !== localServicePrincipals.length) throw new Error("duplicate local service principal");
  localServiceManager = new LocalServiceManager(definitions, new LocalServiceRoutingBackend(new LocalServiceSystemdBackend({ secretRoot: config.localServicesSecrets, observationRoot: config.localServicesObservations }), new SystemdProcessBackend({ secretRoot: config.localServicesSecrets, observationRoot: config.localServicesObservations, requestRoot: config.localServicesRequests })), {
    bootEpoch: identity.bootEpoch, journal: new LocalServiceFileJournal(config.localServicesJournal), ledger: serviceLedger,
    reserve: () => {},
    runStartup: (d, work) => {
      const signal = AbortSignal.timeout(d.readiness.timeoutSeconds * 1000);
      const finish = onDemandExecution.enter();
      return startupAdmission.run(d.id, () => evaluateStartupMemory(d.node, d.resources.gpuAccess), signal, work).finally(finish);
    },
    onEvent: (name, service, reason) => observeEvent({ name, labels: { service, ...(reason ? { reason } : {}) } }),
  });
  await localServiceManager.initialize();
}
metrics.setGauge("active_allocations", {}, 0);
artifactManager = new ArtifactManager(
  artifacts,
  registry,
  artifactStore,
  backend,
  observer,
  {
    activeAllocations: () => control.getAllocations(),
    isRuntimeTransitioning: (runtimeId) => control.isRuntimeTransitioning(runtimeId),
    historyLimit: config.historyLimit,
    maxPendingOperations: config.artifactOperationLimit,
    runtimeArtifacts: (runtimeId) => runtimeReleaseManager?.getRuntimeArtifacts(runtimeId),
    additionalArtifactOwners: runtimeReleases.map((release) => ({
      runtimeId: release.runtime,
      artifactIds: release.artifacts,
    })),
    onEvent: observeEvent,
    mutationCoordinator,
    onOperationState: (active) => metrics.setGauge("artifact_operations_active", {}, active),
  },
);
await artifactManager.initialize();
runtimeReleaseManager = new RuntimeReleaseManager(
  runtimeReleases,
  artifactManager,
  new LocalRuntimeReleaseStateStore(config.artifactStateRoot),
  Date.now,
  (runtimeId) => observer.getState().runtimes.find((runtime) => runtime.id === runtimeId),
);
await runtimeReleaseManager.initialize();
await observer.tick();

const contextSourceStore = new LocalContextSourceStore(config.contextSourceRoot);
const contextTokenizer = new LlamaContextTokenizer();
const contextController = new ContextController({
  enabled: config.contextEnabled,
  registry,
  releases: runtimeReleases,
  metadataStore: new LocalContextMetadataStore(config.contextMetadataRoot),
  sourceProvider: contextSourceStore,
  tokenizer: contextTokenizer,
  getState: () => observer.getState(),
  getAllocation: (id) => control.getAllocation(id),
  getActiveRelease: (runtime) => runtimeReleaseManager.getActiveRelease(runtime),
  isDraining: () => control.isDraining(),
  stateMaxAgeMs: config.stateMaxAgeMs,
  sourceMaxBytes: config.contextSourceMaxBytes,
  sourceMaxTotalBytes: config.contextSourceMaxTotalBytes,
  materializedMaxBytes: config.contextMaterializedMaxBytes,
  idempotencyTtlMs: config.idempotencyTtlMs,
  idempotencyLimit: config.idempotencyLimit,
  onEvent: observeEvent,
});
const updateContextMetrics = async () => {
  const statuses = contextController.statuses().runtimes;
  const states = [
    "DISABLED",
    "INELIGIBLE",
    "STANDBY",
    "STARTING",
    "ACTIVE",
    "BUSY",
    "DRAINING",
    "DEGRADED",
  ] as const;
  for (const status of statuses) {
    for (const state of states) {
      metrics.setGauge(
        "context_activation_state",
        { runtime: status.runtime, release: status.release ?? "none", state },
        status.state === state ? 1 : 0,
      );
    }
  }
  metrics.setGauge(
    "context_active_runtimes",
    {},
    statuses.filter((status) => status.state === "ACTIVE" || status.state === "BUSY").length,
  );
};
if (config.contextEnabled) {
  await contextController.initialize();
  await contextController.refreshRuntimeProbes();
  await updateContextMetrics();
}

const personalStateController = new PersonalStateController({
  enabled: config.personalStateEnabled,
  journal: new LocalPersonalStateJournal(config.personalStateJournalRoot),
  context: contextController,
  sourceStore: contextSourceStore,
  tokenizer: contextTokenizer,
  auditStore: inferenceAuditStore,
  slotAdapter: new LlamaContextSlotEraseAdapter(),
  sourceMaxBytes: config.contextSourceMaxBytes,
  sourceMaxTotalBytes: config.contextSourceMaxTotalBytes,
  receiptTtlMs: config.personalStateReceiptTtlMs,
  quarantineRuntime: (runtime) => executionGate.quarantineRuntime(runtime),
  clearRuntimeQuarantine: (runtime) => executionGate.clearRuntimeQuarantine(runtime),
});
await personalStateController.initialize();

const startupProbeToken = crypto.randomUUID();
const mediaPolicy = mediaPolicySchema.parse(parse(readFileSync(join(config.configDir, "runtime-variants.yaml"), "utf8")));
validateMediaPolicyPorts(mediaPolicy, registry.runtimes, observer.getState().node.id);
const imageEndpoint = config.imageProviderEndpoint ?? new URL(mediaPolicy.variants.image.healthUrl).origin;
const imageModels = imageModelConfigSchema.parse(JSON.parse(readFileSync(join(config.configDir, "image-models.json"), "utf8")));
if (mediaPolicy.variants.image.defaultModel !== imageModels.defaultModel
  || JSON.stringify([...(mediaPolicy.variants.image.models ?? [])].sort()) !== JSON.stringify(Object.keys(imageModels.models).sort())) {
  throw new Error("image runtime policy and image model configuration must select the same models and primary");
}
const stableAudioEndpoint = new URL(mediaPolicy.variants["stable-audio"].healthUrl).origin;
const musicEndpoint = config.musicProviderEndpoint ?? new URL(mediaPolicy.variants.music.healthUrl).origin;
const mediaVariants = new MediaVariantManager({
  acquireStartup: (signal, variant) => {
    if (variant !== "video") onDemandExecution.check();
    return startupAdmission.acquire(variant, () => evaluateStartupMemory(observer.getState().node.id, true), signal);
  },
  afterStart: async () => { await observer.refresh(); },
  afterStop: () => {},
  script: new URL("../../../deploy/local-node/scripts/runtime-variant.sh", import.meta.url).pathname,
  idleTtlMs: { video: 0, "stable-audio": 0, mesh: 0, image: mediaPolicy.variants.image.idleTtlSeconds * 1_000, music: mediaPolicy.variants.music.idleTtlSeconds * 1_000 },
});
// Recover orphan workers without making the public API depend on media permissions.
await Promise.all(["image", "music", "stable-audio", ...(mediaPolicy.variants.video ? ["video"] : []), ...(mediaPolicy.variants.mesh ? ["mesh"] : [])].map(async (variant) => {
  const unit = variant === "video" ? "larm-video-hyperflow.service" : variant === "image" ? "larm-image-qwen21.service" : variant === "mesh" ? "larm-mesh-trellis2.service" : variant === "stable-audio" ? "larm-audio-stable.service" : "larm-music-ace-step.service";
  const observed = Bun.spawn(["systemctl", "show", unit, "--property=ActiveState", "--value"], { stdout: "pipe", stderr: "ignore" });
  const state = (await new Response(observed.stdout).text()).trim();
  if (await observed.exited === 0 && state === "inactive") return;
  const child = Bun.spawn([new URL("../../../deploy/local-node/scripts/runtime-variant.sh", import.meta.url).pathname, "stop", variant], { stdout: "ignore", stderr: "pipe" });
  const detail = await new Response(child.stderr).text();
  if (await child.exited !== 0) {
    mediaVariants.quarantine();
    if (variant === "video") onDemandExecution.quarantine();
    console.error(`media recovery failed for ${variant}: ${detail.trim()}`);
  }
}));
const musicManager = musicEndpoint
  ? new MusicGenerationManager(new RoutedMusicProvider(new OnDemandMusicProvider(new AceStepMusicProvider({
    endpoint: musicEndpoint,
    apiKey: config.musicProviderApiKey,
    pollIntervalMs: config.musicPollIntervalMs,
    maxAudioBytes: config.musicMaxAudioBytes,
    upstreamOutputRoot: config.musicUpstreamOutputRoot,
  }), mediaVariants), new OnDemandMusicProvider(new StableAudioMusicProvider({
    endpoint: stableAudioEndpoint, maxAudioBytes: config.musicMaxAudioBytes,
  }), mediaVariants, "stable-audio")), {
    artifactRoot: config.musicArtifactRoot,
    captureAdmission: () => {
      const usage = control.usage;
      const owner = usage?.owner;
      return () => usage?.run(owner, () => usage.check());
    },
    beginWorkload: () => {
      control.usage?.check();
      const finishUsage = control.usage?.protection.begin(control.usage.owner);
      const finishTracked = requestTracker.begin();
      return () => { try { finishTracked(); } finally { finishUsage?.(); } };
    },
    onMonitoringTransition: (id, state, reason) => monitoring.media("music", id, state, reason),
    concurrency: 1,
    retentionMs: config.musicArtifactRetentionMs,
    wavRetentionMs: config.musicWavRetentionMs,
    maxArtifactBytes: config.musicArtifactMaxBytes,
    favoriteMaxArtifactBytes: config.musicFavoriteMaxBytes,
    pruneIntervalMs: config.musicPruneIntervalMs,
  })
  : undefined;
// Media recovery above has stopped orphan workers; discard their temporary audio.
if (mediaVariants.available) await musicManager?.provider.unload();
await musicManager?.initialize();
const imageArtifactManager = new ImageArtifactManager(config.imageArtifactRoot, {
  maxBytes: config.imageArtifactMaxBytes,
  targetBytes: config.imageArtifactTargetBytes,
  pruneIntervalMs: config.imagePruneIntervalMs,
});
await imageArtifactManager.initialize();
const imageImportManager = new ImageImportManager(imageArtifactManager, pythonImageNormalizer(config.imageImportPython));
await imageImportManager.initialize();
if (!imageImportManager.ready) console.warn("image import journal unavailable; imports disabled, saved images retained");
const imageGenerationProvider = imageEndpoint
  ? new ImageGenerationProvider(imageEndpoint, mediaVariants, imageModels, fetch,
    async (id) => Boolean(await imageArtifactManager.content(id)), () => requestTracker.begin(), (id, state, reason) => monitoring.media("image", id, state, reason))
  : undefined;
const meshManager = mediaPolicy.variants.mesh ? new MeshManager(
  new MeshStore(config.meshArtifactRoot, { maxBytes: config.meshArtifactMaxBytes, freeFloorBytes: config.meshFreeFloorBytes,
    workBytes: config.meshWorkBytes, sameDeviceRoots: [config.imageArtifactRoot, config.musicArtifactRoot] }),
  new OnDemandMeshProvider(mediaVariants, new URL(mediaPolicy.variants.mesh.healthUrl).origin, imageGenerationProvider), {
    workerAvailable: () => mediaVariants.available,
    copyImage: (id) => imageArtifactManager.copyForMesh(id),
    admission: () => control.usage?.check(),
    captureWorkload: () => {
      const usage = control.usage, owner = usage?.owner;
      return {
        admit: () => usage?.run(owner, () => usage.check()),
        begin: () => {
          const finishUsage = usage?.run(owner, () => { usage.check(); return usage.protection.begin(owner); });
          const finishTracked = requestTracker.begin();
          return () => { try { finishTracked(); } finally { finishUsage?.(); } };
        },
      };
    },
  }) : undefined;
await meshManager?.initialize();
let computeManager: ComputeManager | undefined;
if (config.computeEnabled) {
  try {
    computeManager = new ComputeManager({ root: config.computeRoot,
      executor: new LinuxCpuComputeExecutor({ runtimeRoot: config.computeRuntimeRoot,
        stateRoot: config.computeRoot,
        runner: new URL("../../compute-cpu/runner.py", import.meta.url).pathname,
        requirements: new URL("../../compute-cpu/requirements.txt", import.meta.url).pathname,
      }),
    });
    await computeManager.initialize();
  } catch {
    await computeManager?.close().catch(() => undefined);
    computeManager = undefined;
    console.warn("CPU compute unavailable: initialization_failed");
  }
}

onDemandExecution.addBusyCheck(() => requestTracker.count() > 0 || startupGate.busy || mediaVariants.isOccupied()
  || (meshManager?.busy ?? false) || (computeManager?.busy ?? false)
  || control.getAllocations().some(a => ["pending", "starting", "waiting"].includes(a.status))
  || (localServiceManager?.hasActiveLeases() ?? false)
  || (localServiceManager?.list().some(s => s.state === "starting" || s.state === "ready" && (!s.activityFresh || s.busy !== false)) ?? false));
const videoManager = mediaPolicy.variants.video ? new VideoManager({
  root: config.videoArtifactRoot, endpoint: new URL(mediaPolicy.variants.video.healthUrl).origin,
  variants: mediaVariants, execution: onDemandExecution,
  admission: () => control.usage?.check(), beginWorkload: () => requestTracker.begin(),
}) : undefined;
try { await videoManager?.initialize(); }
catch { if (!mediaVariants.available) onDemandExecution.quarantine(); console.error("video journal unavailable; video generation disabled"); }

const appComponents = createAppComponents({
  videoManager,
  onDemandExecution,
  computeManager,
  computePublicOrigin: config.computePublicOrigin,
  monitoring,
  observability,
  registry,
  getState: () => observer.getState(),
  control,
  apiToken: config.apiToken,
  promptRetentionKey: config.promptRetentionKey,
  protectedConsumerToken: config.protectedConsumerToken,
  allowAnonymousAgentConnections: config.allowAnonymousAgentConnections,
  serviceHarnessAuthEnabled: config.serviceHarnessAuthEnabled,
  managementToken: config.managementToken,
  localServiceManager,
  localServicePrincipals,
  doclingFiles: config.doclingFilesSocket ? new DoclingFileSocket(config.doclingFilesSocket) : undefined,
  artifactManager,
  runtimeReleaseManager,
  metrics,
  requestTracker,
  controlMaxBodyBytes: config.controlMaxBodyBytes,
  gatewayMaxBodyBytes: config.gatewayMaxBodyBytes,
  embeddingMaxBodyBytes: config.embeddingMaxBodyBytes,
  speechMaxBodyBytes: config.speechMaxBodyBytes,
  gatewayTimeoutMs: config.gatewayTimeoutMs,
  stateMaxAgeMs: config.stateMaxAgeMs,
  onEvent: writeEvent,
  identity,
  executionGate,
  idempotencyTtlMs: config.idempotencyTtlMs,
  idempotencyLimit: config.idempotencyLimit,
  agentConnectionCatalog: catalogGeneration.agentConnections,
  connectionSigningKey: config.connectionSigningKey,
  connectionReadyTimeoutMs: config.connectionReadyTimeoutMs,
  providerProbeTimeoutMs: config.providerProbeTimeoutMs,
  connectionPollIntervalMs: config.pollIntervalMs,
  connectionHistoryLimit: config.historyLimit,
  inferenceAuditMode: config.inferenceAuditMode,
  inferenceAuditRetentionMs: config.inferenceAuditRetentionMs,
  inferenceAuditRecorder,
  contextController,
  personalStateController,
  personalStateMaxSourceBytes: config.contextSourceMaxBytes,
  getGatewayReadiness: () => gatewayLifecycle.snapshot(),
  startupProbeToken,
  meshManager,
  decisionDataRoot: registry.runtimes.some(r => r.capability.includes("decision.general"))
    ? process.env.LARM_DECISION_DATA_ROOT ?? "/var/lib/larm/d1-general" : undefined,
  musicManager,
  imageArtifactManager,
  imageImportManager,
  imageGenerationProvider,
  getReleaseConvergenceStatus: async () => await Bun.file(
    process.env.LARM_RELEASE_CONVERGENCE_STATUS ?? "/var/lib/larm/release-controller/status.json",
  ).json(),
});
const { app, modelBroker } = appComponents;
const stopMonitoring = monitoring.start(config.observeIntervalMs);

const notifySystemd = async (...args: string[]): Promise<void> => {
  if (!process.env.NOTIFY_SOCKET) return;
  const child = Bun.spawn([
    "/usr/bin/systemd-notify",
    `--pid=${process.pid}`,
    ...args,
  ], { stdout: "ignore", stderr: "pipe" });
  const [code, stderr] = await Promise.all([
    child.exited,
    new Response(child.stderr).text(),
  ]);
  if (code !== 0) {
    throw new Error(`systemd readiness notification failed: ${stderr.trim() || `exit ${code}`}`);
  }
};

const usageRetentionStore = config.protectedConsumerToken ? new LocalUsageRetentionStore(config.usageRetentionPath) : undefined;
let retentionUncertain = false;
if (usageRetentionStore) {
  try {
    const snapshot = await usageRetentionStore.load();
    if (snapshot?.catalogRevision === catalogGeneration.revision) control.restoreUsageRetention(snapshot.runtimeIds, snapshot.protectedConsumer, agentPrincipal(config.apiToken!));
    else if (snapshot) {
      retentionUncertain = snapshot.runtimeIds.length > 0;
      if (retentionUncertain && snapshot.protectedConsumer && control.usage?.protectedOwner) {
        control.usage.run(control.usage.protectedOwner, () => control.usage!.prepare(600_000)(true));
      }
      writeEvent({ name: "usage_retention_catalog_changed" });
    }
  } catch {
    retentionUncertain = true;
    writeEvent({ name: "usage_retention_restore_failed" });
    if (control.usage?.protectedOwner) control.usage.run(control.usage.protectedOwner, () => control.usage!.prepare(600_000)(true));
  }
  control.setUsageRetentionListener((runtimeIds, protectedConsumer) => {
    usageRetentionStore.save({ version: 1, catalogRevision: catalogGeneration.revision, runtimeIds, protectedConsumer });
  }, () => usageRetentionStore.failed);
}
await control.reconcileProviderInstances();

let ticking = false;
const interval = setInterval(() => {
  if (ticking) {
    return;
  }
  ticking = true;
  void observer
    .tick()
    .then(async () => await contextController.refreshRuntimeProbes())
    .then(async () => await updateContextMetrics())
    .catch((err) => {
      const message = err instanceof Error ? err.message : String(err);
      console.error(`observe failed: ${message}`);
    })
    .finally(() => {
      ticking = false;
    });
}, config.observeIntervalMs);

const server = (() => {
  try {
    return Bun.serve({
      port: config.port,
      hostname: config.hostname,
      // Model activation and long-running inference own their deadlines. Bun's
      // default 10-second socket timeout would otherwise terminate cold starts
      // before ModelBroker can return a structured response.
      idleTimeout: config.httpIdleTimeoutSeconds,
      ...(config.tlsCertFile && config.tlsKeyFile
        ? { tls: { cert: Bun.file(config.tlsCertFile), key: Bun.file(config.tlsKeyFile) } }
        : {}),
      fetch: app.fetch,
      websocket: speechWebsocket,
    });
  } catch (error) {
    const reason = error instanceof Error ? error.message : String(error);
    gatewayLifecycle.listenerVerificationFailed("listener_bind_failed");
    writeEvent({
      name: "listener_bind_failed",
      labels: {
        bootEpoch: identity.bootEpoch,
        configRevision: identity.configRevision,
        reason,
      },
    });
    throw error;
  }
})();
const listenerUrl = `${config.tlsCertFile ? "https" : "http"}://${server.hostname}:${server.port}`;
gatewayLifecycle.listenerBound(listenerUrl);
writeEvent({
  name: "listener_bound",
  labels: {
    bootEpoch: identity.bootEpoch,
    configRevision: identity.configRevision,
    listener: listenerUrl,
  },
});
console.log(`larm listening on ${listenerUrl}`);
console.log(`config ${config.configDir}`);

try {
  if (!modelBroker || !catalogGeneration.agentConnections) {
    throw new Error("OpenAI-compatible model broker is not configured");
  }
  const probeHost = config.hostname === "0.0.0.0" || config.hostname === "::"
    ? "localhost"
    : config.hostname;
  const retainedIds = control.getUsageState().retainedRuntimeIds;
  const startupIntent = gatewayStartupVerificationIntent({
    catalog: catalogGeneration.agentConnections, registry, state: observer.getState(), retainedRuntimeIds: retainedIds,
    probeModel: process.env.LARM_STARTUP_PROBE_CHAT_MODEL, retentionUncertain,
  });
  await verifyGatewayStartup({
    baseUrl: process.env.LARM_STARTUP_PROBE_BASE_URL
      ?? `${config.tlsCertFile ? "https" : "http"}://${probeHost}:${server.port}`,
    apiToken: control.getUsageState().protected ? config.protectedConsumerToken : config.apiToken,
    ...startupIntent,
    startupProbeToken,
    timeoutMs: config.connectionReadyTimeoutMs,
  });
  gatewayLifecycle.listenerVerified();
  await notifySystemd(
    "--ready",
    `--status=LARM ready; bootEpoch=${identity.bootEpoch}; configRevision=${identity.configRevision}`,
  );
  writeEvent({
    name: "listener_accept_verified",
    labels: {
      bootEpoch: identity.bootEpoch,
      configRevision: identity.configRevision,
      model: startupIntent.probeModel,
    },
  });
} catch (error) {
  const reason = error instanceof Error ? error.message : String(error);
  gatewayLifecycle.listenerVerificationFailed("listener_verification_failed");
  writeEvent({
    name: "listener_accept_failed",
    labels: {
      bootEpoch: identity.bootEpoch,
      configRevision: identity.configRevision,
      reason,
    },
  });
  server.stop(true);
  stopMonitoring();
  throw error;
}

let reconciliationInFlight: Promise<void> | undefined;
const reconciliationTimer = setTimeout(() => {
  const task = control.reconcileOrphanedPreferred()
    .then(() => undefined)
    .catch((error) => {
      console.error(`startup reconciliation failed: ${error instanceof Error ? error.message : String(error)}`);
    });
  reconciliationInFlight = task;
  void task.finally(() => {
    if (reconciliationInFlight === task) {
      reconciliationInFlight = undefined;
    }
  });
}, config.recoveryGraceMs);
reconciliationTimer.unref?.();

const localServiceTimer = localServiceManager ? setInterval(() => {
  // The manager guards each service; a slow stop must not starve other probes.
  void localServiceManager!.tick().catch(() => console.error("local service reconciliation failed"));
}, 2000) : undefined;
localServiceTimer?.unref();

let shuttingDown = false;
async function shutdown(signal: string): Promise<void> {
  if (shuttingDown) {
    return;
  }
  shuttingDown = true;
  gatewayLifecycle.beginDrain(signal);
  startupGate.close();
  await notifySystemd("--stopping", `--status=LARM draining after ${signal}`).catch((error) => {
    console.warn(error instanceof Error ? error.message : String(error));
  });
  console.log(`received ${signal}; draining`);
  if (localServiceTimer) clearInterval(localServiceTimer);
  control.beginDrain();
  contextController.beginDrain();
  mutationCoordinator.beginDrain();
  await localServiceManager?.close();
  await computeManager?.close();
  artifactManager.beginDrain();
  executionGate.beginDrain();
  clearInterval(interval);
  imageImportManager.beginDrain();
  await videoManager?.close();
  await meshManager?.close();
  const musicClosed = (musicManager?.close() ?? Promise.resolve()).then(() => true, (error) => {
    console.error(`music shutdown failed: ${String(error)}`);
    return false;
  });
  const mediaClosed = mediaVariants.close().then(() => true, (error) => {
    console.error(`media shutdown failed: ${String(error)}`);
    return false;
  });
  imageArtifactManager.close();
  clearTimeout(reconciliationTimer);
  const deadline = Date.now() + config.shutdownTimeoutMs;
  const operationsDrained = await Promise.race([
    Promise.all([
      control.flush(),
      imageImportManager.drain(),
      artifactManager.flush(),
      mutationCoordinator.drain(config.shutdownTimeoutMs),
      reconciliationInFlight ?? Promise.resolve(),
      mediaClosed,
      musicClosed,
    ]).then(([, , , mutationDrained, , mediaDrained, musicDrained]) => mutationDrained && mediaDrained && musicDrained),
    Bun.sleep(config.shutdownTimeoutMs).then(() => false),
  ]);
  const requestsDrained = await requestTracker.drain(Math.max(0, deadline - Date.now()));
  if (!operationsDrained || !requestsDrained) {
    console.warn(`shutdown drain exceeded ${config.shutdownTimeoutMs} ms`);
  }
  server.stop(true);
  stopProcessMetrics();
  stopMonitoring();
  await observability?.shutdown();
  await usageRetentionStore?.flush();
  process.exit(operationsDrained && requestsDrained ? 0 : 1);
}

process.on("SIGINT", () => void shutdown("SIGINT"));
process.on("SIGTERM", () => void shutdown("SIGTERM"));
