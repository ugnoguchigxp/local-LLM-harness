import { expect, test } from "bun:test";
import { join } from "node:path";
import { loadRegistry, compileProviderRevision } from "@larm/core";
import { prepareLlamaChatRequest } from "./llama-chat";
const bytes = (value: unknown) => new TextEncoder().encode(JSON.stringify(value));

test("a runtime can explicitly permit none and still enforce its reasoning contract", () => {
  const base = loadRegistry(join(import.meta.dir, "../../../config/local-node")).runtimes
    .find(item => item.id === "qwen36-35b");
  if (base?.backend !== "llama-swap") throw new Error("expected a llama-swap runtime");
  const qwen = {
    ...base,
    deployment: { ...base.deployment, chatAdapter: "llama-reasoning-budget-v1" as const },
    reasoning: {
      defaultEffort: "medium" as const,
      allowNone: true,
      budgets: { low: 128, medium: 512, high: 2048, max: -1 as const },
    },
  };
  const input = { model: "qwen3.6-35b", messages: [], reasoning_effort: "none", prompt_cache_key: "none-case" };
  const result = JSON.parse(new TextDecoder().decode(prepareLlamaChatRequest(bytes(input), qwen)));
  expect(result).toMatchObject({ chat_template_kwargs: { enable_thinking: false }, reasoning_budget_tokens: -1,
    prompt_cache_key: "none-case" });
  expect(result).not.toHaveProperty("reasoning_effort");
  expect(() => prepareLlamaChatRequest(bytes({ ...input, chat_template_kwargs: { enable_thinking: true } }), qwen)).toThrow("conflicts");
  expect(() => prepareLlamaChatRequest(bytes({ ...input, reasoning_budget_tokens: 0 }), qwen)).toThrow("use reasoning_effort");
  const optOut = { ...qwen, reasoning: { ...qwen.reasoning, allowNone: false } };
  expect(() => prepareLlamaChatRequest(bytes(input), optOut)).toThrow("supports");
  expect(compileProviderRevision({ runtime: qwen }).revision).not.toBe(compileProviderRevision({ runtime: optOut }).revision);
});
