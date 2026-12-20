from io import StringIO
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User as AuthUser
from django.core.management import call_command
from django.test import TestCase, override_settings

from bses import db_router
from photos.models import Photo
from users.management.commands.seed_celebrity_users import Command as CelebSeedCommand
from users.models import Follow, FollowByFollowing, UserProfile


def _mock_shard_dbs() -> dict[str, dict]:
    dbs = {"default": settings.DATABASES["default"]}
    for idx in range(2):
        dbs[f"shard_{idx}"] = settings.DATABASES["default"]
        dbs[f"shard_{idx}_replica"] = settings.DATABASES["default"]
    return dbs


class ShardedSeedersTests(TestCase):
    def test_seed_write_scale_photos_routes_snowflake_ids_across_shards(self):
        seen_photo_aliases: list[str] = []
        real_photo_using = Photo.objects.using
        real_user_using = AuthUser.objects.using

        def _fake_photo_using(alias: str):
            seen_photo_aliases.append(alias)
            return real_photo_using("default")

        dbs = _mock_shard_dbs()
        shard_map = db_router.build_logical_shard_map(2)
        out = StringIO()
        with (
            patch.dict(settings.DATABASES, dbs, clear=True),
            override_settings(
                LOGICAL_SHARD_MAP=shard_map,
                SHARDING_WRITE_PRIMARY="shards",
                SHARDING_READ_SOURCE="shards",
            ),
            patch("photos.management.commands.seed_write_scale_photos.Photo.objects.using") as p_u,
            patch("photos.management.commands.seed_write_scale_photos.User.objects.using") as u_u,
        ):
            p_u.side_effect = _fake_photo_using
            u_u.side_effect = lambda _alias: real_user_using("default")
            call_command("seed_write_scale_photos", users=6, photos=12, batch_size=6, stdout=out)

        self.assertEqual(Photo.objects.count(), 12)
        photo_ids = list(Photo.objects.values_list("id", flat=True))
        self.assertTrue(all(not db_router.is_legacy_id(pid) for pid in photo_ids))
        self.assertIn("shard_0", seen_photo_aliases)
        self.assertIn("shard_1", seen_photo_aliases)

    def test_seed_celebrity_users_creates_dual_shard_follows(self):
        cmd = CelebSeedCommand()
        cmd.stdout = StringIO()
        celebs = cmd._create_celebrities([("celeb_t", 2)], sharded=False)
        cmd._create_base_users(2, 1, ["default"], sharded=False)
        base_ids = cmd._get_base_user_ids(celebs, 2, ["default"])
        self.assertEqual(len(base_ids), 2)

        cmd._create_follows([("celeb_t", 2)], celebs, base_ids)
        celeb = celebs["celeb_t"]
        self.assertTrue(UserProfile.objects.filter(user_id=celeb.id).exists())
        self.assertEqual(Follow.objects.filter(following_id=celeb.id).count(), 2)
        self.assertEqual(FollowByFollowing.objects.filter(following_id=celeb.id).count(), 2)
