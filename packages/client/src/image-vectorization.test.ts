import { expect, test } from "bun:test";
import { vectorizeWithClaimedProvider, type ImageVectorizationAgentProvider } from "./client-provider-protocols";
import { imageVectorizationProbe } from "@larm/core";

const provider: ImageVectorizationAgentProvider = {
  name: "vectorization", capability: "image.vectorize", apiStyle: "larm-image-vectorization",
  protocol: "larm.image-vectorization.v1", scheme: "http", host: "127.0.0.1", port: 9810,
  baseUrl: "http://127.0.0.1:9810/v1", endpoint: "http://127.0.0.1:9810/v1/images/vectorize", model: "unlimited-svg",
  health: { url: "http://127.0.0.1:9810/health", kind: "semantic-inference", maxAgeMs: 10_000 },
  credential: { type: "bearer", token: "scoped-test-token", expiresAt: "2099-01-01T00:00:00.000Z" },
  configuration: { kind: "larm-image-vectorization-provider-v1", fields: { daemonURL: "http://127.0.0.1:9810/v1", model: "unlimited-svg" },
    secretFields: { accessToken: "credential.token" } },
};

test("vectorization client keeps the scoped credential at its claimed origin and bounds streamed replies", async () => {
  const request = imageVectorizationProbe(provider.model);
  let calls = 0;
  const invoke = (response: Response) => vectorizeWithClaimedProvider({ claimedProvider: provider, requestInput: request,
    fetch: async (url, init) => {
      calls++;
      expect(url).toBe(provider.endpoint);
      expect(init?.redirect).toBe("manual");
      expect(new Headers(init?.headers).get("authorization")).toBe("Bearer scoped-test-token");
      return response;
    } });
  await expect(invoke(new Response(null, { status: 307, headers: { location: "https://example.com/steal" } })))
    .rejects.toMatchObject({ status: 502, code: "provider_redirect_forbidden" });
  await expect(invoke(Response.json({ svg: "<svg/>" })))
    .rejects.toMatchObject({ status: 502, code: "image_vectorization_response_invalid" });
  await expect(invoke(Response.json({}, { status: 503 })))
    .rejects.toMatchObject({ status: 503, code: "image_vectorization_http_error" });
  let cancelled = false;
  const stream = new ReadableStream<Uint8Array>({ start(controller) { controller.enqueue(new Uint8Array(8 * 1024 * 1024 + 1)); },
    cancel() { cancelled = true; } });
  await expect(invoke(new Response(stream))).rejects.toMatchObject({ status: 502, code: "image_vectorization_response_too_large" });
  expect(cancelled).toBe(true);
  expect(calls).toBe(4);
  await expect(vectorizeWithClaimedProvider({ claimedProvider: provider, requestInput: { ...request, model: "other" },
    fetch: async () => { throw new Error("model mismatch must fail before HTTP"); } })).rejects.toMatchObject({ status: 400, code: "model_mismatch" });
});
