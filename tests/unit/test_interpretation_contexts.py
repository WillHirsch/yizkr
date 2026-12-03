"""The interpretation-context component
(yizkr.pipeline.interpretation_contexts) stands without the scratch
driver. Its behaviour, for the run and for the estimate, is tested in
test_interpretation_driver.py, mostly through the component the driver
and the estimate hold."""

import subprocess
import sys


def test_the_component_does_not_import_the_driver():
    found = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, yizkr.pipeline.interpretation_contexts; "
            "sys.exit('yizkr.pipeline.scratch' in sys.modules)",
        ],
        check=False,
    )
    assert found.returncode == 0
