import { createHash, randomUUID } from "node:crypto";
import {
  activeAllocation,
  agentConnectionIdleDeadline,
  type ChatInputPolicy,
  agentProviderEndpoint,
  controlCatalogServices,
  personalStateSubjectDigest,
  resolveAgentAudienceBaseUrl,
  systemOneAgentProviderDescriptorSchema,
  systemOneApiInfo,
  visualPerceptionAgentProviderDescriptorSchema,
  imageVectorizationAgentProviderDescriptorSchema,
  type AgentAudience,
  type AgentConnectionCatalog,
  type AgentConnectionClaim,
  type AgentConnectionHealth,
  type AgentConnectionRequest,
  type AgentConnectionStatus,
  type AgentProfile,
  type AgentProfileSelectorId,
  type AgentProviderHealth,
  type PublicAgentConnection,
  type RuntimeProtocol,
} from "@larm/core";
import { AllocationLifecycleError } from "./allocation-lifecycle";
import type { ControlPlane } from "./controller";
import { ConnectionTokenCodec, ConnectionTokenError, type ConnectionTokenPayload } from "./connection-token";
import type { SemanticReadiness } from "./semantic-readiness";
import { withAbort } from "./http-body";

const PERSONAL_STATE_SCOPES = [
  "context.source.provision",
  "context.measure",
  "context.view.create",
  "context.generate",
  "context.attempt.cancel",
  "context.forget",
  "context.operation.read",
] as const;

function independentAudio(protocol: RuntimeProtocol): boolean {
  return protocol === "openai.audio-transcriptions.v1" || protocol === "openai.audio-speech.v1";
}

type AudioConnection = { id: string; request: AgentConnectionRequest };

type ConnectionRecord = {
  id: string;
  allocationId: string;
  parentConnectionId?: string;
  parentAllocationId?: string;
  allocationIsAnchor?: boolean;
  audioConnections?: Map<string, AudioConnection>;
  requestedProfile?: AgentProfile;
  principal: string;
  bootEpoch: string;
  catalogRevision: string;
  selector: AgentConnectionCatalog["profileSelectors"][number];
  profile: AgentProfile;
  audience: AgentAudience;
  status: AgentConnectionStatus;
  createdAt: string;
  expiresAt: string;
  readyDeadline: number;
  readyLimit: number;
  readyTimer?: ReturnType<typeof setTimeout>;
  readinessAbort: AbortController;
  providerHealth: Map<string, AgentProviderHealth>;
  lastReadinessEvent?: string;
  generation: number;
  tokenIssuedAt: number;
  personalStateAuthorized: boolean;
  sessionScope: string;
  requestHash: string;
  readyAt?: string;
  terminalAt?: number;
  lastForegroundActivityAt?: string;
  idleReleaseAt?: string;
  idleTimer?: ReturnType<typeof setTimeout>;
  cacheExpiryTimer?: ReturnType<typeof setTimeout>;
  cacheInvalidated?: boolean;
  lastProfileRequestAt: string;
  usesUsageProtection: boolean;
  activeRequests: Map<string, { foreground: boolean; exclusive: boolean }>;
  preparationComplete?: (success: boolean) => void;
  releasedAt?: string;
  error?: { code: string; message: string };
};

export type AgentConnectionApiResult = {
  status: number;
  body: unknown;
  replay?: boolean;
  location?: string;
  retryAfterSeconds?: number;
  demandReplayUntil?: number;
};

export type VerifiedProviderToken = {
  record: ConnectionRecord;
  provider: AgentProfile["providers"][number];
  payload: ConnectionTokenPayload;
};

type IdempotencyEntry = {
  requestHash: string;
  result: Promise<AgentConnectionApiResult>;
  expiresAt?: number;
  connectionId?: string;
  timed?: boolean;
  terminalSince?: number;
};

function error(code: string, message: string, status: number): AgentConnectionApiResult {
  return { status, body: { error: { code, message } } };
}

function hash(value: string): string {
  return createHash("sha256").update(value).digest("hex");
}

function isTerminal(status: AgentConnectionStatus): boolean {
  return status === "failed" || status === "released" || status === "expired";
}

export function agentPrincipal(apiToken: string): string {
  return hash(apiToken);
}

export class AgentConnectionController {
  private readonly records = new Map<string, ConnectionRecord>();
  private readonly idempotency = new Map<string, IdempotencyEntry>();
  private readonly renewalIdempotency = new Map<string, IdempotencyEntry>();
  private readonly audioIdempotency = new Map<string, IdempotencyEntry>();
  private readonly background = new Set<string>();
  private readonly sessionLocks = new Map<string, Promise<void>>();
  private sequence = 0;
  private foregroundCreations = 0;
  private readonly requestDrainWaiters = new Set<() => void>();

  constructor(private readonly options: {
    control: ControlPlane;
    chatInputRetention?: { mode: "off" | "metadata" | "full-required"; seconds: number; maxBodyBytes: number };
    getCatalog: () => AgentConnectionCatalog | undefined;
    getCatalogRevision: () => string;
    semantic: SemanticReadiness;
    tokenCodec: ConnectionTokenCodec;
    readyTimeoutMs: number;
    pollIntervalMs: number;
    idempotencyTtlMs: number;
    idempotencyLimit: number;
    historyLimit?: number;
    personalStateAvailable?: boolean;
    onCacheInvalidate?: (record: Pick<ConnectionRecord, "id" | "principal" | "bootEpoch">) => void | Promise<void>;
    onEvent?: (event: { name: string; labels: Record<string, string> }) => void;
    now?: () => number;
    random?: () => string;
  }) {}

  listProfilesV1(): AgentConnectionApiResult {
    const catalog = this.options.getCatalog();
    if (!catalog) return error("agent_connections_not_configured", "agent connection catalog is unavailable", 503);
    return {
      status: 200,
      body: {
        contractVersion: "agent-connection.v1",
        catalogRevision: this.options.getCatalogRevision(),
        profiles: this.legacyProfiles(catalog).map((profile) => ({
          id: profile.id,
          description: profile.description,
          providers: profile.providers.map((provider) => ({
            name: provider.name,
            capability: provider.capability,
            protocol: provider.protocol,
            model: provider.publicModel,
          })),
        })),
        audiences: catalog.audiences.map((audience) => audience.id),
      },
    };
  }

  setCacheInvalidator(handler: NonNullable<AgentConnectionController["options"]["onCacheInvalidate"]>): void {
    const previous = this.options.onCacheInvalidate;
    this.options.onCacheInvalidate = previous ? async record => {
      await Promise.all([Promise.resolve().then(() => previous(record)), Promise.resolve().then(() => handler(record))]);
    } : handler;
    for (const record of this.records.values()) if (record.status === "ready") this.scheduleCacheExpiry(record);
  }

  private publicChatInput(policy: ChatInputPolicy) {
    const audit = this.options.chatInputRetention ?? { mode: "off", seconds: 0, maxBodyBytes: 4 * 1024 * 1024 };
    return {
      ...policy,
      maxRequestBytes: Math.min(policy.maxRequestBytes, audit.maxBodyBytes),
      retention: {
        inferenceAudit: audit.mode,
        requestPayloadStored: audit.mode === "full-required",
        maxRetentionSeconds: audit.mode === "full-required" ? audit.seconds : 0,
        encrypted: audit.mode === "full-required",
        tokenCountPayloadStored: false as const,
        providerImageStore: false as const,
        historyResendRequired: true as const,
      },
    };
  }

  private publicIdlePolicy(profile: AgentProfile) {
    return profile.idleRelease ? { ...structuredClone(profile.idleRelease), enabled: this.options.control.usage?.canProtect && profile.usageProtection ? false : profile.idleRelease.enabled } : undefined;
  }

  listProfilesV2(): AgentConnectionApiResult {
    const catalog = this.options.getCatalog();
    if (!catalog) return error("agent_connections_not_configured", "agent connection catalog is unavailable", 503);
    return {
      status: 200,
      body: {
        contractVersion: "agent-connection.v2",
        catalogRevision: this.options.getCatalogRevision(),
        defaultAgentProfile: catalog.defaultAgentProfile,
        profiles: this.legacyProfiles(catalog).map((profile) => ({
          id: profile.id,
          canonicalProfile: profile.canonicalProfile,
          description: profile.description,
          selectionPolicy: profile.selectionPolicy,
          deprecated: profile.deprecated,
          schedulingPriority: profile.schedulingPriority ?? 0,
          ...(this.options.control.usage && profile.usageProtection ? { usageProtection: structuredClone(profile.usageProtection) } : {}),
          ...(profile.idleRelease ? { idleRelease: this.publicIdlePolicy(profile) } : {}),
          providers: profile.providers.map((provider) => ({
            name: provider.name,
            capability: provider.capability,
            supportedCapabilities: provider.supportedCapabilities,
            protocol: provider.protocol,
            model: provider.publicModel,
          })),
        })),
        audiences: catalog.audiences.map((audience) => audience.id),
      },
    };
  }

