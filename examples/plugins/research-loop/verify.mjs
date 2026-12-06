// Independent analytic oracle: midpoint integration of x² has error 1/(12 n²).
// Never trust an exit code or a producer-supplied "passed" flag as validation.
export function verifyIntegral(value) {
  if (value?.schema_version !== 'midpoint-study/1' || !Array.isArray(value.samples)
    || value.samples.length !== 3) throw new Error('Invalid midpoint experiment output');
  const errors = value.samples.map((sample, index) => {
    const n = [32, 64, 128][index];
    if (sample.n !== n || !Number.isFinite(sample.integral)) throw new Error('Unexpected sample grid');
    const error = 1 / 3 - sample.integral;
    if (Math.abs(error - 1 / (12 * n * n)) > 1e-12) throw new Error('Analytic error check failed');
    return error;
  });
  const ratios = [errors[0] / errors[1], errors[1] / errors[2]];
  if (ratios.some(ratio => Math.abs(ratio - 4) > 1e-6)) throw new Error('Convergence check failed');
  return { exact_integral: 1 / 3, errors, ratios };
}
