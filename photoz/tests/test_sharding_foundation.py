import concurrent.futures
import importlib
import os
import time
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.test import SimpleTestCase, override_settings

from bses import db_router, id_generator
from bses import settings as bses_settings
from bses.routers import ShardedRouter, _base_shard_alias
from bses.ryw_middleware import get_force_primary_until, is_primary_forced, set_force_primary_until
from communities.models import CommunityMembership, CommunityPhotoFeed
from notifications.models import Notification
from photos.models import Comment, Photo
from users.models import UserProfile


class SnowflakeIdGeneratorTests(SimpleTestCase):
    def test_generate_and_extract_logical_shard_round_trip(self):
        for shard in (0, 1, 17, 63, id_generator.MAX_LOGICAL_SHARD):
            entity_id = id_generator.generate_id(shard)
            self.assertGreaterEqual(entity_id, id_generator.LEGACY_ID_CUTOFF)
            self.assertFalse(id_generator.is_legacy_id(entity_id))
            self.assertEqual(id_generator.extract_logical_shard(entity_id), shard)

    def test_invalid_shard_or_legacy_id_raises(self):
        with self.assertRaises(ValueError):
            id_generator.generate_id(-1)
        with self.assertRaises(ValueError):
            id_generator.generate_id(id_generator.MAX_LOGICAL_SHARD + 1)
        self.assertTrue(id_generator.is_legacy_id(42))
        with self.assertRaises(ValueError):
            id_generator.extract_logical_shard(42)

    def test_concurrent_generation_is_unique(self):
        def _gen(_: int) -> list[int]:
            return [id_generator.generate_id(12) for _ in range(50)]

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
            batches = list(executor.map(_gen, range(8)))

        all_ids = [item for batch in batches for item in batch]
        self.assertEqual(len(all_ids), 400)
        self.assertEqual(len(set(all_ids)), 400)


