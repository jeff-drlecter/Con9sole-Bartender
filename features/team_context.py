"""Private, per-draft opt-in. A language role only affects the prompts."""
import discord

import config
from core.ui import SafeModal
from features.language_preferences import language
from features.recruit_rank_ui import update_preview
from features.squad_plans import COMMUNICATION, PREFERENCES, context_line, game_detail, validate_context


def preview_line(view, data, member):
    line = context_line(dict(game=data['game'], team_context=view.team_context))
    if not line:
        return ''
    note = {'hk': '確認後喺招募卡同看板公開，唔影響報名。',
            'tw': '確認後會顯示在招募卡和看板上，不影響報名。'}
    return f"\n組隊偏好：{line}\n" + note.get(language(member), '確認後公開於招募卡及看板，不影響報名。')


def add_context(view, data, owner):
    view.team_context = {}
    button = discord.ui.Button(label='組隊偏好（選填）', row=1)

    async def open_form(i):
        if await view.interaction_check(i):
            await i.response.send_modal(ContextForm(view, data, owner, i.user))

    button.callback = open_form
    view.add_item(button)


class ContextForm(SafeModal):
    def __init__(self, view, data, owner, member):
        super().__init__(title='組隊偏好（選填）', timeout=180)
        self.draft, self.data, self.owner = view, data, owner
        self.expected = view.team_context
        self.style = data.get('play_style')
        self.game = data['game']
        prompt = {'hk': '留空就唔顯示。先睇私人預覽，確認發起先公開。',
                  'tw': '留空就不顯示。先看私人預覽，確認揪團後才公開。'}
        note = prompt.get(language(member), '留空不顯示。先查看私人預覽，確認發起後才公開。')
        self.voice = discord.ui.Select(required=False, min_values=0, placeholder='語言偏好',
            options=[discord.SelectOption(label=label, value=key, default=key == self.expected.get('voice'))
                     for key, label in COMMUNICATION.items()])
        self.add_item(discord.ui.Label(text='語音溝通', description=note, component=self.voice))
        self.tags = discord.ui.Select(required=False, min_values=0, max_values=len(PREFERENCES),
            placeholder='可複選', options=[discord.SelectOption(label=label, value=key,
                default=key in self.expected.get('tags', [])) for key, label in PREFERENCES.items()])
        self.add_item(discord.ui.Label(text='隊伍偏好', component=self.tags))
        self.server = self.short_text('server', '伺服器或跨平台', '例如 TW、亞洲或可跨平台')
        label = game_detail(self.game)
        self.detail = self.short_text('detail', label, '例如 ST／CM' if label == '招募位置' else '例如 HR 30／上位') if label else None

    def short_text(self, key, label, example):
        field = discord.ui.TextInput(required=False, max_length=18, default=self.expected.get(key), placeholder=example)
        self.add_item(discord.ui.Label(text=label, component=field))
        return field

    async def on_submit(self, i):
        view = self.draft

        def current():
            return (i.guild_id == config.GUILD_ID and i.user.id == self.owner and not self.is_finished()
                    and not view.used and not view.is_finished() and view.team_context is self.expected
                    and self.data.get('play_style') == self.style and self.data['game'] == self.game)

        if len(self.voice.values) > 1:
            return await i.response.send_message('請選擇一項語言偏好。', ephemeral=True)
        context = {}
        if self.voice.values:
            context['voice'] = self.voice.values[0]
        if self.tags.values:
            context['tags'] = list(self.tags.values)
        for key, field in (('server', self.server), ('detail', self.detail)):
            if field is not None and field.value.strip():
                context[key] = field.value.strip()
        try:
            validate_context(context, self.game, self.style)
        except ValueError as exc:
            return await i.response.send_message(str(exc), ephemeral=True)
        await update_preview(view, i, self.owner, view.channel.id, current, 'team_context', context)
