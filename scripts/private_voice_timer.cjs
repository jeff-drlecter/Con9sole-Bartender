'use strict';

// Local stopwatch only. No browser, network, credentials or confirmation action.
function prepareVoiceTimer(sha, attempt) {
  if (typeof sha !== 'string' || !/^[0-9a-f]{40}$/.test(sha) || /^0+$/.test(sha) ||
      typeof attempt !== 'string' || !/^[1-9]\d{0,18}\.[1-9]\d{0,8}$/.test(attempt)) {
    throw new Error('Stop: missing or invalid locked revision / run.attempt');
  }
  const marker = '發布核對 (Beta) · ' + sha.slice(0, 12) + ' · ' + attempt;
  let started;
  let state = 'ready';
  return Object.freeze({
    marker,
    start() {
      if (state !== 'ready') {
        state = 'spent';
        throw new Error('Stop: already sampled');
      }
      state = 'spent';
      const wall = Date.now();
      const mono = performance.now();
      if (!Number.isSafeInteger(wall) || wall < 0 || !Number.isFinite(mono) || mono < 0) {
        throw new Error('Stop: clock unavailable');
      }
      started = Object.freeze({sha, attempt, wall, mono});
      state = 'running';
      return started;
    },
    remainingMs(sample, lockedSha, liveAttempt, visibleMarker) {
      const running = state === 'running';
      state = 'spent'; // Consume on mismatch too. No re-stamping an existing report.
      if (!running || sample !== started || lockedSha !== sha ||
          liveAttempt !== attempt || visibleMarker !== marker) {
        throw new Error('Stop: mismatched sample, version or attempt');
      }
      const mono = performance.now();
      const wall = Date.now();
      if (!Number.isFinite(mono) || !Number.isSafeInteger(wall) ||
          mono < sample.mono || wall < sample.wall) {
        throw new Error('Stop: clock unavailable or reversed');
      }
      // Both clocks must agree there is time left, even across system sleep.
      const left = Math.floor(Math.min(sample.wall + 8200 - wall, sample.mono + 8200 - mono));
      if (left <= 0) throw new Error('Stop: local review deadline reached');
      return left;
    },
  });
}

module.exports = {prepareVoiceTimer};
