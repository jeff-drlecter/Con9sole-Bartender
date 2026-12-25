import io
import json
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock,MagicMock,patch
import zipfile
import discord
from features.permission_audit import permissions,role_permissions,collect,archive,overwrite_rows,analyze
from cogs.permission_audit import PermissionAudit


def role(rid,**flags):
    return {'id':str(rid),'name':str(rid),'permissions':permissions(discord.Permissions(**flags).value)}


def ow(rid,kind='role',allow=None,deny=None):
    return {'id':str(rid),'type':kind,'allow':permissions(discord.Permissions(**(allow or {})).value),'deny':permissions(discord.Permissions(**(deny or {})).value)}


class Calculations(unittest.TestCase):
    def test_role_allow_wins_over_other_role_deny_but_member_not_assumed(self):
        roles=[role(1,view_channel=True),role(2),role(3)]
        channel={'overwrites':[ow(2,deny={'send_messages':True}),ow(3,allow={'send_messages':True}),ow(9,'member',deny={'send_messages':True})]}
        self.assertTrue(role_permissions(roles,channel,1,[2,3]).send_messages)
        self.assertFalse(role_permissions(roles,channel,1,[2]).send_messages)

    def test_admin_bypasses_overwrites(self):
        p=role_permissions([role(1),role(2,administrator=True)],{'overwrites':[ow(1,deny={'view_channel':True})]},1,[2])
        self.assertTrue(p.view_channel)

    def test_uncached_member_and_role_overwrites_preserved(self):
        channel=NS(overwrites={discord.Object(10,type=discord.Role):discord.PermissionOverwrite(view_channel=True),discord.Object(20,type=discord.User):discord.PermissionOverwrite(send_messages=False)})
        self.assertEqual([(r['type'],r['id']) for r in overwrite_rows(channel)],[('member','20'),('role','10')])

    def test_ptt_is_policy_difference_not_security_bug(self):
        s={'guild':{'id':'1'},'roles':[role(1,view_channel=True,connect=True,speak=True),role(2)],'channels':[dict(id='3',category_id=None,type='voice',name='vc',overwrites=[])],'onboarding':{'status':'unavailable'}}
        findings=analyze(s,2)
        self.assertEqual([(r['code'],r['severity']) for r in findings],[('UNVERIFIED_PTT','policy')])


