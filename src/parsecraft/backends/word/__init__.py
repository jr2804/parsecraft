"""The ``word`` backend family — office documents read natively, in process.

Entry point: ``parsecraft.backends.word.word:factory`` (light, imports no
engine code); the heavy ``_impl`` module is pulled in at instantiation via
``importlib`` — never an inline import (pyreorder hoists those).

The backend reads the whole office family — Word, spreadsheet and
presentation, in the OOXML and in the legacy binary form — with no system
binary, no JVM and no model weights, so a headless container converts an
office document without LibreOffice.
"""

from __future__ import annotations
