"""Where the code runs: ``tb.env.is_remote()`` (or ``tb.is_remote()``).

Packages an app needs often exist only in its image, not on the laptop that deploys it. Import
them inside the function, or guard the imports:

    if tb.is_remote():
        import torch
"""

from __future__ import annotations

import os
import sys


def is_remote() -> bool:
    """True inside Tensorbase: a function, endpoint, task queue or schedule container, or a
    sandbox."""
    return os.environ.get("TB_CONTAINER") == "1" or bool(os.environ.get("TB_SANDBOX_ID"))


def is_local() -> bool:
    return not is_remote()


def is_notebook() -> bool:
    """True in a Jupyter or IPython session (functions defined there deploy with ``app.deploy()``)."""
    return "ipykernel" in sys.modules or ("IPython" in sys.modules and not getattr(sys.modules.get("__main__"), "__file__", None))
