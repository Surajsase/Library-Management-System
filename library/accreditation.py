from datetime import datetime, time, timedelta

from django.db.models import Count, Q, Sum
from django.utils import timezone

from .models import (
    AccreditationReport,
    Book,
    BookCopy,
    CopyTransfer,
    CopyWithdrawal,
    Fine,
    InventoryAudit,
    Loan,
    Reservation,
)


def _period_queryset(queryset, field_name, period_start, period_end):
    start = timezone.make_aware(
        datetime.combine(period_start, time.min),
        timezone.get_current_timezone(),
    )
    end = timezone.make_aware(
        datetime.combine(period_end + timedelta(days=1), time.min),
        timezone.get_current_timezone(),
    )
    return queryset.filter(**{
        f'{field_name}__gte': start,
        f'{field_name}__lt': end,
    })


def build_accreditation_snapshot(branch, period_start, period_end):
    """Capture traceable library metrics for the selected period."""
    all_copies = BookCopy.objects.all()
    if branch:
        all_copies = all_copies.filter(branch=branch)
    copies = all_copies.filter(is_active=True)

    active_titles = Book.objects.filter(
        is_archived=False,
        copies__is_active=True,
    )
    if branch:
        active_titles = active_titles.filter(copies__branch=branch)
    active_titles = active_titles.distinct()

    scoped_loans = Loan.objects.all()
    scoped_reservations = Reservation.objects.all()
    scoped_audits = InventoryAudit.objects.all()
    scoped_withdrawals = CopyWithdrawal.objects.all()
    scoped_fines = Fine.objects.all()
    outgoing_transfers = CopyTransfer.objects.filter(
        status=CopyTransfer.Status.RECEIVED
    )
    incoming_transfers = outgoing_transfers
    if branch:
        scoped_loans = scoped_loans.filter(book_copy__branch=branch)
        scoped_reservations = scoped_reservations.filter(
            book__copies__branch=branch
        ).distinct()
        scoped_audits = scoped_audits.filter(branch=branch)
        scoped_withdrawals = scoped_withdrawals.filter(
            book_copy__branch=branch
        )
        scoped_fines = scoped_fines.filter(
            loan__book_copy__branch=branch
        )
        outgoing_transfers = outgoing_transfers.filter(source_branch=branch)
        incoming_transfers = incoming_transfers.filter(destination_branch=branch)
    status_counts = copies.aggregate(
        available=Count('pk', filter=Q(status=BookCopy.Status.AVAILABLE)),
        issued=Count('pk', filter=Q(status=BookCopy.Status.ISSUED)),
        damaged=Count('pk', filter=Q(status=BookCopy.Status.DAMAGED)),
        lost=Count('pk', filter=Q(status=BookCopy.Status.LOST)),
        maintenance=Count('pk', filter=Q(status=BookCopy.Status.MAINTENANCE)),
    )
    metrics = [
        {
            'label': 'Active titles',
            'value': active_titles.count(),
            'source': 'Non-archived book titles with at least one copy in scope.',
        },
        {
            'label': 'Active physical copies',
            'value': copies.count(),
            'source': 'Active BookCopy records in scope at snapshot generation.',
        },
        {
            'label': 'Available copies',
            'value': status_counts['available'],
            'source': 'Active copies with available status at snapshot generation.',
        },
        {
            'label': 'Issued copies',
            'value': status_counts['issued'],
            'source': 'Active copies with issued status at snapshot generation.',
        },
        {
            'label': 'Damaged copies',
            'value': status_counts['damaged'],
            'source': 'Active copies with damaged status at snapshot generation.',
        },
        {
            'label': 'Lost copies',
            'value': status_counts['lost'],
            'source': 'Active copies with lost status at snapshot generation.',
        },
        {
            'label': 'Copies under maintenance',
            'value': status_counts['maintenance'],
            'source': 'Active copies with maintenance status at snapshot generation.',
        },
        {
            'label': 'Copies added in period',
            'value': _period_queryset(
                all_copies, 'created_at', period_start, period_end
            ).count(),
            'source': 'Physical copy records created within the selected dates, including copies later made inactive.',
        },
        {
            'label': 'Loans issued in period',
            'value': _period_queryset(
                scoped_loans, 'issue_date', period_start, period_end
            ).count(),
            'source': 'Loan issue dates within the selected dates, scoped by the copy branch at snapshot generation.',
        },
        {
            'label': 'Loans returned in period',
            'value': _period_queryset(
                scoped_loans.exclude(return_date__isnull=True),
                'return_date',
                period_start,
                period_end,
            ).count(),
            'source': 'Loan return dates within the selected dates, scoped by the copy branch at snapshot generation.',
        },
        {
            'label': 'Unique borrowers in period',
            'value': _period_queryset(
                scoped_loans, 'issue_date', period_start, period_end
            ).values('student_id').distinct().count(),
            'source': 'Distinct students with an issued loan in the period, scoped by copy branch at snapshot generation.',
        },
        {
            'label': 'Reservations placed in period',
            'value': _period_queryset(
                scoped_reservations, 'reserved_date', period_start, period_end
            ).count(),
            'source': 'Reservation creation dates for titles with copies at the branch when the snapshot was generated.',
        },
        {
            'label': 'Stock audits completed in period',
            'value': _period_queryset(
                scoped_audits.exclude(completed_at__isnull=True),
                'completed_at',
                period_start,
                period_end,
            ).count(),
            'source': 'Inventory audits whose completion date falls within the period.',
        },
        {
            'label': 'Copies withdrawn in period',
            'value': scoped_withdrawals.filter(
                withdrawal_date__gte=period_start,
                withdrawal_date__lte=period_end,
            ).count(),
            'source': 'LCR withdrawal records dated within the selected dates.',
        },
        {
            'label': 'Fines collected in period',
            'value': str(_period_queryset(
                scoped_fines.filter(is_paid=True).exclude(paid_date__isnull=True),
                'paid_date',
                period_start,
                period_end,
            ).aggregate(total=Sum('amount'))['total'] or 0),
            'source': 'Paid fine amounts whose payment dates fall within the period.',
        },
        {
            'label': 'Completed transfers out in period',
            'value': _period_queryset(
                outgoing_transfers.exclude(received_at__isnull=True),
                'received_at',
                period_start,
                period_end,
            ).count(),
            'source': 'Received transfers originating from the selected branch.',
        },
        {
            'label': 'Completed transfers in period',
            'value': _period_queryset(
                incoming_transfers.exclude(received_at__isnull=True),
                'received_at',
                period_start,
                period_end,
            ).count(),
            'source': 'Received transfers delivered to the selected branch.',
        },
    ]

    category_distribution = list(
        copies.values('book__category')
        .annotate(copy_count=Count('pk'))
        .order_by('book__category')
    )
    for row in category_distribution:
        row['category'] = row.pop('book__category') or 'Uncategorized'
    return {
        'metrics': metrics,
        'category_distribution': category_distribution,
    }


def report_scope_for_user(user):
    reports = AccreditationReport.objects.select_related(
        'branch', 'created_by', 'reviewed_by'
    )
    if user.is_admin:
        return reports
    return reports.filter(branch__in=user.managed_branches.all())
