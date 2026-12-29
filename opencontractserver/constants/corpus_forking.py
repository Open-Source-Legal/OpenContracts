"""
Constants for corpus forking.

Centralizes string literals used by the fork pipeline so that prefix
semantics (e.g. ``[FORK] `` title stacking across generations) live in
one place. Tests assert on this constant rather than the raw literal.
"""

# Prepended to corpus/document/labelset/fieldset titles created by a fork.
# Always added unconditionally — stacking across generations (``[FORK] [FORK] X``)
# is the historical contract used by snapshot comparisons.
FORK_TITLE_PREFIX = "[FORK] "

# If the walls around the source cannot be copied to a fork that people can already see,
# the wait before the next try, which doubles each time up to ten minutes, and how often.
FORK_WALLS_RETRY_SECONDS = 30
FORK_WALLS_MAX_RETRIES = 6
