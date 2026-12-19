from collections import defaultdict

from django.conf import settings
from django.utils import timezone

from bses.db_router import (
    get_shard_alias_for_entity,
    get_shard_alias_for_key,
    has_shards_configured,
    run_in_shard_threads,
)
from bses.id_generator import is_legacy_id
from bses.ryw_middleware import is_primary_forced
from stories.models import Story
from users.services import get_users_with_profiles_by_ids


def _default_story_alias(for_write: bool) -> str:
    if for_write or is_primary_forced():
        return "default"
    replicas = [alias for alias in settings.DATABASES if alias.startswith("replica_")]
    if replicas:
        return replicas[0]
    return "replica" if "replica" in settings.DATABASES else "default"


def _use_story_shard_reads() -> bool:
    """Return True when physical shards are configured and story reads should hit shards."""
    return (
        has_shards_configured() and getattr(settings, "SHARDING_READ_SOURCE", "default") == "shards"
    )


def _use_story_shard_writes() -> bool:
    """Return True when physical shards are configured and story writes should hit shards."""
    return (
        has_shards_configured()
        and getattr(settings, "SHARDING_WRITE_PRIMARY", "default") == "shards"
    )


def get_story_shard_alias(story_id: int, for_write: bool = False) -> str:
    """Resolve the DB alias for a story via Snowflake bit-shift (default for legacy IDs)."""
    enabled = _use_story_shard_writes() if for_write else _use_story_shard_reads()
    if not enabled or is_legacy_id(story_id):
        return _default_story_alias(for_write=for_write)
    return get_shard_alias_for_entity(story_id, for_write=for_write)


def get_user_story_shard_alias(user_id: int, for_write: bool = False) -> str:
    """Resolve the DB alias owning stories authored by user_id."""
    enabled = _use_story_shard_writes() if for_write else _use_story_shard_reads()
    if not enabled:
        return _default_story_alias(for_write=for_write)
    return get_shard_alias_for_key(user_id, for_write=for_write)


def hydrate_stories_metadata(stories: list[Story]) -> list[Story]:
    """Batch-load Story author User/UserProfile metadata without cross-DB JOINs."""
    if not stories:
        return []
    users_by_id = get_users_with_profiles_by_ids(s.user_id for s in stories)
    user_field = Story._meta.get_field("user")
    for story in stories:
        if story.user_id in users_by_id:
            user_field.set_cached_value(story, users_by_id[story.user_id])
    return stories


def get_active_stories_for_users(user_ids):
    """
    Returns a dictionary of active stories grouped by user.
    Keys are user objects, values are lists of active Story objects.
    Only returns users who have at least one active story.
    """
    if not user_ids:
        return {}

    cutoff = timezone.now() - timezone.timedelta(hours=24)
    if not _use_story_shard_reads():
        stories = list(
            Story.objects.using(_default_story_alias(for_write=False))
            .filter(user_id__in=user_ids, created_at__gte=cutoff)
            .order_by("created_at")
        )
    else:
        grouped_uids: dict[str, list[int]] = defaultdict(list)
        for uid in user_ids:
            grouped_uids[get_user_story_shard_alias(uid, for_write=False)].append(uid)

        def _query_shard(alias: str, shard_uids: list[int]) -> list[Story]:
            return list(
                Story.objects.using(alias)
                .filter(user_id__in=shard_uids, created_at__gte=cutoff)
                .order_by("created_at")
            )

        tasks = [(_query_shard, (alias, uids), {}) for alias, uids in grouped_uids.items()]
        stories = [s for batch in run_in_shard_threads(tasks, max_workers=4) for s in batch]
        stories.sort(key=lambda s: s.created_at)

    hydrate_stories_metadata(stories)
    grouped_stories: dict = defaultdict(list)
    for story in stories:
        grouped_stories[story.user].append(story)

    return dict(grouped_stories)