  listProfilesV3(profileId: string | undefined, requestUrl: string, includeContextCapacity = false): AgentConnectionApiResult {
    const catalog = this.options.getCatalog();
    if (!catalog) return error("agent_connections_not_configured", "agent connection catalog is unavailable", 503);
    const selector = profileId
      ? catalog.profileSelectors.find((candidate) => candidate.id === profileId)
      : undefined;
    const selectedProfileId = selector?.agentProfile ?? profileId;
    const profiles = selectedProfileId
      ? catalog.profiles.filter((profile) => profile.id === selectedProfileId)
      : catalog.profiles;
    if (profileId && profiles.length === 0) {
      return error("unknown_agent_profile", `agent profile ${profileId} does not exist`, 404);
    }
    return {
      status: 200,
      body: {
        contractVersion: "agent-connection.v3",
        services: controlCatalogServices(catalog, requestUrl),
        catalogRevision: this.options.getCatalogRevision(),
        defaultAgentProfile: catalog.defaultAgentProfile,
        ...(profileId ? { requestedProfile: profileId } : {}),
        profiles: profiles.map((profile) => ({
          id: profile.id,
          canonicalProfile: profile.canonicalProfile,
          description: profile.description,
          selectionPolicy: profile.selectionPolicy,
          deprecated: profile.deprecated,
          schedulingPriority: profile.schedulingPriority ?? 0,
          ...(this.options.control.usage && profile.usageProtection ? { usageProtection: structuredClone(profile.usageProtection) } : {}),
          ...(profile.idleRelease ? { idleRelease: this.publicIdlePolicy(profile) } : {}),
          providers: profile.providers.map((provider) => ({
            name: provider.name,
            ...(provider.description ? { description: provider.description } : {}),
            ...(systemOneApiInfo(provider.publicModel) ? { api: systemOneApiInfo(provider.publicModel) } : {}),
            capability: provider.capability,
            supportedCapabilities: provider.supportedCapabilities,
            protocol: provider.protocol,
            endpoint: agentProviderEndpoint(provider.protocol),
            model: provider.publicModel,
            ...(provider.embeddingSpace ? { embeddingSpace: provider.embeddingSpace } : {}),
            ...(includeContextCapacity ? this.publicContextCapacity(provider) : {}),
            ...(provider.contextWindow ? { contextWindow: provider.contextWindow } : {}),
        ...(provider.chatInput ? { chatInput: this.publicChatInput(provider.chatInput) } : {}),
          })),
          services: (selector?.services ?? []).map((service) => ({ ...structuredClone(service), url: new URL(service.endpoint, requestUrl).toString() })),
        })),
        audiences: catalog.audiences.map((audience) => audience.id),
      },
    };
  }

  private contextFits(provider: AgentProfile["providers"][number], tokens: number): boolean {
    const window = provider.contextWindow;
    return Boolean(window && tokens <= window.maxTokens && tokens > window.outputReserveTokens + window.safetyMarginTokens);
  }

  private publicContextCapacity(provider: AgentProfile["providers"][number]) {
    const choices = new Map<number, boolean>();
    let defaultTokens: number | undefined;
    for (const candidate of this.options.control.getRouteContextCandidates(provider.route)) {
      if (!candidate.pools) continue;
      for (const pool of candidate.pools.pools) {
        if (!this.contextFits(provider, pool.maxTokens)) continue;
        choices.set(pool.maxTokens, (choices.get(pool.maxTokens) ?? true) && candidate.fallback);
      }
      if (!candidate.fallback && defaultTokens === undefined && this.contextFits(provider, candidate.pools.defaultTokens)) {
        defaultTokens = candidate.pools.defaultTokens;
      }
    }
    return choices.size ? {
      contextCapacity: {
        ...(defaultTokens !== undefined ? { defaultTokens } : {}),
        choices: [...choices].sort(([left], [right]) => left - right).map(([tokens, requiresFallback]) => ({ tokens, requiresFallback })),
      },
    } : {};
  }

