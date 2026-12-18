from datetime import timedelta
from django.core import mail
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import Branch, StudentProfile, User
from library.models import Book, BookCopy, Loan, StaffBorrower, StaffLoan, EmailNotificationLog


class EmailNotificationTests(TestCase):
    def setUp(self):
        self.branch = Branch.objects.create(name='AI&DS', code='AIDS')
        self.librarian = User.objects.create_user(
            username='librarian_test',
            email='librarian@example.com',
            password='Password123!',
            role=User.Role.LIBRARIAN,
        )
        self.librarian.managed_branches.add(self.branch)

        self.student_user = User.objects.create_user(
            username='student001',
            email='student001@example.com',
            password='Password123!',
            role=User.Role.STUDENT,
        )
        self.student = StudentProfile.objects.create(
            user=self.student_user,
            prn='PRN001',
            branch=self.branch,
            academic_year=StudentProfile.AcademicYear.THIRD,
            email='student001@example.com',
        )

        self.book = Book.objects.create(
            title='Introduction to Machine Learning',
            author='Ethem Alpaydin',
            isbn='9780262012430',
        )
        self.copy = BookCopy.objects.create(
            book=self.book,
            branch=self.branch,
            accession_number='ACC-AI-999',
            status=BookCopy.Status.AVAILABLE,
        )

    def test_renewal_triggers_confirmation_email(self):
        self.client.force_login(self.librarian)
        today = timezone.localdate()
        loan = Loan.objects.create(
            student=self.student,
            book_copy=self.copy,
            issue_date=today - timedelta(days=10),
            due_date=today + timedelta(days=5),
            status=Loan.Status.ISSUED,
            renewal_count=0,
        )
        self.copy.status = BookCopy.Status.ISSUED
        self.copy.save()

        mail.outbox.clear()
        url = reverse('library:renew_book', args=[loan.pk])
        response = self.client.post(url)
        self.assertEqual(response.status_code, 302)

        loan.refresh_from_db()
        self.assertEqual(loan.renewal_count, 1)

        # Verify email was sent and logged
        self.assertTrue(len(mail.outbox) >= 1)
        sent_email = mail.outbox[-1]
        self.assertIn('Book Loan Renewed', sent_email.subject)
        self.assertIn('Introduction to Machine Learning', sent_email.subject)
        self.assertEqual(sent_email.to, [self.student.email])

        log = EmailNotificationLog.objects.filter(
            notification_type=EmailNotificationLog.NotificationType.RENEWAL,
            loan=loan,
        ).first()
        self.assertIsNotNone(log)
        self.assertTrue(log.sent_successfully)
        self.assertEqual(log.recipient_email, self.student.email)

    def test_send_due_reminders_advance_tomorrow_today_overdue(self):
        today = timezone.now().date()
        mail.outbox.clear()

        # 1. Loan due in 4 days (advance reminder)
        copy1 = BookCopy.objects.create(book=self.book, branch=self.branch, accession_number='ACC-ADV-4')
        loan_advance = Loan.objects.create(
            student=self.student,
            book_copy=copy1,
            issue_date=today - timedelta(days=10),
            due_date=today + timedelta(days=4),
            status=Loan.Status.ISSUED,
        )

        # 2. Loan due tomorrow
        copy2 = BookCopy.objects.create(book=self.book, branch=self.branch, accession_number='ACC-TOMORROW-1')
        loan_tomorrow = Loan.objects.create(
            student=self.student,
            book_copy=copy2,
            issue_date=today - timedelta(days=13),
            due_date=today + timedelta(days=1),
            status=Loan.Status.ISSUED,
        )

        # 3. Loan due today
        copy3 = BookCopy.objects.create(book=self.book, branch=self.branch, accession_number='ACC-TODAY-0')
        loan_today = Loan.objects.create(
            student=self.student,
            book_copy=copy3,
            issue_date=today - timedelta(days=14),
            due_date=today,
            status=Loan.Status.ISSUED,
        )

        # 4. Loan overdue
        copy4 = BookCopy.objects.create(book=self.book, branch=self.branch, accession_number='ACC-OVERDUE-2')
        loan_overdue = Loan.objects.create(
            student=self.student,
            book_copy=copy4,
            issue_date=today - timedelta(days=16),
            due_date=today - timedelta(days=2),
            status=Loan.Status.ISSUED,
        )

        # Run command
        call_command('send_due_reminders')

        # Check logs
        log_advance = EmailNotificationLog.objects.filter(
            notification_type='due_advance', loan=loan_advance
        ).first()
        self.assertIsNotNone(log_advance)
        self.assertIn('Due in 4 Days', log_advance.subject)

        log_tomorrow = EmailNotificationLog.objects.filter(
            notification_type='due_reminder', loan=loan_tomorrow
        ).first()
        self.assertIsNotNone(log_tomorrow)
        self.assertIn('Due Tomorrow', log_tomorrow.subject)

        log_today = EmailNotificationLog.objects.filter(
            notification_type='due_today', loan=loan_today
        ).first()
        self.assertIsNotNone(log_today)
        self.assertIn('Due Today', log_today.subject)

        log_overdue = EmailNotificationLog.objects.filter(
            notification_type='overdue', loan=loan_overdue
        ).first()
        self.assertIsNotNone(log_overdue)
        self.assertIn('Overdue', log_overdue.subject)

        # Check deduplication: Running a second time should skip all
        initial_log_count = EmailNotificationLog.objects.count()
        call_command('send_due_reminders')
        self.assertEqual(EmailNotificationLog.objects.count(), initial_log_count)
