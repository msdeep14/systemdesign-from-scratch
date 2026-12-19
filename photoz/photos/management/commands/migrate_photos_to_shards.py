import time
from collections import defaultdict

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from bses.db_router import (
    get_logical_shard_for_key,
    get_shard_alias_for_key,
    has_shards_configured,
)
from bses.id_generator import is_legacy_id
from photos.models import Comment, Like, Photo, PhotoTag
from photos.services import set_legacy_photo_shard


class Command(BaseCommand):
    """Copy Photo, Like, Comment, and PhotoTag rows from default to physical shards."""

    help = "Throttled migration of photos domain tables from default DB to physical shards"

    def add_arguments(self, parser) -> None:
        parser.add_argument("--batch-size", type=int, default=5000, help="Photos per batch")
        parser.add_argument("--sleep-ms", type=int, default=50, help="Pause in ms between batches")
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Count target shard assignments without writing rows",
        )

    def handle(self, *args, **options) -> None:
        if not has_shards_configured():
            raise CommandError("DB_SHARD_HOSTS is empty; configure physical shards first.")

        batch_size = max(1, options["batch_size"])
        sleep_s = max(0, options["sleep_ms"]) / 1000.0
        dry_run = options["dry_run"]

        last_id = -1
        total_photos = 0
        shard_counts: dict[str, int] = defaultdict(int)

        while True:
            photos = list(
                Photo.objects.using("default").filter(id__gt=last_id).order_by("id")[:batch_size]
            )
            if not photos:
                break

            last_id = photos[-1].id
            grouped: dict[str, list[Photo]] = defaultdict(list)
            for photo in photos:
                alias = get_shard_alias_for_key(photo.user_id, for_write=True)
                grouped[alias].append(photo)
                shard_counts[alias] += 1

            if not dry_run:
                self._copy_batch(grouped)

            total_photos += len(photos)
            if sleep_s > 0:
                time.sleep(sleep_s)

        mode = "Dry-run" if dry_run else "Migrated"
        self.stdout.write(f"{mode} {total_photos} photos: {dict(sorted(shard_counts.items()))}")

    def _copy_batch(self, grouped: dict[str, list[Photo]]) -> None:
        for alias, shard_photos in grouped.items():
            photo_ids = [p.id for p in shard_photos]
            likes = list(Like.objects.using("default").filter(photo_id__in=photo_ids))
            comments = list(Comment.objects.using("default").filter(photo_id__in=photo_ids))
            tags = list(PhotoTag.objects.using("default").filter(photo_id__in=photo_ids))

            with transaction.atomic(using=alias):
                Photo.objects.using(alias).bulk_create(shard_photos, ignore_conflicts=True)
                if likes:
                    Like.objects.using(alias).bulk_create(likes, ignore_conflicts=True)
                if comments:
                    Comment.objects.using(alias).bulk_create(comments, ignore_conflicts=True)
                if tags:
                    PhotoTag.objects.using(alias).bulk_create(tags, ignore_conflicts=True)

            for photo in shard_photos:
                if is_legacy_id(photo.id):
                    set_legacy_photo_shard(photo.id, get_logical_shard_for_key(photo.user_id))
