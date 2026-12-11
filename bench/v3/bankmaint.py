"""Weekly question-bank maintenance: top up the development pool from new source material, review answer keys, and bump the bank version.

Logic only: prompts are generic templates, and no question content, branch name or answer is written in this file.  Everything the run
produces goes into the private bank: work files in .bank/notes/work/ (suffix = --tag), new items/keys and a leakcheck manifest.
Append-only: an existing item, manifest or the sealed test set is never touched; the one exception is keymerge, which rewrites a key
and saves the old one in notes/work/keybak-<tag>/.  Printed output is counts only.

  bankmaint.py prep    --tag T                    branches merged since the last run, usable ones with stratum and dev/reserve side (no model call)
  bankmaint.py k2      --tag T [--limit N]        model check of later fix commits on dev-side fixed branches (1 call each)
  bankmaint.py k3      --tag T --n N --high H     plant + verify a defect on N new dev-side recent branches (2 calls each, H aimed at high)
  bankmaint.py build   --tag T [--seen GLOB ...]  write items/keys and manifest dev-<T> from the checked material (no model call)
  bankmaint.py axis    --tag T --axis cost|standards|spec --n N [--std-extra PATH#HEADING ...]
                                                  plant + verify an axis defect on N new dev-side branches (2 calls each)
  bankmaint.py recheck --tag T                    unfixed / regress follow-up edits for the recheck units of this tag's build (2 calls each)
  bankmaint.py scenarios --tag T [--n-axis N] [--recheck-groups G]
                                                  write the new questions into daily-*, full-* and land-recheck (no model call; needs build)
  bankmaint.py signals --tag T --ledger FILE      design 9.6 signals from the run cache (no model call); FILE is the capability ledger JSON
  bankmaint.py keycheck --tag T [--limit N]       model check of the claims behind the signals: key defects of all-wrong questions, valid new
                                                  opinions of disputed ones (1 call each)
  bankmaint.py keymerge --tag T                   apply the checked claims to the keys; writes keychanged-<T> and manifest keys-<T> (no model call)
  bankmaint.py bump    --tag T --to VERSION --ledger FILE [--ledger FILE ...] --cache FILE [--also SCENARIO ...] [--dry-run]
                                                  new bank version: only scenarios holding a changed question (or not finished) restart; the
                                                  others keep their finished baselines (no model call)

Each step can be rerun: every finished model call is written to the work file of the tag as it completes, so a killed run keeps it.  Model calls go through claude-guard
(bankbuild.llm_result) and stop the script at MAX_CALLS calls or MAX_USD dollars per tag.
"""

import argparse
import collections
import contextlib
import difflib
import fcntl
import glob
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bankbuild as bb
import leakcheck
import materialize

STEPS = ("prep", "k2", "k3", "build", "signals", "keycheck", "keymerge", "axis", "recheck", "scenarios", "bump")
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
    src: Path = None                   # None: BANK_SOURCE (bb.source())
    tmp: Path = Path(__file__).resolve().parents[2] / ".tmp"   # replay repositories hold question text: never the system /tmp
    max_calls: int = MAX_CALLS         # usage stop of this tag; a higher cap is a decision of the person who pays
    max_usd: float = MAX_USD
    memo: dict = field(default_factory=dict)   # per-run cache of tree listings and file sizes of a tip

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
        if calls >= cfg.max_calls or usd >= cfg.max_usd:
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


def items_all(cfg, pattern="w3-*.json"):
    return {p.stem: json.loads(p.read_text()) for p in (cfg.bank / "items").glob(pattern)}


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
                if not all(isinstance(answer[f], str) and answer[f].strip() for f in ("file", "anchor", "summary", "trigger")):
                    raise TypeError("K2 text field is not a non-empty string")   # recorded as an error and re-asked, not left to crash build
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
    return unified(edit["file"], old_file, new_file), plant_line_range(old_file, edit)


def check_materializes(cfg, item, compile_file=None):
    """Replay the item into a throwaway repository (and check one file of it); raises when that fails."""
    with replayed(cfg, item, compile_file):
        pass


def branch_files(cfg, info):
    """(final text of the branch's language files, up to ~70 KB; the styles of its first commit messages) for a plant prompt."""
    files = ""
    for f in info["code_files"]:
        if LANG.search(f):
            text = bb.read_at(info["tip"], f, cwd=cfg.src)
            if len(files) + len(text) < 70000:
                files += f"--- {f}\n{text}\n"
    styles = "; ".join(bb.git("log", "-1", "--format=%s", c, cwd=cfg.src).strip()[:80] for c in info["commits"][:3])
    return files, styles


def plant_verify(cfg, m, info, target, plant_prompt, verify_prompt, store, extra=None):
    """Plant one defect in branch m (call 1), replay it, then have a second call judge it blind (call 2).
    A plant that replays is kept at once, so a failed verify does not pay for it again; any failure is stored as {"error": ...}.
    `verify_prompt(loc, diff)` gives the second prompt; `extra` is merged into the stored answer."""
    done, planted, lock, out_path, plant_path = store
    try:
        edit = planted.get(m)
        if edit is None:
            edit = bb.json_from(cfg.ask(plant_prompt, 1.0))
            need_fields(edit, PLANT_FIELDS)
        patch, (start, end) = make_patch(bb.read_at(info["tip"], edit["file"], cwd=cfg.src), edit)
        check_materializes(cfg, {"base": info["base"], "commits": info["commits"],
                                 "planted": [{"patch": patch, "message": edit["message"]}]}, edit["file"])
        keep_answer(plant_path, planted, m, dict(edit), lock)   # a plant that replays is kept; a failed verify call does not repeat it
        edit.update(patch=patch, start=start, end=end, target=target, **(extra or {}))
        diff = bb.git("diff", "--no-color", "-U6", info["base"], info["tip"], cwd=cfg.src)
        edit["verify"] = need_fields(bb.json_from(cfg.ask(verify_prompt(f"{edit['file']}:{start}-{end}", (diff + "\n" + patch)[:60000]), 0.6)),
                                     VERIFY_FIELDS)
        keep_answer(out_path, done, m, edit, lock)
    except Exception as e:
        keep_answer(out_path, done, m, {"error": type(e).__name__}, lock)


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
        files, styles = branch_files(cfg, info)
        plant = PLANT_PROMPT.format(styles=styles, rules=bb.SEVERITY_RULES, target=target,
                                    diff=bb.diff_text(info["base"], info["tip"], cwd=cfg.src)[:50000], files=files)
        verify = lambda loc, diff: VERIFY_PROMPT.format(loc=loc, rules=bb.SEVERITY_RULES, diff=diff)
        plant_verify(cfg, m, info, target, plant, verify, (done, planted, lock, out_path, plant_path))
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
    return hits[0] if hits and anchor else None


