import { spawn } from 'node:child_process';
import { integerPolicy } from '../platform/runtime-policy.mjs';

let service, sequence = 0, idleTimer;
const pending = new Map();
const reference = (child, active) => {
  for (const handle of [child, child.stdin, child.stdout, child.stderr]) handle?.[active ? 'ref' : 'unref']?.();
};
function clearIdleTimer() {
  if (!idleTimer) return;
  clearTimeout(idleTimer);
  idleTimer = undefined;
}
function scheduleIdleTermination(current) {
  clearIdleTimer();
  const idleMs = integerPolicy(process.env, 'CORAGENT_PLUGIN_RESOLVER_IDLE_MS', 30_000, 0);
  if (idleMs <= 0 || current.stopped) return;
  idleTimer = setTimeout(() => {
    idleTimer = undefined;
    if (service === current && ![...pending.values()].some(request => request.service === current)) {
      terminate(current, new Error('Plugin resolver idle'));
    }
  }, idleMs);
  idleTimer.unref();
}
function terminate(current, cause) {
  if (current.stopped) return;
  current.stopped = true;
  if (service === current) { clearIdleTimer(); service = undefined; }
  for (const [id, request] of pending) if (request.service === current) {
    clearTimeout(request.timer); pending.delete(id); request.reject(cause);
  }
  current.child.stdin.destroy();
  current.child.kill('SIGTERM');
  const timer = setTimeout(() => current.child.kill('SIGKILL'), 5000);
  timer.unref();
  current.ended.finally(() => clearTimeout(timer));
}
function start(python) {
  const child = spawn(python, ['-B', '-m', 'research_agent.foundation.plugin_snapshot', '--serve'],
    { env: { ...process.env, PYTHONNOUSERSITE: '1' }, stdio: ['pipe', 'pipe', 'pipe'] });
  const current = { child, python, buffer: '', ended: new Promise(resolve => child.once('close', resolve)) };
  child.stdout.setEncoding('utf8');
  child.stdout.on('data', chunk => {
    current.buffer += chunk;
    if (Buffer.byteLength(current.buffer) > 32 * 1024 * 1024) {
      terminate(current, new Error('Plugin resolver response exceeds transport limit')); return;
    }
    let newline;
    while ((newline = current.buffer.indexOf('\n')) !== -1) {
      const raw = current.buffer.slice(0, newline); current.buffer = current.buffer.slice(newline + 1);
      if (Buffer.byteLength(raw) > 16 * 1024 * 1024) {
        terminate(current, new Error('Plugin resolver response exceeds transport limit')); return;
      }
      let response;
      try { response = JSON.parse(raw); }
      catch { terminate(current, new Error('Invalid plugin resolver response')); return; }
      const request = pending.get(response.id);
      if (!request || request.service !== current) continue;
      pending.delete(response.id); clearTimeout(request.timer);
      if (Object.hasOwn(response, 'error') && response.error !== undefined) {
        request.reject(new Error(String(response.error || 'Plugin resolver failed')));
      } else request.resolve(response.result);
    }
    if (![...pending.values()].some(request => request.service === current)) {
      reference(child, false);
      scheduleIdleTermination(current);
    }
  });
  child.stderr.on('data', () => {}); // Do not copy credentials or arbitrary diagnostics into model context.
  child.stdin.on('error', cause => terminate(current, cause));
  child.on('error', cause => terminate(current, cause));
  child.once('close', () => terminate(current, new Error('Plugin resolver closed')));
  reference(child, false);
  return current;
}
process.once('exit', () => { service?.child.kill('SIGTERM'); });
export function requestResolver(request) {
  const python = process.env.CORAGENT_PYTHON;
  if (!python) return Promise.reject(new Error('CORAGENT_PYTHON is required for plugin resolution'));
  let timeout;
  try {
    timeout = integerPolicy(process.env, 'CORAGENT_PLUGIN_RESOLVER_TIMEOUT_MS', 30_000);
    integerPolicy(process.env, 'CORAGENT_PLUGIN_VERIFY_TTL_MS', 60_000, 0);
  } catch (error) {
    return Promise.reject(error);
  }
  const id = ++sequence;
  const environment = request?.action === 'verify'
    ? (process.env.CORAGENT_PLUGIN_VERIFY_TTL_MS !== undefined
      ? { CORAGENT_PLUGIN_VERIFY_TTL_MS: process.env.CORAGENT_PLUGIN_VERIFY_TTL_MS }
      : {})
    : process.env;
  let line;
  try {
    line = JSON.stringify({ ...request, _id: id, _environment: environment }) + '\n';
  } catch (error) {
    return Promise.reject(error);
  }
  if (service && service.python !== python) terminate(service, new Error('Plugin resolver interpreter changed'));
  const current = service ??= start(python);
  clearIdleTimer();
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => terminate(current, new Error('Plugin resolver timed out')), timeout);
    pending.set(id, { service: current, timer, resolve, reject });
    reference(current.child, true);
    try {
      current.child.stdin.write(line, error => {
        if (error) terminate(current, error);
      });
    } catch (error) {
      terminate(current, error);
    }
  });
}
export async function closePluginResolver() {
  const current = service;
  if (!current) return;
  reference(current.child, true);
  terminate(current, new Error('Plugin resolver stopped'));
  await current.ended;
}
