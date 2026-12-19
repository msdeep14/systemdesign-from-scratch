from collections.abc import Iterable

from django.shortcuts import get_object_or_404

from communities.models import Community, CommunityMembership


def get_community_by_id(community_id):
    """Fetches a community by its ID."""
    return get_object_or_404(Community, id=community_id)


def get_communities_by_ids(community_ids: Iterable[int]) -> dict[int, Community]:
    """Return {community_id: Community} in one query."""
    ids = {cid for cid in community_ids if cid is not None}
    if not ids:
        return {}
    return {c.id: c for c in Community.objects.filter(id__in=ids)}


def get_accepted_community_ids(user):
    """Returns a list of community IDs where the user has an accepted membership."""
    return list(
        CommunityMembership.objects.filter(user=user, status="accepted").values_list(
            "community", flat=True
        )
    )


def is_user_member_of_community(user, community_id):
    """Checks if a user is an accepted member of a specific community."""
    return CommunityMembership.objects.filter(
        community_id=community_id, user=user, status="accepted"
    ).exists()
