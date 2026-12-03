"""The lane jobs' times reported from a CI run's job timestamps."""

from __future__ import annotations

import json

import pytest
from scripts.ci_job_times import LANE_PREFIX, main, report


def job(name, attempt, start, end, conclusion="success") -> dict:
    """A job record as the Actions API gives it, times of 2026-01-01."""
    return {
        "name": name,
        "run_attempt": attempt,
        "conclusion": conclusion,
        "started_at": start and f"2026-01-01T10:{start}Z",
        "completed_at": end and f"2026-01-01T10:{end}Z",
    }


def rows(text: str) -> dict[str, list[str]]:
    """Each table row's cells by its first cell."""
    table = {}
    for line in text.splitlines():
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if line.startswith("|") and len(cells) > 1:
            table[cells[0]] = cells[1:]
    return table


COHORT, QUERIES = f"{LANE_PREFIX}cohort)", f"{LANE_PREFIX}queries)"


def test_each_lane_job_is_reported_at_its_latest_attempt():
    jobs = [
        job("test", 1, "00:00", "03:00"),
        job(COHORT, 1, "03:05", "13:05", "failure"),
        job(QUERIES, 1, "03:04", "08:04"),
        # Attempt 2 re-ran the failed job alone.
        job(COHORT, 2, "30:00", "39:30"),
        # The aggregate, still running, has no end.
        job("fictional-integration", 2, "39:40", None),
    ]

    table = rows(report(jobs, 1))

    assert table[COHORT] == ["2", "success", "570"]
    assert table[QUERIES] == ["1", "success", "300"]
    assert "test" not in table


@pytest.mark.parametrize("attempt, shown", [(1, "785"), (2, "570"), (3, None)])
def test_an_attempt_runs_from_its_first_job_to_its_last_lane_jobs_end(
    attempt, shown
):
    jobs = [
        job("test", 1, "00:00", "03:00"),
        job(COHORT, 1, "03:05", "13:05"),
        job(QUERIES, 1, "03:04", "08:04"),
        job(COHORT, 2, "30:00", "39:30"),
        job("test", 3, "50:00", "53:00"),
    ]

    text = report(jobs, attempt)

    summary = text.rstrip().splitlines()[-1]
    assert (f" {shown} s " in summary) if shown else " s " not in summary


@pytest.mark.parametrize("content", [None, "not JSON", '{"jobs": [{}]}'])
def test_unreadable_job_records_print_nothing_and_exit_1(
    tmp_path, capsys, content
):
    path = tmp_path / "jobs.json"
    if content is not None:
        path.write_text(content)

    assert main([str(path)]) == 1
    assert capsys.readouterr().out == ""


def test_readable_job_records_are_printed(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    path = tmp_path / "jobs.json"
    path.write_text(json.dumps({"jobs": [job(COHORT, 1, "03:05", "13:05")]}))

    assert main([str(path)]) == 0
    assert rows(capsys.readouterr().out)[COHORT] == ["1", "success", "600"]
