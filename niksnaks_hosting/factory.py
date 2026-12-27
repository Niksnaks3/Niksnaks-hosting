from __future__ import annotations

from typing import Protocol

# Imported for its side effect. It installs _(), which every module uses for its strings.
import niksnaks_hosting.i18n  # noqa: F401


class NiksnaksHostingApp(Protocol):
    def run(self, argv: list[str]) -> int: ...

def create_application() -> NiksnaksHostingApp:
    from niksnaks_hosting.gtk_ui.application import NiksnaksHostingApplication

    return NiksnaksHostingApplication()
