import { appendFile, writeFile } from 'node:fs/promises';

// Pure CPU work with no dependencies or network. This file runs inside a Job.
await appendFile('executions.txt', 'executed\n');
const samples = [32, 64, 128].map(n => {
  let sum = 0;
  for (let i = 0; i < n; i++) sum += ((i + 0.5) / n) ** 2;
  return { n, integral: sum / n };
});
await writeFile('integral.json', JSON.stringify({ schema_version: 'midpoint-study/1', samples }) + '\n');
