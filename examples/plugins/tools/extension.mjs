// Use the Host's Pi API: no dependency on a second copy of Pi or on Core internals.
export default host => ({
  sections: [host.pi.section('guide', () => 'Example extension: cite the evidence behind each conclusion.')],
  tools: [{
    name: 'version', description: 'Read this plugin revision',
    parameters: {type: 'object', properties: {}, additionalProperties: false},
    metadata: {effect: 'read'},
    execute: async () => ({content: [{type: 'text', text: host.plugin.version}]}),
  }],
  // Close any factory-owned connections/timers here. Also called on registration failure.
  dispose() {},
});
