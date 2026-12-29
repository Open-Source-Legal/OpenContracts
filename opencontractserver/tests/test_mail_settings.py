"""Who gets mail about errors, and through which server, comes from the environment."""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from django.test import SimpleTestCase

ROOT_DIR = Path(__file__).resolve().parents[2]
NAMES = (
    "ADMINS",
    "MANAGERS",
    "EMAIL_HOST",
    "EMAIL_PORT",
    "EMAIL_HOST_USER",
    "EMAIL_HOST_PASSWORD",
    "EMAIL_USE_TLS",
    "EMAIL_USE_SSL",
    "EMAIL_TIMEOUT",
)


class MailSettingsTests(SimpleTestCase):
    def load(self, **variables: str) -> subprocess.CompletedProcess[str]:
        """Settings are read once, so each case takes a process of its own."""
        inherited = {
            name: value
            for name, value in os.environ.items()
            if not name.startswith(("DJANGO_EMAIL_", "DJANGO_ADMINS"))
        }
        program = (
            "import json; from config.settings import base; "
            f"print(json.dumps({{n: getattr(base, n) for n in {NAMES!r}}}))"
        )
        return subprocess.run(
            [sys.executable, "-c", program],
            cwd=ROOT_DIR,
            env={**inherited, "DJANGO_READ_DOT_ENV_FILE": "False", **variables},
            capture_output=True,
            text=True,
            timeout=60,
        )

    def settings_of(self, **variables: str) -> dict[str, Any]:
        done = self.load(**variables)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout.splitlines()[-1])

    def test_the_defaults(self):
        admins = [["JSv4", "support@opensource.legal"]]
        self.assertEqual(
            self.settings_of(),
            {
                "ADMINS": admins,
                "MANAGERS": admins,
                "EMAIL_HOST": "localhost",
                "EMAIL_PORT": 25,
                "EMAIL_HOST_USER": "",
                "EMAIL_HOST_PASSWORD": "",
                "EMAIL_USE_TLS": False,
                "EMAIL_USE_SSL": False,
                "EMAIL_TIMEOUT": 5,
            },
        )

    def test_a_server_and_several_administrators(self):
        admins = [["Ops, Team", "ops@example.com"], ["", "dev@example.com"]]
        self.assertEqual(
            self.settings_of(
                DJANGO_ADMINS='"Ops, Team" <ops@example.com>, dev@example.com,',
                DJANGO_EMAIL_HOST="smtp.example.com",
                DJANGO_EMAIL_PORT="587",
                DJANGO_EMAIL_HOST_USER="mailer",
                DJANGO_EMAIL_HOST_PASSWORD="$3cret$#",
                DJANGO_EMAIL_USE_TLS="true",
                DJANGO_EMAIL_USE_SSL="false",
                DJANGO_EMAIL_TIMEOUT="20",
            ),
            {
                "ADMINS": admins,
                "MANAGERS": admins,
                "EMAIL_HOST": "smtp.example.com",
                "EMAIL_PORT": 587,
                "EMAIL_HOST_USER": "mailer",
                "EMAIL_HOST_PASSWORD": "$3cret$#",
                "EMAIL_USE_TLS": True,
                "EMAIL_USE_SSL": False,
                "EMAIL_TIMEOUT": 20,
            },
        )

    def test_nobody(self):
        self.assertEqual(self.settings_of(DJANGO_ADMINS=" ")["ADMINS"], [])

    def test_a_mistake_is_reported_at_the_start(self):
        for value in (
            "ops",
            "ops@example.com, Dev Team",
            "ops@example.com, bad@@example.com",
        ):
            with self.subTest(value):
                done = self.load(DJANGO_ADMINS=value)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("DJANGO_ADMINS", done.stderr)
