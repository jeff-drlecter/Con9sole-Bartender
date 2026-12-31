"""Synthetic /menu entry on the same Bot as the loopback Gateway."""
from time import monotonic
from unittest.mock import patch

import discord

from quick_bar_fakes import interaction
from resident_peer import require


async def verify_bar(bot, mode):
    menu = bot.get_cog('Menu')
    i = interaction()
    i.client = bot
    i.type = discord.InteractionType.application_command
    start = monotonic()
    with (patch.object(menu, '_enforce_command_cooldown', return_value=True),
          patch('features.menu_actions.record_usage'), patch('features.menu_actions.add_member_hint'),
          patch('features.menu_actions.banner_file', return_value=None)):
        await menu.menu.callback(menu, i)
    elapsed = 1000 * (monotonic() - start)
    i.response.send_message.assert_awaited_once()
    i.channel.send.assert_not_called()
    i.followup.send.assert_not_called()
    i.edit_original_response.assert_not_called()
    payload = i.response.send_message.await_args.kwargs
    require(payload['ephemeral'] and elapsed < 1500, 'slow or non-private bar')
    buttons = payload['view'].to_components()[0]['components']
    order = [b['custom_id'].split(':')[-1] for b in buttons]
    default = ['squad_plans', 'tempvc', 'tonight']
    expected = {'standard': default, 'tonight_first': ['tonight', *default[:2]],
                'room_first:guide:tempvc': ['tempvc', 'squad_plans', 'tonight']}
    require(order == expected[mode], 'bar order')
    guide = mode == 'room_first:guide:tempvc'
    require([b['style'] for b in buttons] == ([1, 2, 2] if guide else [1, 1, 1]), 'bar focus')
    description = payload['embed'].description
    require(('原卡報名' in description) == guide and '不會自動報名或通知隊友' in description, 'bar copy')
    print('BAR', mode, 'private_replies 1 ms %.2f' % elapsed, flush=True)
