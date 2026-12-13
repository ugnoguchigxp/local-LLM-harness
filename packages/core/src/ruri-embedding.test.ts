import { expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { loadRegistry } from "./registry";
import { loadAgentConnectionCatalogForRegistry } from "./agent-connection";
import { computeSnapshotDigest, loadArtifactManifest } from "./artifacts";
import { embeddingSpaceSchema } from "./embedding";

const root = join(import.meta.dir, "../../..");

test("every production embedding profile resolves to the pinned Ruri export contract", () => {
  const registry = loadRegistry(join(root, "config/local-node"));
  const catalog = loadAgentConnectionCatalogForRegistry(join(root, "config/local-node"), registry);
  const assets = JSON.parse(readFileSync(join(root, "apps/embedding-provider/assets.json"), "utf8"));
  const space = embeddingSpaceSchema.parse(assets.embeddingSpace);
  expect(space).toMatchObject({
    model: { id: "cl-nagoya/ruri-v3-130m", revision: "e3114c6ee10dbab8b4b235fbc6dcf9dd4d5ac1a6" },
    dimension: 512, prefixes: { query: "検索クエリ: ", passage: "検索文書: " },
    normalization: "l2", tokenization: { maxTokens: 8192, pooling: "mean", truncation: "end" },
  });
  expect(space.model.artifactDigest).toBe(computeSnapshotDigest(assets.files));
  const profiles = catalog.profiles.filter(profile => profile.providers.some(provider => provider.name === "embedding"));
  expect(profiles.length).toBeGreaterThan(1);
  for (const profile of profiles) {
    const provider = profile.providers.find(provider => provider.name === "embedding")!;
    expect(provider.publicModel).toBe("ruri-v3-130m");
    expect(provider.embeddingSpace).toEqual(space);
    const route = registry.routes.find(route => route.id === provider.route)!;
    expect(route.candidates.map(candidate => candidate.runtime)).toEqual(["ruri-v3-130m"]);
  }
  expect(registry.runtimes.find(runtime => runtime.id === "ruri-v3-130m")).toMatchObject({
    embedding: space, deployment: { service: "larm-ruri-embedding.service", scope: "user", healthPort: 44513 },
    policy: { warm: { minInstances: 1 } },
  });
  expect(registry.runtimes.find(runtime => runtime.id === "multilingual-e5-small")?.policy.warm?.minInstances).toBe(0);
  const artifacts = loadArtifactManifest(join(root, "deploy/local-node/models.yaml"));
  expect(artifacts.find(artifact => artifact.id === "ruri-v3-130m")).toMatchObject({
    kind: "snapshot", revision: space.model.revision,
  });
});
