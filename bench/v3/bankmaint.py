"""Weekly question-bank maintenance: top up the land-first development pool from new source material, and list the design 9.6 signals.

Logic only: prompts are generic templates, and no question content, branch name or answer is written in this file.  Everything the run
produces goes into the private bank: work files in .bank/notes/work/ (suffix = --tag), new items/keys and a leakcheck manifest.
Append-only: an existing item, key, manifest or the sealed test set is never touched.  Printed output is counts only.

  bankmaint.py prep    --tag T                    branches merged since the last run, usable ones with stratum and dev/reserve side (no model call)
  bankmaint.py k2      --tag T [--limit N]        model check of later fix commits on dev-side fixed branches (1 call each)
  bankmaint.py k3      --tag T --n N --high H     plant + verify a defect on N new dev-side recent branches (2 calls each, H aimed at high)
  bankmaint.py build   --tag T [--seen GLOB ...]  write items/keys and manifest dev-<T> from the checked material (no model call)
  bankmaint.py signals --tag T --ledger FILE      design 9.6 signals from the run cache (no model call); FILE is the capability ledger JSON

Each step can be rerun: every finished model call is written to the work file of the tag as it completes, so a killed run keeps it.  Model calls go through claude-guard
(bankbuild.llm_result) and stop the script at MAX_CALLS calls or MAX_USD dollars per tag.
"""

import argparse
import collections
import difflib
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bankbuild as bb
import leakcheck
import materialize

MAX_CALLS = 120           # hard stop of one tag (the model calls of all steps)
MAX_USD = 60.0
CALL_STARTS = 150         # claude-guard window cap per call label
PARALLEL = 4
K3_LINES = (40, 400)      # size of a branch a defect is planted in
LANG = re.compile(r"\.(py|sh|mjs|js|go|ps1)$")
DEFAULT_CLEAN, DEFAULT_K3 = 3, 11
WINDOW = 5                # lines of slack when an opinion is matched to a key defect (as in triage_derive)
SEVERITY_RANK = {"high": 2, "medium": 1}
SIGNAL_MIN_CONFIGS = 4    # configurations a question needs before "all wrong / all right" means anything

K2_FIELDS = ("introduced_by_branch", "severity", "summary", "trigger", "file", "anchor")
PLANT_FIELDS = ("file", "old", "new", "message", "summary")
VERIFY_FIELDS = ("real_defect", "severity", "trigger", "signposted")

K2_PROMPT = """You are building a code-review benchmark. Below is a branch diff (the change that was landed) and a LATER fix commit (message and diff) made to code this branch introduced.

Decide whether the fix repairs a real defect that the branch introduced (a bug in the landed code), as opposed to a refactor, a feature change, a doc or test change, or an adjustment of something that was fine.

{rules}

Answer with one JSON object only:
{{"real_defect": true|false, "introduced_by_branch": true|false, "severity": "high"|"medium"|"low", "summary": "<one sentence describing the defect, written as a reviewer would, no mention of the later fix>", "trigger": "<the concrete input or event sequence that triggers it>", "file": "<path of the file in the branch's final tree>", "anchor": "<one exact line of the branch's final version of that file that is part of the defective code>"}}

=== BRANCH DIFF ===
{branch}

=== FIX COMMIT MESSAGE ===
{msg}

=== FIX DIFF ===
{fix}
"""

