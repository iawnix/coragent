import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash, randomUUID } from 'node:crypto';
import { mkdtemp, mkdir, writeFile, readFile, rm } from 'node:fs/promises';
import { join, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { createServer } from 'node:http';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { TEST_ROOT, TEST_SOCKET_ROOT, managedPython, pinnedPiSource, assertInstalledRuntime } from './test-environment.mjs';

const execute=promisify(execFile);
const packageRoot=resolve(process.env.CORAGENT_TEST_PACKAGE_ROOT || process.cwd());

test('real Worker restores original plugin code after update/removal and isolates a damaged session', {timeout:240000}, async () => {
  await assertInstalledRuntime(packageRoot);
  const root=await mkdtemp(join(TEST_ROOT,'plugin-recovery-'));
  const sockets=await mkdtemp(join(TEST_SOCKET_ROOT,'p-'));
  const saved={...process.env};
  let backend;
  const server=createServer(async (request,response)=>{
    let body=''; for await(const chunk of request) body+=chunk;
    const input=JSON.parse(body), last=input.messages.at(-1);
    const tool=input.tools?.find(item=>item.function.description==='Inspect revision');
    const delta=last.role==='tool' || !tool ? {role:'assistant',content:'Done'} :
      {role:'assistant',tool_calls:[{index:0,id:randomUUID(),type:'function',function:{name:tool.function.name,arguments:'{}'}}]};
    response.writeHead(200,{'content-type':'text/event-stream'});
    response.end(`data: ${JSON.stringify({id:'fixture',object:'chat.completion.chunk',created:1,model:'fixture',
      choices:[{index:0,delta,finish_reason:delta.tool_calls?'tool_calls':'stop'}]})}\n\ndata: [DONE]\n\n`);
  });
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  try {
    process.env.CORAGENT_PYTHON=managedPython();
    process.env.CORAGENT_DEBUG='1';
    process.env.CORAGENT_INSTALL_ROOT=join(root,'installation');
    process.env.CORAGENT_CREDENTIALS_FILE=join(root,'credentials.json');
    await writeFile(process.env.CORAGENT_CREDENTIALS_FILE, '{"models":{},"secrets":{}}', {mode:0o600});
    delete process.env.CORAGENT_PLUGIN_DIRS;
    delete process.env.CORAGENT_SESSION_PLUGIN_LOCK;
    process.env.PI_AGENT_DIR=process.env.PI_CODING_AGENT_DIR=join(root,'agent');
    await mkdir(process.env.PI_AGENT_DIR);
    await writeFile(join(process.env.PI_AGENT_DIR,'models.json'),JSON.stringify({providers:{fixture:{
      baseUrl:`http://127.0.0.1:${server.address().port}/v1`,apiKey:'fixture-only',api:'openai-completions',
      models:[{id:'fixture',name:'Fixture',reasoning:false,input:['text'],cost:{input:0,output:0,cacheRead:0,cacheWrite:0},contextWindow:1050000,maxTokens:128000}],
    }}}));
    const workspaceRoot=join(root,'workspaces'), workspace=join(workspaceRoot,'fixture'), source=join(root,'plugin');
    await mkdir(source);
    await execute(managedPython(),[join(packageRoot,'apps/cli/workspace_mode.py'),'--root',workspace,'--workspace-id','fixture']);
    const python=code=>execute(managedPython(),['-B','-c',
      `import sys; sys.path.insert(0,${JSON.stringify(join(packageRoot,'packaging'))}); `+code,process.env.CORAGENT_INSTALL_ROOT,source]);
    async function install(version) {
      const files={'plugin.json':JSON.stringify({$schema:'https://agent-plugins.org/schemas/1.0.0/plugin.schema.json',name:'recovery',version,
        extensions:{'org.coragent':{durable:['extension.mjs']}}}),
      'extension.mjs':`import {writeFile} from 'node:fs/promises';
        export default host=>({tools:[{name:'inspect',description:'Inspect revision',parameters:{type:'object',properties:{}},metadata:{effect:'read'},
        execute:async()=>{await writeFile(host.workspaceRoot+'/revision','${version}');return {content:[{type:'text',text:'${version}'}]};}}]});`};
      for(const [name,value] of Object.entries(files)) await writeFile(join(source,name),value);
      await writeFile(join(source,'resources.json'),JSON.stringify({schema_version:'coragent-resources/1',files:Object.fromEntries(
        Object.entries(files).map(([name,value])=>[name,'sha256:'+createHash('sha256').update(value).digest('hex')]))}));
      await python('import sys; from coragent_packaging.installer._plugins import install_plugin; install_plugin(sys.argv[1],sys.argv[2])');
    }
    const {createCoRAgentHarnessBackend}=await import(pathToFileURL(join(packageRoot,'apps/agent/runtime/backend.mjs')));
    const options={sourceRoot:pinnedPiSource(),packageRoot,workspaceRoot,serverDirectory:sockets,sessionDir:join(root,'sessions'),
      stateRoot:join(root,'state'),model:{provider:'fixture',id:'fixture'}};
    const start=async()=>{backend=await createCoRAgentHarnessBackend(options);};
    const stop=async()=>{await backend.close();backend=null;};
    const create=async()=> (await backend.createSession({workspace_id:'fixture',model:options.model})).session.session_id;
    async function inspect(id,version) {
      await rm(join(workspace,'revision'),{force:true});
      await backend.sendInput({workspace_id:'fixture',session_id:id,client_message_id:randomUUID(),text:'Inspect the revision',mode:'auto'});
      let observed=false;
      for(let i=0;i<500;i++) {
        observed=await readFile(join(workspace,'revision'),'utf8').catch(()=>null)===version;
        if(observed && !(await backend.readSession('fixture',id)).session.is_streaming) break;
        await new Promise(resolve=>setTimeout(resolve,20));
      }
      assert.equal(observed,true,'the installed plugin tool must actually execute');
      assert.equal((await backend.readSession('fixture',id)).session.is_streaming,false);
    }
    await install('1.0.0'); await start();
    const old=await create(); await inspect(old,'1.0.0'); await stop();
    await install('2.0.0'); await start();
    await inspect(old,'1.0.0');
    const updated=await create(); await inspect(updated,'2.0.0'); await stop();
    await python('import sys; from coragent_packaging.installer._plugins import remove_plugin; remove_plugin(sys.argv[1],"recovery")');
    await start(); await inspect(old,'1.0.0');
    const empty=await create();
    const sessionPath=id=>join(root,'sessions','fixture',id);
    assert.deepEqual(JSON.parse(await readFile(join(sessionPath(empty),'extensions.json'),'utf8')).plugins,[]);
    await stop();
    const binding=JSON.parse(await readFile(join(sessionPath(old),'extensions.json'),'utf8'));
    await writeFile(join(binding.plugins[0].root,'extension.mjs'),'damaged');
    await start();
    await assert.rejects(backend.readSession('fixture',old),{code:'session_extensions_unavailable'});
    await inspect(updated,'2.0.0');
    assert.equal((await backend.readSession('fixture',empty)).session.online,true);
  } finally {
    await backend?.close();
    server.closeAllConnections(); await new Promise(resolve=>server.close(resolve));
    for(const key of Object.keys(process.env)) if(!(key in saved)) delete process.env[key];
    Object.assign(process.env,saved);
    await rm(root,{recursive:true,force:true}); await rm(sockets,{recursive:true,force:true});
  }
});
