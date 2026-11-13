import { expect, test } from "bun:test";
import { imageModelConfigSchema } from "./image-model-config";
import config from "../../../config/local-node/image-models.json";
import { mediaPolicySchema } from "./media-policy";
import { readFileSync } from "node:fs";
import { parse } from "yaml";

test("primary, catalog and worker definitions agree on the selectable models", () => {
  const models = imageModelConfigSchema.parse(config);
  const policy = mediaPolicySchema.parse(parse(readFileSync(new URL("../../../config/local-node/runtime-variants.yaml", import.meta.url), "utf8")));
  expect(models.defaultModel).toBe("minimax-h3-image");
  expect(policy.variants.image.defaultModel).toBe(models.defaultModel);
  expect(Object.keys(models.models).sort()).toEqual(policy.variants.image.models?.sort() ?? []);
  expect(models.models[models.defaultModel]?.backend).toBe("sdcpp-cli");
  expect(models.models["qwen-image-2.1-turbo"]?.backend).toBe("sdcpp-http");
});

test("a missing primary or unpinned revision cannot become a valid image configuration", () => {
  const missing = structuredClone(config);
  delete (missing.models as Record<string, unknown>)[missing.defaultModel];
  expect(imageModelConfigSchema.safeParse(missing).success).toBe(false);
  const unpinned = structuredClone(config);
  unpinned.models["minimax-h3-image"].modelRevision = "main";
  expect(imageModelConfigSchema.safeParse(unpinned).success).toBe(false);
  const primaryOnly = structuredClone(config);
  delete (primaryOnly.models as Record<string, unknown>)["qwen-image-2.1-turbo"];
  expect(imageModelConfigSchema.safeParse(primaryOnly).success).toBe(true);
});
