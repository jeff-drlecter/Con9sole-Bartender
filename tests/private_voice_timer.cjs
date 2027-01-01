'use strict';

const assert = require('node:assert/strict');
const {prepareVoiceTimer} = require('../scripts/private_voice_timer.cjs');
const sha = 'a'.repeat(40);
const attempt = '123.3';
const marker = '發布核對 (Beta) · aaaaaaaaaaaa · 123.3';

// Override clocks only in this disposable offline test process.
let wall = 1000000;
let mono = 23.3;
Date.now = () => wall;
Object.defineProperty(globalThis, 'performance', {value: {now: () => mono}});
const prepare = () => prepareVoiceTimer(sha, attempt);
const stop = fn => assert.throws(fn, /^Error: Stop:/);
const prior = prepareVoiceTimer(sha, '123.2').start();
const current = prepare();
assert.equal(current.marker, marker);
wall += 236226;
mono += 236226;
const sample = current.start();
assert.ok(Object.isFrozen(sample) && Object.isFrozen(current));
assert.throws(() => { sample.wall = prior.wall; }, TypeError);
wall += 7571;
mono += 7571;
assert.equal(wall - prior.wall, 243797);
assert.equal(current.remainingMs(sample, sha, attempt, marker), 629);
stop(() => current.remainingMs(sample, sha, attempt, marker));
stop(() => current.start());

for (const invalid of [undefined, '', '123', '123.0', '123.03', '123.3 ', 123.3]) {
  stop(() => prepareVoiceTimer(sha, invalid));
}
for (const invalid of [undefined, sha.slice(0, 12), '0'.repeat(40), 'g'.repeat(40)]) {
  stop(() => prepareVoiceTimer(invalid, attempt));
}
for (const change of [
  args => { args[0] = prior; },
  args => { args[0] = {...args[0]}; },
  args => { args[0] = undefined; },
  args => { args[1] = 'a'.repeat(39) + 'b'; },
  args => { args[2] = '123.4'; },
  args => { args[3] = marker + '0'; },
  args => { args[3] = marker.replace('123.3', '123.2'); },
  args => { args[3] = undefined; },
]) {
  const timer = prepare();
  const stamp = timer.start();
  const args = [stamp, sha, attempt, marker];
  change(args);
  stop(() => timer.remainingMs(...args));
  stop(() => timer.remainingMs(stamp, sha, attempt, marker));
}
const duplicate = prepare();
const first = duplicate.start();
stop(() => duplicate.start());
stop(() => duplicate.remainingMs(first, sha, attempt, marker));
const missing = prepare();
stop(() => missing.remainingMs(undefined, sha, attempt, marker));
stop(() => missing.start());

for (const [ms, ticks] of [[8200, 8200], [8201, 1], [0, 8200], [-1, 1], [1, -1],
                           [NaN, 1], [1, NaN], [1, Infinity]]) {
  wall = 1000000;
  mono = 23.3;
  const timer = prepare();
  const stamp = timer.start();
  wall += ms;
  mono += ticks;
  stop(() => timer.remainingMs(stamp, sha, attempt, marker));
}
