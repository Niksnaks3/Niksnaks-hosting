"""The unittest suite. Run with:  python -m unittest

The app picks its data folder when shared/utils/constants.py is first imported, and
creates it on the spot. Choosing a throwaway one here, before any test module loads,
keeps every test away from the real servers, also when a single file is run.
"""

import atexit
import os
import shutil
import tempfile

_ROOT = tempfile.mkdtemp(prefix="niksnaks-hosting-tests-")
atexit.register(shutil.rmtree, _ROOT, ignore_errors=True)
os.environ["NIKSNAKS_HOSTING_DATA_DIR"] = os.path.join(_ROOT, "data")
# Whatever a test makes with tempfile goes the same way, so nothing is left behind.
tempfile.tempdir = os.path.join(_ROOT, "tmp")
os.mkdir(tempfile.tempdir)

# Installs the _() builtin, which most modules need while they are being imported.
import niksnaks_hosting.i18n  # noqa: E402,F401
