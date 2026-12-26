"""Notification business logic and Kafka consumer event ingestion."""

import logging
from collections import defaultdict
from typing import Any

from django.conf import settings
from django.contrib.auth.models import User
from django.db import transaction

from bses.db_router import get_default_db_alias, get_shard_alias_for_key, has_shards_configured
from communities.models import Community, CommunityMembership, UserCommunityMembership
from communities.services import (
    get_communities_by_ids,
    get_community_shard_alias,
    get_user_community_shard_alias,
)
from notifications.models import Notification
from photos.models import Photo
from photos.services import (
    get_photo_shard_alias,
    get_photos_by_ids,
    is_photo_deleted_tombstoned,
)
from stories.models import Story
from stories.services import get_story_shard_alias
from users.services import get_users_with_profiles_by_ids

logger = logging.getLogger(__name__)

_PHOTO_NOTIF_TYPES = {"photo_like", "photo_comment", "photo_tag"}


def _default_notification_alias(for_write: bool) -> str:
    return get_default_db_alias(for_write=for_write)


def _use_notification_shard_reads() -> bool:
    return (
        has_shards_configured() and getattr(settings, "SHARDING_READ_SOURCE", "default") == "shards"
    )


def _use_notification_shard_writes() -> bool:
    return (
        has_shards_configured()
        and getattr(settings, "SHARDING_WRITE_PRIMARY", "default") == "shards"
    )


def get_notification_shard_alias(recipient_id: int, for_write: bool = False) -> str:
    """Resolve the DB alias owning notifications for recipient_id."""
    enabled = _use_notification_shard_writes() if for_write else _use_notification_shard_reads()
    if not enabled:
        return _default_notification_alias(for_write=for_write)
    return get_shard_alias_for_key(recipient_id, for_write=for_write)


def _build_photo_activity_notification(event: dict[str, Any]) -> tuple[str, Notification] | None:
    try:
        photo_id = event["photo_id"]
        photo_alias = get_photo_shard_alias(photo_id, for_write=True)
        photo = Photo.objects.using(photo_alias).get(id=photo_id)
        actor = get_users_with_profiles_by_ids([event["actor_id"]], for_write=True).get(
            event["actor_id"]
        )
        if actor is None:
            raise User.DoesNotExist(f"User {event['actor_id']} not found")
        verb = event.get("verb", "interacted with")
        recipient_id = photo.user_id
        alias = get_notification_shard_alias(recipient_id, for_write=True)
        notif = Notification(
            recipient_id=recipient_id,
            sender_id=actor.id,
            type=event.get("notif_type", "photo_like"),
            message=f"{actor.profile.first_name} {verb} your photo.",
            photo_id=photo.id,
        )
        return alias, notif
    except (Photo.DoesNotExist, User.DoesNotExist, KeyError) as err:
        logger.warning("Failed to create photo activity notification: %s", err)
        return None


def _build_member_invited_notification(event: dict[str, Any]) -> tuple[str, Notification] | None:
    try:
        community_id = event["community_id"]
        community = get_communities_by_ids([community_id], for_write=True).get(community_id)
        if community is None:
            raise Community.DoesNotExist(f"Community {community_id} not found")
        target_user_id = event["target_user_id"]
        inviter = get_users_with_profiles_by_ids([event["inviter_id"]], for_write=True).get(
            event["inviter_id"]
        )
        if inviter is None:
            raise User.DoesNotExist(f"User {event['inviter_id']} not found")
        comm_alias = get_community_shard_alias(community_id, for_write=True)
        membership = CommunityMembership.objects.using(comm_alias).get(id=event["membership_id"])
        alias = get_notification_shard_alias(target_user_id, for_write=True)
        notif = Notification(
            recipient_id=target_user_id,
            sender_id=inviter.id,
            type="community_invite",
            message=f"{inviter.profile.first_name} invited you to join '{community.name}'.",
            membership_id=membership.id,
        )
        return alias, notif
    except (
        Community.DoesNotExist,
        User.DoesNotExist,
        CommunityMembership.DoesNotExist,
        KeyError,
    ) as err:
        logger.warning("Failed to create member invited notification: %s", err)
        return None


def _build_tagged_notification(event: dict[str, Any]) -> tuple[str, Notification] | None:
    try:
        tagged_user_id = event["tagged_user_id"]
        tagger = get_users_with_profiles_by_ids([event["tagger_id"]], for_write=True).get(
            event["tagger_id"]
        )
        if tagger is None:
            raise User.DoesNotExist(f"User {event['tagger_id']} not found")
        object_type = event.get("object_type", "photo")
        object_id = event["object_id"]

        notif_kwargs: dict[str, Any] = {
            "recipient_id": tagged_user_id,
            "sender_id": tagger.id,
            "type": f"{object_type}_tag",
            "message": f"{tagger.profile.first_name} tagged you in a {object_type}.",
        }
        if object_type == "photo":
            photo_alias = get_photo_shard_alias(object_id, for_write=True)
            Photo.objects.using(photo_alias).get(id=object_id)
            notif_kwargs["photo_id"] = object_id
        elif object_type == "story":
            story_alias = get_story_shard_alias(object_id, for_write=True)
            Story.objects.using(story_alias).get(id=object_id)
            notif_kwargs["story_id"] = object_id

        alias = get_notification_shard_alias(tagged_user_id, for_write=True)
        return alias, Notification(**notif_kwargs)
    except (Photo.DoesNotExist, Story.DoesNotExist, User.DoesNotExist, KeyError) as err:
        logger.warning("Failed to create tag notification: %s", err)
        return None


