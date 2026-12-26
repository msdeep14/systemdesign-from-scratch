"""Isolated multi-DB sharding E2E tests (run with TEST_ISOLATED_SHARDS=1)."""

import os
import tempfile
from io import BytesIO
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from PIL import Image

from bses import db_router
from communities.models import Community, CommunityMembership
from communities.services import get_community_shard_alias, sync_user_community_membership
from notifications.models import Notification
from notifications.services import bulk_create_notifications, get_notification_shard_alias
from photos.models import Photo
from photos.services import bulk_record_likes, get_feed_photo_ids, get_photo_shard_alias
from stories.models import Story
from stories.services import get_user_story_shard_alias
from users.management.commands.run_user_deletions_consumer import cleanup_deleted_user_data
from users.models import UserProfile
from users.services import (
    bulk_record_follows,
    get_user_shard_alias,
    reserve_username,
)

ISOLATED_SHARDS_ENABLED = (
    os.environ.get("TEST_ISOLATED_SHARDS") == "1"
    and db_router.has_shards_configured()
    and len(db_router.get_configured_shard_aliases()) >= 2
)


def _make_jpeg_upload(name: str = "test.jpg") -> SimpleUploadedFile:
    buf = BytesIO()
    Image.new("RGB", (16, 16), color=(120, 140, 160)).save(buf, format="JPEG")
    buf.seek(0)
    return SimpleUploadedFile(name, buf.read(), content_type="image/jpeg")


def _generate_user_id_for_alias(target_alias: str) -> int:
    for _ in range(500):
        uid = db_router.generate_random_entity_id()
        if db_router.get_shard_alias_for_entity(uid, for_write=True) == target_alias:
            return uid
    raise RuntimeError(f"Could not generate Snowflake ID targeting {target_alias}")


