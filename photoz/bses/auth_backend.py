from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.backends import ModelBackend

from bses.db_router import get_shard_alias_for_entity, has_shards_configured
from bses.id_generator import is_legacy_id

UserModel = get_user_model()


class ShardedAuthBackend(ModelBackend):
    """Auth backend routing Snowflake user_id lookups directly to their owning shard."""

    def _alias_for_user_id(self, user_id: int) -> str:
        use_shards = (
            has_shards_configured()
            and getattr(settings, "SHARDING_READ_SOURCE", "default") == "shards"
        )
        if not use_shards or is_legacy_id(user_id):
            return "default"
        return get_shard_alias_for_entity(user_id, for_write=False)

    def authenticate(self, request, username=None, password=None, user_id=None, **kwargs):
        if user_id is None or password is None:
            return super().authenticate(request, username=username, password=password, **kwargs)
        alias = self._alias_for_user_id(int(user_id))
        user = UserModel.objects.using(alias).select_related("profile").filter(pk=user_id).first()
        if user and user.check_password(password) and self.user_can_authenticate(user):
            return user
        return None

    def get_user(self, user_id):
        if user_id is None:
            return None
        alias = self._alias_for_user_id(int(user_id))
        user = UserModel.objects.using(alias).select_related("profile").filter(pk=user_id).first()
        return user if user and self.user_can_authenticate(user) else None
