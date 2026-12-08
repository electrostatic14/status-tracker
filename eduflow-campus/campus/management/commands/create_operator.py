from getpass import getpass

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, transaction

from campus.access import audit
from campus.models import Role, RoleAssignment


class Command(BaseCommand):
    help = "Создать технического администратора для начальной настройки портала."

    def add_arguments(self, parser):
        parser.add_argument("username", help="Логин первого оператора.")

    def handle(self, *args, **options):
        user = get_user_model()(username=options["username"])
        try:
            user.full_clean(exclude=["password"])
        except ValidationError as error:
            raise CommandError(" ".join(error.messages)) from error
        password = getpass("Пароль оператора: ")
        if password != getpass("Повторите пароль: "):
            raise CommandError("Пароли не совпадают.")
        try:
            validate_password(password, user)
            user.set_password(password)
            with transaction.atomic():
                user.save()
                RoleAssignment.objects.create(user=user, role=Role.TECH)
                audit(None, "account.bootstrap", user)
        except ValidationError as error:
            raise CommandError(" ".join(error.messages)) from error
        except IntegrityError as error:
            raise CommandError("Этот логин уже занят.") from error
        self.stdout.write(self.style.SUCCESS(f"Оператор создан: {user.username}"))
