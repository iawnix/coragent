// A deterministic stdio MCP example. For production servers use an MCP SDK.
import {createInterface} from 'node:readline';
for await (const line of createInterface({input: process.stdin})) {
  const request = JSON.parse(line);
  if (request.id === undefined) continue;
  let result;
  if (request.method === 'initialize') result = {protocolVersion: request.params.protocolVersion,
    capabilities: {tools: {}}, serverInfo: {name: 'example', version: '1.0.0'}};
  else if (request.method === 'ping') result = {};
  else if (request.method === 'tools/list') result = {tools: [{name: 'echo', description: 'Echo text locally',
    inputSchema: {type: 'object', properties: {text: {type: 'string'}}, required: ['text'], additionalProperties: false}}]};
  else if (request.method === 'tools/call' && request.params.name === 'echo') result = {
    content: [{type: 'text', text: String(request.params.arguments.text)}]};
  const response = result === undefined ? {error: {code: -32601, message: 'Method not found'}} : {result};
  process.stdout.write(JSON.stringify({jsonrpc: '2.0', id: request.id, ...response}) + '\n');
}
