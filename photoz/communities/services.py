from collections import defaultdict
from collections.abc import Iterable

from django.conf import settings
from django.db.models import Count
from django.http import Http404
from django.utils import timezone

from bses.db_router import (
    get_default_db_alias,
    get_shard_alias_for_entity,
    get_shard_alias_for_key,
    has_shards_configured,
    run_in_shard_threads,
)
from bses.id_generator import is_legacy_id
from communities.models import (
    Community,
    CommunityMembership,
    CommunityPhotoFeed,
    UserCommunityMembership,
)


def _use_community_shard_reads() -> bool:
    return (
        has_shards_configured() and getattr(settings, "SHARDING_READ_SOURCE", "default") == "shards"
    )


def _use_community_shard_writes() -> bool:
    return (
        has_shards_configured()
        and getattr(settings, "SHARDING_WRITE_PRIMARY", "default") == "shards"
    )


def get_community_shard_alias(community_id: int, for_write: bool = False) -> str:
    """Resolve DB alias owning a Community and its co-located memberships/photo feed."""
    enabled = _use_community_shard_writes() if for_write else _use_community_shard_reads()
    if not enabled or is_legacy_id(community_id):
        return get_default_db_alias(for_write=for_write)
    return get_shard_alias_for_entity(community_id, for_write=for_write)


def get_user_community_shard_alias(user_id: int, for_write: bool = False) -> str:
    """Resolve DB alias owning reverse UserCommunityMembership rows keyed by user_id."""
    enabled = _use_community_shard_writes() if for_write else _use_community_shard_reads()
    if not enabled:
        return get_default_db_alias(for_write=for_write)
    return get_shard_alias_for_key(user_id, for_write=for_write)


def get_community_by_id(community_id: int) -> Community:
    """Fetch a Community by ID from its owning shard (or raise Http404)."""
    alias = get_community_shard_alias(community_id, for_write=False)
    community = Community.objects.using(alias).filter(id=community_id).first()
    if community is None:
        raise Http404("Community not found")
    return community


def get_communities_by_ids(
    community_ids: Iterable[int], for_write: bool = False
) -> dict[int, Community]:
    """Return {community_id: Community} across community shards."""
    ids = [cid for cid in set(community_ids) if cid is not None]
    if not ids:
        return {}
    if not _use_community_shard_reads():
        alias = get_default_db_alias(for_write=for_write)
        return {c.id: c for c in Community.objects.using(alias).filter(id__in=ids)}

    grouped: dict[str, list[int]] = defaultdict(list)
    for cid in ids:
        grouped[get_community_shard_alias(cid, for_write=for_write)].append(cid)

    def _query_shard(alias: str, shard_cids: list[int]) -> list[Community]:
        return list(Community.objects.using(alias).filter(id__in=shard_cids))

    tasks = [(_query_shard, (alias, shard_cids), {}) for alias, shard_cids in grouped.items()]
    return {c.id: c for batch in run_in_shard_threads(tasks, max_workers=4) for c in batch}


def sync_user_community_membership(
    user_id: int,
    community_id: int,
    membership_id: int,
    role: str,
    status: str,
) -> None:
    """Upsert reverse UserCommunityMembership row on user_id's shard."""
    alias = get_user_community_shard_alias(user_id, for_write=True)
    UserCommunityMembership.objects.using(alias).update_or_create(
        user_id=user_id,
        community_id=community_id,
        defaults={"membership_id": membership_id, "role": role, "status": status},
    )


def get_accepted_community_ids(user) -> list[int]:
    """Return community IDs where user has an accepted membership (reverse index + legacy)."""
    user_id = user.id if hasattr(user, "id") else int(user)
    alias = get_user_community_shard_alias(user_id, for_write=False)
    ids = list(
        UserCommunityMembership.objects.using(alias)
        .filter(user_id=user_id, status="accepted")
        .values_list("community_id", flat=True)
    )
    if ids or _use_community_shard_reads():
        return ids
    return list(
        CommunityMembership.objects.using(get_default_db_alias(False))
        .filter(user_id=user_id, status="accepted")
        .values_list("community_id", flat=True)
    )


