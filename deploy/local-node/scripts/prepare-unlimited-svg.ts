import { createHash } from "node:crypto";
import { createReadStream } from "node:fs";
import { copyFile, mkdir, readFile, rename, lstat, readdir, realpath, writeFile } from "node:fs/promises";
import { resolve, join } from "node:path";
import { parseArgs } from "node:util";
import { parse } from "yaml";

const source = resolve(import.meta.dir, "../../..");
const root = "/srv/ai/runtimes/unlimited-svg-ce94c09";
const revision = "ce94c097bc2e6d8023728ce9f85de8247264d8b7";
const expectedDiff = "caae6f7870dc6c155fbc33373a83f41301a9272da5e430720aa00a3daf5e5189";
const sha = (data: string | Uint8Array) => createHash("sha256").update(data).digest("hex");
async function command(args: string[], cwd?: string) {
  const process = Bun.spawn(args, { cwd, stdout: "pipe", stderr: "inherit" });
  const stdout = await new Response(process.stdout).text();
  if (await process.exited !== 0) throw new Error(`command failed: ${args.slice(0, 3).join(" ")}`);
  return stdout.trim();
}
async function digest(path: string) {
  const stat = await lstat(path);
  if (!stat.isFile() || stat.isSymbolicLink()) throw new Error(`not a regular asset: ${path}`);
  const hash = createHash("sha256");
  for await (const chunk of createReadStream(path)) hash.update(chunk);
  return { path, bytes: stat.size, sha256: hash.digest("hex") };
}
const { values } = parseArgs({ options: { install: { type: "boolean", default: false } } });
const models = parse(await readFile(join(source, "deploy/local-node/models.yaml"), "utf8")).models;
const assets = [];
for (const id of ["unlimited-svg-q8", "unlimited-svg-projector-bf16"]) {
  const model = models[id];
  if (!await Bun.file(model.path).exists()) {
    await mkdir(resolve(model.path, ".."), { recursive: true });
    const temporary = `${model.path}.${crypto.randomUUID()}.part`;
    await command(["curl", "--fail", "--location", "--retry", "3", "--output", temporary,
      `${model.source}/resolve/${model.revision}/${model.filename}`]);
    const actual = await digest(temporary);
    if (actual.bytes !== model.bytes || actual.sha256 !== model.sha256) throw new Error(`download checksum mismatch: ${id}`);
    await rename(temporary, model.path);
  }
  const actual = await digest(model.path);
  if (actual.bytes !== model.bytes || actual.sha256 !== model.sha256) throw new Error(`asset mismatch: ${id}`);
  assets.push(actual);
}
const patches = [
  ["llama-unlimited-svg-ce94c09.patch", "517be2c46e64cf9d17079ac3e31ef3a73b3d8d00f385bbb2d129c9d3ae682167"],
  ["llama-unlimited-svg-split-attention.patch", "f272832903ce7c07f0e5abde78b24eb313e5de78cc7545f7d9aeeb2e89ec669b"],
];
for (const [file, hash] of patches) if (sha(await readFile(join(source, "deploy/local-node/patches", file!))) !== hash) throw new Error("engine patch mismatch");
if (!await Bun.file(join(root, ".git/HEAD")).exists()) {
  await mkdir(root, { recursive: true });
  if ((await readdir(root)).length) throw new Error("engine source directory is not empty");
  await command(["git", "init"], root);
  await command(["git", "fetch", "--depth", "1", "https://github.com/ggml-org/llama.cpp.git", revision], root);
  await command(["git", "checkout", "--detach", "FETCH_HEAD"], root);
  for (const [file] of patches) await command(["git", "apply", join(source, "deploy/local-node/patches", file!)], root);
}
if (await command(["git", "ls-files", "--others", "--exclude-standard"], root)) throw new Error("unexpected engine source files");
if (await command(["git", "rev-parse", "HEAD"], root) !== revision) throw new Error("engine source revision mismatch");
// Include the trailing LF when hashing Git's patch, unlike command()'s user-facing output.
const diff = Bun.spawn(["git", "diff", "--binary"], { cwd: root, stdout: "pipe", stderr: "inherit" });
const bytes = new Uint8Array(await new Response(diff.stdout).arrayBuffer());
if (await diff.exited !== 0 || sha(bytes) !== expectedDiff) throw new Error("engine changes differ from the reviewed patches");
await command(["cmake", "-S", root, "-B", `${root}/build-hip`, "-G", "Ninja", "-DGGML_HIP=ON", "-DGGML_HIP_NO_VMM=ON",
  "-DGGML_HIP_GRAPHS=ON", "-DCMAKE_HIP_ARCHITECTURES=gfx1151", "-DCMAKE_HIP_COMPILER=/opt/rocm/core-10.0/lib/llvm/bin/clang",
  "-DLLAMA_BUILD_TESTS=OFF", "-DLLAMA_BUILD_TOOLS=ON", "-DCMAKE_BUILD_TYPE=Release"]);
