import { isAbsolute, join, resolve } from "node:path";
import { inferenceAuditModeSchema, type InferenceAuditMode } from "@larm/core";

type Environment = Record<string, string | undefined>;

export type DaemonConfig = {
  doclingFilesSocket?: string;
  computeEnabled: boolean;
  computeRoot: string;
  computeRuntimeRoot: string;
  computePublicOrigin?: string;
  configDir: string;
  localServicesEnabled: boolean;
  localServicesJournal: string;
  localServicesRequests: string;
  localServicesFile: string;
  localServicesSecrets: string;
  localServicesObservations: string;
  localServicesPrincipals: string;
  port: number;
  hostname: string;
  httpIdleTimeoutSeconds: number;
  tlsCertFile?: string;
  tlsKeyFile?: string;
  observeIntervalMs: number;
  graceMs: number;
  idleTtlMs: number;
  startupTimeoutMs: number;
  pollIntervalMs: number;
  stateMaxAgeMs: number;
  historyLimit: number;
  activeAllocationLimit: number;
  apiToken?: string;
  promptRetentionKey?: string;
  protectedConsumerToken?: string;
  usageRetentionPath: string;
  allowAnonymousAgentConnections: boolean;
  serviceHarnessAuthEnabled: boolean;
  managementToken?: string;
  connectionSigningKey?: Uint8Array;
  connectionReadyTimeoutMs: number;
  providerProbeTimeoutMs: number;
  gatewayTimeoutMs: number;
  controlMaxBodyBytes: number;
  gatewayMaxBodyBytes: number;
  embeddingMaxBodyBytes: number;
  speechMaxBodyBytes: number;
  shutdownTimeoutMs: number;
  artifactManifestPath: string;
  releaseCatalogPath: string;
  artifactStagingRoot: string;
  artifactRollbackRoot: string;
  artifactStateRoot: string;
  idempotencyTtlMs: number;
  idempotencyLimit: number;
  recoveryGraceMs: number;
  artifactOperationLimit: number;
  telemetryMaxAgeMs: number;
  inferenceAuditMode: InferenceAuditMode;
  inferenceAuditRoot: string;
  inferenceAuditKeyFile: string;
  inferenceAuditRetentionMs: number;
  inferenceAuditMaxBytes: number;
  inferenceAuditMinFreeBytes: number;
  inferenceAuditMaxResponseBytes: number;
  inferenceAuditMaterializationTimeoutMs: number;
  contextEnabled: boolean;
  contextMetadataRoot: string;
  contextSourceRoot: string;
  contextSourceMaxBytes: number;
  contextSourceMaxTotalBytes: number;
  contextMaterializedMaxBytes: number;
  personalStateEnabled: boolean;
  personalStateJournalRoot: string;
  personalStateReceiptTtlMs: number;
  musicProviderEndpoint?: string;
  imageProviderEndpoint?: string;
  musicProviderApiKey?: string;
  meshArtifactRoot: string;
  meshArtifactMaxBytes: number;
  meshFreeFloorBytes: number;
  meshWorkBytes: number;
  musicArtifactRoot: string;
  musicPollIntervalMs: number;
  musicMaxAudioBytes: number;
  musicArtifactRetentionMs: number;
  musicWavRetentionMs: number;
  musicArtifactMaxBytes: number;
  musicFavoriteMaxBytes: number;
  musicPruneIntervalMs: number;
  musicUpstreamOutputRoot?: string;
  imageImportPython: string;
  videoArtifactRoot: string;
  imageArtifactRoot: string;
  imageArtifactMaxBytes: number;
  imageArtifactTargetBytes: number;
  imagePruneIntervalMs: number;
};

export type InferenceAuditConfig = Pick<
  DaemonConfig,
  | "inferenceAuditMode"
  | "inferenceAuditRoot"
  | "inferenceAuditKeyFile"
  | "inferenceAuditRetentionMs"
  | "inferenceAuditMaxBytes"
  | "inferenceAuditMinFreeBytes"
  | "inferenceAuditMaxResponseBytes"
  | "inferenceAuditMaterializationTimeoutMs"
>;

