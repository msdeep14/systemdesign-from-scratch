import json
import logging
import time
from collections import defaultdict

from django.conf import settings
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import F, Q
from redis import exceptions as redis_exceptions

from bses.cache import cache_service
from bses.db_router import (
    get_configured_shard_aliases,
    get_logical_shard_for_key,
    get_shard_alias,
    get_shard_alias_for_entity,
    get_shard_alias_for_key,
    has_shards_configured,
    run_in_shard_threads,
)
from bses.id_generator import is_legacy_id
from bses.ryw_middleware import is_primary_forced
from communities.services import get_communities_by_ids
from photos.models import Comment, Like, Photo, PhotoTag
from users.services import get_follower_count, get_users_with_profiles_by_ids

logger = logging.getLogger("bses")

LEGACY_PHOTO_SHARD_TTL = 86400
PHOTO_DELETED_TOMBSTONE_TTL = 3600
HASHTAG_FANOUT_WINDOW_CAP = 200

# Optional fallback client for backwards compatibility in existing tests
redis_client: object | None = None  # pylint: disable=invalid-name


def _get_redis_client(for_write: bool = False):
    if redis_client:
        return redis_client
    return cache_service.get_client("core", for_write=for_write)


def _default_alias(for_write: bool) -> str:
    if for_write or is_primary_forced():
        return "default"
    replicas = [alias for alias in settings.DATABASES if alias.startswith("replica_")]
    if replicas:
        return replicas[0]
    return "replica" if "replica" in settings.DATABASES else "default"


def use_shard_reads() -> bool:
    """Return True when physical shards are configured and reads should hit shards."""
    return (
        has_shards_configured() and getattr(settings, "SHARDING_READ_SOURCE", "default") == "shards"
    )


def use_shard_writes() -> bool:
    """Return True when physical shards are configured and writes should hit shards."""
    return (
        has_shards_configured()
        and getattr(settings, "SHARDING_WRITE_PRIMARY", "default") == "shards"
    )


def _get_active_aliases(for_write: bool) -> list[str]:
    enabled = use_shard_writes() if for_write else use_shard_reads()
    if not enabled:
        return [_default_alias(for_write=for_write)]
    aliases: list[str] = []
    for primary in get_configured_shard_aliases():
        if for_write or is_primary_forced():
            aliases.append(primary)
        else:
            replica = f"{primary}_replica"
            aliases.append(replica if replica in settings.DATABASES else primary)
    return aliases


def set_legacy_photo_shard(photo_id: int, logical_shard: int) -> None:
    """Cache the logical bucket for a pre-Snowflake photo ID in Redis."""
    try:
        _get_redis_client(for_write=True).setex(
            f"legacy_photo_shard:{photo_id}",
            LEGACY_PHOTO_SHARD_TTL,
            str(logical_shard),
        )
    except (redis_exceptions.RedisError, ValueError) as err:
        logger.warning("Redis legacy shard write failed for photo %s: %s", photo_id, err)


def _resolve_legacy_photo_alias(photo_id: int, for_write: bool) -> str:
    cache_key = f"legacy_photo_shard:{photo_id}"
    try:
        cached = _get_redis_client(for_write=False).get(cache_key)
        if cached is not None:
            return get_shard_alias(int(cached), for_write=for_write)
    except (redis_exceptions.RedisError, ValueError) as err:
        logger.warning("Redis legacy shard read failed for photo %s: %s", photo_id, err)

    for alias in _get_active_aliases(for_write=for_write):
        user_id = (
            Photo.objects.using(alias).filter(id=photo_id).values_list("user_id", flat=True).first()
        )
        if user_id is not None:
            set_legacy_photo_shard(photo_id, get_logical_shard_for_key(user_id))
            return alias
    return _default_alias(for_write=for_write)


def get_photo_shard_alias(photo_id: int, for_write: bool = False) -> str:
    """Resolve the DB alias for a photo (O(1) Snowflake bit-shift, Redis fallback for legacy)."""
    enabled = use_shard_writes() if for_write else use_shard_reads()
    if not enabled:
        return _default_alias(for_write=for_write)
    if is_legacy_id(photo_id):
        return _resolve_legacy_photo_alias(photo_id, for_write=for_write)
    return get_shard_alias_for_entity(photo_id, for_write=for_write)


