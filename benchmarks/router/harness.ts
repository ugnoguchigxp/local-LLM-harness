import { randomBytes, randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { parse } from "yaml";
import { parseRegistryDocuments, parseAgentConnectionCatalog } from "../../packages/core/src/index";
import type { RuntimeBackend, RuntimeHealth } from "../../packages/backends/src/index";
import { createApp } from "../../apps/daemon/src/app";
import { ControlPlane } from "../../apps/daemon/src/controller";
import { Observer } from "../../apps/daemon/src/observer";

/** In-memory catalog overlay. No production config files or systemd calls. */
export async function routerHarness(endpoint: string, variant: "legacy" | "ruri" = "legacy") {
  const directory = resolve(import.meta.dir, "../../config/local-node");
  const read = (file: string) => parse(readFileSync(resolve(directory, file), "utf8"));
  const runtimes = read("runtimes.yaml"), routes = read("routes.yaml"), connections = read("agent-connections.yaml");
  const candidate = parse(readFileSync(resolve(import.meta.dir, `../../deploy/local-node/router/${variant === "ruri" ? "ruri-context" : "candidate"}.yaml`), "utf8"));
  const runtimeId = variant === "ruri" ? "ruri-context" : "router-system-one";
  const routeId = variant === "ruri" ? "system-one-ruri-context" : "system-one-router";
  const profileId = variant === "ruri" ? "ruri-context" : "eumenes-router";
  const providerName = variant === "ruri" ? "context-judgment" : "system-one";
  runtimes.runtimes[runtimeId] = { ...candidate.runtime, deployment: { ...candidate.runtime.deployment, endpoint } };
  routes.routes[routeId] = candidate.route;
  if (variant === "legacy") connections.agentProfiles["eumenes-router"] = candidate.agentProfile;
  if (variant === "ruri") runtimes.runtimes["ruri-system-one"].deployment.endpoint = endpoint;
  const registry = parseRegistryDocuments({ nodesYaml: read("nodes.yaml"), profilesYaml: read("profiles.yaml"), runtimesYaml: runtimes, routesYaml: routes });
  const catalog = parseAgentConnectionCatalog(connections, registry);
  const runtime = registry.runtimes.find(r => r.id === runtimeId)!;
  const ids = variant === "ruri" ? [runtime.id, "ruri-system-one"] : [runtime.id];
  const health = (id = runtime.id): RuntimeHealth => ({ runtimeId: id, service: "Running", listening: true, healthOk: true, busy: false });
  const backend: RuntimeBackend = { list: async () => ids.map(id => health(id)), health: async id => health(id), ensure: async r => {
    if (!ids.includes(r.id)) throw new Error("Router evaluation cannot start other runtimes"); return health(r.id);
  }, stop: async () => {} };
  const observer = new Observer(registry, backend); await observer.tick();
  const control = new ControlPlane(registry, backend, observer, { pollIntervalMs: 1 });
  const apiToken = randomUUID();
  const app = createApp({ registry, getState: () => observer.getState(), control, apiToken,
    connectionSigningKey: randomBytes(32), promptRetentionKey: randomBytes(32).toString("hex"),
    agentConnectionCatalog: catalog, connectionPollIntervalMs: 1, gatewayFetch: fetch, providerProbeTimeoutMs: 30_000 });
  const server = Bun.serve({ hostname: "127.0.0.1", port: 0, fetch: app.fetch });
  const base = `http://127.0.0.1:${server.port}`;
  catalog.audiences.find(a => a.id === "same-host")!.baseUrl = `${base}/v1`;
  async function request(path: string, body?: unknown, token = apiToken, method = body === undefined ? "GET" : "POST") {
    return fetch(`${base}${path}`, { method, headers: { authorization: `Bearer ${token}`, "content-type": "application/json",
      ...(path.endsWith("/claim") ? {} : { "idempotency-key": randomUUID() }) },
      ...(body === undefined ? {} : { body: JSON.stringify(body) }) });
  }
  async function connect(providers = [providerName], profile = profileId) {
    const created = await request("/v1/agent-connections", { profile, audience: "same-host", providers, ttlSeconds: 3600 });
    if (!created.ok) throw new Error(`evaluation connection rejected ${created.status}`);
    let connection = await created.json() as any;
    const id = connection.id;
    for (let i = 0; connection.status !== "ready"; i++) {
      if (i > 600 || ["failed", "released", "expired"].includes(connection.status)) throw new Error("Router evaluation readiness failed");
      await Bun.sleep(50); connection = await (await request(`/v1/agent-connections/${id}`)).json();
    }
    const claimed = await request(`/v1/agent-connections/${id}/claim`, { format: "openai-provider-v1" });
    if (!claimed.ok) {
      const failure = await claimed.json() as any;
      throw new Error(`evaluation claim rejected ${claimed.status}: ${failure.error?.code}`);
    }
    const claim = await claimed.json() as any;
    return { provider: claim.providers.find((p: any) => p.name === providerName), providers: claim.providers, connection, close: () => request(`/v1/agent-connections/${id}`, undefined, apiToken, "DELETE") };
  }
  return { base, request, connect, close: () => server.stop(true) };
}
