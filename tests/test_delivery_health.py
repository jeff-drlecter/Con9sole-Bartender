import tempfile
import unittest
from pathlib import Path
from core.delivery_health import record, snapshot, source_condition
from core.rss_digest import DigestStore, DigestConfig
from test_rss_digest import ts

class DeliveryHealthTests(unittest.TestCase):
    def test_restart_failure_recovery_and_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'rss.db'
            store=DigestStore(path)
            self.assertEqual(snapshot(store),{})
            record(store,'ps','empty',obtained=True,now=10)
            record(store,'ps','source_failed',failed=True,now=20)
            record(store,'ps','attempting',now=30)
            row=snapshot(DigestStore(path))['ps']
            self.assertEqual(row['obtained'],10)
            self.assertEqual(row['failures'],1)
            self.assertNotIn('delivered',row)
            self.assertEqual(source_condition({'ps':row},['ps'],40,100),'failed')
            record(store,'xbox','empty',obtained=True,now=35)
            self.assertEqual(source_condition(snapshot(store),['ps','xbox'],40,100),'partial')
            record(store,'ps','obtained',obtained=True,now=40)
            self.assertEqual(snapshot(store)['ps']['last_failure'],20)
            self.assertEqual(snapshot(store)['ps']['failures'],0)
            self.assertEqual(source_condition(snapshot(store),['ps'],200,100),'stale')
            self.assertEqual(source_condition({},['ps'],200,100),'unknown')

    def test_empty_slot_does_not_reserve_later_article(self):
        with tempfile.TemporaryDirectory() as tmp:
            store=DigestStore(Path(tmp)/'rss.db'); cfg=DigestConfig.from_dict({})
            store.ingest('ps',[],ts(hour=10))
            self.assertEqual(store.schedule_result(cfg,{'ps'},ts(hour=18)),'outside_window')
            self.assertEqual(store.schedule_result(cfg,{'ps'},ts()),'empty')
            record(store,'schedule','empty',now=ts())
            self.assertIsNone(store.claim_batch(cfg,{'ps'},ts()))
            article=dict(key='a',title='PC update',summary='news',link='https://example.com/a',published=ts(minute=2))
            store.ingest('ps',[article],ts(minute=2))
            cfg.exclude_any=['PC']
            self.assertEqual(store.schedule_result(cfg,{'ps'},ts(minute=3)),'filtered_empty')
            cfg.exclude_any=[]
            batch=store.claim_batch(cfg,{'ps'},ts(minute=3))
            store.finish_batch(batch['slot'],'retry',ts(minute=3))
            self.assertEqual(store.schedule_result(cfg,{'ps'},ts(minute=3)),'retry')
            self.assertIsNone(store.claim_batch(cfg,{'ps'},ts(minute=3)))
            self.assertIsNotNone(store.claim_batch(cfg,{'ps'},ts(minute=5)))

