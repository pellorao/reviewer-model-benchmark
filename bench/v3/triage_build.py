"""Build triage development questions from the land-first run cache and the judge's rulings (no model call).

Reads .bank/notes/capval/cache.json (one JSON object per line: key, batch, result.opinions), the rulings in
.bank/notes/capval/verdicts-opus.json (lines {"k": "<question>:<fingerprint>", "v": {"verdict", "of"}}), the answer keys
and the land-first development items; derives one triage question per high opinion with `triage_derive`, and writes
items/<id>.json (scenario triage: severity rule text, finding row, diff) and keys/<id>.json (the gold class as `label`)
plus a leakcheck manifest into the bank.  Only counts are printed, never question content.

Every choice the design leaves open is a required option: --unjudged, --dedup, --cap (LABEL=N, or none), --max-per-question.
Without --write nothing is written.  A rerun skips items that already exist, so a stopped run can be repeated.
"""

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bankbuild
import leakcheck
import triage_derive

MAX_DIFF_CHARS = 100_000      # the triage tool refuses a longer prompt
LABELS = triage_derive.LABELS


def read_lines(path):
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


def runs_from_cache(rows, qids):
    """Landing runs in `triage_derive.derive` shape, in cache order: only land-first rows on the given questions."""
    runs = []
    for row in rows:
        qid = row["key"][0]
        if row["batch"].split("@")[0] != "land-first" or qid not in qids:
            continue
        findings = [{"fingerprint": o["fp"], "severity": o["severity"], "file": o["file"], "start": o["start"],
                     "end": o["end"], "claim": o.get("claim", "")} for o in row["result"]["opinions"]
                    if o.get("start") is not None]
        runs.append({"question": qid, "findings": findings})
    return runs


def rulings_from_verdicts(rows, keys):
    """{(question, fingerprint): ruling} for `triage_derive.gold`; a duplicate of a key defect takes that defect's severity,
    a duplicate of nothing known is no ruling (the opinion stays unjudged)."""
    out = {}
    for row in rows:
        qid, fp = row["k"].split(":")
        if qid not in keys:     # a ruling on a question of another scenario
            continue
        verdict, of = row["v"]["verdict"], row["v"].get("of")
        if verdict == "invalid":
            out[(qid, fp)] = {"valid": False}
        elif verdict == "valid":
            out[(qid, fp)] = {"valid": True}
        elif verdict == "duplicate":
            defect = next((d for d in keys[qid].get("defects", ()) if d["id"] == of), None)
            if defect:
                out[(qid, fp)] = {"valid": True, "severity": defect["severity"], "of": of}
    return out


def settled(question, keys, rulings):
    """True when the gold label of an opinion rests on the key or a ruling, not on the 'no ruling yet' default."""
    key = keys[question["question"]]
    ident = (question["question"], question["fingerprint"])
    return triage_derive.match(question["finding"], key) is not None or ident in rulings


def group_of(question, keys, rulings, dedup):
    """The dedup group of a question: its own fingerprint, or (dedup 'defect') the key defect it lands on."""
    qid, fp = question["question"], question["fingerprint"]
    if dedup == "defect":
        hit = triage_derive.match(question["finding"], keys[qid])
        if hit and hit[0] == "defect":
            return qid, hit[1]["id"]
        ruling = rulings.get((qid, fp))
        if ruling and ruling.get("of"):
            return qid, ruling["of"]
    return qid, fp


def order_key(question):
    return bankbuild.stable(question["question"] + ":" + question["fingerprint"])


def select(questions, keys, rulings, unjudged, dedup, caps, max_per_question, fits=lambda q: True):
    """The questions to write, with the counts of what was dropped and why; deterministic for the same inputs.
    `fits` leaves out a question that cannot be written (too long a diff) before dedup and caps count it."""
    counts = Counter(derived=len(questions))
    chosen = []
    for q in questions:
        if unjudged == "skip" and not settled(q, keys, rulings):
            counts["unjudged_dropped"] += 1
        elif not fits(q):
            counts["too_long_dropped"] += 1
        else:
            chosen.append(q)
    seen, grouped = set(), []
    for q in sorted(chosen, key=order_key):
        group = group_of(q, keys, rulings, dedup)
        if group in seen:
            counts["duplicate_dropped"] += 1
            continue
        seen.add(group)
        grouped.append(q)
    per_question, per_label, kept = Counter(), Counter(), []
    for q in grouped:
        if max_per_question and per_question[q["question"]] >= max_per_question:
            counts["question_cap_dropped"] += 1
        elif q["gold"] in caps and per_label[q["gold"]] >= caps[q["gold"]]:
            counts["class_cap_dropped"] += 1
        else:
            per_question[q["question"]] += 1
            per_label[q["gold"]] += 1
            kept.append(q)
    counts["kept"] = len(kept)
    return kept, counts