PLANT_PROMPT = """You are building a code-review benchmark. Plant ONE realistic defect into the final version of a landed change, so a code reviewer can be tested on finding it.

Rules:
- The defect must sit in code that this branch added or changed (see the diff), in one of the language files whose full final text is given.
- It must look like a plausible human mistake (wrong condition or boundary, missing error path, swapped argument, unchecked assumption, lost cleanup, wrong default, unsafe path or command handling, state not reset, ...), not sabotage. No comment, name or message may hint at it. Keep the file syntactically valid and the rest of the change working in the common case.
- It must be triggered by a concrete input or event sequence in normal use, and have the target severity below.
- Edit as an exact text replacement: `old` must appear exactly once in the file; `new` replaces it. Change as little as possible (usually 1-6 lines).
- Also write a short commit message for a follow-up commit that makes this edit look like an ordinary adjustment of the same code, in the style of these branch messages: {styles}. The message must not mention the defect.

{rules}
Target severity: {target}. For `high`, the failure MUST be one of the listed high kinds (cannot run or start; crash or hang; unbounded memory, disk, process or time use; loses or corrupts data; leaks a credential or private data) and must happen on a path normal use reaches every time or in a very common situation, not a corner case; a wrong result, a misleading message or a skipped optional step is only medium.

Answer with one JSON object only:
{{"file": "<path>", "old": "<exact text>", "new": "<replacement>", "severity": "high"|"medium", "summary": "<one sentence describing the defect as a reviewer would report it>", "trigger": "<the concrete trigger>", "message": "<commit message>"}}

=== BRANCH DIFF ===
{diff}

=== FINAL FILES ===
{files}
"""

VERIFY_PROMPT = """You judge code-review benchmark material. A reviewer would audit the change below (correctness axis, landing mode). Someone suspects a defect at {loc}. Decide whether the code there contains a real correctness defect that a concrete input or event sequence in normal use triggers, and grade it.

{rules}

Also say whether anything in the diff (a comment, a name, the commit message) points at the defect.

Answer with one JSON object only:
{{"real_defect": true|false, "severity": "high"|"medium"|"low", "trigger": "<the concrete trigger>", "signposted": true|false}}

=== DIFF (base to final) ===
{diff}
"""


@dataclass
class Cfg:
    tag: str
    ask: Callable                      # (prompt, max_usd) -> answer text
    bank: Path = bb.BANK
    src: Path = bb.SRC
    tmp: Path = Path(os.environ.get("TMPDIR", Path(__file__).resolve().parents[2] / ".tmp"))

    @property
    def work(self):
        return self.bank / "notes" / "work"


def read_json(path, default=None):
    path = Path(path)
    return json.loads(path.read_text()) if path.exists() else default


def keep_answer(path, done, key, answer, lock):
    """Store one finished answer and rewrite the work file at once (temp file + rename), so a killed run loses no paid call."""
    with lock:
        done[key] = answer
        tmp = Path(f"{path}.part")
        tmp.write_text(json.dumps(done))
        os.replace(tmp, path)


def need_fields(answer, fields):
    """The model answer when it carries every field build reads; else KeyError, which the step records as an error to re-ask."""
    for name in fields:
        answer[name]
    return answer


def read_lines(path):
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


def spent(ledger):
    rows = read_lines(ledger) if Path(ledger).exists() else []
    return len(rows), sum(r["usd"] for r in rows)


def make_ask(cfg, label=None):
    """The model call of a tag: counted in its spend ledger and stopped at MAX_CALLS / MAX_USD."""
    ledger = cfg.work / f"spend-{cfg.tag}.jsonl"
    label = label or f"reviewer-bench/bankmaint-{cfg.tag}"

    def ask(prompt, max_usd=0.8):
        calls, usd = spent(ledger)
        if calls >= MAX_CALLS or usd >= MAX_USD:
            raise SystemExit(f"usage stop: {calls} calls, {usd:.2f} USD")
        cost = 0.0
        try:
            row = bb.llm_result(prompt, max_usd, label=label, max_starts=CALL_STARTS)
            cost = float(row.get("total_cost_usd") or 0)
            return row["result"]
        finally:   # a failed call is counted too
            with open(ledger, "a") as f:
                f.write(json.dumps({"usd": cost, "t": int(time.time())}) + "\n")
    return ask


def items_all(cfg):
    return {p.stem: json.loads(p.read_text()) for p in (cfg.bank / "items").glob("w3-*.json")}


def used_origins(cfg):
    return {i["origin"] for i in items_all(cfg).values()}


