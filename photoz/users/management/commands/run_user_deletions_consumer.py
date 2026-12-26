"""Kafka Consumer daemon for User Account Deletion events."""

from bses.db_router import get_active_shard_aliases, get_shard_alias_for_key
from bses.kafka import BaseKafkaConsumerCommand
from communities.models import CommunityMembership, UserCommunityMembership
from notifications.models import Notification
from photos.models import Comment, Like, Photo, PhotoTag
from stories.models import Story
from users.models import Follow, FollowByFollowing


def cleanup_deleted_user_data(user_id: int) -> int:
    """Remove sharded records owned by or referencing a deleted user across shards."""
    # shortcut: full shard sweep for cross-owner edges (likes/comments/tags/memberships)
    # runs only on rare account deletions; replace with user-indexed tables at large shard counts.
    deleted = 0
    key_alias = get_shard_alias_for_key(user_id, for_write=True)
    for model, field in (
        (Follow, "follower_id"),
        (FollowByFollowing, "following_id"),
        (Photo, "user_id"),
        (Story, "user_id"),
        (Notification, "recipient_id"),
        (UserCommunityMembership, "user_id"),
    ):
        count, _ = model.objects.using(key_alias).filter(**{field: user_id}).delete()
        deleted += count

    for alias in get_active_shard_aliases(for_write=True):
        for model, field in (
            (FollowByFollowing, "follower_id"),
            (Follow, "following_id"),
            (Like, "user_id"),
            (Comment, "user_id"),
            (PhotoTag, "user_id"),
            (CommunityMembership, "user_id"),
        ):
            count, _ = model.objects.using(alias).filter(**{field: user_id}).delete()
            deleted += count
    return deleted


class Command(BaseKafkaConsumerCommand):
    """Consume user_deletions events and clean up sharded data owned by deleted users."""

    help = "Runs the Kafka Consumer Daemon for User Account Deletions"
    topic_key = "user_deletions"
    group_id = "photoz-user-deletions-group"
    batch_size = 100

    def handle_payloads(self, payloads: list[dict]) -> int:
        """Delete sharded rows for each deleted user_id payload."""
        total = 0
        for payload in payloads:
            user_id = payload.get("user_id")
            if user_id is not None:
                total += cleanup_deleted_user_data(int(user_id))
        return total

    def persist_records(self, records: list[tuple[int, int]]) -> int:
        """Unused as handle_payloads is overridden for single-key deletion events."""
        return 0
