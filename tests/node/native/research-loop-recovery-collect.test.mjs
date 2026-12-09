import test from 'node:test';
import { runStudy } from './research-loop-fixture.mjs';

test('installed research loop recovers after output collection', { timeout: 240000 }, () => runStudy('job_collect'));