class ExportTests(unittest.IsolatedAsyncioTestCase):
    async def test_collect_and_archive_with_missing_optional_endpoints(self):
        state=MagicMock()
        guild=NS(id=1,name='test',owner_id=7,verification_level=discord.VerificationLevel.low,
            features=[],mfa_level=discord.MFALevel.disabled,explicit_content_filter=discord.ContentFilter.disabled,
            members=[],member_count=4)
        r=discord.Role(guild=guild,state=state,data={'id':'1','name':'@everyone','permissions':'0','position':0,'color':0})
        vc=discord.VoiceChannel(state=state,guild=guild,data={'id':'3','name':'vc','type':2,'position':0,'permission_overwrites':[],'bitrate':64000,'user_limit':0,'video_quality_mode':1})
        guild.fetch_roles=AsyncMock(return_value=[r]);guild.fetch_channels=AsyncMock(return_value=[vc])
        s=await collect(guild,2)
        self.assertEqual(s['onboarding']['status'],'unsupported')
        self.assertEqual(s['channels'][0]['video_quality_mode'],1)
        with zipfile.ZipFile(archive(s)) as z:
            decoded=json.loads(z.read('permission-audit.json'))
            self.assertEqual(decoded['channels'][0]['id'],'3')
            self.assertIn('threads',decoded['coverage'])
        guild.fetch_roles.assert_awaited_once();guild.fetch_channels.assert_awaited_once()

    async def test_forbidden_optional_endpoint_keeps_core_snapshot(self):
        guild=NS(id=1,name='g',owner_id=7,verification_level=0,features=[],mfa_level=0,
            explicit_content_filter=0,members=[],member_count=0,
            fetch_roles=AsyncMock(return_value=[]),fetch_channels=AsyncMock(return_value=[]),
            onboarding=AsyncMock(side_effect=discord.Forbidden(NS(status=403,reason='Forbidden'),{'message':'Denied','code':0})))
        s=await collect(guild,2)
        self.assertEqual(s['onboarding'],{'status':'unavailable','http_status':403})

    async def test_denied_actor_cannot_collect(self):
        inter=NS(response=NS(defer=AsyncMock()),followup=NS(send=AsyncMock()))
        cog=PermissionAudit(None)
        with patch.object(cog,'authorized',AsyncMock(return_value=False)),patch('cogs.permission_audit.collect',AsyncMock()) as read:
            await cog.menu_entry(inter)
            read.assert_not_awaited()
        self.assertTrue(inter.followup.send.call_args.kwargs['ephemeral'])

    async def test_revoked_actor_does_not_receive_archive(self):
        inter=NS(response=NS(defer=AsyncMock()),followup=NS(send=AsyncMock()),guild=NS(filesize_limit=1000000))
        cog=PermissionAudit(None)
        with patch('cogs.permission_audit.time', NS(monotonic=lambda: 120.0)), \
                patch.object(cog,'authorized',AsyncMock(side_effect=[True,False])) as auth, \
                patch('cogs.permission_audit.collect',AsyncMock(return_value={})), \
                patch('cogs.permission_audit.archive',return_value=io.BytesIO(b'zip')):
            await cog.menu_entry(inter)
        self.assertEqual(auth.await_count, 2)
        self.assertNotIn('file',inter.followup.send.call_args.kwargs)


    async def test_onboarding_preserves_option_ids_and_snowflakes(self):
        guild=NS(id=1,name='g',owner_id=7,verification_level=0,features=[],mfa_level=0,
            explicit_content_filter=0,members=[],member_count=0,
            fetch_roles=AsyncMock(return_value=[]),fetch_channels=AsyncMock(return_value=[]))
        option=discord.OnboardingPromptOption.from_dict(data=dict(id='123456789012345678',description='',title='FC',role_ids=['987654321012345678'],channel_ids=['555555555555555555']),state=MagicMock(),guild=guild)
        prompt=discord.OnboardingPrompt(type=discord.OnboardingPromptType.multiple_choice,title='Games',options=[option])
        prompt.id=444444444444444444
        guild.onboarding=AsyncMock(return_value=NS(enabled=True,mode=discord.OnboardingMode.default,default_channel_ids=set(),prompts=[prompt]))
        s=await collect(guild,2)
        result=s['onboarding']['data']['prompts'][0]
        self.assertEqual(result['id'],'444444444444444444')
        self.assertEqual(result['options'][0]['id'],'123456789012345678')
        self.assertEqual(result['options'][0]['role_ids'],['987654321012345678'])
        archive(s)


    async def test_stage1_status_reads_receipts_while_mutation_locked(self):
        inter=NS(response=NS(defer=AsyncMock()),followup=NS(send=AsyncMock()),guild_id=1,user=NS(id=7))
        cog=PermissionAudit(None)
        await cog.lock.acquire()
        try:
            with patch.object(cog,'authorized',AsyncMock(return_value=True)),patch('features.anti_scam_fix.load',return_value=dict(id='p',scope='stage1_caps',ops=[dict(state='verified'),dict(state='prepared')])),patch('cogs.permission_audit.collect',AsyncMock()) as read:
                await cog.stage1.callback(cog,inter,action='status',plan_id='p')
                read.assert_not_awaited()
            self.assertIn('verified 1',inter.followup.send.call_args.args[0])
        finally:cog.lock.release()


class PrivateExportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Fresh runners may have less than a minute of uptime. Isolate the cog's
        # clock without changing the event loop's monotonic clock.
        self.now = 120.0
        self.enterContext(patch('cogs.permission_audit.time', NS(monotonic=lambda: self.now)))
        state = MagicMock()
        self.guild = NS(id=1, name='test', owner_id=7, verification_level=0, features=[],
                        mfa_level=0, explicit_content_filter=0, members=[], member_count=0,
                        _state=state, filesize_limit=1000000)
        self.guild.fetch_channels = lambda: discord.Guild.fetch_channels(self.guild)
        role = discord.Role(guild=self.guild, state=state, data=dict(id='1', name='@everyone', permissions='0'))
        self.guild.fetch_roles = AsyncMock(return_value=[role])
        self.payload = [
            dict(id='7', type=20, position=1, parent_id='4', extra='unmodelled_private_data',
                 permission_overwrites=[dict(id='42', type=1, allow='0', deny='1024')]),
            dict(id='3', guild_id='1', name='vc', type=2, position=0, bitrate=64000, user_limit=0,
                 permission_overwrites=[dict(id='1', type=0, allow=str(1 << 60), deny='1024')]),
        ]
        state.http.get_all_guild_channels = AsyncMock(return_value=self.payload)
        self.inter = NS(guild=self.guild, response=NS(defer=AsyncMock()), followup=NS(send=AsyncMock()))

    async def test_sdk_still_rejects_unknown_channel_for_mutation_plans(self):
        with self.assertRaises(discord.InvalidData):
            await collect(self.guild, 2)

    async def test_private_command_keeps_raw_masks_and_labels_unknown_types(self):
        cog = PermissionAudit(None)
        with patch.object(cog, 'authorized', AsyncMock(return_value=True)) as auth:
            await cog.audit.callback(cog, self.inter)
        self.assertEqual(auth.await_count, 2)
        self.guild._state.http.get_all_guild_channels.assert_awaited_once_with(1)
        self.inter.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        call = self.inter.followup.send.await_args
        self.assertTrue(call.kwargs['ephemeral'])
        self.assertEqual(call.kwargs['allowed_mentions'].to_dict()['parse'], [])
        self.assertIn('未支援類型 1', call.args[0])
        with zipfile.ZipFile(call.kwargs['file'].fp) as z:
            data = z.read('permission-audit.json')
            self.assertNotIn(b'unmodelled_private_data', data)
            self.assertIn('未支援類型 1', z.read('permission-audit.md').decode())
        doc = json.loads(data)
        self.assertEqual(doc['coverage']['unmodelled_channels'], 1)
        voice, other = doc['channels']
        self.assertEqual(voice['type'], 'voice')
        self.assertEqual(voice['overwrites'][0]['allow']['value'], str(1 << 60))
        self.assertEqual(other['type'], 'unknown_20')
        self.assertEqual(other['category_id'], '4')
        self.assertEqual(other['overwrites'][0]['type'], 'member')
        self.assertEqual(other['overwrites'][0]['deny']['value'], '1024')

    async def test_private_export_respects_minute_cooldown(self):
        cog = PermissionAudit(None)
        with patch.object(cog, 'authorized', AsyncMock(return_value=True)):
            await cog.audit.callback(cog, self.inter)
            self.assertIn('file', self.inter.followup.send.await_args.kwargs)
            self.inter.followup.send.reset_mock()
            self.now += 59
            await cog.audit.callback(cog, self.inter)
            self.guild._state.http.get_all_guild_channels.assert_awaited_once_with(1)
            call = self.inter.followup.send.await_args
            self.assertTrue(call.kwargs['ephemeral'])
            self.assertNotIn('file', call.kwargs)
            self.assertIn('一分鐘', call.args[0])
            self.now += 1
            await cog.audit.callback(cog, self.inter)
            self.assertIn('file', self.inter.followup.send.await_args.kwargs)
            self.assertEqual(self.guild._state.http.get_all_guild_channels.await_count, 2)

    async def test_private_export_analyzes_only_known_channels(self):
        # Both children differ from the category. Only the supported one is modelled.
        manage = str(discord.Permissions(manage_channels=True).value)
        grant = dict(id='1', type=0, allow=manage, deny='0')
        unknown, voice = self.payload
        unknown['permission_overwrites'].append(grant)
        voice.update(parent_id='4', permission_overwrites=[grant])
        self.payload.append(dict(id='4', type=4, name='category', position=0, permission_overwrites=[]))
        self.guild.fetch_roles.return_value.append(discord.Role(
            guild=self.guild, state=self.guild._state, data=dict(id='2', name='verified', permissions='0')))
        cog = PermissionAudit(None)
        with patch.object(cog, 'authorized', AsyncMock(return_value=True)), \
                patch('cogs.permission_audit.config.VERIFIED_ROLE_ID', 2):
            await cog.audit.callback(cog, self.inter)
        call = self.inter.followup.send.await_args
        with zipfile.ZipFile(call.kwargs['file'].fp) as z:
            doc = json.loads(z.read('permission-audit.json'))
            summary = z.read('permission-audit.md').decode()
        self.assertEqual([row['id'] for row in doc['channels']], ['3', '4', '7'])
        self.assertEqual(doc['channels'][-1]['overwrites'][-1]['allow']['value'], manage)
        self.assertEqual({(f['target'], f['code']) for f in doc['findings']},
                         {('3', 'UNSYNCED_CHANNEL'), ('3', 'EVERYONE_POWER')})
        for label in ('everyone_only', 'everyone_plus_verified'):
            self.assertEqual(set(doc['role_scenarios'][label]), {'3', '4'})
        self.assertIn('需優先核對 1｜設計差異 0｜一般覆核 1', call.args[0])
        self.assertIn('未支援類型 1', summary)
        self.assertIn('不納入自動分析或角色情境', summary)
        self.assertNotIn(' | 7 | ', summary)

    async def test_unknown_only_inventory_has_no_channel_inferences(self):
        self.payload.pop()
        doc = await collect(self.guild, 2, private_export=True)
        self.assertEqual([row['id'] for row in doc['channels']], ['7'])
        self.assertEqual(doc['role_scenarios'], {'everyone_only': {}})
        self.assertEqual([f['code'] for f in doc['findings']], ['VERIFIED_MISSING'])

    async def test_unexpected_identity_or_overwrite_stops_export(self):
        for invalid in (dict(guild_id='9'), dict(id='3'), dict(permission_overwrites=[dict(type=3)])):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.guild._state.http.get_all_guild_channels.return_value = [
                    self.payload[0] | invalid, self.payload[1]]
                await collect(self.guild, 2, private_export=True)