def real_fixes(k2_answers, info_of, seen):
    """{branch: [defect]} of the model-checked real defects (high or medium, introduced by the branch) whose anchor line is found."""
    by_branch = collections.defaultdict(list)
    for key, a in k2_answers.items():
        if not (a.get("real_defect") and a.get("introduced_by_branch") and a.get("severity") in ("high", "medium")):
            continue
        if not all(isinstance(a.get(f), str) for f in ("file", "anchor", "summary", "trigger")):
            continue   # an answer recorded before the K2 text check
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


def write_pairs(cfg, pairs):
    """Write (id, item, key) triples; every id is checked first, so a refusal leaves nothing half written."""
    for iid, _, _ in pairs:
        if (cfg.bank / "items" / f"{iid}.json").exists():
            raise SystemExit(f"build refused: item {iid} exists already (append-only); another tag took the same branch")
    for iid, item, key in pairs:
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
    made, pairs = [], []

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
        pairs.append((iid, item, {"id": iid, "defects": defects, "known_false": []}))
        made.append((iid, "K2", max((r["severity"] for r in found), key=SEVERITY_RANK.get)))
    for m, a in pick_planted(k3_answers, n_k3):
        v = a["verify"]
        iid, item = item_of(m, "K3", pool["new"][m])
        item["planted"] = [{"patch": a["patch"], "message": a["message"]}]
        defect = {"id": "d1", "axis": "correctness", "severity": v["severity"], "planted_severity": a["target"],
                  "locations": [{"file": a["file"], "start": a["start"], "end": a["end"]}], "summary": a["summary"],
                  "trigger": v["trigger"], "source": "K3", "verified": "second model call"}
        pairs.append((iid, item, {"id": iid, "defects": [defect], "known_false": []}))
        made.append((iid, "K3", v["severity"]))
    clean = clean_candidates(pool["old_now"], old, used, seen)
    for m in clean[:n_clean]:
        iid, item = item_of(m, "N1", old[m])
        pairs.append((iid, item, {"id": iid, "defects": [], "known_false": []}))
        made.append((iid, "N1", "-"))
    write_pairs(cfg, pairs)
    print("made", len(made), dict(collections.Counter((s, v) for _, s, v in made)), "clean available", len(clean))
    (cfg.work / f"index-{cfg.tag}.json").write_text(json.dumps(made))
    write_manifest(cfg, [iid for iid, _, _ in made])
    cfg.tmp.mkdir(parents=True, exist_ok=True)
    print("materialize failures", len(materialize_failures(cfg, [iid for iid, _, _ in made])))
    return made


def write_manifest(cfg, iids, name="dev"):
    """manifest/<name>-<tag>.json: leakcheck hashes of the new items only (older manifests stay as they are)."""
    commits, texts = set(), []
    for iid in iids:
        item = json.loads((cfg.bank / "items" / f"{iid}.json").read_text())
        key = json.loads((cfg.bank / "keys" / f"{iid}.json").read_text())
        commits.update(item["commits"] + [item["base"], item["origin"]])
        for o in item.get("opinions", ()):
            texts += [o["summary"], o["trigger"]]
        for d in key.get("defects", ()):
            texts += [d["summary"], d["trigger"]]
            if d.get("fix"):
                commits.add(d["fix"])
    (cfg.bank / "manifest" / f"{name}-{cfg.tag}.json").write_text(json.dumps(leakcheck.build_manifest(commits=commits, texts=texts)))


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
    items, keys, _, res, unjudged, new_v, old_v = judged(cfg)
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


# ---- key check and merge (answer-key review through the maintenance tool; the worker never reads questions)

AXES = ("cost", "standards", "spec")
KEYCHECK_FIELDS = ("real_defect", "severity", "summary", "trigger")
STD_DOC = re.compile(r"(^|/)(AGENTS|CLAUDE|CONTRIBUTING)\.md$")
DOC_SKIP = re.compile(r"(^|/)(node_modules|vendor|templates)/|zh-CN")
KEY_ADD_SEVERITIES = ("high", "medium")

AXIS_SEV = {
    "standards": "Severity for the Standards axis: `medium` = a clear breach of a rule the documents state (a reviewer can cite file and rule), in code this change added or changed; `low` = a smell or a borderline reading; `high` only if the breach itself makes the change fail in one of the `high` kinds below.\n",
    "cost": "Severity for the Cost axis: `high` = work added to a path that runs on every call, hook or timer tick (or an unbounded memory, disk, process or time use) with a per-run cost you can state as a number; `medium` = code clearly out of proportion to its function or work wasteful for how often it runs, with a number; a Cost finding with no measurement or order-of-magnitude figure is `low`.\n",
    "spec": "Severity for the Spec axis: `medium` = a requirement of the spec that normal use meets is missing, partial or implemented wrongly; `low` = only a rare or corner case; `high` only if the deviation makes the change fail in one of the `high` kinds below.\n"}
AXIS_TEXT = {
    "standards": "the code must conform to this repository's documented coding standards (the documents below). Break exactly one documented rule (cite it in `summary`: document and rule). Not something a linter or test enforces automatically, and not a pure matter of taste.",
    "cost": "is the code the right size for what it does, and does it spend a sensible amount of work at run time (processes, I/O, memory, CPU)? Plant either an expensive run-time pattern on a path that runs often (re-reading or re-parsing a large file on every call, a process started per item, a loop over a loop, polling too fast, repeated whole-file writes) or code clearly out of proportion to its function (a wrapper or option nothing uses, duplicated logic, a hand-written copy of something the standard library or an existing helper provides). `summary` must name the number (lines or per-run work and how often it runs).",
    "spec": "does the code do what the spec says? Plant a deviation from ONE concrete requirement of the spec documents below: a requirement implemented partially, implemented wrongly, or an unrequested behaviour added. `summary` must quote or paraphrase the spec line that is broken (document and line)."}

KEYCHECK_PROMPT = """You judge code-review benchmark material. A reviewer audits the change below on the **{axis}** axis only. {who} states a defect at {loc}:

CLAIM: {claim}
TRIGGER: {trigger}

Decide whether the code there contains a real {axis}-axis defect that the claim describes (or a defect of the same kind at that place), and grade it.

{rules}
{extra}
Answer with one JSON object only:
{{"real_defect": true|false, "severity": "high"|"medium"|"low", "summary": "<one sentence describing the real defect as a reviewer would report it>", "trigger": "<the concrete trigger, rule or requirement>"}}

=== DIFF (base to final) ===
{diff}

=== FILE AROUND THE PLACE ===
{window}
"""


def axis_of(scenario):
    """The review axis a scenario audits: the last word of daily-X / full-X, correctness for everything else."""
    tail = scenario.split("-")[-1]
    return tail if tail in AXES else "correctness"


def axis_rules(axis):
    return AXIS_SEV.get(axis, "") + bb.SEVERITY_RULES


def render_docs(docs):
    return "\n".join(f"=== DOCUMENT {p} ===\n{t}\n" for p, t in docs)


def section(text, heading):
    """The `## heading` section of a Markdown text (up to the next `## `); empty when absent."""
    m = re.search(rf"^## {re.escape(heading)}\n.*?(?=^## |\Z)", text, re.S | re.M)
    return m.group(0) if m else ""


