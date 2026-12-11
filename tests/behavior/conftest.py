"""Behavior tests are not part of the default suite.

``python -m pytest -q`` from the repo root collects nothing in this directory. Switch it on with
``SHAPA_BEHAVIOR=1``. The grader self-checks (no API, no cost) then run; the live tests, which start real agent
sessions and spend money, also need ``SHAPA_BEHAVIOR_LIVE=1`` and a driver, or use ``tests/behavior/run.py``.
"""

import os

collect_ignore_glob = [] if os.environ.get("SHAPA_BEHAVIOR") == "1" else ["test_*.py"]
