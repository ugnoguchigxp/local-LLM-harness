import { z } from "zod";
import { isRouterModel, routerCriteriaSchema, routerExtractSchema, routerStateSchema } from "./system-one-router";
import { RURI_CONTEXT_MODEL, RURI_CONTEXT_NETWORK, RURI_CONTEXT_SCENARIO, ruriContextStateSchema, ruriContextCriteriaSchema } from "./ruri-context";

const questionIdSchema = z.string().min(1).max(128)
  .regex(/^[a-zA-Z0-9][a-zA-Z0-9._-]*$/);
const criterionSchema = z.string().min(1).max(4_096);
const namedCriteriaSchema = z.preprocess((value, context) => {
  // Zod deliberately strips __proto__ from records. Reject it explicitly so a
  // candidate can never disappear while the request appears to succeed.
  if (value && typeof value === "object" && Object.hasOwn(value, "__proto__")) {
    context.addIssue({ code: "custom", message: "reserved criterion identifier" });
  }
  return value;
}, z.record(z.string().min(1).max(128).regex(/^[a-zA-Z0-9.:_-]+$/), criterionSchema));

export const systemOneQuestionSchema = z.object({
  type: z.enum(["choice", "score", "noul", "extract"]),
  instructions: z.string().min(1).max(16_384),
  criteria: z.union([
    z.array(criterionSchema).min(1).max(100),
    namedCriteriaSchema,
  ]).optional(),
  schema: routerExtractSchema.optional(),
}).strict().superRefine((question, context) => {
  if ((question.type === "choice" || question.type === "score") && question.criteria === undefined) {
    context.addIssue({ code: "custom", path: ["criteria"], message: `${question.type} requires criteria` });
  }
  if (question.type === "extract" ? (!question.schema || question.criteria !== undefined) : question.schema !== undefined) {
    context.addIssue({ code: "custom", message: "extract requires schema and no criteria; other types cannot use schema" });
  }
});

const systemOneImageSchema = z.string().max(2_800_000)
  .regex(/^data:image\/(?:png|jpeg|webp);base64,[A-Za-z0-9+/]+={0,2}$/);

export const systemOneRequestSchema = z.object({
  model: questionIdSchema,
  scenario: z.string().min(1).max(128).optional(),
  network: z.string().min(1).max(128).optional(),
  state: z.union([
    z.string().min(1).max(50_000),
    z.record(z.string(), z.unknown()),
    z.array(z.unknown()),
    z.null(),
  ]),
  adapter: z.object({ id: questionIdSchema, version: z.number().int().min(1) }).strict().optional(),
  questionSet: z.object({ id: questionIdSchema, version: z.number().int().min(1) }).strict().optional(),
  images: z.array(systemOneImageSchema).min(1).max(1).optional(),
  questions: z.record(questionIdSchema, systemOneQuestionSchema)
    .refine((questions) => Object.keys(questions).length > 0, "at least one question is required")
    .refine((questions) => Object.keys(questions).length <= 64, "at most 64 questions are allowed"),
}).strict().superRefine((request, context) => {
  if (request.model === RURI_CONTEXT_MODEL) {
    if (!ruriContextStateSchema.safeParse(request.state).success || request.images || request.adapter || request.questionSet
      || (request.scenario !== undefined && request.scenario !== RURI_CONTEXT_SCENARIO)
      || (request.network !== undefined && request.network !== RURI_CONTEXT_NETWORK)) {
      context.addIssue({ code: "custom", message: "Ruri requires latest text and a registered scenario/network" });
    }
    const questions = Object.values(request.questions);
    if (questions.length > 8 || questions.reduce((sum, q) => sum + Object.keys(q.criteria ?? {}).length, 0) > 128
      || questions.some(q => q.type !== "choice" || !ruriContextCriteriaSchema.safeParse(q.criteria).success)) {
      context.addIssue({ code: "custom", message: "Ruri requires at most eight choices and 128 total criteria" });
    }
  } else if (request.scenario !== undefined || request.network !== undefined) {
    context.addIssue({ code: "custom", message: "scenario/network require the Ruri context model" });
  }
  if (isRouterModel(request.model)) {
    if (!routerStateSchema.safeParse(request.state).success || request.images || request.adapter || request.questionSet) {
      context.addIssue({ code: "custom", path: ["state"], message: "router requires bounded text, previous_agent and previous_user only" });
    }
    for (const [id, question] of Object.entries(request.questions)) {
      if (question.type !== "extract" && (question.type !== "choice" || !routerCriteriaSchema.safeParse(question.criteria).success)) {
        context.addIssue({ code: "custom", path: ["questions", id], message: "router requires one to 128 named criteria with bounded descriptions" });
      }
    }
  } else if (request.model !== RURI_CONTEXT_MODEL) {
    for (const [id, question] of Object.entries(request.questions)) {
      if (question.type === "extract" || (question.criteria && !Array.isArray(question.criteria)
        && Object.keys(question.criteria).some(key => !questionIdSchema.safeParse(key).success))) {
        context.addIssue({ code: "custom", path: ["questions", id], message: "question extension requires the router model" });
      }
    }
  }
  if ((request.adapter || request.questionSet) && request.model !== "d1-3b-general") {
    context.addIssue({ code: "custom", message: "adapter and questionSet require the general decision model" });
  }
  if (request.adapter && !request.questionSet) {
    context.addIssue({ code: "custom", message: "adapter requires questionSet identity" });
  }
  if (request.state === null && !request.images?.length) {
    context.addIssue({ code: "custom", path: ["state"], message: "null state requires an image" });
  }
});

