"""Make the explicitly resolved application checkout importable for integration guards."""

from __future__ import annotations

import sys
from pathlib import Path

from application_checkout import APPLICATION_ROOT


if str(APPLICATION_ROOT) not in sys.path:
    sys.path.insert(0, str(APPLICATION_ROOT))

# Cross-repository behavioral controls import the application without loading its own tests/
# conftest.py. Select the same explicit in-process development seam those tests use; otherwise a
# storage or crypto call tries to resolve an installed-machine locator on the developer host.
from corpusfm.lifecycle import app_paths

app_paths.use_development_layout(lambda: Path.home() / ".corpusfm")

# The application's macOS lifecycle branch is chosen by ONE host decision (packet 1464). These
# controls describe Linux and Windows boxes and run on a macOS development machine, so the host is
# pinned to Linux here exactly as the application's own suite pins it; a macOS control opts in.
import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _linux_host_by_default():
    from corpusfm.lifecycle import layout

    if not hasattr(layout, "HOST_PLATFORM_OVERRIDE"):
        # An application WITHOUT the macOS lifecycle branch (e.g. application main before 1464
        # integrates) has no host seam to pin: `platform_layout()` there chooses only between
        # `os.name == "nt"` and the POSIX (Linux) layout, so a macOS development host already
        # resolves to Linux. Refuse a seamless application that branches on darwin anyway, so this
        # never silently skips a pin the application actually needs.
        import inspect

        assert "darwin" not in inspect.getsource(layout), (
            "the application's layout branches on darwin but exposes no HOST_PLATFORM_OVERRIDE seam"
        )
        yield
        return
    previous = layout.HOST_PLATFORM_OVERRIDE
    layout.HOST_PLATFORM_OVERRIDE = "linux"
    yield
    layout.HOST_PLATFORM_OVERRIDE = previous
