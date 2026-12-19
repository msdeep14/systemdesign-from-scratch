import random
import time

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand

from bses.db_router import generate_entity_id_for_key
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


class Command(BaseCommand):
    """Seed Photo rows with multi-word captions to grow table and GIN index size."""

    help = "Seed Photo rows with multi-word captions to grow table and GIN index size"

    def add_arguments(self, parser) -> None:
        parser.add_argument("--users", type=int, default=100, help="Number of seed users")
        parser.add_argument("--photos", type=int, default=500_000, help="Target seeded Photo count")
        parser.add_argument(
            "--batch-size", type=int, default=1000, help="Rows per bulk_create batch"
        )

    def handle(self, *args, **options) -> None:
        user_count = options["users"]
        target_photos = options["photos"]
        batch_size = options["batch_size"]

        users = self._ensure_seed_users(user_count)
        existing = Photo.objects.using("default").filter(image__startswith="photos/seed/").count()
        needed = target_photos - existing
        if needed <= 0:
            self.stdout.write(f"Already have {existing} seeded photos (target {target_photos}).")
            return

        rng = random.Random(42)
        self.stdout.write(f"Seeding {needed} photos across {len(users)} users...")
        created = 0
        while created < needed:
            chunk = min(batch_size, needed - created)
            rows = []
            for i in range(chunk):
                row_user = users[(existing + created + i) % len(users)]
                rows.append(
                    Photo(
                        id=generate_entity_id_for_key(row_user.id),
                        user=row_user,
                        image=f"photos/seed/seed_{existing + created + i}.jpg",
                        caption=build_seed_caption(existing + created + i, rng),
                    )
                )
            Photo.objects.using("default").bulk_create(rows)
            created += chunk
            if created % 50_000 == 0 or created == needed:
                self.stdout.write(f"Seeded {existing + created}/{target_photos} photos...")
            time.sleep(0.02)

        self.stdout.write(self.style.SUCCESS(f"Seeded {created} photos."))

    def _ensure_seed_users(self, count: int) -> list[User]:
        existing = {
            u.username: u
            for u in User.objects.using("default").filter(username__startswith="write_seed_")
        }
        missing_names = [
            f"write_seed_{i}" for i in range(count) if f"write_seed_{i}" not in existing
        ]
        if missing_names:
            User.objects.using("default").bulk_create(
                [User(username=name) for name in missing_names],
                ignore_conflicts=True,
            )
            users_map = {
                u.username: u
                for u in User.objects.using("default").filter(username__in=missing_names)
            }
            existing.update(users_map)
        return [existing[f"write_seed_{i}"] for i in range(count)]