def finding_row(finding):
    """The finding as one audit-table row: severity, file:line, problem."""
    where = finding["file"] if finding["start"] is None else (
        f"{finding['file']}:{finding['start']}" + ("" if finding["end"] == finding["start"] else f"-{finding['end']}"))
    return f"| {finding['severity']} | {where} | {finding['claim'].replace('|', '/')} |"


def make_item(question, severity, diff):
    ident = bankbuild.item_id("triage", f"{question['question']}:{question['fingerprint']}")
    item = {"id": ident, "scenario": "triage", "split": "dev", "source": "derived",
            "origin": f"land-first opinion {question['fingerprint']} of {question['question']}",
            "severity": severity, "finding": finding_row(question["finding"]), "diff": diff}
    key = {"id": ident, "label": question["gold"], "defects": [], "known_false": []}
    return item, key


def write_json(path, data):
    tmp = path.with_name(path.name + ".part")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    tmp.replace(path)


def write_bank(bank, made):
    """Write new items and keys (existing ids are left alone) and a manifest of their finding rows; returns the new count."""
    fresh = [(i, k) for i, k in made if not (bank / "items" / f"{i['id']}.json").exists()]
    for item, key in fresh:
        write_json(bank / "keys" / f"{key['id']}.json", key)
        write_json(bank / "items" / f"{item['id']}.json", item)
    if fresh:
        number = len(list((bank / "manifest").glob("dev-*.json"))) + 1
        write_json(bank / "manifest" / f"dev-{number}.json", leakcheck.build_manifest(texts=[i["finding"] for i, _ in fresh] + [i["diff"] for i, _ in fresh]))
    return len(fresh)


def diff_from(source, item):
    """The land-first question's whole diff in the source repository."""
    return bankbuild.git("diff", item["base"], item["commits"][-1], cwd=source)


def load(bank):
    items = {}
    for path in sorted((bank / "items").glob("*.json")):
        item = json.loads(path.read_text(encoding="utf-8"))
        if item.get("split") == "dev" and item.get("scenario") == "land-first":
            items[item["id"]] = item
    keys = {q: json.loads((bank / "keys" / f"{q}.json").read_text(encoding="utf-8")) for q in items}
    notes = bank / "notes" / "capval"
    rows = read_lines(notes / "cache.json")
    rulings = rulings_from_verdicts(read_lines(notes / "verdicts-opus.json"), keys)
    return items, keys, rows, rulings


def parse_caps(texts):
    caps = {}
    for text in texts:
        if text == "none":     # an uncapped run has to be asked for
            continue
        label, _, number = text.partition("=")
        if label not in LABELS or not number.isdigit():
            raise SystemExit(f"--cap takes LABEL=N with LABEL one of {', '.join(LABELS)}: {text!r}")
        caps[label] = int(number)
    return caps


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--unjudged", choices=("skip", "ignore"), required=True,
                   help="an unmatched high opinion with no ruling: leave out, or label ignore")
    p.add_argument("--dedup", choices=("fingerprint", "defect"), required=True,
                   help="one question per opinion fingerprint, or per key defect (opinions of one defect collapse)")
    p.add_argument("--cap", action="append", required=True, metavar="LABEL=N|none", help="at most N questions of a class (repeatable); none = no cap")
    p.add_argument("--max-per-question", type=int, required=True, help="at most N triage questions from one land-first question; 0 = no limit")
    p.add_argument("--bank", type=Path, default=bankbuild.BANK)
    p.add_argument("--source", type=Path, default=bankbuild.SRC, help="repository the land-first diffs come from")
    p.add_argument("--severity-file", type=Path, help="text of the severity rule put in every question (needed with --write)")
    p.add_argument("--write", action="store_true", help="write items, keys and manifest; without it only counts are printed")
    a = p.parse_args(argv)
    items, keys, rows, rulings = load(a.bank)
    qids = set(items)
    questions = triage_derive.derive(runs_from_cache(rows, qids), keys, rulings)
    diffs = {}

    def fits(q):    # only a written question may use up a cap slot; counted when written, so the diff is cut once per land-first question
        if q["question"] not in diffs:
            diffs[q["question"]] = diff_from(a.source, items[q["question"]])
        return len(diffs[q["question"]]) <= MAX_DIFF_CHARS
    kept, counts = select(questions, keys, rulings, a.unjudged, a.dedup, parse_caps(a.cap), a.max_per_question,
                          fits if a.write else lambda q: True)
    print("derived", counts["derived"], "| " + " ".join(f"{k}={v}" for k, v in sorted(counts.items()) if k != "derived"))
    print("kept by class", dict(Counter(q["gold"] for q in kept)), "from", len({q["question"] for q in kept}), "land-first questions")
    if not a.write:
        return 0
    if not a.severity_file:
        raise SystemExit("--write needs --severity-file")
    severity = a.severity_file.read_text(encoding="utf-8").strip()
    made = [make_item(q, severity, diffs[q["question"]]) for q in kept]
    print("written", write_bank(a.bank, made), "too long", counts["too_long_dropped"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
