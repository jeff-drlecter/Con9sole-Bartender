"""Local private-answer mock. Only fixed public evidence, no question history."""
import asyncio
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from ai_trial import Funding, HK, Refused, Trial, _balance, BOOST_POOLS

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


async def ask(trial, key, request, when, question, *, choice=None, region_confirmed=False):
    # Deliberately local and deterministic. No attachments, retrieved chats, tools or URLs.
    if (type(question) is not str or not question.strip() or "://" in question
            or len(question.encode()) > 512 or "@" in question):
        raise Refused("short self-entered text only")
    # The bounded template includes all local framing and evidence. No live tokenizer.
    if len((question + EVIDENCE + SOURCE).encode()) + 512 > 2000:
        raise Refused("input too long")
    ticket = trial.reserve(key, request, when, choice=choice, region_confirmed=region_confirmed)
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
    warning = "\n個人額度已用達八成。" if ticket.personal_warning else ""
    if ticket.pool_warning:
        warning += "\n共用預算連已預留份額達八成，已分配的 AI Coin 不受影響。"
    return (f"私人預覽（模擬） · {NAMES[ticket.model]} · {balance}"
            f"{warning}\n{answer}")


async def demo():
    with TemporaryDirectory() as tmp:
        trial = Trial(Path(tmp) / "sample.db", enabled=True)
        when = datetime(2027, 1, 10, 10, tzinfo=HK)
        budget = Funding(100_000_000, 80_000_000, True, True, True, True)
        trial.open(date(2027, 1, 10), 30, budget,
                   {"sim-A": (400, 1), "sim-B": (350, 1), "sim-C": (5, 0),
                    "sim-D": (0, 2), "sim-E": (0, 3), "sim-F": (0, 3)})
        trial.checkin("sim-C", when)
        print(await ask(trial, "sim-A", 1, when, PROMPT, choice="sol", region_confirmed=True))
        print(await ask(trial, "sim-C", 2, when, "這是最新版本嗎？", region_confirmed=True))


if __name__ == "__main__":
    asyncio.run(demo())
