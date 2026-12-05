import { createHash } from 'node:crypto';

export function capabilityName(plugin, kind, name) {
  const identity = `${plugin}/${kind}/${name}`;
  return `p_${identity.toLowerCase().replace(/[^a-z0-9_]/g, '_').slice(0, 48)}_${createHash('sha256').update(identity).digest('hex').slice(0, 10)}`;
}
