from django.apps import AppConfig
from django.db import models


class UsersConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "users"

    def ready(self):
        # shortcut: allow 64-bit Snowflake lookups on auth.User without replacing AUTH_USER_MODEL
        from django.contrib.auth import get_user_model  # pylint: disable=import-outside-toplevel

        id_field = get_user_model()._meta.get_field("id")
        if isinstance(id_field, models.AutoField) and not isinstance(id_field, models.BigAutoField):
            id_field.get_internal_type = lambda: "BigAutoField"
            id_field.cast_db_type = lambda connection: "bigint"
            id_field.rel_db_type = lambda connection: "bigint"
        import users.signals  # noqa: F401  # pylint: disable=import-outside-toplevel
