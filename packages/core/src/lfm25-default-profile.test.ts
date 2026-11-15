import { expect, test } from "bun:test";
import { join } from "node:path";
import { loadRegistry, loadAgentConnectionCatalogForRegistry, createOpenAiModelCatalog } from "./index";

test("legacy default selector migrates to Ornith STRIX through compatible selectors while vision remains explicit", () => {
  const directory = join(import.meta.dir, "../../../config/local-node");
  const registry = loadRegistry(directory), catalog = loadAgentConnectionCatalogForRegistry(directory, registry);
  expect(catalog.defaultAgentProfile).toBe("lfm2.5");
  for (const id of ["lfm2.5", "ornith1.5Strix"]) expect(catalog.profileSelectors.find(s => s.id === id)?.agentProfile).toBe("lfm2.5");
  const llm = catalog.profiles.find(p => p.id === "lfm2.5")!.providers.find(p => p.name === "llm")!;
  expect(llm).toMatchObject({ publicModel: "ornith1.5-strix", contextWindow: { maxTokens:200000 } });
  expect(llm.description).toContain("200000");
  expect(llm.chatInput).toBeDefined();
  expect(catalog.profileSelectors.find(s => s.id === "ornith1.5Strix-vision")?.agentProfile).toBe("ornith1.5Strix-vision");
  expect(catalog.profiles.find(p => p.id === "ornith1.5Strix-vision")!.providers.find(p => p.name === "llm")!.supportedCapabilities).toContain("llm.vision");
  expect(createOpenAiModelCatalog(catalog).models.find(m => m.id === "ornith1.5-strix")?.route).toBe("llm-lfm25");
  // Opening an ordinary conversation must not retain the optional GPU reranker.
  expect(catalog.profiles.find(p => p.id === "lfm2.5")!.providers.some(p => p.capability === "decision.context")).toBe(false);
  expect(catalog.profileSelectors.find(s => s.id === "ruri-context")?.agentProfile).toBe("ruri-context");
  expect(catalog.profiles.find(p => p.id === "ruri-context")!.providers).toMatchObject([
    { name: "context-judgment", capability: "decision.context", route: "system-one-ruri-context" },
  ]);
  expect(registry.runtimes.find(r => r.id === "ruri-context")!.policy.warm).toEqual({ minInstances: 0, idleTtlSeconds: 60 });
});
