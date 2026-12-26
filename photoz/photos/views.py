import json
import logging
import re

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import F
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from bses.db_router import generate_entity_id_for_key
from bses.kafka import publish_kafka_event
from communities.services import (
    get_accepted_community_ids,
    get_community_by_id,
    is_user_member_of_community,
    record_community_photo,
    remove_community_photo,
)
from photos.cdn import invalidate_cache
from photos.forms import PhotoUploadForm
from photos.models import Comment, Like, Photo, PhotoTag
from photos.services import (
    get_photo_likes_count,
    get_photo_shard_alias,
    get_user_liked_photo_ids,
    get_user_photo_shard_alias,
    hydrate_comments_metadata,
    hydrate_photo_tags_users,
    hydrate_photos_metadata,
    is_photo_liked_by_user,
    mark_photo_deleted_tombstone,
    search_photos_by_hashtag,
    toggle_photo_like_redis,
)
from photos.signals import photo_commented, photo_deleted, photo_liked, user_tagged
from photos.templatetags.hashtag_tags import linkify_hashtags
from users.services import get_user_profile_by_username, search_users

logger = logging.getLogger("bses")


@login_required
def upload_photo(request):
    raw_community_id = request.GET.get("community")
    community = None
    if raw_community_id:
        try:
            community_id = int(raw_community_id)
        except (TypeError, ValueError) as err:
            raise Http404("Invalid community ID") from err
        community = get_community_by_id(community_id)
        if not is_user_member_of_community(request.user, community.id):
            messages.error(request, "You must be a member to upload to this community.")
            return redirect("community_detail", id=community.id)

    if request.method == "POST":
        form = PhotoUploadForm(request.POST, request.FILES, instance=Photo(user_id=request.user.id))
        if form.is_valid():
            photo = form.save(commit=False)
            photo.user = request.user
            photo.id = generate_entity_id_for_key(request.user.id)
            if community:
                photo.community = community
            db_alias = get_user_photo_shard_alias(request.user.id, for_write=True)
            photo.save(using=db_alias, force_insert=True)
            if community:
                record_community_photo(community.id, photo.id, photo.created_at)

            publish_kafka_event(
                "uploads",
                {"photo_id": photo.id, "user_id": request.user.id},
                key=str(request.user.id),
            )

            # Extract tags from caption and emit signals
            _process_photo_tags(photo, request.user, db_alias)

            client_compressed = request.POST.get("client_compressed", "false")
            logger.info(
                "Photo uploaded successfully by %s (Photo ID: %s, Client Compressed: %s)",
                request.user.username,
                photo.id,
                client_compressed,
            )
            messages.success(request, "Photo uploaded successfully!")
            if community:
                return redirect("community_detail", id=community.id)
            return redirect("profile", username=request.user.profile.username_display)

        logger.warning("Photo upload failed for %s: %s", request.user.username, form.errors)
    else:
        form = PhotoUploadForm()

    return render(request, "photos/upload.html", {"form": form, "community": community})


def _process_photo_tags(photo, tagger, db_alias: str):
    if not photo.caption:
        return
    usernames = set(re.findall(r"@([\w\.]+)", photo.caption))
    for username in usernames:
        profile = get_user_profile_by_username(username)
        if profile and profile.user_id != tagger.id:
            tag, created = PhotoTag.objects.using(db_alias).get_or_create(
                photo=photo, user=profile.user
            )
            if created:
                user_tagged.send(
                    sender=Photo,
                    photo=photo,
                    tagged_user=profile.user,
                    tagger=tagger,
                )


@login_required
def photo_detail(request, id):
    db_alias = get_photo_shard_alias(id, for_write=False)
    photo = get_object_or_404(Photo.objects.using(db_alias), id=id)
    hydrate_photos_metadata([photo])
    has_liked = is_photo_liked_by_user(photo.id, request.user.id)
    comments = hydrate_comments_metadata(
        list(Comment.objects.using(db_alias).filter(photo_id=photo.id).order_by("created_at"))
    )
    tagged_users = hydrate_photo_tags_users(
        list(PhotoTag.objects.using(db_alias).filter(photo_id=photo.id))
    )

    return render(
        request,
        "photos/detail.html",
        {
            "photo": photo,
            "likes_count": get_photo_likes_count(photo.id, photo.likes_count),
            "comments_count": photo.comments_count,
            "has_liked": has_liked,
            "comments": comments,
            "tagged_users": tagged_users,
        },
    )


