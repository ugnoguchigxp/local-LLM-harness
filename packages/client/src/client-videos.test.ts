import { expect, test } from "bun:test";
import { ClientVideos } from "./client-videos";

test("video subscriptions use a long deadline and reconnect to the same job", async () => {
  const id = `video_${"a".repeat(32)}`;
  const calls: Array<{ path: string; method?: string; timeoutMs?: number }> = [];
  const running = "event: running\ndata: {\"state\":\"generating\"}\n\n";
  const completed = "event: completed\ndata: {\"state\":\"completed\"}\n\n";
  const client = new ClientVideos(async (path, init, timeoutMs) => {
    calls.push({ path, method: init?.method, timeoutMs });
    return new Response(calls.length > 1 ? running + completed : running + "event: partial", {
      headers: { "content-type": "text/event-stream" },
    });
  });
  expect(await (await client.events(id)).text()).toBe(running + completed);
  expect(calls).toHaveLength(2);
  for (const call of calls) {
    expect(call.path).toBe(`/v1/videos/generations/${id}/events`);
    expect(call.timeoutMs).toBeGreaterThan(9 * 60_000);
    expect(call.method).toBeUndefined();
  }
});
