import csv
import tempfile
from pathlib import Path

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from accounts.models import Branch
from library.models import Book, BookCopy


class AccessionRegisterImportTests(TestCase):
    headers = [
        'Accession Number', 'Titile', 'Clean_Title', 'Author', 'Ed',
        'Place & Publisher', 'Year', 'Class No', 'Remark', 'Branch',
        'Confidence', 'Classification_Reason', 'Classification_Status',
    ]

    def write_csv(self, rows):
        temp_file = tempfile.NamedTemporaryFile(
            mode='w',
            encoding='utf-8-sig',
            newline='',
            suffix='.csv',
            delete=False,
        )
        try:
            writer = csv.DictWriter(temp_file, fieldnames=self.headers)
            writer.writeheader()
            writer.writerows(rows)
            temp_file.close()
            self.addCleanup(Path(temp_file.name).unlink, missing_ok=True)
            return temp_file.name
        except Exception:
            temp_file.close()
            Path(temp_file.name).unlink(missing_ok=True)
            raise

    def row(self, accession='00001', branch='CSE', **overrides):
        values = {
            'Accession Number': accession,
            'Titile': 'A Test Title',
            'Clean_Title': 'A Test Title',
            'Author': 'A. Author',
            'Ed': '2nd',
            'Place & Publisher': 'Test Press',
            'Year': '2023',
            'Class No': '510/AUT',
            'Remark': 'Reviewed',
            'Branch': branch,
            'Confidence': 'High',
            'Classification_Reason': 'Test classification',
            'Classification_Status': 'Auto-classified; verify',
        }
        values.update(overrides)
        return values

    def test_import_preserves_accession_values_and_is_repeatable(self):
        csv_path = self.write_csv([
            self.row(),
            self.row(branch='CSE'),
            self.row('00002', branch='Needs Review', Clean_Title='Another Title'),
        ])

        call_command('import_accession_register', file=csv_path)
        call_command('import_accession_register', file=csv_path)

        self.assertEqual(Book.objects.count(), 2)
        self.assertEqual(BookCopy.objects.count(), 2)
        copy = BookCopy.objects.get(accession_number='00001')
        self.assertEqual(copy.branch.name, 'CSE')
        self.assertEqual(copy.book.isbn, None)
        self.assertEqual(copy.book.total_copies, 1)
        self.assertEqual(copy.book.available_copies, 1)
        unassigned = BookCopy.objects.get(accession_number='00002')
        self.assertEqual(unassigned.branch.name, 'Unassigned (Needs Review)')
        self.assertIn('Classification: Auto-classified; verify', unassigned.condition_notes)

    def test_import_skips_exact_duplicate_accession_rows(self):
        csv_path = self.write_csv([self.row(), self.row()])

        call_command('import_accession_register', file=csv_path)

        self.assertEqual(Book.objects.count(), 1)
        self.assertEqual(BookCopy.objects.count(), 1)

    def test_import_rejects_conflicting_duplicate_accession_rows(self):
        csv_path = self.write_csv([
            self.row(),
            self.row(branch='Electrical'),
        ])

        with self.assertRaises(CommandError):
            call_command('import_accession_register', file=csv_path)

        self.assertEqual(Book.objects.count(), 0)
        self.assertEqual(BookCopy.objects.count(), 0)
        self.assertEqual(Branch.objects.count(), 0)
