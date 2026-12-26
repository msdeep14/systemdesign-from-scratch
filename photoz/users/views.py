import logging
import uuid

from django.contrib import messages
from django.contrib.auth import authenticate, get_user_model, login, logout
from django.contrib.auth.decorators import login_required
from django.db import connections, transaction
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from bses.db_router import generate_random_entity_id
from bses.id_generator import is_legacy_id
from bses.kafka import publish_kafka_event
from newsfeed.services import invalidate_feed_cache
from photos.services import get_user_public_photos
from users.forms import UserProfileEditForm, UserRegistrationForm
from users.models import Follow, UserProfile
from users.services import (
    delete_reverse_follow,
    get_follow_shard_alias,
    get_follower_count,
    get_follower_ids_by_user_id,
    get_user_profile_by_username,
    get_user_shard_alias,
    increment_follower_count_redis,
    release_username,
    reserve_username,
    resolve_user_id_by_username,
    search_users,
)

logger = logging.getLogger("bses")


def signup_view(request):
    if request.user.is_authenticated:
        return redirect("newsfeed")

    if request.method == "POST":
        form = UserRegistrationForm(request.POST)
        if form.is_valid():
            username_display = form.cleaned_data.get("username_display")
            new_user_id = generate_random_entity_id()
            if not reserve_username(username_display, new_user_id):
                form.add_error("username_display", "This username is already taken.")
                return render(request, "users/signup.html", {"form": form})

            django_username = str(uuid.uuid4())[:30]
            user_model = get_user_model()
            user_alias = get_user_shard_alias(new_user_id, for_write=True)
            try:
                with transaction.atomic(using=user_alias):
                    user = user_model.objects.db_manager(user_alias).create_user(
                        id=new_user_id,
                        username=django_username,
                        password=form.cleaned_data.get("password"),
                        first_name=form.cleaned_data.get("first_name"),
                        last_name=form.cleaned_data.get("last_name"),
                    )
                    UserProfile.objects.using(user_alias).create(
                        user=user,
                        username_display=username_display,
                        first_name=form.cleaned_data.get("first_name"),
                        last_name=form.cleaned_data.get("last_name"),
                    )
            except Exception:
                release_username(username_display)
                raise
            login(request, user, backend="bses.auth_backend.ShardedAuthBackend")
            logger.info("User signed up successfully: %s", username_display)
            messages.success(request, f"Welcome, {username_display}!")
            return redirect("newsfeed")

        logger.warning("Signup form invalid: %s", form.errors)
    else:
        form = UserRegistrationForm()

    return render(request, "users/signup.html", {"form": form})


def login_view(request):
    if request.user.is_authenticated:
        return redirect("newsfeed")

    if request.method == "POST":
        username_display = request.POST.get("username")
        password = request.POST.get("password")
        user_id = resolve_user_id_by_username(username_display) if username_display else None
        user = authenticate(request, user_id=user_id, password=password) if user_id else None
        if user is not None:
            login(request, user)
            logger.info("User logged in successfully: %s", username_display)
            return redirect("newsfeed")
        logger.warning("Invalid login attempt for username: %s", username_display)
        messages.error(request, "Invalid username or password.")

    return render(request, "users/login.html")


@require_POST
def logout_view(request):
    logger.info("User logged out: %s", request.user.username)
    logout(request)
    return redirect("login")


def profile_view(request, username):
    profile = get_user_profile_by_username(username)
    if profile is None:
        raise Http404("User not found")
    user_obj = profile.user

    photos = get_user_public_photos(user_obj.id)

    followers_count = get_follower_count(user_obj.id, profile.follower_count)
    target_follow_alias = get_follow_shard_alias(user_obj.id, for_write=False)
    following_count = (
        Follow.objects.using(target_follow_alias).filter(follower_id=user_obj.id).count()
    )

    is_following = False
    if request.user.is_authenticated and request.user != user_obj:
        viewer_follow_alias = get_follow_shard_alias(request.user.id, for_write=False)
        is_following = (
            Follow.objects.using(viewer_follow_alias)
            .filter(follower_id=request.user.id, following_id=user_obj.id)
            .exists()
        )

    context = {
        "profile": profile,
        "photos": photos,
        "followers_count": followers_count,
        "following_count": following_count,
        "is_following": is_following,
    }
    return render(request, "users/profile.html", context)


