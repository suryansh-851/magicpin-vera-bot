"""FactSheet: the ONLY material the writer (LLM or fallback) is allowed to use.

Every fact is a plain English sentence plus the path where it came from
(e.g. 'merchant.performance.delta_7d.calls_pct'). The validator later checks that
every number / date / name in the final message can be found in this sheet.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from .normalize import MONTHS, number_tokens, parse_dt

_ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_DMON = re.compile(r"\b(\d{1,2})\s+(" + "|".join(MONTHS) + r")[a-z]*\b", re.I)


@dataclass(frozen=True)
class Fact:
    key: str
    text: str
    source: str
    derived: bool = False
    kind: str = "verified"
    parents: tuple[str, ...] = ()


@dataclass
class FactSheet:
    facts: list = field(default_factory=list)
    _names: set = field(default_factory=set)

    def add(self, key: str, text: str, source: str, derived: bool = False,
            *, kind: str = "", parents: tuple[str, ...] = ()) -> str:
        if not text:
            return key
        self.facts = [f for f in self.facts if f.key != key]
        kind = kind or ("proposal" if source.startswith("category.offer_catalog") else "derived" if derived else "verified")
        self.facts.append(Fact(key, text, source, derived, kind, parents))
        return key

    def fork(self) -> FactSheet:
        return FactSheet(list(self.facts), set(self._names))

    def has(self, key: str) -> bool:
        return any(f.key == key for f in self.facts)

    def text(self, key: str) -> str:
        for f in self.facts:
            if f.key == key:
                return f.text
        return ""

    def allow_name(self, *names: str) -> None:
        for n in names:
            if n:
                self._names.add(n.lower())

    # -- what the validator needs ----------------------------------------
    def corpus(self) -> str:
        return (" ".join(f.text for f in self.facts) + " " + " ".join(self._names)).lower()

    def numbers(self) -> set:
        out: set = set()
        for f in self.facts:
            out.update(number_tokens(f.text))
        return out

    def dates(self) -> set:
        """{(day, month_index)} found in any fact, from ISO strings or '5 Nov' style."""
        out: set = set()
        for f in self.facts:
            for m in _ISO.finditer(f.text):
                out.add((int(m.group(3)), int(m.group(2))))
            for m in _DMON.finditer(f.text):
                mi = [x.lower() for x in MONTHS].index(m.group(2)[:3].lower()) + 1
                out.add((int(m.group(1)), mi))
        return out

    def to_list(self) -> list:
        return [{"id": f.key, "fact": f.text, "source": f.source, "kind": f.kind,
                 **({"depends_on": f.parents} if f.parents else {})} for f in self.facts]
