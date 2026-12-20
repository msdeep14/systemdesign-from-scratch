from django.contrib.auth.models import User
from django.db import models

from bses.db_router import assign_snowflake_pk


class Community(models.Model):
    id = models.BigIntegerField(primary_key=True, editable=False)
    name = models.CharField(max_length=150)
    description = models.TextField(blank=True)
    creator = models.ForeignKey(
        User, on_delete=models.DO_NOTHING, db_constraint=False, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, force_insert=False, **kwargs):
        force_insert = assign_snowflake_pk(self, force_insert=force_insert)
        super().save(*args, force_insert=force_insert, **kwargs)

    def __str__(self):
        return self.name


class CommunityMembership(models.Model):
    ROLE_CHOICES = (
        ("creator", "Creator"),
        ("member", "Member"),
    )
    STATUS_CHOICES = (
        ("pending", "Pending"),
        ("accepted", "Accepted"),
        ("rejected", "Rejected"),
    )

    community = models.ForeignKey(Community, on_delete=models.CASCADE, related_name="memberships")
    user = models.ForeignKey(
        User, on_delete=models.DO_NOTHING, db_constraint=False, related_name="+"
    )
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default="member")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="pending")
    invited_at = models.DateTimeField(auto_now_add=True)
    responded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["community", "user"], name="unique_membership")
        ]

    def __str__(self):
        return f"user {self.user_id} in community {self.community_id}"


class UserCommunityMembership(models.Model):
    """Reverse membership index sharded by user_id for O(1) list_communities and feed reads."""

    user_id = models.BigIntegerField(db_index=True)
    community_id = models.BigIntegerField()
    membership_id = models.BigIntegerField()
    role = models.CharField(max_length=20, default="member")
    status = models.CharField(max_length=20, default="pending")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user_id", "community_id"], name="unique_user_community_reverse"
            )
        ]

    def __str__(self):
        return f"user {self.user_id} -> community {self.community_id} ({self.status})"


class CommunityPhotoFeed(models.Model):
    """Community photo feed index sharded by community_id to avoid photo scatter-gather."""

    community_id = models.BigIntegerField(db_index=True)
    photo_id = models.BigIntegerField()
    created_at = models.DateTimeField(db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["community_id", "photo_id"], name="unique_community_photo_feed"
            )
        ]
        indexes = [
            models.Index(fields=["community_id", "-created_at"], name="idx_comm_photo_feed_recent")
        ]

    def __str__(self):
        return f"community {self.community_id} photo {self.photo_id}"
