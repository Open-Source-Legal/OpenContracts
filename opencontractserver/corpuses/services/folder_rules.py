"""Which folders of a corpus somebody sees and changes, and where they are.

``FolderCRUDService`` has these questions. They are in a file of their own because the
trash, the imports and the exports ask them too.
"""

from __future__ import annotations

from opencontractserver.corpuses.models import CorpusFolder
from opencontractserver.shared.db_utils import without_tree_walk
from opencontractserver.shared.services.authorization.ethical_walls import (
    fence,
    walled,
    walled_rows,
)
from opencontractserver.shared.services.base import BaseService


class FolderRules(BaseService):
    """See the module."""

    @classmethod
    def can_access_folder(cls, user, folder, action):
        """The corpus decides about its folders, and a refusal names it. A wall can be around
        a folder alone."""
        if cls.require_permission(folder.corpus, user, action):
            return False
        if walled(user, folder, action):
            cls.refused(user, folder, action)
            return False
        return True

    @classmethod
    def folder_that_has_to_stay(cls, user, folders, action):
        """One of ``folders`` that a wall or a legal hold keeps from going or moving along with
        others, or ``None``. For whoever may do ``action`` to the corpus."""
        held = walled_rows(CorpusFolder, user, action)
        if held.query.is_empty():
            return None
        folder = held.filter(pk__in=list(folders.values_list("pk", flat=True))).first()
        if folder is not None:
            cls.refused(user, folder, action)
        return folder

    @staticmethod
    def folders_in(user, corpus_id):
        """The folders that ``user`` can read, in a corpus that they can read.

        ``corpus_id`` is one ID or a set of them, as in ``active_paths``.
        """
        lookup = "corpus_id__in" if isinstance(corpus_id, set) else "corpus_id"
        return CorpusFolder.objects.filter(
            fence(CorpusFolder, user), **{lookup: corpus_id}
        )

    @staticmethod
    def folder_paths(folders):
        """The path of each of ``folders``, by ID, put together from their names.

        ``folders`` are those that somebody can read, as ``(ID, ID of the parent, name)``.
        A path starts below the nearest folder further up that is not one of them. If folders
        are in each other, it starts with one of these.
        """
        names = {pk: (parent_id, name) for pk, parent_id, name in folders}
        paths: dict[int, str] = {}
        for folder in names:
            todo: dict[int, None] = {}  # In this order, each of them once.
            while folder in names and folder not in paths and folder not in todo:
                todo[folder] = None
                folder = names[folder][0]
            path = paths.get(folder, "")
            for pk in reversed(todo):
                name = names[pk][1]
                paths[pk] = path = f"{path}/{name}" if path else name
        return paths

    @classmethod
    def folder_paths_in(cls, user, corpus_id):
        """``folder_paths`` of all folders that ``user`` can read there, in one query."""
        folders = without_tree_walk(cls.folders_in(user, corpus_id))
        return cls.folder_paths(folders.values_list("pk", "parent_id", "name"))
