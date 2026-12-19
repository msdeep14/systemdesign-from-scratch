from django.contrib.auth.models import User
from django.contrib.postgres.indexes import GinIndex
from django.db import models


class UserProfile(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="profile")
    username_display = models.CharField(max_length=50, unique=True, db_index=True)
    first_name = models.CharField(max_length=100)
    last_name = models.CharField(max_length=100, blank=True)
    profile_picture = models.ImageField(upload_to="profiles/", blank=True, null=True)
    interests = models.TextField(blank=True)
    bio = models.TextField(blank=True)
    follower_count = models.PositiveIntegerField(default=0, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            GinIndex(
                name="userprofile_trgm_idx",
                fields=["username_display", "first_name", "last_name"],
                opclasses=["gin_trgm_ops", "gin_trgm_ops", "gin_trgm_ops"],
            )
        ]

    def __str__(self):
        return self.username_display


class UsernameLookup(models.Model):
    """Sharded by crc32(username_display) % 1024 for global uniqueness and O(1) lookup."""

    username_display = models.CharField(max_length=50, primary_key=True)
    user_id = models.BigIntegerField(db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.username_display} -> {self.user_id}"


class Follow(models.Model):
    follower = models.ForeignKey(
        User, on_delete=models.DO_NOTHING, db_constraint=False, related_name="following"
    )
    following = models.ForeignKey(
        User, on_delete=models.DO_NOTHING, db_constraint=False, related_name="followers"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["follower", "following"], name="unique_follow"),
            models.CheckConstraint(
                check=~models.Q(follower=models.F("following")), name="prevent_self_follow"
            ),
        ]

    def __str__(self):
        return f"user {self.follower_id} follows user {self.following_id}"


class FollowByFollowing(models.Model):
    """Reverse Follow index sharded by following_id for scatter-free fanout queries."""

    following_id = models.BigIntegerField(db_index=True)
    follower_id = models.BigIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["following_id", "follower_id"], name="unique_follow_reverse"
            )
        ]

    def __str__(self):
        return f"user {self.following_id} followed by user {self.follower_id}"