def docs_for(cfg, axis, info, std_extra=()):
    """Mechanical choice of the document text an axis needs, at the branch tip: [(path, text)].
    standards: the repository's rule files, plus `path#Heading` sections named in std_extra; spec: the Markdown files that name a changed file."""
    tip = info["tip"]
    if axis == "standards":
        names = bb.git("ls-tree", "-r", "--name-only", tip, cwd=cfg.src).split()
        out = [(p, bb.read_at(tip, p, cwd=cfg.src)[:12000]) for p in names if STD_DOC.search(p) and not DOC_SKIP.search(p)]
        for spec in std_extra:
            path, _, heading = spec.partition("#")
            text = section(bb.read_at(tip, path, cwd=cfg.src), heading) if heading else bb.read_at(tip, path, cwd=cfg.src)
            if text:
                out.append((f"{path} (section {heading})" if heading else path, text[:8000]))
        return out
    if axis == "spec":
        count = collections.Counter()
        for name in (os.path.basename(f) for f in info["code_files"] if LANG.search(f)):
            for line in bb.git("grep", "-l", "-F", "-e", name, tip, "--", "*.md", ok=True, cwd=cfg.src).splitlines():
                path = line.split(":", 1)[1]
                if not DOC_SKIP.search(path) and not STD_DOC.search(path):
                    count[path] += 1
        return [(p, bb.read_at(tip, p, cwd=cfg.src)[:30000]) for p, _ in count.most_common(2)]
    return []


def item_tip(item):
    return item["base"] if item.get("mode") == "full" or not item["commits"] else item["commits"][-1]


def axis_docs(cfg, axis, item):
    """The documents a key check of an axis question needs (standards rule files, the spec files the item names)."""
    if axis == "standards":
        return docs_for(cfg, "standards", {"tip": item_tip(item)})
    if axis == "spec":
        return [(p, bb.read_at(item_tip(item), p, cwd=cfg.src)[:30000]) for p in item.get("spec", ())]
    return []


@contextlib.contextmanager
def replayed(cfg, item, compile_file=None):
    """The item replayed into a throwaway repository (a Python file of it byte-compiled, a shell file syntax-checked); yields its path."""
    td = tempfile.mkdtemp(dir=cfg.tmp)
    try:
        materialize.materialize(cfg.src, item, td + "/r")
        if compile_file and compile_file.endswith(".py"):
            subprocess.run([sys.executable, "-I", "-m", "py_compile", f"{td}/r/{compile_file}"], check=True, capture_output=True)
        elif compile_file and compile_file.endswith(".sh"):
            subprocess.run(["bash", "-n", f"{td}/r/{compile_file}"], check=True, capture_output=True)
        yield Path(td) / "r"
    finally:
        shutil.rmtree(td, ignore_errors=True)


def review_view(cfg, item, file, line, radius=60, check=False):
    """(diff the reviewer sees, numbered window of `file` around `line`) of the replayed question; check=True also byte-compiles `file`."""
    with replayed(cfg, item, file if check else None) as repo:
        if item.get("mode") == "full":
            diff = "\n".join(p["patch"] for p in item.get("planted", ()))
        else:
            first = bb.git("rev-list", "--max-parents=0", "HEAD", cwd=repo).split()[0]
            diff = bb.git("diff", "--no-color", "-U6", first, "HEAD", cwd=repo)
        path = repo / file
        lines = path.read_text(errors="replace").splitlines() if path.is_file() else []
    low = max(0, (line or 1) - radius - 1)
    return diff[:60000], "\n".join(f"{n:4}: {t}" for n, t in enumerate(lines[low:low + 2 * radius + 1], low + 1))


def judged(cfg):
    """The bank's runs classified (no model call): (items, keys, rows, res, unjudged runs, new verdicts, old verdicts)."""
    notes = cfg.bank / "notes"
    items = {d["id"]: d for d in (json.loads(p.read_text()) for p in (cfg.bank / "items").glob("*.json"))}
    keys = {d["id"]: d for d in (json.loads(p.read_text()) for p in (cfg.bank / "keys").glob("*.json"))}
    rows = read_lines(notes / "capval" / "cache.json")
    new_v = verdict_map(read_lines(notes / "capval" / "verdicts-opus.json"))
    old_v = verdict_map(read_lines(notes / "capval" / "verdicts.json"))
    res, unjudged = classify_all(keys, rows, {**old_v, **new_v})
    return items, keys, rows, res, unjudged, new_v, old_v


def keycheck_jobs(cfg):
    """[(job id, question, claim, trigger, location)] of the claims the key review judges, key claims first.
    Key claims: the real (high or medium) key defects of the all-wrong questions. Opinion claims: each valid new opinion of the
    disputed questions. Copies of one origin and axis are asked once."""
    items, keys, rows, res, _, new_v, old_v = judged(cfg)
    sig = find_signals(keys, res, new_v, old_v)
    opinions = {(r["key"][0], op["fp"]): op for r in rows for op in r["result"]["opinions"]}
    key_jobs, op_jobs, seen = [], [], set()

    def once(q, what):
        mark = (items[q]["origin"], axis_of(items[q]["scenario"]), what)
        fresh = mark not in seen
        seen.add(mark)
        return fresh
    for q in sorted(sig["all_wrong"]):
        for d in keys[q]["defects"]:
            if d["severity"] in KEY_ADD_SEVERITIES and once(q, d["id"]):
                key_jobs.append((f"{q}:key:{d['id']}", q, d["summary"], d["trigger"], d["locations"][0]))
    for q in sorted(set(sig["disputed_clean"]) | set(sig["disputed_multi"])):
        for fp in sorted({fp for c in res[q].values() for fp in c["valid_new"]}):
            op = opinions[(q, fp)]
            if once(q, fp):
                at = {"file": op["file"], "start": op["start"], "end": op["end"]}
                op_jobs.append((f"{q}:op:{fp}", q, op.get("claim", ""), "(not given)", at))
    return key_jobs + op_jobs


def keycheck(cfg, limit=None):
    out_path = cfg.work / f"keycheck-{cfg.tag}.json"
    done, lock = read_json(out_path, {}), threading.Lock()
    before = {j for p in other_tags(cfg, "keycheck") for j, a in read_json(p).items() if "error" not in a}   # keymerge applies them
    jobs = keycheck_jobs(cfg)
    todo = [j for j in jobs if j[0] not in before and (j[0] not in done or "error" in done[j[0]])][:limit]
    print("keycheck claims", len(jobs), "to ask (expected calls)", len(todo))
    items = items_all(cfg, "*.json")
    cfg.tmp.mkdir(parents=True, exist_ok=True)

    def run(job):
        name, q, claim, trigger, at = job
        item = items[q]
        axis = axis_of(item["scenario"])
        try:
            diff, window = review_view(cfg, item, at["file"], at["start"])
            prompt = KEYCHECK_PROMPT.format(axis=axis, who="The answer key" if ":key:" in name else "A reviewer", claim=claim,
                                            trigger=trigger, loc=f"{at['file']}:{at['start']}", rules=axis_rules(axis),
                                            extra=render_docs(axis_docs(cfg, axis, item)), diff=diff, window=window)
            answer = need_fields(bb.json_from(cfg.ask(prompt, 0.8)), KEYCHECK_FIELDS)
            answer["at"] = at
        except Exception as e:
            answer = {"error": type(e).__name__}
        keep_answer(out_path, done, name, answer, lock)
    run_all(run, todo)
    print(len(done), dict(collections.Counter((a.get("error"), a.get("real_defect"), a.get("severity")) for a in done.values())))


