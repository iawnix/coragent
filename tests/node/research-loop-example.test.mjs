import test from 'node:test';
import assert from 'node:assert/strict';
import { verifyIntegral } from '../../examples/plugins/research-loop/verify.mjs';

const valid = () => ({ schema_version: 'midpoint-study/1', samples: [32, 64, 128].map(n => ({ n, integral: 1 / 3 - 1 / (12 * n * n) })) });
test('midpoint acceptance checks independent analytic values and convergence', () => {
  const checked = verifyIntegral(valid());
  assert.ok(checked.ratios.every(ratio => Math.abs(ratio - 4) < 1e-6));
});
test('midpoint acceptance rejects successful-looking but incorrect or incomplete output', () => {
  for (const change of [value => value.samples.pop(), value => value.samples[1].n = 65,
    value => value.samples[2].integral = 1 / 3, value => value.samples[0].integral = null,
    value => value.samples[0].integral = NaN, value => value.samples[0].integral += 0.01]) {
    const value = valid(); change(value);
    assert.throws(() => verifyIntegral(value));
  }
});
