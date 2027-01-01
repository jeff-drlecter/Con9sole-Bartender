"""Local private-answer mock. Only fixed public evidence, no question history."""
import asyncio
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from ai_trial import BOOST_POOLS, COINS, Funding, HK, Refused, Trial, _balance, held_savings
from ai_trial_policy import UNKNOWN, GuildBoosts, current_total

SOURCE = "https://www.wherewindsmeetgame.com/news/official/BlossomsinBloomPatchNotes.html"
PROMPT = "《燕雲十六聲》12 月 25 日的修正公告是哪個版本？"
EVIDENCE = "Version 2.5 Optimization and Fixes Announcement (December 25)"
NAMES = {"astra": "GPT-6.3 Astra", "sol": "GPT-6.2 Sol", "terra": "GPT-6.1 Terra"}


def waiting_order(trial, queue):
    """Stable priority for a batch that hasn't started. Recheck eligibility at reserve."""
    state = trial.snapshot()

    def priority(item):
        member = state["members"].get(item)
        return 0 if (member and member["boosts"] and
                     any(_balance(state, item, p) for p in BOOST_POOLS)) else 1

    return sorted(queue, key=priority)


def stamp(trial, member, when, *, region_confirmed=False, observation=UNKNOWN):
    capacity = current_total(observation).capacity
    result = trial.checkin(member, when, region_confirmed=region_confirmed, observation=observation)
    if not result:
        return "今日已簽到，沒有重複派發。"
    label = {"saved": "＋1 AI 點", "full": "儲點已滿，未加 AI 點",
             "empty": "簽到池額度不足，未加 AI 點", "unconfirmed": "資格未確認，未加 AI 點",
             "booster": "計入下期加碼進度", "rank": "維持今日等級上限"}[result]
    message = f"模擬簽到 ＋10 Club Coin · {label}"
    if result in {"saved", "full", "empty"}:
        s = trial.snapshot()
        balance = _balance(s, member, "daily")
        pending = held_savings(s, member)
        if pending:
            message += f"｜{pending} 點待結算，仍佔儲點上限"
        expiry = date.fromordinal(s["start"] + s["days"] - 1)
        options = []
        for model in ("terra", "sol", "astra"):
            cost = COINS[model]
            short = f"（差 {cost - balance} 點）" if balance < cost else ""
            options.append(f"{model.title()} {cost} 點{short}")
        action = "〔等待對帳〕" if pending else "〔選模型〕"
        if balance + pending > capacity:
            message += f"｜舊點保留，可用 {balance} 點，現有 {capacity} 格，低於上限後可再儲"
        else:
            message += f"｜可用 {balance}/{capacity} 點"
        message += ("｜" + " · ".join(options)
                    + f"｜有效至 {expiry} 香港時間當日結束{action}")
    return message


async def ask(trial, key, request, when, question, *, choice=None, region_confirmed=False, observation=UNKNOWN):
    # Deliberately local and deterministic. No attachments, retrieved chats, tools or URLs.
    if (type(question) is not str or not question.strip() or "://" in question
            or len(question.encode()) > 512 or "@" in question):
        raise Refused("short self-entered text only")
    # The bounded template includes all local framing and evidence. No live tokenizer.
    if len((question + EVIDENCE + SOURCE).encode()) + 512 > 2000:
        raise Refused("input too long")
    ticket = trial.reserve(key, request, when, choice=choice, region_confirmed=region_confirmed,
                           observation=observation)
    # Simulate dispatch. Any interruption leaves the persisted reservation intact.
    await asyncio.sleep(0)
    if asyncio.current_task().cancelling():
        raise asyncio.CancelledError
    if question.strip() == PROMPT:
        answer = f"公告列明版本為 2.5。\n來源　《燕雲十六聲》官網 · 2026-12-25\n{SOURCE}"
    else:
        answer = "現有公開資料不足，無法確認。\n可用資料只涵蓋 2026-12-25 的 2.5 版本公告。"
    if len(answer.encode()) > 1000:
        raise Refused("output too long")
    # Fixed mock bill only. No discount for lower usage when counting personal questions.
    trial.settle(ticket.cycle, request, ticket.model, 1000, 200)
    balance = (f"本題 {ticket.coins} 點 · 本期剩餘 {ticket.remaining} AI Coin"
               if ticket.coins else f"今日個人餘額 {ticket.remaining} 題")
    warning = ""
    if ticket.personal_warning:
        if ticket.pool == "daily" and ticket.coins:
            warning = "\n儲點餘額偏低。" if ticket.remaining else "\n已用完儲點。"
        else:
            warning = "\n個人額度已用達八成。"
    if ticket.pool_warning:
        warning += "\n共用預算連已預留份額達八成，已分配的 AI Coin 不受影響。"
    return (f"私人預覽（模擬） · {NAMES[ticket.model]} · {balance}"
            f"{warning}\n{answer}")


async def demo():
    with TemporaryDirectory() as tmp:
        trial = Trial(Path(tmp) / "sample.db", enabled=True)
        when = datetime(2027, 1, 10, 10, tzinfo=HK)
        budget = Funding(50_000_000, 40_000_000, True, True, True, True)
        trial.open(date(2027, 1, 10), 30, budget,
                   {"sim-A": (400, 0), "sim-C": (5, 0)}, opening=GuildBoosts(0, True))
        for offset in (0, 2, 4, 6):
            stamp(trial, "sim-C", when + timedelta(days=offset), region_confirmed=True)
        when += timedelta(days=8)
        print(stamp(trial, "sim-C", when, region_confirmed=True))
        when += timedelta(days=7)
        # Two independent fixture inputs. A server total cannot verify an individual.
        first = GuildBoosts(1, True)
        print(stamp(trial, "sim-C", when, region_confirmed=True, observation=first))
        trial.change("sim-A", when, 400, 1)
        print(await ask(trial, "sim-A", 1, when, PROMPT, choice="sol", region_confirmed=True))
        print(await ask(trial, "sim-C", 2, when, "這是最新版本嗎？", choice="sol", region_confirmed=True))


if __name__ == "__main__":
    asyncio.run(demo())
