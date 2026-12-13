import { expect, test } from "bun:test";
import { join } from "node:path";
import {
  agentConnectionRequestSchema,
  agentConnectionClaimSchema,
  agentProviderEndpoint,
  loadAgentConnectionCatalogForRegistry,
  matchAgentProfileContextWindow,
  parseAgentConnectionCatalog,
  publicAgentProfileListSchema,
  publicAgentProfileListV3Schema,
  resolveAgentAudienceBaseUrl,
} from "./agent-connection";
import { createOpenAiModelCatalog, getOpenAiModel } from "./openai-model-catalog";
import { loadRegistry } from "./registry";
import { admitRuntimes } from "./admission";
import type { Allocation } from "./allocation";
import type { ClusterState } from "./schema";

const configDir = join(import.meta.dir, "../../../config/local-node");
const registry = loadRegistry(configDir);

test("agent provider protocols map to stable public endpoint paths", () => {
  expect(agentProviderEndpoint("openai.chat-completions.v1")).toBe("/v1/chat/completions");
  expect(agentProviderEndpoint("openai.audio-transcriptions.v1")).toBe("/v1/audio/transcriptions");
  expect(agentProviderEndpoint("openai.audio-speech.v1")).toBe("/v1/audio/speech");
  expect(agentProviderEndpoint("larm.embedding.v1")).toBe("/v1/embed");
  expect(agentProviderEndpoint("larm.image-vectorization.v1")).toBe("/v1/images/vectorize");
  expect(agentProviderEndpoint("larm.image-vectorization.v2")).toBe("/v2/images/vectorize");
});

