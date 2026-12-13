export function traceFixture() {
  return {contractVersion:"larm.image-vectorization.v2",method:"trace",model:"vtracer",modelRevision:"1.0.0",
    svg:'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128"><circle cx="64" cy="64" r="20"/></svg>',
    image:{width:128,height:128,orientation:"exif-normalized"},truncated:false,usage:null,timings:{totalMs:5},
    execution:{backend:"vtracer",device:"CPU"},quality:{status:"unavailable",calibrated:false},transformations:[],
    diagnostics:{requestId:"a".repeat(32),inputSha256:"b".repeat(64),outputSvgSha256:"c".repeat(64),
      pipelineRevision:"test",sourceRevision:"d".repeat(40),engineRevision:"vtracer-1.0.0",finishReason:"complete",
      parameters:{mode:"spline",filterSpeckle:4,pathPrecision:2}}};
}