def get_membership_for_user(user_id: int, membership_id: int) -> CommunityMembership | None:
    """Resolve membership_id for user_id via reverse UserCommunityMembership index."""
    rev_alias = get_user_community_shard_alias(user_id, for_write=True)
    rev = (
        UserCommunityMembership.objects.using(rev_alias)
        .filter(user_id=user_id, membership_id=membership_id)
        .first()
    )
    if rev is not None:
        comm_alias = get_community_shard_alias(rev.community_id, for_write=True)
        return (
            CommunityMembership.objects.using(comm_alias)
            .filter(id=membership_id, user_id=user_id)
            .first()
        )
    if _use_community_shard_reads():
        return None
    return (
        CommunityMembership.objects.using(get_default_db_alias(True))
        .filter(id=membership_id, user_id=user_id)
        .first()
    )


def is_user_member_of_community(user, community_id: int) -> bool:
    """Check whether user is an accepted member of community_id on its owning shard."""
    user_id = user.id if hasattr(user, "id") else int(user)
    alias = get_community_shard_alias(community_id, for_write=False)
    return (
        CommunityMembership.objects.using(alias)
        .filter(community_id=community_id, user_id=user_id, status="accepted")
        .exists()
    )


def record_community_photo(community_id: int, photo_id: int, created_at=None) -> None:
    """Insert a photo reference into CommunityPhotoFeed on community_id's shard."""
    alias = get_community_shard_alias(community_id, for_write=True)
    CommunityPhotoFeed.objects.using(alias).update_or_create(
        community_id=community_id,
        photo_id=photo_id,
        defaults={"created_at": created_at or timezone.now()},
    )


def remove_community_photo(community_id: int, photo_id: int) -> None:
    """Delete a photo reference from CommunityPhotoFeed on community_id's shard."""
    alias = get_community_shard_alias(community_id, for_write=True)
    CommunityPhotoFeed.objects.using(alias).filter(
        community_id=community_id, photo_id=photo_id
    ).delete()


def get_community_member_counts(community_ids: Iterable[int]) -> dict[int, int]:
    """Return {community_id: accepted member count} grouped per community shard."""
    ids = [cid for cid in set(community_ids) if cid is not None]
    if not ids:
        return {}
    if not _use_community_shard_reads():
        alias = get_default_db_alias(for_write=False)
        rows = (
            CommunityMembership.objects.using(alias)
            .filter(community_id__in=ids, status="accepted")
            .values("community_id")
            .annotate(total=Count("id"))
        )
        return {row["community_id"]: row["total"] for row in rows}

    grouped: dict[str, list[int]] = defaultdict(list)
    for cid in ids:
        grouped[get_community_shard_alias(cid, for_write=False)].append(cid)

    def _query_shard(alias: str, shard_cids: list[int]) -> list[tuple[int, int]]:
        rows = (
            CommunityMembership.objects.using(alias)
            .filter(community_id__in=shard_cids, status="accepted")
            .values("community_id")
            .annotate(total=Count("id"))
        )
        return [(row["community_id"], row["total"]) for row in rows]

    tasks = [(_query_shard, (alias, shard_cids), {}) for alias, shard_cids in grouped.items()]
    return {
        cid: total for batch in run_in_shard_threads(tasks, max_workers=4) for cid, total in batch
    }


def get_community_photo_ids(community_id: int, limit: int = 100) -> list[int]:
    """Return recent photo IDs for community_id from CommunityPhotoFeed."""
    alias = get_community_shard_alias(community_id, for_write=False)
    return list(
        CommunityPhotoFeed.objects.using(alias)
        .filter(community_id=community_id)
        .order_by("-created_at")
        .values_list("photo_id", flat=True)[:limit]
    )
