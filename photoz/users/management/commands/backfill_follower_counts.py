from collections import defaultdict

from django.core.management.base import BaseCommand
from django.db.models import Count

from bses.db_router import get_active_shard_aliases, get_default_db_alias, has_shards_configured
from users.models import Follow, FollowByFollowing, UserProfile
from users.services import get_follow_reverse_shard_alias

BATCH_SIZE = 5000


class Command(BaseCommand):
    help = "Backfill UserProfile.follower_count from FollowByFollowing across shards"

    def handle(self, *args, **kwargs) -> None:
        self.stdout.write("Backfilling follower counts...")
        total = 0
        for alias in get_active_shard_aliases(for_write=True):
            last_id = 0
            while True:
                batch = list(
                    UserProfile.objects.using(alias)
                    .only("id", "user_id", "follower_count")
                    .filter(id__gt=last_id)
                    .order_by("id")[:BATCH_SIZE]
                )
                if not batch:
                    break
                total += self._update_batch(alias, batch)
                last_id = batch[-1].id

        self.stdout.write(self.style.SUCCESS(f"Updated {total} UserProfile rows."))

    def _fetch_counts(self, user_ids: list[int]) -> dict[int, int]:
        by_rev_alias: dict[str, list[int]] = defaultdict(list)
        for uid in user_ids:
            by_rev_alias[get_follow_reverse_shard_alias(uid, for_write=False)].append(uid)

        counts: dict[int, int] = {}
        for rev_alias, chunk in by_rev_alias.items():
            rows = (
                FollowByFollowing.objects.using(rev_alias)
                .filter(following_id__in=chunk)
                .values("following_id")
                .annotate(computed_count=Count("id"))
            )
            for row in rows:
                counts[row["following_id"]] = row["computed_count"]

        if not has_shards_configured():
            missing = [uid for uid in user_ids if uid not in counts]
            if missing:
                legacy_rows = (
                    Follow.objects.using(get_default_db_alias(for_write=False))
                    .filter(following_id__in=missing)
                    .values("following_id")
                    .annotate(computed_count=Count("id"))
                )
                for row in legacy_rows:
                    counts[row["following_id"]] = row["computed_count"]
        return counts

    def _update_batch(self, alias: str, profiles: list[UserProfile]) -> int:
        counts = self._fetch_counts([p.user_id for p in profiles])
        for profile in profiles:
            profile.follower_count = counts.get(profile.user_id, 0)
        UserProfile.objects.using(alias).bulk_update(profiles, ["follower_count"])
        return len(profiles)