class DbRouterAndSettingsTests(SimpleTestCase):
    def _mock_sharded_databases(self):
        dbs = {"default": {"ENGINE": "django.db.backends.postgresql"}}
        for idx in range(4):
            dbs[f"shard_{idx}"] = {"ENGINE": "django.db.backends.postgresql"}
            dbs[f"shard_{idx}_replica"] = {"ENGINE": "django.db.backends.postgresql"}
        return dbs

    def test_falls_back_to_default_when_no_shards_configured(self):
        with (
            patch.dict(settings.DATABASES, {"default": {}}, clear=True),
            override_settings(LOGICAL_SHARD_MAP={}),
        ):
            self.assertFalse(db_router.has_shards_configured())
            self.assertEqual(db_router.get_shard_alias_for_key(123, for_write=True), "default")
            self.assertEqual(db_router.get_shard_alias_for_entity(42, for_write=False), "default")

    def test_routes_user_and_snowflake_entity_to_same_shard_with_ryw(self):
        dbs = self._mock_sharded_databases()
        shard_map = db_router.build_logical_shard_map(4)
        user_id = 424242
        photo_id = db_router.generate_entity_id_for_key(user_id)

        prev_until = get_force_primary_until()
        set_force_primary_until(0.0)
        try:
            with (
                patch.dict(settings.DATABASES, dbs, clear=True),
                override_settings(LOGICAL_SHARD_MAP=shard_map),
            ):
                write_user = db_router.get_shard_alias_for_key(user_id, for_write=True)
                read_user = db_router.get_shard_alias_for_key(user_id, for_write=False)
                write_photo = db_router.get_shard_alias_for_entity(photo_id, for_write=True)
                read_photo = db_router.get_shard_alias_for_entity(photo_id, for_write=False)

                self.assertTrue(write_user.startswith("shard_"))
                self.assertFalse(write_user.endswith("_replica"))
                self.assertEqual(write_user, write_photo)
                self.assertEqual(read_user, f"{write_user}_replica")
                self.assertEqual(read_photo, f"{write_photo}_replica")

                set_force_primary_until(time.time() + 10.0)
                self.assertEqual(
                    db_router.get_shard_alias_for_entity(photo_id, for_write=False),
                    write_photo,
                )
        finally:
            set_force_primary_until(prev_until)

    def test_legacy_entity_id_routes_to_default_when_sharded(self):
        dbs = self._mock_sharded_databases()
        shard_map = db_router.build_logical_shard_map(4)
        with (
            patch.dict(settings.DATABASES, dbs, clear=True),
            override_settings(LOGICAL_SHARD_MAP=shard_map),
        ):
            self.assertEqual(db_router.get_shard_alias_for_entity(999, for_write=True), "default")

    def test_group_helpers_bucket_by_shard_alias(self):
        dbs = self._mock_sharded_databases()
        shard_map = db_router.build_logical_shard_map(4)
        user_ids = list(range(1, 33))
        photo_ids = [db_router.generate_entity_id_for_key(uid) for uid in user_ids]
        with (
            patch.dict(settings.DATABASES, dbs, clear=True),
            override_settings(LOGICAL_SHARD_MAP=shard_map),
        ):
            grouped_users = db_router.group_keys_by_shard(user_ids, for_write=True)
            grouped_photos = db_router.group_entity_ids_by_shard(photo_ids, for_write=True)
            self.assertEqual(sum(len(v) for v in grouped_users.values()), 32)
            self.assertEqual(sum(len(v) for v in grouped_photos.values()), 32)
            self.assertGreater(len(grouped_photos), 1)

    def test_rendezvous_rebalance_moves_minimal_buckets(self):
        self.assertEqual(db_router.LOGICAL_SHARD_COUNT, id_generator.MAX_LOGICAL_SHARD + 1)
        map_4 = db_router.build_logical_shard_map(4)
        map_5 = db_router.build_logical_shard_map(5)
        plan_4 = db_router.plan_rebalance_rendezvous(["shard_0", "shard_1", "shard_2", "shard_3"])
        plan_5 = db_router.plan_rebalance_rendezvous(
            ["shard_0", "shard_1", "shard_2", "shard_3", "shard_4"]
        )
        moved = sum(
            1 for bucket in range(db_router.LOGICAL_SHARD_COUNT) if plan_4[bucket] != plan_5[bucket]
        )
        self.assertGreater(moved, 0)
        self.assertLess(moved, db_router.LOGICAL_SHARD_COUNT // 3)
        for bucket in range(db_router.LOGICAL_SHARD_COUNT):
            self.assertEqual(f"shard_{map_4[bucket]}", plan_4[bucket])
            self.assertEqual(f"shard_{map_5[bucket]}", plan_5[bucket])
            if plan_4[bucket] != plan_5[bucket]:
                self.assertEqual(plan_5[bucket], "shard_4")

    def test_shard_context_and_thread_pool_propagate_ryw(self):
        with db_router.shard_context("shard_1"):
            self.assertEqual(db_router.get_active_shard_alias(), "shard_1")
            with db_router.shard_context("shard_2"):
                self.assertEqual(db_router.get_active_shard_alias(), "shard_2")
            self.assertEqual(db_router.get_active_shard_alias(), "shard_1")
        self.assertIsNone(db_router.get_active_shard_alias())

        prev_until = get_force_primary_until()
        set_force_primary_until(time.time() + 10.0)
        try:
            with patch("bses.db_router.connections.close_all") as mock_close:
                results = db_router.run_in_shard_threads(
                    [(is_primary_forced, (), {}) for _ in range(3)],
                    max_workers=2,
                )
            self.assertEqual(results, [True, True, True])
            self.assertEqual(mock_close.call_count, 3)
        finally:
            set_force_primary_until(prev_until)

    def test_sharded_router_enforcement_and_migrations(self):
        dbs = self._mock_sharded_databases()
        shard_map = db_router.build_logical_shard_map(4)
        router = ShardedRouter()
        user = User(id=77)
        user._state.db = "default"
        photo_id = db_router.generate_entity_id_for_key(user.id)
        photo = Photo(id=photo_id, user_id=user.id)
        comment = Comment(photo_id=photo_id, user_id=user.id, text="ok")
        notif = Notification(
            recipient_id=user.id, photo_id=photo_id, type="photo_like", message="x"
        )

        with (
            patch.dict(settings.DATABASES, dbs, clear=True),
            override_settings(
                LOGICAL_SHARD_MAP=shard_map,
                SHARDED_MODELS={"Photo", "Comment", "Notification"},
            ),
        ):
            expected_alias = db_router.get_shard_alias_for_key(user.id, for_write=True)
            photo._state.db = expected_alias
            self.assertEqual(router.db_for_write(Photo, instance=photo), expected_alias)
            self.assertEqual(router.db_for_write(Photo, instance=user), expected_alias)
            self.assertEqual(router.db_for_write(Comment, instance=comment), expected_alias)
            self.assertEqual(router.db_for_write(Notification, instance=notif), expected_alias)
            self.assertTrue(router.allow_relation(photo, user))
            unsaved_photo = Photo()
            unsaved_photo.user = user
            self.assertEqual(unsaved_photo._state.db, expected_alias)

            with self.assertRaises(RuntimeError):
                router.db_for_read(Photo)
            with db_router.shard_context(expected_alias):
                self.assertIn(expected_alias, router.db_for_read(Photo))

            self.assertTrue(router.allow_migrate("shard_0", "photos"))
            self.assertFalse(router.allow_migrate("shard_0", "admin"))
            self.assertFalse(router.allow_migrate("shard_0_replica", "photos"))
            self.assertTrue(router.allow_migrate("default", "admin"))

    def test_settings_wire_redis_sessions_and_shard_hosts(self):
        self.assertEqual(settings.SESSION_ENGINE, "django.contrib.sessions.backends.cache")
        self.assertEqual(settings.DATABASE_ROUTERS, ["bses.routers.ShardedRouter"])

        with patch.dict(
            os.environ,
            {
                "DB_SHARD_HOSTS": "10.0.1.10:6432,10.0.1.11",
                "DB_SHARD_REPLICA_HOSTS": "10.0.1.20:6432,10.0.1.21",
            },
            clear=False,
        ):
            reloaded = importlib.reload(bses_settings)
            try:
                self.assertEqual(reloaded.DATABASES["shard_0"]["HOST"], "10.0.1.10")
                self.assertEqual(reloaded.DATABASES["shard_0"]["PORT"], "6432")
                self.assertEqual(reloaded.DATABASES["shard_1"]["HOST"], "10.0.1.11")
                self.assertEqual(reloaded.DATABASES["shard_1"]["PORT"], "6432")
                self.assertEqual(reloaded.DATABASES["shard_0_replica"]["HOST"], "10.0.1.20")
                self.assertEqual(len(reloaded.LOGICAL_SHARD_MAP), db_router.LOGICAL_SHARD_COUNT)
            finally:
                importlib.reload(bses_settings)

    def test_multi_replica_per_shard_parsing_and_routing(self):
        with patch.dict(
            os.environ,
            {
                "DB_SHARD_HOSTS": "10.0.1.10:6432,10.0.1.11:6432",
                "DB_SHARD_REPLICA_HOSTS": "0=10.0.1.20:6432,0=10.0.1.21:6432,1=10.0.1.22:6432",
            },
            clear=False,
        ):
            reloaded = importlib.reload(bses_settings)
            try:
                self.assertEqual(reloaded.DATABASES["shard_0_replica"]["HOST"], "10.0.1.20")
                self.assertEqual(reloaded.DATABASES["shard_0_replica_1"]["HOST"], "10.0.1.21")
                self.assertEqual(reloaded.DATABASES["shard_1_replica"]["HOST"], "10.0.1.22")
                with patch.dict(settings.DATABASES, reloaded.DATABASES, clear=True):
                    self.assertIn(
                        db_router.pick_shard_read_alias("shard_0"),
                        {"shard_0_replica", "shard_0_replica_1"},
                    )
                    self.assertEqual(db_router.pick_shard_read_alias("shard_1"), "shard_1_replica")
            finally:
                importlib.reload(bses_settings)

    def test_stable_node_ids_and_replica_alias_filtering(self):
        full_map = db_router.build_logical_shard_map(
            4, node_names=["shard_0", "shard_1", "shard_2", "shard_3"]
        )
        shrunk_map = db_router.build_logical_shard_map(
            3, node_names=["shard_0", "shard_2", "shard_3"]
        )
        for bucket, phys in full_map.items():
            if phys != 1:
                self.assertEqual(shrunk_map[bucket], phys)

        with patch.dict(
            os.environ,
            {
                "DB_SHARD_HOSTS": "0=10.0.1.10:6432,2=10.0.1.12:6432,3=10.0.1.13:6432",
                "DB_SHARD_REPLICA_HOSTS": "0=10.0.1.20:6432,0=10.0.1.21:6432",
            },
            clear=False,
        ):
            reloaded = importlib.reload(bses_settings)
            try:
                self.assertNotIn("shard_1", reloaded.DATABASES)
                self.assertEqual(reloaded.LOGICAL_SHARD_MAP, shrunk_map)
                with patch.dict(settings.DATABASES, reloaded.DATABASES, clear=True):
                    self.assertEqual(
                        db_router.get_configured_shard_aliases(),
                        ["shard_0", "shard_2", "shard_3"],
                    )
            finally:
                importlib.reload(bses_settings)

    def test_entity_shard_rules_and_multi_replica_base_alias(self):
        self.assertEqual(_base_shard_alias("shard_0_replica"), "shard_0")
        self.assertEqual(_base_shard_alias("shard_0_replica_1"), "shard_0")
        self.assertEqual(_base_shard_alias("shard_2"), "shard_2")

        dbs = self._mock_sharded_databases()
        shard_map = db_router.build_logical_shard_map(4)
        router = ShardedRouter()
        user_id = db_router.generate_random_entity_id()
        comm_id = db_router.generate_random_entity_id()
        with (
            patch.dict(settings.DATABASES, dbs, clear=True),
            override_settings(LOGICAL_SHARD_MAP=shard_map),
        ):
            self.assertEqual(
                router.db_for_write(UserProfile, instance=UserProfile(user_id=user_id)),
                db_router.get_shard_alias_for_entity(user_id, for_write=True),
            )
            self.assertEqual(
                router.db_for_write(UserProfile, instance=UserProfile(user_id=42)),
                "default",
            )
            self.assertEqual(
                router.db_for_write(
                    CommunityMembership, instance=CommunityMembership(community_id=comm_id)
                ),
                db_router.get_shard_alias_for_entity(comm_id, for_write=True),
            )
            self.assertEqual(
                router.db_for_write(
                    CommunityPhotoFeed, instance=CommunityPhotoFeed(community_id=comm_id)
                ),
                db_router.get_shard_alias_for_entity(comm_id, for_write=True),
            )

    def test_isolated_test_shards_disables_default_mirror(self):
        with patch.dict(
            os.environ,
            {
                "TEST_ISOLATED_SHARDS": "1",
                "DB_SHARD_HOSTS": "0=10.0.1.10:6432,1=10.0.1.11:6432",
                "DB_SHARD_REPLICA_HOSTS": "0=10.0.1.20:6432",
            },
            clear=False,
        ):
            reloaded = importlib.reload(bses_settings)
            try:
                self.assertEqual(reloaded.DATABASES["shard_0"]["TEST"]["NAME"], "test_bses_shard_0")
                self.assertEqual(reloaded.DATABASES["shard_1"]["TEST"]["NAME"], "test_bses_shard_1")
                self.assertEqual(reloaded.DATABASES["shard_0_replica"]["TEST"]["MIRROR"], "shard_0")
            finally:
                importlib.reload(bses_settings)

    def test_migration_dependencies_are_shard_safe_and_ordered(self):
        loader = importlib.import_module("django.db.migrations.loader").MigrationLoader(
            None, ignore_no_migrations=True
        )
        users_plan = loader.graph.forwards_plan(
            ("users", "0004_usernamelookup_alter_follow_follower_and_more")
        )
        pos = {node: idx for idx, node in enumerate(users_plan)}
        self.assertLess(
            pos[("photos", "0004_enable_pg_trgm")],
            pos[("users", "0002_userprofile_userprofile_trgm_idx")],
        )
        self.assertLess(
            pos[("notifications", "0004_alter_notification_membership_and_more")],
            pos[("stories", "0004_partition_stories_by_day")],
        )
        self.assertLess(
            pos[("stories", "0004_partition_stories_by_day")],
            pos[("users", "0004_usernamelookup_alter_follow_follower_and_more")],
        )
        self.assertFalse(any(app == "admin" for app, _ in users_plan))
