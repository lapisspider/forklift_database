"""Turning order records into fitment ranges.

An order record is truth: order management records the kit that was genuinely
supplied. Where the sheet left a bound open, those records are what fills it
in, and this pass is what does the widening.

**A documented bound is a cutoff, not a suggestion.** (User's ruling,
2026-12-16, correcting the earlier reading that any record widened any range.)
The MCA1/MCA2 pair is `00001-10230` and `10231+` -- two complementary halves
of one decision, not two independent ranges. A record that pushed MCA1's
observed range past 10230 made *both* kits answer yes for a truck at 10232,
which is precisely what the serial split exists to prevent.

So records build a range only where there is nothing to cross: an open bound
(`10231+` has no `serial_hi`) or no documented rule at all. Where the sheet
states a bound, the sheet wins and the envelope is cut back to it
(`Envelope.clamp`). A record landing outside is not discarded -- it stays on
file, it still matches its own truck exactly, and it is reported as an overrun
for a person to settle, because it means either the sheet is out of date or
the wrong kit went on that machine. It just never moves the line.

WHAT IT WILL NOT DO
-------------------

**It never edits a `documented` row.** The plan's requirement is that you can
always see which part of a range came from the sheet and which came from the
field, and that is gone the moment the two are added together. So the documented
row is left exactly as the sheet wrote it and the observed envelope is kept
beside it as its own `observed` row. The effective range a salesperson sees is
the union of the two, and `app/fitment.py` reports each hit separately, so a
rule that has drifted far past its documented bound is visible rather than
blended away.

**It never narrows.** Observed rows only ever grow. The absence of a record at
some serial is not evidence that the kit does not fit there -- it is the much
more likely evidence that nobody has ordered one yet.

**It never ranges an unordered scheme.** Bobcat/Doosan allocates serials in
batches, so `>= 10231` means nothing there (app/serials.py). Records on an
unordered or unknown scheme produce no range at all; they are still recorded,
and `app/fitment.py` matches them by exact serial instead, which is stronger
evidence than any range and needs no scheme.

Observed rows are rebuilt from scratch on every pass -- they are derived data,
and recomputing is the only way a superseded record actually stops counting.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from . import fitment, serials
from .models import Kit, KitFitment, SerialRecord

DERIVED_BY = "derive"          # stamped on confirmed_by so the pass owns its rows


@dataclass
class Envelope:
    """The observed span of one (kit, OEM, model expression, serial scope)."""
    kit_id: int
    manufacturer: str
    model_expr: str
    scope: str
    lo: int
    hi: int
    count: int = 0
    lo_serial: str = ""
    hi_serial: str = ""
    models: set[str] = field(default_factory=set)
    # What the records spanned before a documented cutoff was applied. Equal to
    # lo/hi unless clamp() moved them; kept so the overrun can still be named.
    raw_lo: int | None = None
    raw_hi: int | None = None

    def widen(self, seq: int, serial: str, model: str) -> None:
        if seq < self.lo:
            self.lo, self.lo_serial = seq, serial
        if seq > self.hi:
            self.hi, self.hi_serial = seq, serial
        self.count += 1
        self.models.add(model)

    @property
    def overran(self) -> bool:
        """Records fell outside the documented cutoff and were cut back."""
        return (self.raw_lo, self.raw_hi) != (None, None) and \
               (self.raw_lo != self.lo or self.raw_hi != self.hi)

    def clamp(self, cutoffs: list[KitFitment]) -> bool:
        """Cut this envelope back inside the documented bounds.

        A documented bound is a **cutoff**, not a suggestion: the MCA1/MCA2
        pair is 00001-10230 and 10231+, and those are complementary halves of
        one decision. Letting an order record push MCA1's observed range past
        10230 makes both kits answer yes for a truck at 10232, which is the
        one thing the serial split exists to prevent.

        So records only ever build a range where there is nothing to cross --
        an open bound (`10231+` has no `serial_hi`) or no documented rule at
        all. Where the sheet states a bound, the sheet wins.

        Returns False when nothing survives: every record sat outside, so
        there is no observed range to write. The records are still on file and
        still match their own trucks exactly; the overrun is reported instead.
        """
        self.raw_lo, self.raw_hi = self.lo, self.hi
        for doc in cutoffs:
            if doc.serial_lo is not None:
                self.lo = max(self.lo, doc.serial_lo)
            if doc.serial_hi is not None:
                self.hi = min(self.hi, doc.serial_hi)
        return self.lo <= self.hi


@dataclass
class Conflict:
    """Two kits both claiming one truck -- for the 'needs attention' view."""
    manufacturer: str
    model: str
    serial: str
    skus: list[str]


@dataclass
class DeriveReport:
    envelopes: list[Envelope] = field(default_factory=list)
    conflicts: list[Conflict] = field(default_factory=list)
    beyond_documented: list[tuple[Envelope, KitFitment]] = field(default_factory=list)
    unplaceable: list[SerialRecord] = field(default_factory=list)
    unlinked: list[SerialRecord] = field(default_factory=list)
    no_rule: list[Envelope] = field(default_factory=list)
    # Envelopes where every record sat outside the documented cutoff, so no
    # observed range was written at all. Each one is a record that contradicts
    # the sheet rather than extending it, and wants a person.
    all_outside: list[Envelope] = field(default_factory=list)
    removed: int = 0
    written: int = 0


def _active(db: Session) -> list[SerialRecord]:
    return (db.query(SerialRecord)
            .filter(SerialRecord.status == "active")
            .order_by(SerialRecord.id)
            .all())


def analyse(db: Session) -> DeriveReport:
    """Work out what the records say. Writes nothing."""
    report = DeriveReport()
    rules = db.query(KitFitment).filter(KitFitment.origin == "documented").all()
    by_kit: dict[int, list[KitFitment]] = defaultdict(list)
    for r in rules:
        by_kit[r.kit_id].append(r)

    envelopes: dict[tuple, Envelope] = {}
    claims: dict[tuple[str, str, str], set[str]] = defaultdict(set)

    for rec in _active(db):
        if rec.kit_id is None:
            report.unlinked.append(rec)
            continue

        # Which documented rule does this record land on? The record names a
        # single truck; the rules name expressions.
        matched = [r for r in by_kit.get(rec.kit_id, [])
                   if r.manufacturer == rec.manufacturer
                   and fitment.expr_matches(rec.manufacturer, r.model_expr, rec.model)]

        if rec.serial_norm:
            claims[(rec.manufacturer, rec.model, rec.serial_norm)].add(
                rec.part_number)

        point = serials.serial_point(rec.manufacturer, rec.serial)
        if point is None:
            # Recorded, but it cannot widen anything. The exact-serial match in
            # app/fitment.py is what makes this record useful.
            report.unplaceable.append(rec)
            continue

        # An expression to hang the envelope on: the documented rule's wording
        # where there is one, else the record's own model.
        exprs = [r.model_expr for r in matched] or [rec.model]
        for expr in exprs:
            key = (rec.kit_id, rec.manufacturer, expr, point.scope)
            env = envelopes.get(key)
            if env is None:
                env = Envelope(kit_id=rec.kit_id, manufacturer=rec.manufacturer,
                               model_expr=expr, scope=point.scope,
                               lo=point.sequence, hi=point.sequence,
                               lo_serial=rec.serial, hi_serial=rec.serial)
                envelopes[key] = env
            env.widen(point.sequence, rec.serial, rec.model)

    for (oem, model, serial), skus in claims.items():
        if len(skus) > 1:
            report.conflicts.append(
                Conflict(oem, model, serial, sorted(skus)))

    report.envelopes = sorted(envelopes.values(),
                              key=lambda e: (e.kit_id, e.manufacturer, e.model_expr))

    # Which envelopes say something the sheet did not -- and cut them back to
    # what the sheet allows. Reported first, clamped second: once an envelope
    # is inside its bounds there is nothing left to notice.
    kept: list[Envelope] = []
    for env in report.envelopes:
        docs = [r for r in by_kit.get(env.kit_id, [])
                if r.manufacturer == env.manufacturer
                and r.model_expr == env.model_expr]
        if not docs:
            # No sheet rule behind it, so there is no cutoff to cross and the
            # records are the only authority. Stands as measured.
            report.no_rule.append(env)
            kept.append(env)
            continue

        # Only a `range` rule states a bound, and only one on the same serial
        # scope governs this envelope -- a Hyster R177 range says nothing
        # about a truck whose serial carries a different prefix.
        cutoffs = [d for d in docs if d.condition == "range"
                   and (d.serial_scope or "") == (env.scope or "")]
        for doc in cutoffs:
            if (doc.serial_lo is not None and env.lo < doc.serial_lo) or \
               (doc.serial_hi is not None and env.hi > doc.serial_hi):
                report.beyond_documented.append((env, doc))

        if env.clamp(cutoffs):
            kept.append(env)
        else:
            # Every record sat outside the cutoff, so there is no observed
            # range at all. Dropping it is the point: writing one would be
            # claiming the kit fits serials the sheet rules out.
            report.all_outside.append(env)
    report.envelopes = kept
    return report


def _note(env: Envelope) -> str:
    models = ", ".join(sorted(env.models))
    if env.count == 1:
        return (f"1 order record: serial {env.hi_serial} ({models}). "
                f"Observed, not from the kit sheet.")
    return (f"{env.count} order records: serials {env.lo_serial} to "
            f"{env.hi_serial} ({models}). Observed, not from the kit sheet.")


def apply(db: Session, report: DeriveReport | None = None) -> DeriveReport:
    """Rebuild the `observed` rows from the records. Returns what it did."""
    report = report or analyse(db)

    stale = (db.query(KitFitment)
             .filter(KitFitment.origin == "observed",
                     KitFitment.confirmed_by == DERIVED_BY)
             .all())
    report.removed = len(stale)
    for row in stale:
        db.delete(row)
    db.flush()

    now = datetime.now(timezone.utc)
    for env in report.envelopes:
        db.add(KitFitment(
            kit_id=env.kit_id, manufacturer=env.manufacturer,
            model_expr=env.model_expr, condition="range",
            serial_lo=env.lo, serial_hi=env.hi, serial_scope=env.scope,
            origin="observed", source_note=_note(env),
            confirmed_by=DERIVED_BY, confirmed_at=now,
        ))
        report.written += 1
    db.commit()
    return report


def describe(db: Session, report: DeriveReport) -> list[str]:
    """The pass as lines for a console or a 'needs attention' page."""
    skus = {k.id: k.sku for k in db.query(Kit).all()}
    out = [
        f"order records considered: {len(_active(db))}",
        f"observed ranges derived:  {len(report.envelopes)}",
        f"records with no kit link: {len(report.unlinked)}",
        f"records with an unplaceable serial: {len(report.unplaceable)} "
        f"(matched exactly instead, never ranged)",
    ]
    if report.no_rule:
        out.append(f"\nobserved ranges with no documented rule behind them "
                   f"({len(report.no_rule)}):")
        for env in report.no_rule:
            out.append(f"    {skus.get(env.kit_id, env.kit_id):<22} "
                       f"{env.manufacturer:<16} {env.model_expr:<16} "
                       f"{env.lo}-{env.hi}  ({env.count} records)")
    if report.beyond_documented:
        out.append(f"\nNEEDS ATTENTION -- records outside the documented cutoff "
                   f"({len(report.beyond_documented)}):")
        for env, doc in report.beyond_documented:
            # raw_lo/raw_hi, not lo/hi: the envelope has been cut back to the
            # cutoff by now, so reporting its bounds would print the sheet's
            # own numbers back and say nothing. What a person needs is how far
            # the records actually went.
            reached = f"{env.raw_lo if env.raw_lo is not None else env.lo}-" \
                      f"{env.raw_hi if env.raw_hi is not None else env.hi}"
            out.append(f"    {skus.get(env.kit_id, env.kit_id):<22} "
                       f"{env.manufacturer} {env.model_expr}: "
                       f"sheet says {doc.serial_display}, records reach "
                       f"{reached} (range held at the cutoff)")
    if report.all_outside:
        out.append(f"\nNEEDS ATTENTION -- every record outside the cutoff, so "
                   f"no range was derived ({len(report.all_outside)}):")
        for env in report.all_outside:
            out.append(f"    {skus.get(env.kit_id, env.kit_id):<22} "
                       f"{env.manufacturer} {env.model_expr}: "
                       f"{env.count} record(s) at {env.raw_lo}-{env.raw_hi}")
    if report.conflicts:
        out.append(f"\nNEEDS ATTENTION -- one truck, several kits "
                   f"({len(report.conflicts)}):")
        for c in report.conflicts:
            out.append(f"    {c.manufacturer} {c.model} serial {c.serial}: "
                       f"{', '.join(c.skus)}")
    return out
