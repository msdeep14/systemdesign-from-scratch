import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import Http404
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from bses.db_router import generate_random_entity_id
from communities.forms import CommunityForm
from communities.models import Community, CommunityMembership
from communities.services import (
    get_accepted_community_ids,
    get_communities_by_ids,
    get_community_by_id,
    get_community_member_counts,
    get_community_photo_ids,
    get_community_shard_alias,
    get_membership_for_user,
    sync_user_community_membership,
)
from communities.signals import invitation_accepted, member_invited
from photos.services import get_community_photos, get_photos_by_ids
from users.services import get_user_profile_by_username, get_users_with_profiles_by_ids

logger = logging.getLogger("bses")


@login_required
def list_communities(request):
    community_ids = get_accepted_community_ids(request.user)
    communities = list(get_communities_by_ids(community_ids).values())
    counts = get_community_member_counts([c.id for c in communities])
    for community in communities:
        community.member_count = counts.get(community.id, 0)
    return render(request, "communities/list.html", {"communities": communities})


@login_required
def create_community(request):
    if request.method == "POST":
        new_community_id = generate_random_entity_id()
        form = CommunityForm(
            request.POST, instance=Community(id=new_community_id, creator_id=request.user.id)
        )
        if form.is_valid():
            community = form.save(commit=False)
            community.id = new_community_id
            community.creator_id = request.user.id
            alias = get_community_shard_alias(community.id, for_write=True)
            with transaction.atomic(using=alias):
                community.save(using=alias, force_insert=True)
                membership = CommunityMembership.objects.using(alias).create(
                    community_id=community.id,
                    user_id=request.user.id,
                    role="creator",
                    status="accepted",
                )
            sync_user_community_membership(
                request.user.id, community.id, membership.id, "creator", "accepted"
            )

            logger.info(
                "Community '%s' created successfully by %s", community.name, request.user.username
            )
            messages.success(request, f"Community '{community.name}' created successfully!")
            return redirect("community_detail", id=community.id)

        logger.warning("Community creation failed for %s: %s", request.user.username, form.errors)
    else:
        form = CommunityForm()

    return render(request, "communities/create.html", {"form": form})


@login_required
def community_detail(request, id):
    community = get_community_by_id(id)
    alias = get_community_shard_alias(community.id, for_write=False)

    is_member = (
        CommunityMembership.objects.using(alias)
        .filter(community_id=community.id, user_id=request.user.id, status="accepted")
        .exists()
    )
    if not is_member:
        logger.warning(
            "Unauthorized access attempt to community %s by %s", community.id, request.user.username
        )
        messages.error(request, "You are not a member of this community.")
        return redirect("list_communities")

    raw_members = list(
        CommunityMembership.objects.using(alias).filter(
            community_id=community.id, status="accepted"
        )
    )
    users_by_id = get_users_with_profiles_by_ids(
        [m.user_id for m in raw_members] + [community.creator_id]
    )
    members = []
    for member in raw_members:
        member_user = users_by_id.get(member.user_id)
        if member_user is not None:
            member.user = member_user
            members.append(member)
    creator = users_by_id.get(community.creator_id)

    photo_ids = get_community_photo_ids(community.id)
    photos = get_photos_by_ids(photo_ids) if photo_ids else get_community_photos(community.id)

    return render(
        request,
        "communities/detail.html",
        {"community": community, "creator": creator, "members": members, "photos": photos},
    )


@login_required
@require_POST
def invite_member(request, id):
    community = get_community_by_id(id)
    alias = get_community_shard_alias(community.id, for_write=True)
    username = request.POST.get("username")

    is_member = (
        CommunityMembership.objects.using(alias)
        .filter(community_id=community.id, user_id=request.user.id, status="accepted")
        .exists()
    )
    if not is_member:
        logger.warning(
            "Unauthorized invite attempt in community %s by %s", community.id, request.user.username
        )
        messages.error(request, "Only members can invite others.")
        return redirect("community_detail", id=community.id)

    profile = get_user_profile_by_username(username)
    if not profile:
        logger.warning("Invite failed: User '%s' not found by %s", username, request.user.username)
        messages.error(request, "User not found.")
        return redirect("community_detail", id=community.id)

    target_user = profile.user
    if target_user.id == request.user.id:
        logger.warning("Invite failed: %s tried to invite themselves", request.user.username)
        messages.error(request, "You cannot invite yourself.")
        return redirect("community_detail", id=community.id)

    existing = (
        CommunityMembership.objects.using(alias)
        .filter(community_id=community.id, user_id=target_user.id)
        .first()
    )
    if existing:
        if existing.status == "accepted":
            messages.error(request, f"{profile.username_display} is already a member.")
        elif existing.status == "pending":
            messages.info(
                request, f"An invitation is already pending for {profile.username_display}."
            )
        else:
            existing.status = "pending"
            existing.save(using=alias)
            sync_user_community_membership(
                target_user.id, community.id, existing.id, existing.role, "pending"
            )
            messages.success(request, f"Invitation re-sent to {profile.username_display}.")
    else:
        membership = CommunityMembership.objects.using(alias).create(
            community_id=community.id,
            user_id=target_user.id,
            role="member",
            status="pending",
        )
        sync_user_community_membership(
            target_user.id, community.id, membership.id, "member", "pending"
        )
        member_invited.send(
            sender=community.__class__,
            community=community,
            target_user=target_user,
            inviter=request.user,
            membership=membership,
        )
        logger.info(
            "Invitation to community %s sent to %s by %s",
            community.id,
            target_user.username,
            request.user.username,
        )
        messages.success(request, f"Invitation sent to {profile.username_display}.")

    return redirect("community_detail", id=community.id)


@login_required
@require_POST
def respond_invitation(request, id):
    membership = get_membership_for_user(request.user.id, id)
    if membership is None:
        raise Http404("Invitation not found")
    community = get_community_by_id(membership.community_id)
    comm_alias = get_community_shard_alias(membership.community_id, for_write=True)
    action = request.POST.get("action")

    if action == "accept":
        membership.status = "accepted"
        membership.save(using=comm_alias)
        sync_user_community_membership(
            request.user.id, membership.community_id, membership.id, membership.role, "accepted"
        )
        invitation_accepted.send(sender=CommunityMembership, user=request.user)
        logger.info(
            "User %s accepted invitation to community %s",
            request.user.username,
            community.id,
        )
        messages.success(request, f"You have joined {community.name}!")
        return redirect("community_detail", id=community.id)

    if action == "reject":
        membership.status = "rejected"
        membership.save(using=comm_alias)
        sync_user_community_membership(
            request.user.id, membership.community_id, membership.id, membership.role, "rejected"
        )
        logger.info(
            "User %s rejected invitation to community %s",
            request.user.username,
            community.id,
        )
        messages.success(request, f"You rejected the invitation to {community.name}.")
        return redirect("notification_list")

    return redirect("notification_list")
