"""On-demand host guidance. No timer, delivery receipt or signup side effects."""
from dataclasses import dataclass
import math

from features.language_preferences import language
from features.squad_plans import confirmed, deadline, tonight_end

RESCUE_LABEL = '救場建議 (Beta)'


def rescue_reason(plan, actor_id, now):
    """Classify a local snapshot. Callers must separately authorize the source."""
    if (not plan or plan['owner'] != actor_id or plan['status'] not in {'open', 'due'}
            or not plan.get('message') or plan.get('availability', 'available') != 'available'
            or 'capacity' not in plan or now > deadline(plan) or plan['start'] < tonight_end(now) - 86400
            or any(plan.get(k) for k in ('analytics_test', 'test', 'is_test', 'unavailable',
                                         'voice', 'voice_attempt', 'session', 'unconfirmed'))
            or any(plan.get('assembly', {}).get(k) for k in ('opened', 'closed'))):
        return None
    if plan['capacity'] is not None:
        remaining = plan['capacity'] - plan['party'] - len(confirmed(plan))
        if remaining <= 0:
            return None
        if remaining == 1:
            return 'one_left'
    # A start time is not a creation timestamp. A withdrawal is not zero interest.
    created = plan.get('created_at')
    if (not plan['members'] and not plan.get('withdrawn') and not plan.get('delivery', {}).get('seen')
            and type(created) in (int, float) and 0 < created <= now - 15 * 60 and math.isfinite(created)):
        return 'no_signups'
    return None


@dataclass(frozen=True)
class Rescue:
    """Bind short-lived controls to the same card and recruitment state."""
    reason: str
    owner: int
    message: int
    revision: int
    until: int | None

    @classmethod
    def offer(cls, plan, actor_id, now):
        reason = rescue_reason(plan, actor_id, now)
        if reason is None:
            return None
        end = tonight_end(now)
        return cls(reason, actor_id, plan['message'], plan.get('revision', 0),
                   end if plan['start'] < end else None)

    def current(self, plan, interaction, now):
        return (plan and plan['guild'] == interaction.guild_id and plan['channel'] == interaction.channel_id
                and self == self.offer(plan, interaction.user.id, now))

    def prompt(self, member):
        hk = language(member) == 'hk'
        if self.reason == 'one_left':
            lines = ['**只差 1 人** · 可以喺原卡寫明想補咩位置。' if hk else
                     '**只差 1 人** · 可在原卡寫明需要的位置。']
        else:
            lines = ['**開咗呢個約局至少 15 分鐘，未有人按卡報名。** 可以補充平台，或者改個時間。' if hk else
                     '**約局已建立至少 15 分鐘，尚無人按卡報名。** 可補充平台或調整時間。']
        lines.append('按「修改時間／模式／人數」，送出先會更新原卡。改遊戲、時間或模式後，隊友要重新確認。' if hk else
                     '按「修改時間／模式／人數」，送出後才更新原卡。更改遊戲、時間或模式後，隊友需重新確認。')
        if self.until:
            lines.append('「同遊戲配對」要你確認先會登記，唔會自動邀人。' if hk else
                         '「同遊戲配對」由你確認後才登記，不會自動邀請玩家。')
        return f'**{RESCUE_LABEL}**\n' + '\n'.join(lines)
