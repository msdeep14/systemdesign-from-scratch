import time
import uuid
from collections import defaultdict

from django.conf import settings
from django.contrib.auth.models import User
from django.core.management.base import BaseCommand

from bses.db_router import (
    generate_random_entity_id,
    get_active_shard_aliases,
    get_shard_alias_for_entity,
    has_shards_configured,
)
from users.models import Follow, FollowByFollowing, UserProfile
from users.services import (
    get_follow_reverse_shard_alias,
    get_follow_shard_alias,
    get_user_shard_alias,
    reserve_username,
    resolve_user_id_by_username,
)


def _use_sharded_seed() -> bool:
    return (
        has_shards_configured()
        and getattr(settings, "SHARDING_WRITE_PRIMARY", "default") == "shards"
    )


class Command(BaseCommand):
    help = "Seed celebrity users and followers for Chapter 6/7 benchmarks"

    def handle(self, *args, **kwargs) -> None:
        """Execute the command to seed celebrity users and their followers."""
        self.stdout.write("Starting celebrity user seeding...")
        sharded = _use_sharded_seed()
        aliases = get_active_shard_aliases(for_write=True) if sharded else ["default"]

        celebs_data = [("celeb_500k", 500_000), ("celeb_1m", 1_000_000), ("celeb_2m", 2_000_000)]
        max_followers = max(count for _, count in celebs_data)

        celebs = self._create_celebrities(celebs_data, sharded)
        self._create_base_users(max_followers, len(celebs_data), aliases, sharded)
        base_user_ids = self._get_base_user_ids(celebs, max_followers, aliases)
        self._create_follows(celebs_data, celebs, base_user_ids)

        self.stdout.write(self.style.SUCCESS("Successfully seeded celebrity users and followers."))

    def _create_celebrities(
        self, celebs_data: list[tuple[str, int]], sharded: bool
    ) -> dict[str, User]:
        celebs = {}
        for username, _count in celebs_data:
            existing_id = resolve_user_id_by_username(username)
            if existing_id is not None:
                alias = get_user_shard_alias(existing_id, for_write=True)
                user = User.objects.using(alias).filter(id=existing_id).first()
                if user is not None:
                    celebs[username] = user
                    self.stdout.write(f"Celebrity {username} ready.")
                    continue

            new_id = generate_random_entity_id() if sharded else None
            alias = get_user_shard_alias(new_id, for_write=True) if new_id else "default"
            kwargs = {"username": username}
            if new_id is not None:
                kwargs["id"] = new_id
            user = User(**kwargs)
            user.set_password("password123")
            user.save(using=alias)
            if sharded:
                reserve_username(username, user.id)
            UserProfile.objects.using(alias).get_or_create(
                user_id=user.id,
                defaults={"username_display": username, "first_name": username},
            )
            celebs[username] = user
            self.stdout.write(f"Celebrity {username} ready on {alias}.")
        return celebs

    def _create_base_users(
        self, max_followers: int, num_celebs: int, aliases: list[str], sharded: bool
    ) -> None:
        self.stdout.write(f"Ensuring {max_followers} base users exist...")
        current_users_count = sum(User.objects.using(alias).count() for alias in aliases)
        needed_users = max_followers - current_users_count + num_celebs

        if needed_users <= 0:
            return

        self.stdout.write(f"Creating {needed_users} base users (this may take a few minutes)...")
        batch_size = 10000
        for i in range(0, needed_users, batch_size):
            chunk = min(batch_size, needed_users - i)
            by_alias: dict[str, list[User]] = defaultdict(list)
            for _ in range(chunk):
                uid = generate_random_entity_id() if sharded else None
                alias = get_shard_alias_for_entity(uid, for_write=True) if sharded else "default"
                kwargs = (
                    {"id": uid, "username": str(uuid.uuid4())}
                    if sharded
                    else {"username": str(uuid.uuid4())}
                )
                by_alias[alias].append(User(**kwargs))
            for alias, rows in by_alias.items():
                User.objects.using(alias).bulk_create(rows, ignore_conflicts=True)
            time.sleep(0.2)
            if (i + batch_size) % 100000 == 0:
                self.stdout.write(f"Created {i + batch_size} users...")

    def _get_base_user_ids(
        self, celebs: dict[str, User], max_followers: int, aliases: list[str]
    ) -> list[int]:
        self.stdout.write("Fetching base user IDs...")
        celeb_ids = [c.id for c in celebs.values()]
        user_ids: list[int] = []
        for alias in aliases:
            remaining = max_followers - len(user_ids)
            if remaining <= 0:
                break
            user_ids.extend(
                User.objects.using(alias)
                .exclude(id__in=celeb_ids)
                .values_list("id", flat=True)[:remaining]
            )
        return user_ids

    def _create_follows(
        self,
        celebs_data: list[tuple[str, int]],
        celebs: dict[str, User],
        base_user_ids: list[int],
    ) -> None:
        batch_size = 10000
        for username, follower_count in celebs_data:
            celeb_user = celebs[username]
            rev_alias = get_follow_reverse_shard_alias(celeb_user.id, for_write=True)
            existing_count = (
                FollowByFollowing.objects.using(rev_alias)
                .filter(following_id=celeb_user.id)
                .count()
            )
            needed_follows = follower_count - existing_count
            if needed_follows <= 0:
                self.stdout.write(f"{username} already has {follower_count} followers.")
                continue

            self.stdout.write(f"Creating {needed_follows} follows for {username}...")
            follower_ids_to_add = base_user_ids[existing_count:follower_count]
            for i in range(0, len(follower_ids_to_add), batch_size):
                self._insert_follow_batch(
                    celeb_user.id, rev_alias, follower_ids_to_add[i : i + batch_size]
                )
                time.sleep(0.2)
                if (i + batch_size) % 100000 == 0:
                    self.stdout.write(f"Created {i + batch_size} follows for {username}...")

    def _insert_follow_batch(self, celeb_id: int, rev_alias: str, batch_fids: list[int]) -> None:
        by_alias: dict[str, list[Follow]] = defaultdict(list)
        for fid in batch_fids:
            alias = get_follow_shard_alias(fid, for_write=True)
            by_alias[alias].append(Follow(follower_id=fid, following_id=celeb_id))
        for alias, rows in by_alias.items():
            Follow.objects.using(alias).bulk_create(rows, ignore_conflicts=True)
        FollowByFollowing.objects.using(rev_alias).bulk_create(
            [FollowByFollowing(following_id=celeb_id, follower_id=fid) for fid in batch_fids],
            ignore_conflicts=True,
        )
