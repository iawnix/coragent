/** A presentation-owned event connection; snapshots recover events missed during reconnect. */
export function subscribeMonitor({ connect, workspaceId, sessionId, onChange, onError, retryMs = 5000 }) {
  let stopped = false, peer, timer;
  async function open() {
    try {
      const connection = await connect();
      if (stopped) { connection.close(); return; }
      peer = connection;
      connection.on('notification', event => {
        if (stopped || event.params?.workspace_id !== workspaceId) return;
        if (event.method === 'monitor/change') {
          if (event.params.session_id == null || event.params.session_id === sessionId) onChange();
        } else if (event.method === 'monitor/event') {
          onChange();
        }
      });
      connection.on('close', () => {
        if (peer !== connection || stopped) return;
        peer = undefined; onError(); timer = setTimeout(open,retryMs); timer.unref?.();
      });
      await connection.request('monitor/subscribe', { workspace_ids: [workspaceId] });
      if (!stopped) onChange();
    } catch {
      if (stopped) return;
      const previous = peer; peer = undefined; previous?.close();
      onError(); clearTimeout(timer); timer = setTimeout(open,retryMs); timer.unref?.();
    }
  }
  void open();
  return () => { stopped = true; clearTimeout(timer); peer?.close(); peer = undefined; };
}