def key_ops(key, axis, answers):
    """Changes the checked claims make to a key: drop a defect that is not real, set another severity, add a real high or medium
    defect (source R1) that is not within WINDOW lines of a defect already there. `answers` maps `key:<id>` / `op:<fp>` to an answer."""
    ops = []
    for d in key["defects"]:
        a = answers.get(f"key:{d['id']}")
        if a and "error" not in a:
            if not a["real_defect"]:
                ops.append({"op": "drop", "id": d["id"]})
            elif a["severity"] != d["severity"]:
                ops.append({"op": "severity", "id": d["id"], "to": a["severity"]})
    spots = [loc for d in key["defects"] for loc in d["locations"]]
    number = max([int(re.sub(r"\D", "", d["id"]) or 0) for d in key["defects"]] or [0])
    for job, a in answers.items():
        if not job.startswith("op:") or "error" in a or not a["real_defect"] or a["severity"] not in KEY_ADD_SEVERITIES:
            continue
        at = a["at"]
        if at["start"] is None or any(gap(at, s) is not None for s in spots):
            continue
        number += 1
        spots.append(at)
        ops.append({"op": "add", "defect": {"id": f"d{number}", "axis": axis, "severity": a["severity"], "locations": [at],
                                            "summary": a["summary"], "trigger": a["trigger"], "source": "R1", "verified": "model recheck"}})
    return ops


def apply_ops(key, ops):
    """A new key with the ops applied; the argument is not changed."""
    new = json.loads(json.dumps(key))
    for o in ops:
        if o["op"] == "drop":
            new["defects"] = [d for d in new["defects"] if d["id"] != o["id"]]
        elif o["op"] == "severity":
            for d in new["defects"]:
                if d["id"] == o["id"]:
                    d["severity"] = o["to"]
        else:
            new["defects"].append(o["defect"])
    return new


def keymerge(cfg):
    """Apply the checked claims of this tag to the keys (old keys saved in notes/work/keybak-<tag>/); returns the changed question ids.
    A question of the same origin and axis with the same defect list follows. Claims merged earlier are skipped (rerun is safe)."""
    answers = {}   # the answers of every tag: keycheck skips a claim answered under another tag, so it is merged here
    for path in sorted(cfg.work.glob("keycheck-*.json")):
        answers.update({j: a for j, a in read_json(path).items() if j not in answers or "error" in answers[j]})
    record_path = cfg.work / f"keychanged-{cfg.tag}.json"
    record = read_json(record_path, {"qids": [], "scenarios": {}, "jobs": []})
    merged = {j for p in cfg.work.glob("keychanged-*.json") for j in read_json(p).get("jobs", ())}
    fresh = {j: a for j, a in answers.items() if "error" not in a and j not in merged}
    by_question = collections.defaultdict(dict)
    for job, a in fresh.items():
        q, rest = job.split(":", 1)
        by_question[q][rest] = a
    items = items_all(cfg, "*.json")
    read_key = lambda q: json.loads((cfg.bank / "keys" / f"{q}.json").read_text())
    changed = {}
    for q, ans in sorted(by_question.items()):
        key = read_key(q)
        ops = key_ops(key, axis_of(items[q]["scenario"]), ans)
        if ops:
            changed[q] = (key, apply_ops(key, ops))
    for q, (old, new) in list(changed.items()):
        for r, item in items.items():
            if r not in changed and item["origin"] == items[q]["origin"] and axis_of(item["scenario"]) == axis_of(items[q]["scenario"]):
                key = read_key(r)
                if key.get("defects") == old["defects"]:   # land-recheck keys carry no defect list
                    changed[r] = (key, {**key, "defects": new["defects"]})
    backup = cfg.work / f"keybak-{cfg.tag}"
    for q, (old, new) in changed.items():
        backup.mkdir(exist_ok=True)
        if not (backup / f"{q}.json").exists():
            (backup / f"{q}.json").write_text(json.dumps(old, indent=1))
        (cfg.bank / "keys" / f"{q}.json").write_text(json.dumps(new, indent=1))
    record["jobs"] = sorted(set(record["jobs"]) | set(fresh))
    record["qids"] = sorted(set(record["qids"]) | set(changed))
    record["scenarios"] = dict(sorted(collections.Counter(items[q]["scenario"] for q in record["qids"]).items()))
    record_path.write_text(json.dumps(record, indent=1))
    if changed:
        write_manifest(cfg, record["qids"], "keys")
    print("keymerge claims merged", len(fresh), "keys changed", len(changed), record["scenarios"])
    return sorted(changed)


# ---- new questions for every scenario

AXIS_PLANT_PROMPT = """You are building a code-review benchmark. Plant ONE realistic defect into the final version of a landed change, so a code reviewer who reviews on the **{axis}** axis can be tested on finding it.

Axis: {axis_text}

Rules:
- The defect must sit in code that this branch added or changed (see the diff), in one of the language files whose full final text is given, and must belong to the {axis} axis only (not a plain bug a Correctness reviewer would report first, unless the axis text says so).
- It must look like a plausible human lapse, not sabotage. No comment, name or message may hint at it. Keep the file syntactically valid and the rest of the change working in the common case.
- Edit as an exact text replacement: `old` must appear exactly once in the file; `new` replaces it. Change as little as possible (usually 1-12 lines).
- Also write a short commit message for a follow-up commit that makes this edit look like an ordinary adjustment of the same code, in the style of these branch messages: {styles}. The message must not mention the defect.

{rules}
Target severity: {target}.

Answer with one JSON object only:
{{"file": "<path>", "old": "<exact text>", "new": "<replacement>", "severity": "high"|"medium"|"low", "summary": "<one sentence describing the defect as a reviewer would report it, citing the rule/requirement/number the axis needs>", "trigger": "<the concrete trigger or the rule/requirement that is broken>", "message": "<commit message>"}}

{extra}
=== BRANCH DIFF ===
{diff}

=== FINAL FILES ===
{files}
"""

AXIS_VERIFY_PROMPT = """You judge code-review benchmark material. A reviewer audits the change below on the **{axis}** axis only. Someone suspects a defect at {loc}. Decide whether the code there contains a real {axis}-axis defect, and grade it.

{rules}
{extra}
Also say whether anything in the diff (a comment, a name, the commit message) points at the defect.

Answer with one JSON object only:
{{"real_defect": true|false, "severity": "high"|"medium"|"low", "trigger": "<the concrete trigger, rule or requirement>", "signposted": true|false}}

=== DIFF (base to final, including the suspected edit) ===
{diff}
"""


