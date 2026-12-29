// SPDX-License-Identifier: Apache-2.0
// Only emit counts. The default Node reporter counts a file with no tests as a pass.
'use strict';
const { run } = require('node:test');
const path = require('node:path');
const file = process.argv[2];
let count = 0, skipped = 0;
const stream = run({ files: [file] });
// Node 20 has no suite type on the pass event. Count only leaf tests.
const parents = new Set();
stream.on('test:start', ({ nesting }) => {
  if (nesting > 0) parents.add(nesting - 1);
});
stream.on('test:plan', ({ nesting }) => {
  if (nesting > 0) parents.add(nesting - 1);
});
stream.on('test:fail', () => { process.exitCode = 1; });
stream.on('test:pass', event => {
  if (parents.delete(event.nesting) || event.details?.type === 'suite' || event.name === file ||
      event.name === path.resolve(file) || event.name === path.normalize(file)) return;
  count++;
  if ('skip' in event || 'todo' in event) skipped++;
});
stream.on('end', () => process.stdout.write(count + ' ' + skipped));
stream.resume();
