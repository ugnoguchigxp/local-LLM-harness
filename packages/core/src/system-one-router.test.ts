import { expect, test } from "bun:test";
import { inspectSystemOneResponse, systemOneRequestSchema } from "./system-one";
import { ROUTER_MODEL } from "./system-one-router";

const criteria = Object.fromEntries(Array.from({ length: 128 }, (_, i) => [`t${i}.redirect:music.create`, "音楽を新しく作る"]));
const input = () => ({ model: ROUTER_MODEL, state: { text: "違う、作曲してほしい", previous_user: "音楽をつくって", previous_agent: "曲を流しますね。" },
  questions: { route: { type: "choice" as const, instructions: "担当を選ぶ", criteria: { ...criteria } } } });
const output = () => ({ model: ROUTER_MODEL, truncated: false, routing: { head_revision: "head-1", calibration_revision: "unfitted-1" },
  usage: { input_tokens: 100, output_tokens: 0 }, answers: { route: { type: "choice", confidence: 1 / 128,
    choice: Object.keys(criteria)[0], probabilities: Object.fromEntries(Object.keys(criteria).map(k => [k, 1 / 128])),
    scores: Object.fromEntries(Object.keys(criteria).map(k => [k, .6])) } } });

test("Router accepts all 128 named criteria and retains insertion order", () => {
  const request = systemOneRequestSchema.parse(input());
  expect(Object.keys(request.questions.route!.criteria!)).toEqual(Object.keys(criteria));
  expect(inspectSystemOneResponse({ request, value: output() }).ok).toBe(true);
});

test("Router rejects over-limit and malformed input without altering legacy bounds", () => {
  for (const change of [
    { state: { text: "あ".repeat(2001) } },
    { state: { text: "a", previous_user: "あ".repeat(1001) } },
    { state: { text: "a", previous_agent: null } },
    { state: { text: "a", unexpected: "bad" } },
    { questions: { route: { ...input().questions.route, criteria: { ...criteria, extra: "説明" } } } },
    { questions: { route: { ...input().questions.route, criteria: { ["a".repeat(97)]: "説明" } } } },
    { questions: { route: { ...input().questions.route, criteria: { a: "あ".repeat(301) } } } },
  ]) expect(systemOneRequestSchema.safeParse({ ...input(), ...change }).success).toBe(false);
  // Unicode code points, not UTF-16 units, determine the Router's character limit.
  expect(systemOneRequestSchema.safeParse({ ...input(), state: { text: "😀".repeat(2000) } }).success).toBe(true);
  expect(systemOneRequestSchema.safeParse({ ...input(), model: "in" }).success).toBe(false);
  const reserved = JSON.parse('{"__proto__":"reserved","ordinary":"description"}');
  expect(systemOneRequestSchema.safeParse({ ...input(), questions: { route: { ...input().questions.route, criteria: reserved } } }).success).toBe(false);
  expect(systemOneRequestSchema.safeParse({ model: "in", state: { text: "a" }, questions: { intent: {
    type: "choice", instructions: "分類", criteria: { request: "依頼", chat: "会話" } } } }).success).toBe(true);
});

test("Router detects missing, extra, reordered, unnormalized and nonfinite answer scores", () => {
  const request = systemOneRequestSchema.parse(input());
  const check = (value: unknown) => inspectSystemOneResponse({ request, value }).ok;
  const missing = output(); delete missing.answers.route.probabilities[Object.keys(criteria)[0]!];
  const extra = output(); extra.answers.route.probabilities.extra = 0;
  const reorder = output(); reorder.answers.route.probabilities = Object.fromEntries(Object.entries(reorder.answers.route.probabilities).reverse());
  const sum = output(); sum.answers.route.probabilities[Object.keys(criteria)[0]!] = .9;
  const scores = output(); scores.answers.route.scores[Object.keys(criteria)[0]!] = NaN;
  for (const value of [missing, extra, reorder, sum, scores, { ...output(), truncated: true }, { ...output(), routing: {} }]) expect(check(value)).toBe(false);
  const optional = output(); delete (optional.answers.route as { scores?: unknown }).scores;
  expect(check(optional)).toBe(true);
});

test("Router accepts only flat extraction schemas and nullable required fields in responses", () => {
  const fields = { type: "extract", instructions: "場所", schema: { type: "object", required: ["place", "prefecture"],
    properties: { place: { type: "string" }, prefecture: { type: "string" } } } };
  const request = systemOneRequestSchema.parse({ ...input(), questions: { fields } });
  const response = { ...output(), answers: { fields: { type: "extract", value: { place: "鎌倉", prefecture: null }, confidence: { place: .9, prefecture: 0 } } } };
  expect(inspectSystemOneResponse({ request, value: response }).ok).toBe(true);
  expect(inspectSystemOneResponse({ request, value: { ...response, answers: { fields: { ...response.answers.fields, value: { place: 123, prefecture: null } } } } }).ok).toBe(false);
  expect(systemOneRequestSchema.safeParse({ ...input(), questions: { fields: { ...fields, schema: { type: "object", properties: { place: { type: "object" } } } } } }).success).toBe(false);
});
