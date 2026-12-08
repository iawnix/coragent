/** Host-owned result storage shared by every plugin transport. */
import { createHash } from 'node:crypto';
import { mkdtemp, open, realpath, rm } from 'node:fs/promises';
import { join, resolve } from 'node:path';
import { integerPolicy } from '../platform/runtime-policy.mjs';
import { markTrustedErrorEnvelope, toolErrorResult } from '../tools/envelope.mjs';

export const TRANSPORT_PAYLOAD_BYTES = Symbol('coragent.plugin.transportPayloadBytes');

export function withPluginResultStorage(tool, { workspaceRoot, storeResult } = {}) {
  return { ...tool, async execute(params, api, context) {
    const inline = integerPolicy(process.env, 'CORAGENT_PLUGIN_INLINE_MAX_BYTES', 64 * 1024, 4096);
    const maximum = integerPolicy(process.env, 'CORAGENT_PLUGIN_TRANSPORT_MAX_BYTES', 64 * 1024 * 1024);
    if (inline > maximum) throw Object.assign(new Error('Plugin inline limit must not exceed its transport limit'), {
      failure_class: 'validation', action_outcome: 'not_executed', retry_safe: false,
    });
    let response;
    try { response = await tool.execute(params, api, context); }
    catch (error) {
      response = toolErrorResult(error, tool.name, api?.callId);
      let bytes;
      try { bytes = Buffer.byteLength(JSON.stringify(response)); }
      catch {
        return toolErrorResult(Object.assign(new Error('Plugin failure evidence is not serializable; reconcile before retrying'), {
          code: 'plugin_result_invalid', failure_class: tool.metadata?.effect === 'read' ? 'contract' : 'ambiguous',
          action_outcome: error?.action_outcome ?? 'unknown', retry_safe: false,
        }), tool.name, api?.callId);
      }
      if (bytes <= inline) throw error;
    }
    // No large content/details/core receipts may bypass this boundary.
    let raw;
    let utf8Bytes;
    let transportBytes;
    try {
      raw = JSON.stringify(response);
      if (raw === undefined) return response; // normal envelope validation reports this
      utf8Bytes = Buffer.byteLength(raw);
      if (utf8Bytes <= inline) return response;
      transportBytes = typeof response?.[TRANSPORT_PAYLOAD_BYTES] === 'number'
        ? response[TRANSPORT_PAYLOAD_BYTES]
        : utf8Bytes;
    } catch {
      const failed = response?.details?.envelope?.ok === false;
      return toolErrorResult(Object.assign(new Error('Plugin result could not be serialized; reconcile the action before retrying'), {
        code: 'plugin_result_storage_failed', failure_class: tool.metadata?.effect === 'read' ? 'execution' : 'ambiguous',
        action_outcome: failed ? (response.details?.envelope?.error?.action_outcome ?? 'unknown') : 'executed', retry_safe: false,
      }), tool.name, api?.callId);
    }
    if (transportBytes > maximum) {
      const failed = response?.details?.envelope?.ok === false;
      return toolErrorResult(Object.assign(new Error('Plugin result exceeds transport limit'), {
        code: 'plugin_transport_limit', failure_class: tool.metadata?.effect === 'read' ? 'execution' : 'ambiguous',
        action_outcome: failed ? (response.details?.envelope?.error?.action_outcome ?? 'unknown') : 'executed', retry_safe: false,
      }), tool.name, api?.callId);
    }
    try {
      // ASCII JSON preserves every Unicode code unit across byte-based artifact pages.
      raw = raw.replace(/[\u007f-\uffff]/g, character => '\\u' + character.charCodeAt(0).toString(16).padStart(4, '0'));
      if (!storeResult || !workspaceRoot) throw new Error('Plugin result artifact storage is unavailable');
      const root = resolve(workspaceRoot);
      if (await realpath(root) !== root) throw new Error('Plugin result workspace contains a symlink');
      const directory = await mkdtemp(join(root, '.plugin-result-'));
      let artifact;
      try {
        const path = join(directory, 'result.json');
        const file = await open(path, 'wx', 0o600);
        try { await file.writeFile(raw); await file.sync(); } finally { await file.close(); }
        artifact = await storeResult({ path, media_type: 'application/json',
          sha256: 'sha256:' + createHash('sha256').update(raw).digest('hex') });
      } finally { await rm(directory, { recursive: true, force: true }); }
      const result = { schema_version: 'coragent-plugin-result-reference/1',
        artifact_id: artifact.artifact_id, sha256: artifact.sha256, size_bytes: artifact.size_bytes,
        media_type: 'application/json', preview: raw.slice(0, 512),
        read: { tool: 'artifact_read', artifact_id: artifact.artifact_id, offset: 0, limit: 16000 },
        note: 'Full original tool result is stored as JSON. Continue reading with next_offset.' };
      const envelope = response.details?.envelope;
      // Keep outcome fields, but put potentially large error details in the artifact too.
      const boundedEnvelope = envelope ? {
        schema_version: envelope.ok === false ? 'coragent-tool-error/1' : 'coragent-tool-result/1',
        ok: envelope.ok !== false, tool: tool.name, tool_call_id: String(api?.callId ?? '').slice(0, 128) || null,
        ...(envelope.ok === false ? { error: {
          code: String(envelope.error?.code ?? 'tool_error').slice(0, 128),
          message: String(envelope.error?.message ?? '').slice(0, 512),
          retryable: envelope.error?.retryable === true,
          failure_class: String(envelope.error?.failure_class ?? 'execution').slice(0, 32),
          action_outcome: String(envelope.error?.action_outcome ?? 'unknown').slice(0, 32), details: { result },
        } } : { result_schema: String(envelope.result_schema ?? '').slice(0, 128) || null }),
      } : undefined;
      if (boundedEnvelope?.ok === false) markTrustedErrorEnvelope(boundedEnvelope);
      return { content: [{ type: 'text', text: JSON.stringify(result) }],
        ...(response.isError ? { isError: true } : {}),
        details: { result, ...(boundedEnvelope ? { envelope: boundedEnvelope } : {}) } };
    } catch {
      // The original action has already run. Storage failure must never invite replay.
      const failed = response?.details?.envelope?.ok === false;
      return toolErrorResult(Object.assign(new Error('Plugin result could not be stored; reconcile the action before retrying'), {
        code: 'plugin_result_storage_failed', failure_class: tool.metadata?.effect === 'read' ? 'execution' : 'ambiguous',
        action_outcome: failed ? (response.details?.envelope?.error?.action_outcome ?? 'unknown') : 'executed', retry_safe: false,
      }), tool.name, api?.callId);
    }
  } };
}
