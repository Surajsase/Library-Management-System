import csv
import re
from decimal import Decimal, InvalidOperation

from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, transaction

from accounts.models import Branch
from library.models import Book, BookCopy


BRANCH_NAMES = {
    'mechanical and automation': ('Mechanical and Automation', 'MECH'),
    'cse': ('CSE', 'CSE'),
    'electronics and telecommunication': ('Electronics and Telecommunication', 'ETC'),
    'electrical': ('Electrical', 'ELEC'),
    'ai&ds': ('AI&DS', 'AIDS'),
    'needs review': ('Unassigned (Needs Review)', 'UNASSIGNED'),
}


def _normalize(value):
    return ' '.join((value or '').split()).casefold()


def _book_key(row):
    return (
        _normalize(row['title']),
        _normalize(row['author']),
        _normalize(row['edition']),
        _normalize(row['publisher']),
    )


def _branch_for(value):
    normalized = _normalize(value)
    if normalized in BRANCH_NAMES:
        return BRANCH_NAMES[normalized]
    name = ' '.join((value or '').split())
    code = re.sub(r'[^A-Z0-9]', '', name.upper())[:20]
    if not name or not code:
        raise CommandError('Every accession row must have a branch classification.')
    return name, code


def _year(value):
    value = (value or '').strip()
    if not value.isdigit():
        return None
    year = int(value)
    return year if 1800 <= year <= 2100 else None


def _purchase_cost(value):
    value = (value or '').strip()
    if not value or value == '-':
        return None
    normalized = re.sub(r'[₹,\s]|/-$', '', value)
    try:
        cost = Decimal(normalized)
    except InvalidOperation as exc:
        raise CommandError(f'Invalid purchase cost {value!r} in the accession register.') from exc
    if cost < 0:
        raise CommandError(f'Purchase cost cannot be negative: {value!r}.')
    return cost.quantize(Decimal('0.01'))


def _copy_notes(row):
    details = []
    for label, column in (
        ('Classification', 'Classification_Status'),
        ('Confidence', 'Confidence'),
        ('Reason', 'Classification_Reason'),
        ('Remark', 'Remark'),
        ('Date', 'Date'),
        ('Pages', 'Pages'),
        ('Volume', 'Vol'),
        ('Source', 'Source'),
        ('Bill', 'Bill No. & Date'),
        ('Cost', 'Cost'),
        ('Withdrawal No.', 'Withdrawal No.'),
    ):
        value = ' '.join((row.get(column) or '').split())
        if value and value != '-':
            details.append(f'{label}: {value}')
    return '\n'.join(details)


