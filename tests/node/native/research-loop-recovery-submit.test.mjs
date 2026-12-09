import test from 'node:test';
import { runStudy } from './research-loop-fixture.mjs';

test('installed research loop recovers after Job submission', { timeout: 240000 }, () => runStudy('job_start'));
