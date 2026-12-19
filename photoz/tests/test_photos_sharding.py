from unittest.mock import MagicMock, patch

from django.conf import settings
from django.contrib.auth.models import User
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from bses import db_router
from communities.models import Community
from photos import services as photo_services
from photos.models import Comment, Photo, PhotoTag
from photos.signals import photo_deleted
from users.models import UserProfile


def _make_user(username: str) -> User:
    user = User.objects.create_user(username=f"{username}_uuid", password="password123")
    UserProfile.objects.create(
        user=user,
        username_display=username,
        first_name=username.title(),
        last_name="Test",
    )
    return user


def _mock_shard_dbs() -> dict[str, dict]:
    dbs = {"default": settings.DATABASES["default"]}
    for idx in range(2):
        dbs[f"shard_{idx}"] = settings.DATABASES["default"]
        dbs[f"shard_{idx}_replica"] = settings.DATABASES["default"]
    return dbs


class PhotosShardingTests(TestCase):
    def setUp(self):
        self.author = _make_user("sh_author")
        self.other = _make_user("sh_other")
        self.community = Community.objects.create(name="ShardedGroup", creator=self.author)

    def test_batch_hydration_avoids_extra_queries(self):
        photo = Photo.objects.create(
            user=self.author,
            community=self.community,
            image="photos/h.jpg",
            caption="hydrate",
        )
        comment = Comment.objects.create(user=self.other, photo=photo, text="great")
        tag = PhotoTag.objects.create(photo=photo, user=self.other)

        bare_photo = Photo.objects.get(id=photo.id)
        bare_comment = Comment.objects.get(id=comment.id)
        bare_tag = PhotoTag.objects.get(id=tag.id)

        photo_services.hydrate_photos_metadata([bare_photo])
        photo_services.hydrate_comments_metadata([bare_comment])
        tagged_users = photo_services.hydrate_photo_tags_users([bare_tag])

        with self.assertNumQueries(0):
            self.assertEqual(bare_photo.user.profile.username_display, "sh_author")
            self.assertEqual(bare_photo.community.name, "ShardedGroup")
            self.assertEqual(bare_comment.user.profile.username_display, "sh_other")
            self.assertEqual([u.profile.username_display for u in tagged_users], ["sh_other"])

    def test_legacy_photo_shard_resolution_and_tombstone(self):
        dbs = _mock_shard_dbs()
        shard_map = db_router.build_logical_shard_map(2)
        mock_redis = MagicMock()
        mock_redis.get.return_value = "1"
        mock_redis.exists.return_value = True

        with (
            patch.dict(settings.DATABASES, dbs, clear=True),
            override_settings(
                LOGICAL_SHARD_MAP=shard_map,
                SHARDING_READ_SOURCE="shards",
                SHARDING_WRITE_PRIMARY="shards",
            ),
            patch("photos.services.redis_client", mock_redis),
        ):
            expected_shard = shard_map[1]
            self.assertEqual(
                photo_services.get_photo_shard_alias(42, for_write=True),
                f"shard_{expected_shard}",
            )
            photo_services.mark_photo_deleted_tombstone(999, ttl=120)
            mock_redis.setex.assert_any_call("photo:deleted:999", 120, "1")
            mock_redis.delete.assert_any_call("photo:999:data")
            self.assertTrue(photo_services.is_photo_deleted_tombstoned(999))

    def test_delete_photo_emits_tagged_user_ids_and_sets_tombstone(self):
        photo = Photo.objects.create(user=self.author, image="photos/del.jpg", caption="bye")
        PhotoTag.objects.create(photo=photo, user=self.other)
        captured: list[dict] = []

        def _capture(sender, **kwargs):
            captured.append(kwargs)

        self.client.force_login(self.author)
        photo_deleted.connect(_capture)
        try:
            with (
                patch("photos.views.invalidate_cache"),
                patch("photos.views.mark_photo_deleted_tombstone") as mock_tomb,
                patch("newsfeed.signals.invalidate_feed_cache"),
                patch("newsfeed.signals.publish_kafka_event") as mock_pub,
            ):
                resp = self.client.post(reverse("delete_photo", kwargs={"id": photo.id}))
        finally:
            photo_deleted.disconnect(_capture)

        self.assertEqual(resp.status_code, 302)
        mock_tomb.assert_called_once_with(photo.id)
        self.assertEqual(captured[0]["tagged_user_ids"], [self.other.id])
        mock_pub.assert_called_once_with(
            "deletions",
            {
                "user_id": self.author.id,
                "photo_id": photo.id,
                "tagged_user_ids": [self.other.id],
            },
            key=str(self.author.id),
        )

    def test_bulk_record_likes_partitions_transactions_per_shard(self):
        p1 = Photo.objects.create(user=self.author, image="photos/p1.jpg", caption="one")
        p2 = Photo.objects.create(user=self.other, image="photos/p2.jpg", caption="two")
        dbs = _mock_shard_dbs()
        shard_map = db_router.build_logical_shard_map(2)
        mock_redis = MagicMock()
        mock_redis.exists.return_value = False

        atomic_aliases: list[str] = []
        real_atomic = photo_services.transaction.atomic

        def _spy_atomic(using=None, **kwargs):
            atomic_aliases.append(using)
            return real_atomic(using="default", **kwargs)

        with (
            patch.dict(settings.DATABASES, dbs, clear=True),
            override_settings(
                LOGICAL_SHARD_MAP=shard_map,
                SHARDING_WRITE_PRIMARY="shards",
                SHARDING_READ_SOURCE="shards",
            ),
            patch("photos.services.redis_client", mock_redis),
            patch("photos.services.get_photo_shard_alias", side_effect=["shard_0", "shard_1"]),
            patch("photos.services.transaction.atomic", side_effect=_spy_atomic),
            patch("photos.services.Like.objects.using") as mock_like_using,
            patch("photos.services.Photo.objects.using") as mock_photo_using,
        ):
            mock_like_using.return_value.filter.return_value.values_list.return_value = []
            recorded = photo_services.bulk_record_likes(
                [(p1.id, self.other.id), (p2.id, self.author.id)]
            )

        self.assertEqual(recorded, 2)
        self.assertEqual(set(atomic_aliases), {"shard_0", "shard_1"})
        self.assertEqual(mock_photo_using.call_count, 2)

    def test_search_photos_by_hashtag_pagination(self):
        for i in range(3):
            Photo.objects.create(
                user=self.author, image=f"photos/s{i}.jpg", caption=f"post {i} #sunset"
            )
        Photo.objects.create(
            user=self.author,
            community=self.community,
            image="photos/priv.jpg",
            caption="hidden #sunset",
        )

        page1, total = photo_services.search_photos_by_hashtag("#sunset", self.other.id, [], 1, 2)
        self.assertEqual(total, 3)
        self.assertEqual(len(page1), 2)
        page2, _ = photo_services.search_photos_by_hashtag("#sunset", self.other.id, [], 2, 2)
        self.assertEqual(len(page2), 1)
        self.assertEqual(page1[0].user.profile.username_display, "sh_author")

    def test_migrate_photos_command_validates_and_dry_runs(self):
        with self.assertRaises(CommandError):
            call_command("migrate_photos_to_shards")

        Photo.objects.create(user=self.author, image="photos/m.jpg", caption="migrate")
        dbs = _mock_shard_dbs()
        shard_map = db_router.build_logical_shard_map(2)
        with (
            patch.dict(settings.DATABASES, dbs, clear=True),
            override_settings(LOGICAL_SHARD_MAP=shard_map),
        ):
            call_command(
                "migrate_photos_to_shards", "--dry-run", "--batch-size", "1", "--sleep-ms", "0"
            )