function numberSetting(
  env: Environment,
  name: string,
  fallback: number,
  options: { min: number; max?: number; integer?: boolean },
): number {
  const raw = env[name];
  const value = raw === undefined ? fallback : Number(raw);
  if (
    !Number.isFinite(value)
    || value < options.min
    || (options.max !== undefined && value > options.max)
    || (options.integer && !Number.isInteger(value))
  ) {
    throw new Error(`${name} has an invalid numeric value`);
  }
  return value;
}

function secondsSetting(
  env: Environment,
  name: string,
  fallback: number,
  min = 0,
  max = 2_147_483,
): number {
  return numberSetting(env, name, fallback, { min, max }) * 1_000;
}

function booleanSetting(
  env: Environment,
  name: string,
  fallback: boolean,
): boolean {
  const value = env[name];
  if (value === undefined) return fallback;
  if (value === "true") return true;
  if (value === "false") return false;
  throw new Error(`${name} must be true or false`);
}

function optionalSecret(value: string | undefined): string | undefined {
  return value && value.length > 0 ? value : undefined;
}

function absolutePathSetting(env: Environment, name: string, fallback: string): string {
  const value = env[name] ?? fallback;
  if (!isAbsolute(value)) {
    throw new Error(`${name} must be an absolute path`);
  }
  return resolve(value);
}

function connectionSigningKey(value: string | undefined): Uint8Array | undefined {
  const raw = optionalSecret(value);
  if (!raw) return undefined;
  if (!/^[A-Za-z0-9_-]{43}$/.test(raw)) {
    throw new Error("LARM_CONNECTION_SIGNING_KEY must be unpadded base64url for exactly 32 bytes");
  }
  const decoded = Buffer.from(raw, "base64url");
  if (decoded.length !== 32 || decoded.toString("base64url") !== raw) {
    throw new Error("LARM_CONNECTION_SIGNING_KEY must be unpadded base64url for exactly 32 bytes");
  }
  return decoded;
}

export function parseInferenceAuditConfig(
  env: Environment = process.env,
): InferenceAuditConfig {
  const inferenceAuditMaxBytes = numberSetting(
    env,
    "LARM_INFERENCE_AUDIT_MAX_BYTES",
    10 * 1024 * 1024 * 1024,
    { min: 1, max: 1024 * 1024 * 1024 * 1024, integer: true },
  );
  const inferenceAuditMaxResponseBytes = numberSetting(
    env,
    "LARM_INFERENCE_AUDIT_MAX_RESPONSE_BYTES",
    16 * 1024 * 1024,
    { min: 1, max: 64 * 1024 * 1024, integer: true },
  );
  if (
    inferenceAuditMaxBytes
      <= inferenceAuditMaxResponseBytes + 129 * 1024 * 1024
  ) {
    throw new Error(
      "LARM_INFERENCE_AUDIT_MAX_BYTES is too small for the configured audit payload reservations",
    );
  }
  return {
    inferenceAuditMode: inferenceAuditModeSchema.parse(
      env.LARM_INFERENCE_AUDIT_MODE ?? "off",
    ),
    inferenceAuditRoot: absolutePathSetting(
      env,
      "LARM_INFERENCE_AUDIT_ROOT",
      "/var/lib/larm/inference-audit",
    ),
    inferenceAuditKeyFile: absolutePathSetting(
      env,
      "LARM_INFERENCE_AUDIT_KEY_FILE",
      "/etc/larm/inference-audit.key",
    ),
    inferenceAuditRetentionMs: secondsSetting(
      env,
      "LARM_INFERENCE_AUDIT_RETENTION_SECONDS",
      7 * 24 * 60 * 60,
      1,
      7 * 24 * 60 * 60,
    ),
    inferenceAuditMaxBytes,
    inferenceAuditMinFreeBytes: numberSetting(
      env,
      "LARM_INFERENCE_AUDIT_MIN_FREE_BYTES",
      20 * 1024 * 1024 * 1024,
      { min: 0, max: 1024 * 1024 * 1024 * 1024, integer: true },
    ),
    inferenceAuditMaxResponseBytes,
    inferenceAuditMaterializationTimeoutMs: secondsSetting(
      env,
      "LARM_INFERENCE_AUDIT_MATERIALIZATION_TIMEOUT_SECONDS",
      30,
      0.001,
      300,
    ),
  };
}

