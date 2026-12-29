"""Nobody changes or deletes an entry of the audit trail by accident or in a script.

``AuditEvent.save`` refuses to change one, but a queryset asks nobody. What a deleted
person, group, wall or content type leaves behind may still lose its link to them: the
names in the entry stay. ``manage.py prune_audit_trail`` turns the guard off for its own
transaction (``constants/permissioning.py::AUDIT_MAINTENANCE``).
"""

from django.db import migrations

from opencontractserver.shared.db_portability import PostgresRunSQL

LINKS = ("actor_id", "user_id", "group_id", "wall_id", "content_type_id")
NAMES = ", ".join(f"'{link}'" for link in LINKS)
ONLY_LOSES_LINKS = " AND ".join(
    f"(NEW.{link} IS NULL OR NEW.{link} IS NOT DISTINCT FROM OLD.{link})"
    for link in LINKS
)


class Migration(migrations.Migration):
    dependencies = [
        ("users", "0034_installation_telemetry_ip_salt"),
        ("walls", "0002_import_guardian_permissions"),
    ]

    operations = [
        PostgresRunSQL(
            f"""
            CREATE FUNCTION opencontracts_audit_append_only() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                IF current_setting('opencontracts.audit_maintenance', true) = 'on' THEN
                    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
                    RETURN NEW;
                END IF;
                IF TG_OP = 'UPDATE' THEN
                    IF to_jsonb(NEW) - ARRAY[{NAMES}] = to_jsonb(OLD) - ARRAY[{NAMES}]
                        AND {ONLY_LOSES_LINKS}
                    THEN RETURN NEW; END IF;
                END IF;
                RAISE EXCEPTION 'The audit trail is append-only.'
                    USING ERRCODE = 'insufficient_privilege',
                    HINT = 'manage.py prune_audit_trail deletes old entries.';
            END $$;
            CREATE TRIGGER opencontracts_audit_append_only
                BEFORE UPDATE OR DELETE ON walls_auditevent
                FOR EACH ROW EXECUTE FUNCTION opencontracts_audit_append_only();
            """,
            """
            DROP TRIGGER opencontracts_audit_append_only ON walls_auditevent;
            DROP FUNCTION opencontracts_audit_append_only();
            """,
        ),
    ]
