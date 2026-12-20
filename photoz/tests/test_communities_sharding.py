from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from bses import db_router
from communities import services as comm_services
from communities.models import Community, CommunityMembership, CommunityPhotoFeed
from photos.models import Photo
from users.models import UserProfile


def _make_user(username: str) -> User:
    user = User.objects.create_user(username=f"{username}_uuid", password="password123")
    UserProfile.objects.create(
        user=user,
        username_display=username,
        first_name=username.title(),
        last_name="Comm",
    )
    return user


def _mock_shard_dbs() -> dict[str, dict]:
    dbs = {"default": settings.DATABASES["default"]}
    for idx in range(2):
        dbs[f"shard_{idx}"] = settings.DATABASES["default"]
        dbs[f"shard_{idx}_replica"] = settings.DATABASES["default"]
    return dbs


class CommunitiesShardingTests(TestCase):
    def setUp(self):
        self.owner = _make_user("cm_owner")
        self.invitee = _make_user("cm_invitee")
        self.outsider = _make_user("cm_outsider")

    def test_shard_alias_routing(self):
        comm_id = db_router.generate_random_entity_id()
        dbs = _mock_shard_dbs()
        shard_map = db_router.build_logical_shard_map(2)
        with (
            patch.dict(settings.DATABASES, dbs, clear=True),
            override_settings(
                LOGICAL_SHARD_MAP=shard_map,
                SHARDING_READ_SOURCE="shards",
                SHARDING_WRITE_PRIMARY="shards",
            ),
        ):
            expected_comm = db_router.get_shard_alias_for_entity(comm_id, for_write=True)
            self.assertEqual(
                comm_services.get_community_shard_alias(comm_id, for_write=True), expected_comm
            )
            self.assertEqual(
                comm_services.get_community_shard_alias(comm_id, for_write=False),
                f"{expected_comm}_replica",
            )
            expected_user = db_router.get_shard_alias_for_key(self.owner.id, for_write=True)
            self.assertEqual(
                comm_services.get_user_community_shard_alias(self.owner.id, for_write=True),
                expected_user,
            )

    def test_create_list_invite_respond_and_detail_views(self):
        self.client.force_login(self.owner)
        create_resp = self.client.post(
            reverse("create_community"), {"name": "Shard Club", "description": "Testing"}
        )
        self.assertEqual(create_resp.status_code, 302)
        community = Community.objects.get(name="Shard Club")
        self.assertFalse(db_router.is_legacy_id(community.id))
        self.assertEqual(comm_services.get_accepted_community_ids(self.owner), [community.id])

        list_resp = self.client.get(reverse("list_communities"))
        self.assertEqual(list_resp.status_code, 200)
        self.assertEqual([c.id for c in list_resp.context["communities"]], [community.id])

        with patch("communities.views.member_invited.send") as mock_invited:
            invite_resp = self.client.post(
                reverse("invite_member", kwargs={"id": community.id}),
                {"username": "cm_invitee"},
            )
        self.assertEqual(invite_resp.status_code, 302)
        mock_invited.assert_called_once()
        membership = CommunityMembership.objects.get(community=community, user=self.invitee)
        self.assertEqual(membership.status, "pending")
        self.assertEqual(comm_services.get_accepted_community_ids(self.invitee), [])

        self.client.force_login(self.invitee)
        resp_accept = self.client.post(
            reverse("respond_invitation", kwargs={"id": membership.id}),
            {"action": "accept"},
        )
        self.assertEqual(resp_accept.status_code, 302)
        self.assertEqual(comm_services.get_accepted_community_ids(self.invitee), [community.id])

        detail_resp = self.client.get(reverse("community_detail", kwargs={"id": community.id}))
        self.assertEqual(detail_resp.status_code, 200)
        self.assertEqual(len(detail_resp.context["members"]), 2)

        self.client.force_login(self.outsider)
        denied_resp = self.client.get(reverse("community_detail", kwargs={"id": community.id}))
        self.assertEqual(denied_resp.status_code, 302)

    def test_community_photo_feed_record_read_and_remove(self):
        community = Community.objects.create(name="Feed Club", creator=self.owner)
        CommunityMembership.objects.create(
            community=community, user=self.owner, role="creator", status="accepted"
        )
        photo = Photo.objects.create(
            user=self.owner, community=community, image="photos/c.jpg", caption="comm"
        )
        comm_services.record_community_photo(community.id, photo.id, photo.created_at)
        self.assertEqual(comm_services.get_community_photo_ids(community.id), [photo.id])

        self.client.force_login(self.owner)
        detail_resp = self.client.get(reverse("community_detail", kwargs={"id": community.id}))
        self.assertEqual(detail_resp.status_code, 200)
        self.assertEqual([p.id for p in detail_resp.context["photos"]], [photo.id])

        comm_services.remove_community_photo(community.id, photo.id)
        self.assertFalse(
            CommunityPhotoFeed.objects.filter(community_id=community.id, photo_id=photo.id).exists()
        )
