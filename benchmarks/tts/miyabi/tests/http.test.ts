import { expect, test } from "bun:test";
import { fetchSpeech, type Profile } from "../src/bench";
import baseline from "../profiles/miyabi-mf-pytorch-cpu.json";

const profile: Profile = {
  id: "mock", backend: "mock", device: "cpu", precision: "fp32", url: "http://mock/v1/audio/speech",
  model: "mock", responseFormat: "wav", nativeStreaming: false,
};

test("HTTP measurement rejects a missing body", async () => {
  const mock = (async () => new Response(null, { status: 200, headers: { "content-type": "audio/wav" } })) as unknown as typeof fetch;
  await expect(fetchSpeech(profile, "test", 1, 1_000, mock)).rejects.toThrow("response_body_missing");
});

test("Miyabi benchmark keeps the upstream model and sampling options on the wire", async () => {
  const mock = (async (_url: string, init: RequestInit) => {
    const payload = JSON.parse(String(init.body));
    expect(payload.model).toBe("irodori-tts");
    expect(payload.irodori).toEqual(baseline.upstreamOptions);
    expect(payload.irodori.num_steps).toBe(4);
    expect(payload).not.toHaveProperty("upstreamOptions");
    return new Response(new Uint8Array(48));
  }) as unknown as typeof fetch;
  expect(baseline.id).toBe("miyabi-mf-pytorch-cpu");
  await fetchSpeech(baseline as Profile, "テスト", 42, 1_000, mock);
});

test("HTTP measurement records bytes and measurement points", async () => {
  const body = new Uint8Array(48);
  const mock = (async () => new Response(body, { status: 200, headers: { "content-type": "audio/wav" } })) as unknown as typeof fetch;
  const result = await fetchSpeech(profile, "test", 1, 1_000, mock);
  expect(result.status).toBe(200);
  expect(result.bytes.length).toBe(48);
  expect(result.firstAudioReadyMs).toBeGreaterThanOrEqual(result.firstResponseByteMs);
  expect(result.generationCompleteMs).toBeGreaterThanOrEqual(result.firstAudioReadyMs);
});
