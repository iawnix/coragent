import { createHash } from 'node:crypto';
import { PUBLIC_TOOL_NAMES } from '../tools/contracts.mjs';
import { validateToolInvocationContext } from '../tools/context.mjs';
import { attachToolErrorEnvelope, withToolResultEnvelope } from '../tools/envelope.mjs';
import { Value } from '../runtime/typebox.mjs';

export const CORE_SERVICES_VERSION = 1;
const canonical = value => JSON.stringify(value, (_key, item) => item && typeof item === 'object' && !Array.isArray(item)
  ? Object.fromEntries(Object.keys(item).sort().map(key => [key, item[key]])) : item);
const digest = value => createHash('sha256').update(canonical(value)).digest('hex');
const failure = (code, message) => Object.assign(new Error(message), { code, failure_class: 'authorization', action_outcome: 'not_executed' });

/** Invocation-scoped access to the existing public tools, never to raw storage/bridges.
 * Nested calls are sequential and belong to the outer (non-replayed write) tool.
 * Explicit keys give Task and Research writes distinct, stable receipt identities.
 */
export function createCoreServices({ tools, workspaceId, plugin, effect, api, context, beforeCall, afterCall }) {
  const available = new Map(tools.filter(tool => PUBLIC_TOOL_NAMES.includes(tool.name)).map(tool => [tool.name, tool]));
  const keys = new Map(), receipts = [];
  const outerContext = api.coragent;
  const outerCallId = api.callId;
  const { coragent: _strippedCoragent, ...restApi } = api ?? {};
  const hookApi = Object.freeze(restApi);
  let active = true, inHook = false, pending = Promise.resolve();
  const assertActive = () => {
    if (!active) throw failure('plugin_core_scope_closed', 'Core services are only available during this plugin tool invocation');
    if (inHook) throw failure('plugin_core_scope_closed', 'Core services cannot be called re-entrantly from hooks');
    context?.abortSignal?.throwIfAborted();
  };
  // Validate the original branded context before handing any service to plugin code.
  validateToolInvocationContext({ metadata: { authority: 'external_side_effect', effect, replay: effect === 'read' ? 'safe' : 'never' } }, outerContext, undefined, outerCallId);
  const workspace = Object.freeze({ workspace_id: workspaceId, workspace_root: outerContext.workspace_root, session_id: outerContext.session_id });
  const invoke = async (command, parameters = {}, options = {}) => {
    assertActive();
    const tool = available.get(command);
    if (!tool) throw failure('plugin_core_command_unknown', `Unsupported Core command: ${command}`);
    if (effect === 'read' && tool.metadata.effect !== 'read') throw failure('plugin_core_read_only', 'A read-only plugin tool cannot mutate Core state');
    if (!options || Object.keys(options).some(key => key !== 'key') || typeof options.key !== 'string' || !/^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}$/.test(options.key)) {
      throw failure('plugin_core_key_invalid', 'Supply a stable call key (1–128 letters, digits, dot, underscore, colon or hyphen)');
    }
    const key = options.key;
    const params = structuredClone(parameters);
    if (!Value.Check(tool.parameters, params)) {
      throw Object.assign(new Error(`Invalid parameters for ${command}`), { code: 'plugin_core_arguments_invalid', failure_class: 'validation', action_outcome: 'not_executed' });
    }
    const identity = digest([command, params]);
    const previous = keys.get(key);
    if (previous) {
      if (previous.identity !== identity) throw failure('plugin_core_key_conflict', 'A Core call key cannot be reused for different commands or arguments');
      return structuredClone(await previous.result);
    }
    const callId = `plugin-core-${digest([plugin.id, plugin.digest, outerContext.operation_id, outerCallId, key])}`;
    const result = pending.then(async () => {
      assertActive();
      const bound = validateToolInvocationContext(tool, outerContext, undefined, callId);
      let executed = false;
      try {
        inHook = true;
        try {
          await beforeCall({ name: command, arguments: structuredClone(params) }, hookApi, context);
        } finally {
          inHook = false;
        }
        assertActive();
        const response = withToolResultEnvelope(await tool.execute(params, { ...restApi, taskId: callId, callId, coragent: bound }, context), command, callId);
        if (response.details?.envelope?.ok === false) {
          const detail = response.details.envelope.error;
          throw Object.assign(new Error(detail.message), detail);
        }
        executed = true;
        inHook = true;
        try {
          await afterCall(command, response, context);
        } finally {
          inHook = false;
        }
        receipts.push({ key, command, call_id: callId, envelope: response.details.envelope });
        return response;
      } catch (error) {
        const normalized = error instanceof Error && Object.isExtensible(error)
          ? error
          : Object.assign(new Error(error instanceof Error ? error.message : String(error), { cause: error }), error && typeof error === 'object' ? error : {});
        if (executed && tool.metadata.effect !== 'read') {
          normalized.action_outcome = 'executed';
          normalized.retry_safe = false;
          normalized.failure_class = 'ambiguous';
        }
        const wrapped = attachToolErrorEnvelope(normalized, command, callId);
        receipts.push({ key, command, call_id: callId, envelope: wrapped.toolEnvelope });
        throw wrapped;
      }
    });
    keys.set(key, { identity, result });
    // Observe rejected promises even if a plugin neglects to await its call.
    pending = result.then(() => undefined, () => undefined);
    return structuredClone(await result);
  };
  const service = Object.freeze({
    version: CORE_SERVICES_VERSION,
    workspace,
    commands: Object.freeze([...available.keys()]),
    call(command, parameters = {}, options = {}) {
      const commandName = typeof command === 'string' ? command : String(command);
      const response = invoke(command, parameters, options).catch(error => {
        throw attachToolErrorEnvelope(error, commandName, outerCallId);
      });
      response.catch(() => {});
      return response;
    },
  });
  return {
    service,
    receipts: () => structuredClone(receipts),
    async close() { active = false; await pending; },
  };
}