const probabilitySchema = z.number().finite().min(0).max(1);
const answerSchema = z.object({
  type: z.enum(["choice", "score", "noul", "extract"]),
  confidence: z.union([probabilitySchema, z.record(z.string(), probabilitySchema)]),
  answer_confidence: probabilitySchema.optional(),
  choice: z.string().optional(),
  score: z.number().finite().optional(),
  noul: probabilitySchema.optional(),
  probabilities: z.record(z.string(), probabilitySchema).optional(),
  scores: z.record(z.string(), probabilitySchema).optional(),
  value: z.record(z.string(), z.union([z.string(), z.number().finite(), z.boolean(), z.null()])).optional(),
  legend: z.record(z.string(), z.string()).optional(),
  action: z.object({ act_probability: probabilitySchema }).passthrough().optional(),
}).passthrough().superRefine((answer, context) => {
  const field = answer.type === "choice" ? "choice" : answer.type === "score" ? "score" : answer.type === "extract" ? "value" : "noul";
  if (answer[field] === undefined) {
    context.addIssue({ code: "custom", path: [field], message: `${answer.type} answer requires ${field}` });
  }
  if (answer.type === "extract" ? typeof answer.confidence === "number" : typeof answer.confidence !== "number") {
    context.addIssue({ code: "custom", path: ["confidence"], message: "confidence must match the answer type" });
  }
});

export const systemOneResponseSchema = z.object({
  model: z.string().min(1).max(256),
  answers: z.record(questionIdSchema, answerSchema),
  usage: z.object({
    input_tokens: z.number().int().nonnegative(),
    output_tokens: z.number().int().nonnegative(),
  }).strict(),
  routing: z.record(z.string(), z.unknown()).optional(),
}).passthrough();

export type SystemOneRequest = z.infer<typeof systemOneRequestSchema>;
export type SystemOneResponse = z.infer<typeof systemOneResponseSchema>;