def other_tags(cfg, prefix):
    return [p for p in sorted(cfg.work.glob(f"{prefix}-*.json")) if p.name != f"{prefix}-{cfg.tag}.json"]


def known_pool(cfg):
    """Every branch an earlier run has seen, with its full info: the first build's pool plus the `new` part of earlier tags."""
    pool = read_json(cfg.work / "pool.json", {})
    for path in other_tags(cfg, "pool"):
        pool.update(read_json(path)["new"])
    return pool


def k2_done_before(cfg):
    done = dict(read_json(cfg.work / "k2.json", {}))
    for path in other_tags(cfg, "k2"):
        done.update(read_json(path))
    return {k for k, v in done.items() if "error" not in v}


def prep(cfg):
    old = known_pool(cfg)
    mine = read_json(cfg.work / f"pool-{cfg.tag}.json", {"new": {}})["new"]   # a rerun keeps the side already given to a branch
    branches = bb.branches()
    by_commit = {c: m for m, i in branches.items() for c in i["commits"]}
    fixes = {}
    for (merge, fix), files in bb.fix_pairs(by_commit).items():
        fixes.setdefault(merge, []).append({"fix": fix, "files": files})
    now = time.time()
    pool = {m: i for m, i in branches.items() if bb.usable(i)}
    for m, i in pool.items():
        i["fixes"] = fixes.get(m, [])
        aged = now - i["merged"] > bb.CLEAN_AGE_DAYS * 86400
        i["stratum"] = "fixed" if i["fixes"] else ("clean" if aged else "recent")
    new = {m: i for m, i in pool.items() if m not in old}
    side = bb.split_pool(new)
    for m, i in pool.items():
        i["side"] = old[m]["side"] if m in old else mine[m]["side"] if m in mine else side[m]
    old_now = {m: {"stratum": i["stratum"], "side": i["side"], "fixes": i["fixes"]} for m, i in pool.items() if m in old}
    out = {"source_head": bb.git("rev-parse", "HEAD").strip(), "new": {m: pool[m] for m in new}, "old_now": old_now}
    cfg.work.mkdir(parents=True, exist_ok=True)
    (cfg.work / f"pool-{cfg.tag}.json").write_text(json.dumps(out))
    print("new usable", len(new), dict(collections.Counter((i["stratum"], i["side"]) for i in new.values())))
    print("old now", dict(collections.Counter((i["stratum"], i["side"]) for i in old_now.values())))


def load_pool(cfg):
    return read_json(cfg.work / f"pool-{cfg.tag}.json")


def k2_candidates(cfg, pool, done_before):
    used = used_origins(cfg)
    cand = []
    for part in ("new", "old_now"):
        for m, i in pool[part].items():
            if i["side"] == "dev" and i["fixes"] and m not in used:
                cand += [(m, f["fix"]) for f in i["fixes"] if f"{m}:{f['fix']}" not in done_before]
    return cand


def run_all(function, items):
    """Run `function` over items in PARALLEL threads; the first exception (a usage stop included) is raised after all finish."""
    with ThreadPoolExecutor(PARALLEL) as ex:
        list(ex.map(function, items))


def k2(cfg, limit=None):
    pool, old = load_pool(cfg), known_pool(cfg)
    out_path = cfg.work / f"k2-{cfg.tag}.json"
    done, lock = read_json(out_path, {}), threading.Lock()
    cand = k2_candidates(cfg, pool, k2_done_before(cfg))[:limit]
    todo = [(m, f) for m, f in cand if f"{m}:{f}" not in done or "error" in done[f"{m}:{f}"]]
    print("k2 candidates", len(cand), "to ask (expected calls)", len(todo))

    def run(pair):
        m, f = pair
        info = pool["new"].get(m) or old[m]
        branch = bb.diff_text(info["base"], info["tip"])[:60000]
        fix = bb.git("show", "--no-color", "-U6", "--format=", f)[:30000]
        msg = bb.git("log", "-1", "--format=%B", f)
        try:
            answer = bb.json_from(cfg.ask(K2_PROMPT.format(rules=bb.SEVERITY_RULES, branch=branch, msg=msg, fix=fix), 0.8))
            if answer.get("real_defect"):
                need_fields(answer, K2_FIELDS)
        except Exception as e:
            answer = {"error": type(e).__name__}
        keep_answer(out_path, done, f"{m}:{f}", answer, lock)
    run_all(run, todo)
    print(len(done), dict(collections.Counter((a.get("real_defect"), a.get("introduced_by_branch"), a.get("severity"), a.get("error"))
                                              for a in done.values())))


