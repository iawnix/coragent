import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { chmod, mkdtemp, rm, symlink, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import test from 'node:test';
import { promisify } from 'node:util';

const execFileAsync = promisify(execFile);

test('browser gateway rejects plaintext --auth-token flag and unsafe --auth-token-file', async t => {
  const dir = await mkdtemp(join(tmpdir(), 'gw-batch-c-'));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const browserScript = resolve('apps/agent/transport/browser.mjs');

  // 1. --auth-token CLI flag is rejected
  await assert.rejects(
    execFileAsync(process.execPath, [
      browserScript, '--connect', 'unix:///tmp/none.sock', '--workspace', dir, '--session-id', 's1', '--auth-token', 'secret1234',
    ]),
    err => /Unknown gateway option: --auth-token/i.test(err.stderr),
  );

  // 2. World-readable --auth-token-file is rejected
  const openToken = join(dir, 'token-open.txt');
  await writeFile(openToken, 'secret1234\n');
  await chmod(openToken, 0o644);
  await assert.rejects(
    execFileAsync(process.execPath, [
      browserScript, '--connect', 'unix:///tmp/none.sock', '--workspace', dir, '--session-id', 's1', '--auth-token-file', openToken,
    ]),
    err => /private regular file/i.test(err.stderr),
  );

  // 3. Symlinked --auth-token-file is rejected
  const privToken = join(dir, 'token-priv.txt');
  await writeFile(privToken, 'secret1234\n');
  await chmod(privToken, 0o600);
  const symToken = join(dir, 'token-link.txt');
  await symlink(privToken, symToken);
  await assert.rejects(
    execFileAsync(process.execPath, [
      browserScript, '--connect', 'unix:///tmp/none.sock', '--workspace', dir, '--session-id', 's1', '--auth-token-file', symToken,
    ]),
    err => /private regular file/i.test(err.stderr),
  );
});
