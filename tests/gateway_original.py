"""Offline reconciliation for a single synthetic menu search."""
from time import monotonic

from discord import AllowedMentions, MessageFlags
from discord.webhook.async_ import interaction_message_response_params

from gateway_sender import fingerprint

PENDING = '正在整理搜尋結果…'
APP = '99'
ACTOR = '100'


def classify(message, iid, expected_id, result, pending_buttons=()):
    """Only a fresh response to GET @original can supply positive evidence."""
    if not isinstance(message, dict):
        return 'unknown'
    meta = message.get('interaction_metadata')
    if not isinstance(meta, dict) or not isinstance(meta.get('user'), dict):
        return 'unknown'
    mid = message.get('id')
    if (not isinstance(mid, str) or not mid.isascii() or not mid.isdigit() or mid.startswith('0')
            or (expected_id is not None and mid != expected_id)
            or message.get('application_id') != APP or message.get('flags') != 64
            or meta.get('id') != iid or meta.get('type') != 5 or meta['user'].get('id') != ACTOR
            or 'original_response_message_id' in meta or message.get('attachments') != []
            or message.get('embeds') != []):
        return 'unknown'
    if (message.get('content') == result['content']
            and message.get('components') == result['components']):
        return 'result'
    if (expected_id and message.get('content') == PENDING
            and message.get('components') == list(pending_buttons)
            and message.get('edited_timestamp', False) is None):
        return 'pending'
    return 'unknown'


class Original:
    """Surviving supervisor. Transport in this test is exclusively an in-memory stub."""
    # 0: no PATCH claimed; 1: first PATCH may be in flight; 2: repair claimed.
    # A second edit could overwrite subsequent navigation on an interactive card.
    last_repairable_phase = 0

    def __init__(self, db, job, transport, started, clock=monotonic):
        self.db, self.job, self.transport = db, job, transport
        self.started, self.clock = started, clock
        self.iid, _, payload = job
        self.digest = fingerprint(*job)
        self.bound_id = None
        self.pending_buttons = ()
        self.fixture = 'fixture-' + self.iid
        data = payload['data']
        if (payload['type'] != 4 or data['flags'] != 64 or data['allowed_mentions'] != {'parse': []}
                or '公會' not in data['content'] or 'https:' in data['content']
                or '<#' in data['content'] or not data['components']):
            raise ValueError('outside static private search fixture')

    @property
    def result(self):
        return {key: self.job[2]['data'][key] for key in ('content', 'components', 'allowed_mentions')}

    def current(self, state, limit):
        return (0 <= self.clock() - self.started < limit and fingerprint(*self.job) == self.digest
                and self.db.execute('SELECT 1 FROM jobs WHERE iid=? AND digest=? AND state=?',
                                    (self.iid, self.digest, state)).fetchone() is not None)

    async def prepare(self, *, view=None):
        # Explicit type 4 placeholder, not an assumption that a deferred reply is readable.
        if fingerprint(*self.job) != self.digest:
            return False
        with self.db:
            # A lost placeholder ACK must never let a replacement send a direct callback.
            if not self.db.execute('INSERT OR IGNORE INTO originals VALUES (?, ?, 0)',
                                   (self.iid, self.digest)).rowcount:
                return False
            if not self.db.execute("""UPDATE jobs SET state='opening'
                    WHERE iid=? AND digest=? AND state='queued'""", (self.iid, self.digest)).rowcount:
                return False
        params = interaction_message_response_params(
            type=4, content=PENDING, flags=MessageFlags(ephemeral=True),
            allowed_mentions=AllowedMentions.none(), **({'view': view} if view is not None else {}))
        self.pending_buttons = params.payload['data'].get('components', ())
        if not self.current('opening', 3):
            return False
        try:
            reply = await self.transport.create_interaction_response(
                int(self.iid), self.fixture, session=None, params=params)
        except (TimeoutError, OSError):
            return False
        ack = reply.get('interaction') if isinstance(reply, dict) else None
        if (not self.current('opening', 900) or not isinstance(ack, dict)
                or ack.get('id') != self.iid or ack.get('type') != 5
                or ack.get('response_message_ephemeral') is not True):
            return False
        mid = ack.get('response_message_id')
        if not isinstance(mid, str) or not mid.isascii() or not mid.isdigit() or mid.startswith('0'):
            return False
        with self.db:
            if not self.db.execute("""UPDATE jobs SET state='queued'
                    WHERE iid=? AND digest=? AND state='opening'""", (self.iid, self.digest)).rowcount:
                return False
        self.bound_id = mid
        return True

    async def lookup(self):
        if not self.current('uncertain', 900):
            return 'unknown'
        try:
            message = await self.transport.get_original_interaction_response(
                int(APP), self.fixture, session=None)
        except (TimeoutError, OSError):
            return 'unknown'
        if not self.current('uncertain', 900):
            return 'unknown'
        return classify(message, self.iid, self.bound_id, self.result, self.pending_buttons)

    async def edit(self):
        if not self.bound_id or not self.current('uncertain', 900):
            return
        with self.db:
            if not self.db.execute(
                    'UPDATE originals SET phase=1 WHERE iid=? AND digest=? AND phase=0',
                    (self.iid, self.digest)).rowcount:
                return
        await self._patch()

    async def _patch(self):
        if not self.bound_id or not self.current('uncertain', 900):
            return
        try:
            await self.transport.edit_original_interaction_response(
                int(APP), self.fixture, session=None, payload=self.result)
        except (TimeoutError, OSError):
            pass  # No conclusion. Only a separate fresh read can settle this job.

    async def recover(self):
        evidence = await self.lookup()
        if evidence == 'pending' and self.current('uncertain', 900):
            with self.db:
                claimed = self.db.execute(
                    'UPDATE originals SET phase=2 WHERE iid=? AND digest=? AND phase BETWEEN 0 AND ?',
                    (self.iid, self.digest, self.last_repairable_phase)).rowcount
            if claimed:
                # Revalidate after acquiring the only repair. A late result or a changed
                # page may already have replaced the placeholder. GET is not a CAS.
                evidence = await self.lookup()
                if evidence == 'pending':
                    await self._patch()
                    evidence = await self.lookup()
        if evidence == 'result' and self.current('uncertain', 900):
            with self.db:
                return self.db.execute("""UPDATE jobs SET state='confirmed'
                    WHERE iid=? AND digest=? AND state='uncertain'""",
                    (self.iid, self.digest)).rowcount == 1
        return False
