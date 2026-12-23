"""What access checks remember for the rest of one request.

Every memo lives in one attribute of the request, so there is one place to look
at and to clear. A memo must not outlive the request: rights can change.
"""

from typing import Any

_ATTRIBUTE = "_access_memos"


def request_memo(request: Any, name: str) -> dict[Any, Any]:
    """The memo called ``name``, shared by all users of ``request``.

    Keep the user in the key. Without a request the memo is empty and thrown away.
    """
    if request is None:
        return {}
    memos = getattr(request, _ATTRIBUTE, None)
    if not isinstance(memos, dict):
        memos = {}
        try:
            setattr(request, _ATTRIBUTE, memos)
        except AttributeError:  # An object that cannot carry attributes.
            return {}
    return memos.setdefault(name, {})
