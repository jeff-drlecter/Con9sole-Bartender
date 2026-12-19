"""Version-one bar orders. Rebuild the exact same clues and choices from a saved seed."""
from dataclasses import dataclass
from itertools import permutations

DRINKS = ('檸茶', '果汁', '可樂', '奶茶', '咖啡', '紅茶', '牛奶', '綠茶')


@dataclass(frozen=True)
class Puzzle:
    order: tuple[str, ...]
    clues: tuple[str, ...]
    choices: tuple[tuple[str, ...], ...]
    reason: str
    hints: tuple[str, ...]

    @property
    def answer(self):
        return self.choices.index(self.order)


def puzzle(seed: int, *, daily: bool) -> Puzzle:
    # Keep this enumeration stable across processes. A receipt needs only a seed.
    def pick(options):
        nonlocal seed
        seed, index = divmod(seed, len(options))
        return options.pop(index)

    names = list(DRINKS)
    order = tuple(pick(names) for _ in range(4 if daily else 3))
    if daily:
        a, b, c, d = order
        clues = [f'{d}緊接在{c}之後', f'{b}不排第一或最後', f'{a}比{c}早送出']
        reason = (f'{c}和{d}要連在一起，前面還要有{a}。'
                  f'如果排在中間，{b}就只能排在頭尾，所以這兩杯要排最後。'
                  f'{b}排第二，{a}就排第一。')

        def violations(choice):
            return (choice.index(d) != choice.index(c) + 1,
                    choice[0] == b or choice[-1] == b, choice.index(a) > choice.index(c))
    else:
        a, b, c = order
        clues = [f'{a}比{b}早送出', f'{b}不排最後']
        reason = f'{b}前面有{a}，又不能排最後，所以{b}只能排第二。'

        def violations(choice):
            return (choice.index(a) > choice.index(b), choice[-1] == b)

    alternatives = [other for other in permutations(order) if other != order]
    choices = [order, pick(alternatives), pick(alternatives)]
    display = clues.copy()
    shuffled = tuple(pick(display) for _ in range(len(clues)))
    options = tuple(pick(choices) for _ in range(3))
    hints = tuple(next((clue for clue, fails in zip(clues, violations(choice)) if fails), '')
                  for choice in options)
    return Puzzle(order, shuffled, options, reason, hints)
