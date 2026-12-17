"""Whether two serial numbers can be compared, and where one sits in a range.

This is the piece the kit-fitment rules rest on, and the one most able to do
quiet damage. `174-MCA1-00G05-01` fits a GP40-50K up to serial 10230 and
`174-MCA2-00G05-01` from 10231 on, so a salesperson is quoted a different part
on the strength of a `>=` comparison. If that comparison is run against a
serial scheme that does not actually count upwards, the tool recommends the
wrong kit and gives no sign of it.

So the rule here is: **a comparison is refused unless the scheme is known to be
ordered.** `in_range()` returns None for "cannot say", which is a different
answer from False and callers must treat it as such.

Three things make a serial uncomparable, and all three are real in this data:

1. **The OEM's numbering is not chronological.** Bobcat/Doosan allocates in
   batches -- a higher sequence can predate a lower one. This is measurable in
   our own reference data: of 1111 adjacent sequence pairs within a prefix, 7
   (0.6%) have the higher number on the OLDER truck, two of them same-prefix
   and same-model (`21-00004` is 1995 while `21-00010` is 1994; `KP-00143` is
   2007 while `KP-00204` is 2006).

   **Doosan is ranged anyway** -- `BATCHED` -- on the user's ruling of
   2026-12-16, after being shown those figures. The reasoning is that a
   derived range here is built from *confirmed order records*, not from an
   assumption about build order: the endpoints are facts, and SSC accepts the
   interpolation between them. What the range claims is "kits were supplied
   across this span", never "these trucks were built in this order". The
   0.6% is the known cost: an interior serial on the wrong side of a batch
   boundary reads as confirmed, and the tool gives no sign. That was the
   trade, made with the number in hand.
2. **The sequence only counts within a scope.** A Hyster/Yale serial is
   prefix(4) + plant(1) + sequence + year(1), and the prefix names the design
   generation and model family. Sequence 01515 under prefix G004 has no
   relationship to 01515 under H177, so both points carry a scope and a
   comparison across scopes is refused.
3. **The OEM is simply not on file.** Most are. An unknown scheme returns None
   rather than falling back to string or integer order -- a plain `int()` of
   whatever digits appear is exactly the kind of guess that reads as confident
   and is wrong.

Adding an OEM means evidence, not inference: a documented serial structure, or
a range SSC already relies on. CAT/Mitsubishi is here because the kit sheet
states `serial # 00001-10230` and `10231+` as a plain running number.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# How an OEM's serials are structured.
ORDERED = "ordered"
# The numbers exist but do not count upwards in time, which is worse than
# having none. No OEM is currently listed this way; kept because the next one
# that turns up should land here rather than be forced into ORDERED.
UNORDERED = "unordered"
# Batch-allocated, and ranged anyway **on the authority of order records**
# rather than on build order. See `BATCHED` in the module docstring: this is a
# deliberate, measured trade, not a claim that the numbers are chronological.
BATCHED = "batched"
UNKNOWN = "unknown"

# Hyster/Yale: G004V01515D -> prefix G004, plant V, sequence 01515, year D.
# Mirrors serial_decode.SERIAL_RE; kept local so this module does not need a
# database session just to read a number out of a string.
_HY_RE = re.compile(
    r"^(?P<prefix>[A-Z][0-9][A-Z0-9][0-9])(?P<plant>[A-Z])(?P<seq>[0-9]{3,7})(?P<year>[A-Z])$"
)
# Doosan/Bobcat: FA00251, L7-00116, 21-00010 -> prefix(2) + sequence(4-5).
# Same shape as decoders/doosan.py SERIAL_RE. The prefix is the scope, for the
# same reason as Hyster/Yale: a sequence only counts inside one of them.
_DOOSAN_RE = re.compile(
    r"^(?P<prefix>[A-Z]{2}|[A-Z][0-9]|[0-9]{2})(?P<seq>[0-9]{4,5})$"
)
_ALL_DIGITS = re.compile(r"^[0-9]+$")
_SEPARATORS = re.compile(r"[\s\-_/.#]")

_SCHEMES: dict[str, str] = {
    "CAT/Mitsubishi": ORDERED,      # the kit sheet ranges on it: 00001-10230, 10231+
    "Hyster": ORDERED,              # within one prefix; see scope below
    "Yale": ORDERED,                # same scheme as Hyster
    "Bobcat/Doosan": BATCHED,       # ranged from records, not build order -- see above
}


@dataclass(frozen=True)
class SerialPoint:
    """A serial reduced to something comparable.

    `scope` is the part of the serial a sequence counts WITHIN -- the
    Hyster/Yale prefix, or "" where the OEM runs one sequence. Two points are
    only comparable when their scopes match.
    """
    scope: str
    sequence: int


def normalize_serial(serial: str | None) -> str:
    """Upper-case, separators removed. `L7-00116` and `l7 00116` are one string."""
    return _SEPARATORS.sub("", (serial or "")).upper()


def scheme(manufacturer: str | None) -> str:
    return _SCHEMES.get((manufacturer or "").strip(), UNKNOWN)


def scheme_is_ordered(manufacturer: str | None) -> bool:
    """May a serial here be placed in a range at all?

    True for ORDERED (the numbers count upwards) and for BATCHED (they do not,
    but SSC ranges them from confirmed records anyway -- see the docstring).
    False is still the answer that matters: it means no range can ever decide
    this truck, and only an exact serial on record can.
    """
    return scheme(manufacturer) in (ORDERED, BATCHED)


def serial_point(manufacturer: str | None, serial: str | None) -> SerialPoint | None:
    """A comparable point, or None when this serial cannot be placed.

    None covers every uncertain case -- an unordered or unknown OEM, a serial
    that does not fit the OEM's shape, an empty string. Callers must read None
    as "cannot say", never as "does not match".
    """
    if not scheme_is_ordered(manufacturer):
        return None
    raw = normalize_serial(serial)
    if not raw:
        return None

    oem = (manufacturer or "").strip()
    if oem in ("Hyster", "Yale"):
        m = _HY_RE.match(raw)
        if not m:
            return None
        # The prefix is the scope: a sequence only counts within one design
        # generation and model family.
        return SerialPoint(scope=m.group("prefix"), sequence=int(m.group("seq")))

    if oem == "CAT/Mitsubishi":
        if not _ALL_DIGITS.match(raw):
            return None
        return SerialPoint(scope="", sequence=int(raw))

    if scheme(oem) == BATCHED:
        m = _DOOSAN_RE.match(raw)
        if not m:
            return None
        # Scoped by prefix. Without this a sequence under FA would be compared
        # with one under KP, which is meaningless even granting the ruling
        # that records may range this OEM at all.
        return SerialPoint(scope=m.group("prefix"), sequence=int(m.group("seq")))

    return None


def comparable(a: SerialPoint | None, b: SerialPoint | None) -> bool:
    """Two points can be ordered against each other only within one scope."""
    return a is not None and b is not None and a.scope == b.scope


def in_range(manufacturer: str | None, serial: str | None,
             lo: int | None, hi: int | None, scope: str = "") -> bool | None:
    """Is this serial inside [lo, hi]? None means the question cannot be answered.

    `hi` of None is an open-ended range ("10231+"). `lo` of None is open at the
    bottom. Both None means the rule does not constrain the serial at all, which
    is True for any serial this OEM can place -- and still None for one it
    cannot, because we would be claiming a match we cannot support.
    """
    point = serial_point(manufacturer, serial)
    if point is None:
        return None
    if point.scope != scope:
        return None
    if lo is not None and point.sequence < lo:
        return False
    if hi is not None and point.sequence > hi:
        return False
    return True


def explain(manufacturer: str | None) -> str:
    """One sentence for the UI when a serial cannot be used, in plain terms."""
    s = scheme(manufacturer)
    if s == BATCHED:
        # Reached only when a Doosan serial failed to parse -- the scheme is
        # rangeable now, so the problem is the string, not the OEM.
        return (f"'{manufacturer}' serials read as a 2-character prefix and a "
                f"4-5 digit sequence (FA00251, L7-00116). This one does not, "
                f"so it cannot be placed in a range. Recorded as given and "
                f"matched exactly.")
    if s == ORDERED:
        # Reached only when an ordered OEM's serial failed to parse, so saying
        # the scheme is orderly reads as reassurance and explains nothing. Name
        # the shape instead -- for Hyster/Yale the usual cause is a bare
        # sequence with the prefix left off, which is what a sheet often holds.
        oem = (manufacturer or "").strip()
        if oem in ("Hyster", "Yale"):
            return (f"{oem} serials count only within their 4-character prefix, "
                    f"so the whole serial is needed (G004V01515D, not 01515). "
                    f"Recorded as given and matched exactly.")
        if oem == "CAT/Mitsubishi":
            return ("CAT/Mitsubishi serials are all digits (00001-10230). This "
                    "one is not, so it cannot be placed in a range. Recorded as "
                    "given and matched exactly.")
        return (f"This serial does not fit the shape on file for {oem or 'this manufacturer'}, "
                f"so it cannot be placed in a range. Recorded as given and matched exactly.")
    if s == UNORDERED:
        return (f"{manufacturer} allocates serial numbers in batches, so a higher "
                f"number can be an older truck. Serial ranges cannot be used here — "
                f"only an exact serial already on record.")
    return (f"No serial-number scheme is on file for {manufacturer or 'this manufacturer'}, "
            f"so a serial cannot be placed in a range. Record the serial and it can be "
            f"matched exactly.")