test("production agent profiles compile to strict protocol-aware provider contracts", () => {
  const catalog = loadAgentConnectionCatalogForRegistry(configDir, registry);
  expect(catalog.defaultAgentProfile).toBe("lfm2.5");
  expect(catalog.profileSelectors).toEqual([
    { id: "backchannelQwen35", agentProfile: "contextstill-backchannel-qwen35-2b", services: [] },
    { id: "contextStill", agentProfile: "contextstill-background", services: [] },
    { id: "decisionGeneral", agentProfile: "decision-general-background", services: [] },
    { id: "decisionTraining", agentProfile: "decision-training-background", services: [] },
    { id: "embeddingCanary", agentProfile: "contextstill-embedding", services: [] },
    { id: "eumenes-router", agentProfile: "eumenes-router", services: [] },
    { id: "imageVectorization", agentProfile: "image-vectorization", services: [] },
    { id: "imageVectorizationPhoto", agentProfile: "image-vectorization-photo", services: [] },
    { id: "imageVectorizationTrace", agentProfile: "image-vectorization-trace", services: [] },
    { id: "lfm2.5", agentProfile: "lfm2.5", services: [] },
    { id: "lfm3-vl-2b", agentProfile: "lfm3-vl-2b", services: [] },
    { id: "lfm3.1.7b", agentProfile: "lfm3.1.7b", services: [] },
    { id: "ornith1.5Strix", agentProfile: "lfm2.5", services: [] },
    { id: "ornith1.5Strix-game", agentProfile: "ornith1.5Strix-game", services: [] },
    { id: "ornith1.5Strix-vision", agentProfile: "ornith1.5Strix-vision", services: [] },
    { id: "qwen3.8-fast", agentProfile: "qwen3.8-fast", services: [] },
    { id: "ruri-context", agentProfile: "ruri-context", services: [] },
    { id: "ruri-user-intent", agentProfile: "ruri-user-intent", services: [] },
    { id: "SAAA-gemma4-26b", agentProfile: "saaa-conversation-gemma4-26b-voice", services: [] },
    { id: "SAAA-gemma4-26b-64k", agentProfile: "saaa-conversation-gemma4-26b-64k", services: [] },
    {
      id: "SAAA-w-Image",
      agentProfile: "saaa-conversation-gemma4-26b-voice",
      services: [{
        name: "mesh", capability: "media.mesh.generate", protocol: "larm.mesh-generation.v1", endpoint: "/v1/3d/generations",
        model: "trellis2-4b", description: expect.stringContaining("TRELLIS"), startupPolicy: { minWarmInstances: 0, idleTtlSeconds: 0 },
      }, {
        name: "image",
        capability: "media.image.generate",
        protocol: "larm.image-generation.v1",
        endpoint: "/v1/images/generations",
        model: "minimax-h3-image",
        description: expect.stringContaining("MiniMax H3 Image Q8_0"),
        startupPolicy: { minWarmInstances: 0, idleTtlSeconds: 0 },
      }],
    },
    {
      id: "SAAA-w-music",
      agentProfile: "saaa-conversation-gemma4-26b-voice",
      services: [{
        name: "mesh", capability: "media.mesh.generate", protocol: "larm.mesh-generation.v1", endpoint: "/v1/3d/generations",
        model: "trellis2-4b", description: expect.stringContaining("TRELLIS"), startupPolicy: { minWarmInstances: 0, idleTtlSeconds: 0 },
      }, {
        name: "music",
        capability: "media.music.generate",
        protocol: "larm.music-generation.v1",
        endpoint: "/v1/music/generations",
        model: "auto",
        description: expect.stringContaining("ACE-Step 1.5 Turbo"),
        startupPolicy: { minWarmInstances: 0, idleTtlSeconds: 0 },
      }],
    },
    { id: "SAAA-w-video", agentProfile: "saaa-conversation-gemma4-26b-voice", services: [{
      name: "video", capability: "media.video.generate", protocol: "larm.video-generation.v1", endpoint: "/v1/videos/generations",
      model: "hyperflow-h3-flash", description: expect.stringContaining("Q4_K_M"), startupPolicy: { minWarmInstances: 0, idleTtlSeconds: 0 },
    }] },
    { id: "visualPerception", agentProfile: "visual-perception", services: [] },
  ]);
  expect(catalog.profiles.map((profile) => profile.id)).toEqual([
    "asr-granite",
    "asr-qwen",
    "contextstill-backchannel-qwen35-2b",
    "contextstill-background",
    "contextstill-background-128k",
    "contextstill-background-64k",
    "contextstill-embedding",
    "decision-general-background",
    "decision-training-background",
    "eumenes-router",
    "image-vectorization",
    "image-vectorization-photo",
    "image-vectorization-trace",
    "lfm2.5",
    "lfm3-vl-2b",
    "lfm3.1.7b",
    "nightworker-background",
    "ornith1.5Strix-game",
    "ornith1.5Strix-vision",
    "qwen3.8-fast",
    "ruri-context",
    "ruri-user-intent",
    "saaa-backchannel-default",
    "saaa-conversation-gemma4-26b-64k",
    "saaa-conversation-gemma4-26b-voice",
    "tts-audio8",
    "tts-default",
    "tts-english",
    "tts-expressive",
    "tts-miyabi",
    "tts-voicevox",
    "visual-perception",
  ]);
  expect(catalog.audiences.map((audience) => audience.id)).toEqual([
    "saaa-desktop",
    "same-host",
  ]);
  expect(catalog.audiences.find((audience) => audience.id === "saaa-desktop"))
    .toMatchObject({
      network: "host-private",
      baseUrl: "request-origin",
    });
  const primary = catalog.profiles.find(profile => profile.id === "ornith1.5Strix-vision")!;
  expect(primary).toMatchObject({
    selectionPolicy: "explicit-only", canonicalProfile: "ornith1.5Strix-vision", deprecated: false, schedulingPriority: 4000,
  });
  expect(primary.providers.find(provider => provider.name === "llm")).toMatchObject({
    capability: "llm.general", supportedCapabilities: ["llm.general", "llm.vision"],
    publicModel: "ornith-1.5-strix-lean", route: "llm-ornith15-strix",
    contextWindow: { maxTokens: 200_000, outputReserveTokens: 4_096, safetyMarginTokens: 1_976 },
  });
  for (const id of ["coding-default", "saaa-conversation-ornith15", "ornith1.5Strix-64k"]) {
    expect(catalog.profiles.some(profile => profile.id === id)).toBe(false);
  }
  for (const profile of ["SAAA", "vulnWorkbench", "ornith1.5Strix-64k"]) {
    expect(agentConnectionRequestSchema.safeParse({ profile, audience: "same-host" }).success).toBe(false);
  }
  const contextStill = catalog.profiles.find((profile) => profile.id === "contextstill-background");
  expect(contextStill?.requestScheduling).toBe("background-when-idle");
  expect(catalog.profiles.find(profile => profile.id === "ornith1.5Strix-vision")?.requestScheduling).toBe("foreground-exclusive");
  expect(contextStill)
    .toMatchObject({
      canonicalProfile: "contextstill-background",
      selectionPolicy: "explicit-only",
      deprecated: false,
      schedulingPriority: 1000,
      providers: [{
        name: "asr",
        route: "stt-granite",
        protocol: "openai.audio-transcriptions.v1",
        publicModel: "granite-speech-4.1-2b",
        readiness: "stt-transcription",
      }, {
        name: "embedding",
        route: "embedding-ruri-v3-130m",
        protocol: "larm.embedding.v1",
        readiness: "embedding",
      }, {
        capability: "llm.coding",
        supportedCapabilities: ["llm.coding", "llm.general", "llm.reasoning", "llm.vision"],
        route: "llm-contextstill-lfm25",
        protocol: "openai.chat-completions.v1",
        publicModel: "ornith1.5-strix-contextstill",
        readiness: "llm-inference",
        contextWindow: { maxTokens: 200000, outputReserveTokens: 4096, safetyMarginTokens: 0 },
      }, {
        name: "system-one",
        route: "system-one-laya",
        protocol: "larm.system-one.v1",
        readiness: "system-one",
      }, {
        name: "tts",
        route: "tts-miyabi",
        protocol: "openai.audio-speech.v1",
        readiness: "tts-speech",
      }, {
        name: "tts-english",
        route: "tts-kittentts-nano",
        protocol: "openai.audio-speech.v1",
        readiness: "tts-speech",
      }],
    });
  expect(catalog.profiles.find((profile) => profile.id === "contextstill-background-64k"))
    .toMatchObject({
      selectionPolicy: "explicit-only",
      providers: [{
        route: "llm-contextstill-64k",
        publicModel: "qwen-contextstill-64k",
        contextWindow: {
          maxTokens: 65_536,
          outputReserveTokens: 4_096,
          safetyMarginTokens: 1_976,
        },
      }],
    });
  expect(catalog.profiles.find((profile) => profile.id === "contextstill-background-128k"))
    .toMatchObject({
      selectionPolicy: "explicit-only",
      providers: [{
        route: "llm-contextstill-128k",
        publicModel: "qwen-contextstill-128k",
        contextWindow: {
          maxTokens: 131_072,
          outputReserveTokens: 4_096,
          safetyMarginTokens: 1_976,
        },
      }],
    });
  for (const [profileId, route, publicModel] of [
    ["contextstill-backchannel-qwen35-2b", "llm-backchannel-qwen35-2b", "backchannel-qwen35-2b"],
  ] as const) {
    expect(catalog.profiles.find((profile) => profile.id === profileId)).toMatchObject({
      selectionPolicy: "explicit-only",
      schedulingPriority: 1000,
      providers: [{
        name: "backchannel",
        capability: "llm.backchannel.classifier",
        supportedCapabilities: ["llm.backchannel.classifier"],
        route,
        protocol: "openai.chat-completions.v1",
        publicModel,
        readiness: "llm-inference",
      }],
    });
  }
  expect(catalog.profiles.find((profile) => profile.id === "saaa-backchannel-default"))
    .toMatchObject({
      canonicalProfile: "saaa-backchannel-default",
      selectionPolicy: "explicit-only",
      deprecated: false,
      schedulingPriority: 4000,
      providers: [{
        name: "backchannel",
        capability: "llm.backchannel.classifier",
        supportedCapabilities: ["llm.backchannel.classifier"],
        route: "llm-backchannel-default",
        protocol: "openai.chat-completions.v1",
        publicModel: "backchannel-default",
        readiness: "llm-inference",
      }],
    });
  expect(catalog.profiles.find((profile) => profile.id === "saaa-conversation-gemma4-26b-voice"))
    .toMatchObject({
      canonicalProfile: "saaa-conversation-gemma4-26b-voice",
      selectionPolicy: "explicit-only",
      schedulingPriority: 4000,
      providers: [
        {
          name: "asr",
          capability: "speech.stt",
          route: "stt-granite",
          publicModel: "granite-speech-4.1-2b",
        },
        {
          name: "embedding",
          capability: "embedding.ruri-v3-130m",
          route: "embedding-ruri-v3-130m",
          publicModel: "ruri-v3-130m",
        },
        {
          name: "llm",
          capability: "llm.general",
          route: "llm-saaa-gemma4-26b",
          publicModel: "gemma4-26b-a4b",
          contextWindow: {
            maxTokens: 262_144,
            outputReserveTokens: 4_096,
            safetyMarginTokens: 1_976,
          },
        },
        {
          name: "system-one",
          capability: "decision.system-one",
          route: "system-one-ruri",
          publicModel: "ruri-v3-30m-speaking-attitude",
          protocol: "larm.system-one.v1",
          readiness: "system-one",
        },
        {
          name: "tts",
          capability: "speech.tts",
          route: "tts-miyabi",
          publicModel: "miyabi-tts",
        },
        {
          name: "tts-english",
          capability: "speech.tts.english",
          route: "tts-kittentts-nano",
          publicModel: "kitten-tts-nano-0.8-fp32",
        },
      ],
    });
  expect(getOpenAiModel(createOpenAiModelCatalog(catalog), "ornith-1.5-35b")).toBeUndefined();
  expect(getOpenAiModel(createOpenAiModelCatalog(catalog), "coding-default")).toBeUndefined();
  expect(getOpenAiModel(createOpenAiModelCatalog(catalog), "backchannel-default"))
    .toMatchObject({
      capability: "llm.backchannel.classifier",
      route: "llm-backchannel-default",
      schedulingPriority: 4000,
      profileIds: ["saaa-backchannel-default"],
    });
  expect(getOpenAiModel(
    createOpenAiModelCatalog(catalog),
    "qwen3-asr-1.7b",
    "openai.audio-transcriptions.v1",
  )).toMatchObject({
    capability: "speech.stt",
    route: "stt-qwen",
    schedulingPriority: 0,
    profileIds: ["asr-qwen"],
  });
  expect(getOpenAiModel(
    createOpenAiModelCatalog(catalog),
    "voicevox-core",
    "openai.audio-speech.v1",
  )).toMatchObject({
    capability: "speech.tts",
    route: "tts-voicevox",
    schedulingPriority: 0,
    profileIds: ["tts-voicevox"],
  });
  expect(getOpenAiModel(createOpenAiModelCatalog(catalog), "miyabi-tts", "openai.audio-speech.v1")).toMatchObject({
    capability: "speech.tts",
    route: "tts-miyabi",
    profileIds: ["tts-default", "tts-miyabi"],
  });
  expect(catalog.profiles.find((profile) => profile.id === "contextstill-embedding"))
    .toMatchObject({
      selectionPolicy: "explicit-only",
      schedulingPriority: 1500,
      providers: [{
        capability: "embedding.ruri-v3-130m",
        protocol: "larm.embedding.v1",
        publicModel: "ruri-v3-130m",
        readiness: "embedding",
        embeddingSpace: {
          model: {
            id: "cl-nagoya/ruri-v3-130m",
            revision: "e3114c6ee10dbab8b4b235fbc6dcf9dd4d5ac1a6",
          },
          dimension: 512,
          prefixes: { query: "検索クエリ: ", passage: "検索文書: " },
          normalization: "l2",
          tokenization: { maxTokens: 8192, truncation: "end", pooling: "mean" },
        },
      }],
    });
  expect(catalog.profiles.find((profile) => profile.id === "nightworker-background"))
    .toMatchObject({
      schedulingPriority: 2000,
      providers: [{ publicModel: "qwen-nightworker", route: "llm-agent-worker" }],
    });
  expect(catalog.profiles.find((profile) => profile.id === "asr-qwen"))
    .toMatchObject({
      selectionPolicy: "explicit-only",
      providers: [{
        capability: "speech.stt",
        route: "stt-qwen",
        protocol: "openai.audio-transcriptions.v1",
        publicModel: "qwen3-asr-1.7b",
        readiness: "stt-transcription",
      }],
    });
  expect(catalog.profiles.find((profile) => profile.id === "tts-default"))
    .toMatchObject({
      selectionPolicy: "explicit-only",
      providers: [{
        capability: "speech.tts",
        route: "tts-miyabi",
        protocol: "openai.audio-speech.v1",
        publicModel: "miyabi-tts",
        readiness: "tts-speech",
      }],
    });
  expect(catalog.profiles.every((profile) => /^[a-f0-9]{64}$/.test(profile.revision))).toBeTrue();
});

