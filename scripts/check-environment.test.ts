import { expect, test } from "bun:test";
import { checkEnvironment } from "./check-environment";

test("missing environment prerequisites are recorded without invoking the test runner", async () => {
  const results = await checkEnvironment({}, async () => { throw new Error("unexpected invocation"); });
  expect(results).toEqual([
    { id: "cpu_compute", expected: 10, status: "not_run", reason: "missing LARM_COMPUTE_TEST_RUNTIME" },
    { id: "docling", expected: 1, status: "not_run", reason: "missing LARM_DOCLING_TEST_PYTHON, LARM_DOCLING_TEST_RELEASE" },
  ]);
});

test("a passing exit code with omitted tests does not pass the environment check", async () => {
  const results = await checkEnvironment({
    LARM_COMPUTE_TEST_RUNTIME: "/fixture", LARM_DOCLING_TEST_PYTHON: "/fixture/python", LARM_DOCLING_TEST_RELEASE: "/fixture/release",
  }, async files => ({ code: 0, output: files.length === 2 ? " 9 pass\n 1 skip\n 0 fail\n" : " 1 pass\n 0 fail\n" }));
  expect(results).toMatchObject([
    { id: "cpu_compute", status: "failed", passed: 9, failed: 0, skipped: 1 },
    { id: "docling", status: "passed", passed: 1, failed: 0, skipped: 0 },
  ]);
});
