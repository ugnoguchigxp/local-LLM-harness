import { resolve } from "node:path";
import { parseArgs } from "node:util";
import { randomBytes } from "node:crypto";
import { loadRegistry, loadAgentConnectionCatalogForRegistry, isStaticSvg } from "../../../packages/core/src/index";
import { SystemdBackend } from "../../../packages/backends/src/index";
import { LarmClient, type ImageVectorizationAgentProvider } from "../../../packages/client/src/index";
import { createApp } from "../../../apps/daemon/src/app";
import { ControlPlane } from "../../../apps/daemon/src/controller";
import { Observer } from "../../../apps/daemon/src/observer";

const { values } = parseArgs({ options: { isolated: { type: "boolean" }, evidence: { type: "string" },
  image: { type: "string", multiple: true }, "idle-only": { type: "boolean" } } });
const repository = resolve(import.meta.dir, "../../..");
if (!values.evidence || !values.image?.length) throw new Error("--evidence and --image are required");
const evidence = resolve(values.evidence);
if (evidence === repository || evidence.startsWith(`${repository}/`)) throw new Error("evidence must be outside the repository");
const command = async (...args: string[]) => {
  const process = Bun.spawn(["systemctl", "--user", ...args], { stdout: "pipe", stderr: "pipe" });
  const stdout = await new Response(process.stdout).text(); await process.exited; return stdout.trim();
};
if (await command("show", "larm-unlimited-svg.service", "-p", "MainPID", "--value") !== "0") throw new Error("worker must start COLD");
let baseUrl = process.env.LARM_BASE_URL ?? "http://127.0.0.1:9810", apiToken = process.env.LARM_API_TOKEN;
let shadow: ReturnType<typeof Bun.serve> | undefined, ticker: ReturnType<typeof setInterval> | undefined, control: ControlPlane | undefined;
if (values.isolated) {
  const registry = loadRegistry(`${repository}/config/local-node`);
  const catalog = loadAgentConnectionCatalogForRegistry(`${repository}/config/local-node`, registry);
  registry.runtimes = registry.runtimes.filter(r => r.id === "unlimited-svg");
  registry.routes = registry.routes.filter(r => r.id === "image-vectorization-unlimited-svg");
  registry.profiles = [];
  catalog.profiles = catalog.profiles.filter(p => p.id === "image-vectorization");
  catalog.profileSelectors = catalog.profileSelectors.filter(p => p.id === "imageVectorization");
  catalog.defaultAgentProfile = "image-vectorization";
  const backend = new SystemdBackend(registry.runtimes), observer = new Observer(registry, backend);
  await observer.tick();
  control = new ControlPlane(registry, backend, observer, { idleTtlMs: 60_000, pollIntervalMs: 100 });
  ticker = setInterval(() => { void observer.tick(); }, 250);
  apiToken = randomBytes(32).toString("hex");
  const app = createApp({ registry, getState: () => observer.getState(), control, apiToken,
    connectionSigningKey: randomBytes(32), promptRetentionKey: randomBytes(32).toString("hex"),
    agentConnectionCatalog: catalog, connectionPollIntervalMs: 100, providerProbeTimeoutMs: 30_000 });
  shadow = Bun.serve({ hostname: "127.0.0.1", port: 0, fetch: app.fetch });
  baseUrl = `http://127.0.0.1:${shadow.port}`;
  catalog.audiences.find(a => a.id === "same-host")!.baseUrl = `${baseUrl}/v1`;
}
if (!apiToken) throw new Error("LARM_API_TOKEN required for production verification");
const client = new LarmClient({ baseUrl, apiToken, timeoutMs: 300_000 });
let connectionId: string | undefined;
const records: unknown[] = [];
try {
  const discovery = await client.listAgentProfilesV3("imageVectorization");
  if (discovery.profiles[0]?.providers[0]?.capability !== "image.vectorize") throw new Error("discovery mismatch");
  for (let cycle = 0; cycle < (values["idle-only"] ? 1 : 2); cycle++) {
    const start = performance.now();
    const created = await client.createAgentConnection({ profile: "imageVectorization", audience: "same-host", providers: ["vectorization"],
      ttlSeconds: 600, allowFallback: false, deploymentPolicy: "existing-only", client: "unlimited-svg-smoke" });
    connectionId = created.id;
    const ready = await client.waitForAgentConnection(created, { timeoutMs: 120_000, pollIntervalMs: 250 });
    const claim = await client.claimAgentConnection(ready.id);
    const provider = claim.providers.find((p): p is ImageVectorizationAgentProvider => p.apiStyle === "larm-image-vectorization");
    if (!provider || claim.providers.length !== 1) throw new Error("unexpected claimed providers");
    const readyMs = performance.now() - start;
    const pid = await command("show", "larm-unlimited-svg.service", "-p", "MainPID", "--value");
    if (values["idle-only"]) {
      const deadline = Date.now() + 90_000;
      while ((await client.getAgentConnection(ready.id)).status === "ready" && Date.now() < deadline) await Bun.sleep(500);
      if ((await client.getAgentConnection(ready.id)).status !== "released") throw new Error("idle connection did not expire");
      connectionId = undefined;
    } else {
      for (const path of cycle === 0 ? values.image : values.image.slice(0, 1)) {
        const image = `data:image/png;base64,${Buffer.from(await Bun.file(path).arrayBuffer()).toString("base64")}`;
        const started = performance.now();
        const result = await client.vectorize(provider, { model: provider.model, image, maxNewTokens: 8192, temperature: 0 });
        if (!isStaticSvg(result.svg)) throw new Error("invalid SVG");
        const name = `${cycle}-${path.split("/").at(-1)}`;
        await Bun.write(`${evidence}/${name}.json`, JSON.stringify(result, null, 2));
        await Bun.write(`${evidence}/${name}.svg`, result.svg);
        records.push({ cycle, image: path, readyMs, pid, requestMs: performance.now() - started, timings: result.timings, usage: result.usage });
      }
      await client.releaseAgentConnection(ready.id); connectionId = undefined;
    }
    const invalid = await fetch(provider.endpoint, { method: "POST", headers: { authorization: `Bearer ${provider.credential.token}`, "content-type": "application/json" }, body: "{}" });
    await invalid.body?.cancel();
    if (invalid.status !== (values["idle-only"] ? 409 : 401)) throw new Error(`released credential returned ${invalid.status}`);
    const deadline = Date.now() + 30_000;
    while (Date.now() < deadline && await command("show", "larm-unlimited-svg.service", "-p", "MainPID", "--value") !== "0") await Bun.sleep(250);
    if (await command("show", "larm-unlimited-svg.service", "-p", "MainPID", "--value") !== "0") throw new Error("worker did not stop");
    if ((await fetch("http://127.0.0.1:18104/health").then(() => true).catch(() => false))) throw new Error("engine child survived service stop");
    records.push({ cycle, stopped: true, credentialRevoked: true, revokedStatus: invalid.status, workerPid: 0, childPortClosed: true });
  }
  await Bun.write(`${evidence}/lifecycle.json`, JSON.stringify({ ok: true, isolated: !!values.isolated, idleOnly: !!values["idle-only"], records }, null, 2));
  console.log(JSON.stringify({ ok: true, isolated: !!values.isolated, records }, null, 2));
} finally {
  if (connectionId) await client.releaseAgentConnection(connectionId).catch(() => {});
  if (ticker) clearInterval(ticker);
  if (control) { control.beginDrain(); await control.flush(); }
  shadow?.stop(true);
}