class Command(BaseCommand):
    help = 'Import physical copies from the classified accession-register CSV.'

    def add_arguments(self, parser):
        parser.add_argument('--file', required=True, help='Path to Accession_Register_Classified_Improved.csv')

    def handle(self, *args, **options):
        file_path = options['file']
        try:
            with open(file_path, 'r', encoding='utf-8-sig', newline='') as source:
                reader = csv.DictReader(source)
                required = {'Accession Number', 'Clean_Title', 'Titile', 'Author', 'Ed', 'Place & Publisher', 'Branch'}
                missing = required.difference(reader.fieldnames or [])
                if missing:
                    raise CommandError(f'CSV is missing required columns: {", ".join(sorted(missing))}')
                rows = list(reader)
        except OSError as exc:
            raise CommandError(f'Could not read CSV file {file_path!r}: {exc}') from exc
        except csv.Error as exc:
            raise CommandError(f'Invalid CSV file {file_path!r}: {exc}') from exc

        normalized_rows = []
        accession_rows = {}
        for line_number, row in enumerate(rows, start=2):
            accession = ' '.join((row.get('Accession Number') or '').split())
            title = ' '.join((row.get('Clean_Title') or row.get('Titile') or '').split())
            author = ' '.join((row.get('Author') or '').split())
            if not accession or not title or not author:
                raise CommandError(
                    f'CSV row {line_number} is missing an accession number, title, or author.'
                )
            normalized = {
                **row,
                'accession': accession,
                'title': title[:300],
                'author': author[:300],
                'edition': ' '.join((row.get('Ed') or '').split())[:50],
                'publisher': ' '.join((row.get('Place & Publisher') or '').split())[:200],
                'class_number': ' '.join((row.get('Class No') or '').split())[:50],
                'branch': _branch_for(row.get('Branch', '')),
                'purchase_cost': _purchase_cost(row.get('Cost')),
            }
            if normalized['edition'] == '-':
                normalized['edition'] = ''
            if normalized['publisher'] == '-':
                normalized['publisher'] = ''
            if normalized['class_number'] == '-':
                normalized['class_number'] = ''
            previous = accession_rows.get(accession)
            if previous:
                same_copy = (
                    _book_key(previous) == _book_key(normalized)
                    and previous['branch'] == normalized['branch']
                )
                if not same_copy:
                    raise CommandError(
                        f'Accession number {accession!r} has conflicting records in the CSV.'
                    )
                continue
            accession_rows[accession] = normalized
            normalized_rows.append(normalized)

        branch_objects = {}
        book_objects = {}
        imported = 0
        existing = 0
        try:
            with transaction.atomic():
                for row in normalized_rows:
                    branch_name, branch_code = row['branch']
                    branch = Branch.objects.filter(name=branch_name).first()
                    if branch and branch.code != branch_code:
                        raise CommandError(
                            f'Branch {branch_name!r} exists with code {branch.code!r}, '
                            f'expected {branch_code!r}.'
                        )
                    if not branch:
                        branch = Branch.objects.filter(code=branch_code).first()
                        if branch and branch.name != branch_name:
                            raise CommandError(
                                f'Branch code {branch_code!r} is already assigned to {branch.name!r}.'
                            )
                        if not branch:
                            branch = Branch.objects.create(name=branch_name, code=branch_code)
                    branch_objects[row['branch']] = branch

                books_by_key = {}
                for book in Book.objects.all():
                    key = (
                        _normalize(book.title),
                        _normalize(book.author),
                        _normalize(book.edition),
                        _normalize(book.publisher),
                    )
                    books_by_key.setdefault(key, []).append(book)

                for row in normalized_rows:
                    key = _book_key(row)
                    candidates = books_by_key.get(key, [])
                    if len(candidates) > 1:
                        raise CommandError(
                            f'Multiple catalog records match {row["title"]!r}; resolve duplicates before importing.'
                        )
                    if candidates:
                        book = candidates[0]
                    else:
                        book = Book.objects.create(
                            isbn=None,
                            title=row['title'],
                            author=row['author'],
                            publisher=row['publisher'],
                            edition=row['edition'],
                            publication_year=_year(row.get('Year')),
                            shelf_number=row['class_number'],
                        )
                        books_by_key[key] = [book]
                    book_objects[key] = book

                    copy = BookCopy.objects.filter(accession_number=row['accession']).select_related(
                        'book', 'branch'
                    ).first()
                    branch = branch_objects[row['branch']]
                    if copy:
                        if (
                            copy.book_id != book.pk
                            or copy.branch_id != branch.pk
                        ):
                            raise CommandError(
                                f'Accession number {row["accession"]!r} already exists with different book/branch data.'
                            )
                        if copy.purchase_cost is None and row['purchase_cost'] is not None:
                            copy.purchase_cost = row['purchase_cost']
                            copy.save(update_fields=['purchase_cost'])
                        existing += 1
                        continue

                    notes = _copy_notes(row)
                    BookCopy.objects.create(
                        book=book,
                        branch=branch,
                        accession_number=row['accession'],
                        purchase_cost=row['purchase_cost'],
                        condition_notes=notes,
                    )
                    imported += 1

                affected_books = set(book.pk for book in book_objects.values())
                for book in Book.objects.filter(pk__in=affected_books):
                    book.recalculate_copies()
        except IntegrityError as exc:
            raise CommandError(f'Import stopped because the database rejected a duplicate value: {exc}') from exc

        self.stdout.write(self.style.SUCCESS(
            f'Accession register processed. Rows: {len(rows)}, imported copies: {imported}, '
            f'already present: {existing}, duplicate CSV rows skipped: {len(rows) - len(normalized_rows)}, '
            f'catalog titles: {len(book_objects)}.'
        ))
