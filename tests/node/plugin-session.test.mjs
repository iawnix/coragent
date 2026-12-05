import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, rm, writeFile, readFile, chmod } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { bindRuntimeSurface } from '../../apps/agent/plugins/session.mjs';

const runtime = () => ({ tools: [{name:'inspect',description:'Inspect',parameters:{type:'object',properties:{}},metadata:{effect:'read'}}],
  extensions:[{name:'context',sections:[{key:'guide'}]}], diagnostics:[] });
async function directory(t) {
  const root = await mkdtemp(join(tmpdir(), 'plugin-session-'));
  t.after(() => rm(root, {recursive:true,force:true}));
  return root;
}

test('session surface is stable across key ordering and concurrent publication', async t => {
  const root = await directory(t);
  await Promise.all(Array.from({length:4}, () => bindRuntimeSurface(root, 'revision', runtime())));
  await writeFile(join(root, 'session.sqlite'), '');
  const restored = runtime();
  restored.tools[0].parameters = {properties:{},type:'object'};
  restored.tools[0].execute = () => {};
  await bindRuntimeSurface(root, 'revision', restored);
  const record = JSON.parse(await readFile(join(root, 'extension-capabilities.json'), 'utf8'));
  assert.equal(record.binding_digest, 'revision');
  assert.equal(record.tools.length, 1);
});

for (const change of ['revision','schema','effect','section','unavailable','missing-tool','skill']) {
  test(`session refuses changed capability: ${change}`, async t => {
    const root = await directory(t);
    await bindRuntimeSurface(root, 'revision', runtime());
    const changed = runtime();
    if (change === 'schema') changed.tools[0].parameters.required = ['new'];
    if (change === 'effect') changed.tools[0].metadata.effect = 'external_write';
    if (change === 'section') changed.extensions[0].sections = [];
    if (change === 'unavailable') changed.diagnostics.push({id:'offline'});
    if (change === 'missing-tool') changed.tools = [];
    if (change === 'skill') changed.skills = [{name:'added',digest:'new'}];
    await assert.rejects(bindRuntimeSurface(root, change === 'revision' ? 'new' : 'revision', changed), {code:'session_extensions_unavailable'});
  });
}

test('missing and corrupt sidecars never silently initialize an existing database', async t => {
  const root = await directory(t);
  await writeFile(join(root, 'session.sqlite'), '');
  await assert.rejects(bindRuntimeSurface(root, 'revision', runtime()), {code:'session_extensions_unavailable'});
  const path = join(root, 'extension-capabilities.json');
  await writeFile(path, '{', {mode:0o600});
  await assert.rejects(bindRuntimeSurface(root, 'revision', runtime()), {code:'session_extensions_unavailable'});
  await chmod(path, 0o644);
  await assert.rejects(bindRuntimeSurface(root, 'revision', runtime()), /private regular file/);
});
