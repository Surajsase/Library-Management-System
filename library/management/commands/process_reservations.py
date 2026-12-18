from django.core.management.base import BaseCommand

from library.models import Book, Reservation
from library.services import process_reservation_queue
from library.views import _send_reservation_email


class Command(BaseCommand):
    help = 'Expire overdue pickup holds and notify the next students in each reservation queue.'

    def handle(self, *args, **options):
        book_ids = Reservation.objects.filter(
            status__in=[Reservation.Status.PENDING, Reservation.Status.AVAILABLE]
        ).values_list('book_id', flat=True).distinct()

        expired_count = 0
        promoted_count = 0
        for book in Book.objects.filter(pk__in=book_ids).iterator():
            expired, promoted = process_reservation_queue(book, _send_reservation_email)
            expired_count += expired
            promoted_count += promoted

        self.stdout.write(self.style.SUCCESS(
            f'Reservation queues processed. Expired holds: {expired_count}, '
            f'new pickup notifications: {promoted_count}.'
        ))