export function parseDaemonConfig(
  env: Environment = process.env,
  sourceDir = import.meta.dir,
): DaemonConfig {
  const hostname = env.LARM_HOST ?? "127.0.0.1";
  if (hostname.length === 0) {
    throw new Error("LARM_HOST must not be empty");
  }
  const apiToken = optionalSecret(env.LARM_API_TOKEN);
  const promptRetentionKey = optionalSecret(env.LARM_PROMPT_CACHE_KEY);
  if (promptRetentionKey && !/^[a-f0-9]{64}$/.test(promptRetentionKey)) throw new Error("LARM_PROMPT_CACHE_KEY must be 32 random bytes encoded as hex");
  const protectedConsumerToken = optionalSecret(env.LARM_PROTECTED_CONSUMER_TOKEN);
  if (protectedConsumerToken && (!apiToken || protectedConsumerToken === apiToken)) throw new Error("LARM_PROTECTED_CONSUMER_TOKEN requires a distinct LARM_API_TOKEN");
  const serviceHarnessAuthEnabled = booleanSetting(
    env,
    "LARM_SERVICE_HARNESS_AUTH_ENABLED",
    false,
  );
  const managementToken = optionalSecret(env.LARM_MANAGEMENT_TOKEN);
  const tlsCertFile = optionalSecret(env.LARM_TLS_CERT_FILE);
  const tlsKeyFile = optionalSecret(env.LARM_TLS_KEY_FILE);
  if ((tlsCertFile === undefined) !== (tlsKeyFile === undefined)) {
    throw new Error("LARM_TLS_CERT_FILE and LARM_TLS_KEY_FILE must be configured together");
  }
  if (tlsCertFile && (!isAbsolute(tlsCertFile) || !isAbsolute(tlsKeyFile!))) {
    throw new Error("LARM TLS certificate and key files must use absolute paths");
  }
  const inferenceAudit = parseInferenceAuditConfig(env);
  const contextEnabled = booleanSetting(env, "LARM_CONTEXT_ENABLED", false);
  const personalStateEnabled = booleanSetting(env, "LARM_PERSONAL_STATE_ENABLED", false);
  const contextMetadataRoot = absolutePathSetting(env, "LARM_CONTEXT_METADATA_ROOT", "/var/lib/larm/contexts");
  const contextSourceRoot = absolutePathSetting(env, "LARM_CONTEXT_SOURCE_ROOT", "/srv/ai/context-sources");
  const personalStateJournalRoot = absolutePathSetting(
    env,
    "LARM_PERSONAL_STATE_JOURNAL_ROOT",
    "/var/lib/larm/personal-state",
  );
  const musicProviderEndpoint = optionalSecret(env.LARM_MUSIC_PROVIDER_ENDPOINT);
  const imageProviderEndpoint = optionalSecret(env.LARM_IMAGE_PROVIDER_ENDPOINT);
  const musicUpstreamOutputRoot = optionalSecret(env.LARM_MUSIC_UPSTREAM_OUTPUT_ROOT);
  const musicArtifactMaxBytes = numberSetting(
    env,
    "LARM_MUSIC_ARTIFACT_MAX_BYTES",
    50 * 1024 * 1024 * 1024,
    { min: 1024 * 1024, max: 1024 * 1024 * 1024 * 1024, integer: true },
  );
  const musicFavoriteMaxBytes = numberSetting(
    env,
    "LARM_MUSIC_FAVORITE_MAX_BYTES",
    30 * 1024 * 1024 * 1024,
    { min: 1024 * 1024, max: 1024 * 1024 * 1024 * 1024, integer: true },
  );
  if (musicFavoriteMaxBytes > musicArtifactMaxBytes) {
    throw new Error("LARM_MUSIC_FAVORITE_MAX_BYTES must not exceed LARM_MUSIC_ARTIFACT_MAX_BYTES");
  }
  const imageArtifactMaxBytes = numberSetting(
    env,
    "LARM_IMAGE_ARTIFACT_MAX_BYTES",
    20_000_000_000,
    { min: 1, max: 1024 * 1024 * 1024 * 1024, integer: true },
  );
  const imageArtifactTargetBytes = numberSetting(
    env,
    "LARM_IMAGE_ARTIFACT_TARGET_BYTES",
    18_000_000_000,
    { min: 0, max: 1024 * 1024 * 1024 * 1024, integer: true },
  );
  if (imageArtifactTargetBytes >= imageArtifactMaxBytes) {
    throw new Error("LARM_IMAGE_ARTIFACT_TARGET_BYTES must be less than LARM_IMAGE_ARTIFACT_MAX_BYTES");
  }
  for (const [name, value] of [["LARM_MUSIC_PROVIDER_ENDPOINT", musicProviderEndpoint], ["LARM_IMAGE_PROVIDER_ENDPOINT", imageProviderEndpoint]] as const) {
    if (!value) continue;
    const endpoint = new URL(value);
    if (!new Set(["http:", "https:"]).has(endpoint.protocol)
      || endpoint.username || endpoint.password || endpoint.search || endpoint.hash) {
      throw new Error(`${name} must use http or https without credentials, query, or fragment`);
    }
  }
  if (musicUpstreamOutputRoot && !isAbsolute(musicUpstreamOutputRoot)) {
    throw new Error("LARM_MUSIC_UPSTREAM_OUTPUT_ROOT must be an absolute path");
  }
  const overlaps = (left: string, right: string) => left === right
    || left.startsWith(`${right}/`)
    || right.startsWith(`${left}/`);
  const loopbackHosts = new Set(["127.0.0.1", "::1", "localhost"]);
  if (!loopbackHosts.has(hostname) && !apiToken) {
    throw new Error("LARM_API_TOKEN is required when LARM_HOST is not loopback");
  }
  if (!loopbackHosts.has(hostname) && !managementToken) {
    throw new Error("LARM_MANAGEMENT_TOKEN is required when LARM_HOST is not loopback");
  }
  if (serviceHarnessAuthEnabled && !apiToken) {
    throw new Error("LARM_API_TOKEN is required when Service Harness authentication is enabled");
  }
  if (contextEnabled && !apiToken) {
    throw new Error("LARM_API_TOKEN is required when managed context is enabled");
  }
  if (personalStateEnabled && !contextEnabled) {
    throw new Error("LARM_CONTEXT_ENABLED must be true when Personal State delivery is enabled");
  }
  if (personalStateEnabled && !connectionSigningKey(env.LARM_CONNECTION_SIGNING_KEY)) {
    throw new Error("LARM_CONNECTION_SIGNING_KEY is required when Personal State delivery is enabled");
  }
  if (
    overlaps(personalStateJournalRoot, contextMetadataRoot)
    || overlaps(personalStateJournalRoot, contextSourceRoot)
  ) {
    throw new Error("LARM_PERSONAL_STATE_JOURNAL_ROOT must not overlap context data roots");
  }

  const computeEnabled = booleanSetting(env, "LARM_COMPUTE_ENABLED", false);
  const computePublicOrigin = optionalSecret(env.LARM_COMPUTE_PUBLIC_ORIGIN);
  if (computeEnabled) {
    if (!apiToken || !computePublicOrigin) throw new Error("CPU compute requires LARM_API_TOKEN and LARM_COMPUTE_PUBLIC_ORIGIN");
    const origin = new URL(computePublicOrigin);
    if (!["http:", "https:"].includes(origin.protocol) || origin.username || origin.password || origin.pathname !== "/" || origin.search || origin.hash) {
      throw new Error("LARM_COMPUTE_PUBLIC_ORIGIN must be an HTTP(S) origin without credentials or path");
    }
    const computeRoot = absolutePathSetting(env, "LARM_COMPUTE_ROOT", "/var/lib/larm/compute");
    const computeRuntimeRoot = absolutePathSetting(env, "LARM_COMPUTE_RUNTIME_ROOT", "/srv/ai/runtimes/larm-compute-cpu");
    if (overlaps(computeRoot, computeRuntimeRoot) || computeRoot === "/" || computeRuntimeRoot === "/") {
      throw new Error("Compute state and Python environment must be disjoint dedicated directories");
    }
  }
  return {
    computeEnabled,
    computeRoot: absolutePathSetting(env, "LARM_COMPUTE_ROOT", "/var/lib/larm/compute"),
    computeRuntimeRoot: absolutePathSetting(env, "LARM_COMPUTE_RUNTIME_ROOT", "/srv/ai/runtimes/larm-compute-cpu"),
    ...(computePublicOrigin ? { computePublicOrigin } : {}),
    doclingFilesSocket: env.LARM_DOCLING_FILES_SOCKET ? absolutePathSetting(env, "LARM_DOCLING_FILES_SOCKET", "") : undefined,
    localServicesEnabled: booleanSetting(env, "LARM_LOCAL_SERVICES_ENABLED", false),
    localServicesFile: absolutePathSetting(env, "LARM_LOCAL_SERVICES_FILE", resolve(env.LARM_CONFIG_DIR ?? join(sourceDir, "../../../config/local-node"), "local-services.yaml")),
    localServicesRequests: absolutePathSetting(env, "LARM_LOCAL_SERVICES_REQUESTS", "/var/lib/larm/local-services/requests"),
    localServicesJournal: absolutePathSetting(env, "LARM_LOCAL_SERVICES_JOURNAL", "/var/lib/larm/local-services/journal.json"),
    localServicesSecrets: absolutePathSetting(env, "LARM_LOCAL_SERVICES_SECRETS", "/etc/larm/local-services/secrets"),
    localServicesObservations: absolutePathSetting(env, "LARM_LOCAL_SERVICES_OBSERVATIONS", "/var/lib/larm-local-services/observations"),
    localServicesPrincipals: absolutePathSetting(env, "LARM_LOCAL_SERVICES_PRINCIPALS", "/etc/larm/local-services/consumers.json"),
    configDir: resolve(env.LARM_CONFIG_DIR ?? join(sourceDir, "../../../config/local-node")),
    port: numberSetting(env, "LARM_PORT", 9810, { min: 1, max: 65_535, integer: true }),
    hostname,
    httpIdleTimeoutSeconds: numberSetting(env, "LARM_HTTP_IDLE_TIMEOUT_SECONDS", 0, {
      min: 0,
      max: 255,
      integer: true,
    }),
    ...(tlsCertFile && tlsKeyFile
      ? { tlsCertFile: resolve(tlsCertFile), tlsKeyFile: resolve(tlsKeyFile) }
      : {}),
    observeIntervalMs: numberSetting(env, "LARM_OBSERVE_INTERVAL_MS", 2_000, {
      min: 1,
      max: 2_147_483_647,
      integer: true,
    }),
    graceMs: secondsSetting(env, "LARM_STARTING_GRACE_SECONDS", 300),
    idleTtlMs: secondsSetting(env, "LARM_PREFERRED_IDLE_TTL_SECONDS", 60),
    startupTimeoutMs: secondsSetting(env, "LARM_STARTUP_TIMEOUT_SECONDS", 300, 0.001),
    pollIntervalMs: numberSetting(env, "LARM_STARTUP_POLL_INTERVAL_MS", 500, {
      min: 1,
      max: 2_147_483_647,
      integer: true,
    }),
    stateMaxAgeMs: secondsSetting(env, "LARM_STATE_MAX_AGE_SECONDS", 10, 0.001),
    historyLimit: numberSetting(env, "LARM_HISTORY_LIMIT", 1_000, {
      min: 1,
      max: 1_000_000,
      integer: true,
    }),
    activeAllocationLimit: numberSetting(env, "LARM_ACTIVE_ALLOCATION_LIMIT", 1_000, {
      min: 1,
      max: 1_000_000,
      integer: true,
    }),
    apiToken,
    promptRetentionKey,
    protectedConsumerToken,
    usageRetentionPath: absolutePathSetting(env, "LARM_USAGE_RETENTION_PATH", "/var/lib/larm/usage-retention.json"),
    allowAnonymousAgentConnections: booleanSetting(
      env,
      "LARM_ALLOW_ANONYMOUS_AGENT_CONNECTIONS",
      false,
    ),
    serviceHarnessAuthEnabled,
    managementToken,
    connectionSigningKey: connectionSigningKey(env.LARM_CONNECTION_SIGNING_KEY),
    connectionReadyTimeoutMs: secondsSetting(
      env,
      "LARM_CONNECTION_READY_TIMEOUT_SECONDS",
      300,
      1,
      900,
    ),
    providerProbeTimeoutMs: secondsSetting(
      env,
      "LARM_PROVIDER_PROBE_TIMEOUT_SECONDS",
      15,
      1,
      60,
    ),
    gatewayTimeoutMs: secondsSetting(
      env,
      "LARM_GATEWAY_TIMEOUT_SECONDS",
      300,
      0.001,
      7_200,
    ),
    controlMaxBodyBytes: numberSetting(env, "LARM_CONTROL_MAX_BODY_BYTES", 64 * 1024, {
      min: 1,
      max: 1024 * 1024,
      integer: true,
    }),
    gatewayMaxBodyBytes: numberSetting(
      env,
      "LARM_GATEWAY_MAX_BODY_BYTES",
      4 * 1024 * 1024,
      { min: 1, max: 64 * 1024 * 1024, integer: true },
    ),
    embeddingMaxBodyBytes: numberSetting(
      env,
      "LARM_EMBEDDING_MAX_BODY_BYTES",
      2 * 1024 * 1024,
      { min: 1, max: 16 * 1024 * 1024, integer: true },
    ),
    speechMaxBodyBytes: numberSetting(
      env,
      "LARM_SPEECH_MAX_BODY_BYTES",
      257 * 1024 * 1024,
      { min: 1, max: 1024 * 1024 * 1024, integer: true },
    ),
    shutdownTimeoutMs: secondsSetting(env, "LARM_SHUTDOWN_TIMEOUT_SECONDS", 330, 0.001),
    artifactManifestPath: resolve(
      env.LARM_ARTIFACT_MANIFEST ?? join(sourceDir, "../../../deploy/local-node/models.yaml"),
    ),
    releaseCatalogPath: resolve(
      env.LARM_RELEASE_CATALOG ?? join(sourceDir, "../../../deploy/local-node/releases.yaml"),
    ),
    artifactStagingRoot: resolve(
      env.LARM_ARTIFACT_STAGING_ROOT ?? "/srv/ai/models/.larm-staging",
    ),
    artifactRollbackRoot: resolve(
      env.LARM_ARTIFACT_ROLLBACK_ROOT ?? "/srv/ai/models/.larm-rollback",
    ),
    artifactStateRoot: resolve(env.LARM_ARTIFACT_STATE_ROOT ?? "/var/lib/larm"),
    idempotencyTtlMs: secondsSetting(env, "LARM_IDEMPOTENCY_TTL_SECONDS", 300, 0.001),
    idempotencyLimit: numberSetting(env, "LARM_IDEMPOTENCY_LIMIT", 1_000, {
      min: 1,
      max: 1_000_000,
      integer: true,
    }),
    recoveryGraceMs: secondsSetting(env, "LARM_RECOVERY_GRACE_SECONDS", 60),
    artifactOperationLimit: numberSetting(env, "LARM_ARTIFACT_OPERATION_LIMIT", 64, {
      min: 1,
      max: 10_000,
      integer: true,
    }),
    telemetryMaxAgeMs: secondsSetting(env, "LARM_TELEMETRY_MAX_AGE_SECONDS", 10, 0.001),
    contextEnabled,
    contextMetadataRoot,
    contextSourceRoot,
    contextSourceMaxBytes: numberSetting(
      env,
      "LARM_CONTEXT_SOURCE_MAX_BYTES",
      256 * 1024 * 1024,
      { min: 1, max: 2 * 1024 * 1024 * 1024, integer: true },
    ),
    contextSourceMaxTotalBytes: numberSetting(
      env,
      "LARM_CONTEXT_SOURCE_MAX_TOTAL_BYTES",
      512 * 1024 * 1024 * 1024,
      { min: 1, max: 2 * 1024 * 1024 * 1024 * 1024, integer: true },
    ),
    contextMaterializedMaxBytes: numberSetting(
      env,
      "LARM_CONTEXT_MATERIALIZED_MAX_BYTES",
      64 * 1024 * 1024,
      { min: 1, max: 2 * 1024 * 1024 * 1024, integer: true },
    ),
    personalStateEnabled,
    personalStateJournalRoot,
    personalStateReceiptTtlMs: secondsSetting(
      env,
      "LARM_PERSONAL_STATE_RECEIPT_TTL_SECONDS",
      24 * 60 * 60,
      60,
      7 * 24 * 60 * 60,
    ),
    ...(musicProviderEndpoint ? { musicProviderEndpoint } : {}),
    ...(imageProviderEndpoint ? { imageProviderEndpoint } : {}),
    musicProviderApiKey: optionalSecret(env.LARM_MUSIC_PROVIDER_API_KEY),
    meshArtifactRoot: absolutePathSetting(env, "LARM_MESH_ARTIFACT_ROOT", "/srv/ai/data/generated/3d"),
    meshArtifactMaxBytes: numberSetting(env, "LARM_MESH_ARTIFACT_MAX_BYTES", 50 * 1024 ** 3, { min: 1024, integer: true }),
    meshFreeFloorBytes: numberSetting(env, "LARM_MESH_FREE_FLOOR_BYTES", 32 * 1024 ** 3, { min: 0, integer: true }),
    meshWorkBytes: numberSetting(env, "LARM_MESH_WORK_BYTES", 20 * 1024 ** 3, { min: 0, integer: true }),
    musicArtifactRoot: absolutePathSetting(
      env,
      "LARM_MUSIC_ARTIFACT_ROOT",
      "/var/lib/larm/music",
    ),
    musicPollIntervalMs: numberSetting(env, "LARM_MUSIC_POLL_INTERVAL_MS", 1_000, {
      min: 100,
      max: 60_000,
      integer: true,
    }),
    musicMaxAudioBytes: numberSetting(
      env,
      "LARM_MUSIC_MAX_AUDIO_BYTES",
      512 * 1024 * 1024,
      { min: 1, max: 2 * 1024 * 1024 * 1024, integer: true },
    ),
    musicArtifactRetentionMs: !env.LARM_MUSIC_ARTIFACT_RETENTION_SECONDS || env.LARM_MUSIC_ARTIFACT_RETENTION_SECONDS === "0" ? 0 : secondsSetting(
      env,
      "LARM_MUSIC_ARTIFACT_RETENTION_SECONDS",
      24 * 60 * 60,
      60,
      30 * 24 * 60 * 60,
    ),
    musicWavRetentionMs: secondsSetting(
      env,
      "LARM_MUSIC_WAV_RETENTION_SECONDS",
      60 * 60,
      60,
      24 * 60 * 60,
    ),
    musicArtifactMaxBytes,
    musicFavoriteMaxBytes,
    musicPruneIntervalMs: secondsSetting(
      env,
      "LARM_MUSIC_PRUNE_INTERVAL_SECONDS",
      5 * 60,
      10,
      24 * 60 * 60,
    ),
    ...(musicUpstreamOutputRoot
      ? { musicUpstreamOutputRoot: resolve(musicUpstreamOutputRoot) }
      : {}),
    imageImportPython: absolutePathSetting(env, "LARM_IMAGE_IMPORT_PYTHON", "/srv/ai/apps/qwen-image-2.1-runtime/.venv/bin/python"),
    videoArtifactRoot: absolutePathSetting(env, "LARM_VIDEO_ARTIFACT_ROOT", "/srv/ai/data/generated/videos"),
    imageArtifactRoot: absolutePathSetting(
      env,
      "LARM_IMAGE_ARTIFACT_ROOT",
      "/srv/ai/data/generated/images",
    ),
    imageArtifactMaxBytes,
    imageArtifactTargetBytes,
    imagePruneIntervalMs: secondsSetting(
      env,
      "LARM_IMAGE_PRUNE_INTERVAL_SECONDS",
      5 * 60,
      10,
      24 * 60 * 60,
    ),
    ...inferenceAudit,
  };
}