test("ContextStill context tiers choose the smallest complete request budget", () => {
  const catalog = loadAgentConnectionCatalogForRegistry(configDir, registry);
  const profileIds = ["contextstill-background-64k", "contextstill-background-128k"];

  expect(matchAgentProfileContextWindow({
    catalog,
    profileIds,
    promptTokens: 1_661,
    requestedOutputTokens: 4_000,
  })?.profile.id).toBe("contextstill-background-64k");

  expect(matchAgentProfileContextWindow({
    catalog,
    profileIds,
    promptTokens: 59_464,
    requestedOutputTokens: 4_096,
  })?.profile.id).toBe("contextstill-background-64k");

  expect(matchAgentProfileContextWindow({
    catalog,
    profileIds,
    promptTokens: 59_465,
    requestedOutputTokens: 4_096,
  })?.profile.id).toBe("contextstill-background-128k");

  expect(matchAgentProfileContextWindow({
    catalog,
    profileIds,
    promptTokens: 125_001,
    requestedOutputTokens: 4_096,
  })).toBeUndefined();

  expect(matchAgentProfileContextWindow({
    catalog,
    profileIds,
    promptTokens: 1,
    requestedOutputTokens: 4_097,
  })).toBeUndefined();
});

test("Gemma main and auxiliary context tiers share four allocations within one KV pool", () => {
  const catalog = loadAgentConnectionCatalogForRegistry(configDir, registry);
  const main = catalog.profiles.find((profile) => profile.id === "saaa-conversation-gemma4-26b-voice")!;
  const auxiliary = catalog.profiles.find((profile) => profile.id === "saaa-conversation-gemma4-26b-64k")!;
  const mainLlm = main.providers.find((provider) => provider.name === "llm")!;
  const auxiliaryLlm = auxiliary.providers[0]!;
  const route = registry.routes.find((route) => route.id === mainLlm.route)!;
  const runtimeId = route.candidates[0]!.runtime;
  expect(auxiliaryLlm.route).toBe(mainLlm.route);
  expect(auxiliary.providers).toHaveLength(1);
  expect(mainLlm.contextWindow!.maxTokens + 3 * auxiliaryLlm.contextWindow!.maxTokens).toBe(458_752);
  const auxiliaryRequest = {
    catalog, profileIds: [auxiliary.id], promptTokens: 59_464, requestedOutputTokens: 4_096,
  };
  expect(matchAgentProfileContextWindow(auxiliaryRequest)?.inputBudgetTokens).toBe(59_464);
  expect(matchAgentProfileContextWindow({ ...auxiliaryRequest, promptTokens: 59_465 })).toBeUndefined();
  expect(matchAgentProfileContextWindow({
    catalog, profileIds: [main.id], promptTokens: 193_928, requestedOutputTokens: 4_096,
  })?.profile.id).toBe(main.id);

  const observedAt = "2026-10-07T00:00:00.000Z";
  const state: ClusterState = {
    generatedAt: observedAt,
    node: { ...registry.nodes[0]!, online: true },
    runtimes: registry.runtimes.map((runtime) => ({
      id: runtime.id,
      status: runtime.id === runtimeId || runtime.policy.class === "resident" ? "HOT" : "COLD",
      class: runtime.policy.class, capability: runtime.capability,
      node: runtime.node, backend: runtime.backend, endpoint: runtime.deployment.endpoint, observedAt,
    })),
  };
  const allocations: Allocation[] = [mainLlm, mainLlm, mainLlm, mainLlm].map((provider, index) => ({
    id: `gemma-session-${index}`, bootEpoch: "test", status: "ready",
    requirements: [{ capability: provider.capability, route: provider.route }],
    bindings: [{
      capability: provider.capability, route: provider.route, runtime: runtimeId,
      node: "local-node", endpoint: "http://127.0.0.1:8083", status: "HOT",
      candidateRank: 1, fallback: false, selectionReason: "primary-live",
    }],
    allowFallback: false, deploymentPolicy: "existing-only",
    createdAt: observedAt, expiresAt: "2026-10-07T00:05:00.000Z",
  }));
  expect(admitRuntimes({ registry, state, allocations: allocations.slice(0, 3), candidateRuntimeIds: [runtimeId] }).ok)
    .toBe(true);
  expect(admitRuntimes({ registry, state, allocations, candidateRuntimeIds: [runtimeId] }))
    .toMatchObject({ ok: false, reason: "runtime_capacity", runtime: runtimeId });
});