  async create(
    request: AgentConnectionRequest,
    principal: string,
    idempotencyKey: string,
    requestUrl: string,
    personalStateAuthorized = false,
    waitMs = 0,
    backgroundOnly = false,
    timedDemand = false,
  ): Promise<AgentConnectionApiResult> {
    const catalog = this.options.getCatalog();
    if (!catalog) return error("agent_connections_not_configured", "agent connection catalog is unavailable", 503);
    const selector = catalog.profileSelectors.find((item) => item.id === request.profile);
    if (!selector) return error("unknown_profile_selector", `profile selector ${request.profile} does not exist`, 404);
    const profile = catalog.profiles.find((item) => item.id === selector.agentProfile);
    if (!profile) return error("profile_resolution_failed", `profile selector ${request.profile} cannot be resolved`, 503);
    const requestedProviders = request.providers ? new Set(request.providers) : undefined;
    const unknownProvider = request.providers?.find(
      (name) => !profile.providers.some((provider) => provider.name === name),
    );
    if (unknownProvider) {
      return error(
        "unknown_connection_provider",
        `provider ${unknownProvider} does not exist in profile selector ${request.profile}`,
        400,
      );
    }
    const selectedProfile: AgentProfile = {
      ...structuredClone(profile),
      providers: structuredClone(profile.providers.filter((provider) => requestedProviders?.has(provider.name) ?? true)),
    };
    const selectedContext = new Map<string, Map<string, number | undefined>>();
    for (const provider of selectedProfile.providers) {
      if (provider.protocol !== "openai.chat-completions.v1") continue;
      const candidates = this.options.control.getRouteContextCandidates(provider.route);
      if (!candidates.some(candidate => candidate.pools)) continue;
      const eligible = new Map<string, number | undefined>();
      for (const candidate of candidates) {
        if (candidate.fallback && !request.allowFallback) continue;
        if (!candidate.pools) {
          if (request.contextTokens === undefined) eligible.set(candidate.runtimeId, undefined);
          continue;
        }
        const tokens = request.contextTokens ?? candidate.pools.defaultTokens;
        if (this.contextFits(provider, tokens) && candidate.pools.pools.some(pool => pool.maxTokens === tokens)) {
          eligible.set(candidate.runtimeId, tokens);
        }
      }
      if (!eligible.size) return error("context_capacity_unavailable", "requested context capacity is unavailable for this profile", 400);
      selectedContext.set(provider.route, eligible);
    }
    if (request.contextTokens !== undefined && !selectedContext.size) {
      return error("context_capacity_unavailable", "this profile does not offer selectable context capacity", 400);
    }
    const runtimeConstraints = new Map([...selectedContext].map(([route, candidates]) => [route, new Set(candidates.keys())]));
    const audioOnly = selectedProfile.providers.every(provider => independentAudio(provider.protocol));
    if (audioOnly && this.options.control.usage && !this.options.control.usage.independentAudio) {
      return await this.options.control.usage.runIndependentAudio(() => this.create(request, principal, idempotencyKey, requestUrl, personalStateAuthorized, waitMs, backgroundOnly, timedDemand));
    }
    if (!audioOnly) this.options.control.usage?.check();
    if (audioOnly) {
      selectedProfile.requestScheduling = undefined;
      selectedProfile.usageProtection = undefined;
    }
    const selectedProviderNames = selectedProfile.providers.map((provider) => provider.name);
    const configuredAudience = catalog.audiences.find((item) => item.id === request.audience);
    if (!configuredAudience) return error(
      "connection_audience_unavailable",
      `agent audience ${request.audience} is unavailable`,
      409,
    );
    const advertisedBaseUrl = resolveAgentAudienceBaseUrl(configuredAudience, requestUrl);
    if (!advertisedBaseUrl) return error(
      "connection_audience_unavailable",
      `agent audience ${request.audience} cannot use the request origin`,
      409,
    );
    const audience = { ...structuredClone(configuredAudience), baseUrl: advertisedBaseUrl };
    const normalizedRequest = {
      profile: request.profile,
      ...(request.expectedCatalogRevision
        ? { expectedCatalogRevision: request.expectedCatalogRevision }
        : {}),
      audience: request.audience,
      ...(request.client ? { client: request.client } : {}),
      providers: selectedProviderNames,
      ...(request.contextTokens !== undefined ? { contextTokens: request.contextTokens } : {}),
      ttlSeconds: request.ttlSeconds,
      allowFallback: request.allowFallback,
      deploymentPolicy: request.deploymentPolicy,
    };
    const requestHash = hash(JSON.stringify({
      request: normalizedRequest,
      advertisedBaseUrl,
      personalStateAuthorized,
    }));
    const sessionScope = [
      principal,
      request.profile,
      request.audience,
      request.client ?? "(anonymous)",
      selectedProviderNames.join(","),
    ].join(":");
    return await this.idempotent(
      `${principal}:POST:/v1/agent-connections:${idempotencyKey}`,
      hash(JSON.stringify({ requestHash, timedDemand })),
      async () => await this.withSessionLock(sessionScope, async () => {
        const catalogRevision = this.options.getCatalogRevision();
        if (request.expectedCatalogRevision && request.expectedCatalogRevision !== catalogRevision) {
          return error("catalog_revision_mismatch", "expectedCatalogRevision does not match the active catalog", 409);
        }
        if (selectedProfile.requestScheduling === "background-when-idle" && this.backgroundBlocked()) {
          return this.foregroundConflict();
        }
        const reusable = [...this.records.values()].find((record) => {
          this.refreshLifecycle(record);
          return record.sessionScope === sessionScope && !isTerminal(record.status);
        });
        if (reusable) {
          if (reusable.requestHash !== requestHash) {
            return error(
              "connection_session_conflict",
              "an active connection already exists for this client session with different options",
              409,
            );
          }
          await this.refreshAudioDemand(reusable, principal, idempotencyKey);
          const foreground = selectedProfile.requestScheduling === "foreground-exclusive";
          if (foreground) this.foregroundCreations += 1;
          try {
            if (foreground) {
              const conflict = await this.preemptBackgroundConnections(selectedProfile.schedulingPriority ?? 0);
              if (conflict) return conflict;
            }
            // A new demand renews the allocation without rotating already issued
            // credentials. Their signed expiry still limits each credential.
            const ttl = Math.max(request.ttlSeconds, Math.ceil((Date.parse(reusable.expiresAt) - this.now()) / 1_000));
            const renewed = this.options.control.renewAllocation(reusable.allocationId, ttl);
            if (renewed.status !== 200) return { status: renewed.status, body: renewed.body };
            this.updateExpiry(reusable, renewed.body.expiresAt);
            if (reusable.usesUsageProtection && this.options.control.usage) {
              this.options.control.usage.prepare(reusable.profile.usageProtection!.idleSeconds * 1_000)(true);
            }
            reusable.lastProfileRequestAt = new Date(this.now()).toISOString();
            this.scheduleIdleRelease(reusable);
          } finally {
            if (foreground) this.foregroundCreations -= 1;
          }
          return {
            status: this.public(reusable).status === "ready" ? 201 : 202,
            body: this.public(reusable),
            location: `/v1/agent-connections/${reusable.id}`,
            ...(timedDemand ? {
              demandReplayUntil: agentConnectionIdleDeadline(reusable, reusable.usesUsageProtection
                ? reusable.profile.usageProtection!.idleSeconds : reusable.profile.idleRelease?.idleSeconds ?? 0)
                + this.options.idempotencyTtlMs,
            } : {}),
          };
        }
        const requestedProfile = structuredClone(selectedProfile);
        const audioConnections = new Map<string, AudioConnection>();
        const previous = [...this.records.values()].find(record => record.sessionScope === sessionScope
          && record.requestHash === requestHash && record.status === "failed" && record.audioConnections?.size);
        const primaryAudio = audioOnly ? selectedProfile.providers[0] : undefined;
        const detachedAudio = selectedProfile.providers.filter(provider => independentAudio(provider.protocol) && provider !== primaryAudio);
        const primaryProviders = selectedProfile.providers.filter(provider => !independentAudio(provider.protocol) || provider === primaryAudio);
        const allocationRequest = {
          requirements: primaryProviders.map(provider => ({ capability: provider.capability, route: provider.route })),
          ...(request.client ? { client: request.client } : {}),
          ttlSeconds: request.ttlSeconds,
          allowFallback: request.allowFallback,
          deploymentPolicy: request.deploymentPolicy,
          priority: selectedProfile.schedulingPriority ?? 0,
          capacityPolicy: "wait" as const,
        };
        const selection = this.options.control.resolveAllocationRequest(allocationRequest, runtimeConstraints);
        if (!selection.ok && selection.result.body.error.code === "incompatible_runtimes") return selection.result;
        if (detachedAudio.length) {
          await Promise.all(detachedAudio.map(async provider => {
            const existing = previous?.audioConnections?.get(provider.name);
            const owned = existing && this.records.get(existing.id);
            const childRequest = owned?.parentConnectionId === previous?.id && existing
              ? existing.request : { ...request, providers: [provider.name], client: `larm-audio-${randomUUID()}` };
            // Context pools belong to the LLM; audio routes have no context selection.
            delete childRequest.contextTokens;
            const result = await this.create(childRequest, principal, hash(`${idempotencyKey}:${provider.name}`), requestUrl, false, 0, true, true)
              .catch(() => undefined);
            if (!result || !(typeof result.body === "object" && result.body !== null && "id" in result.body)) {
              audioConnections.set(provider.name, { id: "", request: childRequest });
              return;
            }
            audioConnections.set(provider.name, { id: (result.body as PublicAgentConnection).id, request: childRequest });
          }));
          selectedProfile.providers = primaryProviders;
        }
        const usage = this.options.control.usage;
        const protection = usage?.canProtect && selectedProfile.usageProtection;
        const preparationComplete = protection ? this.options.control.usage!.prepare(protection.idleSeconds * 1000, `${selectedProfile.canonicalProfile}:${selectedProfile.revision}`) : undefined;
        let preparationTransferred = false;
        let createdRecord: ConnectionRecord | undefined;
        const foregroundCreation = selectedProfile.requestScheduling === "foreground-exclusive";
        if (foregroundCreation) this.foregroundCreations += 1;
        try {
          const allocatePrimary = async () => {
            const selection = this.options.control.resolveAllocationRequest(allocationRequest, runtimeConstraints);
            if (!selection.ok) return selection.result;
            if (protection) await this.options.control.activateUsageProtection(selectedProfile.schedulingPriority ?? 0);
            if (foregroundCreation) {
              const conflict = await this.preemptBackgroundConnections(selectedProfile.schedulingPriority ?? 0);
              if (conflict) return conflict;
            }
            return await this.options.control.allocate(allocationRequest, {
              waitForSemanticReadiness: true, independentAudio: audioOnly, runtimeConstraints,
            });
          };
          let primaryError: { code: string; message: string } | undefined;
          const allocated = await allocatePrimary().catch(error => {
            if (!audioConnections.size) throw error;
            return { status: 503 as const, body: { error: { code: "connection_prepare_failed", message: "primary provider preparation failed" } } };
          });
          if (allocated.status !== 200 && allocated.status !== 202) {
            if (!audioOnly) this.options.control.rollbackUsageProfile();
            if (!audioConnections.size) return { status: allocated.status, body: allocated.body };
            primaryError = (allocated.body as { error: { code: string; message: string } }).error;
          }
          const anchor = [...audioConnections.values()].map(child => this.records.get(child.id)).find(child => {
            if (!child) return false;
            this.refreshLifecycle(child);
            return !isTerminal(child.status);
          });
          if (primaryError && !anchor) return { status: allocated.status, body: allocated.body };
          const allocation = primaryError ? {
            id: anchor!.allocationId, status: "failed", expiresAt: anchor!.expiresAt,
            catalogRevision: this.options.getCatalogRevision(),
          } : allocated.body as { id: string; status: string; expiresAt: string; catalogRevision?: string };

          if (!primaryError) {
            const bindings = this.options.control.getAllocation(allocation.id)?.bindings ?? [];
            for (const provider of primaryProviders) {
              const binding = bindings.find(item => item.route === provider.route && item.capability === provider.capability);
              const tokens = binding && selectedContext.get(provider.route)?.get(binding.runtime);
              if (tokens !== undefined && provider.contextWindow) {
                provider.contextWindow = { ...provider.contextWindow, maxTokens: tokens };
              }
            }
          }
          const now = this.now();
          const record: ConnectionRecord = {
            id: this.createId(),
            allocationId: allocation.id,
            ...(primaryError ? { allocationIsAnchor: true } : {}),
            principal,
            bootEpoch: this.options.control.getBootEpoch(),
            catalogRevision: allocation.catalogRevision ?? this.options.getCatalogRevision(),
            selector: structuredClone(selector),
            profile: selectedProfile,
            audience,
            status: primaryError ? "failed" : allocation.status === "ready" ? "probing" : "pending",
            ...(primaryError ? { error: primaryError } : {}),
            createdAt: new Date(now).toISOString(),
            expiresAt: allocation.expiresAt,
            readyDeadline: Math.min(Date.parse(allocation.expiresAt), now + this.options.readyTimeoutMs),
            readyLimit: now + this.options.readyTimeoutMs,
            ...(audioConnections.size ? { audioConnections, requestedProfile } : {}),
            providerHealth: new Map(),
            readinessAbort: new AbortController(),
            generation: 1,
            tokenIssuedAt: Math.floor(now / 1_000),
            personalStateAuthorized,
            sessionScope,
            requestHash,
            activeRequests: new Map(),
            preparationComplete,
            lastProfileRequestAt: new Date(now).toISOString(),
            usesUsageProtection: Boolean(protection),
          };
          this.records.set(record.id, record);
          for (const [name, child] of audioConnections) {
            const childRecord = this.records.get(child.id);
            if (!childRecord) continue;
            if (previous && previous.id === childRecord.parentConnectionId) previous.audioConnections?.delete(name);
            childRecord.parentConnectionId = record.id;
            childRecord.parentAllocationId = record.allocationId;
          }
          this.scheduleReadyDeadline(record);
          this.recordReadiness(record);
          createdRecord = record;
          if (primaryError) { preparationComplete?.(false); record.preparationComplete = undefined; }
          preparationTransferred = true;
          if (selectedProfile.requestScheduling === "background-when-idle" && this.backgroundBlocked()) {
            await this.options.control.releaseAllocation(record.allocationId, "released", new AllocationLifecycleError(
              "foreground_preempted", "request stopped because a higher-priority foreground task requires the provider",
            ));
            this.refreshLifecycle(record);
            return this.foregroundConflict();
          }
          let complete = false;
          if (record.status === "probing" && !backgroundOnly && !audioConnections.size) complete = await this.probeInitial(record);
          if (!complete && !isTerminal(record.status) && waitMs > 0 && !backgroundOnly) {
            complete = await this.waitForReadiness(record, waitMs);
          }
          if (!complete && !isTerminal(record.status)) this.startBackground(record);
          const snapshot = this.public(record);
          const usablePart = !isTerminal(record.status) || [...audioConnections.values()].some(child => {
            const childRecord = this.records.get(child.id);
            return childRecord && !isTerminal(childRecord.status);
          });
          return {
            status: snapshot.status === "ready" ? 201 : usablePart ? 202 : 503,
            body: snapshot,
            location: `/v1/agent-connections/${record.id}`,
          };
        } catch (error) {
          if (!audioOnly) this.options.control.rollbackUsageProfile(createdRecord?.allocationId);
          preparationComplete?.(false);
          if (createdRecord) {
            this.options.control.rollbackUsageProfile(createdRecord.allocationId);
            createdRecord.preparationComplete = undefined;
            createdRecord.status = "failed";
            createdRecord.error = { code: "connection_prepare_failed", message: "connection preparation failed" };
            this.clearIdleTimer(createdRecord);
            await this.options.control.releaseAllocation(createdRecord.allocationId);
          }
          throw error;
        } finally {
          if (foregroundCreation) this.foregroundCreations -= 1;
          if (!preparationTransferred) preparationComplete?.(false);
        }
      }),
      backgroundOnly ? this.audioIdempotency : this.idempotency,
    );
  }

  private async refreshAudioDemand(record: ConnectionRecord, principal: string, key: string): Promise<void> {
    await Promise.all([...(record.audioConnections ?? [])].map(async ([name, child]) => {
      const result = await this.create(child.request, principal, hash(`${key}:${name}`), `${record.audience.baseUrl}/agent-connections`, false, 0, true, true);
      if (result.status !== 201 && result.status !== 202 && !(typeof result.body === "object" && result.body !== null && "id" in result.body)) return;
      child.id = (result.body as PublicAgentConnection).id;
      const childRecord = this.records.get(child.id);
      if (childRecord) {
        childRecord.parentConnectionId = record.id;
        childRecord.parentAllocationId = record.allocationId;
      }
    }));
  }

  isIndependentAudioProvider(id: string, name: string): boolean {
    const record = this.records.get(id);
    const provider = (record?.requestedProfile ?? record?.profile)?.providers.find(provider => provider.name === name);
    return provider !== undefined && independentAudio(provider.protocol);
  }

  providerConnectionId(id: string, name: string): string {
    return this.records.get(id)?.audioConnections?.get(name)?.id ?? id;
  }

  get(id: string, principal: string): AgentConnectionApiResult {
    const found = this.owned(id, principal);
    if ("body" in found) return found;
    this.refreshLifecycle(found);
    return { status: 200, body: this.public(found) };
  }

