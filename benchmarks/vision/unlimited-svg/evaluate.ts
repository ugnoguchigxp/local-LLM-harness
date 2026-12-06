/** Bounded, sequential comparison. Evidence stays outside the source repository. */
import { parseArgs } from "node:util";
import { createHash } from "node:crypto";
import { mkdir, writeFile } from "node:fs/promises";
import { resolve, relative } from "node:path";
import { LarmClient, type ImageVectorizationAgentProvider } from "../../../packages/client/src/index";
import type { AgentProfileSelectorId } from "../../../packages/core/src/index";

const { values } = parseArgs({ options: {
  image: { type:"string" }, output:{type:"string"}, base:{type:"string",default:"http://127.0.0.1:9810"},
  matrix:{type:"boolean",default:false},
} });
if (!values.image || !values.output) throw new Error("--image PNG/JPEG/WebP --output EXTERNAL_DIRECTORY [--matrix]");
const output=resolve(values.output),repo=resolve(import.meta.dir,"../../..");
const rel=relative(repo,output);
if (!rel.startsWith("../")) throw new Error("evidence must be outside the source repository");
const file=Bun.file(values.image),bytes=await file.bytes();
const mime=/\.png$/i.test(values.image)?"png":/\.jpe?g$/i.test(values.image)?"jpeg":/\.webp$/i.test(values.image)?"webp":null;
if(!mime || bytes.length>4*1024**2) throw new Error("bounded PNG/JPEG/WebP required");
const image=`data:image/${mime};base64,${Buffer.from(bytes).toString("base64")}`;
const inputSha256=createHash("sha256").update(bytes).digest("hex");
await mkdir(output,{recursive:true,mode:0o700});
const client=new LarmClient({baseUrl:values.base,apiToken:process.env.LARM_API_TOKEN,timeoutMs:305000});
const cases: {profile:AgentProfileSelectorId;maxNewTokens?:number;temperature?:number;label:string}[] = [
  {profile:"imageVectorization",maxNewTokens:8192,temperature:0,label:"structured-8192-t0"},
  {profile:"imageVectorizationTrace",label:"trace"},
  {profile:"imageVectorizationPhoto",maxNewTokens:16384,temperature:.6,label:"photo-16384-t06"},
];
if(values.matrix) cases.splice(2,0,{profile:"imageVectorizationPhoto",maxNewTokens:16384,temperature:0,label:"photo-16384-t0"});
const records:unknown[]=[];
for(const item of cases) {
  let id:string|undefined;
  try {
    const created=await client.createAgentConnection({profile:item.profile,audience:"same-host",providers:["vectorization"],
      ttlSeconds:600,allowFallback:false,deploymentPolicy:"existing-only",client:"svg-quality-comparison"});
    id=created.id;
    const ready=await client.waitForAgentConnection(created,{timeoutMs:120000,pollIntervalMs:500});
    const claim=await client.claimAgentConnection(ready.id);
    const provider=claim.providers.find((p):p is ImageVectorizationAgentProvider=>p.apiStyle==="larm-image-vectorization");
    if(!provider) throw new Error("missing vectorization Provider");
    const started=performance.now();
    const result=provider.protocol==="larm.image-vectorization.v1"
      ? await client.vectorize(provider,{model:provider.model,image,maxNewTokens:item.maxNewTokens!,temperature:item.temperature!})
      : await client.vectorizeV2(provider,provider.model==="vtracer"?{model:"vtracer",image}
        :{model:"unlimited-svg",image,maxNewTokens:item.maxNewTokens!,temperature:item.temperature!});
    await writeFile(`${output}/${item.label}.json`,JSON.stringify(result,null,2),{mode:0o600});
    await writeFile(`${output}/${item.label}.svg`,result.svg,{mode:0o600});
    records.push({case:item,inputSha256,model:result.model,modelRevision:result.modelRevision,elapsedMs:performance.now()-started,
      svgBytes:Buffer.byteLength(result.svg),usage:result.usage,...(result.contractVersion.endsWith("v2")?{quality:(result as any).quality}:{}),status:"complete"});
  } catch(error) {
    const code=(error as any).code??"comparison_failed";
    records.push({case:item,inputSha256,status:"failed",code});
    // Escalation is explicit, bounded to the same failed sampling condition, and still subject to 240 s.
    if(values.matrix && code==="generation_truncated" && item.maxNewTokens===16384) {
      cases.push({...item,maxNewTokens:30000,label:item.label.replace("16384","30000")});
    }
  } finally {
    if(id) await client.releaseAgentConnection(id);
  }
  await writeFile(`${output}/comparison.json`,JSON.stringify(records,null,2),{mode:0o600});
}
console.log(JSON.stringify(records,null,2));
if(records.some((r:any)=>r.status==="failed")) process.exitCode=1;
