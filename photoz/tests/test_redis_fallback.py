from unittest.mock import MagicMock, patch

from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from redis.sentinel import MasterNotFoundError

from newsfeed.services import push_to_feed_cache_bulk
from photos.models import Like, Photo
from photos.services import (
    bulk_record_likes,
    get_cached_photo,
    get_photo_likes_count,
    is_photo_liked_by_user,
    toggle_photo_like_redis,
)
from users.models import UserProfile
from users.services import (
    decrement_follower_count_redis,
    get_follower_count,
    increment_follower_count_redis,
)


def _failing_redis_client(error: Exception | None = None) -> MagicMock:
    err = error or MasterNotFoundError("No master found for 'mymaster'")
    client = MagicMock()
    for method in ("get", "set", "setex", "setnx", "exists", "sismember", "sadd", "incr", "decr"):
        getattr(client, method).side_effect = err
    client.pipeline.return_value.execute.side_effect = err
    return client


class RedisFallbackTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="viewer_uuid", password="password123")
        self.user_profile = UserProfile.objects.create(
            user=self.user,
            username_display="viewer",
            first_name="Viewer",
            last_name="User",
            follower_count=3,
        )
        self.uploader = User.objects.create_user(username="uploader_uuid", password="password123")
        self.uploader_profile = UserProfile.objects.create(
            user=self.uploader,
            username_display="uploader",
            first_name="Upload",
            last_name="Owner",
            follower_count=7,
        )
        self.photo = Photo.objects.create(
            user=self.uploader,
            image="photos/test.jpg",
            caption="Test caption",
            likes_count=5,
        )
        self.other_photo = Photo.objects.create(
            user=self.uploader,
            image="photos/other.jpg",
            caption="Other caption",
            likes_count=2,
        )

    def test_profile_view_renders_from_db_when_redis_down(self):
        failing_client = _failing_redis_client()
        with patch("users.services.cache_service.get_client", return_value=failing_client):
            response = self.client.get(reverse("profile", kwargs={"username": "uploader"}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "7")
        self.assertNotContains(response, "Something went wrong")

    def test_get_follower_count_returns_db_count_on_redis_error(self):
        failing_client = _failing_redis_client()
        with patch("users.services.cache_service.get_client", return_value=failing_client):
            count = get_follower_count(self.uploader.id, 7)

        self.assertEqual(count, 7)
        self.assertNotEqual(count, 0)

    def test_follower_counter_writes_do_not_raise_when_redis_down(self):
        failing_client = _failing_redis_client()
        with patch("users.services.cache_service.get_client", return_value=failing_client):
            increment_follower_count_redis(self.uploader.id)
            decrement_follower_count_redis(self.uploader.id)

        self.assertEqual(failing_client.incr.call_count, 1)
        self.assertEqual(failing_client.decr.call_count, 1)

    def test_photo_detail_renders_from_db_when_redis_down(self):
        Like.objects.create(user=self.user, photo=self.photo)
        self.client.force_login(self.user)
        failing_client = _failing_redis_client()

        with (
            patch("photos.services.cache_service.get_client", return_value=failing_client),
            patch("users.services.cache_service.get_client", return_value=failing_client),
        ):
            response = self.client.get(reverse("photo_detail", kwargs={"id": self.photo.id}))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["has_liked"])
        self.assertEqual(response.context["likes_count"], 5)
        self.assertNotContains(response, "Something went wrong")

    def test_get_photo_likes_count_returns_db_count_on_redis_error(self):
        failing_client = _failing_redis_client()
        with patch("photos.services.cache_service.get_client", return_value=failing_client):
            count = get_photo_likes_count(self.photo.id, 5)

        self.assertEqual(count, 5)
        self.assertNotEqual(count, 0)

    def test_is_photo_liked_by_user_falls_back_to_db_on_read_and_write_errors(self):
        Like.objects.create(user=self.user, photo=self.photo)
        failing_client = _failing_redis_client()

        with patch("photos.services.cache_service.get_client", return_value=failing_client):
            self.assertTrue(is_photo_liked_by_user(self.photo.id, self.user.id))
            self.assertFalse(is_photo_liked_by_user(self.other_photo.id, self.user.id))

        miss_read_client = MagicMock()
        miss_read_client.exists.return_value = False
        failing_write_client = _failing_redis_client()

        with patch(
            "photos.services.cache_service.get_client",
            side_effect=lambda deployment="core", for_write=False: (
                failing_write_client if for_write else miss_read_client
            ),
        ):
            self.assertTrue(is_photo_liked_by_user(self.photo.id, self.user.id))
            self.assertFalse(is_photo_liked_by_user(self.other_photo.id, self.user.id))

    def test_toggle_photo_like_redis_falls_back_to_db_when_redis_down(self):
        failing_client = _failing_redis_client()
        with patch("photos.services.cache_service.get_client", return_value=failing_client):
            has_liked, likes_count = toggle_photo_like_redis(self.photo.id, self.user.id, 5)

        self.assertTrue(has_liked)
        self.assertEqual(likes_count, 6)

        Like.objects.create(user=self.user, photo=self.photo)
        with patch("photos.services.cache_service.get_client", return_value=failing_client):
            has_liked, likes_count = toggle_photo_like_redis(self.photo.id, self.user.id, 5)

        self.assertFalse(has_liked)
        self.assertEqual(likes_count, 4)

    def test_get_cached_photo_falls_back_to_db_when_redis_down(self):
        failing_client = _failing_redis_client()
        with patch("photos.services.cache_service.get_client", return_value=failing_client):
            data = get_cached_photo(self.photo.id)
            missing = get_cached_photo(999999)

        self.assertIsNotNone(data)
        self.assertEqual(data["id"], self.photo.id)
        self.assertIsNone(missing)

    def test_bulk_record_likes_persists_db_when_redis_down(self):
        failing_client = _failing_redis_client()
        with patch("photos.services.cache_service.get_client", return_value=failing_client):
            recorded = bulk_record_likes([(self.photo.id, self.user.id)])

        self.photo.refresh_from_db()
        self.assertEqual(recorded, 1)
        self.assertTrue(Like.objects.filter(photo=self.photo, user=self.user).exists())
        self.assertEqual(self.photo.likes_count, 6)

    def test_push_to_feed_cache_bulk_handles_pipeline_error(self):
        failing_client = _failing_redis_client(
            MasterNotFoundError("No master found for 'feeds-master'")
        )
        with (
            patch("newsfeed.services.cache_service.get_client", return_value=failing_client),
            self.assertLogs("bses", level="ERROR") as captured,
        ):
            push_to_feed_cache_bulk([self.user.id, self.uploader.id], self.photo.id)

        self.assertTrue(any("feeds-master" in msg for msg in captured.output))
        self.assertFalse(failing_client.pipeline.return_value.lpush.called)

    def test_django_redis_ignore_exceptions_settings_enabled(self):
        self.assertTrue(getattr(settings, "DJANGO_REDIS_IGNORE_EXCEPTIONS", False))
        self.assertTrue(getattr(settings, "DJANGO_REDIS_LOG_IGNORED_EXCEPTIONS", False))