  async health(id: string, principal: string): Promise<AgentConnectionApiResult> {
    const found = this.owned(id, principal);
    if ("body" in found) return found;
    this.refreshLifecycle(found);
    if (found.audioConnections?.size && found.status !== "released" && found.status !== "expired") {
      const results = await Promise.all([
        this.healthRecord(found),
        ...[...found.audioConnections.values()].map(child => this.health(child.id, principal)),
      ]);
      const providers = results.flatMap(result => (result.body as Partial<AgentConnectionHealth>).providers ?? []);
      const snapshot = this.public(found);
      const ready = snapshot.status === "ready" && providers.every(provider => provider.ready);
      return { status: ready ? 200 : 503, body: {
        id: found.id, status: snapshot.status, ready,
        acceptingRequests: ready && providers.every(provider => provider.acceptingRequests),
        checkedAt: new Date(this.now()).toISOString(),
        providers: found.requestedProfile!.providers.map(provider => providers.find(item => item.name === provider.name)
          ?? this.notReadyHealth(provider.name, provider.capability)),
      } satisfies AgentConnectionHealth };
    }
    if (isTerminal(found.status)) return error("connection_inactive", `connection ${id} is ${found.status}`, 409);
    return await this.healthRecord(found);
  }

  async providerHealth(
    id: string,
    providerName: string,
    principal?: string,
  ): Promise<AgentConnectionApiResult> {
    const found = principal ? this.owned(id, principal) : this.records.get(id) ?? this.lookupError(id);
    if ("body" in found) return found;
    const record = found;
    const child = record.audioConnections?.get(providerName);
    if (child && record.status !== "released" && record.status !== "expired") {
      const childId = child.id;
      const result = await this.providerHealth(childId, providerName, principal);
      this.refreshLifecycle(record);
      if (record.audioConnections?.get(providerName)?.id !== childId
        || this.records.get(childId)?.parentConnectionId !== record.id
        || ["released", "expired"].includes(record.status)) {
        return error("connection_inactive", "provider connection changed during its health check", 409);
      }
      return result;
    }
    const usage = this.options.control.usage;
    if (record.profile.providers.every(provider => independentAudio(provider.protocol)) && usage && !usage.independentAudio) {
      return await usage.runIndependentAudio(() => this.providerHealth(id, providerName, principal));
    }
    this.refreshLifecycle(record);
    if (record.status === "expired") return error("connection_expired", `connection ${id} has expired`, 410);
    if (record.status === "released" || record.status === "failed") {
      return error("connection_inactive", `connection ${id} is ${record.status}`, 409);
    }
    const provider = record.profile.providers.find((item) => item.name === providerName);
    if (!provider) return error(
      "connection_provider_not_found",
      `provider ${providerName} does not exist`,
      404,
    );
    const generation = record.generation;
    const health = isTerminal(record.status) || record.status === "pending"
      ? this.notReadyHealth(provider.name, provider.capability)
      : await this.options.semantic.check({ allocationId: record.allocationId, provider });
    this.refreshLifecycle(record);
    if (isTerminal(record.status) || record.generation !== generation) {
      return error("connection_inactive", "connection changed during its health check", 409);
    }
    return { status: health.ready ? 200 : 503, body: health };
  }

  async claim(
    id: string, principal: string, format: "openai-provider-v1" | "larm-embedding-provider-v1",
    personalStateAuthorized = false, providerNames?: string[],
  ): Promise<AgentConnectionApiResult> {
    const found = this.owned(id, principal);
    if ("body" in found) return found;
    const available = found.requestedProfile?.providers ?? found.profile.providers;
    if (providerNames?.some(name => !available.some(provider => provider.name === name))) {
      return error("unknown_connection_provider", "requested provider does not exist in this connection", 400);
    }
    if (!found.audioConnections?.size) return await this.claimPrimary(id, principal, format, personalStateAuthorized, providerNames);
    if (found.status === "released" || found.status === "expired") return error("connection_inactive", "connection is closed", 409);
    const selected = available.filter(provider => !providerNames || providerNames.includes(provider.name));
    const expectedFormat = selected.every(provider => provider.protocol === "larm.embedding.v1") ? "larm-embedding-provider-v1" : "openai-provider-v1";
    if (format !== expectedFormat) return error("claim_format_mismatch", "claim format does not match requested providers", 409);
    const primary = selected.filter(provider => !found.audioConnections!.has(provider.name));
    const primaryFormat = primary.every(provider => provider.protocol === "larm.embedding.v1") ? "larm-embedding-provider-v1" : "openai-provider-v1";
    const results = await Promise.all([
      ...(primary.length ? [this.claimPrimary(id, principal, primaryFormat, personalStateAuthorized, primary.map(provider => provider.name))] : []),
      ...selected.filter(provider => found.audioConnections!.has(provider.name)).map(provider =>
        this.claimPrimary(found.audioConnections!.get(provider.name)!.id, principal, format, false)),
    ]);
    const rejected = results.find(result => result.status !== 200);
    if (rejected) return rejected;
    const claims = results.map(result => result.body as AgentConnectionClaim);
    const providers = claims.flatMap(claim => claim.providers);
    const expiresAt = new Date(Math.min(...claims.map(claim => Date.parse(claim.expiresAt)))).toISOString();
    const body: AgentConnectionClaim = {
      id: found.id, allocationId: found.allocationId, status: "ready", audience: found.audience.id,
      providers: selected.map(provider => {
        const descriptor = providers.find(item => item.name === provider.name)!;
        const child = found.audioConnections!.get(provider.name);
        const owner = child ? this.records.get(child.id)! : found;
        return { ...descriptor, credential: { ...descriptor.credential, expiresAt,
          token: this.providerToken({ ...owner, expiresAt }, provider.name, provider.capability),
        }, health: { ...descriptor.health,
          url: `${found.audience.baseUrl}/agent-connections/${found.id}/providers/${provider.name}/health`,
        } };
      }),
      services: this.services(found),
      expiresAt,
      ...(claims.find(claim => claim.contextControl)?.contextControl ? { contextControl: claims.find(claim => claim.contextControl)!.contextControl } : {}),
    };
    return { status: 200, body };
  }

