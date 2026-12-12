const suites = [
  {
    id: "cpu_compute", count: 10, variables: ["LARM_COMPUTE_TEST_RUNTIME"],
    files: ["packages/backends/src/compute/executor.live.test.ts", "apps/daemon/src/compute/api.live.test.ts"],
  },
  {
    id: "docling", count: 1, variables: ["LARM_DOCLING_TEST_PYTHON", "LARM_DOCLING_TEST_RELEASE"],
    files: ["apps/daemon/src/routes/docling-documents.integration.test.ts"],
  },
] as const;

export type EnvironmentCheck = {
  id: typeof suites[number]["id"];
  expected: number;
  status: "passed" | "failed" | "not_run";
  passed?: number;
  failed?: number;
  skipped?: number;
  reason?: string;
};

export async function checkEnvironment(
  environment = process.env,
  run = async (files: readonly string[]) => {
    const child = Bun.spawn([process.execPath, "test", ...files], {
      cwd: new URL("..", import.meta.url).pathname,
      stdout: "pipe", stderr: "pipe", env: environment,
    });
    const [stdout, output] = await Promise.all([
      new Response(child.stdout).text(),
      new Response(child.stderr).text(),
    ]);
    if (stdout) process.stderr.write(stdout);
    process.stderr.write(output);
    return { code: await child.exited, output };
  },
): Promise<EnvironmentCheck[]> {
  const results: EnvironmentCheck[] = [];
  for (const suite of suites) {
    const info = { id: suite.id, expected: suite.count };
    const missing = suite.variables.filter(name => !environment[name]);
    if (missing.length) {
      results.push({ ...info, status: "not_run", reason: `missing ${missing.join(", ")}` });
      continue;
    }
    try {
      const { code, output } = await run(suite.files);
      const count = (kind: "pass" | "fail" | "skip") => Number(new RegExp(`^ *([0-9]+) ${kind}$`, "m").exec(output)?.[1] ?? 0);
      const passed = count("pass"), failed = count("fail"), skipped = count("skip");
      const status = code === 0 && passed === suite.count && failed === 0 && skipped === 0 ? "passed" : "failed";
      results.push({ ...info, status, passed, failed, skipped });
    } catch {
      results.push({ ...info, status: "failed", reason: "test command could not be executed" });
    }
  }
  return results;
}

if (import.meta.main) {
  const results = await checkEnvironment();
  console.log(JSON.stringify(results));
  if (results.some(result => result.status === "failed")) process.exitCode = 1;
}
