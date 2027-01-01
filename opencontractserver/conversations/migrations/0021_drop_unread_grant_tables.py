"""Drop the grant tables of reputations, moderators and moderation actions.

No access rule reads them, and nothing has been written there since 4.0.0.

Reversing makes the tables again, empty. Release 4.0.0 needs them: without them it can
delete neither such a row nor a user. See "Rolling back" in
``docs/permissioning/django_walls.md``.
"""

from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [("conversations", "0020_conversation_closed_to_creator")]

    operations = [
        migrations.DeleteModel(name="UserReputationUserObjectPermission"),
        migrations.DeleteModel(name="UserReputationGroupObjectPermission"),
        migrations.DeleteModel(name="CorpusModeratorUserObjectPermission"),
        migrations.DeleteModel(name="CorpusModeratorGroupObjectPermission"),
        migrations.DeleteModel(name="ModerationActionUserObjectPermission"),
        migrations.DeleteModel(name="ModerationActionGroupObjectPermission"),
    ]
