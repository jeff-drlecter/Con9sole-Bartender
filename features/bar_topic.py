"""One local conversation starter per Hong Kong day, only for public-chat participants."""
from datetime import datetime
from zoneinfo import ZoneInfo

import discord

import config
from features.language_preferences import language
from features.menu_views import _has_public_discussion_role
from features.participation_fix import OFF_TOPIC

HK = ZoneInfo('Asia/Hong_Kong')
# Each pair asks the same question. Unspecified language uses neutral Traditional Chinese.
TOPICS = (
    ('有邊隻 Game 你冇玩過，但成日聽佢啲歌？', '哪款遊戲你沒玩過，卻常聽它的配樂？'),
    ('如果可以入 Game 旅行一日，你會去邊度？', '如果能到遊戲裡旅行一天，你會去哪裡？'),
    ('打機嗰陣，你最鍾意食咩零食？', '玩遊戲時，你最喜歡吃什麼零食？'),
    ('有邊個遊戲角色，你想同佢做室友？', '你想和哪個遊戲角色當室友？'),
    ('你第一隻同朋友一齊玩嘅遊戲係咩？', '你和朋友一起玩的第一款遊戲是什麼？'),
    ('邊個遊戲場景靚到你停低影相？', '哪個遊戲場景讓你忍不住停下來拍照？'),
    ('如果可以帶一件遊戲道具返現實，你會揀咩？', '如果能把一件遊戲道具帶回現實，你會選什麼？'),
    ('邊隻 Game 令你笑得最勁？', '哪款遊戲讓你笑得最開心？'),
)


def daily_topic(hk, now=None):
    day = (now or datetime.now(HK)).astimezone(HK).date()
    return TOPICS[day.toordinal() % len(TOPICS)][0 if hk else 1]


def discussion_channel(i):
    """Only use the known server's existing role and destination, never the bot's access."""
    guild, member = i.guild, i.user
    if (not guild or guild.id != config.GUILD_ID or i.guild_id != guild.id or guild.unavailable is not False
            or not isinstance(member, discord.Member) or member.guild is not guild
            or not isinstance(member.id, int)):
        return None
    current = guild.get_member(member.id)
    channel = guild.get_channel(config.PUBLIC_CHAT_CHANNEL_ID)
    if (not isinstance(channel, discord.TextChannel) or channel.guild is not guild
            or channel.id != config.PUBLIC_CHAT_CHANNEL_ID or channel.type != discord.ChannelType.text):
        return None
    # The interaction predates the asynchronous member hint. Require both snapshots.
    for participant in (member, current):
        if (not isinstance(participant, discord.Member) or participant.guild is not guild
                or participant.id != member.id or participant.bot is not False or participant.pending is not False
                or not _has_public_discussion_role(participant)
                or not any(r.id == OFF_TOPIC and r.managed is False for r in participant.roles)):
            return None
        permissions = channel.permissions_for(participant)
        if not (isinstance(permissions, discord.Permissions) and permissions.view_channel and permissions.send_messages):
            return None
    return channel


def add_bar_topic(i, embed, view):
    try:
        channel = discussion_channel(i)
    except (AttributeError, TypeError, ValueError, KeyError, RuntimeError, discord.DiscordException):
        # Unavailable membership or channel data must not break the private menu.
        return
    if channel is None:
        return
    hk = language(i.user) == 'hk'
    view.add_item(discord.ui.Button(label='去公海傾吓' if hk else '去公海聊聊',
                                    emoji='🌊', url=channel.jump_url, row=4))
    embed.add_field(name='💬 吧枱吹兩句 (Beta)' if hk else '💬 吧台聊兩句 (Beta)',
                    value=daily_topic(hk), inline=False)
