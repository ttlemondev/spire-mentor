"""The Spire Bench site's edge Function (`deploy/bench-site/functions/`).

Its checks are JavaScript (`deploy/bench-site/edge.test.mjs`): the Function
runs on Cloudflare Pages and forwards `/v0/*` to the gateway. This runs them
with node where node is installed. `deploy/` is not in the public export.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

CHECKS = Path(__file__).resolve().parent.parent / "deploy" / "bench-site" / "edge.test.mjs"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
@pytest.mark.skipif(not CHECKS.exists(), reason="deploy/ is not part of this tree")
def test_the_edge_function_forwards_to_the_gateway_and_never_names_it():
    done = subprocess.run(
        ["node", str(CHECKS)], capture_output=True, text=True, check=False, timeout=120
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "all checks passed" in done.stdout
