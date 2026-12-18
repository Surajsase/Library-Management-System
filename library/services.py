from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import Book, BookCopy, LibrarySettings, Reservation


def process_reservation_queue(book, notify_reservation):
    """Expire elapsed pickup holds and notify students for available copies."""
    expired_count = 0
    promoted_count = 0
    with transaction.atomic():
        book = Book.objects.select_for_update().get(pk=book.pk)
        hold_days = max(1, int(LibrarySettings.get(
            'reservation_hold_days', settings.RESERVATION_HOLD_DAYS
        )))
        expiry_before = timezone.now() - timedelta(days=hold_days)
        expired_count = Reservation.objects.filter(
            book=book,
            status=Reservation.Status.AVAILABLE,
            notified_date__lt=expiry_before,
        ).update(status=Reservation.Status.EXPIRED)

        available_copies = BookCopy.objects.filter(
            book=book, is_active=True, status=BookCopy.Status.AVAILABLE
        ).count()
        available_holds = Reservation.objects.filter(
            book=book, status=Reservation.Status.AVAILABLE
        ).count()
        slots = max(0, available_copies - available_holds)
        while slots:
            reservation = Reservation.objects.select_for_update().filter(
                book=book, status=Reservation.Status.PENDING
            ).order_by('reserved_date', 'pk').first()
            if not reservation:
                break
            reservation.status = Reservation.Status.AVAILABLE
            reservation.notified_date = timezone.now()
            reservation.save(update_fields=['status', 'notified_date'])
            transaction.on_commit(
                lambda reservation_id=reservation.pk: notify_reservation(
                    Reservation.objects.select_related('student__user', 'book').get(pk=reservation_id)
                )
            )
            slots -= 1
            promoted_count += 1

    return expired_count, promoted_count
