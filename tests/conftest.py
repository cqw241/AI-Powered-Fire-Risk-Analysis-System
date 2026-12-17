from __future__ import annotations

import pytest

from fire_safety.settings import Settings


@pytest.fixture(autouse=True)
def isolated_settings_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the developer's shell out of ``Settings`` defaults.

    ``Settings`` reads environment variables, and passing a field explicitly
    only pins that one field — every other field still falls back to the
    ambient environment. A shell that exports ``QWEN_*`` (or an IDE that loads
    ``.env``) therefore silently changes which defaults a test exercises: a
    default such as ``qwen_reasoning_effort=None`` stops being the default.
    """

    for field in Settings.model_fields:
        monkeypatch.delenv(field.upper(), raising=False)
