from collections import defaultdict
from datetime import datetime, time, timedelta
import math

from django.conf import settings
from django.db.models import Count
from django.utils import timezone

from .models import (
    Book,
    BookCopy,
    CopyTransfer,
    LibrarySettings,
    Loan,
    Reservation,
)


HISTORY_WEEKS = 12
FORECAST_WEEKS = 4
MINIMUM_ACTIVE_WEEKS = 4


def build_branch_demand_forecast(branch, as_of=None):
    """Estimate near-term title demand from completed weeks of branch loans."""
    as_of = as_of or timezone.localdate()
    forecast_week_start = as_of - timedelta(days=as_of.weekday())
    history_start = forecast_week_start - timedelta(weeks=HISTORY_WEEKS)
    current_timezone = timezone.get_current_timezone()
    history_start_at = timezone.make_aware(
        datetime.combine(history_start, time.min),
        current_timezone,
    )
    forecast_week_start_at = timezone.make_aware(
        datetime.combine(forecast_week_start, time.min),
        current_timezone,
    )

    loan_history = defaultdict(lambda: {'loans': 0, 'weeks': set()})
    historical_loans = Loan.objects.filter(
        book_copy__branch=branch,
        issue_date__gte=history_start_at,
        issue_date__lt=forecast_week_start_at,
    ).values_list('book_copy__book_id', 'issue_date')
    for book_id, issue_date in historical_loans.iterator(chunk_size=2000):
        issue_day = timezone.localtime(issue_date).date()
        week_start = issue_day - timedelta(days=issue_day.weekday())
        loan_history[book_id]['loans'] += 1
        loan_history[book_id]['weeks'].add(week_start)

    copy_counts = defaultdict(lambda: defaultdict(int))
    for row in BookCopy.objects.filter(
        branch=branch,
        is_active=True,
    ).values('book_id', 'status').annotate(count=Count('pk')):
        copy_counts[row['book_id']][row['status']] = row['count']

    incoming_transfers = {
        row['book_copy__book_id']: row['count']
        for row in CopyTransfer.objects.filter(
            destination_branch=branch,
            status=CopyTransfer.Status.IN_TRANSIT,
        ).values('book_copy__book_id').annotate(count=Count('pk'))
    }

    book_ids = set(copy_counts) | set(incoming_transfers)
    books = Book.objects.filter(
        pk__in=book_ids,
        is_archived=False,
    ).order_by('title')
    reservations = {
        row['book_id']: row['count']
        for row in Reservation.objects.filter(
            book_id__in=book_ids,
            status__in=[Reservation.Status.PENDING, Reservation.Status.AVAILABLE],
        ).values('book_id').annotate(count=Count('pk'))
    }

    loan_period_days = max(
        1,
        int(LibrarySettings.get('loan_period_days', settings.LOAN_PERIOD_DAYS)),
    )
    forecasts = []
    for book in books:
        history = loan_history[book.pk]
        issue_count = history['loans']
        active_weeks = len(history['weeks'])
        weekly_average = issue_count / HISTORY_WEEKS
        projected_issues = weekly_average * FORECAST_WEEKS
        concurrent_demand = weekly_average * loan_period_days / 7

        if active_weeks >= 8 and issue_count >= 12:
            confidence = 'high'
            confidence_label = 'Higher'
        elif active_weeks >= MINIMUM_ACTIVE_WEEKS and issue_count >= MINIMUM_ACTIVE_WEEKS:
            confidence = 'moderate'
            confidence_label = 'Moderate'
        else:
            confidence = 'low'
            confidence_label = 'Low'

        counts = copy_counts[book.pk]
        available = counts[BookCopy.Status.AVAILABLE]
        issued = counts[BookCopy.Status.ISSUED]
        reserved_copies = counts[BookCopy.Status.RESERVED]
        usable_stock = available + issued + reserved_copies
        incoming = incoming_transfers.get(book.pk, 0)
        total_supply = usable_stock + incoming
        active_reservations = reservations.get(book.pk, 0)

        if active_weeks < MINIMUM_ACTIVE_WEEKS or issue_count < MINIMUM_ACTIVE_WEEKS:
            risk = 'insufficient'
            action = 'Collect more circulation history before making a stock decision.'
        elif concurrent_demand > total_supply:
            risk = 'shortage'
            shortfall = math.ceil(concurrent_demand - total_supply)
            action = (
                f'Review a transfer or purchase; estimated concurrent demand exceeds '
                f'usable stock by about {shortfall} copy/copies.'
            )
        elif (
            confidence != 'low'
            and issue_count >= MINIMUM_ACTIVE_WEEKS
            and available >= max(2, math.ceil(concurrent_demand * 2))
            and active_reservations == 0
        ):
            risk = 'surplus'
            action = 'Potential surplus: review branch demand before transferring a copy.'
        else:
            risk = 'monitor'
            action = 'Current stock appears in line with recent demand; continue monitoring.'

        forecasts.append({
            'book': book,
            'issue_count': issue_count,
            'active_weeks': active_weeks,
            'weekly_average': round(weekly_average, 1),
            'projected_issues': round(projected_issues, 1),
            'concurrent_demand': round(concurrent_demand, 1),
            'available': available,
            'issued': issued,
            'reserved_copies': reserved_copies,
            'usable_stock': usable_stock,
            'incoming': incoming,
            'active_reservations': active_reservations,
            'confidence': confidence,
            'confidence_label': confidence_label,
            'risk': risk,
            'action': action,
        })

    risk_order = {'shortage': 0, 'surplus': 1, 'insufficient': 2, 'monitor': 3}
    forecasts.sort(
        key=lambda item: (
            risk_order[item['risk']],
            -item['projected_issues'],
            item['book'].title.casefold(),
        )
    )
    return {
        'forecasts': forecasts,
        'history_start': history_start,
        'history_end': forecast_week_start - timedelta(days=1),
        'forecast_start': forecast_week_start,
        'forecast_end': forecast_week_start + timedelta(weeks=FORECAST_WEEKS) - timedelta(days=1),
        'history_weeks': HISTORY_WEEKS,
        'forecast_weeks': FORECAST_WEEKS,
        'loan_period_days': loan_period_days,
    }