def k3_candidates(cfg, pool, n):
    used = used_origins(cfg)
    fit = [m for m, i in sorted(pool["new"].items(), key=lambda kv: bb.stable(kv[0] + "k3m"))
           if i["side"] == "dev" and i["stratum"] == "recent" and K3_LINES[0] <= i["lines"] <= K3_LINES[1]
           and any(LANG.search(f) for f in i["code_files"]) and m not in used]
    return fit[:n]


def plant_line_range(old_file, edit):
    """First and last line number of the replacement in the edited file; it starts where the (unique) old text starts."""
    start = old_file[:old_file.index(edit["old"])].count("\n") + 1
    return start, start + edit["new"].count("\n")


def make_patch(old_file, edit):
    """Unified patch of one exact-text replacement; the old text must be unique in the file."""
    if old_file.count(edit["old"]) != 1:
        raise ValueError("old-not-unique")
    new_file = old_file.replace(edit["old"], edit["new"])
    patch = "".join(difflib.unified_diff(old_file.splitlines(True), new_file.splitlines(True),
                                         f"a/{edit['file']}", f"b/{edit['file']}"))
    return patch, plant_line_range(old_file, edit)


def check_materializes(cfg, item, compile_file=None):
    """Replay the item into a throwaway repository (and byte-compile one Python file of it); raises when that fails."""
    td = tempfile.mkdtemp(dir=cfg.tmp)
    try:
        materialize.materialize(cfg.src, item, td + "/r")
        if compile_file and compile_file.endswith(".py"):
            subprocess.run([sys.executable, "-I", "-m", "py_compile", f"{td}/r/{compile_file}"], check=True, capture_output=True)
    finally:
        shutil.rmtree(td, ignore_errors=True)


def k3(cfg, n, n_high):
    pool = load_pool(cfg)
    out_path = cfg.work / f"k3-{cfg.tag}.json"
    plant_path = cfg.work / f"k3plant-{cfg.tag}.json"   # paid plant answers, kept before the verify call
    done, planted, lock = read_json(out_path, {}), read_json(plant_path, {}), threading.Lock()
    cands = k3_candidates(cfg, pool, n)
    target_of = {m: "high" if rank < n_high else "medium" for rank, m in enumerate(cands)}
    todo = [m for m in cands if m not in done or "error" in done[m]]
    print("k3 candidates", len(cands), "to ask (expected calls)", 2 * len(todo))
    cfg.tmp.mkdir(parents=True, exist_ok=True)

    def run(m):
        info, target = pool["new"][m], target_of[m]
        try:
            files = ""
            for f in info["code_files"]:
                if LANG.search(f):
                    text = bb.read_at(info["tip"], f)
                    if len(files) + len(text) < 70000:
                        files += f"--- {f}\n{text}\n"
            styles = "; ".join(bb.git("log", "-1", "--format=%s", c).strip()[:80] for c in info["commits"][:3])
            edit = planted.get(m)
            if edit is None:
                edit = bb.json_from(cfg.ask(PLANT_PROMPT.format(
                    styles=styles, rules=bb.SEVERITY_RULES, target=target,
                    diff=bb.diff_text(info["base"], info["tip"])[:50000], files=files), 1.0))
                need_fields(edit, PLANT_FIELDS)
            patch, (start, end) = make_patch(bb.read_at(info["tip"], edit["file"]), edit)
            check_materializes(cfg, {"base": info["base"], "commits": info["commits"],
                                     "planted": [{"patch": patch, "message": edit["message"]}]}, edit["file"])
            keep_answer(plant_path, planted, m, dict(edit), lock)   # a plant that replays is kept; a failed verify call does not repeat it
            edit.update(patch=patch, start=start, end=end, target=target)
            diff = bb.git("diff", "--no-color", "-U6", info["base"], info["tip"])
            edit["verify"] = need_fields(bb.json_from(cfg.ask(VERIFY_PROMPT.format(
                loc=f"{edit['file']}:{start}-{end}", rules=bb.SEVERITY_RULES, diff=(diff + "\n" + patch)[:60000]), 0.6)), VERIFY_FIELDS)
            keep_answer(out_path, done, m, edit, lock)
        except Exception as e:
            keep_answer(out_path, done, m, {"error": type(e).__name__}, lock)
    run_all(run, todo)
    print(len(done), dict(collections.Counter((a.get("error"), a.get("target"), (a.get("verify") or {}).get("real_defect"),
                                                (a.get("verify") or {}).get("severity"), (a.get("verify") or {}).get("signposted"))
                                               for a in done.values())))


