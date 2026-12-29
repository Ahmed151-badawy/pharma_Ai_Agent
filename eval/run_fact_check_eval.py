"""How well does the model-free half of the reviewer (app.reviewer.check_facts) catch a wrong fact?

    python -m eval.run_fact_check_eval

Every sentence of the drug guidelines that states a measured value is a true answer; so are answers built from the demo stock.
Each true answer must pass. Then one fact in it is changed (a dose, a temperature, a unit, a date, a batch id), and the check has
to notice. No model and no key is needed, and the result is the same on every run. What this does not measure: statements that
are wrong without a wrong number. Those are the reviewer agent's part.
"""
import random
import re
import sys
from datetime import date, timedelta
from pathlib import Path

from app.reviewer import _MEASURE, _plain, check_facts

BATCHES = [("AMX-2026", 15, 90), ("IBU-9942", 120, 400), ("MET-5510", 25, 25), ("IBU-1001", 30, -10)]
SAY_DATE = ("%Y-%m-%d", "%d %B %Y", "%B %d, %Y", "%d %b %Y")


def true_answers(today: date) -> list[tuple[str, str]]:
    """(answer, evidence) pairs in which every fact is right."""
    pairs = []
    for passage in Path("fda_guidelines.txt").read_text(encoding="utf-8").split("\n\n"):
        for sentence in re.split(r"(?<=[.;])\s+", passage):
            if _MEASURE.search(_plain(sentence)):
                pairs.append((sentence.strip(), passage))
    for (batch, units, days), form in ((b, f) for b in BATCHES for f in SAY_DATE):
        expires = today + timedelta(days=days)
        pairs.append((f"Batch {batch} has {units} units and expires on {expires.strftime(form)}.",
                      f"Columns: ['batch_id', 'quantity', 'expires']\nRows (1): [['{batch}', {units}, {expires!r}]]"))
    return pairs


def altered(answer: str, rng: random.Random) -> list[tuple[str, str]]:
    """The answer with one fact changed, once for every fact in it: (kind, wrong answer)."""
    wrong = []
    for m in _MEASURE.finditer(_plain(answer)):
        number, unit = float(m[1].replace(",", "")), m[2]
        other = number + rng.choice((-1, 1)) * max(1, round(number * rng.uniform(0.1, 0.6)))
        wrong.append(("value", f"{answer[:m.start(1)]}{other:g}{answer[m.end(1):]}"))
        if unit in ("mg", "mL"):
            wrong.append(("unit", f"{answer[:m.start(2)]}{'g' if unit == 'mg' else 'L'}{answer[m.end(2):]}"))
    if m := re.search(r"[A-Z]{3}-\d{4}", answer):
        digits = list(m[0][4:])
        i = rng.randrange(4)
        digits[i] = str((int(digits[i]) + rng.randint(1, 9)) % 10)
        wrong.append(("batch", answer.replace(m[0], m[0][:4] + "".join(digits))))
        year = re.search(r"\b20\d\d\b", answer.split("expires on")[1])[0]
        wrong.append(("date", answer[::-1].replace(year[::-1], str(int(year) + 1)[::-1], 1)[::-1]))
    return wrong


def main() -> int:
    today, rng = date(2026, 12, 29), random.Random(7)
    pairs = true_answers(today)
    false_alarms = [a for a, e in pairs if check_facts(a, e, today=today)[0]]
    seen: dict[str, list[bool]] = {}
    missed = []
    for answer, evidence in pairs:
        for kind, wrong in altered(answer, rng):
            caught = bool(check_facts(wrong, evidence, today=today)[0])
            seen.setdefault(kind, []).append(caught)
            if not caught:
                missed.append((kind, wrong))
    total = [c for results in seen.values() for c in results]
    print(f"True answers: {len(pairs)}, wrongly rejected: {len(false_alarms)}")
    print(f"Answers with one altered fact: {len(total)}, caught: {sum(total)} ({sum(total) / len(total):.1%})")
    for kind, results in seen.items():
        print(f"  {kind:6} {sum(results)} of {len(results)}")
    for kind, wrong in missed:
        print(f"  missed ({kind}): {wrong}")
    for answer in false_alarms:
        print(f"  wrongly rejected: {answer}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
