"""Find where a name disappeared or appeared in a list of releases."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Generic, TypeVar

from lastgood.symbols import Presence

T = TypeVar("T")
SAMPLES = 24
BATCH = 4


@dataclass(frozen=True)
class Boundary(Generic[T]):
    """*match* is the nearest hit; *other* is its verified neighbour on the near side."""

    match: T
    other: T | None


class Prober(Generic[T]):
    """Runs a check over versions in parallel and remembers every answer."""

    def __init__(self, check: Callable[[T], Presence], workers: int = 8) -> None:
        self._check = check
        self._workers = workers
        self.answers: dict[T, Presence] = {}

    def many(self, versions: Sequence[T]) -> None:
        todo = [v for v in dict.fromkeys(versions) if v not in self.answers]
        if not todo:
            return
        pool = ThreadPoolExecutor(min(self._workers, len(todo)))
        try:
            self.answers.update(zip(todo, pool.map(self._check, todo), strict=True))
        finally:
            # After Ctrl-C there is no point in waiting for downloads to finish.
            pool.shutdown(wait=False, cancel_futures=True)

    def one(self, version: T) -> Presence:
        self.many([version])
        return self.answers[version]


def nearest(
    prober: Prober[T], versions: Sequence[T], wanted: Presence, near: T | None = None
) -> Boundary[T] | None:
    """Find the first version in *versions* (nearest first) with the wanted answer.

    Checks versions at growing distances, then narrows down between the closest hit
    and the miss before it. When nothing hits, an even sample of the rest is checked.
    """
    if not versions:
        return None
    steps, index = [], 0
    while index < len(versions):
        steps.append(index)
        index = index * 2 + 1

    hit = _first_hit(prober, versions, steps, wanted)
    if hit is None:
        # On its own, because the oldest release is often a large source archive.
        hit = _first_hit(prober, versions, [len(versions) - 1], wanted)
    if hit is None:
        stride = max(1, len(versions) // SAMPLES)
        hit = _first_hit(prober, versions, range(0, len(versions), stride), wanted)
    if hit is None:
        return None

    low = max(
        (i for i in range(hit) if versions[i] in prober.answers), default=-1
    )  # a miss, or -1 for the starting point
    while hit - low > 1:
        # Several points at once: one slow round trip costs the same as four in parallel.
        gap = hit - low
        inside = sorted({low + gap * part // 5 for part in range(1, 5)} - {low, hit})
        prober.many([versions[i] for i in inside])
        nearer = next((i for i in inside if prober.answers[versions[i]] is wanted), hit)
        low = max((i for i in inside if i < nearer), default=low)
        hit = nearer
    other = versions[low] if low >= 0 else near
    if low >= 0 and prober.answers[versions[low]] is Presence.UNKNOWN:
        other = None
    return Boundary(versions[hit], other)


def _first_hit(
    prober: Prober[T], versions: Sequence[T], indexes: Sequence[int], wanted: Presence
) -> int | None:
    """Check a few at a time, nearest first: far ones are old, slow and rarely needed."""
    ordered = sorted(set(indexes))
    for start in range(0, len(ordered), BATCH):
        batch = ordered[start : start + BATCH]
        prober.many([versions[i] for i in batch])
        for i in batch:
            if prober.answers[versions[i]] is wanted:
                return i
    return None
