"""Offline trial arithmetic for synthetic fixtures. All costs are in microUSD."""

from dataclasses import dataclass

COST = {"astra": 60_000, "sol": 15_000, "terra": 7_500}
POOLS = ("base", "extra", "bonus", "daily", "rank")


def _count(value: int, minimum: int = 0) -> None:
    if type(value) is not int or value < minimum:
        raise ValueError(f"expected an integer >= {minimum}")


def _counts(values: dict[str, int], minimum: int) -> None:
    if not isinstance(values, dict):
        raise ValueError("expected a mapping of fixture IDs to counts")
    for member, count in values.items():
        if not isinstance(member, str) or not member.strip():
            raise ValueError("expected a non-empty fixture ID")
        _count(count, minimum)


@dataclass(frozen=True)
class Policy:
    shares: tuple[int, ...] = (60, 10, 5, 20, 5)
    top_limit: int = 5
    second_limit: int = 3
    bonus_max: int = 10
    days_per_bonus: int = 3
    savings_cap: int = 8

    def __post_init__(self) -> None:
        if not isinstance(self.shares, tuple) or len(self.shares) != len(POOLS):
            raise ValueError("expected one percentage per pool")
        for share in self.shares:
            _count(share)
        if sum(self.shares) != 100:
            raise ValueError("shares must sum to 100")
        _count(self.top_limit)
        _count(self.second_limit)
        _count(self.bonus_max)
        _count(self.days_per_bonus, 1)
        _count(self.savings_cap, 1)

    def split(self, total: int) -> dict[str, int]:
        _count(total)
        return {pool: total * share // 100 for pool, share in zip(POOLS, self.shares, strict=True)}

    def grants(
        self, total: int, weights: dict[str, int], previous_days: dict[str, int]
    ) -> tuple[int, dict[str, tuple[int, int]]]:
        """Return units per boost and (base, bonus) per verified mock booster.

        previous_days counts distinct Hong Kong check-in dates in the previous period.
        """
        pools = self.split(total)
        _counts(weights, 1)
        _counts(previous_days, 0)
        if not weights:
            return 0, {}
        k = pools["base"] // (sum(weights.values()) * COST["astra"])
        if not k:
            return 0, {}
        cap = min(self.bonus_max, pools["bonus"] // (len(weights) * COST["astra"]))
        return k, {
            member: (k * weight, min(cap, previous_days.get(member, 0) // self.days_per_bonus))
            for member, weight in weights.items()
        }

    def tier(self, level: int) -> tuple[str, int]:
        _count(level)
        if level >= 400:
            return "sol", self.top_limit
        if level >= 350:
            return "terra", self.second_limit
        return "saved", self.savings_cap


def increment(k: int, peak: int, current: int, remaining: int, days: int) -> int:
    """Prorate only the new weight above the previous high-water mark."""
    for value in (k, peak, current, remaining):
        _count(value)
    _count(days, 1)
    if remaining > days:
        raise ValueError("remaining days exceed the period")
    return k * max(current - peak, 0) * remaining // days
