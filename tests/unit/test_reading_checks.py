"""The saved-reading checks and excerpt discovery
(yizkr.pipeline.reading_checks) stand without the scratch driver. Their
behaviour, for the run and for the estimate, is held by the excerpt,
deck, PDF and transcription-check suites, through the components the
driver and the estimate hold."""

import subprocess
import sys


def test_the_components_do_not_import_the_driver():
    found = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, yizkr.pipeline.reading_checks; "
            "sys.exit('yizkr.pipeline.scratch' in sys.modules)",
        ],
        check=False,
    )
    assert found.returncode == 0
