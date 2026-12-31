"""Only temporary Git histories, synthetic release receipts and local processes."""
import asyncio
import json
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import textwrap
import tomllib
from time import monotonic
import unittest
from unittest.mock import AsyncMock, Mock, patch

from features.resident_package import FILES, MODES, PATH, encode, unpack
from features.resident_search import ResidentSearch, check_capacity, validate_routes
from scripts import resident_release as release, voice_cutover as gate
from tests import resident_sender_reference as sender

A, B, C = (c * 40 for c in 'abc')
TERM = '相約開波'
ROOT = Path(__file__).resolve().parents[1]


def packet(target=B, before=A, route='約局'):
    return dict(schema=2, image=A, before=before, target=target, aliases={TERM: route},
                **dict.fromkeys(MODES, 'standard'))


class Installation(unittest.IsolatedAsyncioTestCase):
    async def test_reviewed_fly_configuration_starts_only_the_local_receiver(self):
        import bot

        config = tomllib.loads((ROOT / 'fly.toml').read_text())
        enabled = config['env']['RESIDENT_SEARCH']
        self.assertEqual(enabled, '1')
        for app, switch, expected in ((config['app'], enabled, True), (config['app'], '0', False),
                                      ('fixture', enabled, False)):
            with (self.subTest(app=app, switch=switch),
                  patch.dict(os.environ, FLY_APP_NAME=app, RESIDENT_SEARCH=switch, APP_COMMIT=A),
                  patch.object(bot, '_get_token', return_value='fixture'),
                  patch.object(bot, 'Bot') as client,
                  patch.object(ResidentSearch, 'serve') as serve):
                client.return_value.start = AsyncMock()
                await bot.main()
                client.return_value.start.assert_awaited_once_with('fixture')
                if expected:
                    serve.assert_called_once_with()
                    serve.return_value.__aenter__.assert_awaited_once()
                    owner = client.call_args.kwargs['resident']
                    self.assertEqual(owner.active, A)
                    self.assertIsNone(owner.worker)
                    self.assertIs(owner.capacity, check_capacity)
                else:
                    serve.assert_not_called()
                    client.assert_called_once_with()


class Sender(unittest.TestCase):
    def test_installed_sender_fails_closed_before_connecting(self):
        from features.resident_package import ENDPOINT
        self.assertEqual(sender.ENDPOINT, ENDPOINT)
        cmd = release.sender_args(encode(packet()), A)
        self.assertEqual(cmd[4], '/usr/local/bin/resident-sender')
        image, packed, digest = cmd[-3:]
        with (patch.object(sender.posix, 'environ', {b'APP_COMMIT': A.encode(), b'RESIDENT_SEARCH': b'1'}),
              patch.object(sender.socket, 'socket') as make):
            for data in ((B, packed, digest), (image, packed, '0' * 64), (image, packed + '00', digest),
                         release.sender_args(b'x' * 4097, A)[-3:], release.sender_args(b'status\nstatus', A)[-3:]):
                with self.assertRaises(ValueError):
                    sender.deliver(*data)
            with patch.dict(sender.posix.environ, {b'RESIDENT_SEARCH': b'0'}), self.assertRaises(ValueError):
                sender.deliver(image, packed, digest)
            make.assert_not_called()

    def test_peer_before_send_exact_readback_and_bounded_reply(self):
        with (patch.object(sender.posix, 'environ', {b'APP_COMMIT': A.encode(), b'RESIDENT_SEARCH': b'1'}),
              patch.object(sender.socket, 'SO_PEERCRED', 17, create=True),
              patch.object(sender.socket, 'socket') as make):
            args = release.sender_args(b'status', A)[-3:]
            conn = make.return_value
            conn.getsockopt.return_value = struct.pack('3i', 42, 10000, 10001)
            with self.assertRaisesRegex(ValueError, 'wrong owner'):
                sender.deliver(*args)
            conn.sendall.assert_not_called()
            conn.getsockopt.return_value = struct.pack('3i', 42, 10001, 10001)
            conn.recv.side_effect = [b'par', b'tial\n', b'']
            self.assertEqual(sender.deliver(*args), b'partial\n')
            conn.sendall.assert_called_once_with(b'status\n')
            for data in (b'', b'partial', b'one\ntwo\n', b'x' * 256):
                conn.recv.side_effect = [data, b'']
                with self.assertRaises(ValueError):
                    sender.deliver(*args)

    def test_marker_only_after_process_success(self):
        args = release.sender_args(b'status', A)
        for code in (0, 1):
            done = subprocess.run(args[:4] + ['/bin/sh', '-c', 'exit ' + str(code)], capture_output=True)
            self.assertEqual(done.returncode, code)
            self.assertEqual(done.stdout, b'guard-exited-zero\n' if not code else b'')