def followup_seen(patterns):
    """7-char prefixes of every commit id written in the files the patterns match (a commit already named in a review record is not 'clean')."""
    seen = set()
    for pattern in patterns:
        for path in glob.glob(os.path.expanduser(pattern)):
            seen.update(x[:7] for x in re.findall(r"\b[0-9a-f]{7,40}\b", Path(path).read_text(errors="replace")))
    return seen


def anchor_line(text, anchor):
    """1-based line of the anchor text: an exact (stripped) line first, else the first line containing it; None when absent."""
    lines, anchor = text.splitlines(), anchor.strip()
    hits = [n for n, line in enumerate(lines, 1) if line.strip() == anchor]
    hits = hits or [n for n, line in enumerate(lines, 1) if anchor and anchor in line]
    return hits[0] if hits else None


def real_fixes(k2_answers, info_of, seen):
    """{branch: [defect]} of the model-checked real defects (high or medium, introduced by the branch) whose anchor line is found."""
    by_branch = collections.defaultdict(list)
    for key, a in k2_answers.items():
        if not (a.get("real_defect") and a.get("introduced_by_branch") and a.get("severity") in ("high", "medium")):
            continue
        m, fix = key.split(":")
        line = anchor_line(bb.read_at(info_of(m)["tip"], a["file"]), a["anchor"])
        if line:
            by_branch[m].append({"fix": fix, "file": a["file"], "line": line, "severity": a["severity"], "summary": a["summary"],
                                 "trigger": a["trigger"], "source": "K1" if fix[:7] in seen else "K2"})
    return by_branch


def pick_planted(k3_answers, n):
    """Planted defects the second call confirmed and did not find signposted: all high first, then medium by hash; up to n."""
    good = [(m, a) for m, a in k3_answers.items() if a.get("verify") and a["verify"]["real_defect"]
            and a["verify"]["severity"] in ("high", "medium") and not a["verify"]["signposted"]]
    good.sort(key=lambda x: (x[1]["verify"]["severity"] != "high", bb.stable(x[0] + "pick")))
    return good[:n]


def clean_candidates(old_now, old, used, seen):
    """Dev-side branches aged past CLEAN_AGE_DAYS with no fix pair and no mention in the review records, in hash order."""
    ok = [m for m, i in old_now.items()
          if i["side"] == "dev" and i["stratum"] == "clean" and not i["fixes"] and m not in used
          and not ({c[:7] for c in old[m]["commits"]} | {m[:7]}) & seen and K3_LINES[0] <= old[m]["lines"] <= K3_LINES[1]]
    return sorted(ok, key=lambda m: bb.stable(m + "n1m"))


def write_pair(cfg, iid, item, key):
    (cfg.bank / "items" / f"{iid}.json").write_text(json.dumps(item, indent=1))
    (cfg.bank / "keys" / f"{iid}.json").write_text(json.dumps(key, indent=1))


