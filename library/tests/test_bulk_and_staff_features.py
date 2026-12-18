import io
import tempfile
import zipfile
from datetime import timedelta
from pathlib import Path

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.utils import timezone

from accounts.models import Branch, User
from library.management.commands.import_book_content_guide import _read_book_rows
from library.models import Book, BookCopy, StaffBorrower, StaffLoan


class BulkBookImportTests(TestCase):
    def setUp(self):
        self.branch = Branch.objects.create(name='Engineering', code='ENG')
        self.librarian = User.objects.create_user(
            username='librarian',
            email='librarian@example.edu',
            password='TestPass123!',
            role=User.Role.LIBRARIAN,
        )
        self.librarian.managed_branches.add(self.branch)
        self.client.force_login(self.librarian)

    def test_csv_import_previews_and_creates_reused_titles_and_copies(self):
        content = (
            'title,author,isbn,accession_number,branch_code,purchase_cost\n'
            'Algorithms,A. Author,9780000000001,ACC-BULK-1,ENG,125.50\n'
            'Algorithms,A. Author,9780000000001,ACC-BULK-2,ENG,125.50\n'
        ).encode()
        response = self.client.post('/books/import/', {
            'action': 'preview',
            'file': SimpleUploadedFile('books.csv', content, content_type='text/csv'),
        })

        self.assertEqual(response.status_code, 200)
        preview = response.context['preview']
        self.assertEqual(len(preview['rows']), 2)
        self.assertEqual(preview['errors'], [])
        self.assertFalse(Book.objects.exists())

        response = self.client.post('/books/import/', {
            'action': 'confirm',
            'token': preview['token'],
        })

        self.assertEqual(response.status_code, 302)
        book = Book.objects.get(isbn='9780000000001')
        self.assertEqual(book.total_copies, 2)
        self.assertEqual(book.available_copies, 2)
        self.assertEqual(
            set(book.copies.values_list('accession_number', flat=True)),
            {'ACC-BULK-1', 'ACC-BULK-2'},
        )

    def test_xlsx_import_reads_first_worksheet(self):
        upload = self.make_xlsx_upload([
            ['title', 'author', 'accession_number', 'branch_code'],
            ['Excel Book', 'A. Writer', 'ACC-XLSX-1', 'ENG'],
        ])

        response = self.client.post('/books/import/', {
            'action': 'preview',
            'file': upload,
        }, format='multipart')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['preview']['rows']), 1)
        self.assertEqual(response.context['preview']['rows'][0]['title'], 'Excel Book')

    def test_existing_content_guide_reader_uses_its_named_worksheet(self):
        upload = self.make_xlsx_upload([
            [
                'Branch', 'Title', 'Author', 'What the book covers',
                'How it is useful for the branch', 'Also useful for', 'Level',
            ],
            [
                'Engineering', 'Guide Book', 'A. Writer', 'Book topics',
                'Engineering use', 'Computer Science', 'Undergraduate',
            ],
        ], sheet_name='Book Summaries')
        with tempfile.NamedTemporaryFile(suffix='.xlsx', delete=False) as workbook:
            workbook.write(upload.read())
            workbook_path = Path(workbook.name)
        self.addCleanup(workbook_path.unlink, missing_ok=True)

        records = _read_book_rows(workbook_path)

        self.assertEqual(records[0]['Title'], 'Guide Book')
        self.assertEqual(records[0]['Branch'], 'Engineering')

    def test_rows_with_unknown_branch_or_duplicate_accession_are_skipped(self):
        content = (
            'title,author,accession_number,branch_code\n'
            'Good Book,A. Author,ACC-GOOD,ENG\n'
            'Bad Branch,A. Author,ACC-BAD,OUT\n'
            'Duplicate Book,A. Author,ACC-GOOD,ENG\n'
        ).encode()
        response = self.client.post('/books/import/', {
            'action': 'preview',
            'file': SimpleUploadedFile('books.csv', content, content_type='text/csv'),
        })

        self.assertEqual(len(response.context['preview']['rows']), 1)
        self.assertEqual(len(response.context['preview']['errors']), 2)

    def test_csv_template_download_is_get_only(self):
        response = self.client.get('/books/import/template/')
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'accession_number', response.content)

        response = self.client.post('/books/import/template/')
        self.assertEqual(response.status_code, 405)

    @staticmethod
    def make_xlsx_upload(rows, sheet_name='Books'):
        values = []
        shared_strings = []
        worksheet_rows = []
        for row_number, row in enumerate(rows, start=1):
            cells = []
            for column_number, value in enumerate(row):
                column = chr(ord('A') + column_number)
                shared_strings.append(value)
                index = len(shared_strings) - 1
                cells.append(
                    f'<c r="{column}{row_number}" t="s"><v>{index}</v></c>'
                )
            worksheet_rows.append(f'<row r="{row_number}">{"".join(cells)}</row>')
        values = ''.join(f'<si><t>{value}</t></si>' for value in shared_strings)
        workbook = io.BytesIO()
        with zipfile.ZipFile(workbook, 'w', zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(
                'xl/workbook.xml',
                '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                f'<sheets><sheet name="{sheet_name}" sheetId="1" r:id="rId1"/></sheets></workbook>',
            )
            archive.writestr(
                'xl/_rels/workbook.xml.rels',
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Type="worksheet" Target="worksheets/sheet1.xml"/>'
                '</Relationships>',
            )
            archive.writestr(
                'xl/sharedStrings.xml',
                '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f'{values}</sst>',
            )
            archive.writestr(
                'xl/worksheets/sheet1.xml',
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f'<sheetData>{"".join(worksheet_rows)}</sheetData></worksheet>',
            )
        return SimpleUploadedFile(
            'books.xlsx',
            workbook.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )


class StaffCirculationTests(TestCase):
    def setUp(self):
        self.branch = Branch.objects.create(name='Engineering', code='ENG')
        self.admin = User.objects.create_superuser(
            username='admin', email='admin@example.edu', password='TestPass123!'
        )
        self.librarian = User.objects.create_user(
            username='librarian',
            email='librarian@example.edu',
            password='TestPass123!',
            role=User.Role.LIBRARIAN,
        )
        self.librarian.managed_branches.add(self.branch)
        self.book = Book.objects.create(
            title='Staff Circulation Book',
            author='A. Author',
        )
        self.copy = BookCopy.objects.create(
            book=self.book,
            branch=self.branch,
            accession_number='ACC-STAFF-1',
        )
        self.borrower = StaffBorrower.objects.create(
            employee_id='EMP-100',
            name='College Staff',
            email='staff@example.edu',
            department='Engineering',
            branch=self.branch,
        )
        self.client.force_login(self.librarian)

    def test_issue_renew_return_staff_copy_with_existing_loan_policy(self):
        response = self.client.post('/staff-circulation/', {
            'action': 'issue',
            'employee_id': self.borrower.employee_id,
            'accession_number': self.copy.accession_number,
        })
        self.assertEqual(response.status_code, 302)
        loan = StaffLoan.objects.get(staff_borrower=self.borrower)
        self.assertEqual(loan.due_date, timezone.localdate() + timedelta(days=30))
        self.copy.refresh_from_db()
        self.assertEqual(self.copy.status, BookCopy.Status.ISSUED)

        response = self.client.post('/staff-circulation/', {
            'action': 'renew',
            'loan_id': loan.pk,
        })
        self.assertEqual(response.status_code, 302)
        loan.refresh_from_db()
        self.assertEqual(loan.renewal_count, 1)
        self.assertEqual(loan.due_date, timezone.localdate() + timedelta(days=30))

        response = self.client.post('/staff-circulation/', {
            'action': 'return',
            'accession_number': self.copy.accession_number,
        })
        self.assertEqual(response.status_code, 302)
        loan.refresh_from_db()
        self.copy.refresh_from_db()
        self.assertEqual(loan.status, StaffLoan.Status.RETURNED)
        self.assertEqual(self.copy.status, BookCopy.Status.AVAILABLE)

    def test_staff_circulation_and_dashboard_respect_librarian_branch_scope(self):
        other_branch = Branch.objects.create(name='Science', code='SCI')
        other_book = Book.objects.create(title='Other Branch Book', author='Writer')
        BookCopy.objects.create(
            book=other_book,
            branch=other_branch,
            accession_number='ACC-OUTSIDE',
        )

        response = self.client.get('/staff-circulation/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'EMP-100', html=False)
        self.assertNotContains(response, 'ACC-OUTSIDE')

        issue_response = self.client.post('/staff-circulation/', {
            'action': 'issue',
            'employee_id': self.borrower.employee_id,
            'accession_number': 'ACC-OUTSIDE',
        })
        self.assertEqual(issue_response.status_code, 302)
        self.assertFalse(StaffLoan.objects.exists())

        response = self.client.get('/dashboard/')
        self.assertEqual(
            [branch['name'] for branch in response.context['branch_stats']],
            ['Engineering'],
        )

    def test_staff_registration_has_its_own_subtab_and_stays_selected_after_save(self):
        response = self.client.get('/staff-circulation/?tab=register')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['active_tab'], 'register')
        self.assertContains(response, 'Register staff borrower')

        response = self.client.post('/staff-circulation/', {
            'action': 'add_borrower',
            'employee_id': 'EMP-200',
            'name': 'New College Employee',
            'email': 'new.staff@example.edu',
            'phone': '+919876543210',
            'department': 'Engineering',
            'branch': self.branch.pk,
        })

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], '/staff-circulation/?tab=register')
        borrower = StaffBorrower.objects.get(employee_id='EMP-200')
        self.assertEqual(borrower.phone, '+919876543210')

        page = self.client.get('/staff-circulation/?tab=register')
        self.assertContains(page, '+919876543210')

    def test_staff_registration_rejects_invalid_phone_number(self):
        response = self.client.post('/staff-circulation/', {
            'action': 'add_borrower',
            'employee_id': 'EMP-201',
            'name': 'Invalid Phone Employee',
            'phone': 'phone-number',
            'department': 'Engineering',
            'branch': self.branch.pk,
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['active_tab'], 'register')
        self.assertFalse(StaffBorrower.objects.filter(employee_id='EMP-201').exists())
        self.assertContains(response, 'Enter a valid phone number.')

    def test_admin_dashboard_and_branch_report_share_copy_status_totals(self):
        status_copies = [
            ('ACC-RESERVED', BookCopy.Status.RESERVED, True),
            ('ACC-DAMAGED', BookCopy.Status.DAMAGED, True),
            ('ACC-LOST', BookCopy.Status.LOST, True),
            ('ACC-WITHDRAWN', BookCopy.Status.WITHDRAWN, False),
        ]
        for accession, status, active in status_copies:
            BookCopy.objects.create(
                book=self.book,
                branch=self.branch,
                accession_number=accession,
                status=status,
                is_active=active,
            )
        self.copy.status = BookCopy.Status.ISSUED
        self.copy.save(update_fields=['status'])
        self.client.force_login(self.admin)

        dashboard = self.client.get('/dashboard/')
        branch_summary = dashboard.context['branch_stats'][0]
        report = self.client.get('/reports/branches/')
        report_summary = report.context['branch_summaries'][0]

        self.assertEqual(branch_summary['total_copies'], 4)
        self.assertEqual(branch_summary['issued_copies'], 1)
        self.assertEqual(branch_summary['reserved_copies'], 1)
        self.assertEqual(branch_summary['damaged_copies'], 1)
        self.assertEqual(branch_summary['lost_copies'], 1)
        self.assertEqual(branch_summary['withdrawn_copies'], 1)
        for field in (
            'total_copies', 'available_copies', 'issued_copies', 'reserved_copies',
            'damaged_copies', 'lost_copies', 'withdrawn_copies',
        ):
            self.assertEqual(
                branch_summary[field],
                report_summary[field],
            )

    def test_staff_loan_appears_in_loan_history_report_and_csv(self):
        # Issue a copy to staff
        self.client.post('/staff-circulation/', {
            'action': 'issue',
            'employee_id': self.borrower.employee_id,
            'accession_number': self.copy.accession_number,
        })
        # Check report_loans view
        response = self.client.get('/reports/loans/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.borrower.employee_id)
        self.assertContains(response, self.borrower.name)
        self.assertContains(response, 'Staff')

        # Check filter by borrower_type=staff
        resp_staff = self.client.get('/reports/loans/?borrower_type=staff')
        self.assertEqual(resp_staff.status_code, 200)
        self.assertContains(resp_staff, self.borrower.employee_id)

        # Check CSV export
        resp_csv = self.client.get('/reports/loans/?export=csv')
        self.assertEqual(resp_csv.status_code, 200)
        csv_content = resp_csv.content.decode()
        self.assertIn('Borrower Type', csv_content)
        self.assertIn(self.borrower.employee_id, csv_content)
        self.assertIn('Staff', csv_content)

    def test_issue_book_search_by_accession_number_without_student_prn(self):
        # Create an available copy
        acc_copy = BookCopy.objects.create(
            book=self.book,
            branch=self.branch,
            accession_number='00042',
        )
        response = self.client.get('/issue/?q=00042')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '00042')
        self.assertContains(response, 'Copies matching')
        self.assertContains(response, 'Available')
        # Also test with numeric short query 42 which pads to 00042
        resp_numeric = self.client.get('/issue/?q=42')
        self.assertEqual(resp_numeric.status_code, 200)
        self.assertContains(resp_numeric, '00042')

    def test_camera_scanner_integration_in_issue_and_return_pages(self):
        """Verify camera/barcode scanner modal and trigger buttons are present in circulation templates."""
        # 1. Issue Book Page
        issue_resp = self.client.get('/issue/')
        self.assertEqual(issue_resp.status_code, 200)
        self.assertContains(issue_resp, 'id="cameraScannerModal"')
        self.assertContains(issue_resp, 'data-barcode-scan data-target="student-prn"')
        self.assertContains(issue_resp, 'data-barcode-scan data-target="book-query"')
        self.assertContains(issue_resp, 'html5-qrcode.min.js')
        self.assertContains(issue_resp, 'barcode_scanner.js')
        self.assertNotContains(issue_resp, 'scannerFileInput')

        # 2. Return Book Page
        return_resp = self.client.get('/return/')
        self.assertEqual(return_resp.status_code, 200)
        self.assertContains(return_resp, 'id="cameraScannerModal"')
        self.assertContains(return_resp, 'data-barcode-scan data-target="return-scan-input"')
        self.assertContains(return_resp, 'html5-qrcode.min.js')
        self.assertContains(return_resp, 'barcode_scanner.js')
        self.assertNotContains(return_resp, 'scannerFileInput')
