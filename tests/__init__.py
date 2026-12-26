"""The unittest suite. Run with:  python -m unittest

The app picks its data folder when shared/utils/constants.py is first imported, and
creates it on the spot. Choosing a throwaway one here, before any test module loads,
keeps every test away from the real servers, also when a single file is run.
"""

import atexit
import os
import shutil
import tempfile

_DATA_DIR = tempfile.mkdtemp(prefix="niksnaks-hosting-tests-")
atexit.register(shutil.rmtree, _DATA_DIR, ignore_errors=True)
os.environ["NIKSNAKS_HOSTING_DATA_DIR"] = _DATA_DIR

# Installs the _() builtin, which most modules need while they are being imported.
import niksnaks_hosting.i18n  # noqa: E402,F401
