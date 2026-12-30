"""What each new connection to PostgreSQL is told."""

from typing import Any

from django.db.backends.signals import connection_created
from django.dispatch import receiver

from opencontractserver.shared.db_portability import POSTGRESQL


@receiver(connection_created)
def compile_no_queries(connection: Any, **kwargs: Any) -> None:
    """Switch JIT off. The permission filters are large but cheap queries, and compiling
    them takes far longer than running them: seconds, where the answer takes milliseconds.

    ``compose/postgres/shared.conf`` says the same to the server. A managed database has
    no such file, and JIT is on by default.
    """
    if connection.vendor == POSTGRESQL:
        with connection.connection.cursor() as cursor:
            cursor.execute("SET jit = off")
