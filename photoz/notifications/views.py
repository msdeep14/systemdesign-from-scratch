import logging

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_POST

from notifications.models import Notification
from notifications.services import (
    get_notification_shard_alias,
    hydrate_and_filter_notifications,
)

logger = logging.getLogger("bses")


@login_required
def notification_list(request):
    db_alias = get_notification_shard_alias(request.user.id, for_write=False)
    notifications = (
        Notification.objects.using(db_alias)
        .filter(recipient_id=request.user.id)
        .order_by("-created_at")
    )

    paginator = Paginator(notifications, getattr(settings, "BSES_PAGE_SIZE", 20))
    page_number = request.GET.get("page")
    page_obj = paginator.get_page(page_number)
    page_obj.object_list = hydrate_and_filter_notifications(list(page_obj.object_list))

    return render(request, "notifications/list.html", {"page_obj": page_obj})


@login_required
@require_POST
def mark_read(request, id):
    db_alias = get_notification_shard_alias(request.user.id, for_write=True)
    notification = get_object_or_404(
        Notification.objects.using(db_alias), id=id, recipient_id=request.user.id
    )
    notification.is_read = True
    notification.save(using=db_alias)
    logger.info(f"User {request.user.username} marked notification {id} as read")
    return JsonResponse({"status": "ok"})


@login_required
@require_POST
def mark_all_read(request):
    db_alias = get_notification_shard_alias(request.user.id, for_write=True)
    count = (
        Notification.objects.using(db_alias)
        .filter(recipient_id=request.user.id, is_read=False)
        .update(is_read=True)
    )
    logger.info(f"User {request.user.username} marked all {count} notifications as read")
    return JsonResponse({"status": "ok"})