def get_user_photo_shard_alias(user_id: int, for_write: bool = False) -> str:
    """Resolve the DB alias owning photos authored by user_id."""
    enabled = use_shard_writes() if for_write else use_shard_reads()
    if not enabled:
        return _default_alias(for_write=for_write)
    return get_shard_alias_for_key(user_id, for_write=for_write)


def mark_photo_deleted_tombstone(photo_id: int, ttl: int = PHOTO_DELETED_TOMBSTONE_TTL) -> None:
    """Record a short-lived delete tombstone and evict cached photo JSON in Redis."""
    try:
        client = _get_redis_client(for_write=True)
        client.setex(f"photo:deleted:{photo_id}", ttl, "1")
        client.delete(f"photo:{photo_id}:data")
    except (redis_exceptions.RedisError, ValueError) as err:
        logger.warning("Redis tombstone update failed for photo %s: %s", photo_id, err)


def is_photo_deleted_tombstoned(photo_id: int) -> bool:
    """Return True if photo_id has an active delete tombstone in Redis."""
    try:
        return bool(_get_redis_client(for_write=False).exists(f"photo:deleted:{photo_id}"))
    except (redis_exceptions.RedisError, ValueError) as err:
        logger.warning("Redis tombstone read failed for photo %s: %s", photo_id, err)
        return False


def hydrate_photos_metadata(photos: list[Photo]) -> list[Photo]:
    """Batch-load User/UserProfile and Community metadata without cross-DB JOINs."""
    if not photos:
        return []
    users_by_id = get_users_with_profiles_by_ids(p.user_id for p in photos)
    comms_by_id = get_communities_by_ids(
        p.community_id for p in photos if p.community_id is not None
    )
    user_field = Photo._meta.get_field("user")
    community_field = Photo._meta.get_field("community")
    for photo in photos:
        if photo.user_id in users_by_id:
            user_field.set_cached_value(photo, users_by_id[photo.user_id])
        if photo.community_id is not None:
            community_field.set_cached_value(photo, comms_by_id.get(photo.community_id))
    return photos


def hydrate_comments_metadata(comments: list[Comment]) -> list[Comment]:
    """Batch-load Comment author User/UserProfile metadata without cross-DB JOINs."""
    if not comments:
        return []
    users_by_id = get_users_with_profiles_by_ids(c.user_id for c in comments)
    user_field = Comment._meta.get_field("user")
    for comment in comments:
        if comment.user_id in users_by_id:
            user_field.set_cached_value(comment, users_by_id[comment.user_id])
    return comments


def hydrate_photo_tags_users(tags: list[PhotoTag]) -> list[User]:
    """Batch-load tagged User/UserProfile objects for a list of PhotoTag rows."""
    if not tags:
        return []
    users_by_id = get_users_with_profiles_by_ids(t.user_id for t in tags)
    return [users_by_id[t.user_id] for t in tags if t.user_id in users_by_id]


def _group_ids_by_alias(ids: list[int], resolver) -> dict[str, list[int]]:
    grouped: dict[str, list[int]] = defaultdict(list)
    for item_id in ids:
        grouped[resolver(item_id)].append(item_id)
    return dict(grouped)


def get_feed_photo_ids(user_id, followed_user_ids, community_ids):
    """
    Fetches the top 1000 photo IDs for a user's feed based on followed users and communities.
    """
    if not use_shard_reads():
        feed_qs = (
            Photo.objects.filter(
                Q(user_id__in=followed_user_ids, community__isnull=True)
                | Q(community_id__in=community_ids)
                | Q(user_id=user_id)
            )
            .order_by("-created_at")
            .distinct()[:1000]
        )
        return list(feed_qs.values_list("id", flat=True))

    followed_by_alias = _group_ids_by_alias(
        list(followed_user_ids), lambda uid: get_user_photo_shard_alias(uid, for_write=False)
    )
    own_alias = get_user_photo_shard_alias(user_id, for_write=False)
    target_aliases = (
        _get_active_aliases(for_write=False)
        if community_ids
        else list({*followed_by_alias.keys(), own_alias})
    )

    def _query_shard(alias: str) -> list[tuple[int, object]]:
        cond = Q()
        shard_followed = followed_by_alias.get(alias, [])
        if shard_followed:
            cond |= Q(user_id__in=shard_followed, community__isnull=True)
        if community_ids:
            cond |= Q(community_id__in=community_ids)
        if alias == own_alias:
            cond |= Q(user_id=user_id)
        if not cond:
            return []
        return list(
            Photo.objects.using(alias)
            .filter(cond)
            .order_by("-created_at")
            .values_list("id", "created_at")[:1000]
        )

    tasks = [(_query_shard, (alias,), {}) for alias in target_aliases]
    merged: list[tuple[int, object]] = []
    for batch in run_in_shard_threads(tasks, max_workers=4):
        merged.extend(batch)
    merged.sort(key=lambda row: row[1], reverse=True)
    return [row[0] for row in merged[:1000]]


