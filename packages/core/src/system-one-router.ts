import { z } from "zod";

export const ROUTER_MODEL = "eumenes-router-v1";
export const routerCriterionIdSchema = z.string().min(1).max(96).regex(/^[A-Za-z0-9.:_-]+$/);
const characters = (max: number) => z.string().refine(value => Array.from(value).length <= max, `at most ${max} characters`);
export const routerStateSchema = z.object({
  text: characters(2000).refine(value => value.trim().length > 0),
  previous_agent: characters(1000).optional(),
  previous_user: characters(1000).optional(),
}).strict();

const extractPropertySchema = z.object({
  type: z.enum(["string", "number", "boolean"]),
  description: z.string().max(4096).optional(),
  enum: z.array(z.string()).min(1).max(128).optional(),
}).strict().superRefine((property, ctx) => {
  if (property.enum && (property.type !== "string" || new Set(property.enum).size !== property.enum.length)) {
    ctx.addIssue({ code: "custom", message: "enum requires distinct string values" });
  }
});
export const routerExtractSchema = z.object({
  type: z.literal("object"),
  required: z.array(z.string()).max(64).optional(),
  properties: z.record(z.string().min(1).max(96), extractPropertySchema)
    .refine(value => Object.keys(value).length >= 1 && Object.keys(value).length <= 64),
}).strict().superRefine((schema, ctx) => {
  if (schema.required && (new Set(schema.required).size !== schema.required.length
    || schema.required.some(key => !Object.hasOwn(schema.properties, key)))) {
    ctx.addIssue({ code: "custom", message: "required must name distinct properties" });
  }
});

export const routerCriteriaSchema = z.record(routerCriterionIdSchema, characters(300).refine(value => value.trim().length > 0))
  .refine(value => Object.keys(value).length >= 1 && Object.keys(value).length <= 128, "one to 128 criteria required");

export function isRouterModel(model: unknown): boolean { return model === ROUTER_MODEL; }