test("four retained Ornith profile sessions share one KV pool without the retired auxiliary profile", () => {
  const catalog = loadAgentConnectionCatalogForRegistry(configDir, registry);
  const main = catalog.profiles.find((profile) => profile.id === "ornith1.5Strix-vision")!;
  const mainLlm = main.providers.find((provider) => provider.name === "llm")!;
  const route = registry.routes.find((route) => route.id === mainLlm.route)!;
  const runtimeId = route.candidates[0]!.runtime;
  expect(mainLlm.contextWindow!.maxTokens * 4).toBe(800_000);
  expect(matchAgentProfileContextWindow({
    catalog, profileIds: [main.id], promptTokens: 193_928, requestedOutputTokens: 4_096,
  })?.profile.id).toBe(main.id);

  const observedAt = "2026-10-07T00:00:00.000Z";
  const state: ClusterState = {
    generatedAt: observedAt,
    node: { ...registry.nodes[0]!, online: true },
    runtimes: registry.runtimes.map((runtime) => ({
      id: runtime.id,
      status: runtime.id === runtimeId || runtime.policy.class === "resident" ? "HOT" : "COLD",
      class: runtime.policy.class, capability: runtime.capability,
      node: runtime.node, backend: runtime.backend, endpoint: runtime.deployment.endpoint, observedAt,
    })),
  };
  const allocations: Allocation[] = [mainLlm, mainLlm, mainLlm, mainLlm].map((provider, index) => ({
    id: `strix-session-${index}`, bootEpoch: "test", status: "ready",
    requirements: [{ capability: provider.capability, route: provider.route }],
    bindings: [{
      capability: provider.capability, route: provider.route, runtime: runtimeId,
      node: "local-node", endpoint: "http://127.0.0.1:8083", status: "HOT",
      candidateRank: 1, fallback: false, selectionReason: "primary-live",
    }],
    allowFallback: false, deploymentPolicy: "existing-only",
    createdAt: observedAt, expiresAt: "2026-10-07T00:05:00.000Z",
  }));
  expect(admitRuntimes({ registry, state, allocations: allocations.slice(0, 3), candidateRuntimeIds: [runtimeId] }).ok)
    .toBe(true);
  expect(admitRuntimes({ registry, state, allocations, candidateRuntimeIds: [runtimeId] }))
    .toMatchObject({ ok: false, reason: "runtime_capacity", runtime: runtimeId });
});

