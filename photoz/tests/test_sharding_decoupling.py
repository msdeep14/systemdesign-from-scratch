import importlib
import os
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import connection
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from bses import db_router, id_generator
from bses import settings as bses_settings
from communities.models import Community, CommunityMembership
from notifications.context_processors import unread_count
from notifications.models import Notification
from photos.models import Comment, Like, Photo, PhotoTag
from photos.signals import photo_deleted
from photos.utils import photo_upload_path
from stories.models import Story
from users.models import UserProfile


def _create_user_with_profile(username: str) -> User:
    user = User.objects.create_user(username=f"{username}_uuid", password="password123")
    UserProfile.objects.create(
        user=user,
        username_display=username,
        first_name=username.title(),
        last_name="Tester",
    )
    return user


class ShardingDecouplingTests(TestCase):
    def setUp(self):
        self.author = _create_user_with_profile("author777")
        self.viewer = _create_user_with_profile("viewer99")

    def test_snowflake_pks_generated_with_single_insert(self):
        expected_bucket = db_router.get_logical_shard_for_key(self.author.id)

        with CaptureQueriesContext(connection) as ctx:
            photo = Photo(user=self.author, image="photos/sample.jpg", caption="hello #tag")
            photo.save()

        self.assertEqual(len(ctx), 1)
        self.assertTrue(ctx[0]["sql"].lstrip().startswith("INSERT"))
        self.assertGreaterEqual(photo.id, id_generator.LEGACY_ID_CUTOFF)
        self.assertEqual(id_generator.extract_logical_shard(photo.id), expected_bucket)

        story = Story.objects.create(user=self.author, image="stories/sample.jpg", caption="hi")
        self.assertGreaterEqual(story.id, id_generator.LEGACY_ID_CUTOFF)
        self.assertEqual(id_generator.extract_logical_shard(story.id), expected_bucket)
        self.assertGreater(story.expires_at, timezone.now() + timedelta(hours=23))

        community = Community.objects.create(name="Builders", creator=self.author)
        self.assertGreaterEqual(community.id, id_generator.LEGACY_ID_CUTOFF)
        self.assertIn(
            id_generator.extract_logical_shard(community.id),
            range(db_router.LOGICAL_SHARD_COUNT),
        )

    def test_seed_write_scale_assigns_snowflake_ids(self):
        call_command("seed_write_scale_photos", users=2, photos=4, batch_size=2)
        seeded = list(Photo.objects.filter(image__startswith="photos/seed/"))
        self.assertEqual(len(seeded), 4)
        for photo in seeded:
            self.assertGreaterEqual(photo.id, id_generator.LEGACY_ID_CUTOFF)
            self.assertEqual(
                id_generator.extract_logical_shard(photo.id),
                db_router.get_logical_shard_for_key(photo.user_id),
            )

    def test_cross_db_do_nothing_and_same_shard_cascade_isolation(self):
        photo = Photo.objects.create(user=self.author, image="photos/a.jpg", caption="c")
        Like.objects.create(user=self.viewer, photo=photo)
        Comment.objects.create(user=self.viewer, photo=photo, text="nice")
        PhotoTag.objects.create(photo=photo, user=self.viewer)
        notif = Notification.objects.create(
            recipient=self.author,
            sender=self.viewer,
            type="photo_like",
            message="liked",
            photo=photo,
        )

        photo_id = photo.id
        photo.delete()

        self.assertFalse(Like.objects.filter(photo_id=photo_id).exists())
        self.assertFalse(Comment.objects.filter(photo_id=photo_id).exists())
        self.assertFalse(PhotoTag.objects.filter(photo_id=photo_id).exists())
        notif.refresh_from_db()
        self.assertEqual(notif.photo_id, photo_id)

        other_photo = Photo.objects.create(user=self.author, image="photos/b.jpg", caption="keep")
        story = Story.objects.create(user=self.author, image="stories/b.jpg")
        community = Community.objects.create(name="Stay", creator=self.author)
        author_id = self.author.id

        self.author.delete()

        self.assertTrue(Photo.objects.filter(id=other_photo.id, user_id=author_id).exists())
        self.assertTrue(Story.objects.filter(id=story.id, user_id=author_id).exists())
        self.assertTrue(Community.objects.filter(id=community.id, creator_id=author_id).exists())

    def test_lazy_str_and_upload_path_avoid_extra_queries(self):
        photo = Photo.objects.create(user=self.author, image="photos/a.jpg", caption="c")
        tag = PhotoTag.objects.create(photo=photo, user=self.viewer)
        story = Story.objects.create(user=self.author, image="stories/a.jpg")
        community = Community.objects.create(name="Group", creator=self.author)
        membership = CommunityMembership.objects.create(
            community=community, user=self.viewer, role="member", status="accepted"
        )
        notif = Notification.objects.create(
            recipient=self.author,
            sender=self.viewer,
            type="photo_like",
            message="liked",
            photo=photo,
        )

        # Re-fetch bare instances so FK caches are empty before testing __str__ and upload path.
        bare_photo = Photo.objects.get(id=photo.id)
        bare_tag = PhotoTag.objects.get(id=tag.id)
        bare_story = Story.objects.get(id=story.id)
        bare_membership = CommunityMembership.objects.get(id=membership.id)
        bare_notif = Notification.objects.get(id=notif.id)

        with self.assertNumQueries(0):
            self.assertIn(str(self.author.id), str(bare_photo))
            self.assertIn(str(self.viewer.id), str(bare_tag))
            self.assertIn(str(self.author.id), str(bare_story))
            self.assertIn(str(community.id), str(bare_membership))
            self.assertIn(str(self.author.id), str(bare_notif))
            path = photo_upload_path(Photo(user_id=777), "pic.jpg")
            self.assertTrue(path.startswith("photos/777/photo_"))

    def test_delete_photo_emits_photo_id_and_decoupled_views_work(self):
        community = Community.objects.create(name="Street", creator=self.author)
        CommunityMembership.objects.create(
            community=community, user=self.author, role="creator", status="accepted"
        )
        public_photo = Photo.objects.create(
            user=self.author, image="photos/pub.jpg", caption="hello #street"
        )
        comm_photo = Photo.objects.create(
            user=self.author, community=community, image="photos/comm.jpg", caption="in group"
        )
        Like.objects.create(user=self.viewer, photo=public_photo)
        Notification.objects.create(
            recipient=self.viewer,
            sender=self.author,
            type="photo_like",
            message="msg",
            photo=public_photo,
        )

        request = RequestFactory().get("/")
        request.user = self.viewer
        self.assertEqual(unread_count(request), {"unread_count": 1})

        self.client.force_login(self.viewer)
        profile_resp = self.client.get(
            reverse("profile", kwargs={"username": self.author.profile.username_display})
        )
        self.assertEqual(profile_resp.status_code, 200)
        self.assertEqual([p.id for p in profile_resp.context["photos"]], [public_photo.id])

        with (
            patch("newsfeed.views.get_cached_feed", return_value=[public_photo.id]),
            patch("newsfeed.views.get_feed_stories_grouped", return_value={}),
        ):
            feed_resp = self.client.get(reverse("newsfeed"))
        self.assertEqual(feed_resp.status_code, 200)
        self.assertEqual(feed_resp.context["liked_photo_ids"], {public_photo.id})

        search_resp = self.client.get(reverse("search"), {"q": "#street"})
        self.assertEqual(search_resp.status_code, 200)
        self.assertEqual(search_resp.context["liked_photo_ids"], {public_photo.id})

        self.client.force_login(self.author)
        comm_resp = self.client.get(reverse("community_detail", kwargs={"id": community.id}))
        self.assertEqual(comm_resp.status_code, 200)
        self.assertEqual([p.id for p in comm_resp.context["photos"]], [comm_photo.id])

        captured: list[dict] = []

        def _capture_deleted(sender, **kwargs):
            captured.append(kwargs)

        photo_deleted.connect(_capture_deleted)
        try:
            with (
                patch("photos.views.invalidate_cache"),
                patch("newsfeed.signals.invalidate_feed_cache"),
                patch("newsfeed.signals.publish_kafka_event") as mock_publish,
            ):
                del_resp = self.client.post(reverse("delete_photo", kwargs={"id": public_photo.id}))
        finally:
            photo_deleted.disconnect(_capture_deleted)

        self.assertEqual(del_resp.status_code, 302)
        self.assertFalse(Photo.objects.filter(id=public_photo.id).exists())
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]["photo_id"], public_photo.id)
        mock_publish.assert_called_once_with(
            "deletions",
            {"user_id": self.author.id, "photo_id": public_photo.id},
            key=str(self.author.id),
        )

    def test_sharding_migration_flags_load_from_env(self):
        with patch.dict(
            os.environ,
            {
                "SHARDING_WRITE_PRIMARY": "shards",
                "SHARDING_DUAL_WRITE": "True",
                "SHARDING_READ_SOURCE": "shards",
                "SHARDING_SHADOW_READ_PCT": "150",
            },
            clear=False,
        ):
            reloaded = importlib.reload(bses_settings)
            try:
                self.assertEqual(reloaded.SHARDING_WRITE_PRIMARY, "shards")
                self.assertTrue(reloaded.SHARDING_DUAL_WRITE)
                self.assertEqual(reloaded.SHARDING_READ_SOURCE, "shards")
                self.assertEqual(reloaded.SHARDING_SHADOW_READ_PCT, 100)
            finally:
                importlib.reload(bses_settings)