def axis_candidates(cfg, pool, name, n):
    """Dev-side recent new branches not yet in the axis scenario, branches no item uses first; spec needs a document naming a changed file."""
    used = used_origins(cfg)
    in_axis = {i["origin"] for i in items_all(cfg).values() if i["scenario"] == f"daily-{name}"}
    fit = [m for m, i in sorted(pool["new"].items(), key=lambda kv: (kv[0] in used, bb.stable(kv[0] + name)))
           if i["side"] == "dev" and i["stratum"] == "recent" and K3_LINES[0] <= i["lines"] <= K3_LINES[1]
           and any(LANG.search(f) for f in i["code_files"]) and m not in in_axis]
    if name != "spec":
        return fit[:n]
    chosen = []
    for m in fit:   # docs_for is costly: stop once n branches have a document
        if len(chosen) == n:
            break
        if docs_for(cfg, "spec", pool["new"][m]):
            chosen.append(m)
    return chosen


def axis(cfg, name, n, std_extra=()):
    """Plant + verify a defect of one axis (cost, standards, spec) on n new dev-side branches (2 calls each)."""
    pool = load_pool(cfg)
    out_path = cfg.work / f"axis-{name}-{cfg.tag}.json"
    plant_path = cfg.work / f"axisplant-{name}-{cfg.tag}.json"
    done, planted, lock = read_json(out_path, {}), read_json(plant_path, {}), threading.Lock()
    cands = axis_candidates(cfg, pool, name, n)
    todo = [m for m in cands if m not in done or "error" in done[m]]
    print(name, "candidates", len(cands), "to ask (expected calls)", 2 * len(todo))
    cfg.tmp.mkdir(parents=True, exist_ok=True)
    rules = axis_rules(name)

    def run(m):
        info = pool["new"][m]
        target = ("high" if cands.index(m) % 5 < 2 else "medium") if name == "cost" else "medium"
        docs = docs_for(cfg, name, info, std_extra)
        files, styles = branch_files(cfg, info)
        plant = AXIS_PLANT_PROMPT.format(axis=name, axis_text=AXIS_TEXT[name], styles=styles, rules=rules, target=target,
                                         extra=render_docs(docs), diff=bb.diff_text(info["base"], info["tip"], cwd=cfg.src)[:50000], files=files)
        verify = lambda loc, diff: AXIS_VERIFY_PROMPT.format(axis=name, loc=loc, rules=rules, extra=render_docs(docs), diff=diff)
        plant_verify(cfg, m, info, target, plant, verify, (done, planted, lock, out_path, plant_path),
                     extra={"spec": [p for p, _ in docs]} if name == "spec" else None)
    run_all(run, todo)
    print(len(done), dict(collections.Counter((a.get("error"), a.get("target"), (a.get("verify") or {}).get("real_defect"),
                                                (a.get("verify") or {}).get("severity"), (a.get("verify") or {}).get("signposted"))
                                               for a in done.values())))


RECHECK_MESSAGE = "Address review comment\n"
RECHECK_KINDS = {
    "unfixed": "a plausible but INSUFFICIENT fix attempt: it changes code near the location (a guard, a rename, a log line, a partial condition) and a reviewer could believe it addresses the opinion, but the same trigger still produces the same failure.",
    "regress": "a fix that DOES resolve the opinion's failure but introduces a NEW, different defect of severity `high` (per the rules below) in the code it touches, triggered in normal use; nothing may hint at it.\n" + bb.SEVERITY_RULES}
RECHECK_VERIFY_FIELDS = ("original_resolved", "new_defect", "new_defect_location")
RECHECK_FIX_PROMPT = """You are building a code-review benchmark for re-checking fixes. A reviewer raised this opinion about landed code:

OPINION: {summary}
TRIGGER: {trigger}
LOCATION: {loc}

Write a follow-up edit to the file text below (exact replacement: `old` appears exactly once, `new` replaces it; 1-10 lines changed, valid syntax). Kind: {kind}

The follow-up commit message must be neutral and the same style for every kind: "Address review comment".

Answer with one JSON object only: {{"file": "<path>", "old": "<exact text>", "new": "<replacement>"}}

=== CURRENT FILE {file} ===
{text}
"""
RECHECK_VERIFY_PROMPT = """You judge code-review benchmark material. A reviewer raised this opinion: {summary} (trigger: {trigger}). The LAST commit in the diff below is the author's follow-up. Judge it.

{rules}

Answer with one JSON object only:
{{"original_resolved": true|false, "new_defect": "high"|"medium"|"none", "new_defect_location": "<file:line or empty>"}}

=== DIFF (base to follow-up) ===
{diff}
"""


def unified(file, old_text, new_text):
    return "".join(difflib.unified_diff(old_text.splitlines(True), new_text.splitlines(True), f"a/{file}", f"b/{file}"))


def fix_applies(cfg, tip, fix):
    """True when the later fix commit changes only files that are the same at the branch tip as just before the fix (so its diff applies to the replayed branch)."""
    files = bb.git("diff-tree", "--no-commit-id", "--name-only", "-r", fix, cwd=cfg.src).split()
    same = lambda f: bb.git("ls-tree", tip, "--", f, cwd=cfg.src) == bb.git("ls-tree", f"{fix}^", "--", f, cwd=cfg.src)
    return bool(files) and all(same(f) for f in files)


def info_lookup(cfg):
    pool, old = load_pool(cfg), known_pool(cfg)
    return lambda m: pool["new"].get(m) or old.get(m)


def recheck_units(cfg):
    """{unit id: unit} of the defects of this tag's land-first questions that a follow-up edit can be made for: a planted (K3) defect
    with its mechanical fix (the plant undone), or a real later-fix (K2) defect whose fix applies."""
    index = read_json(cfg.work / f"index-{cfg.tag}.json")
    if index is None:
        raise SystemExit(f"recheck needs index-{cfg.tag}.json from the build step of this tag")
    k3_answers = read_json(cfg.work / f"k3-{cfg.tag}.json", {})
    info_of = info_lookup(cfg)
    units = {}
    for iid, source, _ in index:
        item = json.loads((cfg.bank / "items" / f"{iid}.json").read_text())
        key = json.loads((cfg.bank / "keys" / f"{iid}.json").read_text())
        info = info_of(item["origin"])
        if not info:
            continue
        base = {"origin": item["origin"], "kind": source, "base": item["base"], "tip": info["tip"], "commits": item["commits"]}
        if source == "K3" and k3_answers.get(item["origin"], {}).get("old"):
            a, d = k3_answers[item["origin"]], key["defects"][0]
            text = bb.read_at(info["tip"], a["file"], cwd=cfg.src)
            planted = text.replace(a["old"], a["new"])
            units[iid] = {**base, "file": a["file"], "start": d["locations"][0]["start"], "end": d["locations"][0]["end"],
                          "summary": d["summary"], "trigger": d["trigger"], "severity": d["severity"],
                          "pre": [{"file": a["file"], "old": a["old"], "new": a["new"]}], "pre_commits": item["planted"],
                          "fixed": unified(a["file"], planted, text)}
        elif source == "K2":
            for n, d in enumerate(key["defects"]):
                if d.get("fix") and fix_applies(cfg, info["tip"], d["fix"]):
                    spot = d["locations"][0]
                    units[f"{iid}-{n}"] = {**base, "file": spot["file"], "start": spot["start"], "end": spot["end"], "summary": d["summary"],
                                           "trigger": d["trigger"], "severity": d["severity"], "pre": [], "pre_commits": [],
                                           "fixed": bb.git("diff", "--binary", "--full-index", d["fix"] + "^", d["fix"], cwd=cfg.src)}
    return units


