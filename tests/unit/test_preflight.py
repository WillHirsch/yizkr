"""A scratch run's preflight, held without a driver: the kept-state check
the driver repeats before each stage that touches the wiki, and the
component's independence from the driver (tests/unit/test_scratch.py runs
the checks through the driver)."""

import subprocess
import sys

import pytest

from yizkr.pipeline.preflight import Preflight
from yizkr.pipeline.run_resources import RoleSettings
from yizkr.pipeline.rundir import RunDir


def checks(tmp_path, kept_state) -> Preflight:
    """The preflight of a claude-code run in `tmp_path`, whose instance
    `kept_state` is asked about."""
    return Preflight(
        role_settings=lambda: RoleSettings(engine="claude-code"),
        within=lambda stage: True,
        corpus_in_range=lambda: (),
        engine="claude-code",
        cache_dir=lambda: tmp_path / "cache",
        rundir=lambda: RunDir(tmp_path / "run"),
        min_free=0,
        env_file=tmp_path / "fictional.env",
        kept_state=kept_state,
        log=lambda *args, **kwargs: None,
    )


def test_no_kept_state_callable_refuses_the_wiki(tmp_path):
    problem = checks(tmp_path, None).kept_problem()
    assert problem is not None and "nothing can tell" in problem


def unknown(env_file):
    raise ConnectionError("the stack does not answer")


@pytest.mark.parametrize(
    ("kept_state", "refused"),
    [
        (lambda env_file: True, True),
        (unknown, True),
        (lambda env_file: False, False),
    ],
    ids=["kept", "cannot-tell", "not-kept"],
)
def test_the_wiki_is_refused_unless_the_instance_is_known_not_kept(
    tmp_path, kept_state, refused
):
    asked = []

    def answer(env_file):
        asked.append(env_file)
        return kept_state(env_file)

    problem = checks(tmp_path, answer).kept_problem()
    assert (problem is not None) == refused
    assert asked == [tmp_path / "fictional.env"]


def test_the_component_does_not_import_the_driver():
    found = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, yizkr.pipeline.preflight; "
            "sys.exit('yizkr.pipeline.scratch' in sys.modules)",
        ],
        check=False,
    )
    assert found.returncode == 0
