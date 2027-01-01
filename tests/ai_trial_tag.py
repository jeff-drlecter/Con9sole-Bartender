"""Offline synthetic Server Tag preview. Run python -B tests/ai_trial_tag.py."""

from dataclasses import dataclass


def _advice(previous: int, total: int) -> str | None:
    if previous < 3 <= total:
        return "請手動預留 3 個 Boost 畀 Server Tag。"
    if previous >= 3 > total:
        return "總數不足 3 個，請核對 Server Tag 需要嘅 Boost。"
    if previous > 3 and total == 3:
        return "預留 3 個畀 Server Tag 就無緩衝，請核對分配。"
    if any(total < level <= previous for level in (17, 10, 5)):
        return "如要取捨，建議優先保留 3 個 Boost 畀 Server Tag。"
    return None


@dataclass(slots=True)
class TagTrial:
    """Checkpoint for one ordered fixture stream. No recipient or consent is stored."""

    sequence: int = -1
    total: int = 0

    def __post_init__(self):
        if type(self.sequence) is not int or self.sequence < -1:
            raise ValueError("Invalid fixture sequence")
        if type(self.total) is not int or self.total < 0 or (self.sequence == -1 and self.total):
            raise ValueError("Invalid fixture total")

    def preview(
        self,
        sequence: int,
        total: int | None,
        *,
        fresh: bool = False,
        enabled: bool = False,
        private_authorized: bool = False,
        private_ok: bool = True,
    ) -> str | None:
        """Return at most one private mock. The fixture must attest freshness each time."""
        if enabled is not True or private_authorized is not True:
            return None
        if type(sequence) is not int or sequence <= self.sequence:
            return None
        if fresh is not True or type(total) is not int or total < 0:
            return None

        advice = _advice(self.total, total)
        # Consume failed private attempts too. No replay, queue or public fallback.
        self.sequence, self.total = sequence, total
        if not advice or private_ok is not True:
            return None
        return f"全服有效 Boost 總數 {total}。{advice}"


if __name__ == "__main__":
    trial = TagTrial()
    for index, count in enumerate((0, 2, 3, 18, 16, 9, 4, 3, 2)):
        preview = trial.preview(index, count, fresh=True, enabled=True, private_authorized=True)
        if preview:
            print(preview)