def get_photos_by_ids(photo_ids):
    """
    Returns a list of Photo objects for the given IDs, preserving the order of the IDs.
    """
    if not photo_ids:
        return []
    if not use_shard_reads():
        photos = list(Photo.objects.filter(id__in=photo_ids))
    else:
        grouped = _group_ids_by_alias(
            list(photo_ids), lambda pid: get_photo_shard_alias(pid, for_write=False)
        )
        tasks = [
            (lambda a, ids: list(Photo.objects.using(a).filter(id__in=ids)), (alias, ids), {})
            for alias, ids in grouped.items()
        ]
        photos = [p for batch in run_in_shard_threads(tasks, max_workers=4) for p in batch]

    hydrate_photos_metadata(photos)
    photos_dict = {p.id: p for p in photos}
    return [photos_dict[pid] for pid in photo_ids if pid in photos_dict]


def get_user_public_photos(user_id: int):
    """Return public photos owned by user_id ordered newest first."""
    alias = get_user_photo_shard_alias(user_id, for_write=False)
    return (
        Photo.objects.using(alias)
        .filter(user_id=user_id, community__isnull=True)
        .order_by("-created_at")
    )


def get_community_photos(community_id: int):
    """Return photos belonging to community_id ordered newest first."""
    if not use_shard_reads():
        return Photo.objects.filter(community_id=community_id).order_by("-created_at")

    aliases = _get_active_aliases(for_write=False)
    tasks = [
        (
            lambda a: list(
                Photo.objects.using(a).filter(community_id=community_id).order_by("-created_at")
            ),
            (alias,),
            {},
        )
        for alias in aliases
    ]
    merged = [p for batch in run_in_shard_threads(tasks, max_workers=4) for p in batch]
    merged.sort(key=lambda p: p.created_at, reverse=True)
    return merged


def get_user_liked_photo_ids(user_id: int, photo_ids: list[int] | None = None) -> set[int]:
    """Return photo IDs liked by user_id, scoped to photo_ids when provided."""
    if photo_ids is not None and not photo_ids:
        return set()
    if not use_shard_reads():
        qs = Like.objects.filter(user_id=user_id)
        if photo_ids is not None:
            qs = qs.filter(photo_id__in=photo_ids)
        return set(qs.values_list("photo_id", flat=True))

    if photo_ids is not None:
        grouped = _group_ids_by_alias(
            list(photo_ids), lambda pid: get_photo_shard_alias(pid, for_write=False)
        )
        tasks = [
            (
                lambda a, ids: list(
                    Like.objects.using(a)
                    .filter(user_id=user_id, photo_id__in=ids)
                    .values_list("photo_id", flat=True)
                ),
                (alias, ids),
                {},
            )
            for alias, ids in grouped.items()
        ]
    else:
        aliases = _get_active_aliases(for_write=False)
        tasks = [
            (
                lambda a: list(
                    Like.objects.using(a).filter(user_id=user_id).values_list("photo_id", flat=True)
                ),
                (alias,),
                {},
            )
            for alias in aliases
        ]
    return {pid for batch in run_in_shard_threads(tasks, max_workers=4) for pid in batch}


def _build_hashtag_query(query: str, user_id: int | None, community_ids: list[int]) -> Q:
    q_objects = Q()
    for part in query.split():
        q_objects &= Q(caption__icontains=part)
    visibility_q = Q(community__isnull=True)
    if user_id is not None:
        if community_ids:
            visibility_q |= Q(community_id__in=community_ids)
        visibility_q |= Q(user_id=user_id)
    return q_objects & visibility_q