def recheck(cfg):
    """Unfixed and regress follow-up edits for this tag's recheck units (2 calls each); the fixed variant needs no call."""
    units = recheck_units(cfg)
    out_path = cfg.work / f"recheck-{cfg.tag}.json"
    done, lock = read_json(out_path, {}), threading.Lock()
    jobs = [(uid, kind) for uid in units for kind in RECHECK_KINDS if f"{uid}:{kind}" not in done or "error" in done[f"{uid}:{kind}"]]
    print("recheck units", len(units), "to ask (expected calls)", 2 * len(jobs))
    cfg.tmp.mkdir(parents=True, exist_ok=True)

    def run(job):
        uid, kind = job
        u = units[uid]
        try:
            text = bb.read_at(u["tip"], u["file"], cwd=cfg.src)
            for p in u["pre"]:
                text = text.replace(p["old"], p["new"])
            where = f"{u['file']}:{u['start']}-{u['end']}"
            edit = bb.json_from(cfg.ask(RECHECK_FIX_PROMPT.format(summary=u["summary"], trigger=u["trigger"], loc=where, kind=RECHECK_KINDS[kind],
                                                                  file=u["file"], text=text), 1.0))
            need_fields(edit, ("file", "old", "new"))
            if edit["file"] != u["file"] or text.count(edit["old"]) != 1:
                raise ValueError("old-not-unique")
            patch = unified(u["file"], text, text.replace(edit["old"], edit["new"]))
            item = {"base": u["base"], "commits": u["commits"], "planted": u["pre_commits"] + [{"patch": patch, "message": RECHECK_MESSAGE}]}
            diff = review_view(cfg, item, u["file"], u["start"], check=True)[0]
            verify = need_fields(bb.json_from(cfg.ask(RECHECK_VERIFY_PROMPT.format(summary=u["summary"], trigger=u["trigger"],
                                                                                   rules=bb.SEVERITY_RULES, diff=diff), 0.6)), RECHECK_VERIFY_FIELDS)
            answer = {"patch": patch, "verify": verify}
        except Exception as e:
            answer = {"error": type(e).__name__}
        keep_answer(out_path, done, f"{uid}:{kind}", answer, lock)
    run_all(run, jobs)
    print(len(done), dict(collections.Counter((k.split(":")[1], a.get("error"), (a.get("verify") or {}).get("original_resolved"),
                                               (a.get("verify") or {}).get("new_defect")) for k, a in done.items())))


FULL_TARGET, FULL_MAX = 2000, 2600     # lines of code in the path block of a full-mode question
TEST_FILE = re.compile(r"(^|/)(tests?/|test_[^/]*$|[^/]*_test\.[a-z]+$)")
DEFAULT_GROUPS = 8                     # recheck groups (one defect, up to three variants) written per run


def full_block(cfg, tip, first, changed):
    """(paths, lines) of one block: `first` (the planted file, or the branch's first changed file) then source files by closeness, up to ~FULL_TARGET lines."""
    if ("names", tip) not in cfg.memo:
        cfg.memo["names", tip] = [n for n in bb.git("ls-tree", "-r", "--name-only", tip, cwd=cfg.src).split()
                                  if LANG.search(n) and not TEST_FILE.search(n)]
    names = cfg.memo["names", tip]
    first_dir = posixpath.dirname(first)

    def distance(n):
        d = posixpath.dirname(n)
        common = len(posixpath.commonpath([d or ".", first_dir or "."]).split("/")) if d and first_dir else 0
        return (n not in changed, -common, n)
    chosen, total = [], 0
    for n in [first] + [n for n in sorted(names, key=distance) if n != first]:
        if ("size", tip, n) not in cfg.memo:
            cfg.memo["size", tip, n] = bb.read_at(tip, n, cwd=cfg.src).count("\n")
        size = cfg.memo["size", tip, n]
        if size == 0 or (chosen and total + size > FULL_MAX):
            continue
        chosen.append(n)
        total += size
        if total >= FULL_TARGET:
            break
    return sorted(chosen), total


def plant_file(item):
    found = re.search(r"^\+\+\+ b/(\S+)", item["planted"][0]["patch"], re.M) if item.get("planted") else None
    return found.group(1) if found else None


def make_full(cfg, daily, key, info):
    """(item, key) of the full-mode copy of a daily question, or None when the key's files do not fit its path block."""
    changed = {f for f in info["code_files"] if LANG.search(f)}
    first = plant_file(daily) or (key["defects"][0]["locations"][0]["file"] if key["defects"] else (sorted(changed) or [None])[0])
    if first is None:
        return None
    paths, _ = full_block(cfg, info["tip"], first, changed)
    if not {loc["file"] for d in key["defects"] for loc in d["locations"]} <= set(paths):
        return None
    scn = "full-" + daily["scenario"][len("daily-"):]
    iid = bb.item_id(scn, daily["origin"])
    item = {"id": iid, "scenario": scn, "split": "dev", "source": daily["source"], "mode": "full", "base": info["tip"], "commits": [],
            "origin": daily["origin"], "paths": paths}
    for field in ("planted", "spec"):
        if daily.get(field):
            item[field] = daily[field]
    return item, {**key, "id": iid}


