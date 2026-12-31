"""Spawned only by the lab test with a disposable, initially absent database."""
import asyncio
import os
from pathlib import Path
import sys


async def crash(phase, path, witness):
    from rank_lab.handoff import A, B, BASE, ROOT, Switch
    from types import SimpleNamespace

    owner = await Switch.recover(BASE, path, witness=witness, create=True)
    try:
        await owner.install(A, (ROOT / 'a.rank').read_bytes())
        record = owner._record

        def boundary(action, digest):
            if action == 'ok' and digest == B.digest and phase == 'before':
                os._exit(73)
            record(action, digest)
            if (action == 'ok' and phase == 'after' or action == 'drop' and phase == 'rollback') and digest == B.digest:
                os._exit(73)

        owner._record = boundary
        await owner.install(B, (ROOT / 'b.rank').read_bytes())
        await owner.current.close()
        await owner.order([SimpleNamespace(score=2, path='item')] * 2)
        raise AssertionError('missed crash boundary')
    finally:
        await owner.close()


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    asyncio.run(crash(*sys.argv[1:]))
