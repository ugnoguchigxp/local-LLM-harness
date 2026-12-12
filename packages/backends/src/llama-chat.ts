import { reasoningEffortSchema, type RuntimeDefinition } from "@larm/core";

export class LlamaChatRequestError extends Error {
  readonly status = 400;
  constructor(message: string, readonly code = "invalid_request") { super(message); }
}

/** Adapt after runtime resolution so aliases and scoped credentials use the same policy. */
export function prepareLlamaChatRequest(bytes: Uint8Array, runtime: RuntimeDefinition): Uint8Array {
  const reasoning = runtime.backend === "llama-swap" && runtime.deployment.chatAdapter === "llama-reasoning-budget-v1";
  const qwenTools = runtime.chatCompatibility === "qwen38-tool-choice-v1";
  if (!reasoning && !qwenTools) return bytes;
  const body = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes)) as Record<string, unknown>;
  if (qwenTools) adaptQwenToolChoice(body, !reasoning);
  if (reasoning) adaptReasoning(body, runtime);
  return new TextEncoder().encode(JSON.stringify(body));
}

function adaptQwenToolChoice(body: Record<string, unknown>, useTemplateDefault: boolean): void {
  const template = body.chat_template_kwargs;
  if (useTemplateDefault && body.reasoning_effort === undefined) {
    if (template === undefined) body.chat_template_kwargs = { enable_thinking: false };
    else if (typeof template === "object" && template && !Array.isArray(template)) {
      const kwargs = template as Record<string, unknown>;
      kwargs.enable_thinking ??= false;
    }
  }
  const choice = body.tool_choice;
  if (!choice || typeof choice !== "object" || Array.isArray(choice)) return;
  const selected = (choice as { function?: { name?: string } }).function?.name;
  const tool = typeof selected === "string" && Array.isArray(body.tools)
    ? body.tools.find(item => item?.function?.name === selected) : undefined;
  if (!tool) throw new LlamaChatRequestError("named tool_choice must reference a declared function", "invalid_tool_choice");
  body.tools = [tool];
  body.tool_choice = "required";
  body["speculative.n_max"] ??= 0;
}

function adaptReasoning(body: Record<string, unknown>, runtime: RuntimeDefinition): void {
  if (!runtime.reasoning) throw new Error("reasoning adapter requires a runtime policy");
  for (const field of ["thinking_budget_tokens", "thinking_token_budget", "reasoning_budget_tokens", "reasoning_budget_message",
    "reasoning_budget_start_tag", "reasoning_budget_end_tag", "reasoning_budget_end_tags", "reasoning_control"]) {
    if (body[field] !== undefined) throw new LlamaChatRequestError("use reasoning_effort to configure reasoning");
  }
  // llama.cpp gives n_predict precedence over max_tokens, and reasoning_format can
  // place internal thinking in content instead of reasoning_content.
  for (const field of ["n_predict", "reasoning_format"]) {
    if (body[field] !== undefined) throw new LlamaChatRequestError(`${field} is not supported by this provider`);
  }
  const requestedEffort = body.reasoning_effort ?? runtime.reasoning.defaultEffort;
  const disableThinking = requestedEffort === "none" && runtime.reasoning.allowNone === true;
  const effort = reasoningEffortSchema.safeParse(requestedEffort);
  if (!disableThinking && !effort.success) {
    throw new LlamaChatRequestError(runtime.reasoning.allowNone
      ? "this provider supports reasoning_effort none, low, medium, high, or max"
      : "this provider supports reasoning_effort low, medium, high, or max");
  }
  const kwargs = body.chat_template_kwargs;
  if (kwargs !== undefined && (!kwargs || typeof kwargs !== "object" || Array.isArray(kwargs))) {
    throw new LlamaChatRequestError("chat_template_kwargs must be an object");
  }
  const template = (kwargs ?? {}) as Record<string, unknown>;
  if (template.enable_thinking !== undefined && template.enable_thinking !== !disableThinking) {
    throw new LlamaChatRequestError(disableThinking
      ? "reasoning_effort conflicts with chat_template_kwargs.enable_thinking"
      : "this provider requires reasoning; use reasoning_effort to select its effort");
  }
  body.chat_template_kwargs = { ...template, enable_thinking: !disableThinking };
  // This adapter targets the pinned official llama.cpp engine, which reads reasoning_budget_tokens.
  // None uses the template's non-thinking path, without a budget-exhaustion prompt.
  if (disableThinking) body.reasoning_budget_tokens = -1;
  else if (effort.success) body.reasoning_budget_tokens = runtime.reasoning.budgets[effort.data];
  // The backend implements effort through its budget, not the effort label in its template.
  delete body.reasoning_effort;
  if (body.tool_choice === undefined && (!Array.isArray(body.tools) || body.tools.length === 0)
    && body.response_format && typeof body.response_format === "object"
    && (body.response_format as Record<string, unknown>).type === "json_schema") {
    body.tool_choice = "none";
  }
}