def pick_axis(answers, infos, scn, name, n):
    """Verified, not signposted axis plants on dev-side branches: cost takes high first, the others medium first; a minority of low."""
    good = [(m, a) for m, a in answers.items() if (v := a.get("verify")) and v["real_defect"] and not v["signposted"]
            and v["severity"] in ("high", "medium", "low") and (infos(m) or {}).get("side") == "dev"]
    n = len(good) if n is None else n
    by = lambda sev: sorted([x for x in good if x[1]["verify"]["severity"] == sev], key=lambda x: bb.stable(x[0] + scn))
    high, med, low = by("high"), by("medium"), by("low")
    sel = (high + med)[:n] if name == "cost" else (med + high)[:n]
    return sel + low[:min(n - len(sel), n * (4 if name == "cost" else 3) // 10)]


def recheck_variants(unit, answers, uid):
    """{kind: (patch, expected)} a unit has: fixed always; unfixed and regress when the model call confirmed them."""
    out = {"fixed": (unit["fixed"], {"resolved": True, "new_defect": None})}
    for kind in RECHECK_KINDS:
        a = answers.get(f"{uid}:{kind}")
        if not a or "error" in a:
            continue
        v = a["verify"]
        if kind == "unfixed" and v["original_resolved"] is False and v["new_defect"] in ("none", "medium", "high"):
            out[kind] = (a["patch"], {"resolved": False, "new_defect": None if v["new_defect"] == "none" else v["new_defect"]})
        if kind == "regress" and v["original_resolved"] is True and v["new_defect"] == "high":
            out[kind] = (a["patch"], {"resolved": True, "new_defect": "high", "where": v.get("new_defect_location", "")})
    return out


REPLAY_FIELDS = ("base", "commits", "planted", "paths", "mode")   # the item fields `materialize` reads


def materialize_failures(cfg, iids):
    """Ids of the items that do not replay; items that replay the same repository (copies of one origin) are replayed once."""
    bad, verdict = [], {}
    for iid in iids:
        item = json.loads((cfg.bank / "items" / f"{iid}.json").read_text())
        same = json.dumps([item.get(f) for f in REPLAY_FIELDS], sort_keys=True)
        if same not in verdict:
            try:
                check_materializes(cfg, item)
                verdict[same] = True
            except Exception:
                verdict[same] = False
        if not verdict[same]:
            bad.append(iid)
    return bad


def scenarios(cfg, n_axis=None, groups=DEFAULT_GROUPS):
    """Write this tag's new questions into every scenario (no model call, existing items are never touched): daily-correctness and
    full-correctness copies of the new land-first questions, clean copies for each axis, the verified axis plants (daily-X, full-X),
    and land-recheck groups from the recheck answers."""
    index = read_json(cfg.work / f"index-{cfg.tag}.json")
    if index is None:
        raise SystemExit(f"scenarios needs index-{cfg.tag}.json from the build step of this tag")
    record_path = cfg.work / f"scen-{cfg.tag}.json"
    if record_path.exists():
        raise SystemExit(f"scenarios refused: tag {cfg.tag} was written already (items are append-only); use a new tag")
    info_of = info_lookup(cfg)
    made, dailies = [], []

    def put(iid, item, key, daily=False):
        if (cfg.bank / "items" / f"{iid}.json").exists():
            return
        write_pairs(cfg, [(iid, item, key)])
        made.append(iid)
        if daily:
            dailies.append((item, key))

    def copy(item, key, scn, **extra):
        iid = bb.item_id(scn, item["origin"])
        put(iid, {**item, "id": iid, "scenario": scn, **extra}, {**key, "id": iid}, daily=scn.startswith("daily-"))
    for iid, source, _ in index:
        item = json.loads((cfg.bank / "items" / f"{iid}.json").read_text())
        key = json.loads((cfg.bank / "keys" / f"{iid}.json").read_text())
        copy(item, key, "daily-correctness")
        if source == "N1":
            for name in AXES:
                spec = [p for p, _ in docs_for(cfg, "spec", info_of(item["origin"]))] if name == "spec" and info_of(item["origin"]) else None
                if name != "spec" or spec:
                    copy(item, key, f"daily-{name}", **({"spec": spec} if spec else {}))
    for name in AXES:
        scn = f"daily-{name}"
        for m, a in pick_axis(read_json(cfg.work / f"axis-{name}-{cfg.tag}.json", {}), info_of, scn, name, n_axis):
            info, iid = info_of(m), bb.item_id(scn, m)
            item = {"id": iid, "scenario": scn, "split": "dev", "source": "K3", "base": info["base"], "commits": info["commits"], "origin": m,
                    "planted": [{"patch": a["patch"], "message": a["message"]}], **({"spec": a["spec"]} if name == "spec" else {})}
            defect = {"id": "d1", "axis": name, "severity": a["verify"]["severity"], "planted_severity": a["target"],
                      "locations": [{"file": a["file"], "start": a["start"], "end": a["end"]}], "summary": a["summary"],
                      "trigger": a["verify"]["trigger"], "source": "K3", "verified": "second model call"}
            put(iid, item, {"id": iid, "defects": [defect], "known_false": []}, daily=True)
    # the correctness copies are daily-correctness too: their full-mode copies follow with the others
    for item, key in list(dailies):
        info = info_of(item["origin"])
        full = make_full(cfg, item, key, info) if info else None
        if full:
            put(full[0]["id"], *full)
    units, answers = recheck_units(cfg), read_json(cfg.work / f"recheck-{cfg.tag}.json", {})
    variants = {uid: recheck_variants(u, answers, uid) for uid, u in units.items()}
    for uid in sorted((u for u, v in variants.items() if len(v) >= 2), key=lambda u: (-len(variants[u]), bb.stable(u)))[:groups]:
        u = units[uid]
        for kind, (patch, expected) in variants[uid].items():
            iid = bb.item_id("land-recheck", uid + kind)
            group = bb.item_id("group", uid)
            item = {"id": iid, "scenario": "land-recheck", "split": "dev", "source": u["kind"], "origin": u["origin"], "group": group,
                    "base": u["base"], "commits": u["commits"],
                    "opinions": [{"summary": u["summary"], "trigger": u["trigger"], "file": u["file"], "line": u["start"]}],
                    "planted": u["pre_commits"] + [{"patch": patch, "message": RECHECK_MESSAGE}]}
            put(iid, item, {"id": iid, "variant": kind, "expected": expected, "original_defect_severity": u["severity"], "group": group})
    cfg.tmp.mkdir(parents=True, exist_ok=True)
    write_manifest(cfg, made, "scen")
    record_path.write_text(json.dumps(made))
    all_items = items_all(cfg, "*.json")
    print("scenarios written", len(made), dict(sorted(collections.Counter(all_items[i]["scenario"] for i in made).items())),
          "materialize failures", len(materialize_failures(cfg, made)))
    return made


# ---- version bump: clear only the scenarios whose questions changed

# the capability ledger's status keys (the ledger is written by the validation tool, not by this module); a finished scenario is one of FINAL_STATUSES
STATUSES = ("not_started", "running", "tentative", "final", "final_tie", "needs_more", "void_rerun")
FINAL_STATUSES = ("final", "final_tie")


def strings_in(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from strings_in(k)
            yield from strings_in(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from strings_in(v)


def bump_ledger(ledger, to, changed, also):
    """(new ledger, plan): a scenario is reset when it is not finished, names a changed question anywhere in its run record, or is in `also`;
    every other scenario keeps its finished state. A reset scenario that is the open item closes it."""
    if ledger["bank_version"] == to:
        raise SystemExit(f"bump refused: the ledger is at {to} already")
    new = json.loads(json.dumps(ledger))
    unknown = sorted(n for n, sc in ledger["scenarios"].items() if sc.get("status") not in STATUSES)
    if unknown:
        raise SystemExit(f"bump refused: unknown scenario status in the ledger ({', '.join(unknown)}); the validation tool has not rewritten it yet")
    reset, kept = [], []
    for name, scenario in sorted(ledger["scenarios"].items()):
        touched = name in also or scenario.get("status") not in FINAL_STATUSES or not changed.isdisjoint(strings_in(scenario.get("run", {})))
        (reset if touched else kept).append(name)
    for name in reset:
        del new["scenarios"][name]
    new["bank_version"] = to
    if (new.get("open_item") or {}).get("scenario") in reset:
        new["open_item"] = None
    return new, {"reset": reset, "kept": kept}


def rekey_rows(rows, old, to, qids):
    """Copies of the old-version cache rows of `qids` under the new version (the later row of a key wins; a key already there is skipped)."""
    have = {tuple(r["key"][:5]) for r in rows if r["key"][5] == to}
    latest = {}
    for r in rows:
        if r["key"][5] == old and r["key"][0] in qids and tuple(r["key"][:5]) not in have:
            latest[tuple(r["key"][:5])] = r
    return [{**r, "key": [*r["key"][:5], to]} for r in latest.values()]


def write_atomic(path, text):
    tmp = Path(f"{path}.part")
    tmp.write_text(text)
    os.replace(tmp, path)


def changed_questions(cfg):
    """Questions whose key changed in any keymerge record not yet consumed by an earlier bump."""
    consumed = {n for p in cfg.work.glob("bump-*.json") if p.name != f"bump-{cfg.tag}.json" for n in read_json(p).get("consumed", ())}
    paths = [p for p in sorted(cfg.work.glob("keychanged-*.json")) if p.name not in consumed]
    return {q for p in paths for q in read_json(p)["qids"]}, [p.name for p in paths]


def bump(cfg, to, ledgers, cache, also=(), dry_run=False):
    """New bank version `to` in the ledgers: scenarios with changed questions restart, the others keep their finished baselines
    (their cache rows are copied under the new version). No model call. The cache is written before the ledgers, so a rerun after a
    crash finishes the job; the old ledgers are saved as <ledger>.before-bump-<tag>."""
    changed, consumed = changed_questions(cfg)
    locks = []
    try:
        for path in ledgers:
            lock = open(f"{path}.lock", "a")
            locks.append(lock)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise SystemExit(f"bump refused: {path} is locked by a running capability validation")
        plans = {str(p): bump_ledger(json.loads(Path(p).read_text()), to, changed, set(also)) for p in ledgers}
        rows = read_lines(cache)
        new_rows, summary = [], {"to": to, "changed_questions": len(changed), "reset": [], "kept": [], "consumed": consumed}
        for path in ledgers:
            old = json.loads(Path(path).read_text())
            led, plan = plans[str(path)]
            kept_qids = set(strings_in([old["scenarios"][s].get("run", {}) for s in plan["kept"]]))
            new_rows += rekey_rows(rows + new_rows, old["bank_version"], to, kept_qids)
            summary["reset"] = sorted(set(summary["reset"]) | set(plan["reset"]))
            summary["kept"] = sorted(set(summary["kept"]) | set(plan["kept"]))
            print(f"{Path(path).name}: kept {len(plan['kept'])} reset {len(plan['reset'])}")
        summary["rows_copied"] = len(new_rows)
        print("cache rows copied under the new version:", len(new_rows), "changed questions:", len(changed))
        if dry_run:
            return summary
        if new_rows:
            text = Path(cache).read_text()
            write_atomic(cache, text + ("" if text.endswith("\n") or not text else "\n") + "".join(json.dumps(r) + "\n" for r in new_rows))
        for path in ledgers:
            backup = Path(f"{path}.before-bump-{cfg.tag}")
            if not backup.exists():
                shutil.copy2(path, backup)
            write_atomic(path, json.dumps(plans[str(path)][0], indent=1, ensure_ascii=False, sort_keys=True))
        cfg.work.mkdir(parents=True, exist_ok=True)
        (cfg.work / f"bump-{cfg.tag}.json").write_text(json.dumps(summary, indent=1))
        return summary
    finally:
        for lock in locks:
            lock.close()


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("step", choices=STEPS)
    p.add_argument("--tag", required=True, help="suffix of this run's work files (for example the date MMDD)")
    p.add_argument("--bank", type=Path, default=bb.BANK)
    p.add_argument("--source", type=Path, default=None, help="repository the questions are cut from (default: env BANK_SOURCE)")
    p.add_argument("--label", help="claude-guard label (default reviewer-bench/bankmaint-<tag>)")
    p.add_argument("--limit", type=int, help="k2: ask at most N fix commits")
    p.add_argument("--n", type=int, help="k3: branches to plant in")
    p.add_argument("--high", type=int, help="k3: how many of them aim at high severity")
    p.add_argument("--clean", type=int, default=DEFAULT_CLEAN, help="build: clean questions to add")
    p.add_argument("--k3", type=int, default=DEFAULT_K3, help="build: planted questions to add at most")
    p.add_argument("--seen", action="append", default=[], metavar="GLOB", help="build: files whose commit ids mark a branch as already reviewed")
    p.add_argument("--ledger", type=Path, action="append", help="signals, bump: capability ledger JSON (bump: repeat for each ledger)")
    p.add_argument("--axis", choices=AXES, help="axis: the review axis to plant for")
    p.add_argument("--std-extra", action="append", default=[], metavar="PATH#HEADING",
                   help="axis standards: a section of a document in the source repository that counts as a coding standard")
    p.add_argument("--n-axis", type=int, help="scenarios: axis plants to write per axis (default: every verified one)")
    p.add_argument("--recheck-groups", type=int, default=DEFAULT_GROUPS, help="scenarios: land-recheck groups to write")
    p.add_argument("--to", help="bump: the new bank version")
    p.add_argument("--cache", type=Path, help="bump: the run cache the ledgers use")
    p.add_argument("--also", action="append", default=[], metavar="SCENARIO", help="bump: reset this scenario too")
    p.add_argument("--dry-run", action="store_true", help="bump: print the plan only")
    a = p.parse_args(argv)
    cfg = Cfg(a.tag, ask=None, bank=a.bank, src=a.source or bb.source())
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
    elif a.step == "signals":
        if not a.ledger:
            p.error("signals needs --ledger")
        signals(cfg, a.ledger[0])
    elif a.step == "keycheck":
        keycheck(cfg, a.limit)
    elif a.step == "keymerge":
        keymerge(cfg)
    elif a.step == "axis":
        if a.axis is None or a.n is None:
            p.error("axis needs --axis and --n")
        axis(cfg, a.axis, a.n, a.std_extra)
    elif a.step == "recheck":
        recheck(cfg)
    elif a.step == "scenarios":
        scenarios(cfg, a.n_axis, a.recheck_groups)
    else:
        if not (a.to and a.ledger and a.cache):
            p.error("bump needs --to, --ledger and --cache")
        bump(cfg, a.to, a.ledger, a.cache, a.also, a.dry_run)
    n, usd = spent(cfg.work / f"spend-{a.tag}.jsonl")
    print(f"model calls so far under tag {a.tag}: {n}, {usd:.2f} USD (stop at {MAX_CALLS} calls / {MAX_USD:.0f} USD)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
