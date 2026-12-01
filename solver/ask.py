"""Questions answered with the solver's own rules, without changing anything.

- can_cover:     may this teacher cover this section in this lecture, and if not, which rule stops it
- cover_options: everyone who may cover a lecture (or each lecture of one teacher), and why the others may not
- what_if:       solve the day again with more teachers absent, saving nothing

Who is teaching where right now (after any adjustment) is passed in by the caller as `taught`.
"""
from __future__ import annotations

from .model import Problem
from .solve import Options, lecture_blocks, solve, unavailability
from .supabase_io import Rest, load_day


def _rules(p: Problem, kind: str):
    return [r for r in p.rules if r.rule_type == kind]


def _overlaps(p: Problem, a: str, b: str) -> bool:
    x, y = p.periods[a], p.periods[b]
    if None in (x.start, x.end, y.start, y.end):
        return a == b
    return x.start < y.end and x.end > y.start


def check_cover(p: Problem, taught: list[dict], teacher: str, section: str, pid: str, away_by_entry: set[str]) -> dict:
    """Blockers are reasons the teacher may not take the lecture; notes are things the admin should know."""
    blockers: list[str] = []
    notes: list[str] = []
    mine = [t for t in taught if t["teacher"] == teacher]
    counsellor = next((r for r in _rules(p, "counsellors") if teacher in r.teachers), None)
    if counsellor:
        cap = int(counsellor.params.get("max_per_day", 2))
        if sum(1 for t in mine if t["cover"]) >= cap:
            blockers.append(f"already has {cap} counsellor lectures ({counsellor.title})")
    elif teacher not in p.section_teachers.get(section, set()):
        blockers.append("does not teach this section")

    if teacher in away_by_entry:
        blockers.append("away at that time (today's entries)")
    for r in _rules(p, "available_window"):
        if teacher not in r.teachers or (r.params.get("days") and p.day not in r.params["days"]):
            continue
        number = p.periods[pid].number
        allowed, first = set(r.params.get("periods", [])), r.params.get("from_period")
        if number is not None and ((allowed and number not in allowed) or (first is not None and number < first)):
            blockers.append(f"rule: {r.title}")

    busy = next((t for t in mine if _overlaps(p, t["period"], pid)), None)
    if busy:
        blockers.append(f"already teaching {busy['section']} then")

    for r in _rules(p, "no_extra_lectures"):
        if teacher in r.teachers:
            blockers.append(f"rule: {r.title}")

    load = len({t["period"] for t in mine})
    for r in _rules(p, "max_lectures_per_day"):
        if counsellor or (r.teachers and teacher not in r.teachers):
            continue
        normal = int(r.params["max"])
        hard = normal + int(r.params.get("extra_allowed", 0))
        if load + 1 > hard:
            blockers.append(f"would have {load + 1} lectures (rule: {r.title})")
        elif load + 1 > normal:
            notes.append(f"would be lecture {load + 1}, above the usual {normal}")

    slot = (p.periods[pid].start, p.periods[pid].end)
    held = {(p.periods[t["period"]].start, p.periods[t["period"]].end) for t in mine} | {slot}
    for block in lecture_blocks(p):
        if slot not in block:
            continue
        i = block.index(slot)
        lo = hi = i
        while lo > 0 and block[lo - 1] in held:
            lo -= 1
        while hi < len(block) - 1 and block[hi + 1] in held:
            hi += 1
        run = hi - lo + 1
        for r in _rules(p, "consecutive_limit"):
            if (not r.teachers or teacher in r.teachers) and run > int(r.params.get("max", 3)):
                blockers.append(f"would be {run} in a row (rule: {r.title})")
        stopped = any("in a row" in b for b in blockers)
        for r in _rules(p, "avoid_consecutive"):
            if not stopped and (not r.teachers or teacher in r.teachers) and run > int(r.params.get("max", 2)):
                notes.append(f"{run} in a row")

    for r in _rules(p, "max_extra_per_section"):
        cap = int(r.params.get("max", 1))
        if sum(1 for t in mine if t["cover"] and t["section"] == section) >= cap:
            blockers.append(f"already has an extra lecture in {section} (rule: {r.title})")
    return {"teacher": teacher, "ok": not blockers, "blockers": blockers, "notes": notes, "load": load}


