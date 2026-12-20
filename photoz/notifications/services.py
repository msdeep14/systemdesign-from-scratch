"""Notification business logic and Kafka consumer event ingestion."""

import logging
from collections import defaultdict
from typing import Any

from django.conf import settings
from django.contrib.auth.models import User
from django.db import transaction

from bses.db_router import get_default_db_alias, get_shard_alias_for_key, has_shards_configured
from communities.models import Community, CommunityMembership
from communities.services import get_communities_by_ids, get_community_shard_alias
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
        photo_alias = get_photo_shard_alias(photo_id, for_write=False)
        photo = Photo.objects.using(photo_alias).get(id=photo_id)
        actor = User.objects.select_related("profile").get(id=event["actor_id"])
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
        community = get_communities_by_ids([community_id]).get(community_id)
        if community is None:
            raise Community.DoesNotExist(f"Community {community_id} not found")
        target_user_id = event["target_user_id"]
        inviter = User.objects.select_related("profile").get(id=event["inviter_id"])
        comm_alias = get_community_shard_alias(community_id, for_write=False)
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
        tagger = User.objects.select_related("profile").get(id=event["tagger_id"])
        object_type = event.get("object_type", "photo")
        object_id = event["object_id"]

        notif_kwargs: dict[str, Any] = {
            "recipient_id": tagged_user_id,
            "sender_id": tagger.id,
            "type": f"{object_type}_tag",
            "message": f"{tagger.profile.first_name} tagged you in a {object_type}.",
        }
        if object_type == "photo":
            photo_alias = get_photo_shard_alias(object_id, for_write=False)
            Photo.objects.using(photo_alias).get(id=object_id)
            notif_kwargs["photo_id"] = object_id
        elif object_type == "story":
            story_alias = get_story_shard_alias(object_id, for_write=False)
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


def hydrate_and_filter_notifications(notifications: list[Notification]) -> list[Notification]:
    """Batch-load sender/photo metadata and drop notifications for deleted photos."""
    if not notifications:
        return []

    senders_by_id = get_users_with_profiles_by_ids(
        n.sender_id for n in notifications if n.sender_id is not None
    )
    photo_ids = [n.photo_id for n in notifications if n.photo_id is not None]
    live_photo_ids = [pid for pid in photo_ids if not is_photo_deleted_tombstoned(pid)]
    photos_by_id = {p.id: p for p in get_photos_by_ids(live_photo_ids)} if live_photo_ids else {}

    sender_field = Notification._meta.get_field("sender")
    photo_field = Notification._meta.get_field("photo")
    filtered: list[Notification] = []
    for notif in notifications:
        if notif.type in _PHOTO_NOTIF_TYPES and notif.photo_id is not None:
            photo = photos_by_id.get(notif.photo_id)
            if photo is None:
                continue
            photo_field.set_cached_value(notif, photo)
        if notif.sender_id is not None and notif.sender_id in senders_by_id:
            sender_field.set_cached_value(notif, senders_by_id[notif.sender_id])
        filtered.append(notif)
    return filtered


def get_unread_notification_count(user_id: int) -> int:
    """Return count of unread notifications for user_id without reverse FK access."""
    alias = get_notification_shard_alias(user_id, for_write=False)
    return Notification.objects.using(alias).filter(recipient_id=user_id, is_read=False).count()
