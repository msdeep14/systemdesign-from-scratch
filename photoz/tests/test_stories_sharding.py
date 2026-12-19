from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import connection
from django.test import TestCase, override_settings
from django.urls import reverse

from bses import db_router
from stories import services as story_services
from stories.management.commands.manage_story_partitions import (
    create_daily_partitions,
    drop_expired_partitions,
)
from stories.models import Story
from users.models import UserProfile


def _make_user(username: str) -> User:
    user = User.objects.create_user(username=f"{username}_uuid", password="password123")
    UserProfile.objects.create(
        user=user,
        username_display=username,
        first_name=username.title(),
        last_name="Story",
    )
    return user


def _mock_shard_dbs() -> dict[str, dict]:
    dbs = {"default": settings.DATABASES["default"]}
    for idx in range(2):
        dbs[f"shard_{idx}"] = settings.DATABASES["default"]
        dbs[f"shard_{idx}_replica"] = settings.DATABASES["default"]
    return dbs


class StoriesShardingTests(TestCase):
    def setUp(self):
        self.author = _make_user("st_author")
        self.viewer = _make_user("st_viewer")

    def test_stories_table_is_range_partitioned_with_default(self):
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT relkind FROM pg_class
                WHERE relname = 'stories_story' AND relnamespace = 'public'::regnamespace
                """
            )
            row = cursor.fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row[0], "p")

            cursor.execute(
                """
                SELECT c.relname FROM pg_inherits i
                JOIN pg_class p ON p.oid = i.inhparent
                JOIN pg_class c ON c.oid = i.inhrelid
                WHERE p.relname = 'stories_story'
                """
            )
            partitions = {r[0] for r in cursor.fetchall()}

        self.assertIn("stories_story_default", partitions)
        self.assertGreaterEqual(len(partitions), 5)

    def test_manage_story_partitions_creates_and_drops_expired(self):
        today = datetime.now(UTC).date()
        old_day = today - timedelta(days=5)
        old_name = f"stories_story_{old_day.strftime('%Y_%m_%d')}"
        create_daily_partitions("default", days_ahead=0, today=old_day)

        dry_dropped = drop_expired_partitions("default", retain_days=2, today=today, dry_run=True)
        self.assertIn(old_name, dry_dropped)

        dropped = drop_expired_partitions("default", retain_days=2, today=today, dry_run=False)
        self.assertIn(old_name, dropped)
        self.assertNotIn("stories_story_default", dropped)

        call_command("manage_story_partitions", "--days-ahead", "2", "--retain-days", "2")

    def test_story_shard_routing_and_batch_hydration(self):
        story = Story.objects.create(user=self.author, image="stories/s.jpg", caption="hello story")
        bare_story = Story.objects.get(id=story.id)
        story_services.hydrate_stories_metadata([bare_story])

        with self.assertNumQueries(0):
            self.assertEqual(bare_story.user.profile.username_display, "st_author")

        grouped = story_services.get_active_stories_for_users([self.author.id])
        self.assertEqual(len(grouped), 1)
        self.assertEqual(grouped[self.author][0].id, story.id)

        self.client.force_login(self.viewer)
        resp = self.client.get(reverse("view_story", kwargs={"id": story.id}))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["story"].id, story.id)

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
                story_services.get_story_shard_alias(story.id, for_write=True), expected
            )
            self.assertEqual(
                story_services.get_story_shard_alias(story.id, for_write=False),
                f"{expected}_replica",
            )
            self.assertEqual(story_services.get_story_shard_alias(42, for_write=True), "default")
