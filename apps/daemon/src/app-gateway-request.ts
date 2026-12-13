import {
  audioSpeechRequestSchema,
  embeddingRequestSchema,
  systemOneRequestSchema,
  visualPerceptionRequestSchema,
  imageVectorizationRequestSchema,
  imageVectorizationV2RequestSchema,
  type ImageVectorizationV2Request,
  type VisualPerceptionRequest,
  type ImageVectorizationRequest,
  decisionGeneralLimitError,
  isRouterModel,
  type AudioSpeechRequest,
  type EmbeddingRequest,
  type RuntimeProtocol,
  type SystemOneRequest,
} from "@larm/core";
import { RequestBodyError, readBodyLimited } from "./http-body";

export type PreparedGatewayRequestBody = {
  chatRequest?: unknown;
  chatRequestBytes?: Uint8Array;
  chatResponseFormat?: "sse";
  speechRequest?: AudioSpeechRequest;
  speechRequestBytes?: Uint8Array;
  embeddingRequest?: EmbeddingRequest;
  embeddingRequestBytes?: Uint8Array;
  visualPerceptionRequest?: VisualPerceptionRequest;
  visualPerceptionRequestBytes?: Uint8Array;
  imageVectorizationRequest?: ImageVectorizationRequest | ImageVectorizationV2Request;
  imageVectorizationRequestBytes?: Uint8Array;
  systemOneRequest?: SystemOneRequest;
  systemOneRequestBytes?: Uint8Array;
};

export type GatewayRequestBodyError = {
  status: number;
  code: string;
  message: string;
  format: "larm" | "openai";
  param?: string | null;
};

export type GatewayRequestBodyResult =
  | { ok: true; body: PreparedGatewayRequestBody }
  | { ok: false; error: GatewayRequestBodyError };

function decodeJson(bytes: Uint8Array): unknown {
  return JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes));
}

function larmError(error: unknown): GatewayRequestBodyError {
  return error instanceof RequestBodyError
    ? { status: error.status, code: error.code, message: error.message, format: "larm" }
    : { status: 400, code: "bad_request", message: "request body must be valid UTF-8 JSON", format: "larm" };
}

function openAiError(error: unknown): GatewayRequestBodyError {
  return error instanceof RequestBodyError
    ? { status: error.status, code: error.code, message: error.message, format: "openai" }
    : { status: 400, code: "invalid_request", message: "request body must be valid UTF-8 JSON", format: "openai" };
}

export async function prepareGatewayRequestBody(input: {
  request: Request;
  protocol: RuntimeProtocol;
  bodyMode: "buffered" | "stream" | "none";
  maxBodyBytes: number;
}): Promise<GatewayRequestBodyResult> {
  const body: PreparedGatewayRequestBody = {};

  if (input.protocol === "larm.embedding.v1") {
    try {
      const bytes = await readBodyLimited(input.request.clone() as unknown as Request, input.maxBodyBytes);
      const parsed = embeddingRequestSchema.safeParse(decodeJson(bytes));
      if (!parsed.success) {
        return {
          ok: false,
          error: {
            status: 400,
            code: "invalid_embedding_request",
            message: "texts, explicit type, normalize=true, and priority are required",
            format: "larm",
          },
        };
      }
      body.embeddingRequest = parsed.data;
      body.embeddingRequestBytes = new TextEncoder().encode(JSON.stringify(parsed.data));
    } catch (error) {
      return { ok: false, error: larmError(error) };
    }
  }

  if (input.protocol === "larm.visual-perception.v1") {
    try {
      const bytes = await readBodyLimited(input.request.clone() as unknown as Request, input.maxBodyBytes);
      const parsed = visualPerceptionRequestSchema.safeParse(decodeJson(bytes));
      if (!parsed.success) return { ok: false, error: { status: 400, code: "invalid_visual_perception_request",
        message: "model, image data URI, task and query must match the visual perception contract", format: "larm" } };
      body.visualPerceptionRequest = parsed.data;
      body.visualPerceptionRequestBytes = new TextEncoder().encode(JSON.stringify(parsed.data));
    } catch (error) { return { ok: false, error: larmError(error) }; }
  }

  if ((input.protocol === "larm.image-vectorization.v1" || input.protocol === "larm.image-vectorization.v2")) {
    try {
      const bytes = await readBodyLimited(input.request.clone() as unknown as Request, input.maxBodyBytes);
      const parsed = (input.protocol === "larm.image-vectorization.v2" ? imageVectorizationV2RequestSchema : imageVectorizationRequestSchema).safeParse(decodeJson(bytes));
      if (!parsed.success) return { ok: false, error: { status: 400, code: "invalid_image_vectorization_request",
        message: "model, image data URI and generation parameters must match the image vectorization contract", format: "larm" } };
      body.imageVectorizationRequest = parsed.data;
      body.imageVectorizationRequestBytes = new TextEncoder().encode(JSON.stringify(parsed.data));
    } catch (error) { return { ok: false, error: larmError(error) }; }
  }

  if (input.protocol === "larm.system-one.v1") {
    try {
      const bytes = await readBodyLimited(input.request.clone() as unknown as Request, input.maxBodyBytes);
      const value = decodeJson(bytes);
      const limit = decisionGeneralLimitError(value);
      if (limit) return { ok: false, error: { ...limit, message: limit.code, format: "larm" } };
      const parsed = systemOneRequestSchema.safeParse(value);
      if (!parsed.success) {
        return {
          ok: false,
          error: {
            status: 400,
            code: "invalid_system_one_request",
            message: "model, state, and typed questions are required",
            format: "larm",
          },
        };
      }
      body.systemOneRequest = parsed.data;
      // Keep the caller's JSON property order, including integer-like IDs, and
      // let the Router reject duplicate keys rather than erasing them here.
      body.systemOneRequestBytes = isRouterModel(parsed.data.model)
        ? bytes : new TextEncoder().encode(JSON.stringify(parsed.data));
    } catch (error) {
      return { ok: false, error: larmError(error) };
    }
  }

  if (input.protocol === "openai.chat-completions.v1") {
    try {
      const bytes = await readBodyLimited(input.request.clone() as unknown as Request, input.maxBodyBytes);
      body.chatRequest = decodeJson(bytes);
      if (!body.chatRequest || typeof body.chatRequest !== "object" || Array.isArray(body.chatRequest)) {
        throw new RequestBodyError("invalid_request", "chat request must be a JSON object", 400);
      }
      body.chatRequestBytes = bytes;
      if (
        body.chatRequest
        && typeof body.chatRequest === "object"
        && !Array.isArray(body.chatRequest)
        && (body.chatRequest as Record<string, unknown>).stream === true
      ) {
        body.chatResponseFormat = "sse";
      }
    } catch (error) {
      return { ok: false, error: larmError(error) };
    }
  }

  if (input.protocol === "openai.audio-speech.v1" && input.bodyMode !== "none") {
    try {
      body.speechRequestBytes = await readBodyLimited(
        input.request.clone() as unknown as Request,
        input.maxBodyBytes,
      );
      const parsed = audioSpeechRequestSchema.safeParse(decodeJson(body.speechRequestBytes));
      if (!parsed.success) {
        const issue = parsed.error.issues[0];
        return {
          ok: false,
          error: {
            status: 400,
            code: "invalid_request",
            message: "speech request parameters are invalid",
            param: typeof issue?.path[0] === "string" ? issue.path[0] : null,
            format: "openai",
          },
        };
      }
      body.speechRequest = parsed.data;

    } catch (error) {
      return { ok: false, error: openAiError(error) };
    }
  }

  return { ok: true, body };
}
