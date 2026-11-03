import { expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { parse } from "yaml";
import { parseRegistryDocuments, parseAgentConnectionCatalog } from "../../../packages/core/src/index";

test("Legacy Router candidate resolves independently and leaves other profiles and runtime policies intact", () => {
  const directory = resolve(import.meta.dir, "../../../config/local-node");
  const read = (file: string) => parse(readFileSync(resolve(directory, file), "utf8"));
  const documents = { nodesYaml: read("nodes.yaml"), profilesYaml: read("profiles.yaml"),
    runtimesYaml: read("runtimes.yaml"), routesYaml: read("routes.yaml") };
  const connections = read("agent-connections.yaml");
  const before = parseRegistryDocuments(documents);
  const previous = parseAgentConnectionCatalog(connections, before);
  const candidate = parse(readFileSync(resolve(import.meta.dir, "candidate.yaml"), "utf8"));
  documents.runtimesYaml.runtimes["router-system-one"] = candidate.runtime;
  documents.routesYaml.routes["system-one-router"] = candidate.route;
  connections.agentProfiles["eumenes-router"] = candidate.agentProfile;
  connections.profileSelectors["eumenes-router"] = { agentProfile: "eumenes-router" };
  const registry = parseRegistryDocuments(documents);
  const catalog = parseAgentConnectionCatalog(connections, registry);
  for (const profile of previous.profiles.filter(p => p.id !== "eumenes-router")) expect(catalog.profiles.find(p => p.id === profile.id)).toEqual(profile);
  for (const runtime of before.runtimes) expect(registry.runtimes.find(r => r.id === runtime.id)).toEqual(runtime);
  const router = catalog.profiles.find(p => p.id === "eumenes-router")!;
  expect(router.providers[0]).toMatchObject({ name: "system-one", capability: "decision.system-one",
    route: "system-one-router", publicModel: "eumenes-router-v1", protocol: "larm.system-one.v1" });
  expect(registry.routes.find(r => r.id === "system-one-router")).toMatchObject({ explicitOnly: true,
    candidates: [{ runtime: "router-system-one", purpose: "primary" }] });
  expect(candidate.runtime.policy.swapGroup).toBeUndefined();
});
