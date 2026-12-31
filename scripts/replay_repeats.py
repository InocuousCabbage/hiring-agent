"""Replay one pipeline run's alerts through the repeat-job matching, offline.

Reads logs/pipeline.log, rebuilds each alert's job list (company, title, job
page URL) and what happened to each job, then runs the batches through
src/utils/seen_jobs.py exactly as main.py does. No Gmail, no browser, no
tailoring, no email, no apply.

By default the record is an empty temporary file, so the result shows what
the run would have written with this change in place. --record PATH reads an
existing record READ-ONLY instead. --seed PATH writes the replayed written and
low-confidence jobs into PATH (use only when you mean to load them).

    python scripts/replay_repeats.py --log logs/pipeline.log --from-line 11278
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
import tempfile
from collections import defaultdict
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.utils import seen_jobs  # noqa: E402

_KV = re.compile(r"(\w+)=('(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"|\S+)")


def _fields(line: str) -> dict:
    out = {}
    for k, v in _KV.findall(line):
        if v[:1] in "'\"":
            try:
                v = ast.literal_eval(v)
            except (ValueError, SyntaxError):
                v = v[1:-1]
        out[k] = v
    return out


def parse_run(lines: list[str]) -> list[list[dict]]:
    """Alerts in order; each a list of {company, title, url, outcome, date}."""
    alerts: list[list[dict]] = []
    job: dict | None = None
    for line in lines:
        if "step.gmail_intake" in line and "status=processing_alert" in line:
            alerts.append([])
            job = None
        elif "step.process_job" in line and "status=starting" in line and alerts:
            f = _fields(line)
            job = {"company": f.get("company", ""), "title": f.get("title", ""),
                   "url": "", "outcome": "other_skip", "date": line[:10]}
            alerts[-1].append(job)
        elif job is None:
            continue
        elif "jd_fetcher.success" in line or "jd_fetcher.fail" in line:
            job["url"] = job["url"] or _fields(line).get("url", "")
        elif "status=skipped_low_confidence" in line:
            f = _fields(line)
            job["outcome"] = "low_confidence"
            job["reason"] = f"Poor fit — confidence {f.get('confidence')}/100 (threshold {f.get('threshold')})"
        elif "renderer.resume_documents" in line:
            job["outcome"] = "written"
        elif "step.fetch_jd" in line and "status=skipped" in line:
            job["outcome"] = "jd_fail"
    return alerts


def replay(alerts: list[list[dict]], record) -> dict:
    run_seen: dict = {}
    per_alert, written, low, repeats_all = [], [], [], []
    for jobs in alerts:
        fresh, repeats = seen_jobs.split_repeats(jobs, record, run_seen)
        processed = [j for j in fresh if j["outcome"] == "written"]
        skipped = [{**j, "skip_kind": seen_jobs.LOW_CONFIDENCE} for j in fresh if j["outcome"] == "low_confidence"]
        skipped += [{**j, "reason": j["outcome"]} for j in fresh if j["outcome"] not in ("written", "low_confidence")]
        seen_jobs.remember_in_run(run_seen, processed=processed, skipped=skipped,
                                  today=jobs[0]["date"] if jobs else "")
        per_alert.append({"jobs": len(jobs), "fresh": len(fresh), "written": len(processed),
                          "repeats": repeats})
        written += processed
        low += [j for j in skipped if j.get("skip_kind") == seen_jobs.LOW_CONFIDENCE]
        repeats_all += repeats
    return {"per_alert": per_alert, "written": written, "low_confidence": low, "repeats": repeats_all}


def normalized_only_pairs(alerts: list[list[dict]]) -> list[tuple[str, list[str]]]:
    """Keys whose raw (company, title) spellings differ: merges made only by normalizing."""
    spellings: dict[str, set[str]] = defaultdict(set)
    for jobs in alerts:
        for j in jobs:
            spellings[seen_jobs.job_key(j)].add(f"{j['company']} | {j['title']}")
    return [(k, sorted(v)) for k, v in spellings.items() if len(v) > 1]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--log", required=True, type=Path)
    ap.add_argument("--from-line", type=int, default=1, help="1-based line where the run starts")
    ap.add_argument("--record", type=Path, help="existing record to read (read-only)")
    ap.add_argument("--seed", type=Path, help="write replayed written + low-confidence jobs here")
    args = ap.parse_args(argv)

    lines = args.log.read_text(encoding="utf-8", errors="replace").splitlines()[args.from_line - 1:]
    alerts = parse_run(lines)

    with tempfile.TemporaryDirectory() as tmp:
        if args.record:
            record = seen_jobs.SeenJobs(args.record, read_only=True)
        else:
            record = seen_jobs.SeenJobs(Path(tmp) / "seen.db")
        result = replay(alerts, record)

    total_in = sum(len(a) for a in alerts)
    print(f"Alerts: {len(alerts)}   jobs in alerts: {total_in}   "
          f"jobs the run processed: {sum(1 for a in alerts for j in a if j['outcome'] == 'written')} written, "
          f"{sum(1 for a in alerts for j in a if j['outcome'] != 'written')} skipped")
    for i, a in enumerate(result["per_alert"], 1):
        print(f"  alert {i}: {a['jobs']} jobs -> {a['fresh']} new ({a['written']} written), {len(a['repeats'])} repeats")
        for r in a["repeats"]:
            print(f"      repeat: {r['company']} | {r['title']}  ({r['reason']})")
    print(f"Would write: {len(result['written'])}")
    print(f"Low-confidence (scored once, remembered): {len(result['low_confidence'])}")
    for j in result["low_confidence"]:
        print(f"      {j['company']} | {j['title']}")
    print(f"Repeats skipped: {len(result['repeats'])}")
    pairs = normalized_only_pairs(alerts)
    print(f"Matched only after normalizing: {len(pairs)}")
    for key, names in pairs:
        print(f"      {key}:  " + "  ==  ".join(names))

    if args.seed:
        rec = seen_jobs.SeenJobs(args.seed, warn=lambda ev, **kw: print(f"warning: {ev} {kw}", file=sys.stderr))
        day = alerts[0][0]["date"] if alerts and alerts[0] else date.today().isoformat()
        n = rec.record(processed=result["written"], skipped=result["low_confidence"], today=day)
        print(f"Seeded {n} rows into {args.seed} (dated {day})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
