import re
from datetime import UTC, date, datetime, timedelta

from django.core.management.base import BaseCommand
from django.db import connections

from bses.db_router import get_configured_shard_aliases

PARTITION_NAME_RE = re.compile(r"^stories_story_(\d{4})_(\d{2})_(\d{2})$")


def _partition_name_for_day(day: date) -> str:
    return f"stories_story_{day.strftime('%Y_%m_%d')}"


def create_daily_partitions(
    alias: str, days_ahead: int = 3, today: date | None = None
) -> list[str]:
    """Create daily RANGE partitions for today through today + days_ahead on alias."""
    base_day = today or datetime.now(UTC).date()
    created: list[str] = []
    with connections[alias].cursor() as cursor:
        for offset in range(0, days_ahead + 1):
            day = base_day + timedelta(days=offset)
            next_day = day + timedelta(days=1)
            name = _partition_name_for_day(day)
            cursor.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {name}
                PARTITION OF stories_story
                FOR VALUES FROM ('{day.isoformat()} 00:00:00+00')
                TO ('{next_day.isoformat()} 00:00:00+00');
                """
            )
            created.append(name)
    return created


def drop_expired_partitions(
    alias: str,
    retain_days: int = 2,
    today: date | None = None,
    dry_run: bool = False,
) -> list[str]:
    """Drop daily stories_story partitions strictly older than today - retain_days."""
    cutoff_day = (today or datetime.now(UTC).date()) - timedelta(days=retain_days)
    dropped: list[str] = []
    with connections[alias].cursor() as cursor:
        cursor.execute(
            """
            SELECT c.relname
            FROM pg_inherits i
            JOIN pg_class p ON p.oid = i.inhparent
            JOIN pg_class c ON c.oid = i.inhrelid
            WHERE p.relname = 'stories_story'
            ORDER BY c.relname;
            """
        )
        for (relname,) in cursor.fetchall():
            match = PARTITION_NAME_RE.match(relname)
            if not match:
                continue
            part_day = date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
            if part_day < cutoff_day:
                if not dry_run:
                    cursor.execute(f"DROP TABLE IF EXISTS {relname};")
                dropped.append(relname)
    return dropped


class Command(BaseCommand):
    """Pre-create upcoming daily Story partitions and drop expired ones."""

    help = "Manage daily PostgreSQL RANGE partitions for stories_story"

    def add_arguments(self, parser) -> None:
        parser.add_argument("--days-ahead", type=int, default=3, help="Future days to pre-create")
        parser.add_argument(
            "--retain-days",
            type=int,
            default=2,
            help="Days of past daily partitions to retain before DROP",
        )
        parser.add_argument(
            "--database",
            type=str,
            default="",
            help="Specific DB alias (defaults to all shard primaries or 'default')",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report expired partitions without dropping them",
        )

    def handle(self, *args, **options) -> None:
        target = options["database"].strip()
        aliases = [target] if target else get_configured_shard_aliases() or ["default"]

        for alias in aliases:
            created = create_daily_partitions(alias, days_ahead=max(0, options["days_ahead"]))
            dropped = drop_expired_partitions(
                alias,
                retain_days=max(1, options["retain_days"]),
                dry_run=options["dry_run"],
            )
            action = "Would drop" if options["dry_run"] else "Dropped"
            self.stdout.write(
                f"[{alias}] Ensured {len(created)} partitions; {action} {len(dropped)}: {dropped}"
            )