@login_required
@require_POST
def delete_photo(request, id):
    db_alias = get_photo_shard_alias(id, for_write=True)
    photo = get_object_or_404(Photo.objects.using(db_alias), id=id)
    if photo.user_id != request.user.id:
        logger.warning(
            "Unauthorized photo deletion attempt by %s on photo %s", request.user.username, id
        )
        return JsonResponse({"error": "Unauthorized"}, status=403)

    photo_id = photo.id
    community_id = photo.community_id
    image_path = photo.image.name
    tagged_user_ids = list(
        PhotoTag.objects.using(db_alias).filter(photo_id=photo_id).values_list("user_id", flat=True)
    )

    # Delete from DB first, then invalidate cache and set tombstone.
    photo.delete(using=db_alias)
    if community_id:
        remove_community_photo(community_id, photo_id)
    invalidate_cache(image_path)
    mark_photo_deleted_tombstone(photo_id)

    # Emit deletion signal
    photo_deleted.send(
        sender=Photo,
        user=request.user,
        photo_id=photo_id,
        tagged_user_ids=tagged_user_ids,
    )

    logger.info("Photo %s deleted by %s", id, request.user.username)
    messages.success(request, "Photo deleted.")
    return redirect("profile", username=request.user.profile.username_display)


@login_required
@require_POST
def toggle_like(request, id):
    db_alias = get_photo_shard_alias(id, for_write=True)
    photo = get_object_or_404(Photo.objects.using(db_alias), id=id)
    has_liked, likes_count = toggle_photo_like_redis(photo.id, request.user.id, photo.likes_count)

    if has_liked:
        publish_kafka_event(
            "likes",
            {"photo_id": photo.id, "user_id": request.user.id},
            key=str(photo.id),
        )
        logger.info("User %s liked photo %s", request.user.username, id)
        if photo.user_id != request.user.id:
            photo_liked.send(sender=Like, photo=photo, liker=request.user)
    else:
        with transaction.atomic(using=db_alias):
            deleted_count, _ = (
                Like.objects.using(db_alias).filter(user_id=request.user.id, photo=photo).delete()
            )
            if deleted_count > 0:
                Photo.objects.using(db_alias).filter(id=photo.id, likes_count__gt=0).update(
                    likes_count=F("likes_count") - 1
                )
        logger.info("User %s unliked photo %s", request.user.username, id)

    return JsonResponse({"has_liked": has_liked, "likes_count": likes_count})


@login_required
@require_POST
def add_comment(request, id):
    db_alias = get_photo_shard_alias(id, for_write=True)
    photo = get_object_or_404(Photo.objects.using(db_alias), id=id)
    try:
        data = json.loads(request.body)
        text = data.get("text", "").strip()
    except (json.JSONDecodeError, KeyError):
        text = request.POST.get("text", "").strip()

    if not text:
        logger.warning("Empty comment attempt by %s on photo %s", request.user.username, id)
        return JsonResponse({"error": "Comment cannot be empty"}, status=400)

    with transaction.atomic(using=db_alias):
        comment = Comment.objects.using(db_alias).create(user=request.user, photo=photo, text=text)
        Photo.objects.using(db_alias).filter(id=photo.id).update(
            comments_count=F("comments_count") + 1
        )
    logger.info("Comment added by %s on photo %s", request.user.username, id)

    # Emit signal for decoupling components
    if photo.user_id != request.user.id:
        photo_commented.send(sender=Comment, photo=photo, commenter=request.user)

    return JsonResponse(
        {
            "id": comment.id,
            "text": comment.text,
            "html_text": linkify_hashtags(comment.text),
            "user_name": request.user.profile.first_name,
            "username_display": request.user.profile.username_display,
            "created_at": comment.created_at.strftime("%Y-%m-%d %H:%M:%S"),
        }
    )


@login_required
def search_view(request):
    query = request.GET.get("q", "").strip()

    if query.startswith("#"):
        return _search_photos_by_hashtag(request, query)
    return _search_users(request, query)


def _search_users(request, query):
    results = search_users(query)
    return render(
        request,
        "photos/search_results.html",
        {
            "query": query,
            "search_type": "users",
            "user_results": results,
        },
    )


def _search_photos_by_hashtag(request, query):
    page_size = getattr(settings, "BSES_PAGE_SIZE", 20)
    try:
        page_number = max(1, int(request.GET.get("page", 1)))
    except (TypeError, ValueError):
        page_number = 1

    my_communities = (
        get_accepted_community_ids(request.user) if request.user.is_authenticated else []
    )
    user_id = request.user.id if request.user.is_authenticated else None
    page_photos, total_count = search_photos_by_hashtag(
        query, user_id, my_communities, page_number, page_size
    )

    paginator = Paginator(range(total_count), page_size)
    page_obj = paginator.get_page(page_number)
    page_obj.object_list = page_photos

    photo_ids = [p.id for p in page_photos]
    liked_photo_ids = get_user_liked_photo_ids(request.user.id, photo_ids)

    return render(
        request,
        "photos/search_results.html",
        {
            "query": query,
            "search_type": "photos",
            "page_obj": page_obj,
            "liked_photo_ids": liked_photo_ids,
        },
    )
