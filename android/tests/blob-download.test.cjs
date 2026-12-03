const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(require('node:path').join(__dirname,'../assets/blob-download.js'),'utf8');

async function scenario({href='blob:https://mirror.chatshare.tv/proof',filename='proof.txt',mime='text/plain',size=26,ok=true,sourceSame=true,install=true}={}) {
  const messages=[];let clicks=0,reads=0,listener;
  class Anchor { click(){clicks++;} }
  class Reader { readAsDataURL(){this.result='data:text/plain;base64,UFJPT0Y=';this.onload();} }
  const window={addEventListener:(type,fn)=>listener=fn};
  const context={window,HTMLAnchorElement:Anchor,FileReader:Reader,fetch:async()=>{reads++;return {ok,blob:async()=>({size,type:mime})}},JSON,Error,String};
  vm.runInNewContext(source,context);
  if(install)listener({source:sourceSame?null:window,data:'chatshare-download-port',ports:[{postMessage:m=>messages.push(JSON.parse(m)),close(){}}]});
  const anchor=new Anchor();anchor.href=href;anchor.download=filename;anchor.click();
  await new Promise(r=>setImmediate(r));
  return {messages,clicks,reads};
}
(async()=>{
  let result=await scenario();assert.equal(result.clicks,0);assert.equal(result.messages[0].filename,'proof.txt');assert.equal(result.messages[0].data,'UFJPT0Y=');
  result=await scenario({href:'https://mirror.chatshare.tv/file'});assert.equal(result.clicks,1);assert.equal(result.reads,0);
  result=await scenario({sourceSame:false});assert.equal(result.clicks,1);assert.equal(result.reads,0);
  result=await scenario({install:false});assert.equal(result.clicks,1);
  result=await scenario({size:32*1024*1024+1});assert.equal(result.messages[0].error,'too_large');
  result=await scenario({ok:false});assert.equal(result.messages[0].error,'blob_read');
  result=await scenario({filename:''});assert.equal(result.clicks,1);
  result=await scenario({filename:'proof.HTML'});assert.equal(result.messages[0].filename,'proof.HTML');assert.equal(result.messages[0].mime,'text/html');assert.equal(result.messages[0].data,'UFJPT0Y=');
  result=await scenario({filename:'proof.html.txt'});assert.equal(result.messages[0].mime,'text/plain');
  result=await scenario({filename:'proof.html',mime:'application/octet-stream'});assert.equal(result.messages[0].mime,'application/octet-stream');
  console.log('Blob download: 10 scenarios passed');
})().catch(e=>{console.error(e);process.exitCode=1});
