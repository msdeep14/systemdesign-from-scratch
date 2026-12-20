import random

from django.conf import settings

from bses.db_router import (
    get_active_shard_alias,
    get_shard_alias_for_entity,
    get_shard_alias_for_key,
    has_shards_configured,
)
from bses.id_generator import is_legacy_id
from bses.ryw_middleware import is_primary_forced

__all__ = ["PrimaryReplicaRouter", "ShardedRouter"]

# Explicit per-model routing rules: (entity_id_attr, key_attr).
# Prevents ambiguous FK matching on models with optional cross-domain FKs (e.g., Photo.community).
_MODEL_SHARD_RULES: dict[str, tuple[str | None, str | None]] = {
    "photos.photo": ("id", "user_id"),
    "photos.comment": ("photo_id", None),
    "photos.like": ("photo_id", None),
    "photos.phototag": ("photo_id", None),
    "stories.story": ("id", "user_id"),
    "notifications.notification": (None, "recipient_id"),
    "auth.user": ("id", "id"),
    "users.userprofile": (None, "user_id"),
    "users.usernamelookup": (None, "username_display"),
    "users.follow": (None, "follower_id"),
    "users.followbyfollowing": (None, "following_id"),
    "communities.community": ("id", None),
    "communities.communitymembership": (None, "community_id"),
    "communities.usercommunitymembership": (None, "user_id"),
    "communities.communityphotofeed": (None, "community_id"),
}


def _get_replica_aliases() -> list[str]:
    replicas = [alias for alias in settings.DATABASES if alias.startswith("replica_")]
    if replicas:
        return replicas
    return ["replica"] if "replica" in settings.DATABASES else ["default"]


def _base_shard_alias(alias: str) -> str:
    return alias.removesuffix("_replica")


def _alias_for_read(alias: str) -> str:
    base = _base_shard_alias(alias)
    if is_primary_forced():
        return base
    replica = f"{base}_replica"
    if replica in settings.DATABASES:
        return replica
    return base


class PrimaryReplicaRouter:
    """Routes reads to 'replica_X' and writes to 'default' (primary)."""

    def __init__(self):
        self.replicas = _get_replica_aliases()

    def db_for_read(self, model, **hints):
        """Send reads to a replica unless RYW forces primary or model is auth/session."""
        if model._meta.app_label in ("sessions", "auth", "admin", "contenttypes"):
            return "default"

        if is_primary_forced():
            return "default"
        return random.choice(self.replicas)

    def db_for_write(self, model, **hints):
        """Route all writes to primary ('default')."""
        return "default"

    def allow_relation(self, obj1, obj2, **hints):
        """Allow relations when both objects reside in the primary/replica pool."""
        db_set = {"default"} | set(self.replicas)
        if obj1._state.db in db_set and obj2._state.db in db_set:
            return True
        return None

    def allow_migrate(self, db, app_label, model_name=None, **hints):
        """Run migrations only on 'default' (never read replicas)."""
        return not db.startswith("replica")


class ShardedRouter:
    """
    Hybrid primary-replica + horizontal shard router.

    Non-sharded models behave like PrimaryReplicaRouter unless an active thread-local
    shard_context is set. Models listed in settings.SHARDED_MODELS require explicit
    shard routing (shard_context, .using(), or resolvable instance hints) when physical
    shards are configured via DB_SHARD_HOSTS.
    """

    def _is_sharded_model(self, model) -> bool:
        sharded = getattr(settings, "SHARDED_MODELS", set())
        return model._meta.object_name in sharded or model._meta.label_lower in sharded

    def _resolve_instance_alias(self, model, instance, for_write: bool) -> str | None:
        if instance is None:
            return None

        target_label = model._meta.label_lower
        hint_label = instance._meta.label_lower

        # ForwardManyToOneDescriptor passes the parent object (e.g., User on Photo.user = user).
        if hint_label != target_label:
            if hint_label == "auth.user" and target_label in {"photos.photo", "stories.story"}:
                user_pk = getattr(instance, "id", None)
                if user_pk is not None:
                    return get_shard_alias_for_key(user_pk, for_write=for_write)
            return None

        entity_attr, key_attr = _MODEL_SHARD_RULES.get(target_label, (None, None))
        if entity_attr:
            entity_val = getattr(instance, entity_attr, None)
            if entity_val is not None and not is_legacy_id(entity_val):
                return get_shard_alias_for_entity(entity_val, for_write=for_write)
        if key_attr:
            key_val = getattr(instance, key_attr, None)
            if key_val is not None:
                return get_shard_alias_for_key(key_val, for_write=for_write)
        return None

    def db_for_read(self, model, **hints):
        """Route sharded reads explicitly via shard_context/instance and unsharded to replicas."""
        active_alias = get_active_shard_alias()
        if active_alias:
            return _alias_for_read(active_alias)

        if self._is_sharded_model(model):
            resolved = self._resolve_instance_alias(model, hints.get("instance"), for_write=False)
            if resolved:
                return resolved
            if has_shards_configured():
                raise RuntimeError(
                    f"Unrouted read for sharded model {model._meta.label}; "
                    "use .using(shard_alias) or shard_context()."
                )
            return "default" if is_primary_forced() else random.choice(_get_replica_aliases())

        if model._meta.app_label in ("sessions", "auth", "admin", "contenttypes"):
            return "default"
        if is_primary_forced():
            return "default"
        return random.choice(_get_replica_aliases())

    def db_for_write(self, model, **hints):
        """Route writes to the target shard primary (or 'default' for unsharded models)."""
        active_alias = get_active_shard_alias()
        if active_alias:
            return _base_shard_alias(active_alias)

        hint_instance = hints.get("instance")
        if (
            model._meta.label_lower == "auth.user"
            and has_shards_configured()
            and hint_instance is not None
            and getattr(hint_instance, "id", None) is not None
            and not is_legacy_id(hint_instance.id)
        ):
            return get_shard_alias_for_entity(hint_instance.id, for_write=True)

        if self._is_sharded_model(model):
            resolved = self._resolve_instance_alias(model, hint_instance, for_write=True)
            if resolved:
                return resolved
            if (
                has_shards_configured()
                and hint_instance is not None
                and hint_instance._meta.label_lower == model._meta.label_lower
            ):
                raise RuntimeError(
                    f"Unrouted write for sharded model {model._meta.label}; "
                    "use .using(shard_alias) or shard_context()."
                )
        return "default"

    def allow_relation(self, obj1, obj2, **hints):
        """Allow in-memory FK assignment across configured cluster DBs (SQL FKs are decoupled)."""
        db1 = obj1._state.db
        db2 = obj2._state.db
        if db1 in settings.DATABASES and db2 in settings.DATABASES:
            return True
        return None

    def allow_migrate(self, db, app_label, model_name=None, **hints):
        """Migrate primary 'default' and sharded domain apps on shard_* DBs (never replicas)."""
        if "replica" in db:
            return False
        if db == "default":
            return True
        if db.startswith("shard_"):
            sharded_apps = getattr(
                settings,
                "SHARDED_APPS",
                {
                    "contenttypes",
                    "photos",
                    "stories",
                    "notifications",
                    "users",
                    "communities",
                    "auth",
                },
            )
            return app_label in sharded_apps
        return False
