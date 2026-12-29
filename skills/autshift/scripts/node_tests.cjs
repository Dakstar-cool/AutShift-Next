// SPDX-License-Identifier: Apache-2.0
// Only emit counts. The default Node reporter counts a file with no tests as a pass.
'use strict';
const { run } = require('node:test');
const path = require('node:path');
const file = process.argv[2];
let count = 0, skipped = 0, failures = 0;
let invalid = false;
const stream = run({ files: [file] });
// Node 20 has no suite type on the pass event. Count only leaf tests.
const parents = new Set();
stream.on('test:start', ({ nesting }) => {
  if (nesting > 0) parents.add(nesting - 1);
});
stream.on('test:plan', ({ nesting }) => {
  if (nesting > 0) parents.add(nesting - 1);
});
function isParent(event) {
  return parents.delete(event.nesting) || event.details?.type === 'suite' || event.name === file ||
    event.name === path.resolve(file) || event.name === path.normalize(file);
}
stream.on('test:fail', event => {
  const error = event.details?.error;
  if (isParent(event)) {
    // A suite can report its children's failures a second time.
    if (error?.failureType !== 'subtestsFailed' || !failures) invalid = true;
    return;
  }
  // No repair evidence for a failed import, hook, timeout or crashed child.
  if ('skip' in event || 'todo' in event || error?.code !== 'ERR_TEST_FAILURE' ||
      error.failureType !== 'testCodeFailure' || error.cause?.code !== 'ERR_ASSERTION') {
    invalid = true;
    return;
  }
  count++;
  failures++;
});
stream.on('test:pass', event => {
  if (isParent(event)) return;
  count++;
  if ('skip' in event || 'todo' in event) skipped++;
});
stream.on('end', () => {
  process.exitCode = invalid ? 2 : failures ? 1 : 0;
  if (!invalid) process.stdout.write(count + ' ' + skipped + ' ' + failures);
});
stream.resume();
