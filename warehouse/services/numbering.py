"""Генерация сквозных номеров документов вида «ПРЕФИКС-00001»."""
import re

from django.db import connection
from django.db.models.functions import Length


def lock_document_numbers(model):
    """Сериализует выдачу номеров одной модели до конца текущей транзакции."""
    if connection.vendor == "postgresql":
        if not connection.in_atomic_block:
            raise RuntimeError("Номера документов выдаются внутри транзакции")
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", [model._meta.db_table])


def next_number(model, prefix):
    stem = f"{prefix}-"
    last = (model.objects.filter(number__regex=rf"^{re.escape(stem)}[0-9]+$")
            .order_by(Length("number").desc(), "-number").values_list("number", flat=True).first())
    number = int(last.removeprefix(stem)) + 1 if last else 1
    return f"{stem}{number:05d}"