def search_photos_by_hashtag(
    query: str,
    user_id: int | None,
    community_ids: list[int],
    page_number: int,
    page_size: int,
) -> tuple[list[Photo], int]:
    """Search photos by hashtag with bounded multi-shard pagination and batch hydration."""
    # shortcut: multi-shard trigram fanout; offload hashtag search to Elasticsearch later
    filter_q = _build_hashtag_query(query, user_id, community_ids)
    start = (max(page_number, 1) - 1) * page_size
    window = min(start + page_size, HASHTAG_FANOUT_WINDOW_CAP)

    def _query_shard(alias: str) -> tuple[list[Photo], int]:
        qs = Photo.objects.using(alias).filter(filter_q).order_by("-created_at")
        return list(qs[:window]), qs.count()

    if not use_shard_reads():
        photos, total = _query_shard(_default_alias(for_write=False))
        return hydrate_photos_metadata(photos[start : start + page_size]), total

    merged: list[Photo] = []
    total = 0
    for shard_photos, shard_count in run_in_shard_threads(
        [(_query_shard, (alias,), {}) for alias in _get_active_aliases(for_write=False)],
        max_workers=4,
    ):
        merged.extend(shard_photos)
        total += shard_count
    merged.sort(key=lambda p: p.created_at, reverse=True)
    return hydrate_photos_metadata(merged[start : start + page_size]), total


def get_celebrity_photo_ids(celebrity_user_ids: list[int], limit: int = 20) -> list[int]:
    """
    Returns the most recent photo IDs from celebrity accounts.
    Only public photos (no community restriction) are included.
    Cached via CacheService (5s local, 60s Redis) with stampede protection.
    """
    if not celebrity_user_ids:
        return []

    sorted_ids = sorted(celebrity_user_ids)
    ids_str = ",".join(str(cid) for cid in sorted_ids)
    cache_key = f"celeb_photos:{ids_str}:{limit}"

    def fetch_from_db():
        if not use_shard_reads():
            return list(
                Photo.objects.filter(user_id__in=sorted_ids, community__isnull=True)
                .order_by("-created_at")
                .values_list("id", flat=True)[:limit]
            )
        grouped = _group_ids_by_alias(
            sorted_ids, lambda uid: get_user_photo_shard_alias(uid, for_write=False)
        )
        tasks = [
            (
                lambda a, ids: list(
                    Photo.objects.using(a)
                    .filter(user_id__in=ids, community__isnull=True)
                    .order_by("-created_at")
                    .values_list("id", "created_at")[:limit]
                ),
                (alias, ids),
                {},
            )
            for alias, ids in grouped.items()
        ]
        merged = [row for batch in run_in_shard_threads(tasks, max_workers=4) for row in batch]
        merged.sort(key=lambda row: row[1], reverse=True)
        return [row[0] for row in merged[:limit]]

    return cache_service.get_or_set(
        cache_key,
        fetch_from_db,
        local_timeout=5,
        redis_timeout=60,
        tier="core",
        stampede_protection=True,
    )


def _is_photo_liked_in_db(photo_id: int, user_id: int) -> bool:
    alias = get_photo_shard_alias(photo_id, for_write=False)
    return Like.objects.using(alias).filter(photo_id=photo_id, user_id=user_id).exists()


def get_photo_likes_count(photo_id: int, db_likes_count: int) -> int:
    """Gets the live like count for a photo using Full Count strategy."""
    key = f"photo:{photo_id}:likes_count"
    try:
        read_client = _get_redis_client(for_write=False)
        count = read_client.get(key)
        if count is not None:
            return int(count)

        write_client = _get_redis_client(for_write=True)
        write_client.set(key, db_likes_count)
        return db_likes_count
    except (redis_exceptions.RedisError, ValueError) as err:
        logger.warning("Redis likes count failed for photo %s: %s", photo_id, err)
        return db_likes_count


def update_like_count_redis(photo_id: int, db_likes_count: int, increment: bool = True):
    """Updates the like count for a photo in Redis."""
    key = f"photo:{photo_id}:likes_count"
    try:
        master = _get_redis_client(for_write=True)

        # Ensure baseline is set if it was evicted or not yet cached.
        # Uses caller's `db_likes_count` to avoid an extra DB lookup.
        if not master.exists(key):
            master.set(key, db_likes_count)

        if increment:
            master.incr(key)
        else:
            master.decr(key)
        master.sadd("photos_with_pending_like_counts", photo_id)
    except (redis_exceptions.RedisError, ValueError) as err:
        logger.warning("Redis like count update failed for photo %s: %s", photo_id, err)