test("agent profile compilation rejects unknown fields and semantic protocol drift", () => {
  const base = {
    version: 1 as const,
    defaultAgentProfile: "coding",
    audiences: {
      local: { network: "loopback" as const, baseUrl: "http://127.0.0.1:9810/v1" },
    },
    agentProfiles: {
      coding: {
        description: "coding",
        providers: [{
          name: "llm",
          capability: "llm.coding",
          route: "llm-default",
          publicModel: "coding",
          readiness: "llm-inference" as const,
        }],
      },
    },
  };
  expect(parseAgentConnectionCatalog(base, registry).profiles[0]?.providers[0]?.protocol)
    .toBe("openai.chat-completions.v1");
  expect(() => parseAgentConnectionCatalog({ ...base, unexpected: true }, registry)).toThrow(
    /Unrecognized key/,
  );
  expect(() => parseAgentConnectionCatalog({
    ...base,
    profileSelectors: { unknownConsumer: { agentProfile: "coding" } },
  }, registry)).toThrow(/profileSelectors:.*unknownConsumer/);
  expect(() => parseAgentConnectionCatalog({
    ...base,
    profileSelectors: { "ornith1.5Strix-vision": { agentProfile: "missing" } },
  }, registry)).toThrow(/profile selector ornith1\.5Strix-vision references unknown agent profile missing/);
  expect(() => parseAgentConnectionCatalog({
    ...base,
    profileSelectors: {
      "SAAA-w-Image": {
        agentProfile: "coding",
        services: [{
          name: "image",
          capability: "media.image.generate",
          protocol: "larm.image-generation.v1",
          endpoint: "/v1/music/generations",
          model: "qwen-image-2.1",
        }],
      },
    },
  }, registry)).toThrow(/endpoint must match protocol/);
  expect(() => parseAgentConnectionCatalog({
    ...base,
    defaultAgentProfile: "missing",
  }, registry)).toThrow(/default profile missing does not exist/);
  expect(parseAgentConnectionCatalog({
    ...base,
    defaultAgentProfile: "speed",
    agentProfiles: {
      speed: {
        ...base.agentProfiles.coding,
        providers: [{ ...base.agentProfiles.coding.providers[0]!, route: "llm-speed" }],
      },
    },
  }, registry).profiles[0]?.providers[0]?.route).toBe("llm-speed");
  expect(() => parseAgentConnectionCatalog({
    ...base,
    agentProfiles: {
      coding: {
        ...base.agentProfiles.coding,
        providers: [{ ...base.agentProfiles.coding.providers[0]!, readiness: "stt-transcription" }],
      },
    },
  }, registry)).toThrow(/readiness does not match/);
  expect(() => parseAgentConnectionCatalog({
    ...base,
    audiences: { local: { network: "loopback", baseUrl: "http://example.com:9810/v1" } },
  }, registry)).toThrow(/baseUrl is not canonical/);
  expect(() => parseAgentConnectionCatalog({
    ...base,
    audiences: { local: { network: "host-private", baseUrl: "http://127.0.0.1:9810/v1" } },
  }, registry)).toThrow(/baseUrl is not canonical/);
  expect(() => parseAgentConnectionCatalog({
    ...base,
    audiences: { local: { network: "loopback", baseUrl: "request-origin" } },
  }, registry)).toThrow(/request-origin is only valid for host-private/);
  expect(() => parseAgentConnectionCatalog({
    ...base,
    compatibilityAliases: {
      legacy: {
        canonicalProfile: "missing",
        description: "invalid target",
      },
    },
  }, registry)).toThrow(/unknown canonical profile missing/);
  expect(() => parseAgentConnectionCatalog({
    ...base,
    compatibilityAliases: {
      legacy: {
        canonicalProfile: "coding",
        description: "invalid provider override",
        providerCapabilities: { missing: "llm.general" },
      },
    },
  }, registry)).toThrow(/overrides unknown provider missing/);
});

