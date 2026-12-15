from __future__ import annotations

from typing import Protocol

# Imported for its side effect: it installs the _() every module's strings go through.
import niksnaks_hosting.i18n  # noqa: F401


class NiksnaksHostingApp(Protocol):
    def run(self, argv: list[str]) -> int: ...

def create_application() -> NiksnaksHostingApp:
    from niksnaks_hosting.gtk_ui.application import NiksnaksHostingApplication

    return NiksnaksHostingApplication()