def is_photo_liked_by_user(photo_id: int, user_id: int) -> bool:
    """Checks whether a user has liked a photo via user-centric Redis set with DB fallback."""
    user_key = f"user:{user_id}:liked_photos"
    try:
        read_client = _get_redis_client(for_write=False)
        if read_client.exists(user_key):
            return bool(read_client.sismember(user_key, str(photo_id)))
    except (redis_exceptions.RedisError, ValueError) as err:
        logger.warning("Redis like read failed for user %s: %s", user_id, err)
        return _is_photo_liked_in_db(photo_id, user_id)

    # Cache miss: populate from PostgreSQL (user's recent 500 likes)
    if not use_shard_reads():
        liked_photo_ids = list(
            Like.objects.filter(user_id=user_id)
            .order_by("-created_at")[:500]
            .values_list("photo_id", flat=True)
        )
    else:
        aliases = _get_active_aliases(for_write=False)
        tasks = [
            (
                lambda a: list(
                    Like.objects.using(a)
                    .filter(user_id=user_id)
                    .order_by("-created_at")
                    .values_list("photo_id", "created_at")[:500]
                ),
                (alias,),
                {},
            )
            for alias in aliases
        ]
        merged = [row for batch in run_in_shard_threads(tasks, max_workers=4) for row in batch]
        merged.sort(key=lambda row: row[1], reverse=True)
        liked_photo_ids = [row[0] for row in merged[:500]]
    try:
        write_client = _get_redis_client(for_write=True)
        if liked_photo_ids:
            write_client.sadd(user_key, *[str(pid) for pid in liked_photo_ids])
        else:
            write_client.sadd(user_key, "__empty__")
        write_client.expire(user_key, 86400)
        return photo_id in liked_photo_ids
    except (redis_exceptions.RedisError, ValueError) as err:
        logger.warning("Redis like hydration failed for user %s: %s", user_id, err)
        return _is_photo_liked_in_db(photo_id, user_id)


def toggle_photo_like_redis(photo_id: int, user_id: int, db_likes_count: int) -> tuple[bool, int]:
    """Atomically toggle like state for user in Redis and return (has_liked, likes_count)."""
    count_key = f"photo:{photo_id}:likes_count"
    user_key = f"user:{user_id}:liked_photos"
    try:
        master = _get_redis_client(for_write=True)

        if not master.exists(count_key):
            master.set(count_key, db_likes_count)

        if not master.exists(user_key):
            is_photo_liked_by_user(photo_id, user_id)

        is_liked = bool(master.sismember(user_key, str(photo_id)))
        if is_liked:
            master.srem(user_key, str(photo_id))
            new_count = master.decr(count_key)
            has_liked = False
        else:
            master.sadd(user_key, str(photo_id))
            new_count = master.incr(count_key)
            has_liked = True

        master.sadd("photos_with_pending_like_counts", photo_id)
        return has_liked, max(0, new_count)
    except (redis_exceptions.RedisError, ValueError) as err:
        logger.warning("Redis like toggle failed for photo %s: %s", photo_id, err)
        if _is_photo_liked_in_db(photo_id, user_id):
            return False, max(0, db_likes_count - 1)
        return True, db_likes_count + 1


def _serialize_photo(photo: Photo) -> str:
    """Serializes a Photo object for caching."""
    return json.dumps(
        {
            "id": photo.id,
            "caption": photo.caption,
            "image_url": photo.image.url if photo.image else None,
            "created_at": photo.created_at.isoformat(),
            "user_id": photo.user_id,
            "user_username": photo.user.profile.username_display,
            "community_id": photo.community_id,
        }
    )


def _fetch_photo_with_metadata(photo_id: int) -> Photo | None:
    alias = get_photo_shard_alias(photo_id, for_write=False)
    photo = Photo.objects.using(alias).filter(id=photo_id).first()
    if photo:
        hydrate_photos_metadata([photo])
    return photo


