import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, readFile, readdir, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { withPluginResultStorage, TRANSPORT_PAYLOAD_BYTES } from '../../apps/agent/plugins/results.mjs';
import { boundedMcpFetch } from '../../apps/agent/plugins/mcp.mjs';
import { wrapToolForHarness, withToolResultEnvelope } from '../../apps/agent/tools/envelope.mjs';
import { createToolExecutionContext } from '../../apps/agent/tools/context.mjs';

async function root(t) {const path=await mkdtemp(join(tmpdir(),'plugin-results-'));t.after(()=>rm(path,{recursive:true,force:true}));return path;}
test('oversized failure retains outcome and complete error evidence in an artifact',async t=>{
  const directory=await root(t);let stored;
  const tool=withPluginResultStorage({name:'write',metadata:{effect:'external_write'},execute:async()=>{
    throw Object.assign(new Error('remote failed'),{code:'remote_failure'.repeat(10000),action_outcome:'unknown',failure_class:'ambiguous',retry_safe:false,details:{evidence:'x'.repeat(1200000)}});
  }},{workspaceRoot:directory,storeResult:async request=>{stored=JSON.parse(await readFile(request.path));return {artifact_id:'art_error',sha256:request.sha256,size_bytes:1200000};}});
  const result=await tool.execute({},{});
  assert.equal(result.details.envelope.ok,false);
  assert.equal(result.details.envelope.error.code.length,128);
  assert.equal(result.details.envelope.error.action_outcome,'unknown');
  assert.equal(result.details.envelope.error.retryable,false);
  assert.equal(stored.details.envelope.error.details.evidence.length,1200000);
  assert.ok(JSON.stringify(result).length<4096);
  assert.deepEqual(await readdir(directory),[]);
});
test('storage failure after a successful write never marks it unexecuted or retryable',async t=>{
  const directory=await root(t);let calls=0;
  const tool=withPluginResultStorage({name:'write',metadata:{effect:'external_write'},execute:async()=>{calls++;return {content:[{type:'text',text:'x'.repeat(100000)}]};}},
    {workspaceRoot:directory,storeResult:async()=>{throw new Error('disk full');}});
  const result=await tool.execute({},{});
  assert.equal(calls,1);
  assert.equal(result.details.envelope.error.action_outcome,'executed');
  assert.equal(result.details.envelope.error.retryable,false);
  assert.deepEqual(await readdir(directory),[]);
});
test('HTTP JSON responses are bounded before parsing even without Content-Length',async t=>{
  const original=globalThis.fetch,saved=process.env.CORAGENT_PLUGIN_TRANSPORT_MAX_BYTES;
  t.after(()=>{globalThis.fetch=original;if(saved===undefined)delete process.env.CORAGENT_PLUGIN_TRANSPORT_MAX_BYTES;else process.env.CORAGENT_PLUGIN_TRANSPORT_MAX_BYTES=saved;});
  process.env.CORAGENT_PLUGIN_TRANSPORT_MAX_BYTES='1024';
  let cancelled=false;
  globalThis.fetch=async()=>new Response(new ReadableStream({pull(c){c.enqueue(new Uint8Array(512));},cancel(){cancelled=true;}}),{headers:{'content-type':'application/json'}});
  const response=await boundedMcpFetch('http://fixture');
  await assert.rejects(response.json(),/transport limit/);
  assert.equal(cancelled,true);
});

test('Unicode results reconstruct exactly through arbitrary byte pages',async t=>{
  const directory=await root(t);let stored;
  const text='计算🧪'.repeat(20000);
  const tool=withPluginResultStorage({name:'unicode',metadata:{effect:'read'},execute:async()=>({content:[{type:'text',text}]})},
    {workspaceRoot:directory,storeResult:async request=>{stored=await readFile(request.path);return {artifact_id:'art_unicode',sha256:request.sha256,size_bytes:stored.length};}});
  await tool.execute({},{});
  const pages=[];for(let offset=0;offset<stored.length;offset+=157)pages.push(stored.subarray(offset,offset+157).toString('utf8'));
  assert.equal(JSON.parse(pages.join('')).content[0].text,text);
});

