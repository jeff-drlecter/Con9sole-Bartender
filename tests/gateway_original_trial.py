"""Real discord.py route builders, fake HTTP peer and disposable sender processes."""
import asyncio
from copy import deepcopy
import signal
import sys
import tempfile
from time import monotonic

from discord.http import MultipartParameters
from discord.webhook.async_ import AsyncWebhookAdapter

from gateway_original import APP, ACTOR, Original, PENDING
from gateway_search_peer import require
from gateway_search_trial import memory
from gateway_sender_trial import SenderWatch, put, read, sender

CASES = ('reserved', 'dropped', 'lost-ack', 'wrong-ack', 'late')


class Peer(AsyncWebhookAdapter):
    """Intercept before the network layer. Count all writes, including late edits."""
    def __init__(self, iid):
        self.iid = iid
        self.mid = str(int(iid) + 5000)
        self.posts = self.patches = self.reads = 0
        self.cards = []
        self.writes = []
        self.delay = self.fault = None

    def apply(self, method, body):
        if method == 'POST':
            require(body['flags'] == 64, 'public callback')
            self.cards.append(dict(id=self.mid, application_id=APP, flags=64, attachments=[],
                                   embeds=[], edited_timestamp=None, interaction_metadata=dict(
                                       id=self.iid, type=5, user=dict(id=ACTOR))))
        else:
            require(len(self.cards) == 1 and 'flags' not in body, 'not an original edit')
            self.cards[0]['edited_timestamp'] = 'edited'
        self.writes.append(deepcopy(body))
        self.cards[-1].update(content=body['content'], components=deepcopy(body.get('components', [])))

    async def request(self, route, *, session, payload=None, params=None, **kwargs):
        require(session is None and route.webhook_token == 'fixture-' + self.iid, 'unexpected token')
        if route.method == 'POST':
            require(route.path == '/interactions/{webhook_id}/{webhook_token}/callback'
                    and str(route.webhook_id) == self.iid and params == {'with_response': '1'}
                    and payload['type'] == 4, 'unexpected initial route')
            self.posts += 1
            body = payload['data']
        else:
            require(route.path == '/webhooks/{webhook_id}/{webhook_token}/messages/@original'
                    and str(route.webhook_id) == APP, 'unexpected followup')
            if route.method == 'GET':
                self.reads += 1
                return deepcopy(self.cards[0]) if self.cards else {'code': 10008}
            require(route.method == 'PATCH', 'unexpected method')
            self.patches += 1
            body = payload
        require(body['allowed_mentions'] == {'parse': []}, 'mentions enabled')
        fault, self.fault = self.fault, None
        if fault == 'late':
            self.delay = (route.method, deepcopy(body))
        elif fault != 'dropped':
            self.apply(route.method, body)
        if fault in ('late', 'dropped', 'lost-ack'):
            raise TimeoutError
        if fault == 'wrong-ack':
            return {'id': '999'}
        if route.method == 'POST':
            return dict(interaction=dict(id=self.iid, type=5, response_message_id=self.mid,
                                         response_message_ephemeral=True))
        return deepcopy(self.cards[0])


class StaticControl(Original):
    """Counterexample only: assumes nobody can navigate away from the result."""
    last_repairable_phase = 1


class Comparison(SenderWatch):
    cases = [(mode, fault) for mode in ('direct', 'static', 'interactive') for fault in CASES]

    async def interrupt_sender(self, db, job, case):
        mode, fault = case
        iid, _, payload = job
        db.execute('CREATE TABLE IF NOT EXISTS originals(iid TEXT PRIMARY KEY, digest TEXT, phase INT)')
        peer = Peer(iid)
        strategy = StaticControl if mode == 'static' else Original
        reply = strategy(db, job, peer, self.started)
        if mode != 'direct':
            require(await reply.prepare(), 'private placeholder not confirmed')
        async with sender(self.folder, job) as first:
            await put(first, 'continue')
            await read(first, 'reserved', iid)
            if fault != 'reserved':
                await put(first, 'continue')
                frame, = await read(first, 'submit', iid)
                require(frame == payload, 'changed result')
                peer.fault = fault
                if mode == 'direct':
                    require(reply.current('uncertain', 3), 'initial deadline')
                    try:
                        await peer.create_interaction_response(
                            int(iid), reply.fixture, session=None, params=MultipartParameters(frame, None, None))
                    except TimeoutError:
                        pass
                else:
                    await reply.edit()
                if fault == 'wrong-ack':
                    await put(first, ['accepted', 'wrong', reply.digest])
                    require(await read(first, 'settled', iid) == [False], 'wrong receipt accepted')
            first.kill()
            require(await first.wait() == -signal.SIGKILL, 'sender survived')

        require(reply.current('uncertain', 900), 'state before lookup')
        writes = peer.posts + peer.patches
        for _ in range(2):
            async with sender(self.folder, job) as replacement:
                await put(replacement, 'continue')
                await read(replacement, 'held', iid)
                require(await replacement.wait() == 0, 'sender replayed')
            await reply.recover()
        if peer.delay:
            peer.apply(*peer.delay)  # delayed beyond BOTH recovery checks
            if mode != 'static':
                require(reply.current('uncertain', 900), 'premature confirmation')
            await reply.recover()
        expected = (fault not in ('reserved', 'dropped') or mode == 'static'
                    or (mode == 'interactive' and fault == 'reserved'))
        require(reply.current('confirmed' if expected else 'uncertain', 900), 'final journal')
        require(len(peer.cards) == int(expected or mode != 'direct') and peer.posts <= 1,
                'duplicate or missing card')
        results = [body for body in peer.writes if body['content'] != PENDING]
        require(bool(results) == expected and all(
            all(body[k] == v for k, v in reply.result.items()) for body in results),
            'changed content or buttons')
        repairs = peer.posts + peer.patches - writes
        require(repairs == int((mode == 'static' and fault in ('reserved', 'dropped', 'late'))
                               or (mode == 'interactive' and fault == 'reserved')),
                'unexpected recovery write')
        require(len(results) == int(expected) + int(mode == 'static' and fault == 'late'),
                'unaccounted write')
        if mode == 'interactive':
            require(peer.patches == 1, 'more than one possible writer')
        if self.limited:
            memory()
        print('ORIGINAL', mode, fault, 'confirmed', int(expected), 'cards', len(peer.cards),
              'post', peer.posts, 'get', peer.reads, 'patch', peer.patches, 'repair', repairs,
              'result_writes', len(results), 'elapsed_ms %.2f' % (1000*(monotonic()-self.started)),
              flush=True)


async def main(limited):
    with tempfile.TemporaryDirectory() as folder:
        await Comparison(folder, limited).run('original')
    if limited:
        memory()


if __name__ == '__main__':
    asyncio.run(main(sys.argv[1:] == ['--limited']))
