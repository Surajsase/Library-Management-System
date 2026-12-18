from datetime import timedelta
from django.test import TestCase, Client
from django.urls import reverse
from django.utils import timezone
from django.core import mail

from accounts.models import User, StudentProfile, Branch, PasswordResetOTP, AuditLog
from library.models import EmailNotificationLog


class PasswordResetOTPTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.branch = Branch.objects.create(name='Computer Science and Engineering', code='603624210')
        self.student_user = User.objects.create_user(
            username='2023BTECS00045',
            email='student.test@gcoek.ac.in',
            password='InitialPassword@123',
            first_name='Aditya',
            last_name='Patil',
            role=User.Role.STUDENT,
        )
        self.student_profile = StudentProfile.objects.create(
            user=self.student_user,
            prn='2023BTECS00045',
            branch=self.branch,
            academic_year=StudentProfile.AcademicYear.THIRD,
            email='student.test@gcoek.ac.in',
        )

    def test_login_page_has_forgot_password_link(self):
        """Login page displays the Forgot Password link pointing to request URL."""
        response = self.client.get(reverse('accounts:login'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse('accounts:password_reset_request'))
        self.assertContains(response, 'Forgot Password?')

    def test_request_reset_with_valid_prn(self):
        """Requesting password reset with valid PRN dispatches 6-digit OTP and redirects."""
        response = self.client.post(reverse('accounts:password_reset_request'), {
            'identifier': '2023BTECS00045',
        }, follow=True)

        self.assertRedirects(response, reverse('accounts:password_reset_verify'))
        self.assertTrue(PasswordResetOTP.objects.filter(user=self.student_user, is_used=False).exists())

        otp = PasswordResetOTP.objects.get(user=self.student_user, is_used=False)
        self.assertEqual(len(otp.otp_code), 6)
        self.assertTrue(otp.otp_code.isdigit())

        # Check mail was sent
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(otp.otp_code, mail.outbox[0].body)
        self.assertIn('student.test@gcoek.ac.in', mail.outbox[0].to)

        # Check notification log
        log = EmailNotificationLog.objects.filter(recipient_email='student.test@gcoek.ac.in').first()
        self.assertIsNotNone(log)
        self.assertEqual(log.notification_type, EmailNotificationLog.NotificationType.PASSWORD_RESET)

    def test_request_reset_with_valid_email(self):
        """Requesting password reset with student registered email works identically."""
        response = self.client.post(reverse('accounts:password_reset_request'), {
            'identifier': 'student.test@gcoek.ac.in',
        })
        self.assertRedirects(response, reverse('accounts:password_reset_verify'))
        self.assertTrue(PasswordResetOTP.objects.filter(user=self.student_user).exists())

    def test_request_reset_with_invalid_identifier(self):
        """Requesting reset with non-existent PRN shows error and generates no OTP."""
        response = self.client.post(reverse('accounts:password_reset_request'), {
            'identifier': 'INVALID_PRN_99999',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'No active library account found matching that PRN or Email')
        self.assertEqual(PasswordResetOTP.objects.count(), 0)

    def test_verify_with_correct_otp_resets_password(self):
        """Entering correct OTP updates user password and marks OTP used."""
        otp = PasswordResetOTP.objects.create(
            user=self.student_user,
            otp_code='654321',
            expires_at=timezone.now() + timedelta(minutes=15),
        )
        session = self.client.session
        session['pwd_reset_user_id'] = self.student_user.pk
        session['pwd_reset_email'] = 's***t@gcoek.ac.in'
        session.save()

        response = self.client.post(reverse('accounts:password_reset_verify'), {
            'otp': '654321',
            'new_password': 'BrandNewPassword@2026',
            'confirm_password': 'BrandNewPassword@2026',
        })

        self.assertRedirects(response, reverse('accounts:login'))
        otp.refresh_from_db()
        self.assertTrue(otp.is_used)

        # Verify new password allows login
        login_success = self.client.login(username='2023BTECS00045', password='BrandNewPassword@2026')
        self.assertTrue(login_success)

        # Verify audit log was recorded
        audit = AuditLog.objects.filter(user=self.student_user, action=AuditLog.ActionType.UPDATE).first()
        self.assertIsNotNone(audit)
        self.assertIn('Password reset successfully via 6-digit email OTP', audit.description)

    def test_verify_with_incorrect_otp(self):
        """Entering wrong OTP increments attempt counter and rejects change."""
        otp = PasswordResetOTP.objects.create(
            user=self.student_user,
            otp_code='112233',
            expires_at=timezone.now() + timedelta(minutes=15),
        )
        session = self.client.session
        session['pwd_reset_user_id'] = self.student_user.pk
        session.save()

        response = self.client.post(reverse('accounts:password_reset_verify'), {
            'otp': '999999',
            'new_password': 'BrandNewPassword@2026',
            'confirm_password': 'BrandNewPassword@2026',
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Invalid verification code')
        otp.refresh_from_db()
        self.assertEqual(otp.attempts, 1)
        self.assertFalse(otp.is_used)

    def test_expired_otp_is_rejected(self):
        """Expired OTP cannot be used to reset password."""
        PasswordResetOTP.objects.create(
            user=self.student_user,
            otp_code='112233',
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        session = self.client.session
        session['pwd_reset_user_id'] = self.student_user.pk
        session.save()

        response = self.client.post(reverse('accounts:password_reset_verify'), {
            'otp': '112233',
            'new_password': 'BrandNewPassword@2026',
            'confirm_password': 'BrandNewPassword@2026',
        })

        self.assertRedirects(response, reverse('accounts:password_reset_request'))

    def test_password_mismatch_validation(self):
        """Mismatched passwords show validation error without consuming OTP."""
        PasswordResetOTP.objects.create(
            user=self.student_user,
            otp_code='112233',
            expires_at=timezone.now() + timedelta(minutes=15),
        )
        session = self.client.session
        session['pwd_reset_user_id'] = self.student_user.pk
        session.save()

        response = self.client.post(reverse('accounts:password_reset_verify'), {
            'otp': '112233',
            'new_password': 'PasswordOne@123',
            'confirm_password': 'PasswordTwo@123',
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Passwords do not match')

    def test_resend_otp_rate_limiting(self):
        """Resend OTP respects 45s cooldown window."""
        PasswordResetOTP.objects.create(
            user=self.student_user,
            otp_code='112233',
            expires_at=timezone.now() + timedelta(minutes=15),
        )
        session = self.client.session
        session['pwd_reset_user_id'] = self.student_user.pk
        session.save()

        # Immediate resend should trigger warning
        response = self.client.get(reverse('accounts:password_reset_resend'))
        self.assertRedirects(response, reverse('accounts:password_reset_verify'))
        self.assertEqual(PasswordResetOTP.objects.count(), 1)
