"""Python runs this as it starts when its directory is on PYTHONPATH. It moves the clock on by as many seconds as the
file named in TEST_CLOCK says."""

import os
import time
from pathlib import Path

_now, _ahead = time.time, Path(os.environ["TEST_CLOCK"])
time.time = lambda: _now() + float(_ahead.read_text())
