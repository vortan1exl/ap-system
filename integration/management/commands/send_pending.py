"""Management command ``send_pending``: retry pending deliveries to the mock IS.

Run:
    .\\.venv\\Scripts\\python.exe manage.py send_pending
    .\\.venv\\Scripts\\python.exe manage.py send_pending --due-only
    .\\.venv\\Scripts\\python.exe manage.py send_pending --work <uuid>

Without ``--due-only`` every ``pending`` Delivery is attempted immediately
(regardless of its scheduled ``next_attempt``), which is what the demo needs
after the mock server is started again: pending -> delivered. The Decision is
never modified. The command exits 0 even if the mock is still down (those
deliveries simply remain pending); use the printed summary.
"""
from django.core.management.base import BaseCommand, CommandError

from integration import services as integration_services


class Command(BaseCommand):
    help = (
        "Повторно отправляет ожидающие доставки решений в тестовую ИС "
        "(mock university IS). Ожидающие доставки: pending."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--due-only",
            action="store_true",
            dest="due_only",
            help="Отправлять только доставки, у которых наступило next_attempt.",
        )
        parser.add_argument(
            "--work",
            dest="work_id",
            default="",
            help="Ограничиться одной работой (UUID).",
        )
        parser.add_argument(
            "--quiet",
            action="store_true",
            help="Не печатать подробности по каждой доставке.",
        )

    def handle(self, *args, **options):
        work_id = (options.get("work_id") or "").strip()
        if work_id:
            try:
                import uuid

                uuid.UUID(str(work_id))
            except (ValueError, TypeError):
                raise CommandError(f"Некорректный UUID работы: {work_id!r}")

        summary = integration_services.send_pending_deliveries(
            due_only=bool(options.get("due_only")),
            work_id=work_id or None,
        )
        url = integration_services.get_mock_is_url()
        self.stdout.write(f"send_pending: МОК {url}")
        if not options.get("quiet"):
            for detail in summary["details"]:
                http = detail["last_http"] if detail["last_http"] is not None else "—"
                self.stdout.write(
                    f"  - {detail['work_id']} rev {detail['revision']}: "
                    f"{detail['state_display']} (HTTP {http}, попыток {detail['attempts']})"
                )
        self.stdout.write(
            "ИТОГО: "
            f"проверено={summary['checked']}, передано={summary['delivered']}, "
            f"ожидает={summary['pending']}, ошибок={summary['failed']}"
        )
        if summary["pending"]:
            self.stdout.write(
                self.style.WARNING(
                    "Часть доставок осталась в ожидании: проверьте доступность "
                    f"{url} и повторите команду (или запустите integration/mock_server.py)."
                )
            )
        elif summary["checked"]:
            self.stdout.write(self.style.SUCCESS("Все ожидающие доставки переданы."))
        else:
            self.stdout.write("Ожидающих доставок нет.")