@skipUnless(
    ISOLATED_SHARDS_ENABLED,
    "Set TEST_ISOLATED_SHARDS=1 with at least 2 DB_SHARD_HOSTS to run isolated shard tests.",
)
class IsolatedMultiDbShardingTests(TransactionTestCase):
    databases = "__all__"

    def setUp(self):
        shard_a, shard_b = db_router.get_configured_shard_aliases()[:2]

        self.legacy_user = User.objects.db_manager("default").create_user(
            username="iso_legacy_uuid", password="Str0ngPass!99"
        )
        UserProfile.objects.using("default").create(
            user=self.legacy_user, username_display="iso_legacy", first_name="Legacy"
        )
        Photo.objects.using("default").create(
            id=42, user=self.legacy_user, image="photos/legacy.jpg", caption="#legacy"
        )

        uid_a = _generate_user_id_for_alias(shard_a)
        self.user_a = User.objects.db_manager(shard_a).create_user(
            id=uid_a, username="iso_a_uuid", password="Str0ngPass!99"
        )
        UserProfile.objects.using(shard_a).create(
            user=self.user_a, username_display="iso_alice", first_name="Alice"
        )
        reserve_username("iso_alice", uid_a)

        uid_b = _generate_user_id_for_alias(shard_b)
        self.user_b = User.objects.db_manager(shard_b).create_user(
            id=uid_b, username="iso_b_uuid", password="Str0ngPass!99"
        )
        UserProfile.objects.using(shard_b).create(
            user=self.user_b, username_display="iso_bob", first_name="Bob"
        )
        reserve_username("iso_bob", uid_b)

        self.comm_id = db_router.generate_random_entity_id()
        comm_alias = get_community_shard_alias(self.comm_id, for_write=True)
        Community.objects.using(comm_alias).create(
            id=self.comm_id, name="IsoGroup", creator_id=uid_a
        )
        creator_membership = CommunityMembership.objects.using(comm_alias).create(
            community_id=self.comm_id, user_id=uid_a, role="creator", status="accepted"
        )
        sync_user_community_membership(
            uid_a, self.comm_id, creator_membership.id, "creator", "accepted"
        )
        self.bob_membership = CommunityMembership.objects.using(comm_alias).create(
            community_id=self.comm_id, user_id=uid_b, role="member", status="pending"
        )
        sync_user_community_membership(
            uid_b, self.comm_id, self.bob_membership.id, "member", "pending"
        )

    def _exercise_secondary_routes(self, uid_a: int, photo_id: int) -> None:
        self.assertEqual(self.client.get(reverse("search_users_json") + "?q=iso_").status_code, 200)
        self.assertEqual(
            self.client.post(
                reverse("upload_story"), {"image": _make_jpeg_upload("s.jpg"), "caption": "hi"}
            ).status_code,
            302,
        )
        story = Story.objects.using(get_user_story_shard_alias(uid_a, for_write=True)).first()
        self.assertContains(self.client.get(reverse("view_story", kwargs={"id": story.id})), "hi")
        self.assertEqual(
            self.client.post(
                reverse("create_community"), {"name": "NewComm", "description": "desc"}
            ).status_code,
            302,
        )
        self.assertEqual(
            self.client.post(
                reverse("invite_member", kwargs={"id": self.comm_id}),
                {"username": "iso_legacy"},
            ).status_code,
            302,
        )
        self.assertEqual(
            self.client.post(reverse("toggle_follow", kwargs={"username": "iso_bob"})).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(reverse("toggle_like", kwargs={"id": photo_id})).status_code, 200
        )
        self.assertEqual(
            self.client.post(
                reverse("add_comment", kwargs={"id": photo_id}), {"text": "nice shot"}
            ).status_code,
            200,
        )
        self.assertContains(
            self.client.get(reverse("photo_detail", kwargs={"id": photo_id})), "nice shot"
        )

    def _exercise_bob_and_cleanup(self, uid_b: int, photo_id: int) -> None:
        self.client.force_login(self.user_b, backend="bses.auth_backend.ShardedAuthBackend")
        self.assertEqual(
            self.client.post(
                reverse("respond_invitation", kwargs={"id": self.bob_membership.id}),
                {"action": "accept"},
            ).status_code,
            302,
        )
        self.assertContains(self.client.get(reverse("notification_list")), "invited you")
        bob_notif = (
            Notification.objects.using(get_notification_shard_alias(uid_b, for_write=True))
            .filter(recipient_id=uid_b)
            .first()
        )
        self.assertEqual(
            self.client.post(reverse("mark_read", kwargs={"id": bob_notif.id})).status_code, 200
        )
        self.assertEqual(self.client.post(reverse("mark_all_read")).status_code, 200)
        self.assertContains(
            self.client.get(reverse("profile", kwargs={"username": "iso_legacy"})), "iso_legacy"
        )
        self.assertEqual(self.client.post(reverse("logout")).status_code, 302)

        self.client.force_login(self.user_a, backend="bses.auth_backend.ShardedAuthBackend")
        self.assertEqual(
            self.client.post(reverse("delete_photo", kwargs={"id": photo_id})).status_code, 302
        )
        with override_settings(SHARDING_READ_SOURCE="default"):
            self.assertIsInstance(get_feed_photo_ids(self.legacy_user.id, [], []), list)

        self.client.force_login(self.user_b, backend="bses.auth_backend.ShardedAuthBackend")
        del_resp = self.client.post(reverse("delete_account", kwargs={"username": "iso_bob"}))
        self.assertEqual(del_resp.status_code, 302)
        self.assertGreaterEqual(cleanup_deleted_user_data(uid_b), 1)

    def test_mixed_legacy_and_snowflake_views_and_consumers(self):
        uid_a = self.user_a.id
        uid_b = self.user_b.id
        with (
            tempfile.TemporaryDirectory() as media_dir,
            override_settings(
                SHARDING_READ_SOURCE="shards",
                SHARDING_WRITE_PRIMARY="shards",
                USE_S3=False,
                MEDIA_ROOT=media_dir,
            ),
            patch("photos.views.publish_kafka_event"),
            patch("users.views.publish_kafka_event"),
            patch("notifications.signals.publish_kafka_event"),
            patch("newsfeed.signals.publish_kafka_event"),
            patch("photos.views.invalidate_cache"),
        ):
            self.client.force_login(self.user_a, backend="bses.auth_backend.ShardedAuthBackend")
            self.assertEqual(self.client.get(reverse("newsfeed")).status_code, 200)
            self.assertContains(self.client.get(reverse("list_communities")), "IsoGroup")
            self.assertContains(
                self.client.get(reverse("community_detail", kwargs={"id": self.comm_id})),
                "iso_alice",
            )
            self.assertEqual(
                self.client.get(f"{reverse('upload_photo')}?community={self.comm_id}").status_code,
                200,
            )
            self.assertEqual(
                self.client.get(f"{reverse('upload_photo')}?community=notanint").status_code, 404
            )
            upload_resp = self.client.post(
                reverse("upload_photo"),
                {"image": _make_jpeg_upload(), "caption": "#hello @iso_bob"},
            )
            self.assertEqual(upload_resp.status_code, 302)
            self.assertEqual(
                self.client.post(
                    reverse("edit_profile", kwargs={"username": "iso_alice"}),
                    {"first_name": "AliceEdited", "last_name": "S", "bio": "hi", "interests": ""},
                ).status_code,
                302,
            )
            self.assertContains(self.client.get(reverse("newsfeed")), "AliceEdited")
            self.assertContains(self.client.get(reverse("search") + "?q=%23hello"), "#hello")
            self.assertContains(self.client.get(reverse("search") + "?q=iso_"), "iso_alice")

            photo_alias = get_photo_shard_alias(
                Photo.objects.using(db_router.get_shard_alias_for_key(uid_a)).first().id
            )
            photo = Photo.objects.using(photo_alias).first()
            self.assertContains(
                self.client.get(reverse("photo_detail", kwargs={"id": photo.id})), "#hello"
            )
            self._exercise_secondary_routes(uid_a, photo.id)

            bulk_record_follows([(uid_b, uid_a), (self.legacy_user.id, uid_a)])
            bulk_record_likes([(photo.id, uid_b)])
            created = bulk_create_notifications(
                [
                    {
                        "event_type": "photo_activity",
                        "photo_id": photo.id,
                        "actor_id": uid_b,
                        "notif_type": "photo_like",
                        "verb": "liked",
                    },
                    {
                        "event_type": "member_invited",
                        "community_id": self.comm_id,
                        "target_user_id": uid_b,
                        "inviter_id": uid_a,
                        "membership_id": self.bob_membership.id,
                    },
                    {
                        "event_type": "tagged",
                        "object_type": "photo",
                        "object_id": photo.id,
                        "tagger_id": uid_a,
                        "tagged_user_id": uid_b,
                    },
                ]
            )
            self.assertEqual(created, 3)

            call_command("backfill_follower_counts")
            alice_alias = get_user_shard_alias(uid_a, for_write=True)
            alice_profile = UserProfile.objects.using(alice_alias).get(user_id=uid_a)
            self.assertEqual(alice_profile.follower_count, 2)

            self._exercise_bob_and_cleanup(uid_b, photo.id)
