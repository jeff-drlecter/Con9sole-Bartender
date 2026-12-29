"""Paired process deaths, no remote connection and no production storage."""
import asyncio
from contextlib import closing
from pathlib import Path
import signal
import sqlite3
import sys
import tempfile
from time import monotonic

from gateway_restart import Watch, cleanup_group
from gateway_notice_lookup import exercise_lookup
from gateway_search_peer import require
from gateway_search_trial import memory


class Dual(Watch):
    async def start(self, port, fault):
        boundary = 'resume' if fault == 'normal' else fault
        await super().start(port, 'dual-' + boundary)
        require(await self.next_record('xp') == [boundary], 'XP checkpoint')

    async def launch(self, boundary):
        return await asyncio.create_subprocess_exec(
            sys.executable, '-B', '-m', 'gateway_dual_effects', boundary, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, env={'PYTHONPATH': 'tests', 'DRINK_DATA_DIR': self.folder})

    async def exercise(self, port, fault):
        checkpoint, notice = fault
        folder = Path(self.folder)
        (folder / 'dual-fixture').touch()
        sender = await self.launch(notice)
        children = [sender]
        try:
            before = int(notice in ('accepted', 'sent'))
            if before:
                require(await sender.stdout.readline() == b'received\n', 'first receipt')
            require((await sender.stdout.readline()).decode().strip() == notice, 'sender checkpoint')
            await self.start(port, checkpoint)
            await self.open('100000000000000001')
            await self.heartbeat()
            owner = self.owner
            require(owner.returncode is None and sender.returncode is None, 'missing child')
            if self.limited:
                memory()
            start = monotonic()
            owner.kill()
            sender.kill()
            require(await sender.wait() == -signal.SIGKILL and not await sender.stdout.read(),
                    'old sender not stopped')
            # Supervisor retains NO uncommitted award, receipt or send payload.
            # Verify which writes survived before the replacement opens the files.
            with closing(sqlite3.connect(folder / 'voice.sqlite3')) as db:
                committed = db.execute('SELECT count(*) FROM xp_events').fetchone()[0]
                require(committed == dict(queued=0, transaction=0, base=1, both=2)[checkpoint],
                        'wrong surviving award count')
            await self.restart_on_exit(port, owner)
            replacement = await self.launch('resume')
            children.append(replacement)
            lines = (await replacement.stdout.read()).splitlines()
            after = int(notice == 'waiting')
            require(await replacement.wait() == 0 and lines == [b'received'] * after + [b'complete'],
                    'notification missing or repeated')
            fresh = await self.open('100000000000000003')
            await self.send('100000000000000004', fresh)
            elapsed = (await self.result('100000000000000004') - start) * 1000
            await self.heartbeat()
            require(elapsed < 5000 and len(self.connections) == 2 and not self.overlap
                    and owner.pid != self.owner.pid and sender.pid != replacement.pid, 'restart')
            with closing(sqlite3.connect(folder / 'voice.sqlite3')) as db:
                require(db.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
                        and db.execute('SELECT user,total FROM xp').fetchall() == [(100, 26)]
                        and db.execute('SELECT user,points FROM periods').fetchall() == [(100, 26)]
                        and db.execute('SELECT event,amount FROM xp_events ORDER BY amount').fetchall()
                        == [('vs:73:100:fixture:1', 1), ('voice:100:1', 25)], 'XP receipts')
            with closing(sqlite3.connect(folder / 'community_stats.sqlite3')) as db:
                expected = 'reserved' if notice in ('reserved', 'accepted') else 'sent'
                require(db.execute('PRAGMA integrity_check').fetchall() == [('ok',)] and
                        db.execute('SELECT member,state FROM welcome_reminder').fetchall()
                        == [(100, expected)], 'notice receipt')
            await self.live.socket.close()
            require(await self.owner.wait() == 0 and not await self.owner.stdout.read(), 'owner')
            await cleanup_group(self.owner.pid, force=False)
            self.groups.remove(self.owner.pid)
            print('DUAL', checkpoint, notice, 'prior_events', committed, 'xp 26 receipts 2 received',
                  before + after, 'notice', expected, 'connections 2 recovery_ms %.2f' % elapsed, flush=True)
        finally:
            for child in children:
                if child.returncode is None:
                    child.kill()
                    await child.wait()


async def main(limited):
    for fault in [('queued', 'waiting'), ('transaction', 'reserved'),
                  ('base', 'accepted'), ('both', 'sent')]:
        with tempfile.TemporaryDirectory() as folder:
            await Dual(folder, limited).run(fault)
            await exercise_lookup(Path(folder), fault[1])
    if limited:
        memory()


if __name__ == '__main__':
    asyncio.run(main(sys.argv[1:] == ['--limited']))
