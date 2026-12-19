from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from bses import db_router
from newsfeed.management.commands.run_deletions_consumer import Command as DeletionsCommand
from notifications import services as notif_services
from notifications.models import Notification
from photos.models import Photo
from users.models import UserProfile


def _make_user(username: str) -> User:
    user = User.objects.create_user(username=f"{username}_uuid", password="password123")
    UserProfile.objects.create(
        user=user,
        username_display=username,
        first_name=username.title(),
        last_name="Notif",
    )
    return user


def _mock_shard_dbs() -> dict[str, dict]:
    dbs = {"default": settings.DATABASES["default"]}
    for idx in range(2):
        dbs[f"shard_{idx}"] = settings.DATABASES["default"]
        dbs[f"shard_{idx}_replica"] = settings.DATABASES["default"]
    return dbs


class NotificationsShardingTests(TestCase):
    def setUp(self):
        self.author = _make_user("nt_author")
        self.tagged = _make_user("nt_tagged")
        self.other = _make_user("nt_other")
        self.photo = Photo.objects.create(user=self.author, image="photos/n.jpg", caption="hi")

    def test_bulk_create_notifications_partitions_by_recipient_shard(self):
        events = [
            {
                "event_type": "photo_activity",
                "photo_id": self.photo.id,
                "actor_id": self.other.id,
                "notif_type": "photo_like",
                "verb": "liked",
            },
            {
                "event_type": "tagged",
                "object_type": "photo",
                "object_id": self.photo.id,
                "tagged_user_id": self.tagged.id,
                "tagger_id": self.author.id,
            },
        ]
        created = notif_services.bulk_create_notifications(events)
        self.assertEqual(created, 2)
        self.assertEqual(Notification.objects.count(), 2)

        dbs = _mock_shard_dbs()
        shard_map = db_router.build_logical_shard_map(2)
        with (
            patch.dict(settings.DATABASES, dbs, clear=True),
            override_settings(
                LOGICAL_SHARD_MAP=shard_map,
                SHARDING_READ_SOURCE="shards",
                SHARDING_WRITE_PRIMARY="shards",
            ),
        ):
            expected = db_router.get_shard_alias_for_key(self.author.id, for_write=True)
            self.assertEqual(
                notif_services.get_notification_shard_alias(self.author.id, for_write=True),
                expected,
            )
            self.assertEqual(
                notif_services.get_notification_shard_alias(self.author.id, for_write=False),
                f"{expected}_replica",
            )

    def test_cleanup_notifications_targets_author_and_tagged_users_only(self):
        author_notif = Notification.objects.create(
            recipient=self.author,
            sender=self.other,
            type="photo_like",
            message="liked",
            photo=self.photo,
        )
        tagged_notif = Notification.objects.create(
            recipient=self.tagged,
            sender=self.author,
            type="photo_tag",
            message="tagged",
            photo=self.photo,
        )
        unrelated_notif = Notification.objects.create(
            recipient=self.other,
            sender=self.author,
            type="photo_like",
            message="keep me",
            photo=self.photo,
        )

        payloads = [
            {
                "user_id": self.author.id,
                "photo_id": self.photo.id,
                "tagged_user_ids": [self.tagged.id],
            }
        ]
        deleted = notif_services.cleanup_notifications_for_deleted_photos(payloads)
        self.assertEqual(deleted, 2)
        self.assertFalse(Notification.objects.filter(id=author_notif.id).exists())
        self.assertFalse(Notification.objects.filter(id=tagged_notif.id).exists())
        self.assertTrue(Notification.objects.filter(id=unrelated_notif.id).exists())

    def test_hydrate_and_filter_drops_tombstoned_and_missing_photos(self):
        live_notif = Notification.objects.create(
            recipient=self.author,
            sender=self.other,
            type="photo_like",
            message="live",
            photo=self.photo,
        )
        stale_photo = Photo.objects.create(user=self.author, image="photos/gone.jpg", caption="x")
        stale_notif = Notification.objects.create(
            recipient=self.author,
            sender=self.other,
            type="photo_comment",
            message="stale",
            photo=stale_photo,
        )
        stale_photo_id = stale_photo.id
        stale_photo.delete()

        tomb_notif = Notification.objects.create(
            recipient=self.author,
            sender=self.other,
            type="photo_like",
            message="tombstoned",
            photo_id=self.photo.id,
        )

        with patch(
            "notifications.services.is_photo_deleted_tombstoned",
            side_effect=lambda pid: pid == self.photo.id,
        ):
            filtered = notif_services.hydrate_and_filter_notifications(
                [live_notif, stale_notif, tomb_notif]
            )
        self.assertEqual(filtered, [])

        bare_live = Notification.objects.get(id=live_notif.id)
        bare_stale = Notification.objects.get(id=stale_notif.id)
        with patch("notifications.services.is_photo_deleted_tombstoned", return_value=False):
            filtered = notif_services.hydrate_and_filter_notifications([bare_live, bare_stale])
        self.assertEqual([n.id for n in filtered], [live_notif.id])
        self.assertNotEqual(stale_photo_id, self.photo.id)
        with self.assertNumQueries(0):
            self.assertEqual(filtered[0].sender.profile.username_display, "nt_other")
            self.assertEqual(filtered[0].photo.id, self.photo.id)

    def test_notification_views_and_deletions_consumer(self):
        notif = Notification.objects.create(
            recipient=self.author,
            sender=self.other,
            type="photo_like",
            message="liked",
            photo=self.photo,
        )
        self.client.force_login(self.author)
        with patch("notifications.services.is_photo_deleted_tombstoned", return_value=False):
            list_resp = self.client.get(reverse("notification_list"))
        self.assertEqual(list_resp.status_code, 200)
        self.assertEqual([n.id for n in list_resp.context["page_obj"]], [notif.id])

        read_resp = self.client.post(reverse("mark_read", kwargs={"id": notif.id}))
        self.assertEqual(read_resp.status_code, 200)
        notif.refresh_from_db()
        self.assertTrue(notif.is_read)

        Notification.objects.create(
            recipient=self.author,
            sender=self.other,
            type="photo_comment",
            message="commented",
            photo=self.photo,
        )
        all_resp = self.client.post(reverse("mark_all_read"))
        self.assertEqual(all_resp.status_code, 200)
        self.assertEqual(notif_services.get_unread_notification_count(self.author.id), 0)

        cmd = DeletionsCommand()
        with (
            patch(
                "newsfeed.management.commands.run_deletions_consumer.bulk_invalidate_follower_feed_caches",
                return_value=1,
            ) as mock_inv,
            patch(
                "newsfeed.management.commands.run_deletions_consumer.cleanup_notifications_for_deleted_photos",
                return_value=2,
            ) as mock_clean,
        ):
            total = cmd.handle_payloads(
                [{"user_id": self.author.id, "photo_id": self.photo.id, "tagged_user_ids": []}]
            )
        self.assertEqual(total, 3)
        mock_inv.assert_called_once()
        mock_clean.assert_called_once()