test("ContextStill exploration compiles as one explicit three-tier Agent Profile", () => {
  const decisionRegistry = structuredClone(registry);
  const general = decisionRegistry.runtimes.find((runtime) => runtime.id === "ornith-general")!;
  decisionRegistry.runtimes.push(
    {
      ...structuredClone(general),
      id: "functiongemma-decision",
      capability: ["llm.decision.fast"],
      artifacts: ["functiongemma-270m-q8"],
      policy: { class: "resident" },
      resources: {
        estimatedMemoryGB: 1,
        maxConcurrentRequests: 1,
        maxQueuedRequests: 16,
        queueTimeoutMs: 120_000,
      },
    },
    {
      ...structuredClone(general),
      id: "qwen35-decision",
      capability: ["llm.decision.default"],
      artifacts: ["qwen35-2b-q4-k-m"],
      policy: { class: "preferred" },
      resources: {
        estimatedMemoryGB: 4,
        maxConcurrentAllocations: 1,
        maxConcurrentRequests: 1,
        maxQueuedRequests: 16,
        queueTimeoutMs: 120_000,
      },
    },
  );
  decisionRegistry.routes.push(
    {
      id: "llm-decision-fast",
      capabilities: ["llm.decision.fast"],
      explicitOnly: true,
      candidates: [{ runtime: "functiongemma-decision", purpose: "primary" }],
    },
    {
      id: "llm-decision-default",
      capabilities: ["llm.decision.default"],
      explicitOnly: true,
      candidates: [{ runtime: "qwen35-decision", purpose: "primary" }],
    },
    {
      id: "llm-contextstill-general",
      capabilities: ["llm.general"],
      explicitOnly: true,
      candidates: [{ runtime: "ornith-general", purpose: "primary" }],
    },
  );

  const catalog = parseAgentConnectionCatalog({
    version: 1,
    defaultAgentProfile: "coding-default",
    audiences: {
      "same-host": { network: "loopback", baseUrl: "http://127.0.0.1:9810/v1" },
    },
    agentProfiles: {
      "coding-default": {
        description: "default",
        providers: [{
          name: "llm",
          capability: "llm.coding",
          route: "llm-default",
          publicModel: "coding-default",
          readiness: "llm-inference",
        }],
      },
      "contextstill-explore": {
        description: "request-scoped ContextStill exploration decision cascade",
        schedulingPriority: 1000,
        providers: [
          {
            name: "decision-fast",
            capability: "llm.decision.fast",
            route: "llm-decision-fast",
            publicModel: "decision-fast",
            readiness: "llm-inference",
          },
          {
            name: "decision-default",
            capability: "llm.decision.default",
            route: "llm-decision-default",
            publicModel: "decision-default",
            readiness: "llm-inference",
          },
          {
            name: "llm-general",
            capability: "llm.general",
            route: "llm-contextstill-general",
            publicModel: "qwen-contextstill-general",
            readiness: "llm-inference",
          },
        ],
      },
    },
  }, decisionRegistry);

  expect(catalog.profiles.find((profile) => profile.id === "contextstill-explore"))
    .toMatchObject({
      selectionPolicy: "explicit-only",
      schedulingPriority: 1000,
      providers: [
        {
          name: "decision-default",
          capability: "llm.decision.default",
          route: "llm-decision-default",
          publicModel: "decision-default",
        },
        {
          name: "decision-fast",
          capability: "llm.decision.fast",
          route: "llm-decision-fast",
          publicModel: "decision-fast",
        },
        {
          name: "llm-general",
          capability: "llm.general",
          route: "llm-contextstill-general",
          publicModel: "qwen-contextstill-general",
        },
      ],
    });
});