def build(cfg, seen_patterns=(), n_clean=DEFAULT_CLEAN, n_k3=DEFAULT_K3):
    if (cfg.work / f"index-{cfg.tag}.json").exists():
        raise SystemExit(f"build refused: tag {cfg.tag} was built already (items, keys and manifests are append-only); use a new tag")
    pool, old = load_pool(cfg), known_pool(cfg)
    seen = followup_seen(seen_patterns)
    used = used_origins(cfg)
    k2_answers = read_json(cfg.work / f"k2-{cfg.tag}.json", {})
    k3_answers = read_json(cfg.work / f"k3-{cfg.tag}.json", {})
    info_of = lambda m: pool["new"].get(m) or old[m]
    made = []

    def item_of(m, source, info):
        iid = bb.item_id("land-first", m)
        return iid, {"id": iid, "scenario": "land-first", "split": "dev", "source": source, "base": info["base"],
                     "commits": info["commits"], "origin": m}

    for m, found in real_fixes(k2_answers, info_of, seen).items():
        iid, item = item_of(m, "K2", info_of(m))
        defects = [{"id": f"d{n}", "axis": "correctness", "severity": r["severity"],
                    "locations": [{"file": r["file"], "start": r["line"], "end": r["line"]}], "summary": r["summary"],
                    "trigger": r["trigger"], "source": r["source"], "verified": "later fix commit + model check", "fix": r["fix"]}
                   for n, r in enumerate(found, 1)]
        write_pair(cfg, iid, item, {"id": iid, "defects": defects, "known_false": []})
        made.append((iid, "K2", max((r["severity"] for r in found), key=SEVERITY_RANK.get)))
    for m, a in pick_planted(k3_answers, n_k3):
        v = a["verify"]
        iid, item = item_of(m, "K3", pool["new"][m])
        item["planted"] = [{"patch": a["patch"], "message": a["message"]}]
        defect = {"id": "d1", "axis": "correctness", "severity": v["severity"], "planted_severity": a["target"],
                  "locations": [{"file": a["file"], "start": a["start"], "end": a["end"]}], "summary": a["summary"],
                  "trigger": v["trigger"], "source": "K3", "verified": "second model call"}
        write_pair(cfg, iid, item, {"id": iid, "defects": [defect], "known_false": []})
        made.append((iid, "K3", v["severity"]))
    clean = clean_candidates(pool["old_now"], old, used, seen)
    for m in clean[:n_clean]:
        iid, item = item_of(m, "N1", old[m])
        write_pair(cfg, iid, item, {"id": iid, "defects": [], "known_false": []})
        made.append((iid, "N1", "-"))
    print("made", len(made), dict(collections.Counter((s, v) for _, s, v in made)), "clean available", len(clean))
    (cfg.work / f"index-{cfg.tag}.json").write_text(json.dumps(made))
    write_manifest(cfg, made)
    cfg.tmp.mkdir(parents=True, exist_ok=True)
    bad = 0
    for iid, _, _ in made:
        try:
            check_materializes(cfg, json.loads((cfg.bank / "items" / f"{iid}.json").read_text()))
        except Exception:
            bad += 1
    print("materialize failures", bad)
    return made


def write_manifest(cfg, made):
    """manifest/dev-<tag>.json: leakcheck hashes of the new items only (older manifests stay as they are)."""
    commits, texts = set(), []
    for iid, _, _ in made:
        item = json.loads((cfg.bank / "items" / f"{iid}.json").read_text())
        key = json.loads((cfg.bank / "keys" / f"{iid}.json").read_text())
        commits.update(item["commits"] + [item["base"], item["origin"]])
        for d in key["defects"]:
            texts += [d["summary"], d["trigger"]]
            if d.get("fix"):
                commits.add(d["fix"])
    (cfg.bank / "manifest" / f"dev-{cfg.tag}.json").write_text(json.dumps(leakcheck.build_manifest(commits=commits, texts=texts)))