def _fetch_serialized_photo(photo_id: int) -> dict | None:
    photo = _fetch_photo_with_metadata(photo_id)
    return json.loads(_serialize_photo(photo)) if photo else None


def get_cached_photo(photo_id: int):
    """
    Fetches the photo from cache. If missing, implements a Mutex Lock (Cache Promise)
    using Redis Pub/Sub to prevent a Thundering Herd from hitting the database.
    """
    key = f"photo:{photo_id}:data"
    lock_key = f"lock:photo:{photo_id}"
    channel = f"channel:photo:{photo_id}:populated"
    try:
        read_client = _get_redis_client(for_write=False)
        cached = read_client.get(key)
        if cached:
            return json.loads(cached)

        write_client = _get_redis_client(for_write=True)

        # Try to acquire lock
        if write_client.setnx(lock_key, "1"):
            write_client.expire(lock_key, 10)  # 10s safety timeout
            photo = _fetch_photo_with_metadata(photo_id)
            if not photo:
                write_client.delete(lock_key)
                return None

            photo_data = _serialize_photo(photo)
            follower_count = get_follower_count(photo.user_id, photo.user.profile.follower_count)
            ttl = (
                settings.CACHE_TTL_CELEBRITY_PHOTO
                if follower_count > settings.CELEBRITY_FOLLOWER_THRESHOLD
                else settings.CACHE_TTL_NORMAL_PHOTO
            )

            write_client.setex(key, ttl, photo_data)
            write_client.delete(lock_key)
            write_client.publish(channel, "READY")
            return json.loads(photo_data)

        pubsub = write_client.pubsub()
        pubsub.subscribe(channel)
        start_time = time.time()
        while time.time() - start_time < 5.0:
            message = pubsub.get_message(timeout=1.0)
            if message and message["type"] == "message" and message["data"] == "READY":
                break
        pubsub.unsubscribe(channel)

        cached = read_client.get(key)
        if cached:
            return json.loads(cached)
        return _fetch_serialized_photo(photo_id)
    except (redis_exceptions.RedisError, ValueError) as err:
        logger.warning("Redis photo cache failed for photo %s: %s", photo_id, err)
        return _fetch_serialized_photo(photo_id)


def _update_liked_photos_cache(new_pairs: list[tuple[int, int]]) -> None:
    try:
        write_client = _get_redis_client(for_write=True)
        for photo_id, user_id in new_pairs:
            user_key = f"user:{user_id}:liked_photos"
            if write_client.exists(user_key):
                write_client.sadd(user_key, str(photo_id))
    except (redis_exceptions.RedisError, ValueError) as err:
        logger.warning("Redis warm like set update failed: %s", err)


def bulk_record_likes(like_pairs: list[tuple[int, int]]) -> int:
    """Bulk create Like records and atomically increment likes_count per shard."""
    if not like_pairs:
        return 0

    unique_pairs = list(set(like_pairs))
    pairs_by_alias: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for photo_id, user_id in unique_pairs:
        pairs_by_alias[get_photo_shard_alias(photo_id, for_write=True)].append((photo_id, user_id))

    all_new_pairs: list[tuple[int, int]] = []
    for alias, shard_pairs in pairs_by_alias.items():
        existing_pairs = set(
            Like.objects.using(alias)
            .filter(
                photo_id__in=[p[0] for p in shard_pairs],
                user_id__in=[p[1] for p in shard_pairs],
            )
            .values_list("photo_id", "user_id")
        )
        new_pairs = [pair for pair in shard_pairs if pair not in existing_pairs]
        if not new_pairs:
            continue

        likes_to_create = [
            Like(photo_id=photo_id, user_id=user_id) for photo_id, user_id in new_pairs
        ]
        photo_counts: dict[int, int] = defaultdict(int)
        for photo_id, _ in new_pairs:
            photo_counts[photo_id] += 1

        with transaction.atomic(using=alias):
            Like.objects.using(alias).bulk_create(likes_to_create, ignore_conflicts=True)
            for p_id, count in photo_counts.items():
                Photo.objects.using(alias).filter(id=p_id).update(
                    likes_count=F("likes_count") + count
                )
        all_new_pairs.extend(new_pairs)

    if all_new_pairs:
        _update_liked_photos_cache(all_new_pairs)
    return len(all_new_pairs)
