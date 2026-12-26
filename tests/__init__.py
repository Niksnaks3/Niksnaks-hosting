import atexit
import os
import shutil
import tempfile

_ROOT = tempfile.mkdtemp(prefix="niksnaks-hosting-tests-")
atexit.register(shutil.rmtree, _ROOT, ignore_errors=True)
os.environ["NIKSNAKS_HOSTING_DATA_DIR"] = os.path.join(_ROOT, "data")
tempfile.tempdir = os.path.join(_ROOT, "tmp")
os.mkdir(tempfile.tempdir)

import niksnaks_hosting.i18n  # noqa: E402,F401
from niksnaks_hosting.shared.utils.constants import DATA_DIR  # noqa: E402

if not DATA_DIR.is_relative_to(_ROOT):
    raise RuntimeError(f"the tests would work on the real data folder, {DATA_DIR}")
