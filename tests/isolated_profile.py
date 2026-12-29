"""Keep fixture state and its shared Fusion lock in the same temporary profile."""
from contextlib import contextmanager
import os
from unittest import mock

import fusion_mcp
from fusion_mcp import design_store, fusion_lock


@contextmanager
def isolated_profile(directory):
    def data_dir(*parts):
        return os.path.join(directory, *parts)

    with (mock.patch.object(fusion_mcp, "data_dir", data_dir),
          mock.patch.object(design_store, "data_dir", data_dir),
          mock.patch.object(fusion_lock.LOCK, "path", data_dir("fusion.lock"))):
        yield
