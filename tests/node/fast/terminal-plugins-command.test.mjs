import assert from 'node:assert/strict';
import test from 'node:test';

import {
  createSessionToolCommands,
  formatSessionPluginsDocument,
} from '../../../apps/agent/terminal/commands/session-tools.mjs';

test('formatSessionPluginsDocument formats core-only and pinned plugin diagnostics cleanly', () => {
  const empty = formatSessionPluginsDocument({
    result: {
      binding_digest: 'sha256:0000',
      plugins: [],
      tools: [],
      skills: [],
      diagnostics: [],
    },
  });
  assert.match(empty, /Binding digest: sha256:0000/);
  assert.match(empty, /\(none — core-only session\)/);

  const rich = formatSessionPluginsDocument({
    result: {
      binding_digest: 'sha256:abcd',
      plugins: [{ id: 'email', version: '0.19.0', digest: 'sha256:1234567890abcdef1234' }],
      tools: [{ name: 'email__process__check', effect: 'read' }],
      skills: [{ name: 'email', plugin_id: 'email' }],
      diagnostics: [{ id: 'broken', state: 'unavailable', error: 'missing dependency' }],
    },
  });
  assert.match(rich, /Pinned plugins \(1\):/);
  assert.match(rich, /email \(0\.19\.0\)/);
  assert.match(rich, /email__process__check \[read\]/);
  assert.match(rich, /Plugin skills \(1\):/);
  assert.match(rich, /Unavailable plugins \(1\):/);
  assert.match(rich, /broken \[unavailable\]: missing dependency/);
});

test('/plugins session command queries session/query plugins and opens a document view', async () => {
  const requests = [];
  let shownDocument = null;
  const commands = createSessionToolCommands({
    session: { workspaceId: 'ws-1', sessionId: 'sess-1', signal: new AbortController().signal },
    request: async (method, params) => {
      requests.push({ method, params });
      return {
        workspace_id: 'ws-1',
        session_id: 'sess-1',
        result: {
          binding_digest: 'sha256:deadbeef',
          plugins: [{ id: 'qrun', version: '0.19.0', digest: 'sha256:aaaaaaaaaaaaaaaaaaaa' }],
          tools: [],
          skills: [{ name: 'qrun', plugin_id: 'qrun' }],
          diagnostics: [],
        },
      };
    },
    ui: {
      updateInsights() {},
      showStatus() {},
      async showDocument(doc) { shownDocument = doc; },
    },
    insights: { details: () => '' },
    components: {
      Box: class {},
      Text: class { constructor(text) { this.text = text; } render() { return [this.text]; } },
      ScrollView: class {},
      VStack: class {},
      wrapTextWithAnsi: text => String(text).split('\n'),
    },
    theme: { fg: (_c, s) => s, bold: s => s, dim: s => s },
    active: () => true,
    setSidebar() {},
  });

  const pluginsCmd = commands.find(cmd => cmd.name === 'plugins');
  assert.ok(pluginsCmd, 'expected /plugins command to be registered');
  await pluginsCmd.run('', { abortSignal: new AbortController().signal });

  assert.deepEqual(requests, [{
    method: 'session/query',
    params: { workspace_id: 'ws-1', session_id: 'sess-1', query: 'plugins' },
  }]);
  assert.ok(shownDocument, 'expected ui.showDocument to be called');
});