class DeliveryPathTests(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_and_receipt_failure_never_resend(self):
        from types import SimpleNamespace as S
        from unittest.mock import AsyncMock, patch
        from cogs.rss_delivery import RSSDelivery
        import config
        with tempfile.TemporaryDirectory() as tmp:
            for failure in ('timeout','receipt'):
                store=DigestStore(Path(tmp)/(failure+'.db'));cfg=DigestConfig.from_dict({})
                store.ingest('ps',[],ts(hour=10))
                store.ingest('ps',[dict(key='a',title='news',summary='news',link='https://example.com/a',published=ts(hour=11))],ts(hour=11))
                cog=RSSDelivery(S());cog.errors={}
                channel=S(send=AsyncMock(side_effect=TimeoutError()) if failure=='timeout' else AsyncMock(return_value=S(id=7)))
                original=store.finish_batch
                if failure=='receipt': store.finish_batch=lambda *a: (_ for _ in ()).throw(OSError('fixture'))
                with patch('cogs.rss_delivery.time.time',return_value=ts()):
                    await cog.send_digest(channel,store,cfg,{'ps'},'',None)
                    await cog.send_digest(channel,store,cfg,{'ps'},'',None)
                self.assertEqual(channel.send.await_count,1)
                self.assertIn(store.batch_report()[0][1],('uncertain','sending'))
                if failure=='receipt': self.assertIn('health_write',cog.errors)

    async def test_stream_api_success_delivery_failure_then_recovery(self):
        from types import SimpleNamespace as S
        from unittest.mock import AsyncMock, patch
        from cogs.stream_alerts import StreamAlerts
        from core.twitch_alerts import AlertStore
        import asyncio
        with tempfile.TemporaryDirectory() as tmp:
            cog=StreamAlerts(S());cog.store=AlertStore(Path(tmp)/'streams.db')
            cog.store.add('tester','member');cog.store.state['enabled']=True
            entry=cog.store.state['entries']['tester'];entry['initialized']=True
            stream=dict(id='1',started_at='2026-11-15T00:00:00Z')
            cog.api=S(streams=AsyncMock(return_value={'tester':stream}),requests=1)
            cog.channel=lambda group:None
            cog.send_live=AsyncMock(side_effect=RuntimeError('fixture'))
            with patch('cogs.stream_alerts.time.time',return_value=1000):
                await cog.poll.coro(cog)
            health=cog.health_snapshot()['observations']
            self.assertEqual(health['api']['obtained'],1000)
            self.assertEqual(health['delivery']['result'],'partial_failure')
            cog.send_live=AsyncMock(return_value=None)  # Card posted, no opted-in viewers.
            with patch('cogs.stream_alerts.time.time',return_value=1400):
                await cog.poll.coro(cog)
            cog.send_live.assert_awaited_once()
            self.assertEqual(cog.health_snapshot()['observations']['delivery']['result'],'checked_current_batch')
            self.assertEqual(cog.last_error,'')
            self.assertEqual(snapshot(AlertStore(cog.store.path))['account:tester']['last_failure'],1000)

    async def test_observation_failure_does_not_control_receipts(self):
        from types import SimpleNamespace as S
        from unittest.mock import AsyncMock, patch
        from cogs.rss_delivery import RSSDelivery
        with tempfile.TemporaryDirectory() as tmp:
            store=DigestStore(Path(tmp)/'rss.db');cfg=DigestConfig.from_dict({})
            store.ingest('ps',[],ts(hour=10))
            store.ingest('ps',[dict(key='a',title='news',summary='news',link='https://example.com/a',published=ts(hour=11))],ts(hour=11))
            cog=RSSDelivery(S());channel=S(send=AsyncMock(return_value=S(id=9)))
            with patch('cogs.rss_delivery.record',side_effect=OSError('fixture')), patch('cogs.rss_delivery.time.time',return_value=ts()):
                await cog.send_digest(channel,store,cfg,{'ps'},'',None)
            self.assertEqual(store.batch_report()[0][1],'sent')
            self.assertIn('health_write',cog.errors)


class IntegrationHealthTests(unittest.TestCase):
    def test_scheduler_checks_preserve_failure_and_uncertainty_across_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            store=DigestStore(Path(tmp)/'rss.db')
            record(store,'schedule','uncertain',failed=True,pending=True,now=10)
            for result in ('uncertain','outside_window','retry'):
                record(store,'schedule',result,attempted=False,now=20)
                row=snapshot(DigestStore(store.path))['schedule']
                self.assertEqual(row['attempt'],10)
                self.assertEqual(row['failures'],1)
                self.assertTrue(row['pending'])
            record(store,'schedule','sent',delivered=True,pending=False,now=30)
            row=snapshot(store)['schedule']
            self.assertEqual(row['delivered'],30)
            self.assertEqual(row['failures'],0)
            self.assertFalse(row['pending'])

    def test_stream_pending_receipt_visible_without_observation_after_restart(self):
        from types import SimpleNamespace as S
        from cogs.stream_alerts import StreamAlerts
        from core.twitch_alerts import AlertStore
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'stream.db'
            store=AlertStore(path);store.add('fixture','member')
            store.state['entries']['fixture']['pending']={'stream':{'id':'123'},'channel':10,'reserved_at':100}
            store.save()
            cog=StreamAlerts(S());cog.store=AlertStore(path)
            before=path.read_bytes()
            row=cog.health_snapshot()['observations']['account:fixture']
            self.assertTrue(row['pending']);self.assertEqual(row['result'],'uncertain')
            self.assertNotIn('delivered',row)
            self.assertEqual(path.read_bytes(),before)


class DeliveryReportTests(unittest.TestCase):
    def test_every_source_is_reachable_and_failures_precede_healthy_rows(self):
        from core.delivery_health import format_health, health_page
        rows = {f"steam:{n:04d}": dict(result="obtained", attempt=1797000000,
                obtained=1797000001, delivered=1797000002) for n in range(24)}
        rows["xbox:schedule"] = dict(result="source_failed", failures=3)
        rows["zz:receipt_pending"] = dict(result="uncertain", pending=True)
        data = dict(observations=rows, collection=True, preview=False, delivery=True)
        summary = format_health(data)
        self.assertIn("待核對 1", summary)
        self.assertIn("連續失敗 1", summary)
        self.assertIn("xbox:schedule", summary)
        page, pages, first = health_page(data, 0)
        self.assertEqual(page, 0)
        self.assertGreater(pages, 1)
        self.assertIn("zz:receipt_pending", first[0])
        self.assertIn("xbox:schedule", first[1])
        self.assertIn("連續失敗 3", first[1])
        lines = [line for n in range(pages) for line in health_page(data, n)[2]]
        self.assertEqual(len(lines), len(rows))
        for key in rows:
            self.assertEqual(sum(f"`{key}`" in line for line in lines), 1)
        self.assertIn("<t:1797000002:R>", lines[-1])
        self.assertEqual(health_page(data, pages + 3)[0], pages-1)
        self.assertEqual(health_page(data, -1)[0], 0)

    def test_unavailable_is_not_zero_and_invalid_values_cannot_inject_text(self):
        from core.delivery_health import format_health, health_page
        for data in ({"read_error": True}, {"observations": {"api": None}},
                     {"observations": {"api": {"failures": -1}}}):
            summary = format_health(data)
            self.assertIn("不完整", summary)
            self.assertNotIn("待核對 0", summary)
        mixed = {"observations": {"hidden\n@everyone": {"result": "private raw error", "pending": True},
                                  "steam:1": {"result": "obtained", "attempt": float("inf")}}}
        rendered = format_health(mixed) + "".join(health_page(mixed, 0)[2])
        self.assertNotIn("@", rendered)
        self.assertNotIn("private", rendered)
        self.assertIn("待核對", rendered)
        self.assertIn("未知", rendered)

    def test_readonly_snapshot_with_reserved_characters(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmp:
            store = SimpleNamespace(path=Path(tmp) / "test?#1.db")
            import sqlite3
            with self.assertRaises(sqlite3.OperationalError):
                snapshot(store)
            self.assertEqual(list(Path(tmp).iterdir()), [])
            record(store, 'ps', 'obtained', obtained=True, now=10)
            self.assertEqual(snapshot(store)['ps']['obtained'], 10)
            self.assertEqual(list(Path(tmp).iterdir()), [store.path])

    def test_unresolved_receipts_are_not_limited_to_recent_eight_and_never_resent(self):
        from types import SimpleNamespace
        from cogs.rss_delivery import RSSDelivery
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'rss.db'
            store = DigestStore(path)
            with store.connect() as db:
                db.executemany("INSERT INTO digest_batches (slot,state) VALUES (?,?)",
                               [(f"slot-{n:02d}", "sent" if n else "uncertain") for n in range(12)])
            self.assertTrue(all(row[1] == "sent" for row in store.batch_report()))
            before = path.read_bytes()
            cog = SimpleNamespace(store=None, store_news=None, route_stores={"ps": store},
                                  sources=[], public_personal=False, errors={},
                                  digest_config=SimpleNamespace(enabled=True), store_news_public=False)
            result = RSSDelivery.health_snapshot(cog)
            self.assertTrue(result["observations"]["ps:receipt_pending"]["pending"])
            self.assertFalse(result["read_error"])
            self.assertEqual(path.read_bytes(), before)
            record(store, "schedule", "attempting")
            with store.connect() as db:
                db.execute("UPDATE delivery_observations SET body='{'")
            incomplete = RSSDelivery.health_snapshot(cog)
            self.assertTrue(incomplete["read_error"])
            self.assertTrue(incomplete["observations"]["ps:receipt_pending"]["pending"])
            path.unlink()
            result = RSSDelivery.health_snapshot(cog)
            self.assertTrue(result["read_error"])
            self.assertFalse(path.exists())

    def test_main_and_route_receipts_survive_damaged_observation_rows(self):
        from types import SimpleNamespace
        from cogs.rss_delivery import RSSDelivery
        with tempfile.TemporaryDirectory() as tmp:
            store = DigestStore(Path(tmp) / 'news.db')
            record(store, 'schedule', 'sent', delivered=True, now=100)
            with store.connect() as db:
                db.execute("INSERT INTO digest_batches (slot,state) VALUES ('old','sending')")
            cog = SimpleNamespace(store=store, store_news=None, route_stores={"pc": store},
                                  sources=[], public_personal=False, errors={},
                                  digest_config=SimpleNamespace(enabled=True), store_news_public=False)
            for key, raw in (('bad', None), (None, '{}'), (b'key', '{}'), ('bad', '['*2000 + ']'*2000)):
                with store.connect() as db:
                    db.execute("DELETE FROM delivery_observations WHERE key IS NOT 'schedule'")
                    if raw is not None:
                        db.execute("INSERT INTO delivery_observations VALUES (?,?)", (key, raw))
                result = RSSDelivery.health_snapshot(cog)
                self.assertEqual(result["read_error"], raw is not None)
                for prefix in ('', 'pc:'):
                    self.assertTrue(result["observations"][prefix+"receipt_pending"]["pending"])
                    self.assertEqual(result["observations"][prefix+"schedule"]["delivered"], 100)

    def test_malformed_stream_observation_preserves_pending_receipt(self):
        from types import SimpleNamespace
        from cogs.stream_alerts import StreamAlerts
        from core.twitch_alerts import AlertStore
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'stream.db'
            store = AlertStore(path)
            store.add('fixture', 'member')
            store.state['entries']['fixture']['pending'] = {'reserved_at': 100}
            cog = StreamAlerts(SimpleNamespace())
            cog.store = store
            record(store, 'account:fixture', 'live')
            for bad in ('null', '[]', '"broken"', '{"failures": -1}', '{"pending": "false"}'):
                with sqlite3.connect(path) as db:
                    db.execute("UPDATE delivery_observations SET body=?", (bad,))
                status = cog.health_snapshot()
                self.assertTrue(status["read_error"])
                self.assertTrue(status["observations"]["account:fixture"]["pending"])