await command(["cmake", "--build", `${root}/build-hip`, "--target", "llama-server", "-j", "8"]);
const engine = `${root}/build-hip/bin/llama-server`;
if (!(await command([engine, "--list-devices"])).includes("ROCm0")) throw new Error("ROCm0 device required");
assets.push(await digest(engine));
const libraries = new Set<string>();
for (const name of await readdir(`${root}/build-hip/bin`)) if (/^lib.+\.so(?:\.|$)/.test(name)) libraries.add(await realpath(`${root}/build-hip/bin/${name}`));
for (const path of [...libraries].sort()) assets.push(await digest(path));
const dependencyHash = sha(await readFile(`${source}/apps/unlimited-svg/requirements.lock`)).slice(0,16);
const pythonRoot = `/srv/ai/runtimes/larm-svg-python-${dependencyHash}`;
if (!await Bun.file(`${pythonRoot}/bin/python`).exists()) await command(["uv", "venv", "--python", "3.13", pythonRoot]);
await command(["uv", "pip", "install", "--python", `${pythonRoot}/bin/python`, "--requirement", `${source}/apps/unlimited-svg/requirements.lock`]);
if (await command(["git","status","--porcelain=v1","--untracked-files=normal"],source)) throw new Error("prepare SVG workers from a clean committed source");
const sourceRevision = await command(["git", "rev-parse", "HEAD"], source);
const config = { sourceRevision, auditDirectory:"/srv/ai/state/svg-diagnostics/generative", port: 8104, enginePort: 18104, engine, model: models["unlimited-svg-q8"].path,
  projector: models["unlimited-svg-projector-bf16"].path, assets };
const files: Record<string, string> = { "config.json": JSON.stringify(config, null, 2) + "\n" };
for (const file of ["server.py", "contract.py", "quality.py", "prune_diagnostics.py", "requirements.lock"]) files[file] = await readFile(`${source}/apps/unlimited-svg/${file}`, "utf8");
files["trace.json"] = JSON.stringify({sourceRevision,method:"trace",port:8105,auditDirectory:"/srv/ai/state/svg-diagnostics/trace"},null,2)+"\n";
files["photo.json"] = JSON.stringify({...config,port:8106,enginePort:18106,auditDirectory:"/srv/ai/state/svg-diagnostics/photo"},null,2)+"\n";
const releaseId = sha(JSON.stringify(Object.entries(files))).slice(0, 16);
const release = `/srv/ai/apps/unlimited-svg-host/${releaseId}`;
await mkdir(release, { recursive: true });
for (const [file, text] of Object.entries(files)) {
  const path = `${release}/${file}`;
  if (await Bun.file(path).exists() && await Bun.file(path).text() !== text) throw new Error("immutable worker release mismatch");
  await writeFile(path, text, { mode: 0o600 });
}
const unit = (await readFile(`${source}/deploy/local-node/systemd/user/larm-unlimited-svg.service.in`, "utf8"))
  .replaceAll("@RELEASE@", release).replaceAll("@PYTHON@", `${pythonRoot}/bin/python`);
const units: Record<string,string> = {
  "larm-svg-diagnostics-prune.service":(await readFile(`${source}/deploy/local-node/systemd/user/larm-svg-diagnostics-prune.service.in`,"utf8")).replaceAll("@RELEASE@",release).replaceAll("@PYTHON@",`${pythonRoot}/bin/python`),
  "larm-svg-diagnostics-prune.timer":await readFile(`${source}/deploy/local-node/systemd/user/larm-svg-diagnostics-prune.timer`,"utf8"),
  "larm-unlimited-svg.service":unit,
  "larm-unlimited-svg-photo.service":unit.replaceAll("/config.json","/photo.json").replace("Description=Unlimited-SVG", "Description=Photo Unlimited-SVG"),
  "larm-vtracer.service":unit.replaceAll("/config.json","/trace.json").replace("Description=Unlimited-SVG on-demand image vectorization (ROCm)","Description=VTracer on-demand image vectorization (CPU)")
    .replace("MemoryMax=20G","MemoryMax=2G").replace("CPUQuota=800%","CPUQuota=200%"),
};
for (const [name,text] of Object.entries(units)) await writeFile(`${release}/${name}`,text,{mode:0o600});
await mkdir("/srv/ai/state/svg-diagnostics",{recursive:true,mode:0o700});
if (values.install) {
  const home = process.env.HOME;
  if (!home || process.getuid?.() !== 1000) throw new Error("install as the LARM user ugnoguchi");
  const directory = `${process.env.XDG_CONFIG_HOME ?? `${home}/.config`}/systemd/user`;
  await mkdir(directory, { recursive: true });
  // Validate every target before installing any unit.
  for (const name of Object.keys(units)) {
    const active = Bun.spawn(["systemctl","--user","is-active",name],{stdout:"ignore",stderr:"ignore"});
    if (await active.exited === 0 && name !== "larm-svg-diagnostics-prune.timer") throw new Error(`release active SVG connections before changing ${name}`);
    try { if ((await lstat(`${directory}/${name}`)).isSymbolicLink()) throw new Error("unsafe unit path"); }
    catch (error) { if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error; }
  }
  for (const name of Object.keys(units)) await copyFile(`${release}/${name}`,`${directory}/${name}`);
  await command(["systemctl", "--user", "daemon-reload"]);
  await command(["systemctl","--user","enable","--now","larm-svg-diagnostics-prune.timer"]);
}
const receipt = { releaseId, release, engineRevision: revision, enginePatchDigest: expectedDiff, modelRevision: models["unlimited-svg-q8"].revision,
  preparedAt: new Date().toISOString(), userUnitInstalled: values.install, activatedInLarm: false, files: Object.fromEntries(Object.entries(files).map(([key, value]) => [key, sha(value)])) };
await writeFile(`${release}/prepared.json`, JSON.stringify(receipt, null, 2) + "\n", { mode: 0o600 });
console.log(JSON.stringify(receipt, null, 2));
