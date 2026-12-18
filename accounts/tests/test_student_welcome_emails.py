import io
import csv
from django.test import TestCase
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.contrib.auth import get_user_model
from django.urls import reverse
from accounts.models import Branch, StudentProfile
from accounts.emails import generate_unique_student_password, send_student_welcome_email
from library.models import EmailNotificationLog

User = get_user_model()


class StudentWelcomeEmailTests(TestCase):
    def setUp(self):
        mail.outbox.clear()
        self.branch = Branch.objects.create(name='Computer Science & Engineering', code='CSE')
        self.librarian_user = User.objects.create_user(
            username='lib_cse',
            email='lib@gcoek.ac.in',
            password='AdminPassword@123',
            role=User.Role.LIBRARIAN,
            first_name='Head',
            last_name='Librarian',
        )
        self.librarian_user.managed_branches.add(self.branch)
        self.client.force_login(self.librarian_user)

    def test_generate_unique_student_password(self):
        """Test password generator produces distinct, strong passwords."""
        passwords = [generate_unique_student_password() for _ in range(50)]
        # All 50 should be distinct
        self.assertEqual(len(set(passwords)), 50)
        for pwd in passwords:
            self.assertTrue(len(pwd) >= 8)
            self.assertTrue(pwd.startswith('Gcoe@'))
            self.assertTrue(any(c.isdigit() for c in pwd))
            self.assertTrue(any(c.isupper() for c in pwd))

    def test_send_student_welcome_email_content_and_logging(self):
        """Test welcome email contains PRN username, password, and creates EmailNotificationLog."""
        student_user = User.objects.create_user(
            username='PRN2026101',
            email='student101@example.com',
            password='TestPassword@123',
            first_name='Aditya',
            last_name='Patil',
            role=User.Role.STUDENT,
        )
        profile = StudentProfile.objects.create(
            user=student_user,
            prn='PRN2026101',
            email='student101@example.com',
            branch=self.branch,
            academic_year=StudentProfile.AcademicYear.FIRST,
        )

        raw_pwd = 'Gcoe@98765X'
        success = send_student_welcome_email(profile, raw_pwd)
        self.assertTrue(success)

        # Verify email in outbox
        self.assertEqual(len(mail.outbox), 1)
        sent_email = mail.outbox[0]
        self.assertIn('PRN2026101', sent_email.body)
        self.assertIn(raw_pwd, sent_email.body)
        self.assertIn('Aditya Patil', sent_email.body)
        self.assertIn('student101@example.com', sent_email.to)
        self.assertIn('Computer Science & Engineering', sent_email.body)
        self.assertIn('Welcome to Central Library', sent_email.subject)

        # Verify EmailNotificationLog
        log = EmailNotificationLog.objects.filter(
            recipient_email='student101@example.com',
            notification_type=EmailNotificationLog.NotificationType.WELCOME,
        ).first()
        self.assertIsNotNone(log)
        self.assertTrue(log.sent_successfully)
        self.assertEqual(log.dedup_key, f'welcome_student_{profile.pk}')
        self.assertIn('PRN2026101', log.body)

    def test_single_student_registration_sends_welcome_email(self):
        """Registering a single student sends welcome email with credentials."""
        post_data = {
            'prn': 'PRN2026201',
            'first_name': 'Sneha',
            'last_name': 'Kulkarni',
            'email': 'sneha.k@example.com',
            'phone': '9876543210',
            'branch': self.branch.pk,
            'academic_year': StudentProfile.AcademicYear.SECOND,
            'password': '',  # Leave blank to auto-generate
        }
        resp = self.client.post(reverse('accounts:register_student'), post_data)
        self.assertEqual(resp.status_code, 302)

        student = StudentProfile.objects.filter(prn='PRN2026201').first()
        self.assertIsNotNone(student)

        # Email should have been sent
        self.assertEqual(len(mail.outbox), 1)
        sent_email = mail.outbox[0]
        self.assertEqual(sent_email.to, ['sneha.k@example.com'])
        self.assertIn('PRN2026201', sent_email.body)
        self.assertIn('Sneha Kulkarni', sent_email.body)
        self.assertIn('Second Year', sent_email.body)

    def test_bulk_student_import_creates_different_passwords_and_emails(self):
        """Bulk import generates different passwords for each student and sends credentials emails."""
        csv_buffer = io.StringIO()
        writer = csv.writer(csv_buffer)
        writer.writerow(['prn', 'first_name', 'last_name', 'email', 'phone', 'password'])
        writer.writerow(['PRN2026301', 'Rohan', 'Deshmukh', 'rohan@example.com', '9811111111', ''])
        writer.writerow(['PRN2026302', 'Pooja', 'Shinde', 'pooja@example.com', '9822222222', ''])
        writer.writerow(['PRN2026303', 'Amit', 'Joshi', 'amit@example.com', '9833333333', ''])

        uploaded = SimpleUploadedFile(
            'students.csv',
            csv_buffer.getvalue().encode('utf-8'),
            content_type='text/csv',
        )

        # 1. Preview
        preview_resp = self.client.post(reverse('accounts:bulk_student_import'), {
            'branch': self.branch.pk,
            'academic_year': StudentProfile.AcademicYear.THIRD,
            'default_password': '',  # blank to auto-generate unique passwords
            'file': uploaded,
        })
        self.assertEqual(preview_resp.status_code, 200)

        preview = self.client.session.get('student_bulk_import_preview')
        self.assertIsNotNone(preview)
        token = preview['token']

        # 2. Confirm import
        confirm_resp = self.client.post(reverse('accounts:bulk_student_import'), {
            'action': 'confirm',
            'token': token,
        })
        self.assertEqual(confirm_resp.status_code, 302)

        # Check all 3 students created
        students = list(StudentProfile.objects.filter(prn__in=['PRN2026301', 'PRN2026302', 'PRN2026303']).order_by('prn'))
        self.assertEqual(len(students), 3)

        # Check emails sent to all 3 students
        self.assertEqual(len(mail.outbox), 3)

        recipients = [m.to[0] for m in mail.outbox]
        self.assertIn('rohan@example.com', recipients)
        self.assertIn('pooja@example.com', recipients)
        self.assertIn('amit@example.com', recipients)

        # Check each student received their specific PRN
        for m in mail.outbox:
            if m.to[0] == 'rohan@example.com':
                self.assertIn('PRN2026301', m.body)
            elif m.to[0] == 'pooja@example.com':
                self.assertIn('PRN2026302', m.body)
            elif m.to[0] == 'amit@example.com':
                self.assertIn('PRN2026303', m.body)

        # Check that the passwords sent to the 3 students are different
        def extract_password(body):
            for line in body.splitlines():
                if 'Temporary Password:' in line:
                    return line.split('Temporary Password:')[1].strip()
            return None

        pwds = [extract_password(m.body) for m in mail.outbox]
        self.assertTrue(all(p is not None for p in pwds))
        # Ensure all passwords are unique!
        self.assertEqual(len(set(pwds)), 3)
