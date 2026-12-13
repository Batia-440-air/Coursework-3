"""Заполнить демо-данными только пустую базу (используется при сборке на Render)."""
from django.core.management import BaseCommand, call_command

from warehouse.models import SKU


class Command(BaseCommand):
    help = "Запустить seed_demo, если в базе ещё нет товаров"

    def handle(self, *args, **options):
        if SKU.objects.exists():
            self.stdout.write("В базе уже есть данные — демо-данные не загружаются.")
            return
        call_command("seed_demo")
