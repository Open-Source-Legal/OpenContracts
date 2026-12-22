"""The compose files, Traefik routes and Postgres settings must agree."""

import re
from pathlib import Path

import yaml
from django.conf import settings
from django.db import connection
from django.test import SimpleTestCase, TestCase

ROOT = Path(settings.ROOT_DIR)
TRAEFIK = ROOT / "compose/production/traefik"

# ASGI only: WebSockets, and MCP's streaming transports.
DAPHNE_PATHS = ("/ws/agent-chat/", "/ws/notification-updates/", "/mcp", "/sse")
GUNICORN_PATHS = ("/graphql/", "/admin/login/", "/robots.txt", "/.well-known/mcp.json")


def _matches(rule: str, path: str) -> bool:
    """Evaluate the subset of Traefik's rule syntax that these files use."""
    expression = re.sub(r"Host\(`[^`]*`\)", "True", rule)
    expression = re.sub(
        r"PathPrefix\(`([^`]*)`\)", lambda m: str(path.startswith(m[1])), expression
    )
    expression = re.sub(r"Path\(`([^`]*)`\)", lambda m: str(path == m[1]), expression)
    for operator, word in (("&&", " and "), ("||", " or "), ("!", " not ")):
        expression = expression.replace(operator, word)
    words = set(re.findall(r"\w+", expression))
    assert words <= {"True", "False", "and", "or", "not"}, expression
    return bool(eval(expression, {"__builtins__": {}}))  # noqa: S307


class RoutingTests(SimpleTestCase):
    def _backend(self, http: dict, path: str) -> str:
        """The service of the matching router with the highest priority."""
        routers = [
            router
            for router in http["routers"].values()
            if "flower" not in router["entryPoints"] and _matches(router["rule"], path)
        ]
        self.assertTrue(routers, path)
        return max(routers, key=lambda router: router["priority"])["service"]

    def test_each_path_reaches_the_server_that_can_handle_it(self):
        for name in ("traefik.yml", "traefik-ci.yml"):
            http = yaml.safe_load((TRAEFIK / name).read_text())["http"]
            expected = {
                **dict.fromkeys(DAPHNE_PATHS, "django"),
                **dict.fromkeys(GUNICORN_PATHS, "django-web"),
                "/": "frontend",
                "/corpuses": "frontend",
            }
            if name == "traefik.yml":
                expected["/api/health/"] = "django-web"
            for path, service in expected.items():
                with self.subTest(config=name, path=path):
                    self.assertEqual(self._backend(http, path), service)

    def test_routed_services_exist_and_run_the_right_server(self):
        services = yaml.safe_load((ROOT / "production.yml").read_text())["services"]
        for name in ("traefik.yml", "traefik-ci.yml"):
            http = yaml.safe_load((TRAEFIK / name).read_text())["http"]
            for service in ("django", "django-web"):
                (server,) = http["services"][service]["loadBalancer"]["servers"]
                self.assertEqual(server["url"], f"http://{service}:5000")
                self.assertIn(service, services["traefik"]["depends_on"])

        self.assertIn("daphne", services["django"]["command"])
        self.assertEqual(services["django-web"]["command"], "/start-web")
        self.assertEqual(services["django-web"]["image"], services["django"]["image"])


class PostgresSettingsTests(TestCase):
    def test_jit_is_off(self):
        with connection.cursor() as cursor:
            cursor.execute("SHOW jit")
            self.assertEqual(
                cursor.fetchone(),
                ("off",),
                "compose/postgres/shared.conf is baked into the image; rebuild it"
                " with: docker compose -f test.yml build postgres",
            )
