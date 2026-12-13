"""Роли пользователей склада и права доступа к разделам."""
ADMIN = "Администратор"
MANAGER = "Заведующий складом"
KEEPER = "Кладовщик"
ROLES = (ADMIN, MANAGER, KEEPER)

STOCK = (ADMIN, MANAGER, KEEPER)   # приёмка, размещение, перемещения, отгрузка, остатки
MANAGE = (ADMIN, MANAGER)          # инвентаризация, списание, поставщики, журнал
ALL = STOCK


def warehouse_access(request):
    from django.conf import settings

    from .models import Notification

    user = request.user
    roles = set(user.groups.values_list("name", flat=True)) if user.is_authenticated else set()
    return {
        "can_stock": user.is_superuser or bool(roles.intersection(STOCK)),
        "can_manage": user.is_superuser or bool(roles.intersection(MANAGE)),
        "can_manage_users": user.is_superuser or ADMIN in roles,
        "warehouse_roles": ", ".join(sorted(roles)) or (ADMIN if user.is_superuser else ""),
        "unread_notifications": Notification.objects.filter(is_read=False).count() if user.is_authenticated else 0,
        "store_name": settings.STORE_NAME,
    }


DIRECTORY_MODELS = ("category", "product", "sku", "zone", "cell", "supplier")


def ensure_admin_directory_access():
    """Роль «Администратор» ведёт справочники товаров и ячеек в административной панели."""
    from django.contrib.auth.models import Group, Permission

    group, _ = Group.objects.get_or_create(name=ADMIN)
    group.permissions.add(*Permission.objects.filter(content_type__app_label="warehouse",
                                                     content_type__model__in=DIRECTORY_MODELS))
    return group
