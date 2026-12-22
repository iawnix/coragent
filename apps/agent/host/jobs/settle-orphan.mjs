import { rpcErrorFields } from "../../transport/rpc-error.mjs";
import { connectHost } from "../../transport/host-client.mjs";

const [socketPath, expectedReleaseId, workspace_id, job_id, reason, request_id] = process.argv.slice(2);
let peer;
try {
  peer = await connectHost({ socketPath, expectedReleaseId: expectedReleaseId || undefined });
  const result = await peer.request("monitor/job/settle-orphan", { workspace_id, job_id, reason, request_id });
  console.log(JSON.stringify(result));
} catch (error) {
  console.error(JSON.stringify({ error: error.message, ...rpcErrorFields(error) }));
  process.exitCode = 2;
} finally {
  peer?.close();
}