export function inspectSystemOneResponse(input: {
  value: unknown;
  request: SystemOneRequest;
}): { ok: true; response: SystemOneResponse } | { ok: false; reason: string } {
  const parsed = systemOneResponseSchema.safeParse(input.value);
  if (!parsed.success) return { ok: false, reason: "schema_mismatch" };
  if (parsed.data.model !== input.request.model) return { ok: false, reason: "model_mismatch" };
  if (isRouterModel(input.request.model) || input.request.model === RURI_CONTEXT_MODEL) {
    const routing = parsed.data.routing;
    if (typeof routing?.head_revision !== "string" || !routing.head_revision
      || typeof routing.calibration_revision !== "string" || !routing.calibration_revision
      || parsed.data.truncated !== false) return { ok: false, reason: "router_revision_or_truncation_missing" };
  }
  if (input.request.model === RURI_CONTEXT_MODEL
    && (parsed.data.routing?.network !== RURI_CONTEXT_NETWORK || parsed.data.routing?.scenario !== RURI_CONTEXT_SCENARIO
      || parsed.data.routing?.precision !== "fp32")) return { ok: false, reason: "ruri_network_identity_mismatch" };
  if (input.request.model === "d1-3b-general" && !("adapter" in parsed.data)) return { ok: false, reason: "adapter_identity_missing" };
  const expected = Object.keys(input.request.questions).sort();
  const actual = Object.keys(parsed.data.answers).sort();
  if (JSON.stringify(expected) !== JSON.stringify(actual)) {
    return { ok: false, reason: "answer_set_mismatch" };
  }
  for (const [id, question] of Object.entries(input.request.questions)) {
    if (parsed.data.answers[id]?.type !== question.type) {
      return { ok: false, reason: "answer_type_mismatch" };
    }
    if (isRouterModel(input.request.model) || input.request.model === RURI_CONTEXT_MODEL) {
      const answer = parsed.data.answers[id]!;
      if (question.type === "choice") {
        const labels = Object.keys(question.criteria!);
        const keysMatch = (value: Record<string, number> | undefined) => value
          && JSON.stringify(Object.keys(value)) === JSON.stringify(labels);
        if (!keysMatch(answer.probabilities) || (answer.scores && !keysMatch(answer.scores))
          || (input.request.model === RURI_CONTEXT_MODEL && !keysMatch(answer.scores))
          || Math.abs(Object.values(answer.probabilities!).reduce((sum, p) => sum + p, 0) - 1) > 1e-4) {
          return { ok: false, reason: "answer_probabilities_mismatch" };
        }
        if (!labels.includes(answer.choice!) || answer.probabilities![answer.choice!] !== Math.max(...Object.values(answer.probabilities!))) {
          return { ok: false, reason: "answer_choice_mismatch" };
        }
      } else if (question.type === "extract") {
        const fields = question.schema!.properties;
        if (!answer.value || typeof answer.confidence === "number"
          || JSON.stringify(Object.keys(answer.value).sort()) !== JSON.stringify(Object.keys(fields).sort())
          || JSON.stringify(Object.keys(answer.confidence).sort()) !== JSON.stringify(Object.keys(fields).sort())
          || Object.entries(answer.value).some(([key, value]) => value !== null
            && (typeof value !== fields[key]!.type || (fields[key]!.enum && !fields[key]!.enum!.includes(value as string))))) {
          return { ok: false, reason: "answer_extract_mismatch" };
        }
      }
    }
    if (input.request.model === "d1-3b-general" && question.type !== "noul") {
      const answer = parsed.data.answers[id]!;
      const labels = question.type === "score"
        ? (question.criteria as string[]).map((_, i) => String(i)) : Object.keys(question.criteria!);
      const probabilities = answer.probabilities;
      if (!probabilities || Object.keys(probabilities).sort().join("\0") !== [...labels].sort().join("\0")
        || Math.abs(Object.values(probabilities).reduce((sum, p) => sum + p, 0) - 1) > 1e-4) {
        return { ok: false, reason: "answer_probabilities_mismatch" };
      }
      const best = Math.max(...Object.values(probabilities));
      if (typeof answer.confidence !== "number" || Math.abs(answer.confidence - best) > 1e-4 || (question.type === "choice"
        && (!labels.includes(answer.choice!) || Math.abs(probabilities[answer.choice!]! - best) > 1e-4))) {
        return { ok: false, reason: "answer_choice_mismatch" };
      }
      if (question.type === "score") {
        const expected = labels.reduce((sum, label) => sum + Number(label) * probabilities[label]!, 0);
        if (Math.abs(answer.score! - expected) > 1e-4 || !answer.legend
          || labels.some((label, i) => answer.legend![label] !== (question.criteria as string[])[i])) {
          return { ok: false, reason: "answer_score_mismatch" };
        }
      }
    }
  }
  return { ok: true, response: parsed.data };
}

/** Public short names and their existing artifact names identify the same task. */
export function systemOneModelIdentity(model: string): string {
  if (model === "in") return "ruri-v3-30m-user-intent-v1";
  if (model === "em") return "ruri-v3-30m-speaking-attitude";
  return model;
}
