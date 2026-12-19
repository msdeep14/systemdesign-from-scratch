from notifications.services import get_unread_notification_count


def unread_count(request):
    if request.user.is_authenticated:
        return {"unread_count": get_unread_notification_count(request.user.id)}
    return {"unread_count": 0}
