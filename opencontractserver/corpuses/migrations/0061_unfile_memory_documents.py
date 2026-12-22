"""Take each corpus's shared memory out of its list of documents.

Shared memory used to be imported as an ordinary corpus document. People now
read and edit it in the Memory tab, so it stays linked as
``Corpus.memory_document`` and only its ``DocumentPath`` rows go. No text is
changed or removed.

It also stops being public in its own right: a corpus made private finds the
documents to make private by their paths. Whoever can read the corpus still
reads its memory (``CorpusMemoryService``).
"""

from django.db import migrations


def unfile_memory_documents(apps, schema_editor):
    alias = schema_editor.connection.alias
    memories = apps.get_model("corpuses", "Corpus")._base_manager.using(alias)
    memory_ids = list(
        memories.filter(memory_document__isnull=False).values_list(
            "memory_document_id", flat=True
        )
    )

    # Deleting a path deletes the later paths that grew from it. If someone
    # uploaded their own file over the memory, the current path is their file's,
    # so only a memory that is still current itself is taken out.
    paths = apps.get_model("documents", "DocumentPath")._base_manager.using(alias)
    filed_ids = list(
        paths.filter(document_id__in=memory_ids, is_current=True).values_list(
            "document_id", flat=True
        )
    )
    paths.filter(document_id__in=filed_ids).delete()

    documents = apps.get_model("documents", "Document")._base_manager.using(alias)
    documents.filter(pk__in=memory_ids, is_public=True).update(is_public=False)


class Migration(migrations.Migration):
    dependencies = [
        ("corpuses", "0060_corpus_default_agent"),
        ("documents", "0047_one_corpus_per_document"),
    ]
    operations = [
        migrations.RunPython(unfile_memory_documents, migrations.RunPython.noop)
    ]
