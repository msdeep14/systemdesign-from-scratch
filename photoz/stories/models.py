from datetime import timedelta

from django.conf import settings
from django.db import models
from django.utils import timezone

from bses.db_router import assign_snowflake_pk


class Story(models.Model):
    id = models.BigIntegerField(primary_key=True, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.DO_NOTHING,
        db_constraint=False,
        related_name="+",
    )
    image = models.ImageField(upload_to="stories/")
    caption = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(editable=False)

    def save(self, *args, force_insert=False, **kwargs):
        force_insert = assign_snowflake_pk(self, self.user_id, force_insert)
        if not self.expires_at:
            self.expires_at = timezone.now() + timedelta(hours=24)
        super().save(*args, force_insert=force_insert, **kwargs)

    @property
    def is_active(self):
        return timezone.now() < self.expires_at

    class Meta:
        verbose_name_plural = "Stories"
        indexes = [
            models.Index(fields=["user", "created_at"]),
        ]

    def __str__(self):
        return f"Story {self.id} by user {self.user_id} at {self.created_at}"
