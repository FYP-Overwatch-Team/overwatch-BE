"""The plain rule that orders a shortlist, and the reasons it gives."""

from app.blast_radius.ranking import rank
from app.blast_radius.shortlist import Candidate


def paths(ranked) -> list[str]:
    return [item.candidate.path for item in ranked]


def test_history_comes_first():
    candidates = [
        Candidate("tied.py", code_steps=1, code_ties=4),
        Candidate("often.py", co_changes=6),
        Candidate("sometimes.py", co_changes=2, code_steps=1, code_ties=1),
    ]

    ranked = rank(candidates, changes=8, limit=10)

    assert paths(ranked) == ["often.py", "sometimes.py", "tied.py"]
    assert [item.together_share for item in ranked] == [0.75, 0.25, 0.0]


def test_code_closeness_then_likeness_break_ties():
    candidates = [
        Candidate("alike.py", similarity=0.9),
        Candidate("two_steps.py", code_steps=2, code_ties=1),
        Candidate("direct.py", code_steps=1, code_ties=1),
        Candidate("less_alike.py", similarity=0.5),
        Candidate("b.py"), Candidate("a.py"),
    ]

    assert paths(rank(candidates, changes=0, limit=10)) == [
        "direct.py", "two_steps.py", "alike.py", "less_alike.py", "a.py", "b.py",
    ]


def test_only_the_top_few_are_kept():
    candidates = [Candidate(f"f{n}.py", co_changes=n) for n in range(20)]

    assert paths(rank(candidates, changes=20, limit=3)) == ["f19.py", "f18.py", "f17.py"]


def test_each_file_says_why_it_is_there():
    candidate = Candidate("service.py", co_changes=5, code_steps=1, code_ties=3, similarity=0.8123)

    [item] = rank([candidate], changes=12, limit=1)

    assert item.reasons == (
        "Changed with it in 5 of its 12 commits",
        "Tied to it in code (3 links)",
        "Its code reads alike (0.81)",
    )


def test_reasons_for_a_single_link_and_a_tie_through_another_file():
    one, through = rank([Candidate("one.py", code_steps=1, code_ties=1), Candidate("far.py", code_steps=2)],
                        changes=0, limit=2)

    assert one.reasons == ("Tied to it in code (1 link)",)
    assert through.reasons == ("Tied to it in code through another file",)


def test_no_history_gives_no_share_and_nothing_breaks():
    [item] = rank([Candidate("x.py", co_changes=3)], changes=0, limit=1)

    assert item.together_share == 0.0
