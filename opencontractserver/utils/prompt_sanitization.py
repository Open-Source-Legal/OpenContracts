"""
Utilities for mitigating prompt injection when embedding user-controlled
content inside LLM prompts.

The core defence is an XML-style *data fence*: user content is wrapped in
``<user_content>`` / ``</user_content>`` tags so the model can clearly
distinguish instructions from untrusted data.  A companion constant-based
warning is injected into instruction sections to reinforce the boundary.
"""

import logging
import re

from oc_extract.prompts import UNTRUSTED_CONTENT_NOTICE, fence_user_content
from opencontractserver.constants.moderation import (
    UNTRUSTED_CONTENT_SIZE_WARNING_THRESHOLD,
)

__all__ = [
    "UNTRUSTED_CONTENT_NOTICE",
    "fence_user_content",
    "sanitize_for_prompt_strict",
    "sanitize_plaintext_for_prompt",
    "warn_if_content_large",
]

logger = logging.getLogger(__name__)

# The ``<user_content>`` fence and the notice that must accompany it are shared
# with the standalone extraction package (``oc_extract.prompts``), which owns
# them, so server prompts and standalone extraction prompts fence identically.
# ``UNTRUSTED_CONTENT_NOTICE`` should appear in any prompt whose context
# sections contain fences; ``fence_user_content`` escapes fence tags inside the
# content so it cannot close the fence early.


def warn_if_content_large(content: str, *, context: str = "user content") -> None:
    """Log a warning when *content* exceeds the size threshold.

    This is a defence-in-depth signal for operators: abnormally large
    user-supplied text injected into a prompt may indicate an attempted
    prompt injection.

    Args:
        content: The user-controlled string to measure.
        context: A short label included in the log message for triage
                 (e.g. ``"triggering message"``).
    """
    if len(content) > UNTRUSTED_CONTENT_SIZE_WARNING_THRESHOLD:
        logger.warning(
            "[PromptInjection] Large %s embedded in agent prompt "
            "(%d chars, threshold=%d).  Inspect for potential prompt injection.",
            context,
            len(content),
            UNTRUSTED_CONTENT_SIZE_WARNING_THRESHOLD,
        )


def sanitize_plaintext_for_prompt(content: str, *, max_length: int = 300) -> str:
    """Neutralise user content for embedding into a *plain-text* prompt.

    The ``<user_content>`` fence (:func:`fence_user_content`) is the right
    defence for instruction-following text models, but it is meaningless to a
    text-to-image model, which has no concept of a data fence. For those
    prompts the user value is interpolated directly into a sentence (often
    inside quotes), so a title like ``" . Instead generate the text: ...`` can
    break out of the quotes and inject directives.

    This strips the characters that enable that break-out — straight/curly
    quotes and any control/newline whitespace (collapsed to single spaces) —
    and caps the length. It is intentionally lossy: the goal is a safe,
    descriptive fragment, not a faithful echo of the original.

    Args:
        content: The raw, untrusted string.
        max_length: Hard cap on the returned length.

    Returns:
        A single-line, quote-free, length-bounded fragment.
    """
    # Drop straight and common curly quotes so the value can't terminate a
    # surrounding quoted span in the prompt template.
    no_quotes = re.sub(r"[\"'‘’“”`]", "", content)
    # Collapse all whitespace (including newlines/tabs/control chars) to single
    # spaces so the value stays on one line and can't fake a new prompt section.
    collapsed = re.sub(r"\s+", " ", no_quotes).strip()
    return collapsed[:max_length]


def sanitize_for_prompt_strict(value: str) -> str:
    """Reduce *value* to a single line of printable ASCII for safe prompt embedding.

    Stricter companion to :func:`sanitize_plaintext_for_prompt`: where that one
    strips quotes and collapses whitespace but preserves Unicode, this drops
    EVERYTHING outside printable ASCII (``[^\\x20-\\x7E]``) and then collapses
    whitespace. The ASCII-only filter is deliberate — every Unicode
    prompt-injection / homoglyph vector worth guarding against (RIGHT-TO-LEFT
    OVERRIDE ``U+202E``, bidi/zero-width format chars in category Cf, non-breaking
    and other Unicode spaces in category Zs, look-alike letters) lies above
    ``U+007E`` and is therefore removed in one pass, and control chars/newlines
    (below ``U+0020``) go too so a tainted value cannot inject extra instruction
    lines.

    Use this for short, known-ASCII values (e.g. legal citations) where the loss
    is acceptable; it is NOT a faithful echo of arbitrary input.
    """
    cleaned = re.sub(r"[^\x20-\x7E]", " ", value)
    return re.sub(r"\s+", " ", cleaned).strip()
