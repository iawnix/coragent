import test from 'node:test';
import { runStudy } from './research-loop-fixture.mjs';

test('installed research loop completes without interruption', { timeout: 240000 }, () => runStudy(null));
