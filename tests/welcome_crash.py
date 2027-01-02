"""Exit during a synthetic SDK 429 wait, after the SQLite transaction commits."""
import asyncio
from datetime import datetime
import os
from pathlib import Path
import sys
from unittest.mock import patch


async def run():
    folder = Path(os.environ['DRINK_DATA_DIR']).resolve(strict=True)
    if not folder.name.startswith('c932-reminder-') or os.environ.get('STATS_DB_PATH'):
        raise RuntimeError('requires private fixture')
    snapshot = folder / 'crash.sqlite3'
    snapshot.touch(exist_ok=False)
    from tests import test_welcome_verification as fixture
    fixture.JOINED = datetime.fromisoformat(sys.argv[1])
    from tests.test_welcome_recovery import Recovery, q
    from features import welcome_verification

    # This child builds all REST fixtures locally. Its synthetic member join
    # matches the parent. No login or connection to any external server.
    trial = Recovery()
    await trial.asyncSetUp()
    await trial.listen()
    if trial.joiner.joined_at != fixture.JOINED:
        raise RuntimeError('wrong test membership')
    with q.connect_sqlite(q.STATS_DB) as source, q.connect_sqlite(snapshot) as target:
        source.backup(target)
    q.STATS_DB = welcome_verification.STATS_DB = snapshot
    defer = q.welcome_retry.defer

    def interrupt(*args):
        defer(*args)
        if trial.state() == 'retry_wait' and len(trial.calls) == 1 and not trial.created:
            os._exit(86)

    with patch.object(q.welcome_retry, 'defer', interrupt):
        await trial.step()
    raise RuntimeError('expected abrupt exit')


if __name__ == '__main__':
    asyncio.run(run())
