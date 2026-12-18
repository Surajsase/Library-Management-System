from datetime import datetime, time, timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.db.models.deletion import ProtectedError
from django.test import TestCase
from django.utils import timezone

from accounts.models import AuditLog, Branch, StudentProfile, User
from library.admin import BookCopyAdmin
from library.models import (
    Book, BookAcquisition, BookContentGuide, BookCopy, CopyTransfer,
    CopyWithdrawal, Fine, InventoryAudit, LibrarySettings, Loan, Reservation,
)
from library.forecasting import build_branch_demand_forecast


class LibraryWorkflowTests(TestCase):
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
        self.student_one = self.create_student('student-one', 'PRN001')
        self.student_two = self.create_student('student-two', 'PRN002')
        self.borrower = self.create_student('borrower', 'PRN003')
        self.book = Book.objects.create(
            isbn='9780000000001',
            title='A Test Book',
            author='A. Author',
        )
        self.copy = BookCopy.objects.create(
            book=self.book,
            branch=self.branch,
            accession_number='ACC001',
        )
        self.book.recalculate_copies()

    def create_student(self, username, prn):
        user = User.objects.create_user(
            username=username,
            email=f'{username}@college.edu',
            password='TestPass123!',
            role=User.Role.STUDENT,
        )
        return StudentProfile.objects.create(
            user=user,
            prn=prn,
            branch=self.branch,
            academic_year=StudentProfile.AcademicYear.FIRST,
            email=f'{username}@college.edu',
        )

    def issue_copy_to_borrower(self):
        self.copy.status = BookCopy.Status.ISSUED
        self.copy.save(update_fields=['status'])
        self.book.recalculate_copies()
        return Loan.objects.create(
            student=self.borrower,
            book_copy=self.copy,
            issued_by=self.librarian,
            due_date=timezone.now().date() + timedelta(days=7),
        )

    def test_adding_book_requires_first_copy_branch_and_creates_copy(self):
        self.client.force_login(self.librarian)

        page = self.client.get('/books/add/')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'First physical copy')
        self.assertContains(page, 'Engineering (ENG)')
        self.assertContains(page, 'name="branch"')

        with patch('library.views._generate_qr'):
            response = self.client.post('/books/add/', {
                'title': 'Branch Assigned Book',
                'author': 'A. Writer',
                'accession_number': 'ACC-NEW-BOOK',
                'branch': self.branch.pk,
                'purchase_cost': '125.00',
                'condition_notes': 'New copy',
            })

        self.assertEqual(response.status_code, 302)
        created_book = Book.objects.get(title='Branch Assigned Book')
        created_copy = BookCopy.objects.get(accession_number='ACC-NEW-BOOK')
        self.assertEqual(created_copy.book, created_book)
        self.assertEqual(created_copy.branch, self.branch)
        self.assertEqual(created_copy.purchase_cost, Decimal('125.00'))
        self.assertEqual(created_book.total_copies, 1)
        self.assertEqual(created_book.available_copies, 1)
        self.assertTrue(
            AuditLog.objects.filter(
                model_name='Book',
                object_id=str(created_book.pk),
                description__contains='ACC-NEW-BOOK',
            ).exists()
        )

    def test_adding_book_without_copy_branch_does_not_create_book(self):
        self.client.force_login(self.librarian)

        response = self.client.post('/books/add/', {
            'title': 'Branch Required Book',
            'author': 'A. Writer',
            'accession_number': 'ACC-NO-BRANCH',
        })

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Book.objects.filter(title='Branch Required Book').exists())
        self.assertContains(response, 'This field is required.')

    def test_staff_records_purchase_batch_with_copies_and_reported_totals(self):
        self.client.force_login(self.librarian)

        with patch('library.views._generate_qr'):
            response = self.client.post(
                f'/books/{self.book.pk}/purchase/',
                {
                    'branch': self.branch.pk,
                    'purchased_on': '2026-10-15',
                    'supplier': 'Campus Books Ltd',
                    'invoice_reference': 'INV-2026-101',
                    'unit_cost': '250.50',
                    'notes': 'Semester acquisition',
                    'accession_numbers': 'ACC-PURCHASE-01\nACC-PURCHASE-02',
                },
            )

        self.assertEqual(response.status_code, 302)
        acquisition = BookAcquisition.objects.get(book=self.book)
        self.assertEqual(acquisition.quantity, 2)
        self.assertEqual(acquisition.total_cost, Decimal('501.00'))
        self.assertEqual(acquisition.recorded_by, self.librarian)
        copies = list(acquisition.copies.order_by('accession_number'))
        self.assertEqual(
            [copy.accession_number for copy in copies],
            ['ACC-PURCHASE-01', 'ACC-PURCHASE-02'],
        )
        self.assertTrue(all(copy.branch == self.branch for copy in copies))
        self.assertTrue(all(copy.purchase_cost == Decimal('250.50') for copy in copies))

        detail = self.client.get(f'/books/{self.book.pk}/')
        report = self.client.get('/reports/acquisitions/')
        exported = self.client.get('/reports/acquisitions/?export=csv')
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, 'Record Purchase')
        self.assertContains(detail, 'Purchase history')
        self.assertEqual(detail.context['purchase_summary']['purchase_count'], 1)
        self.assertEqual(detail.context['purchase_summary']['copy_count'], 2)
        self.assertEqual(
            detail.context['purchase_summary']['total_spend'],
            Decimal('501.00'),
        )
        self.assertEqual(report.status_code, 200)
        summary = report.context['title_summaries'][0]
        self.assertEqual(summary['purchase_events'], 1)
        self.assertEqual(summary['copies_purchased'], 2)
        self.assertEqual(summary['total_spend'], Decimal('501.00'))
        self.assertEqual(exported.status_code, 200)
        self.assertIn('INV-2026-101', exported.content.decode('utf-8-sig'))

    def test_purchase_batch_rejects_duplicate_accessions_and_unassigned_branches(self):
        other_branch = Branch.objects.create(name='Science', code='SCI')
        self.client.force_login(self.librarian)

        with patch('library.views._generate_qr') as generate_qr:
            duplicate = self.client.post(
                f'/books/{self.book.pk}/purchase/',
                {
                    'branch': self.branch.pk,
                    'purchased_on': '2026-10-15',
                    'unit_cost': '10.00',
                    'accession_numbers': 'ACC-DUPLICATE\nacc-duplicate',
                },
            )
            unauthorized_branch = self.client.post(
                f'/books/{self.book.pk}/purchase/',
                {
                    'branch': other_branch.pk,
                    'purchased_on': '2026-10-15',
                    'unit_cost': '10.00',
                    'accession_numbers': 'ACC-UNAUTHORIZED',
                },
            )

        self.assertEqual(duplicate.status_code, 200)
        self.assertContains(duplicate, 'unique within this batch')
        self.assertEqual(unauthorized_branch.status_code, 200)
        self.assertContains(unauthorized_branch, 'Select a valid choice')
        self.assertFalse(BookAcquisition.objects.exists())
        self.assertFalse(BookCopy.objects.filter(
            accession_number__in=['ACC-DUPLICATE', 'ACC-UNAUTHORIZED']
        ).exists())
        generate_qr.assert_not_called()

    def test_purchase_batch_can_document_existing_copies_without_duplicating_them(self):
        self.client.force_login(self.librarian)

        with patch('library.views._generate_qr') as generate_qr:
            response = self.client.post(
                f'/books/{self.book.pk}/purchase/',
                {
                    'branch': self.branch.pk,
                    'purchased_on': '2026-10-15',
                    'unit_cost': '125.00',
                    'accession_numbers': 'ACC001\nACC-PURCHASE-NEW',
                },
            )

        self.assertEqual(response.status_code, 302)
        acquisition = BookAcquisition.objects.get(book=self.book)
        self.assertEqual(acquisition.quantity, 2)
        self.assertEqual(acquisition.copies.count(), 2)
        self.assertEqual(BookCopy.objects.filter(book=self.book).count(), 2)
        self.copy.refresh_from_db()
        self.assertEqual(self.copy.acquisition, acquisition)
        self.assertEqual(self.copy.purchase_cost, Decimal('125.00'))
        generate_qr.assert_called_once()

    def test_book_with_purchase_history_cannot_be_deleted(self):
        acquisition = BookAcquisition.objects.create(
            book=self.book,
            branch=self.branch,
            purchased_on=timezone.localdate(),
            quantity=1,
            unit_cost=Decimal('50.00'),
            recorded_by=self.admin,
        )
        self.copy.acquisition = acquisition
        self.copy.save(update_fields=['acquisition'])

        with self.assertRaises(ProtectedError):
            self.book.delete()

        self.assertTrue(BookAcquisition.objects.filter(pk=acquisition.pk).exists())
        self.assertTrue(Book.objects.filter(pk=self.book.pk).exists())

    def test_acquisition_report_and_book_detail_respect_librarian_branch_scope(self):
        other_branch = Branch.objects.create(name='Science', code='SCI')
        acquisition = BookAcquisition.objects.create(
            book=self.book,
            branch=other_branch,
            purchased_on=timezone.localdate(),
            quantity=1,
            unit_cost=Decimal('99.00'),
            recorded_by=self.admin,
        )
        BookCopy.objects.create(
            book=self.book,
            branch=other_branch,
            acquisition=acquisition,
            accession_number='ACC-OTHER-PURCHASE',
            purchase_cost=Decimal('99.00'),
        )
        self.client.force_login(self.librarian)

        report = self.client.get('/reports/acquisitions/')
        forbidden_filter = self.client.get(
            '/reports/acquisitions/',
            {'branch': other_branch.pk},
        )
        detail = self.client.get(f'/books/{self.book.pk}/')

        self.assertEqual(report.status_code, 200)
        self.assertEqual(report.context['totals']['purchase_events'], 0)
        self.assertEqual(forbidden_filter.status_code, 403)
        self.assertEqual(detail.context['purchase_summary']['purchase_count'], 0)
        self.assertEqual(list(detail.context['purchase_batches']), [])

        self.client.force_login(self.admin)
        admin_report = self.client.get('/reports/acquisitions/')
        admin_summary = admin_report.context['title_summaries'][0]
        self.assertEqual(admin_summary['purchase_events'], 1)
        self.assertEqual(admin_summary['copies_purchased'], 1)

        self.client.force_login(self.student_one.user)
        student_detail = self.client.get(f'/books/{self.book.pk}/')
        self.assertEqual(student_detail.status_code, 200)
        self.assertIsNone(student_detail.context['purchase_summary'])
        self.assertNotContains(student_detail, 'Purchase history')

    def test_book_circulation_count_counts_reissues_not_renewals(self):
        self.copy.status = BookCopy.Status.ISSUED
        self.copy.save(update_fields=['status'])
        returned_issue = Loan.objects.create(
            student=self.student_one,
            book_copy=self.copy,
            issued_by=self.librarian,
            due_date=timezone.localdate() - timedelta(days=14),
            status=Loan.Status.RETURNED,
        )
        current_issue = Loan.objects.create(
            student=self.student_two,
            book_copy=self.copy,
            issued_by=self.librarian,
            due_date=timezone.localdate() + timedelta(days=14),
            status=Loan.Status.ISSUED,
        )
        self.client.force_login(self.librarian)

        response = self.client.get(f'/books/{self.book.pk}/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['circulation_summary']['times_issued'], 2)
        self.assertEqual(
            response.context['circulation_summary']['copies_ever_issued'],
            1,
        )
        self.assertEqual(response.context['circulation_summary']['active_issues'], 1)
        self.assertContains(response, 'Re-issuing a returned copy counts again')
        self.assertNotEqual(returned_issue.pk, current_issue.pk)
        self.assertFalse(BookAcquisition.objects.filter(book=self.book).exists())

        renewal = self.client.post(f'/renew/{current_issue.pk}/')
        after_renewal = self.client.get(f'/books/{self.book.pk}/')

        self.assertEqual(renewal.status_code, 302)
        self.assertEqual(
            after_renewal.context['circulation_summary']['times_issued'],
            2,
        )

    def test_staff_can_find_and_restore_archived_books(self):
        archived_book = Book.objects.create(
            title='Archived reference book',
            author='A. Writer',
            is_archived=True,
        )
        BookCopy.objects.create(
            book=archived_book,
            branch=self.branch,
            accession_number='ACC-ARCHIVED',
        )
        self.client.force_login(self.librarian)

        archive_page = self.client.get('/books/archived/')
        self.assertEqual(archive_page.status_code, 200)
        self.assertContains(archive_page, archived_book.title)
        self.assertContains(archive_page, 'Restore')

        restored = self.client.post(f'/books/{archived_book.pk}/restore/')

        self.assertEqual(restored.status_code, 302)
        archived_book.refresh_from_db()
        self.assertFalse(archived_book.is_archived)
        self.assertTrue(
            AuditLog.objects.filter(
                model_name='Book',
                object_id=str(archived_book.pk),
                description__contains='Restored archived book',
            ).exists()
        )
        book_list = self.client.get('/books/')
        self.assertContains(book_list, archived_book.title)

    def test_students_cannot_access_archived_books_page(self):
        self.client.force_login(self.student_one.user)

        response = self.client.get('/books/archived/')

        self.assertEqual(response.status_code, 302)

    def test_inventory_management_requires_lcr_for_withdrawal(self):
        self.copy.branch = self.branch
        self.copy.save(update_fields=['branch'])
        self.client.force_login(self.librarian)

        page = self.client.get('/inventory/')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Inventory management')
        self.assertContains(page, 'ACC001')

        withdrawn = self.client.post(f'/inventory/copies/{self.copy.pk}/update/', {
            'status': BookCopy.Status.WITHDRAWN,
            'condition_notes': 'Beyond repair',
        })
        self.assertEqual(withdrawn.status_code, 302)
        self.copy.refresh_from_db()
        self.book.refresh_from_db()
        self.assertTrue(self.copy.is_active)
        self.assertEqual(self.copy.status, BookCopy.Status.AVAILABLE)
        self.assertEqual(self.book.total_copies, 1)
        self.assertFalse(CopyWithdrawal.objects.exists())

    def test_admin_cannot_bypass_lcr_or_reactivate_withdrawn_copy(self):
        create_form = BookCopyAdmin.form()
        self.assertNotIn(
            BookCopy.Status.WITHDRAWN,
            dict(create_form.fields['status'].choices),
        )

        self.copy.status = BookCopy.Status.WITHDRAWN
        self.copy.is_active = False
        self.copy.save(update_fields=['status', 'is_active'])
        edit_form = BookCopyAdmin.form(instance=self.copy)
        self.assertTrue(edit_form.fields['status'].disabled)
        self.assertTrue(edit_form.fields['is_active'].disabled)

    def test_lcr_withdrawal_confirms_and_changes_only_selected_copy(self):
        second_copy = BookCopy.objects.create(
            book=self.book,
            branch=self.branch,
            accession_number='ACC002',
        )
        history = Loan.objects.create(
            student=self.student_one,
            book_copy=self.copy,
            issued_by=self.librarian,
            due_date=timezone.localdate() - timedelta(days=3),
            status=Loan.Status.RETURNED,
            return_date=timezone.now(),
        )
        self.book.recalculate_copies()
        self.client.force_login(self.librarian)
        details = {
            'lcr_number': ' LCR-2026-001 ',
            'accession_number': self.copy.accession_number,
            'reason': 'Water damage beyond repair',
        }

        page = self.client.get('/inventory/withdraw/', {'copy': self.copy.pk})
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'ACC001')

        preview = self.client.post('/inventory/withdraw/', details)
        self.assertEqual(preview.status_code, 200)
        self.assertContains(preview, 'Confirm copy withdrawal')
        self.assertFalse(CopyWithdrawal.objects.exists())
        self.copy.refresh_from_db()
        self.assertEqual(self.copy.status, BookCopy.Status.AVAILABLE)

        unconfirmed = self.client.post('/inventory/withdraw/confirm/', details)
        self.assertEqual(unconfirmed.status_code, 302)
        self.assertFalse(CopyWithdrawal.objects.exists())

        confirmed = self.client.post('/inventory/withdraw/confirm/', {
            **details,
            'confirm_withdrawal': 'yes',
        })
        self.assertRedirects(confirmed, '/reports/lcr-withdrawals/')
        withdrawal = CopyWithdrawal.objects.get()
        self.copy.refresh_from_db()
        second_copy.refresh_from_db()
        self.book.refresh_from_db()
        history.refresh_from_db()
        self.assertEqual(withdrawal.lcr_number, 'LCR-2026-001')
        self.assertEqual(withdrawal.accession_number, 'ACC001')
        self.assertEqual(withdrawal.book_title, 'A Test Book')
        self.assertEqual(withdrawal.withdrawal_date, timezone.localdate())
        self.assertEqual(withdrawal.reason, 'Water damage beyond repair')
        self.assertEqual(withdrawal.processed_by, self.librarian)
        self.assertEqual(withdrawal.book_copy, self.copy)
        self.assertEqual(self.copy.status, BookCopy.Status.WITHDRAWN)
        self.assertFalse(self.copy.is_active)
        self.assertTrue(second_copy.is_active)
        self.assertEqual(second_copy.status, BookCopy.Status.AVAILABLE)
        self.assertEqual(self.book.total_copies, 1)
        self.assertEqual(self.book.available_copies, 1)
        self.assertEqual(history.status, Loan.Status.RETURNED)
        self.assertTrue(
            AuditLog.objects.filter(
                model_name='CopyWithdrawal',
                object_id=str(withdrawal.pk),
            ).exists()
        )

        duplicate_lcr = self.client.post('/inventory/withdraw/', {
            'lcr_number': 'lcr-2026-001',
            'accession_number': 'ACC002',
            'reason': 'Duplicate LCR test',
        })
        self.assertEqual(duplicate_lcr.status_code, 200)
        self.assertContains(duplicate_lcr, 'already been used')

        report = self.client.get('/reports/lcr-withdrawals/')
        self.assertEqual(report.status_code, 200)
        self.assertContains(report, 'LCR-2026-001')
        self.assertContains(report, 'ACC001')
        self.assertContains(report, 'Water damage beyond repair')
        self.assertContains(report, 'librarian')

    def test_withdrawn_copy_cannot_be_issued_or_reserved_when_no_active_copies_remain(self):
        self.client.force_login(self.librarian)
        self.client.post('/inventory/withdraw/', {
            'lcr_number': 'LCR-ONLY-COPY',
            'accession_number': self.copy.accession_number,
            'reason': 'No longer usable',
        })
        response = self.client.post('/inventory/withdraw/confirm/', {
            'lcr_number': 'LCR-ONLY-COPY',
            'accession_number': self.copy.accession_number,
            'reason': 'No longer usable',
            'confirm_withdrawal': 'yes',
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(CopyWithdrawal.objects.count(), 1)

        issue = self.client.post('/issue/', {
            'student_prn': self.student_one.prn,
            'accession_number': self.copy.accession_number,
        })
        self.assertEqual(issue.status_code, 200)
        self.assertFalse(Loan.objects.filter(
            student=self.student_one,
            book_copy=self.copy,
            status=Loan.Status.ISSUED,
        ).exists())

        self.client.force_login(self.student_one.user)
        reserved = self.client.post(f'/reserve/{self.book.pk}/')
        self.assertEqual(reserved.status_code, 302)
        self.assertFalse(Reservation.objects.filter(book=self.book).exists())
        self.assertFalse(BookCopy.objects.filter(
            pk=self.copy.pk,
            is_active=True,
            status=BookCopy.Status.AVAILABLE,
        ).exists())

    def test_withdrawal_rejects_copy_with_active_loan(self):
        self.issue_copy_to_borrower()
        self.client.force_login(self.librarian)

        response = self.client.post('/inventory/withdraw/', {
            'lcr_number': 'LCR-ACTIVE-LOAN',
            'accession_number': self.copy.accession_number,
            'reason': 'Attempt while on loan',
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Select an active copy')
        self.assertFalse(CopyWithdrawal.objects.exists())

    def test_withdrawn_copy_cannot_have_its_active_loan_renewed(self):
        loan = self.issue_copy_to_borrower()
        original_due_date = loan.due_date
        self.copy.status = BookCopy.Status.WITHDRAWN
        self.copy.is_active = False
        self.copy.save(update_fields=['status', 'is_active'])
        self.client.force_login(self.librarian)

        response = self.client.post(f'/renew/{loan.pk}/')

        self.assertEqual(response.status_code, 302)
        loan.refresh_from_db()
        self.assertEqual(loan.due_date, original_due_date)
        self.assertEqual(loan.renewal_count, 0)

    def test_inventory_management_cannot_override_issued_copy(self):
        self.issue_copy_to_borrower()
        self.client.force_login(self.librarian)

        response = self.client.post(f'/inventory/copies/{self.copy.pk}/update/', {
            'status': BookCopy.Status.DAMAGED,
            'condition_notes': 'Damaged',
        })

        self.assertEqual(response.status_code, 302)
        self.copy.refresh_from_db()
        self.assertEqual(self.copy.status, BookCopy.Status.ISSUED)

    def test_inventory_audit_snapshots_scans_and_completes_without_mutating_copies(self):
        self.copy.branch = self.branch
        self.copy.save(update_fields=['branch'])
        second_copy = BookCopy.objects.create(
            book=self.book,
            branch=self.branch,
            accession_number='ACC-AUDIT-2',
        )
        self.book.recalculate_copies()
        self.client.force_login(self.librarian)

        audit_list = self.client.get('/inventory/audits/')
        self.assertEqual(audit_list.status_code, 200)
        self.assertContains(audit_list, 'Start an audit')

        started = self.client.post('/inventory/audits/', {
            'name': 'Engineering stock check',
            'branch': self.branch.pk,
        })

        self.assertEqual(started.status_code, 302)
        audit = InventoryAudit.objects.get(name='Engineering stock check')
        self.assertEqual(audit.items.count(), 2)
        detail_url = f'/inventory/audits/{audit.pk}/'
        page = self.client.get(detail_url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'ACC-AUDIT-2')

        scanned = self.client.post(detail_url, {'accession_number': 'acc001'})
        self.assertEqual(scanned.status_code, 302)
        found_item = audit.items.get(accession_number='ACC001')
        self.assertTrue(found_item.is_found)
        self.assertIsNotNone(found_item.checked_at)

        unknown = self.client.post(detail_url, {'accession_number': 'NOT-IN-SNAPSHOT'})
        self.assertEqual(unknown.status_code, 302)
        self.assertFalse(audit.items.filter(accession_number='NOT-IN-SNAPSHOT').exists())

        completed = self.client.post(f'{detail_url}complete/')
        self.assertEqual(completed.status_code, 302)
        audit.refresh_from_db()
        self.copy.refresh_from_db()
        second_copy.refresh_from_db()
        self.assertTrue(audit.is_complete)
        self.assertEqual(audit.items.filter(is_found=False).count(), 1)
        self.assertEqual(self.copy.status, BookCopy.Status.AVAILABLE)
        self.assertEqual(second_copy.status, BookCopy.Status.AVAILABLE)

        scan_after_completion = self.client.post(detail_url, {
            'accession_number': 'ACC-AUDIT-2',
        })
        self.assertEqual(scan_after_completion.status_code, 302)
        self.assertFalse(audit.items.get(accession_number='ACC-AUDIT-2').is_found)

    def test_students_cannot_access_inventory_management_or_audits(self):
        self.client.force_login(self.student_one.user)

        inventory = self.client.get('/inventory/')
        audits = self.client.get('/inventory/audits/')

        self.assertEqual(inventory.status_code, 302)
        self.assertEqual(audits.status_code, 302)

    def test_students_cannot_view_another_students_no_dues(self):
        self.client.force_login(self.student_one.user)

        own_status = self.client.get(f'/no-dues/{self.student_one.pk}/')
        other_status = self.client.get(f'/no-dues/{self.student_two.pk}/')

        # Students cannot access no-dues; redirected to dashboard with access denied
        self.assertEqual(own_status.status_code, 302)
        self.assertEqual(other_status.status_code, 302)

    def test_branch_report_shows_available_and_issued_copies(self):
        self.copy.branch = self.branch
        self.copy.status = BookCopy.Status.ISSUED
        self.copy.save(update_fields=['branch', 'status'])
        issued_loan = Loan.objects.create(
            student=self.borrower,
            book_copy=self.copy,
            issued_by=self.librarian,
            due_date=timezone.now().date() + timedelta(days=7),
        )
        available_copy = BookCopy.objects.create(
            book=self.book,
            branch=self.branch,
            accession_number='ACC-AVAILABLE',
        )
        self.book.recalculate_copies()
        self.client.force_login(self.librarian)

        response = self.client.get('/reports/branches/')

        self.assertEqual(response.status_code, 200)
        summary = next(
            branch for branch in response.context['branch_summaries']
            if branch['code'] == self.branch.code
        )
        self.assertEqual(summary['total_copies'], 2)
        self.assertEqual(summary['available_copies'], 1)
        self.assertEqual(summary['issued_copies'], 1)
        rows = list(response.context['copies'])
        issued_row = next(row for row in rows if row.pk == self.copy.pk)
        self.assertEqual(issued_row.active_loans[0].pk, issued_loan.pk)

        export = self.client.get('/reports/branches/?branch={}&status=issued&export=csv'.format(
            self.branch.pk
        ))
        self.assertEqual(export.status_code, 200)
        self.assertIn('PRN003', export.content.decode('utf-8-sig'))
        self.assertNotIn('ACC-AVAILABLE', export.content.decode('utf-8-sig'))

    def test_librarian_reports_and_inventory_actions_are_branch_scoped(self):
        other_branch = Branch.objects.create(name='Science', code='SCI')
        other_copy = BookCopy.objects.create(
            book=self.book,
            branch=other_branch,
            accession_number='ACC-OTHER-BRANCH',
            status=BookCopy.Status.ISSUED,
        )
        other_loan = Loan.objects.create(
            student=self.borrower,
            book_copy=other_copy,
            issued_by=self.librarian,
            due_date=timezone.localdate() + timedelta(days=7),
        )
        self.client.force_login(self.librarian)

        inventory_report = self.client.get('/reports/inventory/')
        branch_report = self.client.get('/reports/branches/')
        loan_report = self.client.get('/reports/loans/')
        forbidden_update = self.client.post(
            f'/inventory/copies/{other_copy.pk}/update/',
            {'status': BookCopy.Status.DAMAGED, 'condition_notes': 'Wrong branch'},
        )

        self.assertEqual(inventory_report.status_code, 200)
        reported_book = next(
            book for book in inventory_report.context['books'] if book.pk == self.book.pk
        )
        self.assertEqual(reported_book.report_total_copies, 1)
        self.assertEqual(branch_report.status_code, 200)
        self.assertNotIn(other_copy, branch_report.context['copies'])
        self.assertEqual(loan_report.status_code, 200)
        self.assertNotIn(other_loan, loan_report.context['loans'])
        self.assertEqual(forbidden_update.status_code, 403)
        other_copy.refresh_from_db()
        self.assertEqual(other_copy.status, BookCopy.Status.ISSUED)

        self.client.force_login(self.admin)
        admin_inventory_report = self.client.get('/reports/inventory/')
        admin_branch_report = self.client.get('/reports/branches/')
        admin_book = next(
            book for book in admin_inventory_report.context['books']
            if book.pk == self.book.pk
        )
        self.assertEqual(admin_book.report_total_copies, 2)
        self.assertIn(other_copy, admin_branch_report.context['copies'])

    def test_operations_center_active_loans_link_opens_only_that_branch(self):
        other_branch = Branch.objects.create(name='Science', code='SCI')
        other_copy = BookCopy.objects.create(
            book=self.book,
            branch=other_branch,
            accession_number='ACC-SCIENCE-LOAN',
            status=BookCopy.Status.ISSUED,
        )
        other_loan = Loan.objects.create(
            student=self.borrower,
            book_copy=other_copy,
            issued_by=self.librarian,
            due_date=timezone.localdate() + timedelta(days=7),
        )
        self.copy.status = BookCopy.Status.ISSUED
        self.copy.save(update_fields=['status'])
        local_loan = Loan.objects.create(
            student=self.student_one,
            book_copy=self.copy,
            issued_by=self.librarian,
            due_date=timezone.localdate() + timedelta(days=7),
        )
        self.librarian.managed_branches.add(other_branch)
        self.client.force_login(self.librarian)

        unfiltered_loans = self.client.get('/renewals/')
        self.assertEqual(unfiltered_loans.status_code, 200)
        self.assertEqual(
            {loan.pk for loan in unfiltered_loans.context['loans']},
            {local_loan.pk, other_loan.pk},
        )

        invalid_branch = self.client.get('/renewals/', {'branch': 'invalid'})
        self.assertEqual(invalid_branch.status_code, 200)
        self.assertEqual(len(invalid_branch.context['loans']), 0)

        operations = self.client.get('/operations/')
        self.assertContains(
            operations,
            f'href="/operations/branches/{self.branch.pk}/loans/"',
        )
        branch_loans = self.client.get(
            f'/operations/branches/{self.branch.pk}/loans/'
        )

        self.assertEqual(branch_loans.status_code, 200)
        self.assertEqual(list(branch_loans.context['loans']), [local_loan])
        self.assertContains(branch_loans, 'Showing active loans for Engineering')
        self.assertNotContains(branch_loans, other_loan.book_copy.accession_number)

        unauthorized_branch_loans = self.client.get(
            f'/operations/branches/{Branch.objects.create(name="Arts", code="ART").pk}/loans/'
        )
        self.assertEqual(unauthorized_branch_loans.status_code, 403)

    def test_unassigned_librarian_has_no_branch_operations_access(self):
        unassigned_librarian = User.objects.create_user(
            username='unassigned-librarian',
            email='unassigned@example.edu',
            password='TestPass123!',
            role=User.Role.LIBRARIAN,
        )
        self.client.force_login(unassigned_librarian)

        operations = self.client.get('/operations/')
        report = self.client.get('/reports/branches/')
        issue = self.client.post('/issue/', {
            'student_prn': self.borrower.prn,
            'accession_number': self.copy.accession_number,
        })

        self.assertEqual(operations.status_code, 200)
        self.assertFalse(operations.context['has_branch_access'])
        self.assertEqual(report.status_code, 200)
        self.assertEqual(len(report.context['copies']), 0)
        self.assertEqual(issue.status_code, 403)
        self.copy.refresh_from_db()
        self.assertEqual(self.copy.status, BookCopy.Status.AVAILABLE)

    def test_copy_transfer_requires_source_and_destination_branch_access(self):
        destination = Branch.objects.create(name='Science', code='SCI')
        destination_librarian = User.objects.create_user(
            username='science-librarian',
            email='science@example.edu',
            password='TestPass123!',
            role=User.Role.LIBRARIAN,
        )
        destination_librarian.managed_branches.add(destination)
        self.client.force_login(self.librarian)

        requested = self.client.post('/operations/', {
            'source_branch': self.branch.pk,
            'destination_branch': destination.pk,
            'accession_number': self.copy.accession_number,
            'notes': 'Move to Science',
        })

        self.assertEqual(requested.status_code, 302)
        transfer = CopyTransfer.objects.get(book_copy=self.copy)
        self.copy.refresh_from_db()
        self.assertEqual(self.copy.status, BookCopy.Status.TRANSFER_PENDING)

        self.client.force_login(destination_librarian)
        unauthorized_dispatch = self.client.post(
            f'/operations/transfers/{transfer.pk}/dispatch/'
        )
        self.assertEqual(unauthorized_dispatch.status_code, 403)

        self.client.force_login(self.librarian)
        dispatched = self.client.post(
            f'/operations/transfers/{transfer.pk}/dispatch/'
        )
        self.assertEqual(dispatched.status_code, 302)
        source_receive = self.client.post(
            f'/operations/transfers/{transfer.pk}/receive/'
        )
        self.assertEqual(source_receive.status_code, 403)

        self.client.force_login(destination_librarian)
        received = self.client.post(
            f'/operations/transfers/{transfer.pk}/receive/'
        )

        self.assertEqual(received.status_code, 302)
        transfer.refresh_from_db()
        self.copy.refresh_from_db()
        self.assertEqual(transfer.status, CopyTransfer.Status.RECEIVED)
        self.assertEqual(transfer.received_by, destination_librarian)
        self.assertEqual(self.copy.branch, destination)
        self.assertEqual(self.copy.status, BookCopy.Status.AVAILABLE)

    def test_requested_copy_transfer_can_be_cancelled_before_dispatch(self):
        destination = Branch.objects.create(name='Science', code='SCI')
        self.client.force_login(self.librarian)

        requested = self.client.post('/operations/', {
            'source_branch': self.branch.pk,
            'destination_branch': destination.pk,
            'accession_number': self.copy.accession_number,
        })
        self.assertEqual(requested.status_code, 302)
        transfer = CopyTransfer.objects.get(book_copy=self.copy)

        cancelled = self.client.post(
            f'/operations/transfers/{transfer.pk}/cancel/'
        )

        self.assertEqual(cancelled.status_code, 302)
        transfer.refresh_from_db()
        self.copy.refresh_from_db()
        self.assertEqual(transfer.status, CopyTransfer.Status.CANCELLED)
        self.assertEqual(self.copy.branch, self.branch)
        self.assertEqual(self.copy.status, BookCopy.Status.AVAILABLE)

    def test_catalog_filters_by_author_isbn_category_and_branch_and_shows_summary(self):
        other_branch = Branch.objects.create(name='Science', code='SCI')
        self.book.author = 'A. Author'
        self.book.category = 'Computing'
        self.book.description = 'A practical guide to computer science.'
        self.book.save(update_fields=['author', 'category', 'description'])
        BookContentGuide.objects.create(
            book=self.book,
            branch=self.branch,
            summary='Covers core programming concepts.',
            branch_usefulness='Useful for software coursework and projects.',
            also_useful_for='All engineering branches',
            level='First year',
        )
        self.copy.branch = self.branch
        self.copy.save(update_fields=['branch'])

        other_book = Book.objects.create(
            isbn='9780000000002',
            title='A Different Book',
            author='Another Author',
            category='History',
        )
        BookCopy.objects.create(
            book=other_book,
            branch=other_branch,
            accession_number='ACC-SCIENCE',
        )
        self.client.force_login(self.student_one.user)

        response = self.client.get('/books/', {
            'author': 'Author',
            'isbn': '9780000000001',
            'category': 'Computing',
            'branch': self.branch.pk,
            'available_only': 'on',
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context['books']), [self.book])
        self.assertEqual(response.context['books'][0].catalog_available_copies, 1)
        self.assertEqual(response.context['books'][0].catalog_branch_available, 1)
        self.assertContains(response, 'A practical guide to computer science.')
        self.assertContains(response, 'Covers core programming concepts.')
        self.assertContains(response, 'Useful for software coursework and projects.')
        self.assertContains(response, 'Engineering')
        self.assertNotContains(response, 'A Different Book')

        detail = self.client.get(f'/books/{self.book.pk}/')
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, 'How this book can help you')
        self.assertContains(detail, 'First year')
        self.assertContains(detail, 'Check the book and your course syllabus')

    def test_catalog_and_detail_explain_held_copy_and_reservation_policy(self):
        self.copy.branch = self.branch
        self.copy.save(update_fields=['branch'])
        self.book.description = 'A short book summary.'
        self.book.save(update_fields=['description'])
        reservation = Reservation.objects.create(
            student=self.student_one,
            book=self.book,
            status=Reservation.Status.AVAILABLE,
            notified_date=timezone.now(),
        )
        self.client.force_login(self.student_two.user)

        response = self.client.get(f'/books/{self.book.pk}/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['available_to_borrow'], 0)
        self.assertTrue(response.context['can_reserve'])
        self.assertContains(response, 'A short book summary.')
        self.assertContains(response, 'Engineering')
        self.assertContains(response, 'Join reservation queue')
        self.assertContains(response, 'does not count toward your 3-book limit')

        self.client.force_login(self.student_one.user)
        own_reservation_response = self.client.get(f'/books/{self.book.pk}/')
        self.assertEqual(
            own_reservation_response.context['active_reservation'].pk,
            reservation.pk,
        )
        self.assertNotContains(own_reservation_response, 'Join reservation queue')

    def test_loan_report_groups_active_issues_by_copy_branch(self):
        self.copy.branch = self.branch
        self.copy.status = BookCopy.Status.ISSUED
        self.copy.save(update_fields=['branch', 'status'])
        loan = Loan.objects.create(
            student=self.borrower,
            book_copy=self.copy,
            issued_by=self.librarian,
            due_date=timezone.localdate() + timedelta(days=30),
        )
        self.client.force_login(self.librarian)

        response = self.client.get('/reports/loans/?status=issued')

        self.assertEqual(response.status_code, 200)
        summary = response.context['loan_branch_summaries']
        self.assertEqual(len(summary), 1)
        self.assertEqual(summary[0]['book_copy__branch__name'], self.branch.name)
        self.assertEqual(summary[0]['issued_count'], 1)
        self.assertEqual(list(response.context['loans']), [loan])
        self.assertContains(response, self.branch.name)
        self.assertContains(response, self.copy.accession_number)

        export = self.client.get('/reports/loans/?status=issued&export=csv')
        csv_text = export.content.decode('utf-8-sig')
        self.assertIn('Student Branch', csv_text)
        self.assertIn('Copy Branch', csv_text)
        self.assertIn(self.branch.name, csv_text)

    def test_reservations_require_post_and_available_books_are_not_reservable(self):
        self.client.force_login(self.student_one.user)

        get_response = self.client.get(f'/reserve/{self.book.pk}/')
        post_response = self.client.post(f'/reserve/{self.book.pk}/')

        self.assertEqual(get_response.status_code, 405)
        self.assertEqual(post_response.status_code, 302)
        self.assertFalse(Reservation.objects.filter(student=self.student_one).exists())

    def test_reservation_queue_holds_copy_for_first_student(self):
        self.issue_copy_to_borrower()
        self.client.force_login(self.student_one.user)
        self.client.post(f'/reserve/{self.book.pk}/')
        self.client.force_login(self.student_two.user)
        self.client.post(f'/reserve/{self.book.pk}/')

        self.client.force_login(self.librarian)
        returned = self.client.post('/return/', {'accession_number': self.copy.accession_number})
        self.assertEqual(returned.status_code, 302)

        first_reservation = Reservation.objects.get(student=self.student_one, book=self.book)
        second_reservation = Reservation.objects.get(student=self.student_two, book=self.book)
        self.assertEqual(first_reservation.status, Reservation.Status.AVAILABLE)
        self.assertEqual(second_reservation.status, Reservation.Status.PENDING)

        wrong_student_issue = self.client.post('/issue/', {
            'student_prn': self.student_two.prn,
            'accession_number': self.copy.accession_number,
        })
        self.assertEqual(wrong_student_issue.status_code, 200)
        self.assertEqual(self.copy.__class__.objects.get(pk=self.copy.pk).status, BookCopy.Status.AVAILABLE)
        self.assertFalse(Loan.objects.filter(student=self.student_two, status=Loan.Status.ISSUED).exists())

        correct_student_issue = self.client.post('/issue/', {
            'student_prn': self.student_one.prn,
            'accession_number': self.copy.accession_number,
        })
        self.assertEqual(correct_student_issue.status_code, 302)
        first_reservation.refresh_from_db()
        second_reservation.refresh_from_db()
        self.assertEqual(first_reservation.status, Reservation.Status.FULFILLED)
        self.assertEqual(second_reservation.status, Reservation.Status.PENDING)

    def test_available_reservation_does_not_block_an_unreserved_copy(self):
        second_copy = BookCopy.objects.create(
            book=self.book,
            branch=self.branch,
            accession_number='ACC002',
        )
        self.book.recalculate_copies()
        held_reservation = Reservation.objects.create(
            student=self.student_one,
            book=self.book,
            status=Reservation.Status.AVAILABLE,
            notified_date=timezone.now(),
        )
        self.client.force_login(self.librarian)

        response = self.client.post('/issue/', {
            'student_prn': self.student_two.prn,
            'accession_number': second_copy.accession_number,
        })

        self.assertEqual(response.status_code, 302)
        held_reservation.refresh_from_db()
        self.assertEqual(held_reservation.status, Reservation.Status.AVAILABLE)
        self.assertEqual(
            Loan.objects.get(book_copy=second_copy).student_id,
            self.student_two.pk,
        )

    def test_students_can_only_cancel_their_own_reservations(self):
        reservation = Reservation.objects.create(
            student=self.student_one,
            book=self.book,
        )
        self.client.force_login(self.student_two.user)

        forbidden_cancel = self.client.post(f'/reservations/{reservation.pk}/cancel/')
        reservation.refresh_from_db()
        self.assertEqual(forbidden_cancel.status_code, 404)
        self.assertEqual(reservation.status, Reservation.Status.PENDING)

        self.client.force_login(self.student_one.user)
        own_cancel = self.client.post(f'/reservations/{reservation.pk}/cancel/')
        reservation.refresh_from_db()
        self.assertEqual(own_cancel.status_code, 302)
        self.assertEqual(reservation.status, Reservation.Status.CANCELLED)

    def test_renewal_is_post_only_and_blocked_by_active_reservations(self):
        loan = self.issue_copy_to_borrower()
        Reservation.objects.create(student=self.student_one, book=self.book)
        self.client.force_login(self.librarian)

        get_response = self.client.get(f'/renew/{loan.pk}/')
        post_response = self.client.post(f'/renew/{loan.pk}/')

        self.assertEqual(get_response.status_code, 405)
        self.assertEqual(post_response.status_code, 302)
        loan.refresh_from_db()
        self.assertEqual(loan.renewal_count, 0)

    def test_renewal_updates_due_date_when_queue_is_empty(self):
        loan = self.issue_copy_to_borrower()
        original_due_date = loan.due_date
        self.client.force_login(self.librarian)

        response = self.client.post(f'/renew/{loan.pk}/')

        self.assertEqual(response.status_code, 302)
        loan.refresh_from_db()
        self.assertEqual(loan.renewal_count, 1)
        self.assertGreater(loan.due_date, original_due_date)
        self.assertEqual(loan.due_date, timezone.localdate() + timedelta(days=30))

    def test_student_can_view_own_loan_but_must_ask_staff_to_renew(self):
        loan = self.issue_copy_to_borrower()
        original_due_date = loan.due_date
        self.client.force_login(self.borrower.user)

        page = self.client.get('/renewals/')
        self.assertEqual(page.status_code, 200)
        self.assertTrue(page.context['is_student_view'])
        self.assertEqual(len(page.context['loans']), 1)
        self.assertContains(page, 'ACC001')
        self.assertContains(page, 'Contact library staff to renew')
        self.assertNotContains(page, 'Renew for 30 days')

        response = self.client.post(f'/renew/{loan.pk}/')

        self.assertEqual(response.status_code, 403)
        loan.refresh_from_db()
        self.assertEqual(loan.renewal_count, 0)
        self.assertEqual(loan.due_date, original_due_date)

    def test_student_library_page_shows_loan_and_reservation_history(self):
        returned_loan = self.issue_copy_to_borrower()
        returned_loan.status = Loan.Status.RETURNED
        returned_loan.return_date = timezone.now()
        returned_loan.save(update_fields=['status', 'return_date'])
        self.copy.status = BookCopy.Status.AVAILABLE
        self.copy.save(update_fields=['status'])
        active_loan = Loan.objects.create(
            student=self.borrower,
            book_copy=self.copy,
            issued_by=self.librarian,
            due_date=timezone.localdate() + timedelta(days=7),
        )
        pending = Reservation.objects.create(
            student=self.borrower,
            book=self.book,
            status=Reservation.Status.CANCELLED,
        )
        ready_book = Book.objects.create(
            title='Ready for Pickup',
            author='A. Author',
        )
        ready_reservation = Reservation.objects.create(
            student=self.borrower,
            book=ready_book,
            status=Reservation.Status.AVAILABLE,
            notified_date=timezone.now(),
        )
        self.client.force_login(self.borrower.user)

        page = self.client.get('/renewals/')

        self.assertEqual(page.status_code, 200)
        self.assertEqual(
            {loan.pk for loan in page.context['loans']},
            {returned_loan.pk, active_loan.pk},
        )
        self.assertEqual(
            set(page.context['student_reservations']),
            {pending, ready_reservation},
        )
        self.assertContains(page, 'Returned')
        self.assertContains(page, 'Ready for Pickup')
        self.assertContains(page, 'Available for Pickup')

    def test_student_notifications_show_due_overdue_and_ready_reservation(self):
        overdue = self.issue_copy_to_borrower()
        overdue.due_date = timezone.localdate() - timedelta(days=2)
        overdue.save(update_fields=['due_date'])
        due_today_copy = BookCopy.objects.create(
            book=self.book,
            accession_number='ACC-DUE-TODAY',
        )
        due_today_copy.status = BookCopy.Status.ISSUED
        due_today_copy.save(update_fields=['status'])
        due_today_loan = Loan.objects.create(
            student=self.borrower,
            book_copy=due_today_copy,
            issued_by=self.librarian,
            due_date=timezone.localdate(),
        )
        ready_book = Book.objects.create(title='Ready Reservation', author='A. Author')
        Reservation.objects.create(
            student=self.borrower,
            book=ready_book,
            status=Reservation.Status.AVAILABLE,
        )
        self.client.force_login(self.borrower.user)

        response = self.client.get('/notifications/')

        self.assertEqual(response.status_code, 200)
        alerts = response.context['notifications']
        self.assertEqual(len(alerts), 3)
        self.assertEqual(alerts[0]['title'], 'Book overdue')
        self.assertEqual(alerts[1]['title'], 'Book due today')
        self.assertEqual(alerts[2]['title'], 'Reserved book ready for pickup')
        self.assertContains(response, 'ACC001')
        self.assertContains(response, 'Ready Reservation')
        self.assertEqual(due_today_loan.status, Loan.Status.ISSUED)

    def test_student_notifications_are_not_available_to_staff_accounts(self):
        self.client.force_login(self.librarian)

        response = self.client.get('/notifications/')

        self.assertEqual(response.status_code, 403)

    def test_student_dashboard_does_not_show_library_assistant(self):
        self.client.force_login(self.student_one.user)

        response = self.client.get('/dashboard/')

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'Library assistant')
        self.assertNotContains(response, 'student_chat')

    def test_student_chatbot_route_is_removed(self):
        self.client.force_login(self.student_one.user)

        response = self.client.post('/student-assistant/chat/', {
            'message': 'Show my loans',
        })

        self.assertEqual(response.status_code, 404)

    def test_operations_center_is_hidden_from_navigation_but_remains_available(self):
        self.client.force_login(self.librarian)

        dashboard = self.client.get('/dashboard/')
        operations_center = self.client.get('/operations/')

        self.assertEqual(dashboard.status_code, 200)
        self.assertNotContains(dashboard, 'href="/operations/"')
        self.assertEqual(operations_center.status_code, 200)

    def test_demand_forecast_uses_completed_weeks_and_estimates_stock_pressure(self):
        extra_copy = BookCopy.objects.create(
            book=self.book,
            branch=self.branch,
            accession_number='ACC-FORECAST-AVAILABLE',
        )
        as_of = timezone.localdate()
        forecast_week_start = as_of - timedelta(days=as_of.weekday())
        for weeks_ago in range(1, 7):
            issue_day = forecast_week_start - timedelta(weeks=weeks_ago) + timedelta(days=1)
            loan = Loan.objects.create(
                student=self.borrower,
                book_copy=self.copy,
                issued_by=self.librarian,
                due_date=issue_day + timedelta(days=30),
                status=Loan.Status.RETURNED,
            )
            loan.issue_date = timezone.make_aware(
                datetime.combine(issue_day, time(hour=12)),
                timezone.get_current_timezone(),
            )
            loan.save(update_fields=['issue_date'])
        Reservation.objects.create(
            student=self.student_one,
            book=self.book,
            status=Reservation.Status.PENDING,
        )

        result = build_branch_demand_forecast(self.branch, as_of=as_of)

        forecast = next(
            row for row in result['forecasts'] if row['book'].pk == self.book.pk
        )
        self.assertEqual(forecast['issue_count'], 6)
        self.assertEqual(forecast['active_weeks'], 6)
        self.assertEqual(forecast['projected_issues'], 2.0)
        self.assertEqual(forecast['active_reservations'], 1)
        self.assertEqual(forecast['confidence'], 'moderate')
        self.assertEqual(forecast['risk'], 'shortage')
        self.assertEqual(extra_copy.branch, self.branch)
        self.assertEqual(result['history_end'], forecast_week_start - timedelta(days=1))
        self.assertEqual(result['forecast_start'], forecast_week_start)

    def test_demand_forecast_limits_history_to_the_selected_branch(self):
        other_branch = Branch.objects.create(name='Science', code='SCI')
        other_copy = BookCopy.objects.create(
            book=self.book,
            branch=other_branch,
            accession_number='ACC-FORECAST-OTHER',
        )
        as_of = timezone.localdate()
        forecast_week_start = as_of - timedelta(days=as_of.weekday())
        for weeks_ago in range(1, 7):
            issue_day = forecast_week_start - timedelta(weeks=weeks_ago) + timedelta(days=2)
            loan = Loan.objects.create(
                student=self.borrower,
                book_copy=other_copy,
                issued_by=self.librarian,
                due_date=issue_day + timedelta(days=30),
                status=Loan.Status.RETURNED,
            )
            loan.issue_date = timezone.make_aware(
                datetime.combine(issue_day, time(hour=12)),
                timezone.get_current_timezone(),
            )
            loan.save(update_fields=['issue_date'])

        result = build_branch_demand_forecast(self.branch, as_of=as_of)

        forecast = next(
            row for row in result['forecasts'] if row['book'].pk == self.book.pk
        )
        self.assertEqual(forecast['issue_count'], 0)
        self.assertEqual(forecast['confidence'], 'low')
        self.assertEqual(forecast['risk'], 'insufficient')

    def test_demand_forecast_includes_incoming_transfers_in_supply(self):
        other_branch = Branch.objects.create(name='Science', code='SCI')
        incoming_copy = BookCopy.objects.create(
            book=self.book,
            branch=other_branch,
            accession_number='ACC-FORECAST-INCOMING',
            status=BookCopy.Status.IN_TRANSIT,
        )
        as_of = timezone.localdate()
        forecast_week_start = as_of - timedelta(days=as_of.weekday())
        for weeks_ago in range(1, 5):
            issue_day = forecast_week_start - timedelta(weeks=weeks_ago) + timedelta(days=1)
            loan = Loan.objects.create(
                student=self.borrower,
                book_copy=self.copy,
                issued_by=self.librarian,
                due_date=issue_day + timedelta(days=30),
                status=Loan.Status.RETURNED,
            )
            loan.issue_date = timezone.make_aware(
                datetime.combine(issue_day, time(hour=12)),
                timezone.get_current_timezone(),
            )
            loan.save(update_fields=['issue_date'])
        CopyTransfer.objects.create(
            book_copy=incoming_copy,
            source_branch=other_branch,
            destination_branch=self.branch,
            requested_by=self.admin,
            status=CopyTransfer.Status.IN_TRANSIT,
        )

        result = build_branch_demand_forecast(self.branch, as_of=as_of)

        forecast = next(
            row for row in result['forecasts'] if row['book'].pk == self.book.pk
        )
        self.assertEqual(forecast['incoming'], 1)
        self.assertEqual(forecast['risk'], 'monitor')

    def test_demand_planning_page_is_staff_only_and_branch_scoped(self):
        other_branch = Branch.objects.create(name='Science', code='SCI')
        self.client.force_login(self.librarian)

        page = self.client.get('/reports/demand-planning/')
        forbidden = self.client.get(
            '/reports/demand-planning/',
            {'branch': other_branch.pk},
        )

        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context['selected_branch'], self.branch)
        self.assertContains(page, 'Predictive Demand Planning')
        self.assertEqual(forbidden.status_code, 403)

        self.client.force_login(self.student_one.user)
        student_page = self.client.get('/reports/demand-planning/')
        self.assertEqual(student_page.status_code, 302)

    def test_demand_planning_scenario_is_read_only_and_compares_added_supply(self):
        as_of = timezone.localdate()
        forecast_week_start = as_of - timedelta(days=as_of.weekday())
        for weeks_ago in range(1, 7):
            issue_day = forecast_week_start - timedelta(weeks=weeks_ago) + timedelta(days=1)
            loan = Loan.objects.create(
                student=self.borrower,
                book_copy=self.copy,
                issued_by=self.librarian,
                due_date=issue_day + timedelta(days=30),
                status=Loan.Status.RETURNED,
            )
            loan.issue_date = timezone.make_aware(
                datetime.combine(issue_day, time(hour=12)),
                timezone.get_current_timezone(),
            )
            loan.save(update_fields=['issue_date'])
        self.client.force_login(self.librarian)

        response = self.client.get('/reports/demand-planning/', {
            'branch': self.branch.pk,
            'scenario_book': self.book.pk,
            'copy_change': 2,
        })

        self.assertEqual(response.status_code, 200)
        scenario = response.context['scenario_result']
        self.assertEqual(scenario['current_supply'], 1)
        self.assertEqual(scenario['scenario_supply'], 3)
        self.assertIn('removes the modeled shortage signal', scenario['message'])
        self.assertEqual(CopyTransfer.objects.count(), 0)
        self.assertEqual(BookCopy.objects.filter(book=self.book).count(), 1)

    def test_circulation_and_audit_forms_offer_camera_scanning(self):
        self.client.force_login(self.librarian)

        issue_page = self.client.get('/issue/', {'student_prn': self.borrower.prn})
        return_page = self.client.get('/return/')
        audit = InventoryAudit.objects.create(
            name='Camera scan audit',
            branch=self.branch,
            created_by=self.librarian,
        )
        audit_page = self.client.get(f'/inventory/audits/{audit.pk}/')

        self.assertContains(issue_page, 'data-barcode-scan')
        self.assertContains(issue_page, 'book-query')
        self.assertContains(return_page, 'data-barcode-scan')
        self.assertContains(return_page, 'return-scan-input')
        self.assertContains(audit_page, 'data-barcode-scan')
        self.assertContains(audit_page, 'accession_number')

    def test_student_cannot_view_or_renew_another_students_loan(self):
        loan = self.issue_copy_to_borrower()
        self.client.force_login(self.student_one.user)

        page = self.client.get('/renewals/')
        response = self.client.post(f'/renew/{loan.pk}/')

        self.assertEqual(page.status_code, 200)
        self.assertEqual(len(page.context['loans']), 0)
        self.assertEqual(response.status_code, 403)
        loan.refresh_from_db()
        self.assertEqual(loan.renewal_count, 0)

    def test_admin_superuser_with_default_student_role_can_open_renewals(self):
        loan = self.issue_copy_to_borrower()
        self.assertTrue(self.admin.is_student)
        self.assertTrue(self.admin.is_admin)
        self.client.force_login(self.admin)

        page = self.client.get('/renewals/')
        renew = self.client.post(f'/renew/{loan.pk}/')

        self.assertEqual(page.status_code, 200)
        self.assertFalse(page.context['is_student_view'])
        self.assertContains(page, self.borrower.prn)
        self.assertEqual(renew.status_code, 302)
        self.assertEqual(renew.url, '/renewals/')
        loan.refresh_from_db()
        self.assertEqual(loan.renewal_count, 1)

    def test_expired_pickup_hold_promotes_next_reservation(self):
        first = Reservation.objects.create(
            student=self.student_one,
            book=self.book,
            status=Reservation.Status.AVAILABLE,
            notified_date=timezone.now() - timedelta(days=4),
        )
        second = Reservation.objects.create(
            student=self.student_two,
            book=self.book,
            status=Reservation.Status.PENDING,
        )

        call_command('process_reservations', stdout=StringIO())
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.status, Reservation.Status.EXPIRED)
        self.assertEqual(second.status, Reservation.Status.AVAILABLE)
        self.assertIsNotNone(second.notified_date)

    def test_reservation_list_get_does_not_change_queue_state(self):
        self.issue_copy_to_borrower()
        stale_hold = Reservation.objects.create(
            student=self.student_one,
            book=self.book,
            status=Reservation.Status.AVAILABLE,
            notified_date=timezone.now() - timedelta(days=4),
        )
        waiting = Reservation.objects.create(
            student=self.student_two,
            book=self.book,
            status=Reservation.Status.PENDING,
        )
        self.client.force_login(self.librarian)

        response = self.client.get('/reservations/')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'waiting list')
        self.assertContains(response, '3 days to collect')
        self.assertContains(response, "do not use a student's 3-book limit")
        stale_hold.refresh_from_db()
        waiting.refresh_from_db()
        self.assertEqual(stale_hold.status, Reservation.Status.AVAILABLE)
        self.assertEqual(waiting.status, Reservation.Status.PENDING)

    def test_state_changes_are_not_allowed_by_get(self):
        loan = self.issue_copy_to_borrower()
        fine = Fine.objects.create(loan=loan, amount=Decimal('5.00'))
        reservation = Reservation.objects.create(student=self.student_one, book=self.book)

        self.client.force_login(self.librarian)
        collect_response = self.client.get(f'/fines/{fine.pk}/collect/')
        cancel_response = self.client.get(f'/reservations/{reservation.pk}/cancel/')
        logout_response = self.client.get('/accounts/logout/')
        toggle_response = self.client.get(f'/accounts/students/{self.student_one.pk}/toggle-status/')

        self.assertEqual(collect_response.status_code, 405)
        self.assertEqual(cancel_response.status_code, 405)
        self.assertEqual(logout_response.status_code, 405)
        self.assertEqual(toggle_response.status_code, 405)
        fine.refresh_from_db()
        reservation.refresh_from_db()
        self.assertFalse(fine.is_paid)
        self.assertEqual(reservation.status, Reservation.Status.PENDING)

    def test_fine_collection_requires_unique_receipt_and_records_collector(self):
        loan = self.issue_copy_to_borrower()
        fine = Fine.objects.create(loan=loan, amount=Decimal('25.00'))
        self.client.force_login(self.librarian)

        missing_receipt = self.client.post(f'/fines/{fine.pk}/collect/', follow=True)
        fine.refresh_from_db()
        self.assertFalse(fine.is_paid)
        self.assertContains(missing_receipt, 'This field is required.')

        response = self.client.post(
            f'/fines/{fine.pk}/collect/',
            {'receipt_number': 'RCPT-1001'},
        )

        self.assertEqual(response.status_code, 302)
        fine.refresh_from_db()
        self.assertTrue(fine.is_paid)
        self.assertEqual(fine.receipt_number, 'RCPT-1001')
        self.assertEqual(fine.collected_by, self.librarian)
        self.assertIsNotNone(fine.paid_date)

        second_fine = Fine.objects.create(loan=loan, amount=Decimal('10.00'))
        duplicate_receipt = self.client.post(
            f'/fines/{second_fine.pk}/collect/',
            {'receipt_number': 'rcpt-1001'},
            follow=True,
        )

        second_fine.refresh_from_db()
        self.assertFalse(second_fine.is_paid)
        self.assertContains(duplicate_receipt, 'This receipt number has already been used.')

    def test_fine_report_shows_collector_receipt_and_total_collected(self):
        loan = self.issue_copy_to_borrower()
        Fine.objects.create(
            loan=loan,
            amount=Decimal('30.00'),
            is_paid=True,
            receipt_number='RCPT-REPORT-1',
            paid_date=timezone.now(),
            collected_by=self.librarian,
        )
        self.client.force_login(self.librarian)

        response = self.client.get('/reports/fines/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['total_collected'], Decimal('30.00'))
        self.assertEqual(response.context['collected_count'], 1)
        self.assertContains(response, 'RCPT-REPORT-1')
        self.assertContains(response, 'librarian')
        self.assertContains(response, 'PRN003')

    def test_issue_search_shows_student_and_copy_cost_and_loan_is_30_days(self):
        self.copy.purchase_cost = Decimal('625.00')
        self.copy.save(update_fields=['purchase_cost'])
        self.borrower.user.phone = '1234567890'
        self.borrower.user.save(update_fields=['phone'])
        self.client.force_login(self.librarian)

        search = self.client.get('/issue/', {'student_prn': self.borrower.prn, 'q': 'A. Author'})

        self.assertEqual(search.status_code, 200)
        self.assertEqual(search.context['student'].pk, self.borrower.pk)
        self.assertEqual(list(search.context['copies']), [self.copy])
        self.assertContains(search, 'borrower@college.edu')
        self.assertContains(search, '1234567890')
        self.assertContains(search, '625.00')

        response = self.client.post('/issue/', {
            'student_prn': self.borrower.prn,
            'accession_number': self.copy.accession_number,
        })

        self.assertEqual(response.status_code, 302)
        loan = Loan.objects.get(student=self.borrower, book_copy=self.copy)
        self.assertEqual(
            loan.due_date,
            timezone.localdate() + timedelta(days=30),
        )

    def test_issue_lookup_by_prn_only_reports_existing_or_missing_student(self):
        self.client.force_login(self.librarian)

        existing_response = self.client.get('/issue/', {
            'student_prn': self.borrower.prn,
        })
        self.assertEqual(existing_response.status_code, 200)
        self.assertContains(existing_response, 'Student already registered')
        self.assertContains(existing_response, self.borrower.prn)
        self.assertContains(existing_response, 'Search for a book above')

        missing_response = self.client.get('/issue/', {
            'student_prn': 'PRN-NOT-REGISTERED',
        })
        self.assertEqual(missing_response.status_code, 200)
        self.assertContains(missing_response, 'No student is registered')
        self.assertContains(missing_response, 'New student details')
        self.assertContains(missing_response, 'Temporary password')
        self.assertFalse(
            StudentProfile.objects.filter(prn='PRN-NOT-REGISTERED').exists()
        )

    def test_issue_uses_30_day_database_policy_and_confirms_due_date(self):
        LibrarySettings.objects.create(
            key='loan_period_days',
            value='30',
            description='Standard book loan period in days.',
        )
        self.client.force_login(self.librarian)

        response = self.client.post(
            '/issue/',
            {
                'student_prn': self.borrower.prn,
                'accession_number': self.copy.accession_number,
            },
            follow=True,
        )

        loan = Loan.objects.get(student=self.borrower, book_copy=self.copy)
        expected_due_date = timezone.localdate() + timedelta(days=30)
        self.assertEqual(loan.due_date, expected_due_date)
        self.assertContains(response, f'{expected_due_date} (30-day loan)')

    def test_issue_registers_missing_student_with_prn_login(self):
        self.client.force_login(self.librarian)

        response = self.client.post('/issue/', {
            'student_prn': 'PRN-NEW-001',
            'q': self.copy.book.title,
            'accession_number': self.copy.accession_number,
            'first_name': 'New',
            'last_name': 'Student',
            'email': 'new.student@gmail.com',
            'phone': '9876543210',
            'password': 'TemporaryLoginPass123!',
            'branch': self.branch.pk,
            'academic_year': StudentProfile.AcademicYear.SECOND,
        })

        self.assertEqual(response.status_code, 302)
        student = StudentProfile.objects.select_related('user').get(prn='PRN-NEW-001')
        self.assertEqual(student.user.get_full_name(), 'New Student')
        self.assertEqual(student.user.email, 'new.student@gmail.com')
        self.assertEqual(student.user.phone, '9876543210')
        self.assertEqual(student.branch, self.branch)
        self.assertEqual(student.academic_year, StudentProfile.AcademicYear.SECOND)
        self.assertEqual(student.user.username, 'PRN-NEW-001')
        self.assertTrue(student.user.check_password('TemporaryLoginPass123!'))
        self.assertTrue(self.client.login(
            username='PRN-NEW-001',
            password='TemporaryLoginPass123!',
        ))
        self.assertTrue(Loan.objects.filter(student=student, book_copy=self.copy).exists())

    def test_issue_rejects_prn_already_used_as_another_username(self):
        User.objects.create_user(username='PRN-COLLISION', password='ExistingPassword123!')
        self.client.force_login(self.librarian)

        response = self.client.post('/issue/', {
            'student_prn': 'PRN-COLLISION',
            'q': self.copy.book.title,
            'accession_number': self.copy.accession_number,
            'first_name': 'New',
            'last_name': 'Student',
            'email': 'new.collision@gmail.com',
            'phone': '9876543210',
            'password': 'TemporaryLoginPass123!',
            'branch': self.branch.pk,
            'academic_year': StudentProfile.AcademicYear.SECOND,
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'already being used as a login username')
        self.assertFalse(StudentProfile.objects.filter(prn='PRN-COLLISION').exists())
        self.assertFalse(Loan.objects.filter(book_copy=self.copy).exists())

    def test_failed_issue_does_not_leave_new_student_record(self):
        self.issue_copy_to_borrower()
        self.client.force_login(self.librarian)

        response = self.client.post('/issue/', {
            'student_prn': 'PRN-NEW-002',
            'q': self.copy.book.title,
            'accession_number': self.copy.accession_number,
            'first_name': 'Unissued',
            'last_name': 'Student',
            'email': 'unissued.student@college.edu',
            'phone': '9876543210',
            'password': 'TemporaryLoginPass123!',
            'branch': self.branch.pk,
            'academic_year': StudentProfile.AcademicYear.FIRST,
        })

        self.assertEqual(response.status_code, 200)
        self.assertFalse(StudentProfile.objects.filter(prn='PRN-NEW-002').exists())
        self.assertFalse(User.objects.filter(email='unissued.student@college.edu').exists())

    def test_student_can_borrow_three_books_and_borrow_again_after_return(self):
        copies = [self.copy]
        for index in range(2, 5):
            book = Book.objects.create(
                title=f'Borrowing limit book {index}',
                author='A. Author',
            )
            copies.append(BookCopy.objects.create(
                book=book,
                branch=self.branch,
                accession_number=f'LIMIT-{index:03d}',
            ))
        self.client.force_login(self.librarian)

        for copy in copies[:3]:
            response = self.client.post('/issue/', {
                'student_prn': self.borrower.prn,
                'accession_number': copy.accession_number,
            })
            self.assertEqual(response.status_code, 302)

        over_limit = self.client.post('/issue/', {
            'student_prn': self.borrower.prn,
            'accession_number': copies[3].accession_number,
        })
        self.assertEqual(over_limit.status_code, 200)
        self.assertEqual(
            Loan.objects.filter(student=self.borrower, status=Loan.Status.ISSUED).count(),
            3,
        )

        returned = self.client.post('/return/', {
            'accession_number': copies[0].accession_number,
        })
        self.assertEqual(returned.status_code, 302)
        borrowed_again = self.client.post('/issue/', {
            'student_prn': self.borrower.prn,
            'accession_number': copies[3].accession_number,
        })
        self.assertEqual(borrowed_again.status_code, 302)
        self.assertEqual(
            Loan.objects.filter(student=self.borrower, status=Loan.Status.ISSUED).count(),
            3,
        )
        self.assertTrue(
            Loan.objects.filter(
                student=self.borrower,
                book_copy=copies[3],
                status=Loan.Status.ISSUED,
            ).exists()
        )

    def test_student_loan_views_show_the_physical_copy_accession_number(self):
        loan = self.issue_copy_to_borrower()

        self.client.force_login(self.borrower.user)
        dashboard = self.client.get('/dashboard/')
        self.assertEqual(dashboard.status_code, 200)
        self.assertContains(dashboard, loan.book_copy.accession_number)

        self.client.force_login(self.librarian)
        profile = self.client.get(f'/accounts/students/{self.borrower.pk}/')
        self.assertEqual(profile.status_code, 200)
        self.assertContains(profile, loan.book_copy.accession_number)

    def test_student_dashboard_recommends_from_borrow_history_and_excludes_seen_books(self):
        other_branch = Branch.objects.create(name='Science', code='SCI')
        self.book.author = 'A. Author'
        self.book.category = 'Computing'
        self.book.save(update_fields=['author', 'category'])
        self.copy.status = BookCopy.Status.ISSUED
        self.copy.save(update_fields=['status'])
        Loan.objects.create(
            student=self.student_one,
            book_copy=self.copy,
            issued_by=self.librarian,
            due_date=timezone.localdate() + timedelta(days=7),
        )

        category_match = Book.objects.create(
            isbn='9780000000101',
            title='A Related Computing Book',
            author='Another Author',
            category='Computing',
        )
        BookCopy.objects.create(
            book=category_match,
            branch=other_branch,
            accession_number='ACC-REC-CATEGORY',
        )
        author_match = Book.objects.create(
            isbn='9780000000102',
            title='Another Book by A. Author',
            author='A. Author',
            category='History',
        )
        BookCopy.objects.create(
            book=author_match,
            branch=other_branch,
            accession_number='ACC-REC-AUTHOR',
        )
        department_match = Book.objects.create(
            isbn='9780000000104',
            title='A Book for This Department',
            author='Department Author',
            category='Engineering',
        )
        BookContentGuide.objects.create(
            book=department_match,
            branch=self.branch,
            summary='A guide to core departmental topics.',
            branch_usefulness='Useful for department projects.',
        )
        BookCopy.objects.create(
            book=department_match,
            branch=self.branch,
            accession_number='ACC-REC-DEPARTMENT',
        )
        reserved_book = Book.objects.create(
            isbn='9780000000103',
            title='Already Reserved Book',
            author='A Different Author',
        )
        BookCopy.objects.create(
            book=reserved_book,
            branch=other_branch,
            accession_number='ACC-REC-RESERVED',
        )
        Reservation.objects.create(student=self.student_one, book=reserved_book)

        self.client.force_login(self.student_one.user)
        response = self.client.get('/dashboard/')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'A guide to core departmental topics.')
        self.assertContains(response, 'Useful for department projects.')
        recommendations = response.context['recommendations']
        self.assertEqual(recommendations[0]['book'], department_match)
        self.assertEqual(
            recommendations[0]['reason'],
            'Available in your department',
        )
        recommended_books = [item['book'] for item in recommendations]
        self.assertLess(
            recommended_books.index(category_match),
            recommended_books.index(author_match),
        )
        self.assertEqual(
            next(
                item['reason'] for item in recommendations
                if item['book'] == category_match
            ),
            'Matches a category you have borrowed',
        )
        self.assertIn(author_match, recommended_books)
        self.assertNotIn(self.book, recommended_books)
        self.assertNotIn(reserved_book, recommended_books)
        self.assertContains(response, 'Recommended for you')
        self.assertContains(response, 'A Related Computing Book')

    def test_staff_student_profile_shows_paginated_circulation_and_fine_history(self):
        loan = self.issue_copy_to_borrower()
        loan.status = Loan.Status.RETURNED
        loan.return_date = timezone.now()
        loan.returned_to = self.librarian
        loan.save(update_fields=['status', 'return_date', 'returned_to'])
        self.copy.status = BookCopy.Status.AVAILABLE
        self.copy.save(update_fields=['status'])
        AuditLog.objects.create(
            user=self.librarian,
            action=AuditLog.ActionType.RENEW,
            model_name='Loan',
            object_id=str(loan.pk),
            description=f'Renewed loan #{loan.pk}, new due date: {loan.due_date}',
        )
        Fine.objects.create(
            loan=loan,
            amount=Decimal('15.00'),
            reason='Overdue by 3 day(s)',
            is_paid=True,
            receipt_number='HISTORY-RECEIPT-1',
            paid_date=timezone.now(),
            collected_by=self.librarian,
        )
        Fine.objects.create(
            loan=loan,
            amount=Decimal('5.00'),
            reason='Outstanding fine',
        )
        self.client.force_login(self.librarian)

        response = self.client.get(f'/accounts/students/{self.borrower.pk}/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context['loan_history']), [loan])
        self.assertEqual(len(response.context['renewal_history']), 1)
        self.assertEqual(len(response.context['fine_history']), 2)
        self.assertEqual(response.context['total_fines_collected'], Decimal('15.00'))
        self.assertEqual(response.context['total_fines_outstanding'], Decimal('5.00'))
        self.assertContains(response, 'Issue and return history')
        self.assertContains(response, 'Renewal history')
        self.assertContains(response, 'Fine history')
        self.assertContains(response, 'HISTORY-RECEIPT-1')
        self.assertContains(response, 'librarian')
        self.assertContains(response, 'ACC001')

    def test_students_cannot_access_staff_circulation_history(self):
        self.client.force_login(self.borrower.user)

        response = self.client.get(f'/accounts/students/{self.borrower.pk}/')

        self.assertRedirects(response, '/dashboard/', fetch_redirect_response=False)

    def test_return_fine_is_five_per_day_without_a_cap(self):
        loan = self.issue_copy_to_borrower()
        loan.due_date = timezone.localdate() - timedelta(days=101)
        loan.save(update_fields=['due_date'])
        self.client.force_login(self.librarian)

        response = self.client.post('/return/', {'accession_number': self.copy.accession_number})

        self.assertEqual(response.status_code, 302)
        fine = Fine.objects.get(loan=loan)
        self.assertEqual(fine.amount, Decimal('505.00'))

    def test_lost_book_charges_recorded_cost_and_accrued_overdue_fine_once(self):
        self.copy.purchase_cost = Decimal('850.00')
        self.copy.status = BookCopy.Status.ISSUED
        self.copy.save(update_fields=['purchase_cost', 'status'])
        loan = Loan.objects.create(
            student=self.borrower,
            book_copy=self.copy,
            issued_by=self.librarian,
            due_date=timezone.localdate() - timedelta(days=2),
        )
        self.client.force_login(self.librarian)

        response = self.client.post(f'/loans/{loan.pk}/lost/')

        self.assertEqual(response.status_code, 302)
        loan.refresh_from_db()
        self.copy.refresh_from_db()
        fines = list(Fine.objects.filter(loan=loan).order_by('reason'))
        self.assertEqual(loan.status, Loan.Status.LOST)
        self.assertEqual(self.copy.status, BookCopy.Status.LOST)
        self.assertEqual(len(fines), 2)
        replacement_fine = next(fine for fine in fines if 'replacement' in fine.reason)
        overdue_fine = next(fine for fine in fines if 'Overdue' in fine.reason)
        self.assertEqual(replacement_fine.amount, Decimal('850.00'))
        self.assertEqual(overdue_fine.amount, Decimal('10.00'))

        repeated = self.client.post(f'/loans/{loan.pk}/lost/')

        self.assertEqual(repeated.status_code, 302)
        self.assertEqual(Fine.objects.filter(loan=loan).count(), 2)

    def test_mark_lost_requires_post_and_recorded_purchase_cost(self):
        loan = self.issue_copy_to_borrower()
        self.client.force_login(self.librarian)

        get_response = self.client.get(f'/loans/{loan.pk}/lost/')
        post_response = self.client.post(f'/loans/{loan.pk}/lost/')

        self.assertEqual(get_response.status_code, 405)
        self.assertEqual(post_response.status_code, 302)
        loan.refresh_from_db()
        self.copy.refresh_from_db()
        self.assertEqual(loan.status, Loan.Status.ISSUED)
        self.assertEqual(self.copy.status, BookCopy.Status.ISSUED)
        self.assertFalse(Fine.objects.filter(loan=loan).exists())

    def test_restoring_found_lost_copy_reverses_unpaid_replacement_charge(self):
        self.copy.purchase_cost = Decimal('850.00')
        self.copy.status = BookCopy.Status.ISSUED
        self.copy.save(update_fields=['purchase_cost', 'status'])
        loan = Loan.objects.create(
            student=self.borrower,
            book_copy=self.copy,
            issued_by=self.librarian,
            due_date=timezone.localdate() - timedelta(days=2),
        )
        self.client.force_login(self.librarian)
        self.client.post(f'/loans/{loan.pk}/lost/')

        page = self.client.get('/return/')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'ACC001')
        self.assertContains(page, 'Restore to inventory')

        response = self.client.post(f'/loans/{loan.pk}/restore/')

        self.assertEqual(response.status_code, 302)
        loan.refresh_from_db()
        self.copy.refresh_from_db()
        self.assertEqual(loan.status, Loan.Status.RETURNED)
        self.assertEqual(loan.returned_to, self.librarian)
        self.assertEqual(self.copy.status, BookCopy.Status.AVAILABLE)
        self.assertFalse(
            Fine.objects.filter(
                loan=loan,
                reason__startswith='Lost book replacement',
                is_paid=False,
            ).exists()
        )
        overdue_fine = Fine.objects.get(loan=loan)
        self.assertEqual(overdue_fine.amount, Decimal('10.00'))
        self.assertTrue(overdue_fine.reason.startswith('Overdue by 2 day'))

    def test_restoring_lost_copy_keeps_paid_replacement_charge_unchanged(self):
        self.copy.purchase_cost = Decimal('500.00')
        self.copy.status = BookCopy.Status.LOST
        self.copy.save(update_fields=['purchase_cost', 'status'])
        loan = Loan.objects.create(
            student=self.borrower,
            book_copy=self.copy,
            issued_by=self.librarian,
            due_date=timezone.localdate() + timedelta(days=10),
            status=Loan.Status.LOST,
        )
        paid_replacement = Fine.objects.create(
            loan=loan,
            amount=Decimal('500.00'),
            reason='Lost book replacement charge for copy ACC001',
            is_paid=True,
            receipt_number='RECEIPT-PAID-LOST',
            paid_date=timezone.now(),
            collected_by=self.librarian,
        )
        self.client.force_login(self.librarian)

        response = self.client.post(f'/loans/{loan.pk}/restore/')

        self.assertEqual(response.status_code, 302)
        loan.refresh_from_db()
        self.copy.refresh_from_db()
        paid_replacement.refresh_from_db()
        self.assertEqual(loan.status, Loan.Status.RETURNED)
        self.assertEqual(self.copy.status, BookCopy.Status.AVAILABLE)
        self.assertTrue(paid_replacement.is_paid)
        self.assertEqual(paid_replacement.amount, Decimal('500.00'))
        self.assertEqual(paid_replacement.receipt_number, 'RECEIPT-PAID-LOST')

    def test_restoring_legacy_combined_lost_charge_preserves_unpaid_overdue_part(self):
        self.copy.purchase_cost = Decimal('850.00')
        self.copy.status = BookCopy.Status.LOST
        self.copy.save(update_fields=['purchase_cost', 'status'])
        loan = Loan.objects.create(
            student=self.borrower,
            book_copy=self.copy,
            issued_by=self.librarian,
            due_date=timezone.localdate() - timedelta(days=2),
            status=Loan.Status.LOST,
        )
        combined_fine = Fine.objects.create(
            loan=loan,
            amount=Decimal('860.00'),
            reason='Lost book replacement ₹850.00 + overdue (2 day(s)) ₹10.00',
        )
        self.client.force_login(self.librarian)

        response = self.client.post(f'/loans/{loan.pk}/restore/')

        self.assertEqual(response.status_code, 302)
        combined_fine.refresh_from_db()
        self.assertEqual(combined_fine.amount, Decimal('10.00'))
        self.assertEqual(
            combined_fine.reason,
            'Overdue by 2 day(s) before book was lost (copy recovered)',
        )

    def test_renewal_workspace_lists_active_loans(self):
        self.issue_copy_to_borrower()
        self.client.force_login(self.librarian)

        response = self.client.get('/renewals/', {'q': 'PRN003'})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['loans']), 1)
        self.assertContains(response, 'A Test Book')

    def test_return_workspace_shows_student_copy_cost_and_lost_action(self):
        self.copy.purchase_cost = Decimal('350.00')
        self.copy.save(update_fields=['purchase_cost'])
        self.issue_copy_to_borrower()
        self.client.force_login(self.librarian)

        response = self.client.get('/return/', {'q': 'PRN003'})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'borrower@college.edu')
        self.assertContains(response, '350.00')
        self.assertContains(response, 'Mark lost')
