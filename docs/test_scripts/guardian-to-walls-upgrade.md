# Test: Upgrading a django-guardian install to Django Walls

## Purpose
A database made by the last guardian release upgrades with `migrate` alone, can
be rolled back and upgraded again, and can then lose the guardian tables. The
automated version, on tables made by hand, is
`opencontractserver/tests/permissioning/test_guardian_upgrade.py`.

## Prerequisites
- PostgreSQL with pgvector, and an empty database that `$DATABASE_URL` points at.
- Two checkouts with their requirements installed: `old/` at `5c94c05` (the last
  commit on guardian, plus `pip install django-guardian==3.5.3`) and `new/`.

## Steps
1. Build the old install and give it data:
   ```bash
   cd old && python manage.py migrate && python manage.py shell -c "
   import importlib
   from django.apps import apps
   from django.contrib.auth import get_user_model
   from guardian.shortcuts import assign_perm
   from opencontractserver.annotations.models import AnnotationLabel
   from opencontractserver.corpuses.models import Corpus
   User = get_user_model()
   alice, bob = (User.objects.create_user(n, password='pw') for n in ('alice', 'bob'))
   Corpus.objects.create(title='Legacy', creator=alice)
   label = AnnotationLabel.objects.create(text='Term', creator=alice)
   assign_perm('annotations.read_annotationlabel', bob, label)
   # What this migration did on a database that already had corpuses.
   importlib.import_module(
       'opencontractserver.corpuses.migrations.0028_fix_grant_permission_to_corpus_creators'
   ).grant_permission_to_creators(apps, None)"
   ```
2. Upgrade:
   ```bash
   cd ../new && python manage.py migrate
   ```
3. Check that nothing blocks a delete, and that the owner has the grant and an
   entry for it in the audit trail:
   ```bash
   python manage.py shell -c "
   from django.contrib.auth import get_user_model
   from django.db import connection, transaction
   from walls.models import AuditEvent
   from opencontractserver.corpuses.models import CorpusUserObjectPermission
   print(CorpusUserObjectPermission.objects.filter(
       content_object__title='Legacy').values_list('user__username', 'permission__codename'))
   print(AuditEvent.objects.values_list('action', 'principal_repr', 'permission'))
   with transaction.atomic():
       get_user_model().objects.get(username='bob').delete()
       connection.check_constraints()
       transaction.set_rollback(True)
   print('bob can be deleted')"
   ```
4. Run the `migrate` commands under "To 4.0.0" in
   [`django_walls.md`](../permissioning/django_walls.md#to-400), which bring back tables
   that the old code needs. Then roll back, and delete with the old code (undo it, as in
   step 3):
   ```bash
   python manage.py migrate walls zero
   ```
5. Upgrade again, repeat step 3, then remove the guardian tables and repeat it
   once more:
   ```bash
   python manage.py migrate
   python manage.py walls_drop_guardian_tables --yes
   ```

## Expected Results
- Step 3 prints `('alice', 'permission_corpus')` and `bob can be deleted` every
  time, and `('grant', 'alice', 'permission_corpus')` the first time only. Step 4
  deletes the audit trail but not alice's grant, so step 5 has none to record.
  Without `corpuses.0064` the delete fails with an `IntegrityError` that
  names `guardian_userobjectpermission`.
- After step 4 the guardian tables' foreign keys are the same as before step 2
  (`SELECT conname, confdeltype FROM pg_constraint WHERE conrelid::regclass::text
  LIKE 'guardian%'`), and the old code can delete `bob`.
- With 200,000 misfiled owner grants, `corpuses.0064` took 27 seconds, or 11 with
  `WALLS_AUDIT_GRANTS=false`.

## Cleanup
Drop the database and the `old/` checkout.