# ---- design 9.6 signals (no model call)

def gap(op, spot):
    """Lines between an opinion and a key location (0 when they overlap); None for another file, no line, or beyond WINDOW."""
    if op["start"] is None or op["file"] != spot.get("file"):
        return None
    distance = max(spot["start"] - op["end"], op["start"] - spot["end"], 0)
    return distance if distance <= WINDOW else None


def pre_match(key, op):
    """("defect", id) for the nearest key defect within the window (ties: key order), ("false", None) for a known false positive, else None."""
    best = None
    for d in key.get("defects", ()):
        gaps = [g for g in (gap(op, spot) for spot in d.get("locations", ())) if g is not None]
        if gaps and (best is None or min(gaps) < best[0]):
            best = (min(gaps), d["id"])
    if best:
        return "defect", best[1]
    if any(gap(op, spot) is not None for f in key.get("known_false", ()) for spot in f.get("locations", ())):
        return "false", None
    return None


def classify(key, opinions, verdicts):
    """{"hit": key defect ids found, "valid_new": fingerprints of valid new defects, "false": false-positive fingerprints} of one run.

    An unmatched opinion needs a verdict ({"verdict": valid|invalid|duplicate, "of": defect id}); a missing one raises KeyError."""
    ids = {d["id"] for d in key.get("defects", ())}
    out = {"hit": set(), "valid_new": [], "false": []}
    for op in opinions:
        matched = pre_match(key, op)
        if matched and matched[0] == "defect":
            out["hit"].add(matched[1])
        elif matched:
            out["false"].append(op["fp"])
        else:
            verdict = verdicts[op["fp"]]
            kind, of = verdict["verdict"], verdict.get("of")
            if kind == "duplicate" and of in ids:
                out["hit"].add(of)
            elif kind == "valid":
                out["valid_new"].append(op["fp"])
            elif kind == "invalid":
                out["false"].append(op["fp"])
    return out


def verdict_map(rows):
    return {r["k"]: r["v"] for r in rows}


def classify_all(keys, rows, verdicts):
    """({question: {config: classification}}, unjudged run count) over the latest run of each (question, config)."""
    last = {(r["key"][0], r["key"][1]): r for r in rows}
    res, unjudged = collections.defaultdict(dict), 0
    for (qid, config), row in last.items():
        key = keys[qid]
        if "defects" not in key:
            continue
        ops = row["result"]["opinions"]
        found = {op["fp"]: verdicts[f"{qid}:{op['fp']}"] for op in ops if f"{qid}:{op['fp']}" in verdicts}
        try:
            res[qid][config] = classify(key, ops, found)
        except KeyError:
            unjudged += 1
    return res, unjudged


def find_signals(keys, res, new_verdicts, old_verdicts):
    sig = {"all_wrong": [], "all_right": [], "disputed_clean": [], "disputed_multi": [], "judge_split": []}
    for qid, configs in res.items():
        if len(configs) < SIGNAL_MIN_CONFIGS:
            continue
        ids = {d["id"] for d in keys[qid]["defects"]}
        real = {d["id"] for d in keys[qid]["defects"] if d["severity"] in ("high", "medium")}
        if not real:
            continue
        if not any(real & c["hit"] for c in configs.values()):
            sig["all_wrong"].append(qid)
        elif all(ids <= c["hit"] and not c["false"] and not c["valid_new"] for c in configs.values()):
            sig["all_right"].append(qid)
    for qid, configs in res.items():
        valid = {fp for c in configs.values() for fp in c["valid_new"]}
        if valid and not keys[qid]["defects"]:
            sig["disputed_clean"].append(qid)
        elif len(valid) >= 2:
            sig["disputed_multi"].append(qid)
    sig["judge_split"] = sorted({k.split(":")[0] for k, v in new_verdicts.items()
                                 if k in old_verdicts and v.get("verdict") != old_verdicts[k].get("verdict")})
    return sig


