// Use the Host's Pi API: no dependency on a second copy of Pi or on Core internals.
export default host => ({
  sections: [host.pi.section('guide', () => 'Example extension: cite the evidence behind each conclusion.')],
  tools: [{
    name: 'version', description: 'Read this plugin revision',
    parameters: {type: 'object', properties: {}, additionalProperties: false},
    metadata: {effect: 'read'},
    execute: async () => ({content: [{type: 'text', text: host.plugin.version}]}),
  }, {
    name: 'research', description: 'Read the current workspace research and task',
    parameters: {type: 'object', properties: {}, additionalProperties: false},
    metadata: {effect: 'read'},
    async execute(_args, api) {
      const core = api.coragent.core;
      const research = await core.call('research_read', {}, {key: 'research'});
      const task = await core.call('task_read', {}, {key: 'task'});
      return {content: [...research.content, ...task.content],
        details: {result: {workspace: core.workspace, research: research.details.result, task: task.details.result}}};
    },
  }],
  // Close any factory-owned connections/timers here. Also called on registration failure.
  dispose() {},
});
