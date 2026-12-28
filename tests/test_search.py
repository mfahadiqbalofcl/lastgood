from __future__ import annotations

import pytest

from lastgood.search import Boundary, Prober, nearest
from lastgood.symbols import Presence

P, A, U = Presence.PRESENT, Presence.ABSENT, Presence.UNKNOWN


@pytest.mark.parametrize("size", [1, 2, 3, 10, 100, 500])
def test_finds_every_boundary_exactly(size: int) -> None:
    versions = list(range(size))
    for edge in {0, 1, size // 3, size // 2, size - 1} & set(versions):
        prober: Prober[int] = Prober(lambda v, e=edge: P if v >= e else A)  # type: ignore[misc]
        found = nearest(prober, versions, P, near=-1)
        assert found == Boundary(edge, edge - 1)
        assert len(prober.answers) <= 40


def test_nothing_to_find() -> None:
    assert nearest(Prober(lambda v: A), [], P) is None
    assert nearest(Prober(lambda v: A), list(range(300)), P) is None


def test_unreadable_neighbour_is_not_claimed() -> None:
    answers = {0: A, 1: U, 2: P, 3: P}
    assert nearest(Prober(answers.__getitem__), [0, 1, 2, 3], P) == Boundary(2, None)


def test_the_oldest_release_is_only_read_when_needed() -> None:
    asked: list[int] = []

    def check(version: int) -> Presence:
        asked.append(version)
        return Presence.PRESENT if version >= 10 else Presence.ABSENT

    assert nearest(Prober(check), list(range(100)), Presence.PRESENT) is not None
    assert 99 not in asked
