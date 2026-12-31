"""Two short-lived CI jobs, one synthetic restored machine, no external service."""
import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
import zlib

from .delivery import Authority, SignedSwitch, context, issue
from .handoff import A, B, BASE, ROOT, Switch
from .journal import SnapshotMismatch


def check(ok, reason):
    if not ok:
        raise AssertionError(reason)


def rows():
    return [SimpleNamespace(score=2, path='x → y'), SimpleNamespace(score=2, path='x')]


def paths(root):
    history, guard = root / 'data' / 'history.db', root / 'local' / 'guard.db'
    for path in history, guard:
        path.parent.mkdir(parents=True)
    return history, guard


async def capture(owner, files):
    tip = owner.checkpoint()
    await owner.close()
    return tip, [zlib.compress(path.read_bytes()).hex() for path in files]


async def produce(scope, root):
    files = paths(root)
    db, guard = files
    authority = Authority(scope, *issue(scope))
    _, other = issue(scope)
    owner = await SignedSwitch.recover(BASE, db, witness=guard, create=True,
                                       authority=authority, expected=None)
    images = []
    try:
        for receipt in (A, B):
            raw = (ROOT / Path(receipt.path).name).read_bytes()
            before = owner.checkpoint()
            for invalid in (other, authority.signatures[::-1], (b'', b'')):
                owner.authority = replace(authority, signatures=invalid)
                try:
                    with patch.object(Switch, '_start', side_effect=AssertionError('invalid signer started')):
                        await owner.install(receipt, raw)
                except ValueError as exc:
                    check(str(exc) == 'unverified release' and owner.checkpoint() == before,
                          'invalid signature consumed a version')
                else:
                    raise AssertionError('invalid signature passed')
                finally:
                    owner.authority = authority
            await owner.install(receipt, raw)
            check(owner.active == receipt.digest, 'promotion')
            tip, image = await capture(owner, files)
            images.append(image)
            owner = await SignedSwitch.recover(BASE, db, witness=guard, authority=authority, expected=tip)
        sample = rows()
        check(await owner.order(sample) == sample[::-1], 'B not live')
        await owner.current.close()
        check(await owner.order(sample) == sample and owner.active == A.digest, 'failed rollback')
        tip, image = await capture(owner, files)
        images.append(image)
    finally:
        await owner.close()
    # The receiving job must never accept a key or latest tip from an image.
    anchor = [list(scope), authority.public.hex(), tip]
    backup = [[sig.hex() for sig in authority.signatures], images]
    return [json.dumps(x, separators=(',', ':')).encode().hex() for x in (anchor, backup)]


def unpack(encoded):
    # Bounded synthetic SQLite files only, no archive paths or executable data.
    dec = zlib.decompressobj()
    raw = dec.decompress(bytes.fromhex(encoded), 65537)
    check(len(raw) <= 65536 and dec.eof and not dec.unused_data, 'invalid snapshot')
    return raw


async def restore(scope, root, anchor, backup):
    check(0 < len(anchor) < 4096 and 0 < len(backup) < 48000, 'missing job output')
    saved_scope, public, tip = json.loads(bytes.fromhex(anchor))
    check(list(scope) == saved_scope, 'different job or revision')
    signatures, images = json.loads(bytes.fromhex(backup))
    check(len(signatures) == 2 and len(images) == 3, 'incomplete trial')
    authority = Authority(scope, bytes.fromhex(public), tuple(bytes.fromhex(s) for s in signatures))
    files = paths(root)
    db, guard = files
    for index, image in enumerate(images):
        for path, compressed in zip(files, image, strict=True):
            path.write_bytes(unpack(compressed))
        if index < 2:
            # Show the local pair is internally coherent, then prove the trusted
            # off-machine record stops it before any worker or member operation.
            from .journal import Journal
            policy = SignedSwitch(BASE, authority=authority, expected=tip).policy
            local = Journal(db, policy, witness=guard)
            try:
                check(local.live[-1] == index, 'wrong original worker')
            finally:
                local.db.close()
            with patch.object(Switch, '_start', side_effect=AssertionError('stale worker started')):
                try:
                    await SignedSwitch.recover(BASE, db, witness=guard, authority=authority, expected=tip)
                except SnapshotMismatch as exc:
                    check(str(exc) == 'external checkpoint mismatch', 'wrong rejection')
                else:
                    raise AssertionError('old pair passed')
            continue
        owner = await SignedSwitch.recover(BASE, db, witness=guard, authority=authority, expected=tip)
        try:
            sample = rows()
            check(owner.active == A.digest and await owner.order(sample) == sample, 'wrong restored rank')
            check(owner.used == {A.digest, B.digest}, 'lost replay history')
        finally:
            await owner.close()


async def main(phase, *fields):
    from resident_gateway_trial import budget, offline
    sys.addaudithook(offline)
    budget('external-start')
    scope = context(*fields)
    with tempfile.TemporaryDirectory() as tmp:
        if phase == 'produce':
            anchor, backup = await produce(scope, Path(tmp))
            print('anchor=' + anchor)
            print('backup=' + backup)
            print('ISSUER verified=2 rejected=6 invalid_workers=0 promoted=2 rollback=A')
        elif phase == 'restore':
            await restore(scope, Path(tmp), os.environ['ANCHOR'], os.environ['BACKUP'])
            print('OFFHOST stale_pairs_blocked=2 stale_workers=0 latest=A retained_attempts=2')
        else:
            raise ValueError('unknown phase')
    budget('external-end')


if __name__ == '__main__':
    asyncio.run(main(*sys.argv[1:]))