  private async claimPrimary(
    id: string,
    principal: string,
    format: "openai-provider-v1" | "larm-embedding-provider-v1",
    personalStateAuthorized = false,
    providerNames?: string[],
  ): Promise<AgentConnectionApiResult> {
    const found = this.owned(id, principal);
    if ("body" in found) return found;
    const usage = this.options.control.usage;
    if (found.profile.providers.every(provider => independentAudio(provider.protocol)) && usage && !usage.independentAudio) {
      return await usage.runIndependentAudio(() => this.claimPrimary(id, principal, format, personalStateAuthorized, providerNames));
    }
    if (found.personalStateAuthorized && !personalStateAuthorized) {
      return error(
        "connection_auth_required",
        "standard bearer authentication is required to claim Personal State scopes",
        401,
      );
    }
    this.refreshLifecycle(found);
    if (found.status === "pending" || found.status === "probing") {
      return error("connection_not_ready", `connection ${id} is ${found.status}`, 409);
    }
    if (found.status !== "ready") {
      if (found.status === "expired") {
        return error("connection_expired", `connection ${id} has expired`, 410);
      }
      return error("connection_inactive", `connection ${id} is ${found.status}`, 409);
    }
    const selected = found.profile.providers.filter(provider => !providerNames || providerNames.includes(provider.name));
    const embeddingOnly = selected.every(
      (provider) => provider.protocol === "larm.embedding.v1",
    );
    const expectedFormat = embeddingOnly ? "larm-embedding-provider-v1" : "openai-provider-v1";
    if (format !== expectedFormat) {
      return error(
        "claim_format_mismatch",
        `connection ${id} requires claim format ${expectedFormat}`,
        409,
      );
    }
    const current = await this.healthRecord(found, selected);
    this.refreshLifecycle(found);
    if (found.status !== "ready") return error("connection_inactive", `connection ${id} is ${found.status}`, 409);
    if (current.status !== 200) {
      return error("provider_semantic_not_ready", "one or more providers are not semantically ready", 503);
    }
    const base = new URL(found.audience.baseUrl);
    const scheme: "http" | "https" = base.protocol === "https:" ? "https" : "http";
    const port = base.port ? Number(base.port) : scheme === "https" ? 443 : 80;
    const health = (current.body as AgentConnectionHealth).providers;
    const embeddingUnavailable = selected
      .filter((provider) => provider.protocol === "larm.embedding.v1")
      .some((provider) =>
        !provider.embeddingSpace
        || !health.find((item) => item.name === provider.name)?.capacity
      );
    if (embeddingUnavailable) {
      return error("provider_capacity_unavailable", "embedding provider capacity is unavailable", 503);
    }
    const providers = selected.map((provider) => {
      const providerHealth = health.find((item) => item.name === provider.name);
      if (provider.protocol === "larm.embedding.v1") {
        const embeddingSpace = provider.embeddingSpace!;
        const capacity = providerHealth!.capacity!;
        return {
          name: provider.name,
          capability: provider.capability,
          apiStyle: "larm-embedding" as const,
          protocol: "larm.embedding.v1" as const,
          scheme,
          host: base.hostname,
          port,
          baseUrl: found.audience.baseUrl,
          endpoint: `${base.origin}/v1/embed`,
          model: provider.publicModel,
          embeddingSpace,
          capacity: {
            ...capacity,
            ready: true as const,
          },
          health: {
            url: `${found.audience.baseUrl}/agent-connections/${found.id}/providers/${provider.name}/health`,
            kind: "semantic-inference" as const,
            maxAgeMs: 10_000 as const,
          },
          credential: {
            type: "bearer" as const,
            token: this.providerToken(found, provider.name, provider.capability),
            expiresAt: found.expiresAt,
          },
          configuration: {
            kind: "larm-embedding-provider-v1" as const,
            fields: {
              daemonURL: found.audience.baseUrl,
              model: provider.publicModel,
              dimension: embeddingSpace.dimension,
            },
            secretFields: { accessToken: "credential.token" as const },
          },
        };
      }
      if (provider.protocol === "larm.system-one.v1") {
        return {
          name: provider.name,
          ...(provider.description ? { description: provider.description } : {}),
          ...(systemOneApiInfo(provider.publicModel) ? { api: systemOneApiInfo(provider.publicModel) } : {}),
          capability: systemOneAgentProviderDescriptorSchema.shape.capability.parse(provider.capability),
          apiStyle: "larm-system-one" as const,
          protocol: "larm.system-one.v1" as const,
          scheme,
          host: base.hostname,
          port,
          baseUrl: found.audience.baseUrl,
          endpoint: `${base.origin}/v1/systemone`,
          model: provider.publicModel,
          health: {
            url: `${found.audience.baseUrl}/agent-connections/${found.id}/providers/${provider.name}/health`,
            kind: "semantic-inference" as const,
            maxAgeMs: 10_000 as const,
          },
          credential: {
            type: "bearer" as const,
            token: this.providerToken(found, provider.name, provider.capability),
            expiresAt: found.expiresAt,
          },
          configuration: {
            kind: "larm-system-one-provider-v1" as const,
            fields: { daemonURL: found.audience.baseUrl, model: provider.publicModel },
            secretFields: { accessToken: "credential.token" as const },
          },
        };
      }
      if (provider.protocol === "larm.visual-perception.v1") {
        return {
          name: provider.name,
          capability: visualPerceptionAgentProviderDescriptorSchema.shape.capability.parse(provider.capability),
          apiStyle: "larm-visual-perception" as const,
          protocol: "larm.visual-perception.v1" as const,
          scheme,
          host: base.hostname,
          port,
          baseUrl: found.audience.baseUrl,
          endpoint: `${base.origin}/v1/vision/perceive`,
          model: provider.publicModel,
          health: {
            url: `${found.audience.baseUrl}/agent-connections/${found.id}/providers/${provider.name}/health`,
            kind: "semantic-inference" as const,
            maxAgeMs: 10_000 as const,
          },
          credential: {
            type: "bearer" as const,
            token: this.providerToken(found, provider.name, provider.capability),
            expiresAt: found.expiresAt,
          },
          configuration: {
            kind: "larm-visual-perception-provider-v1" as const,
            fields: { daemonURL: found.audience.baseUrl, model: provider.publicModel },
            secretFields: { accessToken: "credential.token" as const },
          },
        };
      }
      if ((provider.protocol === "larm.image-vectorization.v1" || provider.protocol === "larm.image-vectorization.v2")) {
        return {
          name: provider.name,
          capability: imageVectorizationAgentProviderDescriptorSchema.shape.capability.parse(provider.capability),
          apiStyle: "larm-image-vectorization" as const,
          protocol: provider.protocol,
          scheme,
          host: base.hostname,
          port,
          baseUrl: found.audience.baseUrl,
          endpoint: `${base.origin}${provider.protocol === "larm.image-vectorization.v2" ? "/v2/images/vectorize" : "/v1/images/vectorize"}`,
          model: provider.publicModel,
          health: {
            url: `${found.audience.baseUrl}/agent-connections/${found.id}/providers/${provider.name}/health`,
            kind: "semantic-inference" as const,
            maxAgeMs: 10_000 as const,
          },
          credential: {
            type: "bearer" as const,
            token: this.providerToken(found, provider.name, provider.capability),
            expiresAt: found.expiresAt,
          },
          configuration: {
            kind: "larm-image-vectorization-provider-v1" as const,
            fields: { daemonURL: found.audience.baseUrl, model: provider.publicModel },
            secretFields: { accessToken: "credential.token" as const },
          },
        };
      }
      return {
        name: provider.name,
        capability: provider.capability,
        apiStyle: "openai" as const,
        protocol: provider.protocol,
        ...(provider.chatInput ? { supportedCapabilities: provider.supportedCapabilities } : {}),
        scheme,
        host: base.hostname,
        port,
        baseUrl: found.audience.baseUrl,
        model: provider.publicModel,
        ...(provider.contextWindow ? { contextWindow: provider.contextWindow } : {}),
        ...(provider.chatInput ? { chatInput: this.publicChatInput(provider.chatInput) } : {}),
        health: {
          url: `${found.audience.baseUrl}/agent-connections/${found.id}/providers/${provider.name}/health`,
          kind: provider.protocol === "openai.audio-speech.v1" ? "health-check" as const : "semantic-inference" as const,
          maxAgeMs: 10_000 as const,
        },
        credential: {
          type: "bearer" as const,
          token: this.providerToken(found, provider.name, provider.capability),
          expiresAt: found.expiresAt,
        },
        configuration: {
          kind: "openai-provider-v1" as const,
          fields: { baseURL: found.audience.baseUrl, model: provider.publicModel },
          secretFields: { apiKey: "credential.token" as const },
        },
      };
    });
    const body: AgentConnectionClaim = {
      id: found.id,
      allocationId: found.allocationId,
      status: "ready",
      audience: found.audience.id,
      providers,
      services: this.services(found),
      ...(selected.some(provider => provider.protocol === "openai.chat-completions.v1") && this.personalStateAuthorized(found) ? {
        contextControl: {
          contractVersion: "larm-personal-state.v1" as const,
          subjectDigest: personalStateSubjectDigest(found.principal),
          scopes: [...PERSONAL_STATE_SCOPES],
        },
      } : {}),
      expiresAt: found.expiresAt,
    };
    return { status: 200, body };
  }

  async renew(
    id: string,
    ttlSeconds: number,
    principal: string,
    idempotencyKey: string,
    timedReplay = false,
  ): Promise<AgentConnectionApiResult> {
    return await this.idempotent(
      `${principal}:POST:/v1/agent-connections/${id}/renew:${idempotencyKey}`,
      hash(JSON.stringify({ ttlSeconds, timedReplay })),
      async () => {
        const found = this.owned(id, principal);
        if ("body" in found) return found;
        this.refreshLifecycle(found);
        if (found.status === "expired") return error("connection_expired", `connection ${id} has expired`, 410);
        if (found.status === "released") return error("connection_inactive", "connection was released", 409);
        const children: ConnectionRecord[] = [];
        for (const child of found.audioConnections?.values() ?? []) {
          const record = this.records.get(child.id);
          if (!record || record.parentConnectionId !== id || record.principal !== principal) continue;
          this.refreshLifecycle(record);
          if (!isTerminal(record.status)) children.push(record);
        }
        const targets = isTerminal(found.status) ? children : [found, ...children];
        if (targets.length === 0) return error("connection_inactive", "no providers remain active", 409);
        const renewed = this.options.control.renewAllocations(targets.map(record => record.allocationId), ttlSeconds);
        if (renewed.status !== 200) return { status: renewed.status, body: renewed.body };
        const expiry = renewed.body[0]!.expiresAt;
        const issuedAt = Math.floor(this.now() / 1_000);
        for (const record of targets) {
          this.updateExpiry(record, expiry);
          record.generation += 1;
          record.tokenIssuedAt = issuedAt;
        }
        if (isTerminal(found.status)) found.expiresAt = expiry;
        return { status: 200, body: this.public(found) };
      },
      this.renewalIdempotency, timedReplay,
    );
  }

  private updateExpiry(record: ConnectionRecord, expiresAt: string): void {
    record.expiresAt = expiresAt;
    if (record.status === "pending" || record.status === "probing") {
      record.readyDeadline = Math.min(record.readyLimit, Date.parse(expiresAt));
      this.scheduleReadyDeadline(record);
    }
    this.scheduleCacheExpiry(record);
  }

  async release(id: string, principal: string): Promise<AgentConnectionApiResult> {
    const found = this.owned(id, principal);
    if ("body" in found) return found;
    return await this.withSessionLock(found.sessionScope, async () => {
      const releasePrimary = found.status !== "released" && found.status !== "expired";
      if (releasePrimary) {
        // Publish cancellation before child cleanup or allocation release can wake
        // readiness work and make it mistake this release for an external failure.
        found.status = "released";
        found.releasedAt = new Date(this.now()).toISOString();
        this.clearIdleTimer(found);
        this.refreshLifecycle(found);
      }
      for (const child of found.audioConnections?.values() ?? []) {
        if (this.records.get(child.id)?.parentConnectionId === id) await this.release(child.id, principal);
      }
      // Allocation release is idempotent, including retries after cleanup failed.
      if (!found.allocationIsAnchor) await this.options.control.releaseAllocation(found.allocationId);
      this.pruneHistory();
      return { status: 204, body: undefined };
    });
  }

  verifyProviderToken(token: string): VerifiedProviderToken {
    if (token.length > 4_096) throw new ConnectionTokenError("invalid_token", "provider bearer token is too long");
    const payload = this.options.tokenCodec.verify(token);
    const record = this.records.get(payload.connection);
    if (!record || record.bootEpoch !== this.options.control.getBootEpoch()) {
      throw new ConnectionTokenError("invalid_token", "provider bearer token does not name an active connection");
    }
    this.refreshLifecycle(record);
    if (record.error?.code === "foreground_idle_timeout") {
      throw new ConnectionTokenError(
        "connection_idle_released",
        "provider bearer token belongs to an idle-released connection",
      );
    }
    const provider = record.profile.providers.find((item) => item.name === payload.provider);
    const binding = this.options.control.getAllocation(record.allocationId)?.bindings.find(
      (item) => item.capability === provider?.capability,
    );
    if (
      record.status !== "ready"
      || !provider
      || payload.epoch !== record.bootEpoch
      || payload.allocation !== record.allocationId
      || payload.capability !== provider.capability
      || payload.audience !== record.audience.id
      || payload.generation !== record.generation
      || payload.iat !== record.tokenIssuedAt
      || payload.exp > Math.floor(Date.parse(record.expiresAt) / 1_000)
      || payload.providerRevision !== binding?.providerRevision
      || payload.instanceId !== binding?.instanceId
      || payload.instanceGeneration !== binding?.instanceGeneration
    ) {
      throw new ConnectionTokenError("invalid_token", "provider bearer token is no longer valid");
    }
    return { record, provider, payload };
  }

