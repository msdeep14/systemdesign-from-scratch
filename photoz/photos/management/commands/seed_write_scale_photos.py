import random
import time
from collections import defaultdict

from django.conf import settings
from django.contrib.auth.models import User
from django.core.management.base import BaseCommand

from bses.db_router import (
    generate_entity_id_for_key,
    generate_random_entity_id,
    get_active_shard_aliases,
    get_shard_alias_for_entity,
    get_shard_alias_for_key,
    has_shards_configured,
)
from photos.models import Photo

CAPTION_WORDS = [
    "sunset",
    "mountain",
    "ocean",
    "travel",
    "street",
    "architecture",
    "portrait",
    "coffee",
    "forest",
    "skyline",
    "minimal",
    "summer",
    "night",
    "nature",
    "landscape",
    "golden",
    "shadow",
    "reflection",
    "bridge",
    "river",
]


def build_seed_caption(index: int, rng: random.Random) -> str:
    """Build a multi-word hashtag caption without '@' mentions."""
    words = rng.sample(CAPTION_WORDS, 8)
    tags = " ".join(f"#{word}" for word in words[:4])
    return f"Scale test photo {index} {' '.join(words)} {tags}"


def _use_sharded_seed() -> bool:
    return (
        has_shards_configured()
        and getattr(settings, "SHARDING_WRITE_PRIMARY", "default") == "shards"
    )


class Command(BaseCommand):
    """Seed Photo rows with Snowflake IDs across configured shards."""

    help = "Seed Photo rows with multi-word captions to grow table and GIN index size"

    def add_arguments(self, parser) -> None:
        parser.add_argument("--users", type=int, default=100, help="Number of seed users")
        parser.add_argument("--photos", type=int, default=500_000, help="Target seeded Photo count")
        parser.add_argument(
            "--batch-size", type=int, default=1000, help="Rows per bulk_create batch"
        )

    def handle(self, *args, **options) -> None:
        sharded = _use_sharded_seed()
        aliases = get_active_shard_aliases(for_write=True) if sharded else ["default"]
        users = self._ensure_seed_users(options["users"], aliases, sharded)
        existing = sum(
            Photo.objects.using(alias).filter(image__startswith="photos/seed/").count()
            for alias in aliases
        )
        needed = options["photos"] - existing
        if needed <= 0:
            self.stdout.write(
                f"Already have {existing} seeded photos (target {options['photos']})."
            )
            return

        rng = random.Random(42)
        self.stdout.write(
            f"Seeding {needed} photos across {len(users)} users ({len(aliases)} DB alias(es))..."
        )
        shard_counts: dict[str, int] = defaultdict(int)
        created = 0
        while created < needed:
            batch = self._seed_batch(
                users,
                existing + created,
                min(options["batch_size"], needed - created),
                rng=rng,
                sharded=sharded,
            )
            for alias, count in batch.items():
                shard_counts[alias] += count
                created += count
            if created % 50_000 == 0 or created == needed:
                self.stdout.write(f"Seeded {existing + created}/{options['photos']} photos...")
            time.sleep(0.02)

        self.stdout.write(
            self.style.SUCCESS(
                f"Seeded {created} photos "
                f"({', '.join(f'{k}={v}' for k, v in sorted(shard_counts.items()))})."
            )
        )

    def _seed_batch(
        self,
        users: list[User],
        start_seq: int,
        chunk: int,
        *,
        rng: random.Random,
        sharded: bool,
    ) -> dict[str, int]:
        by_alias: dict[str, list[Photo]] = defaultdict(list)
        for offset in range(chunk):
            seq = start_seq + offset
            row_user = users[seq % len(users)]
            alias = get_shard_alias_for_key(row_user.id, for_write=True) if sharded else "default"
            by_alias[alias].append(
                Photo(
                    id=generate_entity_id_for_key(row_user.id),
                    user_id=row_user.id,
                    image=f"photos/seed/seed_{seq}.jpg",
                    caption=build_seed_caption(seq, rng),
                )
            )
        counts: dict[str, int] = {}
        for alias, rows in by_alias.items():
            Photo.objects.using(alias).bulk_create(rows)
            counts[alias] = len(rows)
        return counts

    def _ensure_seed_users(self, count: int, aliases: list[str], sharded: bool) -> list[User]:
        existing: dict[str, User] = {}
        for alias in aliases:
            for user in User.objects.using(alias).filter(username__startswith="write_seed_"):
                existing[user.username] = user

        missing_names = [
            f"write_seed_{i}" for i in range(count) if f"write_seed_{i}" not in existing
        ]
        if missing_names:
            by_alias: dict[str, list[User]] = defaultdict(list)
            for name in missing_names:
                uid = generate_random_entity_id() if sharded else None
                alias = get_shard_alias_for_entity(uid, for_write=True) if sharded else "default"
                kwargs = {"id": uid, "username": name} if uid is not None else {"username": name}
                by_alias[alias].append(User(**kwargs))
            for alias, rows in by_alias.items():
                User.objects.using(alias).bulk_create(rows, ignore_conflicts=True)
                for user in User.objects.using(alias).filter(
                    username__in=[row.username for row in rows]
                ):
                    existing[user.username] = user

        return [existing[f"write_seed_{i}"] for i in range(count)]