def _build_notification(event: dict[str, Any]) -> tuple[str, Notification] | None:
    event_type = event.get("event_type")
    if event_type == "photo_activity":
        return _build_photo_activity_notification(event)
    if event_type == "member_invited":
        return _build_member_invited_notification(event)
    if event_type == "tagged":
        return _build_tagged_notification(event)
    logger.warning("Unknown notification event type: %s", event_type)
    return None


def process_notification_event(event: dict[str, Any]) -> bool:
    """Route notification event to specific handler and persist on recipient shard."""
    built = _build_notification(event)
    if not built:
        return False
    alias, notif = built
    notif.save(using=alias)
    return True


def bulk_create_notifications(events: list[dict[str, Any]]) -> int:
    """Batch-create notifications partitioned per target recipient_id shard."""
    grouped: dict[str, list[Notification]] = defaultdict(list)
    for event in events:
        built = _build_notification(event)
        if built:
            alias, notif = built
            grouped[alias].append(notif)

    total = 0
    for alias, batch in grouped.items():
        with transaction.atomic(using=alias):
            Notification.objects.using(alias).bulk_create(batch)
        total += len(batch)
    return total


def _group_deletion_targets(payloads: list[dict[str, Any]]) -> dict[str, dict[int, set[int]]]:
    targets_by_alias: dict[str, dict[int, set[int]]] = defaultdict(lambda: defaultdict(set))
    for payload in payloads:
        photo_id = payload.get("photo_id")
        if not photo_id:
            continue
        recipients = {int(uid) for uid in payload.get("tagged_user_ids") or []}
        if payload.get("user_id") is not None:
            recipients.add(int(payload["user_id"]))
        for recipient_id in recipients:
            alias = get_notification_shard_alias(recipient_id, for_write=True)
            targets_by_alias[alias][int(photo_id)].add(recipient_id)
    return targets_by_alias


def cleanup_notifications_for_deleted_photos(payloads: list[dict[str, Any]]) -> int:
    """Delete notifications for deleted photos across only author + tagged user shards."""
    deleted_total = 0
    for alias, by_photo in _group_deletion_targets(payloads).items():
        with transaction.atomic(using=alias):
            for photo_id, recipient_ids in by_photo.items():
                count, _ = (
                    Notification.objects.using(alias)
                    .filter(photo_id=photo_id, recipient_id__in=recipient_ids)
                    .delete()
                )
                deleted_total += count
    return deleted_total


def _fetch_memberships_for_notifications(
    notifications: list[Notification],
) -> dict[int, CommunityMembership]:
    mids_by_recipient: dict[int, set[int]] = defaultdict(set)
    for notif in notifications:
        if notif.membership_id is not None:
            mids_by_recipient[notif.recipient_id].add(notif.membership_id)
    if not mids_by_recipient:
        return {}

    mids_by_comm_alias: dict[str, set[int]] = defaultdict(set)
    for recipient_id, mids in mids_by_recipient.items():
        rev_alias = get_user_community_shard_alias(recipient_id, for_write=False)
        pairs = (
            UserCommunityMembership.objects.using(rev_alias)
            .filter(user_id=recipient_id, membership_id__in=mids)
            .values_list("membership_id", "community_id")
        )
        for membership_id, community_id in pairs:
            comm_alias = get_community_shard_alias(community_id, for_write=False)
            mids_by_comm_alias[comm_alias].add(membership_id)

    memberships_by_id: dict[int, CommunityMembership] = {}
    for comm_alias, mids in mids_by_comm_alias.items():
        for membership in CommunityMembership.objects.using(comm_alias).filter(id__in=mids):
            memberships_by_id[membership.id] = membership
    return memberships_by_id


def hydrate_and_filter_notifications(notifications: list[Notification]) -> list[Notification]:
    """Batch-load sender/photo/membership metadata and drop orphaned alerts."""
    if not notifications:
        return []

    senders_by_id = get_users_with_profiles_by_ids(
        n.sender_id for n in notifications if n.sender_id is not None
    )
    photo_ids = [n.photo_id for n in notifications if n.photo_id is not None]
    live_photo_ids = [pid for pid in photo_ids if not is_photo_deleted_tombstoned(pid)]
    photos_by_id = {p.id: p for p in get_photos_by_ids(live_photo_ids)} if live_photo_ids else {}
    memberships_by_id = _fetch_memberships_for_notifications(notifications)

    sender_field = Notification._meta.get_field("sender")
    photo_field = Notification._meta.get_field("photo")
    membership_field = Notification._meta.get_field("membership")
    filtered: list[Notification] = []
    for notif in notifications:
        if notif.type in _PHOTO_NOTIF_TYPES and notif.photo_id is not None:
            photo = photos_by_id.get(notif.photo_id)
            if photo is None:
                continue
            photo_field.set_cached_value(notif, photo)
        if notif.type == "community_invite" and notif.membership_id is not None:
            membership = memberships_by_id.get(notif.membership_id)
            if membership is None:
                continue
            membership_field.set_cached_value(notif, membership)
        if notif.sender_id is not None and notif.sender_id in senders_by_id:
            sender_field.set_cached_value(notif, senders_by_id[notif.sender_id])
        filtered.append(notif)
    return filtered


def get_unread_notification_count(user_id: int) -> int:
    """Return count of unread notifications for user_id without reverse FK access."""
    alias = get_notification_shard_alias(user_id, for_write=False)
    return Notification.objects.using(alias).filter(recipient_id=user_id, is_read=False).count()
