from django.contrib.auth.models import User
from django.contrib.postgres.indexes import GinIndex
from django.db import models

from bses.db_router import assign_snowflake_pk
from photos.utils import photo_upload_path


class Photo(models.Model):
    id = models.BigIntegerField(primary_key=True, editable=False)
    user = models.ForeignKey(
        User, on_delete=models.DO_NOTHING, db_constraint=False, related_name="+"
    )
    community = models.ForeignKey(
        "communities.Community",
        on_delete=models.DO_NOTHING,
        db_constraint=False,
        null=True,
        blank=True,
        related_name="+",
    )
    image = models.ImageField(upload_to=photo_upload_path)
    caption = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    likes_count = models.PositiveIntegerField(default=0)
    comments_count = models.PositiveIntegerField(default=0)

    class Meta:
        indexes = [
            models.Index(fields=["user", "-created_at"], name="idx_photo_user_created"),
            models.Index(fields=["community", "-created_at"], name="idx_photo_community_created"),
            GinIndex(name="idx_photo_caption_trgm", fields=["caption"], opclasses=["gin_trgm_ops"]),
        ]

    def save(self, *args, force_insert=False, **kwargs):
        force_insert = assign_snowflake_pk(self, self.user_id, force_insert)
        super().save(*args, force_insert=force_insert, **kwargs)

    def __str__(self):
        return f"Photo {self.id} by user {self.user_id}"


class Like(models.Model):
    user = models.ForeignKey(
        User, on_delete=models.DO_NOTHING, db_constraint=False, related_name="+"
    )
    photo = models.ForeignKey(Photo, on_delete=models.CASCADE, related_name="likes")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "photo"], name="unique_like")]


class Comment(models.Model):
    user = models.ForeignKey(
        User, on_delete=models.DO_NOTHING, db_constraint=False, related_name="+"
    )
    photo = models.ForeignKey(Photo, on_delete=models.CASCADE, related_name="comments")
    text = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["photo", "created_at"], name="idx_comment_photo_created"),
        ]


class PhotoTag(models.Model):
    photo = models.ForeignKey(Photo, on_delete=models.CASCADE, related_name="tags")
    user = models.ForeignKey(
        User, on_delete=models.DO_NOTHING, db_constraint=False, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["photo", "user"], name="unique_photo_tag")]

    def __str__(self):
        return f"user {self.user_id} tagged in {self.photo_id}"
