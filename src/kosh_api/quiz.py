"""A tiny branching quiz: an ordered list of questions, each asked only when earlier answers call for it.

Both finders (credit cards, mutual funds) are built from this. Because a quiz is plain data, every possible
path through it can be listed: `paths()` walks them all, so we can work out the answer for each one ahead of
time, store it, and test that no combination of answers is left without a result.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Option:
    id: str
    label: str
    hint: str | None = None


@dataclass(frozen=True)
class Question:
    id: str
    text: str
    options: tuple[Option, ...]
    hint: str | None = None
    # asked only if every listed earlier answer is one of the given values
    when: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def applies(self, answers: dict[str, str]) -> bool:
        return all(answers.get(q) in allowed for q, allowed in self.when.items())

    def public(self) -> dict:
        return {
            "id": self.id,
            "text": self.text,
            "hint": self.hint,
            "options": [{"id": o.id, "label": o.label, "hint": o.hint} for o in self.options],
            "when": {k: list(v) for k, v in self.when.items()},
        }


class Quiz:
    def __init__(self, name: str, questions: list[Question]):
        ids = [q.id for q in questions]
        assert len(ids) == len(set(ids)), f"{name}: duplicate question ids"
        for i, q in enumerate(questions):  # a question may only depend on questions asked before it
            assert all(dep in ids[:i] for dep in q.when), f"{name}: {q.id} depends on a later question"
        self.name = name
        self.questions = questions
        self.by_id = {q.id: q for q in questions}

    def next_question(self, answers: dict[str, str]) -> Question | None:
        for q in self.questions:
            if q.id not in answers and q.applies(answers):
                return q
        return None

    def clean(self, raw: dict[str, str]) -> dict[str, str] | None:
        """Keep exactly the answers this path asks for, in order. None if any is missing or not an option."""
        out: dict[str, str] = {}
        for q in self.questions:
            if not q.applies(out):
                continue
            a = raw.get(q.id)
            if a not in {o.id for o in q.options}:
                return None
            out[q.id] = a
        return out

    def paths(self) -> Iterator[dict[str, str]]:
        """Every complete set of answers someone could give, each exactly once."""

        def walk(i: int, answers: dict[str, str]) -> Iterator[dict[str, str]]:
            while i < len(self.questions) and not self.questions[i].applies(answers):
                i += 1
            if i == len(self.questions):
                yield dict(answers)
                return
            q = self.questions[i]
            for o in q.options:
                answers[q.id] = o.id
                yield from walk(i + 1, answers)
                del answers[q.id]

        yield from walk(0, {})

    @staticmethod
    def key(answers: dict[str, str]) -> str:
        return "|".join(f"{k}={answers[k]}" for k in sorted(answers))

    def public(self) -> dict:
        return {"name": self.name, "questions": [q.public() for q in self.questions]}


def label(quiz: Quiz, qid: str, answer: str) -> str:
    return next(o.label for o in quiz.by_id[qid].options if o.id == answer)
