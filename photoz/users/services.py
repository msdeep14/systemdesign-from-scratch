import logging
from collections import defaultdict
from collections.abc import Iterable

from django.conf import settings
from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.db.models import F, Q
from redis import exceptions as redis_exceptions

from bses.cache import cache_service
from bses.db_router import (
    get_active_shard_aliases,
    get_default_db_alias,
    get_shard_alias_for_entity,
    get_shard_alias_for_key,
    has_shards_configured,
    run_in_shard_threads,
)
from bses.id_generator import is_legacy_id
from users.models import Follow, FollowByFollowing, UsernameLookup, UserProfile

logger = logging.getLogger("bses")


def _get_redis_client(for_write: bool = False):
    return cache_service.get_client("core", for_write=for_write)


def _use_user_shard_reads() -> bool:
    return (
        has_shards_configured() and getattr(settings, "SHARDING_READ_SOURCE", "default") == "shards"
    )


def _use_user_shard_writes() -> bool:
    return (
        has_shards_configured()
        and getattr(settings, "SHARDING_WRITE_PRIMARY", "default") == "shards"
    )


def get_user_shard_alias(user_id: int, for_write: bool = False) -> str:
    """Resolve DB alias owning a User/UserProfile row (Snowflake shard or default for legacy)."""
    enabled = _use_user_shard_writes() if for_write else _use_user_shard_reads()
    if not enabled or is_legacy_id(user_id):
        return get_default_db_alias(for_write=for_write)
    return get_shard_alias_for_entity(user_id, for_write=for_write)


def get_username_shard_alias(username: str, for_write: bool = False) -> str:
    """Resolve DB alias owning UsernameLookup for username_display."""
    enabled = _use_user_shard_writes() if for_write else _use_user_shard_reads()
    if not enabled:
        return get_default_db_alias(for_write=for_write)
    return get_shard_alias_for_key(username, for_write=for_write)


def get_follow_shard_alias(follower_id: int, for_write: bool = False) -> str:
    """Resolve DB alias owning primary Follow rows keyed by follower_id."""
    enabled = _use_user_shard_writes() if for_write else _use_user_shard_reads()
    if not enabled:
        return get_default_db_alias(for_write=for_write)
    return get_shard_alias_for_key(follower_id, for_write=for_write)


def get_follow_reverse_shard_alias(following_id: int, for_write: bool = False) -> str:
    """Resolve DB alias owning reverse FollowByFollowing rows keyed by following_id."""
    enabled = _use_user_shard_writes() if for_write else _use_user_shard_reads()
    if not enabled:
        return get_default_db_alias(for_write=for_write)
    return get_shard_alias_for_key(following_id, for_write=for_write)


def reserve_username(username: str, user_id: int) -> bool:
    """Atomically reserve username_display -> user_id on its lookup shard."""
    alias = get_username_shard_alias(username, for_write=True)
    try:
        with transaction.atomic(using=alias):
            UsernameLookup.objects.using(alias).create(username_display=username, user_id=user_id)
        return True
    except IntegrityError:
        return False


def release_username(username: str) -> None:
    """Remove username_display reservation from its lookup shard."""
    alias = get_username_shard_alias(username, for_write=True)
    UsernameLookup.objects.using(alias).filter(username_display=username).delete()


def resolve_user_id_by_username(username: str) -> int | None:
    """Resolve username_display -> user_id in O(1) via UsernameLookup (legacy fallback)."""
    alias = get_username_shard_alias(username, for_write=True)
    user_id = (
        UsernameLookup.objects.using(alias)
        .filter(username_display=username)
        .values_list("user_id", flat=True)
        .first()
    )
    if user_id is not None:
        return int(user_id)
    fallback_alias = get_default_db_alias(for_write=True)
    return (
        UserProfile.objects.using(fallback_alias)
        .filter(username_display=username)
        .values_list("user_id", flat=True)
        .first()
    )