  async beginProviderRequest(
    connectionId: string,
    requestId: string,
    protocol: RuntimeProtocol,
    countsAsForegroundActivity = true,
  ): Promise<"accepted" | "foreground_active" | "foreground_preemption_failed" | "connection_inactive"> {
    const record = this.records.get(connectionId);
    if (!record) return "connection_inactive";
    this.options.control.usage?.check(record.principal);
    this.refreshLifecycle(record);
    if (record.status !== "ready" || record.activeRequests.has(requestId)) return "connection_inactive";
    if (record.profile.requestScheduling === "background-when-idle" && this.backgroundBlocked()) return "foreground_active";
    const foreground = countsAsForegroundActivity
      && record.profile.idleRelease?.enabled === true
      && record.profile.idleRelease.activityProtocols.some((candidate) => candidate === protocol);
    const exclusive = countsAsForegroundActivity && !independentAudio(protocol) && record.profile.requestScheduling === "foreground-exclusive";
    record.activeRequests.set(requestId, { foreground, exclusive });
    if (foreground) this.clearIdleTimer(record);
    try {
      if (exclusive) {
        const conflict = await this.preemptBackgroundConnections(record.profile.schedulingPriority ?? 0);
        if (conflict) {
          this.finishProviderRequest(connectionId, requestId);
          return "foreground_preemption_failed";
        }
      }
      this.refreshLifecycle(record);
      if (record.status !== "ready") {
        this.finishProviderRequest(connectionId, requestId);
        return "connection_inactive";
      }
      return "accepted";
    } catch (error) {
      this.finishProviderRequest(connectionId, requestId);
      throw error;
    }
  }

  finishProviderRequest(connectionId: string, requestId: string): void {
    const record = this.records.get(connectionId);
    const active = record?.activeRequests.get(requestId);
    if (!record || !active) return;
    record.activeRequests.delete(requestId);
    for (const notify of [...this.requestDrainWaiters]) notify();
    if (active.foreground && record.status === "ready") {
      record.lastForegroundActivityAt = new Date(this.now()).toISOString();
    }
    this.scheduleIdleRelease(record);
  }

  private async healthRecord(record: ConnectionRecord, selectedProviders = record.profile.providers): Promise<AgentConnectionApiResult> {
    this.refreshLifecycle(record);
    const providers: AgentProviderHealth[] = [];
    if (isTerminal(record.status) || record.status === "pending") {
      for (const provider of selectedProviders) {
        providers.push(this.notReadyHealth(provider.name, provider.capability));
      }
    } else {
      const checks = Promise.all(selectedProviders.map(async provider => {
        const health = await this.options.semantic.check({ allocationId: record.allocationId, provider });
        if (!isTerminal(record.status)) {
          record.providerHealth.set(provider.name, health);
          this.recordReadiness(record);
        }
        return health;
      }));
      try {
        providers.push(...await (record.status === "ready" ? checks : withAbort(checks, record.readinessAbort.signal)));
      } catch (error) {
        if (!record.readinessAbort.signal.aborted) throw error;
      }
    }
    // Readiness may await a backend while the allocation expires or is released.
    this.refreshLifecycle(record);
    if (isTerminal(record.status)) {
      providers.splice(0, providers.length, ...selectedProviders.map(provider =>
        this.notReadyHealth(provider.name, provider.capability)));
    }
    const ready = !isTerminal(record.status) && record.status !== "pending" && providers.every((provider) => provider.ready);
    const acceptingRequests = ready && providers.every((provider) => provider.acceptingRequests);
    if (ready && selectedProviders.length === record.profile.providers.length && record.status === "probing") this.markReady(record);
    const body: AgentConnectionHealth = {
      id: record.id,
      status: record.status,
      ready,
      acceptingRequests,
      checkedAt: new Date(this.now()).toISOString(),
      providers,
    };
    return { status: ready ? 200 : 503, body };
  }

  private backgroundBlocked(): boolean {
    return this.foregroundCreations > 0 || [...this.records.values()].some(record => {
      this.refreshLifecycle(record);
      return [...record.activeRequests.values()].some(request => request.exclusive)
        || (!isTerminal(record.status)
          && record.profile.requestScheduling === "foreground-exclusive"
          && !record.usesUsageProtection
          && record.profile.idleRelease?.enabled === true
          && this.idleDeadline(record) > this.now());
    });
  }

  private foregroundConflict(): AgentConnectionApiResult {
    return { ...error("provider_conflict", "background work must wait for the foreground connection to become idle", 409), retryAfterSeconds: 1 };
  }

  private async preemptBackgroundConnections(
    preemptingPriority: number,
  ): Promise<AgentConnectionApiResult | undefined> {
    const victims = [...this.records.values()].filter(record =>
      record.profile.requestScheduling === "background-when-idle"
      && (!isTerminal(record.status) || record.activeRequests.size > 0)
    );
    const released = this.options.control.preemptAllocations(victims.map(record => record.allocationId), preemptingPriority);
    if (released.status !== 200) {
      return error("provider_conflict", "background work could not be preempted by the foreground request", 409);
    }
    for (const record of victims) {
      record.preparationComplete?.(false); record.preparationComplete = undefined;
      record.status = "failed";
      record.releasedAt ??= new Date(this.now()).toISOString();
      record.error = {
        code: "foreground_preempted",
        message: "request stopped because a higher-priority foreground task requires the provider",
      };
    }
    if (victims.some(record => record.activeRequests.size > 0)) {
      const drained = await new Promise<boolean>(resolve => {
        const complete = (success: boolean) => { clearTimeout(timer); this.requestDrainWaiters.delete(check); resolve(success); };
        const check = () => { if (victims.every(record => record.activeRequests.size === 0)) complete(true); };
        const timer = setTimeout(() => complete(false), 2000);
        timer.unref?.();
        this.requestDrainWaiters.add(check);
        check();
      });
      if (!drained) return error("provider_conflict", "background requests have not released their execution resources", 409);
    }
    this.pruneHistory();
    return undefined;
  }

  private notReadyHealth(name: string, capability: string): AgentProviderHealth {
    return { name, capability, ready: false, acceptingRequests: false, reason: "connection_not_ready" };
  }

  private async probeInitial(record: ConnectionRecord): Promise<boolean> {
    if (isTerminal(record.status) || (record.profile.requestScheduling === "background-when-idle" && this.backgroundBlocked())) return false;
    const health = await this.healthRecord(record);
    this.refreshLifecycle(record);
    if (isTerminal(record.status)) return false;
    if (health.status === 200) return true;
    const providers = (health.body as AgentConnectionHealth).providers;
    const mismatch = providers.find((provider) => provider.reason === "provider_contract_mismatch");
    if (mismatch) {
      this.options.control.rollbackUsageProfile(record.allocationId);
      record.preparationComplete?.(false); record.preparationComplete = undefined;
      record.status = "failed";
      this.clearIdleTimer(record);
      record.error = {
        code: "provider_contract_mismatch",
        message: `provider ${mismatch.name} rejected its fixed readiness contract`,
      };
      await this.options.control.releaseAllocation(record.allocationId);
      this.pruneHistory();
      return true;
    }
    return false;
  }

  private startBackground(record: ConnectionRecord): void {
    if (this.background.has(record.id)) return;
    this.background.add(record.id);
    void this.runBackground(record).catch(async () => {
      if (isTerminal(record.status)) return;
      this.options.control.rollbackUsageProfile(record.allocationId);
      record.preparationComplete?.(false); record.preparationComplete = undefined;
      record.status = "failed";
      record.error = { code: "connection_prepare_failed", message: "connection preparation failed" };
      await this.options.control.releaseAllocation(record.allocationId);
    }).finally(() => this.background.delete(record.id));
  }

  private async waitForReadiness(record: ConnectionRecord, waitMs: number): Promise<boolean> {
    const deadline = Math.min(record.readyDeadline, this.now() + waitMs);
    while (!isTerminal(record.status) && this.now() < deadline) {
      this.refreshLifecycle(record);
      if (isTerminal(record.status)) return true;
      const allocation = this.options.control.getAllocation(record.allocationId);
      if (allocation?.status === "ready") {
        record.status = "probing";
        if (await this.probeInitial(record)) return true;
        if (isTerminal(record.status)) return true;
      }
      const remaining = deadline - this.now();
      if (remaining > 0) {
        if (allocation && (allocation.status === "pending" || allocation.status === "waiting")) await this.options.control.waitForAllocation(record.allocationId, undefined, remaining);
        else await this.sleep(Math.min(Math.max(1, remaining), Math.max(1_000, this.options.pollIntervalMs)));
      }
    }
    return isTerminal(record.status) || record.status === "ready";
  }

  private async runBackground(record: ConnectionRecord): Promise<void> {
    while (!isTerminal(record.status) && this.now() < record.readyDeadline) {
      this.refreshLifecycle(record);
      if (isTerminal(record.status)) return;
      const allocation = this.options.control.getAllocation(record.allocationId);
      if (allocation?.status === "ready") {
        record.status = "probing";
        if (await this.probeInitial(record)) return;
        if (isTerminal(record.status)) return;
      }
      const remaining = Math.max(0, record.readyDeadline - this.now());
      if (remaining > 0) {
        if (allocation && (allocation.status === "pending" || allocation.status === "waiting")) await this.options.control.waitForAllocation(record.allocationId, undefined, remaining);
        else await this.sleep(Math.min(remaining, Math.max(1_000, this.options.pollIntervalMs)));
      }
    }
    this.expireReadiness(record);
  }

  private scheduleReadyDeadline(record: ConnectionRecord): void {
    if (record.readyTimer) clearTimeout(record.readyTimer);
    if (isTerminal(record.status) || record.status === "ready") return;
    const timer = setTimeout(() => {
      if (record.readyTimer !== timer) return;
      record.readyTimer = undefined;
      this.refreshLifecycle(record);
      if (!isTerminal(record.status) && record.status !== "ready") this.scheduleReadyDeadline(record);
    }, Math.max(1, record.readyDeadline - this.now()));
    record.readyTimer = timer;
    timer.unref?.();
  }

