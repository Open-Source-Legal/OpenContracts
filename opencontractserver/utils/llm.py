"""LLM/agent helper utilities.

``is_anthropic_model`` decides whether structured extraction applies the
Anthropic temperature guard (issue #1381). It is shared with the standalone
extraction package, which owns the implementation (``oc_extract.llm``).
"""

from oc_extract.llm import is_anthropic_model

__all__ = ["is_anthropic_model"]