def _adjust_follower_count_redis(user_id: int, increment: bool) -> None:
    key = f"user:{user_id}:follower_count"
    try:
        master = _get_redis_client(for_write=True)
        if increment:
            master.incr(key)
        else:
            master.decr(key)
        master.sadd("users_with_pending_follower_counts", user_id)
    except (redis_exceptions.RedisError, ValueError) as err:
        logger.warning("Redis follower count update failed for user %s: %s", user_id, err)


def increment_follower_count_redis(user_id: int):
    """Increments the follower count for a user in Redis."""
    _adjust_follower_count_redis(user_id, increment=True)


def decrement_follower_count_redis(user_id: int):
    """Decrements the follower count for a user in Redis."""
    _adjust_follower_count_redis(user_id, increment=False)


def get_follower_count(user_id: int, db_follower_count: int) -> int:
    """Gets the live follower count for a user (Redis delta + DB baseline)."""
    key = f"user:{user_id}:follower_count"
    try:
        delta = _get_redis_client(for_write=False).get(key)
        if delta is not None:
            return db_follower_count + int(delta)
        return db_follower_count
    except (redis_exceptions.RedisError, ValueError) as err:
        logger.warning("Redis follower count read failed for user %s: %s", user_id, err)
        return db_follower_count


def get_followed_user_ids(user):
    """Returns a list of IDs of users that the given user follows."""
    user_id = user.id if hasattr(user, "id") else int(user)
    alias = get_follow_shard_alias(user_id, for_write=False)
    return list(
        Follow.objects.using(alias)
        .filter(follower_id=user_id)
        .values_list("following_id", flat=True)
    )


def get_follower_user_ids(user):
    """Returns a list of IDs of users that follow the given user."""
    user_id = user.id if hasattr(user, "id") else int(user)
    return get_follower_ids_by_user_id(user_id)


def get_celebrity_followed_ids(user_id: int, follower_threshold: int) -> list[int]:
    """Returns IDs of users above follower_threshold that this user follows."""
    follow_alias = get_follow_shard_alias(user_id, for_write=False)
    followed_ids = list(
        Follow.objects.using(follow_alias)
        .filter(follower_id=user_id)
        .values_list("following_id", flat=True)
    )
    if not followed_ids:
        return []
    users_by_id = get_users_with_profiles_by_ids(followed_ids)
    return [
        uid
        for uid, u in users_by_id.items()
        if getattr(u, "profile", None) and u.profile.follower_count > follower_threshold
    ]


def search_users(query):
    """Searches for users by username or name."""
    # shortcut: 4-shard trigram scatter-gather breaks at 1B scale; offload user search later
    if not query:
        return []
    filter_q = (
        Q(username_display__icontains=query)
        | Q(first_name__icontains=query)
        | Q(last_name__icontains=query)
    )
    if not _use_user_shard_reads():
        return list(UserProfile.objects.using(get_default_db_alias(False)).filter(filter_q)[:50])

    aliases = get_active_shard_aliases(for_write=False)
    tasks = [
        (lambda a: list(UserProfile.objects.using(a).filter(filter_q)[:50]), (alias,), {})
        for alias in aliases
    ]
    results = [p for batch in run_in_shard_threads(tasks, max_workers=4) for p in batch]
    return results[:50]


def get_user_profile_by_username(username):
    """Fetches a UserProfile by username_display via UsernameLookup."""
    user_id = resolve_user_id_by_username(username)
    if user_id is None:
        return None
    alias = get_user_shard_alias(user_id, for_write=False)
    return UserProfile.objects.using(alias).select_related("user").filter(user_id=user_id).first()


def _persist_primary_follows(follow_pairs: list[tuple[int, int]]) -> None:
    by_alias: dict[str, list[Follow]] = defaultdict(list)
    for follower_id, following_id in follow_pairs:
        alias = get_follow_shard_alias(follower_id, for_write=True)
        by_alias[alias].append(Follow(follower_id=follower_id, following_id=following_id))
    for alias, rows in by_alias.items():
        with transaction.atomic(using=alias):
            Follow.objects.using(alias).bulk_create(rows, ignore_conflicts=True)