  private expireReadiness(record: ConnectionRecord): void {
    if (isTerminal(record.status) || record.status === "ready" || this.now() < record.readyDeadline) return;
    const waiting = this.options.control.getAllocation(record.allocationId)?.status === "waiting";
    const reason = this.options.control.getAllocationWaitReason(record.allocationId);
    this.options.control.rollbackUsageProfile(record.allocationId);
    record.preparationComplete?.(false); record.preparationComplete = undefined;
    record.status = "failed";
    record.readinessAbort.abort(new Error("connection readiness deadline exceeded"));
    record.error = {
      code: waiting ? "connection_capacity_timeout" : "connection_ready_timeout",
      message: waiting
        ? `connection capacity wait exceeded its deadline (${reason?.reason ?? "scheduling_policy"}${reason?.runtime ? `: ${reason.runtime}` : ""})`
        : "connection did not become semantically ready before its deadline",
    };
    this.clearIdleTimer(record);
    this.pruneHistory();
    this.recordReadiness(record);
    // Publish the terminal state before waiting for backend cleanup.
    void this.options.control.releaseAllocation(record.allocationId).catch(() => {
      this.options.onEvent?.({ name: "agent_connection_cleanup_failed", labels: { connection: record.id, allocation: record.allocationId } });
    });
  }

  private recordReadiness(record: ConnectionRecord): void {
    if (isTerminal(record.status)) record.terminalAt ??= record.releasedAt ? Date.parse(record.releasedAt) : this.now();
    if (!this.options.onEvent) return;
    const allocation = this.options.control.getAllocation(record.allocationId);
    const wait = this.options.control.getAllocationWaitReason(record.allocationId);
    const labels = {
      connection: record.id, allocation: record.allocationId, profile: record.selector.id,
      status: record.status, allocationStatus: allocation?.status ?? "missing",
      providers: record.profile.providers.map(provider => `${provider.name}:${
        record.providerHealth.get(provider.name)?.ready ? "ready" : record.providerHealth.get(provider.name)?.reason ?? "connection_not_ready"
      }`).join(","),
      reason: record.error?.code ?? wait?.reason ?? "semantic_readiness",
      ...(wait?.runtime ? { runtime: wait.runtime } : {}),
      readyDeadline: new Date(record.readyDeadline).toISOString(),
    };
    const fingerprint = JSON.stringify(labels);
    if (record.lastReadinessEvent === fingerprint) return;
    record.lastReadinessEvent = fingerprint;
    this.options.onEvent({ name: "agent_connection_readiness_changed", labels });
  }

  private refreshLifecycle(record: ConnectionRecord): void {
    if (isTerminal(record.status)) {
      record.readinessAbort.abort(new Error("connection is terminal"));
      if (record.readyTimer) clearTimeout(record.readyTimer);
      record.readyTimer = undefined;
      record.preparationComplete?.(false); record.preparationComplete = undefined;
      this.recordReadiness(record);
      return;
    }
    this.expireReadiness(record);
    if (isTerminal(record.status)) return;
    const allocation = this.options.control.getAllocation(record.allocationId);
    if (!allocation) {
      record.preparationComplete?.(false); record.preparationComplete = undefined;
      record.status = "failed";
      this.clearIdleTimer(record);
      record.error = { code: "allocation_missing", message: "owned allocation is unavailable" };
      this.pruneHistory();
      return;
    }
    record.expiresAt = allocation.expiresAt;
    if (allocation.status === "expired") {
      record.preparationComplete?.(false); record.preparationComplete = undefined;
      record.status = "expired";
      this.clearIdleTimer(record);
      this.pruneHistory();
      return;
    }
    if (allocation.status === "released") {
      record.preparationComplete?.(false); record.preparationComplete = undefined;
      record.status = "failed";
      this.clearIdleTimer(record);
      record.error = allocation.error
        ?? { code: "allocation_released", message: "owned allocation was released unexpectedly" };
      this.pruneHistory();
      return;
    }
    if (allocation.status === "failed") {
      record.preparationComplete?.(false); record.preparationComplete = undefined;
      record.status = "failed";
      this.clearIdleTimer(record);
      record.error = allocation.error ?? { code: "allocation_failed", message: "owned allocation failed" };
      this.pruneHistory();
    }
  }

  private public(record: ConnectionRecord): PublicAgentConnection {
    this.recordReadiness(record);
    const allocation = this.options.control.getAllocation(record.allocationId);
    const phase = isTerminal(record.status)
      ? "terminal" as const
      : record.status === "ready"
      ? "ready" as const
      : record.status === "probing"
      ? "probing" as const
      : allocation?.status === "waiting"
      ? "waiting-capacity" as const
      : "deploying" as const;
    const providerReadiness = record.status === "ready"
      ? "ready" as const
      : isTerminal(record.status)
      ? "failed" as const
      : record.status === "probing"
      ? "probing" as const
      : allocation?.status === "waiting"
      ? "waiting" as const
      : "deploying" as const;
    const result: PublicAgentConnection = {
      id: record.id,
      allocationId: record.allocationId,
      bootEpoch: record.bootEpoch,
      catalogRevision: record.catalogRevision,
      profile: record.selector.id as AgentProfileSelectorId,
      agentProfile: record.profile.id,
      profileRevision: record.profile.revision,
      audience: record.audience.id,
      audienceRevision: record.audience.revision,
      status: record.status,
      phase,
      providers: record.profile.providers.map((provider) => {
        const binding = allocation?.bindings.find((item) =>
          item.capability === provider.capability && item.route === provider.route
        );
        const startupPolicy = binding
          ? this.options.control.getRuntimeStartupPolicy(binding.runtime)
          : undefined;
        return {
          name: provider.name,
          capability: provider.capability,
          supportedCapabilities: provider.supportedCapabilities,
          protocol: provider.protocol,
          endpoint: agentProviderEndpoint(provider.protocol),
          model: provider.publicModel,
          ...(startupPolicy ? { startupPolicy } : {}),
          ...(systemOneApiInfo(provider.publicModel) ? { api: systemOneApiInfo(provider.publicModel) } : {}),
          ...(provider.embeddingSpace ? { embeddingSpace: provider.embeddingSpace } : {}),
          ...(provider.contextWindow ? { contextWindow: provider.contextWindow } : {}),
        ...(provider.chatInput ? { chatInput: this.publicChatInput(provider.chatInput) } : {}),
          readiness: record.status === "probing" && record.providerHealth.get(provider.name)?.ready
            ? "ready" : providerReadiness,
          claimable: record.status === "ready"
            && this.options.semantic.peek({ allocationId: record.allocationId, provider })?.ready === true,
        };
      }),
      services: this.services(record),
      createdAt: record.createdAt,
      expiresAt: record.expiresAt,
      readyDeadline: new Date(record.readyDeadline).toISOString(),
      ...(record.lastForegroundActivityAt
        ? { lastForegroundActivityAt: record.lastForegroundActivityAt }
        : {}),
      ...(record.idleReleaseAt ? { idleReleaseAt: record.idleReleaseAt } : {}),
      ...(record.releasedAt ? { releasedAt: record.releasedAt } : {}),
      ...(record.error ? { error: record.error } : {}),
    };
    if (record.requestedProfile) {
      const children = [...(record.audioConnections?.values() ?? [])].map(child => {
        const childRecord = this.records.get(child.id);
        if (!childRecord) return undefined;
        this.refreshLifecycle(childRecord);
        return this.public(childRecord);
      });
      const expiries = children.flatMap(child => child && !isTerminal(child.status) ? [Date.parse(child.expiresAt)] : []);
      if (!isTerminal(record.status) || !expiries.length) expiries.push(Date.parse(record.expiresAt));
      result.expiresAt = new Date(Math.min(...expiries)).toISOString();
      const providers = [...result.providers, ...children.flatMap(child => child?.providers ?? [])];
      result.providers = record.requestedProfile!.providers.map(provider => providers.find(item => item.name === provider.name) ?? {
        name: provider.name, capability: provider.capability, supportedCapabilities: provider.supportedCapabilities,
        protocol: provider.protocol, endpoint: agentProviderEndpoint(provider.protocol), model: provider.publicModel,
        readiness: "failed", claimable: false,
      });
      if (record.status !== "released" && record.status !== "expired") {
        const statuses = [record.status, ...children.map(child => child?.status ?? "failed")];
        result.status = statuses.every(status => status === "ready") ? "ready"
          : statuses.some(status => status === "pending" || status === "probing") ? "probing" : "failed";
        const phases = [phase, ...children.map(child => child?.phase)];
        // A ready subset remains claimable, but the whole connection still has
        // to pass capacity admission and deployment before probing can finish.
        result.phase = result.status === "ready" ? "ready" : result.status === "failed" ? "terminal"
          : phases.includes("waiting-capacity") ? "waiting-capacity"
          : phases.includes("deploying") ? "deploying" : "probing";
      }
    }
    return result;
  }

  private services(record: ConnectionRecord): PublicAgentConnection["services"] {
    return record.selector.services.map((service) => ({
      ...structuredClone(service),
      url: new URL(service.endpoint, record.audience.baseUrl).toString(),
    }));
  }

  private providerToken(record: ConnectionRecord, provider: string, capability: string): string {
    const binding = this.options.control.getAllocation(record.allocationId)?.bindings.find(
      (item) => item.capability === capability,
    );
    return this.options.tokenCodec.sign({
      v: 1,
      epoch: record.bootEpoch,
      connection: record.id,
      allocation: record.allocationId,
      provider,
      capability,
      audience: record.audience.id,
      generation: record.generation,
      iat: record.tokenIssuedAt,
      exp: Math.floor(Date.parse(record.expiresAt) / 1_000),
      ...(binding?.providerRevision ? { providerRevision: binding.providerRevision } : {}),
      ...(binding?.instanceId ? { instanceId: binding.instanceId } : {}),
      ...(binding?.instanceGeneration
        ? { instanceGeneration: binding.instanceGeneration }
        : {}),
      ...(this.personalStateAuthorized(record, provider) ? {
        subject: personalStateSubjectDigest(record.principal),
        scopes: [...PERSONAL_STATE_SCOPES],
      } : {}),
    });
  }

  private personalStateAuthorized(record: ConnectionRecord, providerName?: string): boolean {
    if (!this.options.personalStateAvailable || !record.personalStateAuthorized) return false;
    const providers = providerName === undefined
      ? record.profile.providers
      : record.profile.providers.filter((provider) => provider.name === providerName);
    return providers.some((provider) => provider.protocol === "openai.chat-completions.v1");
  }

  private owned(id: string, principal: string): ConnectionRecord | AgentConnectionApiResult {
    const record = this.records.get(id);
    if (!record) return this.lookupError(id);
    if (record.principal !== principal) {
      return error("connection_forbidden", "connection belongs to another principal", 403);
    }
    return record;
  }

