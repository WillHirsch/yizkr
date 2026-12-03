"""Report the fictional lane jobs' times from a CI run's job timestamps.

CI's aggregate `fictional-integration` job runs this on the run's jobs, as
`gh api repos/OWNER/REPO/actions/runs/RUN/jobs?filter=all` gives them with
every attempt's, and adds the report to its job summary. The report gives
each lane job's latest attempt and its time from start to end, and the
time of the attempt `GITHUB_RUN_ATTEMPT` names from the start of its first
job to the end of its last lane job. The times are reported, not checked:
records it cannot read make it exit 1 having printed nothing.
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


def report(jobs: list[dict], attempt: int) -> str:
    """Markdown of each finished lane job's latest attempt and of the
    attempt `attempt`, from the jobs' records."""
    finished = [
        job for job in jobs if job["started_at"] and job["completed_at"]
    ]
    latest: dict[str, dict] = {}
    for job in finished:
        known = latest.get(job["name"])
        if known is None or job["run_attempt"] > known["run_attempt"]:
            latest[job["name"]] = job
    lanes = sorted(
        (
            job
            for job in latest.values()
            if job["name"].startswith(LANE_PREFIX)
        ),
        key=lambda job: job["name"],
    )
    lines = [
        "### Lane job times",
        "",
        "Each lane job's latest attempt, from its start to its end by the "
        "run's job timestamps.",
        "",
        "| Job | Attempt | Result | Seconds |",
        "| --- | ---: | --- | ---: |",
        *(
            f"| {job['name']} | {job['run_attempt']} | {job['conclusion']} "
            f"| {seconds(job['started_at'], job['completed_at'])} |"
            for job in lanes
        ),
        "",
    ]
    this = [job for job in finished if job["run_attempt"] == attempt]
    this_lanes = [job for job in this if job["name"].startswith(LANE_PREFIX)]
    if this_lanes:
        start = min((job["started_at"] for job in this), key=moment)
        end = max((job["completed_at"] for job in this_lanes), key=moment)
        lines.append(
            f"Attempt {attempt}: {seconds(start, end)} s from the start of "
            "its first job to the end of its last lane job."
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