def _persist_reverse_follows(follow_pairs: list[tuple[int, int]]) -> None:
    by_alias: dict[str, list[FollowByFollowing]] = defaultdict(list)
    counts_by_alias: dict[str, dict[int, int]] = defaultdict(lambda: defaultdict(int))
    for follower_id, following_id in follow_pairs:
        rev_alias = get_follow_reverse_shard_alias(following_id, for_write=True)
        by_alias[rev_alias].append(
            FollowByFollowing(following_id=following_id, follower_id=follower_id)
        )
        user_alias = get_user_shard_alias(following_id, for_write=True)
        counts_by_alias[user_alias][following_id] += 1

    for alias, rows in by_alias.items():
        with transaction.atomic(using=alias):
            FollowByFollowing.objects.using(alias).bulk_create(rows, ignore_conflicts=True)
    for alias, counts in counts_by_alias.items():
        with transaction.atomic(using=alias):
            for u_id, count in counts.items():
                UserProfile.objects.using(alias).filter(user_id=u_id).update(
                    follower_count=F("follower_count") + count
                )


def bulk_record_follows(follow_pairs: list[tuple[int, int]]) -> int:
    """Bulk create primary Follow, reverse FollowByFollowing, and follower counts per shard."""
    unique_pairs = list(dict.fromkeys(follow_pairs))
    if not unique_pairs:
        return 0
    _persist_primary_follows(unique_pairs)
    _persist_reverse_follows(unique_pairs)
    return len(unique_pairs)


def delete_reverse_follow(follower_id: int, following_id: int) -> None:
    """Delete reverse FollowByFollowing edge on following_id's shard."""
    alias = get_follow_reverse_shard_alias(following_id, for_write=True)
    FollowByFollowing.objects.using(alias).filter(
        following_id=following_id, follower_id=follower_id
    ).delete()


def get_user_follower_count(user_id: int, for_write: bool = False) -> int:
    """Returns the follower count for the given user ID."""
    alias = get_user_shard_alias(user_id, for_write=for_write)
    profile = UserProfile.objects.using(alias).filter(user_id=user_id).first()
    return profile.follower_count if profile else 0


def get_follower_ids_by_user_id(user_id: int, for_write: bool = False) -> list[int]:
    """Returns follower IDs for user_id using FollowByFollowing (legacy fallback on default)."""
    rev_alias = get_follow_reverse_shard_alias(user_id, for_write=for_write)
    ids = list(
        FollowByFollowing.objects.using(rev_alias)
        .filter(following_id=user_id)
        .values_list("follower_id", flat=True)
    )
    if ids or _use_user_shard_reads():
        return ids
    return list(
        Follow.objects.using(get_default_db_alias(for_write=for_write))
        .filter(following_id=user_id)
        .values_list("follower_id", flat=True)
    )


def get_users_with_profiles_by_ids(
    user_ids: Iterable[int], for_write: bool = False
) -> dict[int, User]:
    """Return {user_id: User} with UserProfile preloaded across user shards."""
    ids = [uid for uid in set(user_ids) if uid is not None]
    if not ids:
        return {}
    if not _use_user_shard_reads():
        alias = get_default_db_alias(for_write=for_write)
        return {
            u.id: u for u in User.objects.using(alias).select_related("profile").filter(id__in=ids)
        }

    grouped: dict[str, list[int]] = defaultdict(list)
    for uid in ids:
        grouped[get_user_shard_alias(uid, for_write=for_write)].append(uid)

    def _query_shard(alias: str, shard_uids: list[int]) -> list[User]:
        return list(User.objects.using(alias).select_related("profile").filter(id__in=shard_uids))

    tasks = [(_query_shard, (alias, shard_uids), {}) for alias, shard_uids in grouped.items()]
    return {u.id: u for batch in run_in_shard_threads(tasks, max_workers=4) for u in batch}
