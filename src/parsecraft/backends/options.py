"""Backend option values: one coercion, shared by the CLI and the adapters.

Lives in ``backends`` rather than ``pipeline`` on purpose: a backend adapter must
not import the pipeline layer (the pipeline imports backends, so it would invert
the dependency). The pipeline re-exports it for callers that already import from
there.

``--backend-option KEY=VALUE`` arrives as text, while an adapter's validator
often needs a real type (``isinstance(raw, bool)``). Coercing per adapter made
the same CLI surface behave differently per backend — ``image_analysis=true``
died inside MinerU while ``extract_vector_graphics=true`` worked because
LiteParse coerced internally. So the coercion lives here once, and both the CLI
(where the string is parsed) and the adapters (when a library caller passes a
string) read the same rule.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from parsecraft.backends.errors import BackendError
from parsecraft.ir import assets as _ir_assets

#: Tokens accepted as booleans, in the spellings operators actually type.
_TRUE_TOKENS = frozenset({"true", "yes", "on"})
_FALSE_TOKENS = frozenset({"false", "no", "off"})

#: Option keys the PIPELINE injects into every backend's map. They are not
#: backend constructor options: the executor sets them (the host's offline
#: state), so every backend has to tolerate them. A caller may not set them —
#: the CLI says so instead of letting a value that never has an effect through.
RESERVED_OPTION_KEYS: frozenset[str] = frozenset({"offline"})

#: The backend option that switches image extraction on. It is ON by default
#: wherever a backend can do it: a document whose images are dropped without
#: saying so is a document that reads complete and is not (pc-a14).
EXTRACT_IMAGES_OPTION: str = "extract_images"

#: Diagnostic code a backend emits when the document's images were NOT
#: extracted. The IR owns the definition (it describes the asset surface,
#: and the IR-level drop emits it too); it is re-exported here because this
#: is where the backends have always read it from (pc-a14).
IMAGES_NOT_EXTRACTED_CODE: str = _ir_assets.IMAGES_NOT_EXTRACTED_CODE


def extract_images_enabled(options: Mapping[str, str | int | float | bool]) -> bool:
    """Whether the caller wants the document's images extracted.

    ON by default: a document whose images are dropped without saying so
    reads complete and is not (pc-a14). This is the ONE reader of the shared
    ``extract_images`` key, so every backend that has a figure surface reads
    it the same way — the key is the project's shared vocabulary, not one
    backend's private spelling.
    """
    raw = options.get(EXTRACT_IMAGES_OPTION, True)
    return bool(coerce_option_value(raw))


def coerce_option_value(value: str | int | float | bool) -> str | int | float | bool:
    """Turn an option's text into the type it obviously means.

    ``"true"/"yes"/"on"`` → ``True``, ``"false"/"no"/"off"`` → ``False``, a
    numeric string → ``int``, anything else stays the raw string (an adapter's
    own validator is the judge of what a non-obvious value means, and a value it
    rejects must stay recognisable in its error message). Non-string values pass
    through untouched, so a library caller's real ``bool``/``int`` is never
    second-guessed.
    """
    if not isinstance(value, str):
        return value
    lowered = value.strip().lower()
    if lowered in _TRUE_TOKENS:
        return True
    if lowered in _FALSE_TOKENS:
        return False
    try:
        return int(value)
    except ValueError:
        pass
    try:
        return float(value)
    except ValueError:
        return value


def validate_options(backend: str, accepted: Sequence[str] | None, options: Mapping[str, object]) -> None:
    """Reject an option the backend does not declare.

    ``accepted`` is the backend's declared key set, or ``None`` for a backend
    that declares none — the permissive mode a third-party backend stays in
    until it declares its own surface. A declared backend accepts its own keys
    plus the pipeline's reserved ones, and nothing else: an option that is
    silently dropped is an option the caller believes was applied (pc-23b).
    """
    if accepted is None:
        return
    known = set(accepted) | RESERVED_OPTION_KEYS
    for key in options:
        if key not in known:
            raise BackendError(unknown_option_message(backend, key, accepted))


def unknown_option_message(backend: str, key: str, accepted: Sequence[str]) -> str:
    """The one wording for an option a backend does not accept.

    The CLI and the registry share it, so a caller sees the same sentence
    whichever one caught the key (pc-23b).
    """
    known = ", ".join(sorted(accepted)) or "none"
    return f"unknown option {key!r} for backend {backend!r}: accepted options are {known}"


def reserved_option_message(key: str) -> str:
    """The one wording for a pipeline-reserved option a caller tried to set."""
    return f"option {key!r} is set by the pipeline, not by the caller"