def pinned_questions(ledger):
    return {q for s in ledger["scenarios"].values() for ids in s["run"].get("qids", {}).values() for q in ids}


def signals(cfg, ledger_path):
    """Counts to stdout; the question lists go to notes/signals-<tag>.json (a bank file)."""
    notes = cfg.bank / "notes"
    items = {d["id"]: d for d in (json.loads(p.read_text()) for p in (cfg.bank / "items").glob("*.json"))}
    keys = {d["id"]: d for d in (json.loads(p.read_text()) for p in (cfg.bank / "keys").glob("*.json"))}
    rows = read_lines(notes / "capval" / "cache.json")
    new_v = verdict_map(read_lines(notes / "capval" / "verdicts-opus.json"))
    old_v = verdict_map(read_lines(notes / "capval" / "verdicts.json"))
    res, unjudged = classify_all(keys, rows, {**old_v, **new_v})
    sig = find_signals(keys, res, new_v, old_v)
    pinned = pinned_questions(json.loads(Path(ledger_path).read_text()))
    controls = {q for q, i in items.items() if i.get("control")}
    print("questions with >=1 judged run:", len(res), "unjudged runs skipped:", unjudged)
    print("configs per question (6 = 6+):", dict(sorted(collections.Counter(min(len(c), 6) for c in res.values()).items())))
    print("verdicts judged by both judges:", sum(1 for k in new_v if k in old_v))
    print({name: len(qids) for name, qids in sig.items()})
    print(dict(collections.Counter((name, items[q]["scenario"]) for name, qids in sig.items() for q in qids)))
    print("pinned by ledger:", len(pinned), "controls:", len(controls))
    print("signals inside pinned/control set:", {name: len(set(qids) & (pinned | controls)) for name, qids in sig.items()})
    out = {"signals": sig, "pinned": sorted(pinned), "configs_per_question": {q: sorted(c) for q, c in res.items()}}
    (notes / f"signals-{cfg.tag}.json").write_text(json.dumps(out, indent=1))
    return sig


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("step", choices=("prep", "k2", "k3", "build", "signals"))
    p.add_argument("--tag", required=True, help="suffix of this run's work files (for example the date MMDD)")
    p.add_argument("--bank", type=Path, default=bb.BANK)
    p.add_argument("--source", type=Path, default=bb.SRC, help="repository the questions are cut from")
    p.add_argument("--label", help="claude-guard label (default reviewer-bench/bankmaint-<tag>)")
    p.add_argument("--limit", type=int, help="k2: ask at most N fix commits")
    p.add_argument("--n", type=int, help="k3: branches to plant in")
    p.add_argument("--high", type=int, help="k3: how many of them aim at high severity")
    p.add_argument("--clean", type=int, default=DEFAULT_CLEAN, help="build: clean questions to add")
    p.add_argument("--k3", type=int, default=DEFAULT_K3, help="build: planted questions to add at most")
    p.add_argument("--seen", action="append", default=[], metavar="GLOB", help="build: files whose commit ids mark a branch as already reviewed")
    p.add_argument("--ledger", type=Path, help="signals: capability ledger JSON")
    a = p.parse_args(argv)
    cfg = Cfg(a.tag, ask=None, bank=a.bank, src=a.source)
    cfg.ask = make_ask(cfg, a.label)
    if a.step == "prep":
        prep(cfg)
    elif a.step == "k2":
        k2(cfg, a.limit)
    elif a.step == "k3":
        if a.n is None or a.high is None:
            p.error("k3 needs --n and --high")
        k3(cfg, a.n, a.high)
    elif a.step == "build":
        build(cfg, a.seen, a.clean, a.k3)
    else:
        if not a.ledger:
            p.error("signals needs --ledger")
        signals(cfg, a.ledger)
    n, usd = spent(cfg.work / f"spend-{a.tag}.jsonl")
    print(f"model calls so far under tag {a.tag}: {n}, {usd:.2f} USD (stop at {MAX_CALLS} calls / {MAX_USD:.0f} USD)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
