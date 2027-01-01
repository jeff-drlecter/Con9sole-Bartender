'use strict';

// For a separately protected reusable job only. No CLI, workflow outputs,
// environment inspection, direct HTTP or token persistence. The host provides
// Actions core and an already authenticated private controller connection.
const {createHash} = require('node:crypto');

module.exports = async function attest(core, controller) {
  try {
    const packet = await controller.currentChallenge();
    if (!Buffer.isBuffer(packet) || !packet.length || packet.length > 8192) throw Error();
    const digest = createHash('sha256').update(packet).digest('hex');
    const audience = 'urn:con9sole:voice-observation:v1:' + digest;
    const assertion = await core.getIDToken(audience);
    if (typeof assertion !== 'string' || !assertion.length || assertion.length > 16384) throw Error();
    await controller.submitIdentity(digest, Buffer.from(assertion, 'utf8'));
  } catch {
    // A lost reply is terminal. Never reflect the provider or channel error.
    throw Error('Workload observation unavailable');
  }
};