class Package(unittest.TestCase):
    def test_baked_file_and_live_dictionary(self):
        # Use the actual startup loader, including all private panel settings.
        with patch.dict(os.environ, APP_COMMIT=A):
            owner = ResidentSearch.installed()
        self.assertEqual(owner.image, A)
        self.assertEqual(set(owner.modes), set(MODES))
        self.assertEqual(owner.baked, unpack((ROOT / PATH).read_bytes())['aliases'])
        self.assertEqual(unpack(encode(packet()), envelope=True), packet())

    def test_refuse_other_shapes_code_and_unsupported_versions(self):
        for obj in (dict(packet(), schema=True), dict(packet(), schema=1),
                    dict(packet(), script='anything'), packet(target=A),
                    packet(target='0'*40), packet(route='admin'), packet(route=''),
                    dict(packet(), aliases={'<@123>': '約局'})):
            with self.subTest(obj=obj), self.assertRaises(ValueError):
                unpack(encode(obj), envelope=True)
        for raw in (b' ' * 4097, b'{"schema":1,"schema":1,"aliases":{}}', b'null'):
            with self.assertRaises(ValueError):
                unpack(raw)

    def test_tonight_layout_is_a_permutation_not_text_or_a_destination(self):
        from features.resident_package import TONIGHT_BLOCKS, TONIGHT_LAYOUTS, mode_index, package

        def read(feature, layout, order='standard'):
            def load(path):
                if path == FILES[feature]:
                    return encode(dict(schema=1, mode=order, layout=layout))
                return (ROOT / path).read_bytes()
            return package(load)

        self.assertEqual(len(TONIGHT_LAYOUTS), 48)
        for index, (key, (order, blocks)) in enumerate(TONIGHT_LAYOUTS.items()):
            self.assertEqual(mode_index('tonight', key), index)
            self.assertEqual(read('tonight', blocks, order)['tonight'], key)
            self.assertEqual(unpack(encode(dict(packet(), tonight=key)), envelope=True)['tonight'], key)
        for layout in (None, 'mode', [], [True]*4, [{}]*4, ['time']*4,
                       [*TONIGHT_BLOCKS, 'link'], [*TONIGHT_BLOCKS[:-1], '@everyone']):
            with self.subTest(layout=layout), self.assertRaises(ValueError):
                read('tonight', layout)
        with self.assertRaises(ValueError):
            read('bar', TONIGHT_BLOCKS)
        with self.assertRaises(ValueError):
            unpack(encode(dict(packet(), tonight='standard:places,time,mode,link')), envelope=True)

    def test_private_presets_are_bounded_and_canonical(self):
        from features.resident_package import BAR_PRESETS, TONIGHT_PRESETS, mode_index, package

        def select(name, **options):
            raw = encode(dict({'schema': 1, 'mode': 'standard'}, **options))
            return package(lambda p: raw if p == FILES[name] else (ROOT / p).read_bytes())[name]

        self.assertEqual((len(BAR_PRESETS), len(TONIGHT_PRESETS)), (36, 96))
        self.assertEqual([mode_index('bar', k) for k in ('standard', 'tonight_first')], [0, 1])
        for n, (key, (mode, copy, highlight)) in enumerate(BAR_PRESETS.items()):
            self.assertEqual(select('bar', mode=mode, copy=copy, highlight=highlight), key)
            self.assertEqual(mode_index('bar', key), n)
            self.assertEqual(unpack(encode(dict(packet(), bar=key)), envelope=True)['bar'], key)
        for n, (key, (mode, layout, size)) in enumerate(TONIGHT_PRESETS.items()):
            self.assertEqual(select('tonight', mode=mode, layout=layout, page_size=size), key)
            self.assertEqual(mode_index('tonight', key), n)
            self.assertEqual(unpack(encode(dict(packet(), tonight=key)), envelope=True)['tonight'], key)
        for name, options in [('bar', {'mode': 'standard:guide:tonight'}), ('bar', {'copy': '@everyone'}),
                              ('bar', {'highlight': 'admin_tool'}), ('bar', {'copy': []}),
                              ('bar', {'url': 'https://example.invalid'}), ('bar', {'page_size': 5}),
                              ('tonight', {'highlight': 'tonight'}), ('club', {'copy': 'guide'}),
                              *(('tonight', {'page_size': x}) for x in [None, False, 5.0, '5', 0, 11])]:
            with self.subTest(name=name, options=options), self.assertRaises(ValueError):
                select(name, **options)
        for changes in (dict(tonight='soonest:10'), dict(bar='standard:guide:admin_tool'),
                        dict(bar='room_first:standard:standard')):
            with self.assertRaises(ValueError):
                unpack(encode(dict(packet(), **changes)), envelope=True)

    def test_numeric_bounds_stay_local_to_each_worker_slot(self):
        from features.resident_search import WORKER

        def call(*values):
            return subprocess.run(['/bin/sh', str(WORKER), '-1', *map(str, values)],
                                  input=b'1 1\n2 3\n', capture_output=True, timeout=2, env={})

        highest = call(95, 1, 35, 4)
        self.assertEqual((highest.returncode, highest.stdout), (0, b'[1,95]\n[2,35]\n'))
        for values in [(96, 1, 35), (0, 2, 0), (0, 0, 36), (0, 0, 0, 5), (0, 0, 0, -1)]:
            with self.subTest(values=values):
                result = call(*values)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(result.stdout)

    def test_no_replacement_of_existing_routes(self):
        for word in ('公會', '聯盟戰棋', '今晚有空', '每日任務'):
            with self.assertRaises(ValueError):
                validate_routes({word: '約局'})

    def test_envelope_rejects_missing_or_cross_feature_settings(self):
        for key in MODES:
            missing = packet()
            missing.pop(key)
            for data in (missing, dict(packet(), **{key: True}), dict(packet(), **{key: 'admin'}),
                         dict(packet(), **{key: ['standard']})):
                with self.subTest(key=key), self.assertRaises(ValueError):
                    unpack(encode(data), envelope=True)

    def test_vm_and_container_memory_limits(self):
        def read(path):
            return metrics[path.name]
        metrics = {'memory.max': str(256 << 20), 'memory.current': str(192 << 20),
                   'memory.swap.current': '0'}
        with patch.object(Path, 'read_text', read), patch.object(Path, 'exists', return_value=True):
            check_capacity()
            metrics['memory.swap.current'] = '1'
            with self.assertRaises(ValueError):
                check_capacity()
            metrics['memory.swap.current'] = '0'
            metrics['memory.current'] = str(193 << 20)
            with self.assertRaises(ValueError):
                check_capacity()
            metrics.update({'memory.max': 'max', 'meminfo': 'MemTotal: 235000 kB\nMemAvailable: 70000 kB\nSwapTotal: 0 kB'})
            check_capacity()
            metrics['meminfo'] = 'MemTotal: 235000 kB'
            with self.assertRaises(ValueError):
                check_capacity()


