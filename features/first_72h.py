"""Short private directions for a member's current stay, without tracking activity."""
from datetime import datetime, timedelta, timezone

FIRST_GAME_LABEL = '首局指南 (Beta)'
GUIDE_ENTRY = f'歡迎卡「我是人類」→ 私人回覆「{FIRST_GAME_LABEL}」'


def in_first_72h(joined_at, *, now=None):
    if not isinstance(joined_at, datetime) or joined_at.utcoffset() is None:
        return False
    current = now or datetime.now(timezone.utc)
    return timedelta(0) <= current - joined_at < timedelta(hours=72)


def picker_hint(hk):
    if hk:
        return '想搵某款遊戲？撳「先揪人，時間再夾」揀遊戲，先睇現有招募，唔限新手友善局。確認前唔會出卡。'
    return '想找特定遊戲？按「先揪人，時間再夾」選擇遊戲，先查看現有招募，不限新手友善場。確認前不會發布。'


def first_game_steps(*, hk, game='', verified_guide=False):
    gather = picker_hint(hk) if verified_guide else (
        '時間未定？揀「先揪人，時間再夾」，去遊戲組隊頻道確認先會公開意向卡。' if hk else
        '時間未定？選「先揪人，時間再夾」，到遊戲組隊頻道確認後才會公開意向卡。')
    if hk:
        context = (f'喺新手友善嘅局入面搵 {game}。' if game else
                   '睇新手友善嘅局。想睇其他遊戲頻道？去 <id:customize> 揀遊戲。')
        return (
            '🌱 **加入後首 72 小時 · 一齊玩第一局**\n'
            f'1. 撳「{FIRST_GAME_LABEL}」，{context}\n'
            '2. 睇啱時間同名額，就去約局原卡揀「我參加」或「只報名」。改變主意可以撳「退出」。\n'
            '3. 冇啱嘅局？喺指南揀「全部風格」睇其他局，或者揀「今晚有空」睇同好配對，同意先會登記。\n'
            f'{gather}\n'
            '睇指南唔會登記、報名或通知人。'
        )
    context = (f'在新手友善的約局中找 {game}。' if game else
               '查看新手友善的約局。想看其他遊戲頻道？到 <id:customize> 選擇遊戲。')
    return (
        '🌱 **加入後首 72 小時 · 一起玩第一局**\n'
        f'1. 按「{FIRST_GAME_LABEL}」，{context}\n'
        '2. 確認時間和名額後，到約局原卡選「我參加」或「只報名」。改變主意可按「退出」。\n'
        '3. 沒有合適的約局？在指南選「全部風格」查看其他約局，或選「今晚有空」查看同好配對，同意後才會登記。\n'
        f'{gather}\n'
        '查看指南不會登記、報名或通知其他人。'
    )
