"""Report the fictional lane jobs' times from a CI run's job timestamps.

CI's aggregate `fictional-integration` job runs this on the run's jobs, as
`gh api repos/OWNER/REPO/actions/runs/RUN/jobs?filter=all` gives them with
every attempt's, and adds the report to its job summary and its log.

An attempt that re-runs only some jobs, as "Re-run failed jobs" or a re-run
of one job does, lists each job it did not run again under its own attempt
number, with that job's name, start and end. The report counts such a copy
as the run of the earliest attempt that has a job of that name, start and
end. It gives each lane job's latest run, with the attempt that ran it and
its time from start to end. It gives the time of the attempt that
`GITHUB_RUN_ATTEMPT` names over the jobs that attempt ran, from the start of
the first to the end of the last lane job, and says how many of the lane
jobs it ran when it did not run them all. A skipped job, such as the lane
job of an attempt whose offline job failed, never ran and is left out.

The times are reported, not checked. Records it cannot read make it exit 1,
with the reason on standard error and nothing on standard output.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime
from pathlib import Path

# The workflow names each lane job by this and its partition name.
LANE_PREFIX = "fictional-lane ("


def moment(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def seconds(start: str, end: str) -> str:
    return f"{(moment(end) - moment(start)).total_seconds():.0f}"


def is_lane(job: dict) -> bool:
    return job["name"].startswith(LANE_PREFIX)


def signature(job: dict) -> tuple[str, str, str]:
    """A job record's name, start and end, which its copies share."""
    return job["name"], job["started_at"], job["completed_at"]


def report(jobs: list[dict], attempt: int) -> str:
    """Markdown of each finished lane job's latest run and of the jobs that
    attempt `attempt` ran, from the jobs' records."""
    # The records of jobs that ran and ended. A skipped job never ran:
    # GitHub lists a skipped matrix job once, under its unexpanded name,
    # which would otherwise count as one more lane job.
    finished = [
        job
        for job in jobs
        if job["started_at"]
        and job["completed_at"]
        and job["conclusion"] != "skipped"
    ]
    # The attempt that ran each finished record: the earliest attempt with
    # a record of its name, start and end, of which the others are copies.
    first: dict[tuple, int] = {}
    for job in sorted(finished, key=lambda job: job["run_attempt"]):
        first.setdefault(signature(job), job["run_attempt"])
    runs = [(first[signature(job)], job) for job in finished]
    latest: dict[str, tuple[int, dict]] = {}
    for ran_in, job in runs:
        known = latest.get(job["name"])
        if known is None or ran_in > known[0]:
            latest[job["name"]] = (ran_in, job)
    lanes = sorted(
        (run for run in latest.values() if is_lane(run[1])),
        key=lambda run: run[1]["name"],
    )
    lines = [
        "### Lane job times",
        "",
        "Each lane job's latest run, by the attempt that ran it, from its "
        "start to its end by the run's job timestamps. An attempt that "
        "re-ran only some jobs lists the others again with their earlier "
        "times; they count as the earlier attempts' runs.",
        "",
        "| Job | Attempt | Result | Seconds |",
        "| --- | ---: | --- | ---: |",
        *(
            f"| {job['name']} | {ran_in} | {job['conclusion']} "
            f"| {seconds(job['started_at'], job['completed_at'])} |"
            for ran_in, job in lanes
        ),
        "",
    ]
    ran = [job for ran_in, job in runs if ran_in == attempt]
    ran_lanes = {job["name"]: job for job in ran if is_lane(job)}
    if ran_lanes:
        start = min((job["started_at"] for job in ran), key=moment)
        end = max(
            (job["completed_at"] for job in ran_lanes.values()), key=moment
        )
        some = (
            f", which ran {len(ran_lanes)} of the {len(lanes)} lane jobs"
            if len(ran_lanes) < len(lanes)
            else ""
        )
        lines.append(
            f"Attempt {attempt}{some}: {seconds(start, end)} s from the "
            "start of the first job it ran to the end of the last lane job "
            "it ran."
        )
    else:
        lines.append(f"Attempt {attempt} ran no lane job.")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    try:
        jobs = json.loads(Path(arguments[0]).read_text())["jobs"]
        text = report(jobs, int(os.environ.get("GITHUB_RUN_ATTEMPT", "1")))
    except (
        IndexError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ) as exc:
        print(f"Lane job times unavailable: {exc!r}", file=sys.stderr)
        return 1
    print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
