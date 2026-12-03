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


COHORT, QUERIES, CLUSTERS = (
    f"{LANE_PREFIX}{name})" for name in ("cohort", "queries", "clusters")
)


def carried(attempt, *records) -> list[dict]:
    """The records of jobs that attempt `attempt` did not run again, as the
    API lists them under it: a new attempt, the same name, times and
    result."""
    return [{**record, "run_attempt": attempt} for record in records]


def reruns() -> list[dict]:
    """Four attempts of a run of three lane jobs, as the API lists them."""
    first = [
        job("test", 1, "00:00", "03:00"),
        # Queries passed before cohort failed and fail-fast cancelled
        # clusters.
        job(QUERIES, 1, "03:04", "08:04"),
        job(COHORT, 1, "03:05", "13:05", "failure"),
        job(CLUSTERS, 1, "03:05", "13:10", "cancelled"),
        job("fictional-integration", 1, "13:15", "13:25", "failure"),
    ]
    # "Re-run failed jobs": cohort, clusters and the aggregate run again,
    # and test and queries are carried over.
    second = [
        *carried(2, first[0], first[1]),
        job(COHORT, 2, "20:00", "29:30"),
        job(CLUSTERS, 2, "20:01", "27:01"),
        job("fictional-integration", 2, "29:40", "29:50"),
    ]
    # A re-run of clusters alone, with the aggregate. Test and queries are
    # carried over as copies of copies, and cohort as a copy.
    third = [
        *carried(3, *second[:3]),
        job(CLUSTERS, 3, "35:00", "41:00"),
        job("fictional-integration", 3, "41:05", "41:15"),
    ]
    # A re-run of the aggregate alone, which is still running.
    fourth = [
        *carried(4, *third[:4]),
        job("fictional-integration", 4, "45:00", None),
    ]
    return first + second + third + fourth


# The API lists the records in attempt order; the report gives the same
# from either order.
ORDERS = pytest.mark.parametrize(
    "records", [reruns, lambda: reruns()[::-1]], ids=["listed", "reversed"]
)


@ORDERS
def test_each_lane_job_is_reported_by_the_attempt_that_last_ran_it(records):
    table = rows(report(records(), 4))

    assert table[QUERIES] == ["1", "success", "300"]
    assert table[COHORT] == ["2", "success", "570"]
    assert table[CLUSTERS] == ["3", "success", "360"]
    assert "test" not in table


@ORDERS
@pytest.mark.parametrize(
    "attempt, shown, some",
    [
        (1, " 790 s ", None),
        (2, " 570 s ", "2 of the 3"),
        (3, " 360 s ", "1 of the 3"),
        (4, "no lane job", None),
    ],
)
def test_an_attempt_runs_from_the_first_job_it_ran_to_its_last_lane_jobs_end(
    records, attempt, shown, some
):
    text = report(records(), attempt)

    summary = text.rstrip().splitlines()[-1]
    assert summary.startswith(f"Attempt {attempt}")
    assert shown in summary
    assert (some in summary) if some else "of the 3" not in summary


@pytest.mark.parametrize(
    "offline, unrun",
    [
        # The offline job failed, so the lane jobs and the aggregate were
        # skipped.
        (("00:00", "03:00", "failure"), ("03:02", "03:02", "skipped")),
        # The run was cancelled during the offline job, so the lane jobs and
        # the aggregate never started; their records end a second before
        # they start.
        (("00:00", "03:00", "cancelled"), ("03:01", "03:00", "cancelled")),
    ],
    ids=["skipped", "cancelled"],
)
def test_lane_jobs_an_earlier_attempt_never_ran_are_left_out(offline, unrun):
    # The earlier attempt lists its lane jobs once, under the matrix job's
    # unexpanded name.
    first = [
        job("test", 1, *offline),
        job(LANE_PREFIX + "${{ matrix.name }})", 1, *unrun),
        job("fictional-integration", 1, *unrun),
    ]
    # A re-run then ran every job.
    second = [
        job("test", 2, "10:00", "13:00"),
        job(QUERIES, 2, "13:04", "18:04"),
        job(COHORT, 2, "13:05", "23:05"),
        job(CLUSTERS, 2, "13:05", "20:05"),
        job("fictional-integration", 2, "23:10", "23:20"),
    ]

    text = report(first + second, 2)

    lanes = {name for name in rows(text) if name.startswith(LANE_PREFIX)}
    assert lanes == {QUERIES, COHORT, CLUSTERS}
    summary = text.rstrip().splitlines()[-1]
    assert summary.startswith("Attempt 2")
    assert " 785 s " in summary
    assert "which ran" not in summary


@pytest.mark.parametrize("content", [None, "not JSON", '{"jobs": [{}]}'])
def test_unreadable_job_records_give_a_reason_and_no_report_and_exit_1(
    tmp_path, capsys, content
):
    path = tmp_path / "jobs.json"
    if content is not None:
        path.write_text(content)

    assert main([str(path)]) == 1
    printed = capsys.readouterr()
    assert printed.out == ""
    assert printed.err


def test_readable_job_records_are_printed(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    path = tmp_path / "jobs.json"
    path.write_text(json.dumps({"jobs": [job(COHORT, 1, "03:05", "13:05")]}))

    assert main([str(path)]) == 0
    assert rows(capsys.readouterr().out)[COHORT] == ["1", "success", "600"]