class Swap(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.owner = ResidentSearch(A)
        self.addAsyncCleanup(self.owner.close)

    async def test_all_twenty_numeric_slots_round_trip(self):
        from features.resident_package import TARGETS
        aliases = {'相約開波' + chr(0x4e00 + i): TARGETS[i % len(TARGETS)] for i in range(16)}
        from features.resident_package import TONIGHT_MODES
        with self.assertRaisesRegex(ValueError, 'one changed feature'):
            await self.owner.install(dict(packet(), aliases=aliases, tonight=TONIGHT_MODES[-1]))
        await self.owner.install(dict(packet(), aliases=aliases))
        self.assertEqual(self.owner.active, B)
        await self.owner.install(dict(packet(C, B), aliases=aliases, tonight=TONIGHT_MODES[-1]))
        self.assertEqual(await self.owner.resolve('', feature='tonight'), TONIGHT_MODES[-1])
        for word, value in reversed(list(aliases.items())):
            self.assertEqual(await self.owner.resolve(word), value)
        self.assertEqual(self.owner.active, C)

    async def test_only_one_of_two_contenders_can_advance(self):
        outcomes = await asyncio.gather(self.owner.install(packet()), self.owner.install(packet(C)),
                                        return_exceptions=True)
        self.assertEqual(sum(isinstance(x, ValueError) for x in outcomes), 1)
        self.assertEqual(await self.owner.resolve(TERM), '約局')
        with self.assertRaises(ValueError):
            await self.owner.install(dict(packet(C, self.owner.active), image='d'*40))
        self.assertIsNone(await self.owner.resolve('私人未知搜尋'))

    async def test_retains_previous_active_generation_and_rejects_replay(self):
        await self.owner.install(packet())
        old = self.owner.worker
        await self.owner.install(packet(C, B, '公會'))
        self.assertEqual(await self.owner.resolve(TERM), '公會')
        new = self.owner.worker
        new.kill()
        await new.wait()
        self.assertEqual(await self.owner.resolve(TERM), '約局')
        self.assertIs(self.owner.worker, old)
        with self.assertRaises(ValueError):
            await self.owner.install(packet(C, B, '公會'))
        await self.owner.close()
        self.assertIsNotNone(old.returncode)
        self.assertEqual(self.owner.active, A)

    async def test_memory_pressure_during_preparation_keeps_working_version(self):
        await self.owner.install(packet())
        self.owner.capacity = Mock(side_effect=[None, ValueError('stop')])
        with self.assertRaises(ValueError):
            await self.owner.install(packet(C, B))
        self.assertEqual(self.owner.active, B)
        self.assertEqual(await self.owner.resolve(TERM), '約局')

    async def test_first_lookup_after_exit_uses_previous_dictionary(self):
        await self.owner.install(packet())
        await self.owner.install(dict(packet(C, B), aliases={'齊齊來玩': '公會'}))
        self.assertIsNone(await self.owner.resolve(TERM))
        child = self.owner.worker
        child.kill()
        await child.wait()
        self.assertEqual(await self.owner.resolve(TERM), '約局')
        self.assertEqual(self.owner.active, B)

    async def test_noop_or_multifeature_delivery_cannot_displace_active_version(self):
        await self.owner.install(packet())
        for changes in ({}, dict(bar='tonight_first', club='mine_first'),
                        dict(tonight='soonest', aliases={})):
            with self.assertRaises(ValueError):
                await self.owner.install(dict(packet(C, B), **changes))
        self.assertEqual(self.owner.active, B)
        self.assertEqual(await self.owner.resolve(TERM), '約局')

    async def test_unusable_worker_never_becomes_active(self):
        with patch('features.resident_search.WORKER', ROOT / 'missing-worker.py'):
            with self.assertRaises((ValueError, OSError)):
                await self.owner.install(packet())
        self.assertIsNone(self.owner.worker)
        self.assertEqual(self.owner.active, A)


class GitPlan(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.git('init', '-q')
        self.file = self.root / PATH
        self.file.parent.mkdir()
        for path in FILES.values():
            (self.root / path).write_bytes(encode({'schema': 1, 'mode': 'standard'}))
        self.file.write_bytes(encode({'schema': 1, 'aliases': {}}))
        self.base = self.commit()
        self.file.write_bytes(encode({'schema': 1, 'aliases': {TERM: '約局'}}))
        self.target = self.commit()
        self.env = dict(RESIDENT_ENABLED='1', RESIDENT_BEFORE=self.base, REQUEST='ordinary',
                        GITHUB_REPOSITORY='jeff-drlecter/Con9sole-Bartender', GITHUB_REF_PROTECTED='true',
                        IMAGE='registry.fly.io/con9sole-bartender:git-' + self.base,
                        GITHUB_EVENT_NAME='push', GITHUB_REF='refs/heads/main', GITHUB_SHA=self.target,
                        GITHUB_RUN_ID='7', GITHUB_RUN_ATTEMPT='1', MACHINE='abc', RUNNER_TEMP=str(self.root))
        self.enterContext(patch.object(release, 'git', self.git))

    def git(self, *args):
        return subprocess.check_output(['git', '-c', 'user.name=fixture', '-c', 'user.email=test@example.invalid',
                                        '-c', 'commit.gpgsign=false', *args], cwd=self.root, timeout=5,
                                       env={'PATH': os.environ['PATH'], 'GIT_CONFIG_NOSYSTEM': '1',
                                            'GIT_CONFIG_GLOBAL': os.devnull})

    def commit(self):
        self.git('add', '.')
        self.git('commit', '-qm', 'fixture')
        return self.git('rev-parse', 'HEAD').decode().strip()

    def test_exact_blob_from_git_and_default_image(self):
        self.file.write_text('invalid working copy')
        wire = release.plan(self.env)
        self.assertEqual(unpack(wire, envelope=True), dict(packet(), image=self.base,
                                                          before=self.base, target=self.target))
        for change in (dict(RESIDENT_ENABLED=''), dict(GITHUB_EVENT_NAME='workflow_dispatch')):
            self.assertIsNone(release.plan(self.env | change))
        for change in (dict(REQUEST='emergency'), dict(GITHUB_SHA=self.base), dict(GITHUB_REF='refs/heads/test')):
            with self.assertRaises(ValueError):
                release.plan(self.env | change)

    def test_protection_and_repository_must_be_explicit(self):
        for key in ('GITHUB_REF_PROTECTED', 'GITHUB_REPOSITORY'):
            for value in (None, 'false', 'other'):
                env = self.env.copy()
                if value is None:
                    env.pop(key)
                else:
                    env[key] = value
                with self.assertRaises(ValueError):
                    release.plan(env)

    def test_mixed_or_skipped_image_change_cannot_hot_swap(self):
        (self.root / 'bot.py').write_text('# changed')
        mixed = self.commit()
        with self.assertRaises(ValueError):
            release.plan(dict(self.env, GITHUB_SHA=mixed))
        self.assertIsNone(release.plan(dict(self.env, RESIDENT_BEFORE=self.target, GITHUB_SHA=mixed)))
        self.file.write_bytes(encode({'schema': 1, 'aliases': {}}))
        with self.assertRaises(ValueError):
            release.plan(dict(self.env, RESIDENT_BEFORE=mixed, GITHUB_SHA=self.commit()))

    def test_successive_single_file_git_releases_and_rollback_from_loaded_image(self):
        targets = [self.target]
        packets = [unpack(release.plan(self.env), envelope=True)]
        for key in MODES:
            (self.root / FILES[key]).write_bytes(encode({'schema': 1, 'mode': MODES[key]}))
            target = self.commit()
            # Read unchanged settings from this commit, never the worktree.
            self.file.write_text('not the committed blob')
            raw = release.plan(dict(self.env, RESIDENT_BEFORE=targets[-1], GITHUB_SHA=target))
            packets.append(unpack(raw, envelope=True))
            self.file.write_bytes(encode({'schema': 1, 'aliases': {TERM: '約局'}}))
            targets.append(target)
        self.assertEqual(packets[-1], {**packet(), **MODES, 'image': self.base,
                                       'before': targets[-2], 'target': targets[-1]})

        async def replay():
            owner = ResidentSearch(self.base)
            try:
                for data in packets:
                    await owner.install(data)
                self.assertIsNone(await owner.resolve('bar'))
                self.assertEqual(await owner.resolve('', feature='bar'), 'tonight_first')
                child = owner.worker
                child.kill()
                await child.wait()
                self.assertEqual(await owner.resolve('', feature='bar'), 'standard')
                self.assertEqual(await owner.resolve('', feature='club'), 'mine_first')
                self.assertEqual(await owner.resolve('', feature='tonight'), 'soonest')
                self.assertEqual(await owner.resolve(TERM), '約局')
                self.assertEqual(owner.active, targets[-2])
            finally:
                await owner.close()

        asyncio.run(replay())

    def test_rejected_preset_cannot_ride_an_unrelated_image_push(self):
        club = self.root / FILES['club']
        club.write_bytes(encode({'schema': 1, 'mode': 'soonest'}))
        invalid = self.commit()
        with self.assertRaisesRegex(ValueError, 'unsupported preset'):
            release.plan(dict(self.env, RESIDENT_BEFORE=self.target, GITHUB_SHA=invalid))
        (self.root / 'bot.py').write_text('# unrelated image release')
        image = dict(self.env, RESIDENT_BEFORE=invalid, GITHUB_SHA=self.commit())
        for options in ({}, {'RESIDENT_ENABLED': ''}, {'GITHUB_EVENT_NAME': 'workflow_dispatch'}):
            with self.assertRaisesRegex(ValueError, 'unsupported preset'):
                release.plan(image | options)
        club.write_bytes(encode({'schema': 1, 'mode': 'standard'}))
        corrected = self.commit()
        self.assertIsNone(release.plan(dict(image, GITHUB_EVENT_NAME='workflow_dispatch',
                                            GITHUB_SHA=corrected)))

    def test_tonight_layout_only_from_committed_file_then_restore(self):
        path = self.root / FILES['tonight']
        path.write_bytes(encode(dict(schema=1, mode='standard', layout=['places', 'time', 'tags', 'mode'])))
        target = self.commit()
        path.write_bytes(encode(dict(schema=1, mode='standard')))
        raw = release.plan(dict(self.env, RESIDENT_BEFORE=self.target, GITHUB_SHA=target))
        self.assertEqual(unpack(raw, envelope=True)['tonight'], 'standard:places,time,tags,mode')
        restore = self.commit()
        raw = release.plan(dict(self.env, RESIDENT_BEFORE=target, GITHUB_SHA=restore))
        self.assertEqual(unpack(raw, envelope=True)['tonight'], 'standard')
        path.write_bytes(encode(dict(schema=1, mode='standard', layout=['time','places','mode','tags'])))
        with self.assertRaises(ValueError):
            release.plan(dict(self.env, RESIDENT_BEFORE=restore, GITHUB_SHA=self.commit()))

    def test_card_and_page_delivery_use_real_git_one_file_per_snapshot(self):
        initial = unpack(release.plan(self.env), envelope=True)
        previous = self.target
        steps = [
            ('bar', dict(mode='room_first', copy='guide', highlight='tempvc')),
            ('tonight', dict(mode='soonest', page_size=5)),
            ('bar', dict(mode='standard')),
            ('tonight', dict(mode='standard')),
        ]
        expected = [('room_first:guide:tempvc', 'standard'), ('room_first:guide:tempvc', 'soonest:5'),
                    ('standard', 'soonest:5'), ('standard', 'standard')]
        packets = []
        for (name, options), pair in zip(steps, expected):
            (self.root / FILES[name]).write_bytes(encode(dict(schema=1, **options)))
            current = self.commit()
            wire = release.plan(dict(self.env, RESIDENT_BEFORE=previous, GITHUB_SHA=current))
            data = unpack(wire, envelope=True)
            self.assertEqual((data['bar'], data['tonight']), pair)
            packets.append(data)
            previous = current

        async def replay():
            owner = ResidentSearch(self.base)
            try:
                await owner.install(initial)
                for data, pair in zip(packets, expected):
                    await owner.install(data)
                    self.assertEqual(owner.active, data['target'])
                    self.assertEqual(await owner.resolve('', feature='bar'), pair[0])
                    self.assertEqual(await owner.resolve('', feature='tonight'), pair[1])
                    self.assertEqual(await owner.resolve(TERM), '約局')
                with self.assertRaises(ValueError):
                    await owner.install(packets[0])
            finally:
                await owner.close()
        asyncio.run(replay())
        for name, defaults in [('bar', dict(copy='standard', highlight='standard')),
                               ('tonight', dict(page_size=10))]:
            (self.root / FILES[name]).write_bytes(encode(dict(schema=1, mode='standard', **defaults)))
            current = self.commit()
            with self.assertRaisesRegex(ValueError, 'unchanged feature'):
                release.plan(dict(self.env, RESIDENT_BEFORE=previous, GITHUB_SHA=current))
            previous = current

    def test_format_only_change_stops_before_cutover(self):
        self.file.write_bytes(self.file.read_bytes() + b' ')
        with self.assertRaises(ValueError):
            release.plan(dict(self.env, RESIDENT_BEFORE=self.target, GITHUB_SHA=self.commit()))

    def test_reject_invalid_preset_mixed_files_and_unrecognized_release(self):
        previous = self.target
        for changes in ({'bar': 'soonest'}, {'bar': 'standard', 'club': 'mine_first'},
                        {'extra': 'tonight_first'}):
            for name, mode in changes.items():
                (self.root / 'releases' / (name + '.json')).write_bytes(encode({'schema': 1, 'mode': mode}))
            target = self.commit()
            with self.assertRaises(ValueError):
                release.plan(dict(self.env, RESIDENT_BEFORE=previous, GITHUB_SHA=target))
            previous = target

    def test_real_pair_consumed_before_one_feature_exec_and_readback(self):
        snapshot = 'f' * 64
        with patch.object(gate, 'check', side_effect=lambda *args: monotonic()) as checks:
            gate.run(self.env, ['preflight'])
            reply = encode({'active': self.target, 'image': self.base}).decode() + '\nguard-exited-zero\n'
            result = subprocess.CompletedProcess([], 0, encode({'stdout': reply}), b'')
            wire = release.plan(self.env)
            with (patch.object(release, 'plan', return_value=wire),
                  patch.object(subprocess, 'run', return_value=result) as send,
                  patch.object(os, 'execvp') as image):
                release.release(self.env, 'apply', snapshot)
                self.assertEqual([call.args[0] for call in checks.call_args_list],
                                 ['preflight', 'manual', 'after-backup'])
                self.assertEqual(checks.call_args.args[-1], snapshot)
                with self.assertRaises(FileExistsError):
                    release.release(self.env, 'apply', snapshot)
                self.assertEqual(send.call_count, 1)
                self.assertEqual(send.call_args.args[0][:3], ['flyctl', 'machine', 'exec'])
                release.release(self.env, 'verify')
                image.assert_not_called()

    def test_unconfirmed_feature_cannot_apply_or_fall_back(self):
        wire = release.plan(self.env)
        with (patch.object(release, 'plan', return_value=wire),
              patch.object(subprocess, 'run') as send, patch.object(os, 'execvp') as image,
              patch.object(gate, 'check', side_effect=[monotonic(), gate.Hold('probe_unavailable')]) as checks):
            gate.run(self.env, ['preflight'])
            with self.assertRaises(gate.Hold):
                release.release(self.env, 'apply', 'e'*64)
            self.assertEqual(checks.call_args.args[0], 'manual')
            with self.assertRaises(FileExistsError):
                release.release(self.env, 'apply', 'e'*64)
            send.assert_not_called()
            image.assert_not_called()

    def test_busy_or_expired_final_check_never_delivers(self):
        wire = release.plan(self.env)
        with patch.object(release, 'plan', return_value=wire), patch.object(subprocess, 'run') as send:
            for attempt, stop in enumerate([gate.Hold('occupied'), monotonic()-10], 1):
                env = dict(self.env, GITHUB_RUN_ATTEMPT=str(attempt))
                with patch.object(gate, 'check', side_effect=[monotonic(), monotonic(), stop]):
                    gate.run(env, ['preflight'])
                    with self.assertRaises(gate.Hold):
                        release.release(env, 'apply', 'e'*64)
            send.assert_not_called()

    def test_uncertain_reply_is_not_retried(self):
        wire = release.plan(self.env)
        with (patch.object(release, 'plan', return_value=wire),
              patch.object(gate, 'check', side_effect=lambda *args: monotonic()),
              patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired('exec', 5)) as send):
            gate.run(self.env, ['preflight'])
            with self.assertRaises(subprocess.TimeoutExpired):
                release.release(self.env, 'apply', 'e'*64)
            with self.assertRaises(FileExistsError):
                release.release(self.env, 'apply', 'e'*64)
            self.assertEqual(send.call_count, 1)

    def test_actual_cutover_shell_exits_with_feature_status_never_updates_image(self):
        workflow = (ROOT / '.github/workflows/fly-deploy.yml').read_text()
        section = workflow.split('- name: Deploy to Fly.io', 1)[1].split('\n      - name:', 1)[0]
        script = textwrap.dedent(section.split('run: |\n', 1)[1])
        script = script.replace('${{ steps.existing.outputs.machine }}', 'abc')
        stub = self.root / 'python'
        stub.write_text("""#!/bin/sh
case "$1 $2" in
  "scripts/preflight_release.py --compare") echo snapshot ;;
  "-m scripts.resident_release")
     test "$3 $4" = "apply snapshot" || exit 8
     echo feature >> trace
     exit "$RESULT" ;;
  *) echo unexpected >> trace; exit 9 ;;
esac
""")
        stub.chmod(0o700)
        for route, code in [('feature', 0), ('feature', 19), ('', 1), ('unknown', 1)]:
            trace = self.root / 'trace'
            trace.unlink(missing_ok=True)
            env = dict(self.env, RESIDENT_ROUTE=route, PATH=str(self.root), RESULT=str(code))
            result = subprocess.run(['/bin/bash', '-ec', script], cwd=self.root, env=env, timeout=4)
            self.assertEqual(result.returncode, code)
            self.assertEqual(trace.read_text() if trace.exists() else '', 'feature\n' if route == 'feature' else '')
