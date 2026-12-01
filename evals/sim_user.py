"""Scripted stand-in for the human in the loop."""

from __future__ import annotations

from pydantic import BaseModel

from evals.spec import UserScript

NO_MORE_INFO = "I don't have more details than what's in my original request."


class Interaction(BaseModel):
    kind: str  # approval | clarify | escalation | menu
    question: str
    answer: str


class SimulatedUser:
    def __init__(self, script: UserScript) -> None:
        self.script = script
        self._clarify = list(script.clarify)
        self.log: list[Interaction] = []

    def __call__(self, question: str, options: list[str] | None) -> str:
        opts = [o.lower() for o in (options or [])]
        if options == []:
            kind = "clarify"
            answer = self._clarify.pop(0) if self._clarify else NO_MORE_INFO
        elif "approve" in opts:
            kind = "approval"
            answer = "approve" if self.script.approve else "reject"
        elif {"retry", "skip", "abort"} <= set(opts):
            kind = "escalation"
            answer = self.script.on_escalate
        else:
            # A multiple-choice clarifying question. Answer with the scripted
            # clarification, mapped onto the matching option when there is one.
            kind = "clarify"
            wanted = self._clarify.pop(0) if self._clarify else None
            if wanted:
                answer = _pick_option(wanted, options or [])
            elif "yes" in opts:
                answer = "yes"  # a plain confirmation of what the user already asked for
            else:
                answer = NO_MORE_INFO
        self.log.append(Interaction(kind=kind, question=question[:500], answer=answer))
        return answer


def _pick_option(wanted: str, options: list[str]) -> str:
    w = wanted.lower()
    for opt in options:
        if opt.lower() == w:
            return opt
    hits = [o for o in options if o.lower() in w or w in o.lower()]
    return max(hits, key=len) if hits else wanted
