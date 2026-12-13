"""Фильтры журналов документов: поиск, статус, период, справочные поля и пометка на удаление."""
from datetime import date, datetime, time, timedelta

from django.db.models import Q
from django.utils import timezone

MARK_CHOICES = (("", "Показывать помеченные"), ("hide", "Скрыть помеченные"), ("only", "Только помеченные"))


def _parse_date(value):
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


def _day_start(day):
    return timezone.make_aware(datetime.combine(day, time.min))


def filter_documents(request, queryset, *, search, statuses, selects=(), placeholder="Номер или комментарий",
                     date_field="created_at"):
    """Применяет фильтры из GET-параметров и возвращает (queryset, описание панели фильтров для шаблона).

    statuses — [(значение, подпись, (статусы,...)), ...]; selects — [(параметр, подпись, [(значение, подпись)], поле)].
    """
    params = request.GET
    q = params.get("q", "").strip()
    if q:
        condition = Q()
        for field in search:
            condition |= Q(**{f"{field}__icontains": q})
        # подзапрос, чтобы поиск по строкам документа не размножал записи и не искажал суммы
        queryset = queryset.filter(pk__in=queryset.model.objects.filter(condition).values("pk"))

    status = params.get("status", "")
    status_map = {value: codes for value, _, codes in statuses}
    if status in status_map:
        queryset = queryset.filter(status__in=status_map[status])
    else:
        status = ""

    select_state = []
    for name, label, options, field in selects:
        value = params.get(name, "")
        if value and value in {str(v) for v, _ in options}:
            queryset = field(queryset, value) if callable(field) else queryset.filter(**{field: value})
        else:
            value = ""
        select_state.append({"name": name, "label": label, "value": value,
                             "options": [(str(v), title) for v, title in options]})

    date_from, date_to = _parse_date(params.get("from")), _parse_date(params.get("to"))
    if date_from:
        queryset = queryset.filter(**{f"{date_field}__gte": _day_start(date_from)})
    if date_to:
        queryset = queryset.filter(**{f"{date_field}__lt": _day_start(date_to) + timedelta(days=1)})

    mark = params.get("mark", "")
    if mark == "hide":
        queryset = queryset.filter(deletion_mark=False)
    elif mark == "only":
        queryset = queryset.filter(deletion_mark=True)
    else:
        mark = ""

    active = bool(q or status or date_from or date_to or mark or any(s["value"] for s in select_state))
    panel = {
        "q": q, "placeholder": placeholder,
        "status": status, "statuses": [(value, label) for value, label, _ in statuses],
        "selects": select_state,
        "date_from": date_from.isoformat() if date_from else "",
        "date_to": date_to.isoformat() if date_to else "",
        "mark": mark, "marks": MARK_CHOICES,
        "active": active,
    }
    return queryset, panel


OPEN_DONE_CANCEL = [
    ("open", "Не проведённые", ("draft", "progress")),
    ("done", "Проведённые", ("done",)),
    ("cancel", "Отменённые", ("cancel",)),
]
