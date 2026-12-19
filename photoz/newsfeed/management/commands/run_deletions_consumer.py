"""Kafka Consumer daemon for Photo Deletion events."""

from bses.kafka import BaseKafkaConsumerCommand
from newsfeed.services import bulk_invalidate_follower_feed_caches
from notifications.services import cleanup_notifications_for_deleted_photos


class Command(BaseKafkaConsumerCommand):
    """Invalidate followers' feed caches and clean up notifications on photo deletions."""

    help = "Runs the Kafka Consumer Daemon for Photo Deletions (Newsfeed & Notification Cleanup)"
    topic_key = "deletions"
    group_id = "photoz-deletions-group"
    batch_size = 100
    payload_key_1 = "user_id"
    payload_key_2 = "photo_id"

    def handle_payloads(self, payloads: list[dict]) -> int:
        """Invalidate follower feed caches and delete notifications on targeted shards."""
        records = [
            (int(payload["user_id"]), int(payload.get("photo_id", 0)))
            for payload in payloads
            if payload.get("user_id") is not None
        ]
        invalidated = bulk_invalidate_follower_feed_caches(records)
        cleaned = cleanup_notifications_for_deleted_photos(payloads)
        return invalidated + cleaned

    def persist_records(self, records: list[tuple[int, int]]) -> int:
        """Invalidate follower feed caches in Redis."""
        return bulk_invalidate_follower_feed_caches(records)
