"""scripts/replay_repeats.py: rebuild alerts from pipeline.log and replay them."""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).parent.parent
_spec = importlib.util.spec_from_file_location("replay_repeats", ROOT / "scripts" / "replay_repeats.py")
rr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rr)

LOG = """\
2026-12-31 09:46:10 [info     ] step.gmail_intake              message_id=a1 status=processing_alert
2026-12-31 09:46:15 [info     ] step.process_job               company=QAD job_index=0 status=starting title='Revenue Marketing Manager'
2026-12-31 09:46:19 [info     ] jd_fetcher.success             chars=1 source=hiring.cafe_direct url='https://hiringcafe.com/job/rmm-qad-1?utm_term=A'
2026-12-31 09:47:00 [info     ] renderer.resume_documents      docx=x pdf=y
2026-12-31 09:47:36 [info     ] step.process_job               company=Turing job_index=1 status=starting title='Capital Markets Expert'
2026-12-31 09:47:40 [warning  ] step.tailor_resume             company=Turing confidence=8 job_index=1 status=skipped_low_confidence threshold=30 title='Capital Markets Expert'
2026-12-31 09:53:02 [info     ] step.gmail_intake              message_id=a2 status=processing_alert
2026-12-31 09:53:02 [info     ] step.process_job               company='Genesys' job_index=0 status=starting title='Marketing Events, Specialist'
2026-12-31 09:53:05 [info     ] renderer.resume_documents      docx=x pdf=y
2026-12-31 09:54:20 [info     ] step.process_job               company=QAD job_index=1 status=starting title='Revenue Marketing Manager'
2026-12-31 09:54:25 [info     ] renderer.resume_documents      docx=x pdf=y
2026-12-31 09:55:00 [info     ] step.process_job               company=Turing job_index=2 status=starting title='Capital Markets Expert'
2026-12-31 09:55:05 [warning  ] step.tailor_resume             company=Turing confidence=8 job_index=2 status=skipped_low_confidence threshold=30 title='Capital Markets Expert'
2026-12-31 09:56:00 [info     ] step.gmail_intake              message_id=a3 status=processing_alert
2026-12-31 09:56:02 [info     ] step.process_job               company=Genesys job_index=0 status=starting title='Marketing Events Specialist'
2026-12-31 09:56:05 [info     ] renderer.resume_documents      docx=x pdf=y
"""


def test_parse_run_rebuilds_alerts_and_outcomes():
    alerts = rr.parse_run(LOG.splitlines())
    assert [len(a) for a in alerts] == [2, 3, 1]
    assert alerts[0][0]["url"].startswith("https://hiringcafe.com/job/rmm-qad-1")
    assert [j["outcome"] for j in alerts[0]] == ["written", "low_confidence"]
    assert alerts[1][0]["title"] == "Marketing Events, Specialist"


def test_replay_counts_written_once_and_lists_normalized_matches(tmp_path):
    from src.utils import seen_jobs
    alerts = rr.parse_run(LOG.splitlines())
    result = rr.replay(alerts, seen_jobs.SeenJobs(tmp_path / "s.db"))
    assert [(j["company"], j["title"]) for j in result["written"]] == [
        ("QAD", "Revenue Marketing Manager"), ("Genesys", "Marketing Events, Specialist")]
    assert len(result["low_confidence"]) == 1
    assert len(result["repeats"]) == 3
    pairs = rr.normalized_only_pairs(alerts)
    assert [names for _k, names in pairs] == [["Genesys | Marketing Events Specialist", "Genesys | Marketing Events, Specialist"]]


def test_replay_writes_nothing_without_seed(tmp_path, capsys):
    log = tmp_path / "p.log"
    log.write_text(LOG)
    assert rr.main(["--log", str(log)]) == 0
    assert "Would write: 2" in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == [log]
