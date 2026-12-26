from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from bses import db_router
from bses.auth_backend import ShardedAuthBackend
from users import services as user_services
from users.models import Follow, FollowByFollowing, UsernameLookup, UserProfile


def _mock_shard_dbs() -> dict[str, dict]:
    dbs = {"default": settings.DATABASES["default"]}
    for idx in range(2):
        dbs[f"shard_{idx}"] = settings.DATABASES["default"]
        dbs[f"shard_{idx}_replica"] = settings.DATABASES["default"]
    return dbs


class UsersShardingTests(TestCase):
    def setUp(self):
        self.legacy_user = User.objects.create_user(
            username="u_legacy_uuid", password="password123"
        )
        self.legacy_profile = UserProfile.objects.create(
            user=self.legacy_user,
            username_display="u_legacy",
            first_name="Legacy",
            last_name="User",
        )
        self.target_user = User.objects.create_user(
            username="u_target_uuid", password="password123"
        )
        self.target_profile = UserProfile.objects.create(
            user=self.target_user,
            username_display="u_target",
            first_name="Target",
            last_name="User",
        )

    def test_username_lookup_reserve_resolve_and_release(self):
        snowflake_id = db_router.generate_random_entity_id()
        self.assertTrue(user_services.reserve_username("new_handle", snowflake_id))
        self.assertFalse(user_services.reserve_username("new_handle", snowflake_id + 1))
        self.assertEqual(user_services.resolve_user_id_by_username("new_handle"), snowflake_id)
        self.assertEqual(user_services.resolve_user_id_by_username("u_legacy"), self.legacy_user.id)
        self.assertIsNone(user_services.resolve_user_id_by_username("does_not_exist"))

        user_services.release_username("new_handle")
        self.assertFalse(UsernameLookup.objects.filter(username_display="new_handle").exists())

    def test_sharded_auth_backend_routes_snowflake_and_legacy_ids(self):
        snowflake_id = db_router.generate_random_entity_id()
        snow_user = User.objects.create_user(
            id=snowflake_id, username="u_snow_uuid", password="password123"
        )
        backend = ShardedAuthBackend()

        seen_aliases: list[str] = []
        real_using = User.objects.using

        def _fake_using(alias: str):
            seen_aliases.append(alias)
            return real_using("default")

        dbs = _mock_shard_dbs()
        shard_map = db_router.build_logical_shard_map(2)
        expected_alias = None
        with (
            patch.dict(settings.DATABASES, dbs, clear=True),
            override_settings(
                LOGICAL_SHARD_MAP=shard_map,
                SHARDING_READ_SOURCE="shards",
                SHARDING_WRITE_PRIMARY="shards",
            ),
            patch("bses.auth_backend.UserModel.objects.using", side_effect=_fake_using),
        ):
            expected_alias = db_router.get_shard_alias_for_entity(snowflake_id, for_write=False)
            authed = backend.authenticate(
                None,
                user_id=snowflake_id,
                username=snow_user.username,
                password="password123",
            )
            self.assertEqual(authed.id, snowflake_id)
            self.assertEqual(backend.get_user(snowflake_id).id, snowflake_id)
            self.assertEqual(backend.get_user(self.legacy_user.id).id, self.legacy_user.id)
            self.assertIsNone(
                backend.authenticate(
                    None,
                    user_id=snowflake_id,
                    username=snow_user.username,
                    password="wrong-password",
                )
            )
        self.assertEqual(seen_aliases, [expected_alias, expected_alias, "default", expected_alias])

    def test_dual_shard_follows_and_reverse_delete(self):
        events = [
            (self.legacy_user.id, self.target_user.id),
            (self.legacy_user.id, self.target_user.id),
        ]
        created = user_services.bulk_record_follows(events)
        self.assertEqual(created, 1)
        self.assertTrue(
            Follow.objects.filter(
                follower_id=self.legacy_user.id, following_id=self.target_user.id
            ).exists()
        )
        self.assertTrue(
            FollowByFollowing.objects.filter(
                following_id=self.target_user.id, follower_id=self.legacy_user.id
            ).exists()
        )
        self.target_profile.refresh_from_db()
        self.assertEqual(self.target_profile.follower_count, 1)
        self.assertEqual(
            user_services.get_follower_ids_by_user_id(self.target_user.id),
            [self.legacy_user.id],
        )

        user_services.delete_reverse_follow(self.legacy_user.id, self.target_user.id)
        self.assertFalse(
            FollowByFollowing.objects.filter(
                following_id=self.target_user.id, follower_id=self.legacy_user.id
            ).exists()
        )

    def test_signup_login_profile_follow_and_delete_account_views(self):
        signup_resp = self.client.post(
            reverse("signup"),
            {
                "username_display": "sharded_alice",
                "first_name": "Alice",
                "last_name": "Shard",
                "email": "alice@example.com",
                "password": "Str0ngPass!99",
                "password_confirm": "Str0ngPass!99",
            },
        )
        self.assertEqual(signup_resp.status_code, 302)
        lookup = UsernameLookup.objects.get(username_display="sharded_alice")
        self.assertFalse(db_router.is_legacy_id(lookup.user_id))

        self.client.logout()
        login_resp = self.client.post(
            reverse("login"),
            {"username": "sharded_alice", "password": "Str0ngPass!99"},
        )
        self.assertEqual(login_resp.status_code, 302)

        profile_resp = self.client.get(reverse("profile", kwargs={"username": "u_target"}))
        self.assertEqual(profile_resp.status_code, 200)
        self.assertFalse(profile_resp.context["is_following"])

        with patch("users.views.publish_kafka_event") as mock_pub:
            follow_resp = self.client.post(
                reverse("toggle_follow", kwargs={"username": "u_target"})
            )
        self.assertEqual(follow_resp.status_code, 200)
        self.assertTrue(follow_resp.json()["is_following"])
        mock_pub.assert_called_once_with(
            "follows",
            {"follower_id": lookup.user_id, "following_id": self.target_user.id},
            key=str(self.target_user.id),
        )

        with patch("users.views.publish_kafka_event") as mock_del_pub:
            del_resp = self.client.post(
                reverse("delete_account", kwargs={"username": "sharded_alice"})
            )
        self.assertEqual(del_resp.status_code, 302)
        self.assertFalse(UsernameLookup.objects.filter(username_display="sharded_alice").exists())
        mock_del_pub.assert_called_once_with(
            "user_deletions",
            {"user_id": lookup.user_id, "username_display": "sharded_alice"},
            key=str(lookup.user_id),
        )

    def test_get_user_shard_alias_routes_legacy_ids_to_default(self):
        dbs = _mock_shard_dbs()
        shard_map = db_router.build_logical_shard_map(2)
        snowflake_id = db_router.generate_random_entity_id()
        with (
            patch.dict(settings.DATABASES, dbs, clear=True),
            override_settings(
                LOGICAL_SHARD_MAP=shard_map,
                SHARDING_READ_SOURCE="shards",
                SHARDING_WRITE_PRIMARY="shards",
            ),
        ):
            self.assertEqual(
                user_services.get_user_shard_alias(self.legacy_user.id, for_write=True),
                "default",
            )
            self.assertEqual(
                user_services.get_user_shard_alias(self.legacy_user.id, for_write=False),
                "default",
            )
            self.assertEqual(
                user_services.get_user_shard_alias(snowflake_id, for_write=True),
                db_router.get_shard_alias_for_entity(snowflake_id, for_write=True),
            )

    def test_search_users_bounded_fanout(self):
        results = user_services.search_users("u_targ")
        self.assertEqual([p.username_display for p in results], ["u_target"])
