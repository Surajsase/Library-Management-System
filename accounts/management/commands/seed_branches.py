from django.core.management.base import BaseCommand, CommandError
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from accounts.models import Branch, StudentProfile


class Command(BaseCommand):
    help = (
        'Create branch records from explicit NAME:CODE values. '
        'Academic-year choices are already defined by StudentProfile.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--branch',
            action='append',
            dest='branches',
            metavar='NAME:CODE',
            help='Branch to create (repeat for multiple branches). Existing exact matches are unchanged.',
        )

    def handle(self, *args, **options):
        branches = options['branches'] or []
        if not branches:
            years = ', '.join(
                f'{value} ({label})' for value, label in StudentProfile.AcademicYear.choices
            )
            self.stdout.write(f'Academic years already configured: {years}')
            self.stdout.write('Supply one or more --branch "NAME:CODE" arguments to add branches.')
            return

        created_count = 0
        existing_count = 0
        for value in branches:
            name, separator, code = value.partition(':')
            name = name.strip()
            code = code.strip()
            if not separator or not name or not code:
                raise CommandError(f'Invalid branch {value!r}; use NAME:CODE.')

            branch = Branch.objects.filter(code=code).first()
            if branch:
                if branch.name == name:
                    existing_count += 1
                    continue
                raise CommandError(
                    f'Branch code {code!r} already belongs to {branch.name!r}; refusing to rename it.'
                )
            branch = Branch(name=name, code=code)
            try:
                branch.full_clean()
            except ValidationError as exc:
                raise CommandError(f'Invalid branch {name!r}: {exc}') from exc
            try:
                with transaction.atomic():
                    branch.save()
            except IntegrityError as exc:
                if Branch.objects.filter(name=name, code=code).exists():
                    existing_count += 1
                    continue
                raise CommandError(f'Could not create branch {name!r}: {exc}') from exc
            created_count += 1

        self.stdout.write(
            self.style.SUCCESS(
                f'Branches complete. Created: {created_count}, already present: {existing_count}.'
            )
        )