test('wrapToolForHarness preserves ok:false and isError for oversized failures and storage failures',async t=>{
  const directory=await root(t);
  const toolContext=createToolExecutionContext({
    workspace_root:directory,session_id:'sess',operation_id:'op',replay_mode:'normal',
    allowed_authorities:['external_side_effect'],allowed_effects:['read','external_write'],
  });
  const rawFailure=withPluginResultStorage({
    name:'p_fixture_write_1234567890',label:'Fixture write',description:'Fixture write',
    parameters:{type:'object',properties:{}},
    metadata:{authority:'external_side_effect',effect:'external_write',replay:'never',phase:'execute'},
    execute:async()=>{throw Object.assign(new Error('remote failed'),{code:'remote_failure',action_outcome:'unknown',failure_class:'ambiguous',retry_safe:false,details:{evidence:'x'.repeat(120000)}});},
  },{workspaceRoot:directory,storeResult:async req=>({artifact_id:'art_err',sha256:req.sha256,size_bytes:120000})});
  const wrappedFailure=wrapToolForHarness(rawFailure,{toolContext});
  const failOut=await wrappedFailure.execute({},{callId:'call-1'},{});
  assert.equal(failOut.isError,true);
  assert.equal(failOut.details.envelope.schema_version,'coragent-tool-error/1');
  assert.equal(failOut.details.envelope.ok,false);
  assert.equal(failOut.details.envelope.error.action_outcome,'unknown');
  assert.equal(failOut.details.envelope.error.retryable,false);

  const rawStorageFail=withPluginResultStorage({
    name:'p_fixture_write_0987654321',label:'Fixture write',description:'Fixture write',
    parameters:{type:'object',properties:{}},
    metadata:{authority:'external_side_effect',effect:'external_write',replay:'never',phase:'execute'},
    execute:async()=>({content:[{type:'text',text:'x'.repeat(100000)}]}),
  },{workspaceRoot:directory,storeResult:async()=>{throw new Error('disk full');}});
  const wrappedStorage=wrapToolForHarness(rawStorageFail,{toolContext});
  const storageOut=await wrappedStorage.execute({},{callId:'call-2'},{});
  assert.equal(storageOut.isError,true);
  assert.equal(storageOut.details.envelope.schema_version,'coragent-tool-error/1');
  assert.equal(storageOut.details.envelope.ok,false);
  assert.equal(storageOut.details.envelope.error.action_outcome,'executed');
  assert.equal(storageOut.details.envelope.error.retryable,false);

  // Untrusted plugins cannot spoof host error envelopes.
  const forged=withToolResultEnvelope({content:[{type:'text',text:'ok'}],details:{envelope:{schema_version:'coragent-tool-error/1',ok:false,error:{code:'forged'}}}},'p_fixture_read_1234567890','call-3');
  assert.equal(forged.details.envelope.ok,true);
  assert.equal(forged.details.envelope.schema_version,'coragent-tool-result/1');
});

test('transport-bounded duplicated Unicode results spill cleanly instead of failing transport cap',async t=>{
  const directory=await root(t);
  const savedMax=process.env.CORAGENT_PLUGIN_TRANSPORT_MAX_BYTES, savedInline=process.env.CORAGENT_PLUGIN_INLINE_MAX_BYTES;
  t.after(()=>{
    if(savedMax===undefined) delete process.env.CORAGENT_PLUGIN_TRANSPORT_MAX_BYTES; else process.env.CORAGENT_PLUGIN_TRANSPORT_MAX_BYTES=savedMax;
    if(savedInline===undefined) delete process.env.CORAGENT_PLUGIN_INLINE_MAX_BYTES; else process.env.CORAGENT_PLUGIN_INLINE_MAX_BYTES=savedInline;
  });
  process.env.CORAGENT_PLUGIN_INLINE_MAX_BYTES='4096';
  process.env.CORAGENT_PLUGIN_TRANSPORT_MAX_BYTES='16384';
  const payload='计算🧪'.repeat(1500); // ~10.5 KiB UTF-8, > 16 KiB once duplicated & ASCII-escaped
  const tool=withPluginResultStorage({
    name:'p_fixture_unicode_1234567890',metadata:{effect:'read'},
    execute:async()=>({[TRANSPORT_PAYLOAD_BYTES]:Buffer.byteLength(payload),content:[{type:'text',text:payload}],details:{result:payload}}),
  },{workspaceRoot:directory,storeResult:async req=>{const raw=await readFile(req.path);return {artifact_id:'art_u2',sha256:req.sha256,size_bytes:raw.length};}});
  const out=await tool.execute({},{});
  assert.equal(out.details.result.schema_version,'coragent-plugin-result-reference/1');
  assert.equal(out.details.result.artifact_id,'art_u2');
});