test("request-origin audiences derive a canonical Gateway URL from the authenticated ingress", () => {
  const catalog = loadAgentConnectionCatalogForRegistry(configDir, registry);
  const audience = catalog.audiences.find((item) => item.id === "saaa-desktop")!;

  expect(resolveAgentAudienceBaseUrl(
    audience,
    "http://gnosis.local:9810/v1/agent-connections?ignored=true",
  )).toBe("http://gnosis.local:9810/v1");
  expect(resolveAgentAudienceBaseUrl(
    audience,
    "http://192.168.50.23:9810/v1/agent-connections",
  )).toBe("http://192.168.50.23:9810/v1");
  expect(resolveAgentAudienceBaseUrl(
    audience,
    "http://127.0.0.1:9810/v1/agent-connections",
  )).toBeUndefined();
  expect(resolveAgentAudienceBaseUrl(
    audience,
    "http://0.0.0.0:9810/v1/agent-connections",
  )).toBeUndefined();
});

test("public Agent Profile metadata identifies one capable HTTP default", () => {
  const response = {
    contractVersion: "agent-connection.v2" as const,
    catalogRevision: "catalog-test",
    defaultAgentProfile: "coding-default",
    profiles: [{
      id: "coding-default",
      canonicalProfile: "coding-default",
      description: "Resident Qwen",
      selectionPolicy: "default" as const,
      deprecated: false,
      providers: [{
        name: "llm",
        capability: "llm.coding",
        supportedCapabilities: ["llm.coding", "llm.general", "llm.reasoning"],
        protocol: "openai.chat-completions.v1" as const,
        model: "coding-default",
      }],
    }],
    audiences: ["saaa-desktop"],
  };
  expect(publicAgentProfileListSchema.parse(response).defaultAgentProfile).toBe("coding-default");
  expect(publicAgentProfileListSchema.safeParse({
    ...response,
    defaultAgentProfile: "missing",
  }).success).toBeFalse();
  expect(publicAgentProfileListSchema.safeParse({
    ...response,
    profiles: [{
      ...response.profiles[0]!,
      providers: [{
        ...response.profiles[0]!.providers[0]!,
        supportedCapabilities: ["llm.reasoning"],
      }],
    }],
  }).success).toBeFalse();
});

test("v3 discovery carries embedding space and context budgets without changing v2", () => {
  const catalog = loadAgentConnectionCatalogForRegistry(configDir, registry);
  const embedding = catalog.profiles.find((profile) => profile.id === "contextstill-embedding")!;
  const response = {
    contractVersion: "agent-connection.v3" as const,
    catalogRevision: "catalog-test",
    defaultAgentProfile: catalog.defaultAgentProfile,
    profiles: catalog.profiles.map((profile) => ({
      id: profile.id,
      canonicalProfile: profile.canonicalProfile,
      description: profile.description,
      selectionPolicy: profile.selectionPolicy,
      deprecated: profile.deprecated,
      schedulingPriority: profile.schedulingPriority,
      providers: profile.providers.map((provider) => ({
        name: provider.name,
        capability: provider.capability,
        supportedCapabilities: provider.supportedCapabilities,
        protocol: provider.protocol,
        endpoint: agentProviderEndpoint(provider.protocol),
        model: provider.publicModel,
        ...(provider.embeddingSpace ? { embeddingSpace: provider.embeddingSpace } : {}),
        ...(provider.contextWindow ? { contextWindow: provider.contextWindow } : {}),
      })),
      services: [],
    })),
    audiences: catalog.audiences.map((audience) => audience.id),
  };
  expect(publicAgentProfileListV3Schema.parse(response).profiles)
    .toContainEqual(expect.objectContaining({ id: embedding.id }));
  expect(publicAgentProfileListV3Schema.parse(response).profiles)
    .toContainEqual(expect.objectContaining({
      id: "contextstill-background-64k",
      providers: [expect.objectContaining({
        contextWindow: {
          maxTokens: 65_536,
          outputReserveTokens: 4_096,
          safetyMarginTokens: 1_976,
        },
      })],
    }));
  expect(publicAgentProfileListSchema.safeParse({
    ...response,
    contractVersion: "agent-connection.v2",
  }).success).toBeFalse();
});

test("embedding failover candidates must preserve the exact semantic space", () => {
  const primary = registry.runtimes.find((runtime) => runtime.id === "ruri-v3-130m")!;
  const fake = structuredClone(primary);
  fake.id = "mismatched-embedding";
  fake.embedding = { ...fake.embedding!, dimension: 768 };
  const mismatchedRegistry = structuredClone(registry);
  mismatchedRegistry.runtimes.push(fake);
  const route = mismatchedRegistry.routes.find((candidate) =>
    candidate.id === "embedding-ruri-v3-130m"
  )!;
  route.explicitOnly = false;
  route.candidates.push({ runtime: fake.id, purpose: "primary" });
  expect(() => parseAgentConnectionCatalog({
    version: 1,
    defaultAgentProfile: "embedding",
    audiences: { local: { network: "loopback", baseUrl: "http://127.0.0.1:9810/v1" } },
    agentProfiles: {
      embedding: {
        description: "embedding",
        providers: [{
          name: "embedding",
          capability: "embedding.ruri-v3-130m",
          route: "embedding-ruri-v3-130m",
          publicModel: "ruri-v3-130m",
          readiness: "embedding",
        }],
      },
    },
  }, mismatchedRegistry)).toThrow(/do not share one embedding space/);
});

