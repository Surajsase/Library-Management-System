from django.test import TestCase
from django.urls import reverse
from django.contrib.auth import get_user_model
from accounts.models import Branch, StudentProfile, AuditLog
from library.models import Book, BookCopy, Loan, Fine

User = get_user_model()


class BatchCardsAndNoDuesTests(TestCase):
    def setUp(self):
        self.branch_aids = Branch.objects.create(name='AI & Data Science', code='AIDS')
        self.branch_cse = Branch.objects.create(name='Computer Science & Engineering', code='CSE')

        # Staff user (Librarian)
        self.librarian = User.objects.create_user(
            username='librarian_test',
            email='librarian@gcoek.ac.in',
            password='StaffPassword@123',
            role=User.Role.LIBRARIAN,
            first_name='Central',
            last_name='Librarian',
        )
        self.librarian.managed_branches.add(self.branch_aids, self.branch_cse)

        # Student 1: Clean account (Eligible for No Dues)
        self.student_user_clean = User.objects.create_user(
            username='2023BTECS00001',
            email='clean.student@example.com',
            password='StudentPassword@123',
            role=User.Role.STUDENT,
            first_name='Aarav',
            last_name='Deshmukh',
        )
        self.profile_clean = StudentProfile.objects.create(
            user=self.student_user_clean,
            prn='2023BTECS00001',
            email='clean.student@example.com',
            branch=self.branch_cse,
            academic_year=StudentProfile.AcademicYear.FOURTH,
        )

        # Student 2: Has active loan and fine (Blocked from No Dues)
        self.student_user_dues = User.objects.create_user(
            username='2023BTECS00002',
            email='dues.student@example.com',
            password='StudentPassword@123',
            role=User.Role.STUDENT,
            first_name='Ananya',
            last_name='Kulkarni',
        )
        self.profile_dues = StudentProfile.objects.create(
            user=self.student_user_dues,
            prn='2023BTECS00002',
            email='dues.student@example.com',
            branch=self.branch_cse,
            academic_year=StudentProfile.AcademicYear.FOURTH,
        )

        # Book and active loan for student 2
        self.book = Book.objects.create(
            title='Data Structures & Algorithms in Python',
            author='Michael Goodrich',
            isbn='9781118290279',
        )
        self.copy = BookCopy.objects.create(
            book=self.book,
            branch=self.branch_cse,
            accession_number='CSE-0042',
            status=BookCopy.Status.ISSUED,
        )
        self.loan = Loan.objects.create(
            book_copy=self.copy,
            student=self.profile_dues,
            status=Loan.Status.ISSUED,
            due_date='2026-11-01',
        )
        self.fine = Fine.objects.create(
            loan=self.loan,
            amount=50.00,
            reason='Late return fine',
            is_paid=False,
        )

    # ==========================================
    # Feature 1: Batch Print Student ID Cards
    # ==========================================
    def test_librarian_can_access_batch_print_cards(self):
        """Librarian can open batch cards preview and see student badges arranged in pages."""
        self.client.force_login(self.librarian)
        url = reverse('accounts:student_batch_cards')
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Batch Print Student Library Cards')
        self.assertContains(resp, '2023BTECS00001')
        self.assertContains(resp, '2023BTECS00002')
        self.assertContains(resp, 'batch-badge-grid')
        self.assertContains(resp, 'a4-print-sheet')
        self.assertContains(resp, 'data:image/png;base64,')

    def test_student_cannot_access_batch_print_cards(self):
        """Logged-in student is blocked from batch printing cards."""
        self.client.force_login(self.student_user_clean)
        url = reverse('accounts:student_batch_cards')
        resp = self.client.get(url)
        # Should redirect to login or dashboard due to librarian_required
        self.assertEqual(resp.status_code, 302)

    def test_batch_print_cards_filter_by_branch_and_year(self):
        """Filtering by branch and academic year narrows the card list."""
        self.client.force_login(self.librarian)
        url = f"{reverse('accounts:student_batch_cards')}?branch={self.branch_cse.pk}&year=FINAL"
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, '2023BTECS00001')
        self.assertContains(resp, '2023BTECS00002')

        # Filter by branch with no students
        url_empty = f"{reverse('accounts:student_batch_cards')}?branch={self.branch_aids.pk}"
        resp_empty = self.client.get(url_empty)
        self.assertEqual(resp_empty.status_code, 200)
        self.assertContains(resp_empty, 'No students match your filter criteria')

    # ==========================================
    # Feature 2: Official Library No Dues
    # ==========================================
    def test_no_dues_status_shows_clear_for_eligible_student(self):
        """Clean student shows NIL DUES (CLEAR) and enables certificate generation button."""
        self.client.force_login(self.librarian)
        url = reverse('accounts:student_no_dues_status', args=[self.profile_clean.pk])
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'NIL DUES (CLEAR)')
        self.assertContains(resp, 'Generate & Download Official No Dues Certificate (PDF)')
        self.assertContains(resp, 'ELIGIBLE FOR ISSUE')

    def test_no_dues_status_shows_blocked_when_student_has_loans_and_fines(self):
        """Student with active loan and fine shows DUES PENDING with itemized liabilities."""
        self.client.force_login(self.librarian)
        url = reverse('accounts:student_no_dues_status', args=[self.profile_dues.pk])
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'DUES PENDING')
        self.assertContains(resp, 'Pending Unreturned Books (1)')
        self.assertContains(resp, 'Unpaid Overdue Fines (1)')
        self.assertContains(resp, 'CSE-0042')
        self.assertContains(resp, '₹50')
        self.assertContains(resp, 'Library Clearance Cannot Be Issued Yet')

    def test_librarian_can_generate_no_dues_pdf_for_clean_student(self):
        """Librarian generates valid, non-editable PDF for clean student with verification QR."""
        self.client.force_login(self.librarian)
        url = reverse('accounts:student_no_dues_pdf', args=[self.profile_clean.pk])
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp['Content-Type'], 'application/pdf')
        self.assertIn('GCOEK_Library_No_Dues_2023BTECS00001.pdf', resp['Content-Disposition'])

        # Verify ReportLab PDF binary format
        pdf_content = b"".join(resp.streaming_content) if resp.streaming else resp.content
        self.assertTrue(pdf_content.startswith(b'%PDF-'))
        self.assertTrue(len(pdf_content) > 1000)

        # Verify audit log was recorded
        audit = AuditLog.objects.filter(
            object_id=str(self.profile_clean.pk),
            description__contains='No Dues Certificate',
        ).first()
        self.assertIsNotNone(audit)

    def test_librarian_cannot_generate_no_dues_pdf_for_student_with_dues(self):
        """Attempting to generate PDF for a student with dues redirects with an error."""
        self.client.force_login(self.librarian)
        url = reverse('accounts:student_no_dues_pdf', args=[self.profile_dues.pk])
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 302)
        # Follow redirect back to status page
        redirect_resp = self.client.get(resp.url)
        self.assertContains(redirect_resp, 'still has outstanding library loans or unpaid fines')

    def test_admin_can_also_generate_no_dues_pdf(self):
        """Admin user can also issue and download No Dues PDF certificates across all branches."""
        admin_user = User.objects.create_superuser(
            username='admin_boss',
            email='admin_boss@gcoek.ac.in',
            password='AdminPassword123!',
        )
        self.client.force_login(admin_user)
        url = reverse('accounts:student_no_dues_pdf', args=[self.profile_clean.pk])
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp['Content-Type'], 'application/pdf')
        pdf_content = b"".join(resp.streaming_content) if resp.streaming else resp.content
        self.assertTrue(pdf_content.startswith(b'%PDF-'))

    def test_student_cannot_generate_no_dues_pdf(self):
        """Students are strictly forbidden from downloading or self-generating No Dues Certificates."""
        self.client.force_login(self.student_user_clean)
        url = reverse('accounts:student_no_dues_pdf', args=[self.profile_clean.pk])
        resp = self.client.get(url)
        # Should be redirected by librarian_required or return 403 Forbidden
        self.assertIn(resp.status_code, [302, 403])
