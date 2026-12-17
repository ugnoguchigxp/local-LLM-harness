import { expect, test } from "bun:test";
import { join } from "node:path";
import { loadCorpus, type CorpusItem } from "../src/lib";

type Initialism = CorpusItem & {
  keyword: string;
  keyword_reading: string;
  token_id: number;
  split: "train" | "valid" | "test";
  teacher_voices?: string[];
};

const letterNames = "エー ビー シー ディー イー エフ ジー エイチ アイ ジェー ケー エル エム エヌ オー ピー キュー アール エス ティー ユー ブイ ダブリュー エックス ワイ ゼット".split(" ");

test("Miyabi initialisms use consistent letter names and separate teacher and evaluation sentences", async () => {
  const read = async (name: string) =>
    await loadCorpus(join(import.meta.dir, "../corpus", `ja-initialisms-${name}.jsonl`)) as Initialism[];
  const train = await read("train");
  const evaluation = await read("eval");
  const rows = [...train, ...evaluation];
  expect(new Set(rows.map(r => r.id)).size).toBe(rows.length);
  expect(new Set(rows.map(r => r.display_text)).size).toBe(rows.length);
  expect(new Set(rows.map(r => r.spoken_text)).size).toBe(rows.length);
  const ids = new Map(train.map(r => [r.keyword, r.token_id]));
  expect(ids.size).toBe(100);
  expect(new Set(ids.values()).size).toBe(100);
  expect(ids.get("CVE")).toBe(57848);
  for (const r of rows) {
    expect(r.keyword).toMatch(/^[A-Z]{2,}$/);
    expect(ids.get(r.keyword)).toBe(r.token_id);
    const reading = Array.from(r.keyword, c => letterNames[c.charCodeAt(0) - 65]).join("");
    expect(r.keyword_reading).toBe(reading);
    expect(r.display_text.match(/[A-Za-z]+/g)).toEqual([r.keyword]);
    const spoken = r.category === "cve-followup" ? "シー・ブイ・イー" : reading;
    expect(r.spoken_text).toBe(r.display_text.replace(r.keyword, spoken));
    expect(r.expected_reading).toContain(reading);
  }
  const words = [...ids.keys()].sort();
  for (const r of train) {
    expect(r.split).toBe("train");
    const voices = r.teacher_voices ?? [];
    expect(voices.length).toBeGreaterThan(0);
    expect(new Set(voices).size).toBe(voices.length);
    for (const voice of voices) expect(["lady", "dandy"]).toContain(voice);
  }
  for (const voice of ["lady", "dandy"]) {
    const seen = new Set(train.filter(r => r.teacher_voices?.includes(voice)).map(r => r.keyword));
    expect([...seen].sort()).toEqual(words);
  }
  for (const r of evaluation) {
    expect(r.teacher_voices).toBeUndefined();
    expect(r.split).toBe(r.category === "template" ? "valid" : "test");
  }
  for (const category of ["template", "practical"]) {
    expect(evaluation.filter(r => r.category === category).map(r => r.keyword).sort()).toEqual(words);
  }
  for (const category of ["cve", "cve-followup"]) {
    const cve = evaluation.filter(r => r.category === category);
    expect(cve).toHaveLength(8);
    expect(cve.every(r => r.keyword_reading === "シーブイイー")).toBe(true);
  }
});