def ask(campus_id: str, day_iso: str, query: dict, taught_ids: list[dict], db: Rest | None = None) -> dict:
    db = db or Rest()
    kind = query.get("type")
    extra = [t for t in query.get("teacher_ids") or [] if isinstance(t, str)]
    loaded = load_day(campus_id, day_iso, db, extra_absent=extra if kind == "what_if" else None)
    p: Problem = loaded["problem"]
    key, tags, sec_id = loaded["key"], loaded["tags"], loaded["sec_id"]

    if kind == "what_if":
        added = {key(t) for t in extra} - {None}
        if not added:
            raise ValueError("Name a teacher to try as absent")
        result = solve(p, Options(time_limit_s=20.0))
        theirs = {(l.section, l.period) for l in p.lessons if any(e.teacher in added for e in l.entries)}
        cells = [{"section": c["section"], "period": c["period"], "codes": c["codes"], "after": c["after"] or ""}
                 for c in result.get("cells", []) if (c["section"], c["period_id"]) in theirs]
        return {"ok": result["status"] in ("OPTIMAL", "FEASIBLE"), "teachers": sorted(added),
                "summary": result.get("summary"), "cells": cells}

    # Translate the database's ids into the solver's keys.
    pid_of = {uuid: f"{tag}:{i + 1}" for tag, info in tags.items() for i, uuid in enumerate(info["period_ids"])}
    code_of = {v: k for k, v in sec_id.items()}
    taught = []
    for t in taught_ids:
        teacher, pid, section = key(str(t.get("teacher_id"))), pid_of.get(t.get("period_id")), code_of.get(t.get("section_id"))
        if teacher and pid and section:
            taught.append({"teacher": teacher, "period": pid, "section": section, "cover": bool(t.get("cover"))})

    # Entries only (availability rules are reported separately, by name).
    without_windows = Problem(**{**p.__dict__, "rules": [r for r in p.rules if r.rule_type != "available_window"]})
    away = unavailability(without_windows)
    counsellors = {t for r in _rules(p, "counsellors") for t in r.teachers}

    def number_to_pid(section: str, number: int) -> str | None:
        return next((q for q in p.sections[section].periods if p.periods[q].number == number), None)

    def options(section: str, pid: str, skip: str | None) -> dict:
        people = (p.section_teachers.get(section, set()) | counsellors) - {skip}
        checks = [check_cover(p, taught, t, section, pid, {x for x in people if pid in away.get(x, set())}) for t in sorted(people)]
        checks.sort(key=lambda c: (not c["ok"], len(c["notes"]), c["load"], c["teacher"]))
        return {"section": section, "period": p.periods[pid].number, "checks": checks}

    section = query.get("section")
    if section is not None:
        section = next((c for c in p.sections if c.replace("-", "").upper() == str(section).replace("-", "").upper()), None)
        if not section:
            raise ValueError("No such section today")
    teacher = key(query["teacher_id"]) if query.get("teacher_id") else None
    number = query.get("period")

    if kind == "can_cover":
        pid = number_to_pid(section, int(number)) if section and number is not None else None
        if not teacher or not pid:
            raise ValueError("Name the teacher, the section and the lecture")
        check = check_cover(p, taught, teacher, section, pid, {teacher} if pid in away.get(teacher, set()) else set())
        return {"ok": True, "section": section, "period": int(number), "check": check}

    if kind == "cover_options":
        if section and number is not None:
            pid = number_to_pid(section, int(number))
            if not pid:
                raise ValueError("No such lecture for that section")
            return {"ok": True, "slots": [options(section, pid, None)]}
        if teacher:
            own = [(l.section, l.period) for l in p.lessons
                   if not l.test and any(e.teacher == teacher for e in l.entries)]
            own.sort(key=lambda x: (p.periods[x[1]].start or 0, x[0]))
            return {"ok": True, "teacher": teacher, "slots": [options(s, q, teacher) for s, q in own]}
        raise ValueError("Name a teacher, or a section and lecture")
    raise ValueError("Unknown question")
