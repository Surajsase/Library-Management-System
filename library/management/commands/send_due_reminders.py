r"""
Management command: send_due_reminders

Sends email reminders for:
- Books due in 4 days (due_advance - advance reminder)
- Books due tomorrow (due_reminder)
- Books due today (due_today)
- Overdue books (overdue)

Supports both student loans and staff borrower loans.
Safe to rerun — uses dedup keys to avoid duplicate notifications.

Schedule daily via Windows Task Scheduler:
    schtasks /create /tn "LibraryDueReminders" /tr "E:\Library Management\venv\Scripts\python.exe E:\Library Management\smart_college_library\manage.py send_due_reminders" /sc daily /st 08:00
"""
import logging
from datetime import timedelta
from django.core.management.base import BaseCommand
from django.core.mail import send_mail
from django.conf import settings
from django.utils import timezone

from library.models import Loan, StaffLoan, EmailNotificationLog, LibrarySettings

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = 'Send email reminders for upcoming due (4 days advance, tomorrow, today) and overdue books.'

    def handle(self, *args, **options):
        today = timezone.now().date()
        tomorrow = today + timedelta(days=1)
        advance_days = int(LibrarySettings.get('advance_reminder_days', 4))
        advance_date = today + timedelta(days=advance_days)

        sent = 0
        skipped = 0
        errors = 0

        # 1. Advance reminder (e.g. 4 days before due date)
        due_advance = Loan.objects.filter(
            status=Loan.Status.ISSUED, due_date=advance_date
        ).select_related('student__user', 'book_copy__book')

        for loan in due_advance:
            result = self._send_reminder(loan, 'due_advance', f'Due in {advance_days} Days')
            if result == 'sent':
                sent += 1
            elif result == 'skipped':
                skipped += 1
            else:
                errors += 1

        # 2. Due tomorrow
        due_tomorrow = Loan.objects.filter(
            status=Loan.Status.ISSUED, due_date=tomorrow
        ).select_related('student__user', 'book_copy__book')

        for loan in due_tomorrow:
            result = self._send_reminder(loan, 'due_reminder', 'Due Tomorrow')
            if result == 'sent':
                sent += 1
            elif result == 'skipped':
                skipped += 1
            else:
                errors += 1

        # 3. Due today
        due_today_loans = Loan.objects.filter(
            status=Loan.Status.ISSUED, due_date=today
        ).select_related('student__user', 'book_copy__book')

        for loan in due_today_loans:
            result = self._send_reminder(loan, 'due_today', 'Due Today')
            if result == 'sent':
                sent += 1
            elif result == 'skipped':
                skipped += 1
            else:
                errors += 1

        # 4. Overdue
        overdue_loans = Loan.objects.filter(
            status=Loan.Status.ISSUED, due_date__lt=today
        ).select_related('student__user', 'book_copy__book')

        for loan in overdue_loans:
            result = self._send_reminder(loan, 'overdue', 'Overdue')
            if result == 'sent':
                sent += 1
            elif result == 'skipped':
                skipped += 1
            else:
                errors += 1

        # Staff Loans
        staff_due_advance = StaffLoan.objects.filter(
            status=StaffLoan.Status.ISSUED, due_date=advance_date
        ).select_related('staff_borrower', 'book_copy__book')
        for loan in staff_due_advance:
            result = self._send_staff_reminder(loan, 'due_advance', f'Due in {advance_days} Days')
            if result == 'sent':
                sent += 1
            elif result == 'skipped':
                skipped += 1
            else:
                errors += 1

        staff_due_tomorrow = StaffLoan.objects.filter(
            status=StaffLoan.Status.ISSUED, due_date=tomorrow
        ).select_related('staff_borrower', 'book_copy__book')
        for loan in staff_due_tomorrow:
            result = self._send_staff_reminder(loan, 'due_reminder', 'Due Tomorrow')
            if result == 'sent':
                sent += 1
            elif result == 'skipped':
                skipped += 1
            else:
                errors += 1

        staff_due_today = StaffLoan.objects.filter(
            status=StaffLoan.Status.ISSUED, due_date=today
        ).select_related('staff_borrower', 'book_copy__book')
        for loan in staff_due_today:
            result = self._send_staff_reminder(loan, 'due_today', 'Due Today')
            if result == 'sent':
                sent += 1
            elif result == 'skipped':
                skipped += 1
            else:
                errors += 1

        staff_overdue = StaffLoan.objects.filter(
            status=StaffLoan.Status.ISSUED, due_date__lt=today
        ).select_related('staff_borrower', 'book_copy__book')
        for loan in staff_overdue:
            result = self._send_staff_reminder(loan, 'overdue', 'Overdue')
            if result == 'sent':
                sent += 1
            elif result == 'skipped':
                skipped += 1
            else:
                errors += 1

        self.stdout.write(
            self.style.SUCCESS(
                f'Done. Sent: {sent}, Skipped (already sent): {skipped}, Errors: {errors}'
            )
        )

    def _send_reminder(self, loan, notification_type, label):
        """Send a single reminder for student loan. Returns 'sent', 'skipped', or 'error'."""
        today_str = timezone.now().date().isoformat()
        dedup_key = f'{notification_type}_{loan.pk}_{today_str}'

        if EmailNotificationLog.objects.filter(dedup_key=dedup_key).exists():
            return 'skipped'

        student_name = loan.student.user.get_full_name() or loan.student.user.username
        book_title = loan.book_copy.book.title
        acc_no = loan.book_copy.accession_number
        due_date_str = loan.due_date.strftime('%d-%m-%Y') if hasattr(loan.due_date, 'strftime') else str(loan.due_date)

        subject = f'Library {label}: {book_title}'
        body = (
            f"Dear {student_name},\n\n"
            f"This is a notification about your borrowed library book:\n\n"
            f"Title: {book_title}\n"
            f"Accession No: {acc_no}\n"
            f"Due Date: {due_date_str}\n"
        )

        if notification_type == 'overdue':
            days = (timezone.now().date() - loan.due_date).days
            body += f"\nThis book is OVERDUE by {days} day(s). Please return it immediately to avoid additional fines.\n"
        elif notification_type == 'due_today':
            body += "\nThis book is due TODAY. Please return it to the library or renew online.\n"
        elif notification_type == 'due_reminder':
            body += "\nThis book is due TOMORROW. Please plan to return it or renew your loan.\n"
        elif notification_type == 'due_advance':
            body += f"\nThis is an advance notice that your book is due in 4 days (on {due_date_str}). Please return it or renew your loan before the deadline.\n"

        body += "\nBest regards,\nCollege Library"

        try:
            send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [loan.student.email])
            EmailNotificationLog.objects.create(
                recipient_email=loan.student.email,
                notification_type=notification_type,
                subject=subject, body=body, loan=loan,
                sent_successfully=True, dedup_key=dedup_key,
            )
            logger.info(f'Sent {label} reminder to {loan.student.email} for loan #{loan.pk}')
            return 'sent'
        except Exception as e:
            EmailNotificationLog.objects.create(
                recipient_email=loan.student.email,
                notification_type=notification_type,
                subject=subject, body=body, loan=loan,
                sent_successfully=False, error_message=str(e),
                dedup_key=dedup_key,
            )
            logger.error(f'Failed to send {label} reminder for loan #{loan.pk}: {e}')
            return 'error'

    def _send_staff_reminder(self, loan, notification_type, label):
        """Send a single reminder for staff loan. Returns 'sent', 'skipped', or 'error'."""
        if not loan.staff_borrower.email:
            return 'skipped'

        today_str = timezone.now().date().isoformat()
        dedup_key = f'staff_{notification_type}_{loan.pk}_{today_str}'

        if EmailNotificationLog.objects.filter(dedup_key=dedup_key).exists():
            return 'skipped'

        staff_name = loan.staff_borrower.name
        book_title = loan.book_copy.book.title
        acc_no = loan.book_copy.accession_number
        due_date_str = loan.due_date.strftime('%d-%m-%Y') if hasattr(loan.due_date, 'strftime') else str(loan.due_date)

        subject = f'Library Staff {label}: {book_title}'
        body = (
            f"Dear {staff_name},\n\n"
            f"This is a notification about your borrowed library book:\n\n"
            f"Title: {book_title}\n"
            f"Accession No: {acc_no}\n"
            f"Due Date: {due_date_str}\n"
        )

        if notification_type == 'overdue':
            days = (timezone.now().date() - loan.due_date).days
            body += f"\nThis book is OVERDUE by {days} day(s). Please return or renew it.\n"
        elif notification_type == 'due_today':
            body += "\nThis book is due TODAY. Please return it to the library or request renewal.\n"
        elif notification_type == 'due_reminder':
            body += "\nThis book is due TOMORROW.\n"
        elif notification_type == 'due_advance':
            body += f"\nThis is an advance notice that your book is due in 4 days (on {due_date_str}).\n"

        body += "\nBest regards,\nCollege Library"

        try:
            send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [loan.staff_borrower.email])
            EmailNotificationLog.objects.create(
                recipient_email=loan.staff_borrower.email,
                notification_type=notification_type,
                subject=subject, body=body,
                sent_successfully=True, dedup_key=dedup_key,
            )
            logger.info(f'Sent {label} reminder to {loan.staff_borrower.email} for staff loan #{loan.pk}')
            return 'sent'
        except Exception as e:
            EmailNotificationLog.objects.create(
                recipient_email=loan.staff_borrower.email,
                notification_type=notification_type,
                subject=subject, body=body,
                sent_successfully=False, error_message=str(e),
                dedup_key=dedup_key,
            )
            logger.error(f'Failed to send {label} reminder for staff loan #{loan.pk}: {e}')
            return 'error'
