import re

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from accounts.models import Branch
from library.models import Book, BookContentGuide
from library.spreadsheets import read_xlsx_records


REQUIRED_HEADERS = {
    'Branch',
    'Title',
    'Author',
    'What the book covers',
    'How it is useful for the branch',
    'Also useful for',
    'Level',
}
BRANCH_CODES = {
    'artificial intelligence and data science': 'AIDS',
    'computer science engineering': 'CSE',
    'electrical engineering': 'ELEC',
    'electronics and telecommunication': 'ETC',
    'mechanical and automation': 'MECH',
}


def _normalize(value):
    return re.sub(r'[^a-z0-9]+', ' ', value.casefold()).strip()


def _read_book_rows(workbook_path):
    try:
        with open(workbook_path, 'rb') as workbook:
            data_rows = read_xlsx_records(workbook, sheet_name='Book Summaries')
    except (OSError, ValueError) as exc:
        raise CommandError(str(exc)) from exc
    if not data_rows:
        raise CommandError('The "Book Summaries" sheet is empty.')
    missing_headers = REQUIRED_HEADERS - set(data_rows[0])
    if missing_headers:
        raise CommandError(
            'Missing required columns: ' + ', '.join(sorted(missing_headers))
        )
    return data_rows


class Command(BaseCommand):
    help = 'Import branch-specific student book summaries from an .xlsx guide.'

    def add_arguments(self, parser):
        parser.add_argument('workbook', help='Path to the book content guide .xlsx file')

    def handle(self, *args, **options):
        records = _read_book_rows(options['workbook'])
        books_by_bibliography = {}
        for book in Book.objects.all():
            key = (_normalize(book.title), _normalize(book.author))
            books_by_bibliography.setdefault(key, []).append(book)

        branches_by_code = {
            branch.code.upper(): branch
            for branch in Branch.objects.all()
        }
        unmatched = []
        prepared = []
        for record in records:
            branch_code = BRANCH_CODES.get(_normalize(record['Branch']))
            branch = branches_by_code.get(branch_code)
            if not branch:
                unmatched.append(f"branch {record['Branch']!r}")
                continue
            key = (_normalize(record['Title']), _normalize(record['Author']))
            books = books_by_bibliography.get(key, [])
            if not books:
                unmatched.append(f"title/author {record['Title']!r} / {record['Author']!r}")
                continue
            for book in books:
                prepared.append((book, branch, record))

        if unmatched:
            raise CommandError(
                'Import stopped; unmatched workbook data:\n' + '\n'.join(unmatched[:30])
            )

        created_count = 0
        updated_count = 0
        with transaction.atomic():
            for book, branch, record in prepared:
                _, created = BookContentGuide.objects.update_or_create(
                    book=book,
                    branch=branch,
                    defaults={
                        'summary': record['What the book covers'],
                        'branch_usefulness': record['How it is useful for the branch'],
                        'also_useful_for': record['Also useful for'],
                        'level': record['Level'],
                    },
                )
                if created:
                    created_count += 1
                else:
                    updated_count += 1

        self.stdout.write(self.style.SUCCESS(
            f'Book content guide imported. Workbook rows: {len(records)}, '
            f'guides created: {created_count}, updated: {updated_count}.'
        ))