  private lookupError(id: string): AgentConnectionApiResult {
    if (!/^aconn_[a-zA-Z0-9._-]{1,185}$/.test(id)) {
      return error("invalid_request", "connection id is invalid", 400);
    }
    if (id.startsWith("aconn_") && !id.startsWith(`aconn_${this.options.control.getBootEpoch()}_`)) {
      return error("connection_epoch_expired", `connection ${id} belongs to a previous daemon boot epoch`, 410);
    }
    return error("connection_not_found", `connection ${id} does not exist`, 404);
  }

  private async idempotent(
    scope: string,
    requestHash: string,
    operation: () => Promise<AgentConnectionApiResult>,
    entries = this.idempotency,
    timed = false,
  ): Promise<AgentConnectionApiResult> {
    this.pruneIdempotency(entries);
    const existing = entries.get(scope);
    if (existing) {
      if (existing.requestHash !== requestHash) {
        return error("idempotency_conflict", "Idempotency-Key was already used for a different request", 409);
      }
      return { ...(await existing.result), replay: true };
    }
    const limit = this.options.idempotencyLimit * (entries === this.audioIdempotency ? 8 : 1);
    const count = entries === this.renewalIdempotency
      ? [...entries.values()].filter(entry => Boolean(entry.timed) === timed).length : entries.size;
    if (count >= limit) {
      return error("idempotency_capacity", "idempotency result capacity is temporarily exhausted", 503);
    }
    const entry: IdempotencyEntry = { requestHash, result: Promise.resolve().then(operation), timed };
    entries.set(scope, entry);
    try {
      const result = await entry.result;
      if (typeof result.body === "object" && result.body !== null && "id" in result.body) {
        entry.connectionId = String(result.body.id);
        entry.expiresAt = Math.max(this.now() + this.options.idempotencyTtlMs, result.demandReplayUntil ?? 0);
        if (result.demandReplayUntil !== undefined) entry.timed = true;
      } else if (entries.get(scope) === entry) {
        entries.delete(scope);
      }
      return result;
    } catch (failure) {
      if (entries.get(scope) === entry) entries.delete(scope);
      throw failure;
    }
  }

  private pruneIdempotency(entries: Map<string, IdempotencyEntry>): void {
    const now = this.now();
    for (const [key, entry] of entries) {
      if (entry.expiresAt === undefined) continue;
      if (!entry.timed) {
        const record = entry.connectionId ? this.records.get(entry.connectionId) : undefined;
        if (record) {
          this.refreshLifecycle(record);
          if (!isTerminal(record.status)) continue;
          if ([...(record.audioConnections?.values() ?? [])].some(child => {
            const candidate = this.records.get(child.id);
            if (!candidate || candidate.parentConnectionId !== record.id) return false;
            this.refreshLifecycle(candidate);
            return !isTerminal(candidate.status);
          })) continue;
        }
        entry.terminalSince ??= record?.terminalAt ?? now;
        if (entry.terminalSince + this.options.idempotencyTtlMs > now) continue;
      }
      if (entry.expiresAt <= now) entries.delete(key);
    }
  }

  private createId(): string {
    this.sequence += 1;
    const source = (this.options.random ?? randomUUID)();
    const uuid = /^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/i.test(source)
      ? source.toLowerCase()
      : this.deterministicUuid(`${source}\0${this.sequence}`);
    return `aconn_${this.options.control.getBootEpoch()}_${uuid}`;
  }

  private deterministicUuid(source: string): string {
    const value = hash(source).slice(0, 32).split("");
    value[12] = "4";
    value[16] = ["8", "9", "a", "b"][Number.parseInt(value[16]!, 16) % 4]!;
    const compact = value.join("");
    return `${compact.slice(0, 8)}-${compact.slice(8, 12)}-${compact.slice(12, 16)}-${compact.slice(16, 20)}-${compact.slice(20)}`;
  }

  private pruneHistory(): void {
    for (const record of this.records.values()) {
      if (isTerminal(record.status)) {
        this.invalidateCache(record);
        record.readinessAbort.abort(new Error("connection is terminal"));
        if (record.readyTimer) clearTimeout(record.readyTimer);
        record.readyTimer = undefined;
      }
    }
    const limit = Math.max(1, this.options.historyLimit ?? 1_000);
    const terminal = [...this.records.values()]
      .filter((record) => isTerminal(record.status) && record.activeRequests.size === 0
        && ![...(record.audioConnections?.values() ?? [])].some(child => {
          const status = this.records.get(child.id)?.status;
          return status !== undefined && !isTerminal(status);
        }))
      .sort((left, right) => Date.parse(left.createdAt) - Date.parse(right.createdAt));
    for (const record of terminal.slice(0, Math.max(0, terminal.length - limit))) {
      this.clearIdleTimer(record);
      for (const entries of [this.idempotency, this.renewalIdempotency, this.audioIdempotency]) {
        for (const entry of entries.values()) {
          if (entry.connectionId === record.id) entry.terminalSince ??= record.terminalAt ?? this.now();
        }
      }
      this.records.delete(record.id);
    }
  }

  private markReady(record: ConnectionRecord): void {
    this.refreshLifecycle(record);
    if (record.status !== "probing") return;
    record.status = "ready";
    if (record.readyTimer) clearTimeout(record.readyTimer);
    record.readyTimer = undefined;
    this.recordReadiness(record);
    record.readyAt ??= new Date(this.now()).toISOString();
    if (record.usesUsageProtection && this.options.control.usage) this.options.control.retainUsageProfile(record.allocationId);
    this.options.control.completeUsageHandover(record.allocationId);
    record.preparationComplete?.(true);
    record.preparationComplete = undefined;
    this.scheduleIdleRelease(record);
    this.scheduleCacheExpiry(record);
  }

  private invalidateCache(record: ConnectionRecord): void {
    if (record.cacheExpiryTimer) clearTimeout(record.cacheExpiryTimer);
    record.cacheExpiryTimer = undefined;
    if (record.cacheInvalidated || !this.options.onCacheInvalidate) return;
    record.cacheInvalidated = true;
    Promise.resolve().then(() => this.options.onCacheInvalidate!(record)).catch(() => {
      this.options.onEvent?.({ name: "prompt_cache_invalidation_failed", labels: { reason: "backend_unavailable" } });
    });
  }

  private scheduleCacheExpiry(record: ConnectionRecord): void {
    if (!this.options.onCacheInvalidate || isTerminal(record.status)) return;
    if (record.cacheExpiryTimer) clearTimeout(record.cacheExpiryTimer);
    record.cacheExpiryTimer = setTimeout(() => {
      record.cacheExpiryTimer = undefined;
      this.refreshLifecycle(record);
      if (isTerminal(record.status)) this.invalidateCache(record);
      else this.scheduleCacheExpiry(record);
    }, Math.max(10, Date.parse(record.expiresAt) - this.now()));
    record.cacheExpiryTimer.unref?.();
  }

  private idleDeadline(record: ConnectionRecord): number {
    return agentConnectionIdleDeadline(record, record.profile.idleRelease?.idleSeconds ?? 0);
  }

  private scheduleIdleRelease(record: ConnectionRecord): void {
    this.clearIdleTimer(record);
    const policy = record.profile.idleRelease;
    if (record.usesUsageProtection) return;
    if (!policy?.enabled || record.status !== "ready" || record.activeRequests.size > 0) return;
    const deadline = this.idleDeadline(record);
    record.idleReleaseAt = new Date(deadline).toISOString();
    const timer = setTimeout(() => {
      if (record.idleTimer !== timer) return;
      record.idleTimer = undefined;
      void this.releaseIdleConnection(record.id, deadline);
    }, Math.max(0, deadline - this.now()));
    timer.unref?.();
    record.idleTimer = timer;
  }

  private clearIdleTimer(record: ConnectionRecord): void {
    if (record.idleTimer) clearTimeout(record.idleTimer);
    record.idleTimer = undefined;
    record.idleReleaseAt = undefined;
  }

  private async releaseIdleConnection(id: string, deadline: number): Promise<void> {
    const record = this.records.get(id);
    const policy = record?.profile.idleRelease;
    if (!record || !policy?.enabled || record.status !== "ready") return;
    const currentDeadline = this.idleDeadline(record);
    if (currentDeadline > deadline || record.activeRequests.size > 0 || this.now() < currentDeadline) {
      this.scheduleIdleRelease(record);
      return;
    }
    const reason = new AllocationLifecycleError(
      "foreground_idle_timeout",
      `connection released after ${policy.idleSeconds} seconds without a new Profile request or LLM, ASR, or TTS activity`,
    );
    record.status = "released";
    record.releasedAt = new Date(this.now()).toISOString();
    record.error = { code: reason.code, message: reason.message };
    record.generation += 1;
    record.idleReleaseAt = undefined;
    await this.options.control.releaseAllocation(record.allocationId, "released", reason);
    this.options.onEvent?.({
      name: "agent_connection_idle_released",
      labels: {
        connection: record.id,
        profile: record.selector.id,
        idleSeconds: String(policy.idleSeconds),
      },
    });
    this.pruneHistory();
  }

  private async withSessionLock<T>(scope: string, operation: () => Promise<T>): Promise<T> {
    const prior = this.sessionLocks.get(scope) ?? Promise.resolve();
    let unlock!: () => void;
    const current = new Promise<void>((resolve) => {
      unlock = resolve;
    });
    const tail = prior.then(() => current);
    this.sessionLocks.set(scope, tail);
    await prior;
    try {
      return await operation();
    } finally {
      unlock();
      if (this.sessionLocks.get(scope) === tail) this.sessionLocks.delete(scope);
    }
  }

  private sleep(ms: number): Promise<void> {
    return new Promise((resolve) => {
      const timer = setTimeout(resolve, ms);
      timer.unref?.();
    });
  }

  private now(): number {
    return this.options.now?.() ?? Date.now();
  }

  private legacyProfiles(catalog: AgentConnectionCatalog): AgentProfile[] {
    return catalog.profiles.filter((profile) =>
      profile.providers.every((provider) => provider.protocol !== "larm.embedding.v1")
    );
  }
}
