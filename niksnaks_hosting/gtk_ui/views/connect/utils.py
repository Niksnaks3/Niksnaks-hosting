from __future__ import annotations

import subprocess
import sys
import webbrowser

from niksnaks_hosting.shared.utils.subprocess_utils import hidden_subprocess_kwargs


def _open_uri(uri: str) -> bool:
    try:
        if webbrowser.open(uri):
            return True
    except Exception:
        pass

    try:
        cmd = ["open", uri] if sys.platform == "darwin" else ["xdg-open", uri]
        subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            **hidden_subprocess_kwargs(),
        )
        return True
    except Exception:
        return False
