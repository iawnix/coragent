import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, writeFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { requestResolver, closePluginResolver } from '../../apps/agent/resources/plugin-resolver.mjs';

test('resolver reuses a process, refreshes request environment and reaps it on timeout/close', async t=>{
  const directory=await mkdtemp(join(tmpdir(),'resolver-'));
  const saved={...process.env};
  t.after(async()=>{await closePluginResolver();Object.keys(process.env).forEach(k=>{if(!(k in saved)) delete process.env[k];});Object.assign(process.env,saved);await rm(directory,{recursive:true,force:true});});
  const executable=join(directory,'resolver.cjs');
  await writeFile(executable,`#!${process.execPath}\nconst {createInterface}=require('node:readline');
    createInterface({input:process.stdin}).on('line',line=>{const r=JSON.parse(line);if(r.hang)return;process.stdout.write(JSON.stringify({id:r._id,result:{pid:process.pid,value:r._environment.FIXTURE_RESOLVER_VALUE}})+'\\n');});`,{mode:0o700});
  process.env.CORAGENT_PYTHON=executable;
  process.env.FIXTURE_RESOLVER_VALUE='first';
  const first=await requestResolver({});
  process.env.FIXTURE_RESOLVER_VALUE='rotated';
  const second=await requestResolver({});
  assert.equal(first.pid,second.pid); assert.equal(second.value,'rotated');
  process.env.CORAGENT_PLUGIN_RESOLVER_TIMEOUT_MS='50';
  await assert.rejects(requestResolver({hang:true}),/timed out/);
  process.env.CORAGENT_PLUGIN_RESOLVER_TIMEOUT_MS='30000';
  const restarted=await requestResolver({}); assert.notEqual(restarted.pid,first.pid);
  await closePluginResolver();
  assert.throws(()=>process.kill(first.pid,0),{code:'ESRCH'});
  assert.throws(()=>process.kill(restarted.pid,0),{code:'ESRCH'});
});

test('resolver verify strips host secrets, rejects empty errors and invalid policy asynchronously', async t=>{
  const directory=await mkdtemp(join(tmpdir(),'resolver-sec-'));
  const saved={...process.env};
  t.after(async()=>{await closePluginResolver();Object.keys(process.env).forEach(k=>{if(!(k in saved)) delete process.env[k];});Object.assign(process.env,saved);await rm(directory,{recursive:true,force:true});});
  const executable=join(directory,'resolver.cjs');
  await writeFile(executable,`#!${process.execPath}\nconst {createInterface}=require('node:readline');
    createInterface({input:process.stdin}).on('line',line=>{
      const r=JSON.parse(line);
      if (r.emptyError) process.stdout.write(JSON.stringify({id:r._id,error:''})+'\\n');
      else process.stdout.write(JSON.stringify({id:r._id,result:{keys:Object.keys(r._environment)}})+'\\n');
    });`,{mode:0o700});
  process.env.CORAGENT_PYTHON=executable;
  process.env.OPENAI_API_KEY='sk-secret-value';
  process.env.CORAGENT_PLUGIN_VERIFY_TTL_MS='5000';
  const res=await requestResolver({action:'verify',root:directory});
  assert.deepEqual(res.keys,['CORAGENT_PLUGIN_VERIFY_TTL_MS']);
  await assert.rejects(requestResolver({emptyError:true}),/Plugin resolver failed/);
  process.env.CORAGENT_PLUGIN_VERIFY_TTL_MS='   ';
  const rejected=requestResolver({action:'verify',root:directory});
  assert.equal(typeof rejected?.then,'function');
  await assert.rejects(rejected,/CORAGENT_PLUGIN_VERIFY_TTL_MS/);
});