@login_required
def edit_profile_view(request, username):
    profile = get_user_profile_by_username(username)
    if profile is None:
        raise Http404("User not found")

    if request.user != profile.user:
        logger.warning(
            "Unauthorized profile edit attempt by %s on profile %s", request.user.username, username
        )
        messages.error(request, "You can only edit your own profile.")
        return redirect("profile", username=username)

    if request.method == "POST":
        form = UserProfileEditForm(request.POST, request.FILES, instance=profile)
        if form.is_valid():
            user_alias = get_user_shard_alias(request.user.id, for_write=True)
            updated_profile = form.save(commit=False)
            updated_profile.save(using=user_alias)
            request.user.first_name = form.cleaned_data.get("first_name")
            request.user.last_name = form.cleaned_data.get("last_name")
            request.user.save(using=user_alias)
            logger.info("Profile updated successfully: %s", username)
            messages.success(request, "Profile updated successfully.")
            return redirect("profile", username=username)

        logger.warning("Profile edit form invalid for %s: %s", username, form.errors)
    else:
        form = UserProfileEditForm(instance=profile)

    return render(request, "users/edit_profile.html", {"form": form, "profile": profile})


@login_required
@require_POST
def delete_account_view(request, username):
    profile = get_user_profile_by_username(username)
    if profile is None:
        raise Http404("User not found")

    if request.user != profile.user:
        logger.warning(
            "Unauthorized account delete attempt by %s on %s", request.user.username, username
        )
        messages.error(request, "Unauthorized")
        return redirect("profile", username=username)

    user = request.user
    user_alias = get_user_shard_alias(user.id, for_write=True)
    follower_ids = get_follower_ids_by_user_id(user.id)

    if is_legacy_id(user.id):
        user.delete(using=user_alias)
    else:
        user_model = get_user_model()
        with transaction.atomic(using=user_alias):
            UserProfile.objects.using(user_alias).filter(user_id=user.id).delete()
            user_model.groups.through.objects.using(user_alias).filter(user_id=user.id).delete()
            user_model.user_permissions.through.objects.using(user_alias).filter(
                user_id=user.id
            ).delete()
            with connections[user_alias].cursor() as cursor:
                cursor.execute("DELETE FROM auth_user WHERE id = %s", [user.id])

    for f_id in follower_ids:
        invalidate_feed_cache(f_id)
    invalidate_feed_cache(user.id)
    release_username(username)
    publish_kafka_event(
        "user_deletions",
        {"user_id": user.id, "username_display": username},
        key=str(user.id),
    )
    logout(request)
    logger.info("Account deleted: %s", username)
    messages.success(request, "Your account has been deleted.")
    return redirect("login")


@login_required
@require_POST
def toggle_follow_view(request, username):
    profile = get_user_profile_by_username(username)
    if profile is None:
        raise Http404("User not found")
    target_user = profile.user

    if request.user == target_user:
        return JsonResponse({"error": "Cannot follow yourself"}, status=400)

    follow_alias = get_follow_shard_alias(request.user.id, for_write=True)
    follow_obj = (
        Follow.objects.using(follow_alias)
        .filter(follower_id=request.user.id, following_id=target_user.id)
        .first()
    )

    if follow_obj:
        follow_obj.delete(using=follow_alias)
        delete_reverse_follow(request.user.id, target_user.id)
        is_following = False
        logger.info("User %s unfollowed %s", request.user.username, target_user.username)
    else:
        publish_kafka_event(
            "follows",
            {"follower_id": request.user.id, "following_id": target_user.id},
            key=str(target_user.id),
        )
        increment_follower_count_redis(target_user.id)
        is_following = True
        logger.info("User %s followed %s", request.user.username, target_user.username)

    invalidate_feed_cache(request.user.id)

    followers_count = get_follower_count(target_user.id, profile.follower_count)

    return JsonResponse({"is_following": is_following, "followers_count": followers_count})


@login_required
def search_users_json(request):
    query = request.GET.get("q", "").strip()
    if not query:
        return JsonResponse([])

    users = search_users(query)
    results = [
        {
            "username": u.username_display,
            "name": f"{u.first_name} {u.last_name}".strip(),
            "avatar": u.profile_picture.url if u.profile_picture else "",
        }
        for u in users
    ]
    return JsonResponse(results, safe=False)
