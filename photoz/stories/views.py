import logging
import re

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from bses.db_router import generate_entity_id_for_key
from stories.forms import StoryUploadForm
from stories.models import Story
from stories.services import (
    get_story_shard_alias,
    get_user_story_shard_alias,
    hydrate_stories_metadata,
)
from stories.signals import story_user_tagged
from users.services import get_user_profile_by_username

logger = logging.getLogger("bses")


def _process_story_tags(story, tagger):
    if not story.caption:
        return
    usernames = set(re.findall(r"@([\w\.]+)", story.caption))
    for username in usernames:
        profile = get_user_profile_by_username(username)
        if profile and profile.user_id != tagger.id:
            story_user_tagged.send(
                sender=Story,
                story=story,
                tagged_user=profile.user,
                tagger=tagger,
            )


@login_required
def upload_story(request):
    if request.method == "POST":
        form = StoryUploadForm(request.POST, request.FILES, instance=Story(user_id=request.user.id))
        if form.is_valid():
            story = form.save(commit=False)
            story.user = request.user
            story.id = generate_entity_id_for_key(request.user.id)
            db_alias = get_user_story_shard_alias(request.user.id, for_write=True)
            story.save(using=db_alias, force_insert=True)
            _process_story_tags(story, request.user)
            logger.info(
                "Story uploaded successfully by %s (Story ID: %s)", request.user.username, story.id
            )
            messages.success(request, "Story uploaded successfully!")
            return redirect("newsfeed")
        logger.warning("Story upload failed for %s: %s", request.user.username, form.errors)
    else:
        form = StoryUploadForm()

    return render(request, "stories/upload.html", {"form": form})


@login_required
def view_story(request, id):
    db_alias = get_story_shard_alias(id, for_write=False)
    story = get_object_or_404(Story.objects.using(db_alias), id=id)
    hydrate_stories_metadata([story])

    now = timezone.now()
    user_active_stories = list(
        Story.objects.using(db_alias)
        .filter(user_id=story.user_id, created_at__gte=now - timezone.timedelta(hours=24))
        .order_by("created_at")
    )

    current_index = -1
    for i, s in enumerate(user_active_stories):
        if s.id == story.id:
            current_index = i
            break

    if current_index == -1:
        # Fallback if accessed via direct link and story expired
        user_active_stories = [story]
        current_index = 0

    next_story = (
        user_active_stories[current_index + 1]
        if current_index + 1 < len(user_active_stories)
        else None
    )
    prev_story = user_active_stories[current_index - 1] if current_index - 1 >= 0 else None

    return render(
        request,
        "stories/view.html",
        {
            "story": story,
            "next_story": next_story,
            "prev_story": prev_story,
            "user_active_stories": user_active_stories,
            "current_index": current_index,
        },
    )
