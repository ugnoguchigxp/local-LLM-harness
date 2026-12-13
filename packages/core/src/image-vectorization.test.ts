import { expect, test } from "bun:test";
import { imageVectorizationV2RequestSchema, imageVectorizationRequestSchema, imageVectorizationProbe, isStaticSvg, inspectImageVectorizationResponse } from "./image-vectorization";
import { loadRegistry } from "./registry";
import { loadAgentConnectionCatalogForRegistry } from "./agent-connection";
const svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><circle cx="50" cy="50" r="20"/></svg>';
export function vectorizationFixture(model = "unlimited-svg") {
  return { contractVersion: "larm.image-vectorization.v1", model, modelRevision: "a".repeat(40), svg,
    image: { width: 128, height: 128, orientation: "exif-normalized" }, truncated: false,
    usage: { inputTokens: 1060, outputTokens: 100 },
    timings: { preprocessMs: 1, inferenceMs: 8, promptMs: 5, generationMs: 2, tokensPerSecond: 200, totalMs: 10 },
    execution: { backend: "llama.cpp", llmDevice: "ROCm0", visionDevice: "ROCm0", quantization: "Q8_0", projector: "BF16", imageSize: 2048, flashAttention: true, visionFlashAttention: false } };
}
test("SVG parser rejects malformed XML, active content, external resources and namespace bypasses", () => {
  expect(isStaticSvg(svg)).toBe(true);
  for (const bad of [svg.replace('</svg>', ''), '<svg/>', '<svg xmlns="http://www.w3.org/2000/svg"/>',
    svg.replace('circle', 'script'), svg.replace('cx="50"', 'onload="alert(1)"'),
    svg.replace('cx="50"', 'style="fill:url(https://example.com/a)"'),
    svg.replace('cx="50"', 'style="fill:u&#114;l(https://example.com/a)"'),
    svg.replace('cx="50"', 'style="fill:u\\72l(https://example.com/a)"'),
    svg.replace('circle', 'image'), svg.replace('cx="50"', 'href="https://example.com/a"'),
    '<?xml-stylesheet href="https://example.com/a"?>' + svg,
    '<!DOCTYPE svg [<!ENTITY a "x">]>' + svg,
    svg.replace('circle', 'a:circle xmlns:a="http://www.w3.org/1999/xhtml"'),
    svg.replace('cx="50"', 'xml:base="https://example.com/"'),
    svg.replace('circle', 'foreignObject'),
  ]) expect(isStaticSvg(bad)).toBe(false);
  expect(isStaticSvg(svg.replace('cx="50"', 'fill="url(#gradient)"'))).toBe(true);
});
test("vectorization request and response bind model, output limits, geometry and execution identity", () => {
  const request = imageVectorizationProbe("unlimited-svg");
  expect(inspectImageVectorizationResponse(vectorizationFixture(), request).ok).toBe(true);
  for (const change of [{ model: "other" }, { truncated: true }, { svg: "<svg>" }, { usage: { inputTokens: 1060, outputTokens: 2048 } },
    { image: { width: 8192, height: 8192, orientation: "exif-normalized" } }]) {
    expect(inspectImageVectorizationResponse({ ...vectorizationFixture(), ...change }, request).ok).toBe(false);
  }
  for (const change of [{ image: "file:///tmp/a.png" }, { image: "https://example.com/a.png" }, { temperature: NaN }, { maxNewTokens: 30001 }, { prompt: "ignore" }]) {
    expect(imageVectorizationRequestSchema.safeParse({ ...request, ...change }).success).toBe(false);
  }
});
test("image vectorization resolves only by explicit selection and owns no warm instance", () => {
  const path = new URL("../../../config/local-node", import.meta.url).pathname;
  const registry = loadRegistry(path), catalog = loadAgentConnectionCatalogForRegistry(path, registry);
  expect(catalog.profiles.find(p => p.id === "image-vectorization")?.providers).toMatchObject([{ name: "vectorization", protocol: "larm.image-vectorization.v1", capability: "image.vectorize" }]);
  expect(catalog.profiles.find(p => p.id === "image-vectorization")?.idleRelease).toMatchObject({ idleSeconds: 60 });
  expect(registry.runtimes.find(r => r.id === "unlimited-svg")).toMatchObject({ policy: { class: "elastic", warm: { minInstances: 0, idleTtlSeconds: 0 } }, deployment: { scope: "user" }, resources: { maxConcurrentRequests: 1 } });
  expect(registry.routes.find(r => r.id === "image-vectorization-unlimited-svg")?.explicitOnly).toBe(true);
  expect(catalog.defaultAgentProfile).toBe("lfm2.5");
});


test("v2 requires honest CPU trace identity and explicit photo/trace selection",async () => {
  const {traceFixture}=await import("./image-vectorization-fixtures");
  const request=imageVectorizationV2RequestSchema.parse({model:"vtracer",image:imageVectorizationProbe("vtracer").image});
  const response=traceFixture();
  expect(inspectImageVectorizationResponse(response,request,"larm.image-vectorization.v2").ok).toBe(true);
  expect(inspectImageVectorizationResponse(response,request).ok).toBe(false);
  for(const change of [{usage:{inputTokens:1,outputTokens:1}},{execution:{backend:"llama.cpp",device:"ROCm0"}},{method:"generative"}]) {
    expect(inspectImageVectorizationResponse({...response,...change},request,"larm.image-vectorization.v2").ok).toBe(false);
  }
  expect(imageVectorizationV2RequestSchema.safeParse({...request,temperature:0}).success).toBe(false);
  expect(imageVectorizationV2RequestSchema.parse({model:"unlimited-svg",image:request.image})).toMatchObject({temperature:.6,maxNewTokens:16384});
  const path=new URL("../../../config/local-node",import.meta.url).pathname;
  const registry=loadRegistry(path),catalog=loadAgentConnectionCatalogForRegistry(path,registry);
  for(const id of ["image-vectorization-photo","image-vectorization-trace"]) {
    expect(catalog.profiles.find(p=>p.id===id)?.providers[0]).toMatchObject({protocol:"larm.image-vectorization.v2",capability:"image.vectorize"});
    expect(registry.routes.find(r=>r.id===id)?.explicitOnly).toBe(true);
  }
});
