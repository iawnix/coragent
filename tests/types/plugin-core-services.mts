import type { CoreServices } from '../../apps/agent/plugins/core-services.mjs';

export async function consumeCore(core: CoreServices) {
  await core.call('research_read', {}, { key: 'initial' });
  await core.call('artifact_create', { name: 'evidence.txt', content: 'Evidence' }, { key: 'evidence' });
  // @ts-expect-error Workspace initialization is not a plugin service.
  await core.call('workspace_initialize', {}, { key: 'forbidden' });
  // @ts-expect-error The canonical research schema requires goal.
  await core.call('research_create', {}, { key: 'missing' });
  // @ts-expect-error Every call needs an explicit operation key.
  await core.call('task_read', {});
  // @ts-expect-error Workspace identity belongs to the host.
  core.workspace.workspace_id = 'other';
}
