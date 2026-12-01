"""Test helper: a real worker process that can be told to hang just before committing a given state change, so it can be killed there.

    VRO_TEST_STALL_BEFORE=<STATE> VRO_TEST_STALL_FILE=<path> python -m tests.pg_worker
"""
import os
import sys
import time
from pathlib import Path

from vro import worker
from vro.util import set_now
from vro.workflow import Workflow
from tests.helpers import FROZEN

target, marker = os.environ.get("VRO_TEST_STALL_BEFORE"), os.environ.get("VRO_TEST_STALL_FILE")
if target:
    real = Workflow._to

    def stalling(self, case, new, actor, reason=""):
        if new == target:
            Path(marker).write_text(str(os.getpid()))
            time.sleep(float(os.environ.get("VRO_TEST_STALL_S", "3600")))
        return real(self, case, new, actor, reason)
    Workflow._to = stalling

set_now(FROZEN)
sys.exit(worker.main())