test("Agent Connection creation requires a public selector and a strict new request shape", () => {
  expect(agentConnectionRequestSchema.safeParse({
    profile: "ornith1.5Strix-vision",
    audience: "same-host",
    providers: ["llm"],
  }).success).toBeTrue();
  expect(agentConnectionRequestSchema.safeParse({
    audience: "same-host",
  }).success).toBeFalse();
  expect(agentConnectionRequestSchema.safeParse({
    profile: "contextStill",
    audience: "same-host",
    providers: ["llm"],
  }).success).toBeTrue();
  expect(agentConnectionRequestSchema.safeParse({
    profile: "contextStill",
    audience: "same-host",
    providers: [],
  }).success).toBeFalse();
  expect(agentConnectionRequestSchema.safeParse({
    profile: "contextStill",
    audience: "same-host",
    providers: ["llm", "llm"],
  }).success).toBeFalse();
  expect(agentConnectionRequestSchema.safeParse({
    profile: "contextStill",
    audience: "same-host",
    unexpected: true,
  }).success).toBeFalse();
});

test("agent claim validation rejects inconsistent HTTP descriptors", () => {
  const expiresAt = "2026-08-29T12:10:00.000Z";
  const claim = {
    id: "aconn_epoch-test_1",
    allocationId: "alloc_epoch-test_1",
    status: "ready" as const,
    audience: "saaa-desktop",
    providers: [{
      name: "llm",
      capability: "llm.reasoning",
      apiStyle: "openai" as const,
      protocol: "openai.chat-completions.v1" as const,
      scheme: "http" as const,
      host: "192.0.2.42",
      port: 9810,
      baseUrl: "http://192.0.2.42:9810/v1",
      model: "deep-reasoning-35b",
      contextWindow: {
        maxTokens: 230_400,
        outputReserveTokens: 4_096,
        safetyMarginTokens: 1_976,
      },
      health: {
        url: "http://192.0.2.42:9810/v1/agent-connections/aconn_epoch-test_1/providers/llm/health",
        kind: "semantic-inference" as const,
        maxAgeMs: 10_000 as const,
      },
      credential: { type: "bearer" as const, token: "short-lived", expiresAt },
      configuration: {
        kind: "openai-provider-v1" as const,
        fields: { baseURL: "http://192.0.2.42:9810/v1", model: "deep-reasoning-35b" },
        secretFields: { apiKey: "credential.token" as const },
      },
    }],
    expiresAt,
  };

  expect(agentConnectionClaimSchema.parse(claim).providers[0]).toMatchObject({
    port: 9810,
    contextWindow: {
      maxTokens: 230_400,
      outputReserveTokens: 4_096,
      safetyMarginTokens: 1_976,
    },
  });
  expect(agentConnectionClaimSchema.safeParse({
    ...claim,
    providers: [{ ...claim.providers[0]!, baseUrl: "not-a-url" }],
  }).success).toBeFalse();
  expect(() => agentConnectionClaimSchema.parse({
    ...claim,
    providers: [{ ...claim.providers[0]!, port: 8080 }],
  })).toThrow(/port must match baseUrl/);
  expect(() => agentConnectionClaimSchema.parse({
    ...claim,
    providers: [{
      ...claim.providers[0]!,
      configuration: {
        ...claim.providers[0]!.configuration,
        fields: { ...claim.providers[0]!.configuration.fields, model: "wrong-model" },
      },
    }],
  })).toThrow(/configuration model must match model/);
  expect(() => agentConnectionClaimSchema.parse({
    ...claim,
    providers: [{
      ...claim.providers[0]!,
      health: { ...claim.providers[0]!.health, url: "http://127.0.0.1:9810/health" },
    }],
  })).toThrow(/health URL must match/);
  expect(agentConnectionClaimSchema.parse({
    ...claim,
    providers: [{
      ...claim.providers[0]!,
      host: "127.example",
      baseUrl: "http://127.example:9810/v1",
      health: {
        ...claim.providers[0]!.health,
        url: "http://127.example:9810/v1/agent-connections/aconn_epoch-test_1/providers/llm/health",
      },
      configuration: {
        ...claim.providers[0]!.configuration,
        fields: {
          ...claim.providers[0]!.configuration.fields,
          baseURL: "http://127.example:9810/v1",
        },
      },
    }],
  }).providers[0]?.baseUrl).toBe("http://127.example:9810/v1");
});

test("Ornith profiles advertise context-limited output and select budgets above the reserve", () => {
  const registry = loadRegistry(import.meta.dir + "/../../../config/local-node");
  const catalog = loadAgentConnectionCatalogForRegistry(configDir, registry);
  const profile = catalog.profiles.find(p => p.id === "ornith1.5Strix-vision")!;
  expect(profile.providers.find(p => p.name === "llm")!.contextWindow?.outputLimit).toBe("remaining-context");
  const match = matchAgentProfileContextWindow({ catalog, profileIds: [profile.id], promptTokens: 10000, requestedOutputTokens: 8192 });
  expect(match?.inputBudgetTokens).toBe(189832);
  expect(matchAgentProfileContextWindow({ catalog, profileIds: [profile.id], promptTokens: 190000, requestedOutputTokens: 8192 })).toBeUndefined();
});
