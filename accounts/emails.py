"""
Email notifications for student accounts and circulation.
Government College of Engineering, Kolhapur Library Management System.
"""

import secrets
import string
from django.conf import settings
from django.core.mail import send_mail
from django.urls import reverse
from library.models import EmailNotificationLog


def generate_unique_student_password(prn=None):
    """
    Generate a secure, unique, human-readable temporary password for a student.
    Format: Gcoe@<5-digit-random-number> (e.g. Gcoe@74921)
    Meets all college password policies (min 8 chars, uppercase, lowercase, numbers, symbol).
    """
    random_digits = secrets.randbelow(90000) + 10000  # 10000 to 99999
    # Add a random capital letter suffix for extra entropy
    random_letter = secrets.choice(string.ascii_uppercase)
    return f"Gcoe@{random_digits}{random_letter}"


def send_student_welcome_email(student_profile, raw_password, request=None):
    """
    Send a welcome email with login credentials (PRN as username and unique password)
    to a newly registered student. Logs status in EmailNotificationLog.
    """
    if not student_profile or not student_profile.email:
        return False

    recipient_email = student_profile.email.strip()
    student_name = student_profile.user.get_full_name() or student_profile.user.username
    branch_name = student_profile.branch.name if student_profile.branch else 'General'
    year_display = student_profile.get_academic_year_display()

    # Determine login URL:
    # 1. Production SITE_URL from settings/.env (e.g. https://library.gcoek.ac.in)
    # 2. Dynamic request domain from the active browser session
    # 3. Localhost fallback
    login_path = reverse('accounts:login')
    site_url = getattr(settings, 'SITE_URL', '').strip().rstrip('/')
    if site_url and not site_url.startswith('http://127.0.0.1') and not site_url.startswith('http://localhost'):
        login_url = f"{site_url}{login_path}"
    elif request:
        try:
            login_url = request.build_absolute_uri(login_path)
        except Exception:
            login_url = f"{site_url or 'http://127.0.0.1:8000'}{login_path}"
    else:
        login_url = f"{site_url or 'http://127.0.0.1:8000'}{login_path}"

    subject = f"Welcome to Central Library, GCOE Kolhapur — Your Library Credentials"

    body = (
        f"Dear {student_name},\n\n"
        f"Welcome to Government College of Engineering, Kolhapur Central Library!\n"
        f"Your digital student library account has been created successfully.\n\n"
        f"YOUR LOGIN CREDENTIALS:\n"
        f"--------------------------------------------------\n"
        f"Library Portal:     {login_url}\n"
        f"Username (PRN):     {student_profile.prn}\n"
        f"Temporary Password: {raw_password}\n"
        f"Branch:             {branch_name}\n"
        f"Academic Year:      {year_display}\n"
        f"--------------------------------------------------\n\n"
        f"HOW TO GET STARTED:\n"
        f"1. Open the library portal link above and log in using your PRN and temporary password.\n"
        f"2. Change your temporary password from your profile settings for security.\n"
        f"3. Click 'My Library Card' in the menu to view and download your Digital Student Library Card.\n"
        f"4. Your card features an auto-generated QR code encoding your PRN. You can present this QR code "
        f"on your mobile screen at the library circulation desk to issue and return books instantly without manual paperwork.\n\n"
        f"If you did not request this account or have questions, please visit the Central Library circulation desk.\n\n"
        f"Warm regards,\n"
        f"Central & Departmental Library\n"
        f"Government College of Engineering, Kolhapur\n"
    )

    dedup_key = f"welcome_student_{student_profile.pk}"

    try:
        send_mail(
            subject=subject,
            message=body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[recipient_email],
            fail_silently=False,
        )

        EmailNotificationLog.objects.update_or_create(
            dedup_key=dedup_key,
            defaults={
                'recipient_email': recipient_email,
                'notification_type': EmailNotificationLog.NotificationType.WELCOME,
                'subject': subject,
                'body': body,
                'sent_successfully': True,
                'error_message': '',
            },
        )
        return True
    except Exception as exc:
        EmailNotificationLog.objects.update_or_create(
            dedup_key=dedup_key,
            defaults={
                'recipient_email': recipient_email,
                'notification_type': EmailNotificationLog.NotificationType.WELCOME,
                'subject': subject,
                'body': body,
                'sent_successfully': False,
                'error_message': str(exc),
            },
        )
        return False


def mask_email(email):
    """Mask email for privacy display, e.g. student.name@gmail.com -> s***e@gmail.com"""
    if not email or '@' not in email:
        return email or ''
    local, domain = email.split('@', 1)
    if len(local) <= 2:
        masked_local = local[0] + '*'
    else:
        masked_local = local[0] + '*' * (len(local) - 2) + local[-1]
    return f"{masked_local}@{domain}"


def send_password_reset_otp_email(user, otp_code, student_profile=None, request=None):
    """
    Send a 6-digit OTP code to the student/user's registered email for password reset.
    Logs status in EmailNotificationLog.
    """
    recipient_email = None
    if student_profile and student_profile.email:
        recipient_email = student_profile.email.strip()
    elif user.email:
        recipient_email = user.email.strip()

    if not recipient_email:
        return False

    user_name = user.get_full_name() or user.username
    prn_display = student_profile.prn if student_profile else user.username

    subject = f"GCOE Kolhapur Central Library — Password Reset Code: {otp_code}"

    body = (
        f"Dear {user_name},\n\n"
        f"We received a request to reset the password for your Government College of Engineering, Kolhapur "
        f"Central Library account (PRN / Username: {prn_display}).\n\n"
        f"YOUR 6-DIGIT VERIFICATION CODE (OTP):\n"
        f"==================================================\n"
        f"                  {otp_code}\n"
        f"==================================================\n\n"
        f"IMPORTANT SECURITY GUIDELINES:\n"
        f"• This OTP is valid for 15 minutes only.\n"
        f"• Do NOT share this OTP with anyone, including college staff.\n"
        f"• After resetting your password, you can immediately log into the library portal.\n"
        f"• If you did not request this password reset, please ignore this email or notify the Central Library desk immediately.\n\n"
        f"Warm regards,\n"
        f"Central & Departmental Library\n"
        f"Government College of Engineering, Kolhapur\n"
        f"Vidyanagar, Kolhapur, Maharashtra - 416004 | Email: library@gcoek.ac.in\n"
    )

    try:
        send_mail(
            subject=subject,
            message=body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[recipient_email],
            fail_silently=False,
        )

        EmailNotificationLog.objects.create(
            recipient_email=recipient_email,
            notification_type=EmailNotificationLog.NotificationType.PASSWORD_RESET,
            subject=subject,
            body=body,
            sent_successfully=True,
            error_message='',
        )
        return True
    except Exception as exc:
        EmailNotificationLog.objects.create(
            recipient_email=recipient_email,
            notification_type=EmailNotificationLog.NotificationType.PASSWORD_RESET,
            subject=subject,
            body=body,
            sent_successfully=False,
            error_message=str(exc),
        )
        return False
