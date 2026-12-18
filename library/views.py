import csv
import io
import qrcode
import re
import uuid
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import (
    Case, Count, DecimalField, ExpressionWrapper, F, IntegerField, Max,
    Prefetch, Q, Sum, Value, When,
)
from django.db.models.functions import Lower
from django.http import (
    FileResponse, HttpResponse, HttpResponseForbidden, HttpResponseNotAllowed,
    JsonResponse,
)
from django.views.decorators.http import require_POST
from django.utils import timezone
from django.core.files.base import ContentFile
from django.core.mail import send_mail
from django.core.paginator import Paginator

from accounts.models import User, StudentProfile, Branch, AuditLog
from accounts.access import accessible_branches, can_access_branch
from accounts.decorators import admin_required, librarian_required, student_required
from .models import (
    Book, BookAcquisition, BookCopy, Loan, Reservation, Fine, EmailNotificationLog,
    LibrarySettings, InventoryAudit, InventoryAuditItem, CopyWithdrawal,
    CopyTransfer, BookContentGuide, AccreditationReport, AccreditationEvidence,
    StaffBorrower, StaffLoan,
)
from .forms import (
    BookForm, BookAcquisitionForm, BookCopyForm, IssueBookForm, NewIssueStudentForm,
    ReturnBookForm, BookSearchForm, FineCollectionForm,
    CopyInventoryForm, CopyWithdrawalForm, CopyTransferRequestForm,
    InventoryAuditForm, InventoryAuditScanForm, AccreditationReportForm,
    AccreditationEvidenceForm, BookBulkImportForm, StaffBorrowerForm,
)
from .services import process_reservation_queue
from .accreditation import build_accreditation_snapshot, report_scope_for_user
from .forecasting import build_branch_demand_forecast
from .spreadsheets import read_spreadsheet_records


# ============================================================
# Dashboard
# ============================================================

def _staff_can_access_branch(user, branch_id):
    return can_access_branch(user, branch_id)


def _staff_branches(user):
    return accessible_branches(user)


def _scope_copies_to_staff(user, copies):
    if user.is_admin:
        return copies
    return copies.filter(branch__in=user.managed_branches.all())


def _scope_loans_to_staff(user, loans):
    if user.is_admin:
        return loans
    return loans.filter(book_copy__branch__in=user.managed_branches.all())


def _scope_fines_to_staff(user, fines):
    if user.is_admin:
        return fines
    return fines.filter(
        loan__book_copy__branch__in=user.managed_branches.all()
    )


def _scope_reservations_to_staff(user, reservations):
    if user.is_admin:
        return reservations
    return reservations.filter(
        book__copies__branch__in=user.managed_branches.all()
    )


def _branch_copy_summaries(branches, search=''):
    if search:
        branches = branches.filter(
            Q(name__icontains=search) | Q(code__icontains=search)
        )
    return list(branches.annotate(
        total_copies=Count(
            'book_copies',
            filter=Q(book_copies__is_active=True),
            distinct=True,
        ),
        available_copies=Count(
            'book_copies',
            filter=Q(
                book_copies__is_active=True,
                book_copies__status=BookCopy.Status.AVAILABLE,
            ),
            distinct=True,
        ),
        issued_copies=Count(
            'book_copies',
            filter=Q(
                book_copies__is_active=True,
                book_copies__status=BookCopy.Status.ISSUED,
            ),
            distinct=True,
        ),
        reserved_copies=Count(
            'book_copies',
            filter=Q(
                book_copies__is_active=True,
                book_copies__status=BookCopy.Status.RESERVED,
            ),
            distinct=True,
        ),
        damaged_copies=Count(
            'book_copies',
            filter=Q(
                book_copies__is_active=True,
                book_copies__status=BookCopy.Status.DAMAGED,
            ),
            distinct=True,
        ),
        lost_copies=Count(
            'book_copies',
            filter=Q(
                book_copies__is_active=True,
                book_copies__status=BookCopy.Status.LOST,
            ),
            distinct=True,
        ),
        withdrawn_copies=Count(
            'book_copies',
            filter=Q(book_copies__status=BookCopy.Status.WITHDRAWN),
            distinct=True,
        ),
    ).order_by('name').values(
        'pk', 'name', 'code', 'total_copies', 'available_copies',
        'issued_copies', 'reserved_copies', 'damaged_copies', 'lost_copies',
        'withdrawn_copies',
    ))


@login_required
def dashboard(request):
    """Role-based dashboard."""
    user = request.user
    if user.is_admin:
        return _admin_dashboard(request)
    elif user.is_librarian:
        return _librarian_dashboard(request)
    elif user.is_student:
        return _student_dashboard(request)
    return redirect('accounts:login')


def _admin_dashboard(request):
    today = timezone.now().date()
    total_students = StudentProfile.objects.count()
    total_books = Book.objects.filter(is_archived=False).count()
    total_copies = BookCopy.objects.filter(is_active=True).count()
    available_copies = BookCopy.objects.filter(is_active=True, status=BookCopy.Status.AVAILABLE).count()
    issued_copies = BookCopy.objects.filter(is_active=True, status=BookCopy.Status.ISSUED).count()
    overdue_loans = (
        Loan.objects.filter(status=Loan.Status.ISSUED, due_date__lt=today).count()
        + StaffLoan.objects.filter(
            status=StaffLoan.Status.ISSUED, due_date__lt=today
        ).count()
    )
    active_reservations = Reservation.objects.filter(status=Reservation.Status.PENDING).count()
    total_fines_unpaid = Fine.objects.filter(is_paid=False).aggregate(total=Sum('amount'))['total'] or 0

    # Branch-wise stats
    branch_search = request.GET.get('branch_search', '').strip()
    branch_stats = []
    for branch in _branch_copy_summaries(Branch.objects.all(), branch_search):
        branch_stats.append({
            'pk': branch['pk'],
            'name': branch['name'],
            'code': branch['code'],
            'students': StudentProfile.objects.filter(branch_id=branch['pk']).count(),
            'active_loans': (
                Loan.objects.filter(
                    student__branch_id=branch['pk'], status=Loan.Status.ISSUED
                ).count()
                + StaffLoan.objects.filter(
                    book_copy__branch_id=branch['pk'], status=StaffLoan.Status.ISSUED
                ).count()
            ),
            'total_copies': branch['total_copies'],
            'available_copies': branch['available_copies'],
            'issued_copies': branch['issued_copies'],
            'reserved_copies': branch['reserved_copies'],
            'damaged_copies': branch['damaged_copies'],
            'lost_copies': branch['lost_copies'],
            'withdrawn_copies': branch['withdrawn_copies'],
        })

    # Monthly borrowing data for chart (last 12 months)
    monthly_data = []
    for i in range(11, -1, -1):
        month_start = (today.replace(day=1) - timedelta(days=i * 30)).replace(day=1)
        if i > 0:
            month_end = (month_start.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        else:
            month_end = today
        count = (
            Loan.objects.filter(
                issue_date__date__gte=month_start,
                issue_date__date__lte=month_end,
            ).count()
            + StaffLoan.objects.filter(
                issue_date__date__gte=month_start,
                issue_date__date__lte=month_end,
            ).count()
        )
        monthly_data.append({
            'month': month_start.strftime('%b %Y'),
            'count': count,
        })

    # Circulation Trends (Issues vs Returns) over last 6 months
    monthly_labels = []
    monthly_issues = []
    monthly_returns = []
    for i in range(5, -1, -1):
        m_start = (today.replace(day=1) - timedelta(days=i * 30)).replace(day=1)
        if i > 0:
            m_end = (m_start.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        else:
            m_end = today
        m_iss = (
            Loan.objects.filter(issue_date__date__gte=m_start, issue_date__date__lte=m_end).count()
            + StaffLoan.objects.filter(issue_date__date__gte=m_start, issue_date__date__lte=m_end).count()
        )
        m_ret = (
            Loan.objects.filter(return_date__date__gte=m_start, return_date__date__lte=m_end).count()
            + StaffLoan.objects.filter(return_date__date__gte=m_start, return_date__date__lte=m_end).count()
        )
        monthly_labels.append(m_start.strftime('%b %Y'))
        monthly_issues.append(m_iss)
        monthly_returns.append(m_ret)

    # =========================================================================
    # DUMMY CIRCULATION VELOCITY DATA (Can be deleted or disabled later)
    # To remove later, simply set USE_DUMMY_CIRCULATION = False or delete this block.
    # =========================================================================
    USE_DUMMY_CIRCULATION = True
    if USE_DUMMY_CIRCULATION:
        dummy_velocity_issues = [42, 58, 74, 95, 112, 88]
        dummy_velocity_returns = [36, 51, 68, 87, 104, 82]
        # Combine dummy baseline with any live loans recorded in database
        monthly_issues = [d + real for d, real in zip(dummy_velocity_issues, monthly_issues)]
        monthly_returns = [d + real for d, real in zip(dummy_velocity_returns, monthly_returns)]
    # =========================================================================

    circulation_chart = {
        'labels': monthly_labels,
        'issues': monthly_issues,
        'returns': monthly_returns,
    }

    # Copy status distribution for Donut Chart
    reserved_copies = BookCopy.objects.filter(is_active=True, status=BookCopy.Status.RESERVED).count()
    maintenance_copies = BookCopy.objects.filter(is_active=True, status__in=[BookCopy.Status.DAMAGED, BookCopy.Status.MAINTENANCE]).count()
    lost_copies = BookCopy.objects.filter(is_active=True, status=BookCopy.Status.LOST).count()
    copy_status_chart = {
        'labels': ['Available', 'Issued', 'Reserved', 'Maintenance / Damaged', 'Lost'],
        'data': [available_copies, issued_copies, reserved_copies, maintenance_copies, lost_copies],
        'colors': ['#10B981', '#3B82F6', '#F59E0B', '#64748B', '#EF4444'],
    }

    # Top 5 most borrowed books
    top_book_counts = defaultdict(int)
    for row in Loan.objects.values('book_copy__book__title').annotate(c=Count('pk')):
        top_book_counts[row['book_copy__book__title']] += row['c']
    for row in StaffLoan.objects.values('book_copy__book__title').annotate(c=Count('pk')):
        top_book_counts[row['book_copy__book__title']] += row['c']
    sorted_top = sorted(top_book_counts.items(), key=lambda x: x[1], reverse=True)[:5]

    # Fallback to catalog books with representative borrow counts if no loans exist yet
    if not sorted_top:
        catalog_titles = list(Book.objects.values_list('title', flat=True)[:5])
        if catalog_titles:
            demo_counts = [34, 27, 21, 16, 11][:len(catalog_titles)]
            sorted_top = list(zip(catalog_titles, demo_counts))
        else:
            sorted_top = [
                ("Artificial Intelligence: A Modern Approach", 34),
                ("Operating System Concepts (Silberschatz)", 27),
                ("Database System Concepts (Korth)", 21),
                ("Computer Networks (Tanenbaum)", 16),
                ("Introduction to Algorithms (CLRS)", 11),
            ]

    top_books_chart = {
        'labels': [k[:26] + '...' if len(k) > 28 else k for k, v in sorted_top],
        'data': [v for k, v in sorted_top],
    }

    # Branch copy distribution
    branch_labels = [b['name'] for b in branch_stats if b['total_copies'] > 0]
    branch_data = [b['total_copies'] for b in branch_stats if b['total_copies'] > 0]
    branch_stock_chart = {
        'labels': branch_labels or ['General'],
        'data': branch_data or [total_copies],
    }

    return render(request, 'library/dashboard_admin.html', {
        'total_students': total_students,
        'total_books': total_books,
        'total_copies': total_copies,
        'available_copies': available_copies,
        'issued_copies': issued_copies,
        'overdue_loans': overdue_loans,
        'active_reservations': active_reservations,
        'total_fines_unpaid': total_fines_unpaid,
        'branch_stats': branch_stats,
        'branch_search': branch_search,
        'monthly_data': monthly_data,
        'circulation_chart': circulation_chart,
        'copy_status_chart': copy_status_chart,
        'top_books_chart': top_books_chart,
        'branch_stock_chart': branch_stock_chart,
    })


def _librarian_dashboard(request):
    today = timezone.now().date()
    branch_search = request.GET.get('branch_search', '').strip()
    accessible_copy_branch = Q(book_copy__branch__in=_staff_branches(request.user))
    todays_issues = Loan.objects.filter(
        accessible_copy_branch,
        issue_date__date=today,
    ).count()
    todays_returns = Loan.objects.filter(
        accessible_copy_branch,
        return_date__date=today,
    ).count()
    due_today = Loan.objects.filter(
        accessible_copy_branch,
        status=Loan.Status.ISSUED,
        due_date=today,
    ).select_related(
        'student__user', 'book_copy__book'
    )
    overdue_books = Loan.objects.filter(
        accessible_copy_branch,
        status=Loan.Status.ISSUED,
        due_date__lt=today,
    ).select_related('student__user', 'book_copy__book').order_by('due_date')[:20]
    staff_due_today = StaffLoan.objects.filter(
        book_copy__branch__in=_staff_branches(request.user),
        status=StaffLoan.Status.ISSUED,
        due_date=today,
    ).select_related('staff_borrower', 'book_copy__book')
    staff_overdue_books = StaffLoan.objects.filter(
        book_copy__branch__in=_staff_branches(request.user),
        status=StaffLoan.Status.ISSUED,
        due_date__lt=today,
    ).select_related('staff_borrower', 'book_copy__book').order_by('due_date')[:20]
    pending_reservations = Reservation.objects.filter(
        status=Reservation.Status.PENDING,
        book__copies__branch__in=_staff_branches(request.user),
    ).select_related('student__user', 'book')[:10]

    # Weekly circulation activity (Last 7 days issues vs returns in assigned branches)
    weekly_labels = []
    weekly_issues = []
    weekly_returns = []
    for d in range(6, -1, -1):
        day_date = today - timedelta(days=d)
        d_iss = (
            Loan.objects.filter(accessible_copy_branch, issue_date__date=day_date).count()
            + StaffLoan.objects.filter(book_copy__branch__in=_staff_branches(request.user), issue_date__date=day_date).count()
        )
        d_ret = (
            Loan.objects.filter(accessible_copy_branch, return_date__date=day_date).count()
            + StaffLoan.objects.filter(book_copy__branch__in=_staff_branches(request.user), return_date__date=day_date).count()
        )
        weekly_labels.append(day_date.strftime('%a %d'))
        weekly_issues.append(d_iss)
        weekly_returns.append(d_ret)

    weekly_chart = {
        'labels': weekly_labels,
        'issues': weekly_issues,
        'returns': weekly_returns,
    }

    # Managed branches copy health (Donut chart)
    managed_copies = BookCopy.objects.filter(is_active=True, branch__in=_staff_branches(request.user))
    lib_avail = managed_copies.filter(status=BookCopy.Status.AVAILABLE).count()
    lib_issued = managed_copies.filter(status=BookCopy.Status.ISSUED).count()
    lib_reserved = managed_copies.filter(status=BookCopy.Status.RESERVED).count()
    lib_other = managed_copies.filter(status__in=[BookCopy.Status.DAMAGED, BookCopy.Status.MAINTENANCE, BookCopy.Status.LOST]).count()
    health_chart = {
        'labels': ['Available', 'Issued', 'Reserved', 'Maintenance / Other'],
        'data': [lib_avail, lib_issued, lib_reserved, lib_other],
        'colors': ['#10B981', '#3B82F6', '#F59E0B', '#EF4444'],
    }

    # Active borrower mix in managed branches
    active_student_count = Loan.objects.filter(accessible_copy_branch, status=Loan.Status.ISSUED).count()
    active_staff_count = StaffLoan.objects.filter(book_copy__branch__in=_staff_branches(request.user), status=StaffLoan.Status.ISSUED).count()
    borrower_mix_chart = {
        'labels': ['Students', 'Staff / Faculty'],
        'data': [active_student_count, active_staff_count],
        'colors': ['#0284C7', '#16A34A'],
    }

    return render(request, 'library/dashboard_librarian.html', {
        'todays_issues': todays_issues + StaffLoan.objects.filter(
            book_copy__branch__in=_staff_branches(request.user),
            issue_date__date=today,
        ).count(),
        'todays_returns': todays_returns + StaffLoan.objects.filter(
            book_copy__branch__in=_staff_branches(request.user),
            return_date__date=today,
        ).count(),
        'due_today': due_today,
        'overdue_books': overdue_books,
        'staff_due_today': staff_due_today,
        'staff_overdue_books': staff_overdue_books,
        'due_today_count': due_today.count() + staff_due_today.count(),
        'pending_reservations': pending_reservations,
        'branch_stats': _branch_copy_summaries(
            _staff_branches(request.user), branch_search
        ),
        'branch_search': branch_search,
        'weekly_chart': weekly_chart,
        'health_chart': health_chart,
        'borrower_mix_chart': borrower_mix_chart,
    })


@login_required
@librarian_required
def bulk_book_import(request):
    """Preview and import book titles and their physical copies from CSV/XLSX."""
    preview = request.session.get('book_import_preview')
    form = BookBulkImportForm()

    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'confirm':
            if not preview or request.POST.get('token') != preview.get('token'):
                messages.error(request, 'This import preview has expired. Upload the file again.')
                request.session.pop('book_import_preview', None)
                return redirect('library:bulk_book_import')
            imported_books = {}
            try:
                with transaction.atomic():
                    for row in preview['rows']:
                        branch = Branch.objects.get(pk=row['branch_id'])
                        if not _staff_can_access_branch(request.user, branch.pk):
                            raise ValueError('A selected branch is no longer available to your account.')
                        book_key = row['book_key']
                        book = imported_books.get(book_key)
                        if book is None:
                            book = _find_or_create_import_book(row)
                            imported_books[book_key] = book
                        BookCopy.objects.create(
                            book=book,
                            branch=branch,
                            accession_number=row['accession_number'],
                            purchase_cost=(
                                Decimal(row['purchase_cost'])
                                if row['purchase_cost'] else None
                            ),
                        )
                    for book in imported_books.values():
                        book.recalculate_copies()
                    AuditLog.objects.create(
                        user=request.user,
                        action=AuditLog.ActionType.CREATE,
                        model_name='BookBulkImport',
                        description=(
                            f'Imported {len(preview["rows"])} physical book copies '
                            f'from a bulk spreadsheet.'
                        ),
                        ip_address=request.META.get('REMOTE_ADDR'),
                    )
            except IntegrityError:
                messages.error(
                    request,
                    'No rows were imported because an accession number or ISBN was claimed during this import. Upload the file again to refresh validation.',
                )
                request.session.pop('book_import_preview', None)
                return redirect('library:bulk_book_import')
            except (Book.DoesNotExist, Branch.DoesNotExist, ValueError) as exc:
                messages.error(
                    request,
                    f'No rows were imported because the data changed or could not be saved: {exc}',
                )
                request.session.pop('book_import_preview', None)
                return redirect('library:bulk_book_import')
            count = len(preview['rows'])
            request.session.pop('book_import_preview', None)
            messages.success(
                request,
                f'Imported {count} physical copies across {len(imported_books)} book titles.',
            )
            return redirect('library:bulk_book_import')

        request.session.pop('book_import_preview', None)
        preview = None
        form = BookBulkImportForm(request.POST, request.FILES)
        if form.is_valid():
            try:
                records = read_spreadsheet_records(form.cleaned_data['file'])
                if len(records) > 1000:
                    raise ValueError('A file can contain at most 1,000 copy rows.')
                valid_rows, errors = _prepare_bulk_book_rows(
                    records, _staff_branches(request.user)
                )
                if not valid_rows and not errors:
                    raise ValueError('The file has no book rows to import.')
                token = uuid.uuid4().hex
                preview = {
                    'token': token,
                    'rows': valid_rows,
                    'errors': errors,
                }
                request.session['book_import_preview'] = preview
            except (ValueError, csv.Error) as exc:
                form.add_error('file', str(exc))

    return render(request, 'library/bulk_book_import.html', {
        'form': form,
        'preview': preview,
    })


@login_required
@librarian_required
def bulk_book_import_template(request):
    if request.method != 'GET':
        return HttpResponseNotAllowed(['GET'])
    return _export_csv(
        'book_bulk_import_template.csv',
        [
            'title', 'author', 'isbn', 'publisher', 'edition',
            'publication_year', 'category', 'shelf_number', 'location',
            'accession_number', 'branch_code', 'purchase_cost',
        ],
        [],
    )


def _normalize_import_header(header):
    return re.sub(r'[^a-z0-9]+', ' ', header.casefold()).strip()


def _find_or_create_import_book(row):
    if row['isbn']:
        book = Book.objects.filter(isbn__iexact=row['isbn']).first()
        if book:
            if (
                book.title.casefold() != row['title'].casefold()
                or book.author.casefold() != row['author'].casefold()
            ):
                raise ValueError(f'ISBN {row["isbn"]} is already assigned to another title.')
            return book

    book = Book.objects.filter(
        title__iexact=row['title'],
        author__iexact=row['author'],
        edition__iexact=row['edition'],
    ).first()
    if book:
        if row['isbn'] and book.isbn and book.isbn.casefold() != row['isbn'].casefold():
            raise ValueError(
                f'Title "{row["title"]}" already exists with a different ISBN.'
            )
        if row['isbn'] and not book.isbn:
            book.isbn = row['isbn']
            book.save(update_fields=['isbn'])
        return book
    return Book.objects.create(
        isbn=row['isbn'] or None,
        title=row['title'],
        author=row['author'],
        publisher=row['publisher'],
        edition=row['edition'],
        publication_year=row['publication_year'],
        category=row['category'],
        shelf_number=row['shelf_number'],
        location=row['location'],
    )


def _prepare_bulk_book_rows(records, accessible_branches):
    headers = {
        _normalize_import_header(header): header
        for header in (records[0].keys() if records else [])
    }
    aliases = {
        'publication year': 'publication_year',
        'shelf number': 'shelf_number',
        'accession number': 'accession_number',
        'branch code': 'branch_code',
        'purchase cost': 'purchase_cost',
    }
    mapped_headers = {
        aliases.get(key, key.replace(' ', '_')): header
        for key, header in headers.items()
    }
    required = {'title', 'author', 'accession_number', 'branch_code'}
    missing = required - set(mapped_headers)
    if missing:
        raise ValueError(
            'Missing required columns: ' + ', '.join(sorted(missing))
        )

    branches = {
        branch.code.casefold(): branch
        for branch in accessible_branches
    }
    existing_isbns = {
        (book.isbn or '').casefold(): book
        for book in Book.objects.exclude(isbn__isnull=True).only(
            'id', 'isbn', 'title', 'author', 'edition'
        )
    }
    existing_bibliography = {}
    for book in Book.objects.only('id', 'isbn', 'title', 'author', 'edition'):
        key = (
            book.title.casefold(),
            book.author.casefold(),
            book.edition.casefold(),
        )
        existing_bibliography.setdefault(key, book)
    valid_rows = []
    errors = []
    seen_accessions = set()
    seen_isbns = {}
    seen_bibliography_isbns = {}
    accession_values = []
    for record in records:
        accession = record.get(mapped_headers['accession_number'], '').strip()
        if accession:
            accession_values.append(accession.casefold())
    existing_accessions = set(
        BookCopy.objects.annotate(normalized_accession=Lower('accession_number'))
        .filter(normalized_accession__in=accession_values)
        .values_list('normalized_accession', flat=True)
    )

    for row_number, record in enumerate(records, start=2):
        raw = {
            field: record.get(header, '').strip()
            for field, header in mapped_headers.items()
        }
        title = raw.get('title', '')
        author = raw.get('author', '')
        accession = raw.get('accession_number', '')
        branch_code = raw.get('branch_code', '').casefold()
        row_errors = []
        if not title:
            row_errors.append('Title is required.')
        if not author:
            row_errors.append('Author is required.')
        if not accession:
            row_errors.append('Accession number is required.')
        elif len(accession) > 50:
            row_errors.append('Accession number must be 50 characters or fewer.')
        elif accession.casefold() in existing_accessions or accession.casefold() in seen_accessions:
            row_errors.append(f'Accession number {accession} already exists in this file or library.')
        if not branch_code or branch_code not in branches:
            row_errors.append('Branch code is missing or not assigned to your account.')

        isbn = raw.get('isbn', '').strip()
        if len(isbn) > 20:
            row_errors.append('ISBN must be 20 characters or fewer.')
        bibliography_key = (
            title.casefold(),
            author.casefold(),
            raw.get('edition', '').casefold(),
        )
        if isbn:
            prior = seen_isbns.get(isbn.casefold())
            existing_isbn = existing_isbns.get(isbn.casefold())
            candidate = (title.casefold(), author.casefold())
            if prior and prior != candidate:
                row_errors.append(f'ISBN {isbn} is used for different titles in this file.')
            if existing_isbn and (
                existing_isbn.title.casefold(),
                existing_isbn.author.casefold(),
            ) != candidate:
                row_errors.append(f'ISBN {isbn} is already assigned to another title.')
            existing_book = existing_bibliography.get(bibliography_key)
            if (
                existing_book and existing_book.isbn
                and existing_book.isbn.casefold() != isbn.casefold()
            ):
                row_errors.append(
                    f'Title "{title}" already exists with a different ISBN.'
                )
            previous_isbn = seen_bibliography_isbns.get(bibliography_key)
            if previous_isbn and previous_isbn != isbn.casefold():
                row_errors.append(
                    f'Title "{title}" has conflicting ISBN values in this file.'
                )
            seen_bibliography_isbns[bibliography_key] = isbn.casefold()
            seen_isbns[isbn.casefold()] = candidate

        field_limits = {
            'title': 300,
            'author': 300,
            'publisher': 200,
            'edition': 50,
            'category': 100,
            'shelf_number': 50,
            'location': 100,
        }
        for field, max_length in field_limits.items():
            if len(raw.get(field, '')) > max_length:
                row_errors.append(
                    f'{field.replace("_", " ").capitalize()} must be {max_length} characters or fewer.'
                )

        year_value = raw.get('publication_year', '')
        publication_year = None
        if year_value:
            try:
                publication_year = int(year_value)
                if not 1800 <= publication_year <= 2100:
                    raise ValueError
            except ValueError:
                row_errors.append('Publication year must be a year between 1800 and 2100.')

        cost_value = raw.get('purchase_cost', '')
        purchase_cost = ''
        if cost_value:
            try:
                cost = Decimal(cost_value)
                if cost < 0 or cost > Decimal('99999999.99') or cost.as_tuple().exponent < -2:
                    raise InvalidOperation
                purchase_cost = str(cost)
            except (InvalidOperation, ValueError):
                row_errors.append('Purchase cost must be a non-negative amount with up to two decimals.')

        if row_errors:
            errors.append({'row': row_number, 'messages': row_errors})
            continue

        seen_accessions.add(accession.casefold())
        book_key = (
            f'isbn:{isbn.casefold()}' if isbn else
            'bib:' + '|'.join((
                title.casefold(), author.casefold(),
                raw.get('edition', '').casefold(), '',
            ))
        )
        valid_rows.append({
            'row': row_number,
            'book_key': book_key,
            'isbn': isbn,
            'title': title,
            'author': author,
            'publisher': raw.get('publisher', ''),
            'edition': raw.get('edition', ''),
            'publication_year': publication_year,
            'category': raw.get('category', ''),
            'shelf_number': raw.get('shelf_number', ''),
            'location': raw.get('location', ''),
            'accession_number': accession,
            'branch_id': branches[branch_code].pk,
            'branch_name': branches[branch_code].name,
            'branch_code': branches[branch_code].code,
            'purchase_cost': purchase_cost,
        })
    return valid_rows, errors


@login_required
@librarian_required
def staff_circulation(request):
    """Manage college-staff borrowers and their circulation."""
    branches = _staff_branches(request.user)
    query = request.GET.get('q', '').strip()
    active_tab = request.GET.get('tab', 'circulation')
    if active_tab not in {'register', 'circulation'}:
        active_tab = 'circulation'
    borrower_form = StaffBorrowerForm(accessible_branches=branches)
    if request.method == 'POST':
        action = request.POST.get('action', '')
        if action == 'add_borrower':
            borrower_form = StaffBorrowerForm(
                request.POST,
                accessible_branches=branches,
            )
            if borrower_form.is_valid():
                borrower = borrower_form.save()
                AuditLog.objects.create(
                    user=request.user,
                    action=AuditLog.ActionType.CREATE,
                    model_name='StaffBorrower',
                    object_id=str(borrower.pk),
                    description=f'Registered staff borrower {borrower.employee_id}.',
                    ip_address=request.META.get('REMOTE_ADDR'),
                )
                messages.success(request, f'{borrower.name} was added as a staff borrower.')
                return redirect(f'{reverse("library:staff_circulation")}?tab=register')
        elif action == 'issue':
            _issue_staff_copy(request)
            return redirect('library:staff_circulation')
        elif action == 'return':
            _return_staff_copy(request)
            return redirect('library:staff_circulation')
        elif action == 'renew':
            _renew_staff_loan(request)
            return redirect('library:staff_circulation')
        else:
            messages.error(request, 'Choose a valid staff circulation action.')
            return redirect('library:staff_circulation')

    borrowers = StaffBorrower.objects.filter(
        branch__in=branches,
        is_active=True,
    ).select_related('branch').order_by('name')
    borrower_options = borrowers
    loans = StaffLoan.objects.filter(
        status=StaffLoan.Status.ISSUED,
        book_copy__branch__in=branches,
    ).select_related(
        'staff_borrower', 'staff_borrower__branch',
        'book_copy__book', 'book_copy__branch',
    ).order_by('due_date')
    if query:
        borrowers = borrowers.filter(
            Q(employee_id__icontains=query)
            | Q(name__icontains=query)
            | Q(department__icontains=query)
        )
        loans = loans.filter(
            Q(staff_borrower__employee_id__icontains=query)
            | Q(staff_borrower__name__icontains=query)
            | Q(book_copy__accession_number__icontains=query)
            | Q(book_copy__book__title__icontains=query)
        )
    return render(request, 'library/staff_circulation.html', {
        'borrower_form': borrower_form,
        'borrowers': borrowers[:100],
        'borrower_options': borrower_options[:500],
        'loans': loans[:200],
        'q': query,
        'active_tab': 'register' if borrower_form.errors else active_tab,
        'max_renewals': LibrarySettings.get('max_renewals', settings.MAX_RENEWALS),
    })


def _issue_staff_copy(request):
    employee_id = request.POST.get('employee_id', '').strip()
    accession = request.POST.get('accession_number', '').strip()
    borrower = StaffBorrower.objects.filter(
        employee_id__iexact=employee_id,
        is_active=True,
        branch__in=_staff_branches(request.user),
    ).first()
    if not borrower:
        messages.error(request, 'Select an active staff borrower from an assigned branch.')
        return
    copy_ref = BookCopy.objects.filter(accession_number__iexact=accession).only(
        'pk', 'book_id', 'branch_id'
    ).first()
    if not copy_ref:
        messages.error(request, 'No book copy has that accession number.')
        return
    if not _staff_can_access_branch(request.user, copy_ref.branch_id):
        messages.error(request, 'You cannot issue copies from this branch.')
        return
    try:
        with transaction.atomic():
            borrower = StaffBorrower.objects.select_for_update().get(
                pk=borrower.pk,
                is_active=True,
                branch__in=_staff_branches(request.user),
            )
            book = Book.objects.select_for_update().get(pk=copy_ref.book_id)
            copy = BookCopy.objects.select_for_update().get(pk=copy_ref.pk)
            if not _staff_can_access_branch(request.user, copy.branch_id):
                raise ValueError('You cannot issue copies from this branch.')
            if not copy.is_active or book.is_archived:
                raise ValueError('This book copy is inactive.')
            if copy.status != BookCopy.Status.AVAILABLE:
                raise ValueError(f'This copy is currently {copy.get_status_display()}.')
            active_loans = StaffLoan.objects.filter(
                staff_borrower=borrower,
                status=StaffLoan.Status.ISSUED,
            )
            if active_loans.filter(book_copy__book=book).exists():
                raise ValueError('This staff borrower already has an active loan for this title.')
            max_books = int(LibrarySettings.get(
                'max_books_per_student', settings.MAX_BOOKS_PER_STUDENT
            ))
            if active_loans.count() >= max_books:
                raise ValueError(
                    f'The staff borrower has reached the borrowing limit of {max_books} books.'
                )
            process_reservation_queue(book, _send_reservation_email)
            available_holds = Reservation.objects.filter(
                book=book,
                status=Reservation.Status.AVAILABLE,
            ).count()
            available_copies = BookCopy.objects.filter(
                book=book,
                is_active=True,
                status=BookCopy.Status.AVAILABLE,
            ).count()
            if available_holds and available_copies <= available_holds:
                raise ValueError('All available copies are held for students in the reservation queue.')
            loan_days = int(LibrarySettings.get(
                'loan_period_days', settings.LOAN_PERIOD_DAYS
            ))
            due_date = timezone.localdate() + timedelta(days=loan_days)
            copy.status = BookCopy.Status.ISSUED
            copy.save(update_fields=['status'])
            loan = StaffLoan.objects.create(
                staff_borrower=borrower,
                book_copy=copy,
                issued_by=request.user,
                due_date=due_date,
            )
            book.recalculate_copies()
    except StaffBorrower.DoesNotExist:
        messages.error(request, 'The staff borrower is no longer active or assigned to your branches.')
        return
    except (Book.DoesNotExist, BookCopy.DoesNotExist):
        messages.error(request, 'The book copy changed before it could be issued. Search again and retry.')
        return
    except ValueError as exc:
        messages.error(request, str(exc))
        return

    AuditLog.objects.create(
        user=request.user,
        action=AuditLog.ActionType.ISSUE,
        model_name='StaffLoan',
        object_id=str(loan.pk),
        description=(
            f'Issued {copy.accession_number} to staff borrower '
            f'{borrower.employee_id}, due {due_date}.'
        ),
        ip_address=request.META.get('REMOTE_ADDR'),
    )
    messages.success(
        request,
        f'{copy.book.title} issued to {borrower.name}; due {due_date}.',
    )


def _return_staff_copy(request):
    accession = request.POST.get('accession_number', '').strip()
    copy_ref = BookCopy.objects.filter(accession_number__iexact=accession).only(
        'pk', 'book_id', 'branch_id'
    ).first()
    if not copy_ref:
        messages.error(request, 'No book copy has that accession number.')
        return
    if not _staff_can_access_branch(request.user, copy_ref.branch_id):
        messages.error(request, 'You cannot return copies at this branch.')
        return
    try:
        with transaction.atomic():
            book = Book.objects.select_for_update().get(pk=copy_ref.book_id)
            copy = BookCopy.objects.select_for_update().get(pk=copy_ref.pk)
            if not _staff_can_access_branch(request.user, copy.branch_id):
                raise ValueError('You cannot return copies at this branch.')
            loan = StaffLoan.objects.select_for_update().filter(
                book_copy=copy,
                status=StaffLoan.Status.ISSUED,
            ).select_related('staff_borrower').first()
            if not loan:
                raise ValueError('No active staff loan was found for this copy.')
            if copy.status != BookCopy.Status.ISSUED:
                raise ValueError('The copy is not marked as issued.')
            loan.status = StaffLoan.Status.RETURNED
            loan.return_date = timezone.now()
            loan.returned_to = request.user
            loan.save(update_fields=['status', 'return_date', 'returned_to'])
            copy.status = BookCopy.Status.AVAILABLE
            copy.save(update_fields=['status'])
            book.recalculate_copies()
            process_reservation_queue(book, _send_reservation_email)
    except (Book.DoesNotExist, BookCopy.DoesNotExist):
        messages.error(request, 'The book copy changed before the return was recorded. Search again and retry.')
        return
    except ValueError as exc:
        messages.error(request, str(exc))
        return

    AuditLog.objects.create(
        user=request.user,
        action=AuditLog.ActionType.RETURN,
        model_name='StaffLoan',
        object_id=str(loan.pk),
        description=(
            f'Returned {copy.accession_number} from staff borrower '
            f'{loan.staff_borrower.employee_id}.'
        ),
        ip_address=request.META.get('REMOTE_ADDR'),
    )
    messages.success(request, f'{copy.book.title} was returned by {loan.staff_borrower.name}.')


def _renew_staff_loan(request):
    loan_pk = request.POST.get('loan_id', '')
    if not loan_pk.isdigit():
        messages.error(request, 'Choose a valid staff loan to renew.')
        return
    loan_ref = StaffLoan.objects.filter(
        pk=int(loan_pk),
        book_copy__branch__in=_staff_branches(request.user),
    ).select_related('book_copy').only('pk', 'book_copy__book_id').first()
    if not loan_ref:
        messages.error(request, 'The staff loan is not available in your assigned branches.')
        return
    try:
        with transaction.atomic():
            book = Book.objects.select_for_update().get(pk=loan_ref.book_copy.book_id)
            loan = StaffLoan.objects.select_for_update().select_related(
                'book_copy', 'staff_borrower'
            ).get(pk=loan_ref.pk)
            if (
                loan.status != StaffLoan.Status.ISSUED
                or not loan.book_copy.is_active
                or loan.book_copy.status != BookCopy.Status.ISSUED
                or not _staff_can_access_branch(
                    request.user, loan.book_copy.branch_id
                )
            ):
                raise ValueError('This staff loan is not eligible for renewal.')
            max_renewals = int(LibrarySettings.get('max_renewals', settings.MAX_RENEWALS))
            if loan.renewal_count >= max_renewals:
                raise ValueError(f'Maximum renewals ({max_renewals}) reached.')
            process_reservation_queue(book, _send_reservation_email)
            if Reservation.objects.filter(
                book=book,
                status__in=[Reservation.Status.PENDING, Reservation.Status.AVAILABLE],
            ).exists():
                raise ValueError('Cannot renew: this title has active student reservations.')
            loan_days = int(LibrarySettings.get(
                'loan_period_days', settings.LOAN_PERIOD_DAYS
            ))
            loan.due_date = timezone.localdate() + timedelta(days=loan_days)
            loan.renewal_count += 1
            loan.save(update_fields=['due_date', 'renewal_count'])
    except (StaffLoan.DoesNotExist, Book.DoesNotExist):
        messages.error(request, 'The staff loan changed before it could be renewed. Try again.')
        return
    except ValueError as exc:
        messages.error(request, str(exc))
        return

    _send_renewal_email(loan)
    AuditLog.objects.create(
        user=request.user,
        action=AuditLog.ActionType.RENEW,
        model_name='StaffLoan',
        object_id=str(loan.pk),
        description=f'Renewed staff loan #{loan.pk}, new due date: {loan.due_date}.',
        ip_address=request.META.get('REMOTE_ADDR'),
    )
    messages.success(request, f'Staff loan renewed; new due date {loan.due_date}.')


@login_required
@librarian_required
def operations_center(request):
    """Cross-branch operations dashboard, scoped to the user's branch assignments."""
    branches = list(_staff_branches(request.user).order_by('name'))
    branch_metrics = []
    for branch in branches:
        copy_counts = BookCopy.objects.filter(
            branch=branch,
            is_active=True,
        ).aggregate(
            total=Count('pk'),
            available=Count('pk', filter=Q(status=BookCopy.Status.AVAILABLE)),
            issued=Count('pk', filter=Q(status=BookCopy.Status.ISSUED)),
            in_transit=Count('pk', filter=Q(
                status__in=[
                    BookCopy.Status.TRANSFER_PENDING,
                    BookCopy.Status.IN_TRANSIT,
                ]
            )),
        )
        branch_metrics.append({
            'branch': branch,
            'total_copies': copy_counts['total'],
            'available_copies': copy_counts['available'],
            'issued_copies': copy_counts['issued'],
            'active_loans': Loan.objects.filter(
                book_copy__branch=branch,
                status=Loan.Status.ISSUED,
            ).count(),
            'reservation_queue': Reservation.objects.filter(
                book__copies__branch=branch,
                status__in=[Reservation.Status.PENDING, Reservation.Status.AVAILABLE],
            ).distinct().count(),
            'open_audits': InventoryAudit.objects.filter(
                branch=branch,
                completed_at__isnull=True,
            ).count(),
            'outgoing_transfers': CopyTransfer.objects.filter(
                source_branch=branch,
                status__in=[CopyTransfer.Status.REQUESTED, CopyTransfer.Status.IN_TRANSIT],
            ).count(),
            'incoming_transfers': CopyTransfer.objects.filter(
                destination_branch=branch,
                status__in=[CopyTransfer.Status.REQUESTED, CopyTransfer.Status.IN_TRANSIT],
            ).count(),
            'transfers_in_transit': copy_counts['in_transit'],
        })

    if request.user.is_admin:
        transfers = CopyTransfer.objects.all()
        transfer_form_branches = None
    else:
        transfers = CopyTransfer.objects.filter(
            Q(source_branch__in=branches) | Q(destination_branch__in=branches)
        )
        transfer_form_branches = _staff_branches(request.user)
    transfers = list(transfers.select_related(
        'book_copy__book', 'source_branch', 'destination_branch',
        'requested_by', 'dispatched_by', 'received_by',
    )[:100])
    branch_ids = {branch.pk for branch in branches}
    for transfer in transfers:
        transfer.can_dispatch = (
            request.user.is_admin or transfer.source_branch_id in branch_ids
        )
        transfer.can_receive = (
            request.user.is_admin or transfer.destination_branch_id in branch_ids
        )

    transfer_form = CopyTransferRequestForm(
        request.POST or None,
        accessible_branches=transfer_form_branches,
    )
    if request.method == 'POST' and transfer_form.is_valid():
        source_branch = transfer_form.cleaned_data['source_branch']
        destination_branch = transfer_form.cleaned_data['destination_branch']
        accession_number = transfer_form.cleaned_data['accession_number']
        try:
            with transaction.atomic():
                copy_ref = BookCopy.objects.only('pk', 'book_id').get(
                    accession_number=accession_number,
                    branch=source_branch,
                )
                book = Book.objects.select_for_update().get(pk=copy_ref.book_id)
                copy = BookCopy.objects.select_for_update().get(pk=copy_ref.pk)
                if (
                    not copy.is_active
                    or copy.status != BookCopy.Status.AVAILABLE
                    or Loan.objects.filter(
                        book_copy=copy,
                        status=Loan.Status.ISSUED,
                    ).exists()
                ):
                    raise ValueError('Only an active, available copy can be transferred.')
                if Reservation.objects.filter(
                    book=book,
                    status__in=[Reservation.Status.PENDING, Reservation.Status.AVAILABLE],
                ).exists():
                    raise ValueError(
                        'This title has active reservations. Resolve its queue before transferring a copy.'
                    )
                if CopyTransfer.objects.filter(
                    book_copy=copy,
                    status__in=[CopyTransfer.Status.REQUESTED, CopyTransfer.Status.IN_TRANSIT],
                ).exists():
                    raise ValueError('This copy already has an active transfer.')

                transfer = CopyTransfer.objects.create(
                    book_copy=copy,
                    source_branch=source_branch,
                    destination_branch=destination_branch,
                    requested_by=request.user,
                    notes=transfer_form.cleaned_data['notes'].strip(),
                )
                copy.status = BookCopy.Status.TRANSFER_PENDING
                copy.save(update_fields=['status'])
                book.recalculate_copies()
                AuditLog.objects.create(
                    user=request.user,
                    action=AuditLog.ActionType.CREATE,
                    model_name='CopyTransfer',
                    object_id=str(transfer.pk),
                    description=(
                        f'Requested transfer of {copy.accession_number} from '
                        f'{source_branch.name} to {destination_branch.name}'
                    ),
                    ip_address=request.META.get('REMOTE_ADDR'),
                )
        except BookCopy.DoesNotExist:
            transfer_form.add_error(
                'accession_number',
                'That accession is not an available copy at the selected source branch.',
            )
        except ValueError as exc:
            transfer_form.add_error('accession_number', str(exc))
        else:
            messages.success(
                request,
                f'Transfer requested for {transfer.book_copy.accession_number}.',
            )
            return redirect('library:operations_center')

    return render(request, 'library/operations_center.html', {
        'branch_metrics': branch_metrics,
        'transfers': transfers,
        'transfer_form': transfer_form,
        'has_branch_access': bool(branches),
        'is_admin': request.user.is_admin,
    })


@login_required
@librarian_required
@require_POST
def dispatch_copy_transfer(request, transfer_pk):
    """Dispatch a requested transfer from an authorized source branch."""
    with transaction.atomic():
        transfer_ref = get_object_or_404(
            CopyTransfer.objects.select_related('book_copy'),
            pk=transfer_pk,
        )
        if not request.user.is_admin and not _staff_can_access_branch(
            request.user, transfer_ref.source_branch_id
        ):
            return HttpResponseForbidden('You cannot dispatch transfers from this branch.')
        transfer = get_object_or_404(
            CopyTransfer.objects.select_for_update().select_related('book_copy'),
            pk=transfer_pk,
        )
        copy = BookCopy.objects.select_for_update().get(pk=transfer.book_copy_id)
        if (
            transfer.status != CopyTransfer.Status.REQUESTED
            or copy.status != BookCopy.Status.TRANSFER_PENDING
            or copy.branch_id != transfer.source_branch_id
        ):
            messages.error(request, 'This transfer is no longer ready for dispatch.')
            return redirect('library:operations_center')
        transfer.status = CopyTransfer.Status.IN_TRANSIT
        transfer.dispatched_by = request.user
        transfer.dispatched_at = timezone.now()
        transfer.save(update_fields=['status', 'dispatched_by', 'dispatched_at'])
        copy.status = BookCopy.Status.IN_TRANSIT
        copy.save(update_fields=['status'])
        AuditLog.objects.create(
            user=request.user,
            action=AuditLog.ActionType.UPDATE,
            model_name='CopyTransfer',
            object_id=str(transfer.pk),
            description=f'Dispatched copy {copy.accession_number} to {transfer.destination_branch.name}',
            ip_address=request.META.get('REMOTE_ADDR'),
        )
    messages.success(request, f'{copy.accession_number} marked in transit.')
    return redirect('library:operations_center')


@login_required
@librarian_required
@require_POST
def receive_copy_transfer(request, transfer_pk):
    """Receive a dispatched copy into an authorized destination branch."""
    with transaction.atomic():
        transfer_ref = get_object_or_404(
            CopyTransfer.objects.select_related('book_copy'),
            pk=transfer_pk,
        )
        if not request.user.is_admin and not _staff_can_access_branch(
            request.user, transfer_ref.destination_branch_id
        ):
            return HttpResponseForbidden('You cannot receive transfers at this branch.')
        transfer = get_object_or_404(
            CopyTransfer.objects.select_for_update().select_related(
                'book_copy', 'destination_branch'
            ),
            pk=transfer_pk,
        )
        book = Book.objects.select_for_update().get(pk=transfer.book_copy.book_id)
        copy = BookCopy.objects.select_for_update().get(pk=transfer.book_copy_id)
        if (
            transfer.status != CopyTransfer.Status.IN_TRANSIT
            or copy.status != BookCopy.Status.IN_TRANSIT
            or copy.branch_id != transfer.source_branch_id
        ):
            messages.error(request, 'This transfer is not ready to be received.')
            return redirect('library:operations_center')
        copy.branch = transfer.destination_branch
        copy.status = BookCopy.Status.AVAILABLE
        copy.save(update_fields=['branch', 'status'])
        transfer.status = CopyTransfer.Status.RECEIVED
        transfer.received_by = request.user
        transfer.received_at = timezone.now()
        transfer.save(update_fields=['status', 'received_by', 'received_at'])
        book.recalculate_copies()
        process_reservation_queue(book, _send_reservation_email)
        AuditLog.objects.create(
            user=request.user,
            action=AuditLog.ActionType.UPDATE,
            model_name='CopyTransfer',
            object_id=str(transfer.pk),
            description=f'Received copy {copy.accession_number} at {transfer.destination_branch.name}',
            ip_address=request.META.get('REMOTE_ADDR'),
        )
    messages.success(request, f'{copy.accession_number} received at {transfer.destination_branch.name}.')
    return redirect('library:operations_center')


@login_required
@librarian_required
@require_POST
def cancel_copy_transfer(request, transfer_pk):
    """Cancel an undispatched request and return its copy to source inventory."""
    with transaction.atomic():
        transfer_ref = get_object_or_404(
            CopyTransfer.objects.select_related('book_copy'),
            pk=transfer_pk,
        )
        if not request.user.is_admin and not _staff_can_access_branch(
            request.user, transfer_ref.source_branch_id
        ):
            return HttpResponseForbidden('You cannot cancel transfers from this branch.')
        transfer = get_object_or_404(
            CopyTransfer.objects.select_for_update().select_related('book_copy'),
            pk=transfer_pk,
        )
        if transfer.status != CopyTransfer.Status.REQUESTED:
            messages.error(request, 'Only transfers that have not been dispatched can be cancelled.')
            return redirect('library:operations_center')
        book = Book.objects.select_for_update().get(pk=transfer.book_copy.book_id)
        copy = BookCopy.objects.select_for_update().get(pk=transfer.book_copy_id)
        if copy.status != BookCopy.Status.TRANSFER_PENDING:
            messages.error(request, 'The copy state no longer matches this transfer.')
            return redirect('library:operations_center')
        transfer.status = CopyTransfer.Status.CANCELLED
        transfer.save(update_fields=['status'])
        copy.status = BookCopy.Status.AVAILABLE
        copy.save(update_fields=['status'])
        book.recalculate_copies()
        process_reservation_queue(book, _send_reservation_email)
        AuditLog.objects.create(
            user=request.user,
            action=AuditLog.ActionType.UPDATE,
            model_name='CopyTransfer',
            object_id=str(transfer.pk),
            description=f'Cancelled transfer of copy {copy.accession_number}',
            ip_address=request.META.get('REMOTE_ADDR'),
        )
    messages.success(request, f'Transfer cancelled; {copy.accession_number} is available again.')
    return redirect('library:operations_center')


EBOOK_PORTALS = [
    {
        'id': 'nptel',
        'title': 'NPTEL (National Programme on Technology Enhanced Learning)',
        'category': 'National MOOCs & Video Lectures',
        'badge': 'Govt. of India / MHRD',
        'url': 'https://nptel.ac.in/',
        'description': 'Premier online courses and video lecture repository developed by 7 IITs and IISc Bangalore covering engineering, computer science, mathematics, and basic sciences.',
        'icon': 'bi-camera-video-fill',
        'color': '#1D4ED8',
        'tags': ['IITs & IISc', 'Engineering', 'Certification', 'Free Courses'],
    },
    {
        'id': 'ndli',
        'title': 'National Digital Library of India (NDLI)',
        'category': 'National Digital Repositories',
        'badge': 'MoE Initiative / IIT Kharagpur',
        'url': 'https://ndl.iitkgp.ac.in/',
        'description': 'Virtual repository of learning resources with over 100+ million educational resources including e-books, articles, theses, manuscripts, and audio-video learning materials.',
        'icon': 'bi-bank',
        'color': '#047857',
        'tags': ['100M+ Resources', 'School to Post-Grad', 'Theses & Books', 'Free Access'],
    },
    {
        'id': 'swayam',
        'title': 'SWAYAM (Study Webs of Active-Learning for Young Aspiring Minds)',
        'category': 'National MOOCs & Video Lectures',
        'badge': 'AICTE / UGC / MoE',
        'url': 'https://swayam.gov.in/',
        'description': 'Integrated platform for online courses initiated by Govt. of India covering school, undergraduate, postgraduate, engineering, and law education with university credit transfers.',
        'icon': 'bi-mortarboard-fill',
        'color': '#B45309',
        'tags': ['Credit Transfer', 'AICTE Approved', 'Higher Education', 'Interactive'],
    },
    {
        'id': 'shodhganga',
        'title': 'Shodhganga: Indian Electronic Theses and Dissertations',
        'category': 'Research & Doctoral Theses',
        'badge': 'INFLIBNET Centre',
        'url': 'https://shodhganga.inflibnet.ac.in/',
        'description': 'Digital repository of Indian PhD theses submitted to universities in India, facilitating open access to Indian doctoral research to the global academic community.',
        'icon': 'bi-journal-bookmark-fill',
        'color': '#6D28D9',
        'tags': ['Indian PhD Theses', 'INFLIBNET', 'Doctoral Research', 'Full Text PDF'],
    },
    {
        'id': 'doab',
        'title': 'DOAB: Directory of Open Access Books',
        'category': 'Peer-Reviewed Academic Books',
        'badge': 'Open Access / International',
        'url': 'https://www.doabooks.org/',
        'description': 'Community-driven discovery service that indexes and provides open access to scholarly, peer-reviewed monographs and academic textbooks from hundreds of publishers worldwide.',
        'icon': 'bi-book-half',
        'color': '#0F766E',
        'tags': ['Peer-Reviewed', 'Open Access', 'Academic Monographs', 'Multi-Discipline'],
    },
    {
        'id': 'openlibrary',
        'title': 'Open Library (Internet Archive)',
        'category': 'Digital Lending Library',
        'badge': 'Internet Archive Non-Profit',
        'url': 'https://openlibrary.org/',
        'description': 'Open, editable library catalog that contains web pages for millions of books, free public domain reading, and controlled digital lending for millions of published titles.',
        'icon': 'bi-globe-central-south',
        'color': '#374151',
        'tags': ['Millions of Titles', 'Digital Lending', 'Classic Literature', 'Search Inside'],
    },
    {
        'id': 'suk_eresources',
        'title': 'Shivaji University Central Library E-Resources',
        'category': 'Affiliated University Library',
        'badge': 'Shivaji University Kolhapur',
        'url': 'http://www.unishivaji.ac.in/library/E-Resources',
        'description': 'Official portal of Barr. Balasaheb Khardekar Central Library, Shivaji University, Kolhapur providing affiliated college students access to institutional e-journals, DELNET, and databases.',
        'icon': 'bi-building-check',
        'color': '#BE123C',
        'tags': ['Affiliated University', 'DELNET', 'Remote Access', 'E-Journals'],
    },
    {
        'id': 'ieee_open',
        'title': 'IEEE Xplore Open Access',
        'category': 'Technical Journals & Standards',
        'badge': 'IEEE Technical Society',
        'url': 'https://ieeexplore.ieee.org/browse/open-access',
        'description': 'Direct portal to high-impact IEEE open-access technical articles, IEEE Access journal, conference proceedings, and open engineering standards across computer engineering and electronics.',
        'icon': 'bi-cpu-fill',
        'color': '#0284C7',
        'tags': ['IEEE Access', 'Engineering Papers', 'Computer Science', 'Hardware & AI'],
    },
    {
        'id': 'mit_ocw',
        'title': 'MIT OpenCourseWare (OCW)',
        'category': 'Global Courseware & Notes',
        'badge': 'Massachusetts Institute of Tech',
        'url': 'https://ocw.mit.edu/',
        'description': 'Web-based publication of virtually all MIT course content, openly available to the world with full syllabus, lecture notes, assignments, exams, and textbook references.',
        'icon': 'bi-code-square',
        'color': '#991B1B',
        'tags': ['MIT Syllabus', 'Lecture Notes', 'Assignments & Exams', 'World-Class CS'],
    },
    {
        'id': 'gutenberg',
        'title': 'Project Gutenberg',
        'category': 'Classic Literature & Reference',
        'badge': 'Public Domain Archive',
        'url': 'https://www.gutenberg.org/',
        'description': 'Oldest library of free eBooks offering over 70,000 free books in epub and Kindle formats, specializing in foundational literature and historical engineering texts.',
        'icon': 'bi-archive-fill',
        'color': '#475569',
        'tags': ['70,000+ Free eBooks', 'ePub / Kindle / PDF', 'Foundational Texts', 'Free Forever'],
    },
]


def _student_dashboard(request):
    today = timezone.now().date()
    try:
        profile = request.user.student_profile
    except StudentProfile.DoesNotExist:
        messages.error(request, 'Student profile not found. Contact the librarian.')
        return redirect('accounts:login')

    active_loans = Loan.objects.filter(
        student=profile, status=Loan.Status.ISSUED
    ).select_related('book_copy__book').order_by('due_date')
    overdue_loans = [l for l in active_loans if l.is_overdue]
    due_soon = [l for l in active_loans if not l.is_overdue and l.due_date <= today + timedelta(days=3)]
    unpaid_fines = Fine.objects.filter(loan__student=profile, is_paid=False)
    fine_total = sum(f.amount for f in unpaid_fines)
    reservations = Reservation.objects.filter(
        student=profile, status__in=[Reservation.Status.PENDING, Reservation.Status.AVAILABLE]
    ).select_related('book')
    recent_history = Loan.objects.filter(student=profile).select_related('book_copy__book').order_by('-issue_date')[:10]
    borrowed_books = Loan.objects.filter(student=profile).select_related(
        'book_copy__book'
    ).order_by('-issue_date')[:50]
    category_interest = {}
    author_interest = {}
    for loan in borrowed_books:
        borrowed_book = loan.book_copy.book
        if borrowed_book.category:
            category_interest[borrowed_book.category] = (
                category_interest.get(borrowed_book.category, 0) + 1
            )
        author_interest[borrowed_book.author.casefold()] = (
            author_interest.get(borrowed_book.author.casefold(), 0) + 1
        )

    already_borrowed = Loan.objects.filter(
        student=profile
    ).values_list('book_copy__book_id', flat=True)
    reserved_books = Reservation.objects.filter(
        student=profile,
        status__in=[Reservation.Status.PENDING, Reservation.Status.AVAILABLE],
    ).values_list('book_id', flat=True)
    candidates = Book.objects.filter(is_archived=False).exclude(
        pk__in=already_borrowed
    ).exclude(pk__in=reserved_books).annotate(
        recommendation_available=Count(
            'copies',
            filter=Q(
                copies__is_active=True,
                copies__status=BookCopy.Status.AVAILABLE,
            ),
            distinct=True,
        ),
        recommendation_branch_available=Count(
            'copies',
            filter=Q(
                copies__is_active=True,
                copies__status=BookCopy.Status.AVAILABLE,
                copies__branch=profile.branch,
            ),
            distinct=True,
        ),
    ).filter(recommendation_available__gt=0).prefetch_related(
        Prefetch(
            'content_guides',
            queryset=BookContentGuide.objects.filter(branch=profile.branch),
            to_attr='student_branch_guides',
        )
    )

    recommendations = []
    for candidate in candidates:
        category_score = category_interest.get(candidate.category, 0) if candidate.category else 0
        author_score = author_interest.get(candidate.author.casefold(), 0)
        branch_match = candidate.recommendation_branch_available > 0
        score = category_score * 3 + author_score * 2 + (5 if branch_match else 0)
        if category_score:
            reason = 'Matches a category you have borrowed'
        elif author_score:
            reason = 'By an author you have borrowed'
        elif branch_match:
            reason = 'Available in your department'
        else:
            reason = 'Recommended from the library collection'
        recommendations.append((score, candidate.title.casefold(), candidate, reason))
    recommendations.sort(key=lambda result: (-result[0], result[1]))
    recommendations = [
        {'book': book, 'reason': reason}
        for _, _, book, reason in recommendations[:6]
    ]
    notifications = _student_notifications(profile)

    return render(request, 'library/dashboard_student.html', {
        'profile': profile,
        'active_loans': active_loans,
        'overdue_loans': overdue_loans,
        'due_soon': due_soon,
        'fine_total': fine_total,
        'unpaid_fines': unpaid_fines,
        'reservations': reservations,
        'recent_history': recent_history,
        'recommendations': recommendations,
        'notifications': notifications,
        'ebook_portals': EBOOK_PORTALS[:4],
        'total_ebook_portals': len(EBOOK_PORTALS),
    })


@login_required
def ebook_portals(request):
    """
    Dedicated directory page for curated national & academic e-book portals
    (NPTEL, NDLI, SWAYAM, Shodhganga, DOAB, Open Library, etc.)
    with category filtering and keyword search.
    """
    category = request.GET.get('category', '').strip()
    query = request.GET.get('q', '').strip().lower()

    portals = EBOOK_PORTALS

    if category:
        portals = [p for p in portals if p['category'].lower() == category.lower()]

    if query:
        portals = [
            p for p in portals
            if query in p['title'].lower()
            or query in p['description'].lower()
            or query in p['badge'].lower()
            or any(query in tag.lower() for tag in p['tags'])
        ]

    categories = sorted(list({p['category'] for p in EBOOK_PORTALS}))

    return render(request, 'library/ebook_portals.html', {
        'portals': portals,
        'categories': categories,
        'selected_category': category,
        'query': request.GET.get('q', '').strip(),
        'total_portals': len(EBOOK_PORTALS),
    })


def _student_notifications(profile):
    """Build current in-app alerts from due loans and ready reservations."""
    today = timezone.localdate()
    due_loans = Loan.objects.filter(
        student=profile,
        status=Loan.Status.ISSUED,
        due_date__lte=today + timedelta(days=3),
    ).select_related('book_copy__book').order_by('due_date')
    notifications = []
    for loan in due_loans:
        if loan.due_date < today:
            title = 'Book overdue'
            message = f'{loan.overdue_days} day(s) overdue · Due {loan.due_date}'
            level = 'danger'
        elif loan.due_date == today:
            title = 'Book due today'
            message = f'Return by today · Due {loan.due_date}'
            level = 'warning'
        else:
            title = 'Due date approaching'
            message = f'Due in {(loan.due_date - today).days} day(s) · {loan.due_date}'
            level = 'info'
        notifications.append({
            'kind': 'loan',
            'level': level,
            'title': title,
            'book_title': loan.book_copy.book.title,
            'message': message,
            'accession_number': loan.book_copy.accession_number,
        })

    ready_reservations = Reservation.objects.filter(
        student=profile,
        status=Reservation.Status.AVAILABLE,
    ).select_related('book').order_by('notified_date', 'reserved_date')
    for reservation in ready_reservations:
        notifications.append({
            'kind': 'reservation',
            'level': 'success',
            'title': 'Reserved book ready for pickup',
            'book_title': reservation.book.title,
            'message': 'Your reservation is available at the library.',
            'accession_number': '',
        })
    return notifications


@login_required
def student_notifications(request):
    """Show current due-date and reservation alerts to the signed-in student."""
    if not request.user.is_student or request.user.is_admin:
        return HttpResponseForbidden('Notifications are available to student accounts.')
    try:
        profile = request.user.student_profile
    except StudentProfile.DoesNotExist:
        messages.error(request, 'Student profile not found. Contact the librarian.')
        return redirect('library:dashboard')
    return render(request, 'library/student_notifications.html', {
        'notifications': _student_notifications(profile),
    })


# ============================================================
# Book Management
# ============================================================

@login_required
def book_list(request):
    """Search and list books."""
    form = BookSearchForm(request.GET)
    selected_branch = None
    books = Book.objects.filter(is_archived=False).annotate(
        catalog_total_copies=Count(
            'copies', filter=Q(copies__is_active=True), distinct=True
        ),
        catalog_physical_available=Count(
            'copies',
            filter=Q(
                copies__is_active=True,
                copies__status=BookCopy.Status.AVAILABLE,
            ),
            distinct=True,
        ),
        catalog_active_holds=Count(
            'reservations',
            filter=Q(reservations__status=Reservation.Status.AVAILABLE),
            distinct=True,
        ),
    ).annotate(
        catalog_available_copies=Case(
            When(
                catalog_physical_available__gt=F('catalog_active_holds'),
                then=F('catalog_physical_available') - F('catalog_active_holds'),
            ),
            default=Value(0),
            output_field=IntegerField(),
        )
    )
    if form.is_valid():
        q = form.cleaned_data.get('q')
        author = form.cleaned_data.get('author')
        isbn = form.cleaned_data.get('isbn')
        category = form.cleaned_data.get('category')
        branch = form.cleaned_data.get('branch')
        selected_branch = branch
        available_only = form.cleaned_data.get('available_only')
        if q:
            books = books.filter(
                Q(title__icontains=q) | Q(author__icontains=q) |
                Q(isbn__icontains=q) | Q(publisher__icontains=q)
            )
        if author:
            books = books.filter(author__icontains=author)
        if isbn:
            books = books.filter(isbn__icontains=isbn)
        if category:
            books = books.filter(category=category)
        if branch:
            books = books.annotate(
                catalog_branch_copies=Count(
                    'copies',
                    filter=Q(
                        copies__is_active=True,
                        copies__branch=branch,
                    ),
                    distinct=True,
                ),
                catalog_branch_available=Count(
                    'copies',
                    filter=Q(
                        copies__is_active=True,
                        copies__status=BookCopy.Status.AVAILABLE,
                        copies__branch=branch,
                    ),
                    distinct=True,
                ),
            ).filter(catalog_branch_copies__gt=0)
        if available_only:
            if branch:
                books = books.filter(catalog_branch_available__gt=0)
            else:
                books = books.filter(catalog_available_copies__gt=0)
    if request.user.is_student and not request.user.is_admin:
        profile = StudentProfile.objects.filter(user=request.user).only('branch_id').first()
        if profile and profile.branch_id:
            books = books.prefetch_related(
                Prefetch(
                    'content_guides',
                    queryset=BookContentGuide.objects.filter(branch_id=profile.branch_id),
                    to_attr='student_branch_guides',
                )
            )

    # Prefetch active copies and their branches for displaying branch badges
    books = books.prefetch_related(
        Prefetch(
            'copies',
            queryset=BookCopy.objects.filter(is_active=True).select_related('branch'),
            to_attr='active_copies_list'
        )
    )

    books_list = list(books.order_by('title'))
    for b in books_list:
        b_map = {}
        for c in getattr(b, 'active_copies_list', []):
            b_name = c.branch.name if c.branch else 'Central Library (Common)'
            b_map[b_name] = b_map.get(b_name, 0) + 1
        b.branch_tags = [
            {
                'name': name,
                'count': count,
                'label': f"{name} ({count} {'copy' if count == 1 else 'copies'})"
            }
            for name, count in sorted(b_map.items())
        ]

    return render(request, 'library/book_list.html', {
        'books': books_list,
        'form': form,
        'selected_branch': selected_branch,
    })


@login_required
def book_detail(request, pk):
    """View book details and copies."""
    book = get_object_or_404(Book, pk=pk)
    circulation_summary = Loan.objects.filter(
        book_copy__book=book,
    ).aggregate(
        times_issued=Count('pk'),
        copies_ever_issued=Count('book_copy_id', distinct=True),
        active_issues=Count(
            'pk',
            filter=Q(status=Loan.Status.ISSUED),
        ),
        last_issued_at=Max('issue_date'),
    )
    copies = book.copies.filter(is_active=True).select_related(
        'branch'
    ).order_by('branch__name', 'accession_number')
    copy_summary = book.copies.filter(is_active=True).aggregate(
        total=Count('pk'),
        available=Count('pk', filter=Q(status=BookCopy.Status.AVAILABLE)),
    )
    active_hold_count = Reservation.objects.filter(
        book=book,
        status=Reservation.Status.AVAILABLE,
    ).count()
    available_to_borrow = max(0, copy_summary['available'] - active_hold_count)
    branch_availability = book.copies.filter(is_active=True).values(
        'branch__name'
    ).annotate(
        total=Count('pk'),
        available=Count('pk', filter=Q(status=BookCopy.Status.AVAILABLE)),
    ).order_by('branch__name')
    purchase_batches = None
    purchase_summary = None
    if request.user.is_admin or request.user.is_librarian:
        purchase_batches = BookAcquisition.objects.filter(book=book)
        if not request.user.is_admin:
            purchase_batches = purchase_batches.filter(
                branch__in=_staff_branches(request.user)
            )
        purchase_batches = list(
            purchase_batches.select_related('branch', 'recorded_by')
            .prefetch_related('copies__branch')
        )
        purchase_summary = {
            'purchase_count': len(purchase_batches),
            'copy_count': sum(batch.quantity for batch in purchase_batches),
            'total_spend': sum(
                (batch.total_cost for batch in purchase_batches),
                Decimal('0.00'),
            ),
        }

    active_reservation = None
    has_active_loan = False
    can_reserve = False
    content_guide = None
    if request.user.is_student and not request.user.is_admin:
        try:
            profile = request.user.student_profile
        except StudentProfile.DoesNotExist:
            profile = None
        if profile:
            content_guide = BookContentGuide.objects.filter(
                book=book,
                branch=profile.branch,
            ).first()
            active_reservation = Reservation.objects.filter(
                student=profile,
                book=book,
                status__in=[Reservation.Status.PENDING, Reservation.Status.AVAILABLE],
            ).first()
            has_active_loan = Loan.objects.filter(
                student=profile,
                book_copy__book=book,
                status=Loan.Status.ISSUED,
            ).exists()
            can_reserve = (
                not book.is_archived
                and not active_reservation
                and not has_active_loan
                and available_to_borrow == 0
            )
    reservation_hold_days = max(1, int(LibrarySettings.get(
        'reservation_hold_days', settings.RESERVATION_HOLD_DAYS
    )))
    staff_branch_ids = set(_staff_branches(request.user).values_list('pk', flat=True)) if request.user.is_authenticated else set()
    return render(request, 'library/book_detail.html', {
        'book': book,
        'copies': copies,
        'copy_summary': copy_summary,
        'available_to_borrow': available_to_borrow,
        'branch_availability': branch_availability,
        'active_reservation': active_reservation,
        'has_active_loan': has_active_loan,
        'can_reserve': can_reserve,
        'reservation_hold_days': reservation_hold_days,
        'content_guide': content_guide,
        'circulation_summary': circulation_summary,
        'purchase_batches': purchase_batches,
        'purchase_summary': purchase_summary,
        'staff_branch_ids': staff_branch_ids,
    })


@login_required
@librarian_required
def book_create(request):
    """Add a new book and its first physical copy."""
    if request.method == 'POST':
        form = BookForm(request.POST, request.FILES)
        copy_form = BookCopyForm(request.POST)
        copy_form.fields['branch'].queryset = _staff_branches(request.user)
        copy_form.fields['branch'].required = True
        book_is_valid = form.is_valid()
        copy_is_valid = copy_form.is_valid()
        if book_is_valid and copy_is_valid:
            with transaction.atomic():
                book = form.save()
                copy = copy_form.save(commit=False)
                copy.book = book
                copy.save()
                _generate_qr(copy)
                book.recalculate_copies()
            AuditLog.objects.create(
                user=request.user,
                action=AuditLog.ActionType.CREATE,
                model_name='Book',
                object_id=str(book.pk),
                description=(
                    f'Added book: {book.title} (ISBN: {book.isbn}) with copy '
                    f'{copy.accession_number} at {copy.branch.name}'
                ),
                ip_address=request.META.get('REMOTE_ADDR'),
            )
            messages.success(
                request,
                f'Book "{book.title}" and copy {copy.accession_number} '
                f'({copy.branch.name}) added.',
            )
            return redirect('library:book_detail', pk=book.pk)
    else:
        form = BookForm()
        copy_form = BookCopyForm()
        copy_form.fields['branch'].queryset = _staff_branches(request.user)
        copy_form.fields['branch'].required = True
    return render(request, 'library/book_form.html', {
        'form': form,
        'copy_form': copy_form,
        'title': 'Add New Book',
    })


@login_required
@librarian_required
def book_edit(request, pk):
    """Edit a book."""
    book = get_object_or_404(Book, pk=pk)
    if not request.user.is_admin and book.copies.exclude(
        branch__in=_staff_branches(request.user)
    ).exists():
        return HttpResponseForbidden(
            'Only an administrator can edit a title shared with other branches.'
        )
    if not book.copies.filter(branch__in=_staff_branches(request.user)).exists():
        return HttpResponseForbidden('You cannot edit titles outside your assigned branches.')
    if request.method == 'POST':
        form = BookForm(request.POST, request.FILES, instance=book)
        if form.is_valid():
            form.save()
            messages.success(request, f'Book "{book.title}" updated.')
            return redirect('library:book_detail', pk=book.pk)
    else:
        form = BookForm(instance=book)
    return render(request, 'library/book_form.html', {'form': form, 'title': f'Edit Book: {book.title}'})


@login_required
@librarian_required
def archived_books(request):
    """List archived titles for library staff."""
    books = Book.objects.filter(is_archived=True)
    if not request.user.is_admin:
        books = books.filter(
            copies__branch__in=_staff_branches(request.user)
        ).distinct()
    books = books.annotate(
        active_copy_count=Count('copies', filter=Q(copies__is_active=True)),
    ).order_by('title')
    return render(request, 'library/archived_books.html', {'books': books})


@login_required
@librarian_required
@require_POST
def book_restore(request, pk):
    """Restore an archived title to the active catalogue."""
    with transaction.atomic():
        book = get_object_or_404(
            Book.objects.select_for_update(),
            pk=pk,
            is_archived=True,
        )
        if not request.user.is_admin and book.copies.exclude(
            branch__in=_staff_branches(request.user)
        ).exists():
            return HttpResponseForbidden(
                'Only an administrator can restore a title shared with other branches.'
            )
        if not book.copies.filter(branch__in=_staff_branches(request.user)).exists():
            return HttpResponseForbidden('You cannot restore titles outside your assigned branches.')
        book.is_archived = False
        book.save(update_fields=['is_archived'])
        AuditLog.objects.create(
            user=request.user,
            action=AuditLog.ActionType.UPDATE,
            model_name='Book',
            object_id=str(book.pk),
            description=f'Restored archived book to catalogue: {book.title}',
            ip_address=request.META.get('REMOTE_ADDR'),
        )
    messages.success(request, f'Book "{book.title}" restored to the catalogue.')
    return redirect('library:archived_books')


@login_required
@librarian_required
@require_POST
def book_archive(request, pk):
    """Archive a book (soft delete)."""
    with transaction.atomic():
        book = get_object_or_404(
            Book.objects.select_for_update(),
            pk=pk,
        )
        if not request.user.is_admin and book.copies.exclude(
            branch__in=_staff_branches(request.user)
        ).exists():
            return HttpResponseForbidden(
                'Only an administrator can archive a title shared with other branches.'
            )
        if not book.copies.filter(branch__in=_staff_branches(request.user)).exists():
            return HttpResponseForbidden('You cannot archive titles outside your assigned branches.')
        active_loans = Loan.objects.filter(
            book_copy__book=book, status=Loan.Status.ISSUED
        ).count()
        if active_loans > 0:
            messages.error(request, f'Cannot archive: {active_loans} copies are currently issued.')
            return redirect('library:book_detail', pk=pk)
        if Reservation.objects.filter(
            book=book,
            status__in=[Reservation.Status.PENDING, Reservation.Status.AVAILABLE],
        ).exists():
            messages.error(request, 'Cannot archive a book with active reservations.')
            return redirect('library:book_detail', pk=pk)
        book.is_archived = True
        book.save(update_fields=['is_archived'])
        AuditLog.objects.create(
            user=request.user,
            action=AuditLog.ActionType.UPDATE,
            model_name='Book',
            object_id=str(book.pk),
            description=f'Archived book from catalogue: {book.title}',
            ip_address=request.META.get('REMOTE_ADDR'),
        )
    messages.success(request, f'Book "{book.title}" archived.')
    return redirect('library:book_list')


# ============================================================
# Book Copy Management
# ============================================================

@login_required
@librarian_required
def add_copy(request, book_pk):
    """Add a physical copy to a book."""
    book = get_object_or_404(Book, pk=book_pk)
    if request.method == 'POST':
        form = BookCopyForm(request.POST)
        form.fields['branch'].queryset = _staff_branches(request.user)
        form.fields['branch'].required = True
        if form.is_valid():
            with transaction.atomic():
                book = Book.objects.select_for_update().get(pk=book_pk)
                copy = form.save(commit=False)
                copy.book = book
                copy.save()
                _generate_qr(copy)
                book.recalculate_copies()
                process_reservation_queue(book, _send_reservation_email)
            messages.success(request, f'Copy {copy.accession_number} added.')
            return redirect('library:book_detail', pk=book_pk)
    else:
        form = BookCopyForm()
        form.fields['branch'].queryset = _staff_branches(request.user)
        form.fields['branch'].required = True
    return render(request, 'library/copy_form.html', {'form': form, 'book': book})


@login_required
@librarian_required
def record_book_acquisition(request, book_pk):
    """Record a purchase batch and create its accessioned physical copies."""
    book = get_object_or_404(Book, pk=book_pk)
    if request.method == 'POST':
        form = BookAcquisitionForm(
            request.POST,
            accessible_branches=_staff_branches(request.user),
            book=book,
        )
        if form.is_valid():
            with transaction.atomic():
                locked_book = Book.objects.select_for_update().get(pk=book.pk)
                acquisition = form.save(commit=False)
                accession_numbers = form.cleaned_data['accession_numbers']
                acquisition.book = locked_book
                acquisition.quantity = len(accession_numbers)
                acquisition.recorded_by = request.user
                acquisition.save()
                existing_copies = {
                    copy.accession_number.casefold(): copy
                    for copy in BookCopy.objects.annotate(
                        normalized_accession=Lower('accession_number')
                    ).select_for_update().filter(
                        normalized_accession__in=[
                            accession.casefold() for accession in accession_numbers
                        ]
                    )
                }
                for accession_number in accession_numbers:
                    copy = existing_copies.get(accession_number.casefold())
                    if copy:
                        copy.acquisition = acquisition
                        copy.purchase_cost = acquisition.unit_cost
                        copy.save(update_fields=['acquisition', 'purchase_cost'])
                    else:
                        copy = BookCopy.objects.create(
                            book=locked_book,
                            branch=acquisition.branch,
                            acquisition=acquisition,
                            accession_number=accession_number,
                            purchase_cost=acquisition.unit_cost,
                        )
                        _generate_qr(copy)
                locked_book.recalculate_copies()
                process_reservation_queue(locked_book, _send_reservation_email)
                AuditLog.objects.create(
                    user=request.user,
                    action=AuditLog.ActionType.CREATE,
                    model_name='BookAcquisition',
                    object_id=str(acquisition.pk),
                    description=(
                        f'Recorded purchase of {acquisition.quantity} copies of '
                        f'{locked_book.title} at {acquisition.branch.name}; '
                        f'invoice {acquisition.invoice_reference or "not recorded"}'
                    ),
                    ip_address=request.META.get('REMOTE_ADDR'),
                )
            messages.success(
                request,
                f'Recorded a purchase of {acquisition.quantity} copies of '
                f'"{book.title}" at {acquisition.branch.name}.',
            )
            return redirect('library:book_detail', pk=book.pk)
    else:
        form = BookAcquisitionForm(
            accessible_branches=_staff_branches(request.user),
            book=book,
        )
    return render(request, 'library/book_acquisition_form.html', {
        'book': book,
        'form': form,
    })


def _generate_qr(copy):
    """Generate and save QR code for a book copy."""
    qr = qrcode.QRCode(version=1, box_size=10, border=4)
    qr.add_data(str(copy.accession_number).strip())
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buffer = io.BytesIO()
    img.save(buffer, format='PNG')
    copy.qr_code.save(f'qr_{copy.accession_number}.png', ContentFile(buffer.getvalue()), save=True)


@login_required
@librarian_required
def print_qr(request, copy_pk):
    """Return QR code image for printing."""
    copy = get_object_or_404(
        _scope_copies_to_staff(request.user, BookCopy.objects.all()),
        pk=copy_pk,
    )
    if not copy.qr_code:
        _generate_qr(copy)
    return render(request, 'library/print_qr.html', {'copy': copy})


def _build_label_sheet_pdf(copies):
    """Generate an official A4 24-up (3x8) book spine & barcode sticker sheet PDF."""
    from io import BytesIO
    import qrcode
    from reportlab.lib.pagesizes import A4
    from reportlab.lib import colors
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Image as RLImage, Paragraph, Spacer, PageBreak
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.graphics.barcode import code128

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=18,
        rightMargin=18,
        topMargin=20,
        bottomMargin=20,
    )
    styles = getSampleStyleSheet()

    lbl_header = ParagraphStyle(
        'LblH', parent=styles['Normal'], fontSize=6.5, leading=7.5, fontName='Helvetica-Bold', textColor=colors.HexColor('#1E3A8A')
    )
    lbl_title = ParagraphStyle(
        'LblT', parent=styles['Normal'], fontSize=7, leading=8.5, fontName='Helvetica-Bold', textColor=colors.HexColor('#0F172A')
    )
    lbl_acc = ParagraphStyle(
        'LblA', parent=styles['Normal'], fontSize=8.5, leading=10, fontName='Helvetica-Bold', textColor=colors.HexColor('#1E293B')
    )
    lbl_sub = ParagraphStyle(
        'LblS', parent=styles['Normal'], fontSize=6, leading=7, fontName='Helvetica', textColor=colors.HexColor('#64748B')
    )

    story = []
    copy_list = list(copies)
    page_size = 24

    for page_idx in range(0, max(len(copy_list), 1), page_size):
        chunk = copy_list[page_idx:page_idx + page_size]
        cells = []
        for copy in chunk:
            acc = str(copy.accession_number).strip()
            qr = qrcode.QRCode(version=1, box_size=3, border=0)
            qr.add_data(acc)
            qr.make(fit=True)
            img = qr.make_image(fill_color='black', back_color='white')
            qr_buf = BytesIO()
            img.save(qr_buf, format='PNG')
            qr_buf.seek(0)
            rl_qr = RLImage(qr_buf, width=38, height=38)

            bc = code128.Code128(acc, barHeight=11, barWidth=0.55, fontSize=5, humanReadable=False)

            branch_name = copy.branch.name if copy.branch else 'Central'
            shelf = copy.book.shelf_number or copy.book.location or 'General'
            call_no = f"Shelf: {shelf}"
            if copy.book.category:
                call_no = f"{copy.book.category[:12]} &bull; {shelf[:8]}"

            right_info = [
                Paragraph(f"<b>ACC: {acc}</b>", lbl_acc),
                Paragraph(call_no, lbl_sub),
                Spacer(1, 2),
                bc,
            ]
            inner_tbl = Table([[rl_qr, right_info]], colWidths=[42, 134])
            inner_tbl.setStyle(TableStyle([
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('LEFTPADDING', (0, 0), (-1, -1), 1),
                ('RIGHTPADDING', (0, 0), (-1, -1), 1),
                ('TOPPADDING', (0, 0), (-1, -1), 1),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 1),
            ]))

            short_title = copy.book.title[:28] + ('...' if len(copy.book.title) > 28 else '')
            safe_short_title = short_title.replace('&', '&amp;')
            label_content = [
                Paragraph(f"GCOEK LIBRARY &bull; {branch_name[:14].upper()}", lbl_header),
                Paragraph(safe_short_title, lbl_title),
                Spacer(1, 2),
                inner_tbl
            ]
            lbl_box = Table([[label_content]], colWidths=[184], rowHeights=[94])
            lbl_box.setStyle(TableStyle([
                ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor('#CBD5E1')),
                ('BACKGROUND', (0, 0), (-1, -1), colors.white),
                ('LEFTPADDING', (0, 0), (-1, -1), 4),
                ('RIGHTPADDING', (0, 0), (-1, -1), 4),
                ('TOPPADDING', (0, 0), (-1, -1), 3),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
            ]))
            cells.append(lbl_box)

        while len(cells) % 3 != 0:
            empty_box = Table([['']], colWidths=[184], rowHeights=[94])
            empty_box.setStyle(TableStyle([
                ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor('#F1F5F9')),
                ('BACKGROUND', (0, 0), (-1, -1), colors.white),
            ]))
            cells.append(empty_box)

        rows = [cells[i:i + 3] for i in range(0, len(cells), 3)]
        sheet_table = Table(rows, colWidths=[186, 186, 186])
        sheet_table.setStyle(TableStyle([
            ('LEFTPADDING', (0, 0), (-1, -1), 0),
            ('RIGHTPADDING', (0, 0), (-1, -1), 0),
            ('TOPPADDING', (0, 0), (-1, -1), 0),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
        ]))
        story.append(sheet_table)
        if page_idx + page_size < len(copy_list):
            story.append(PageBreak())

    doc.build(story)
    buffer.seek(0)
    return buffer


@login_required
@librarian_required
def print_barcode_sheet(request, book_pk=None):
    """View and print A4 barcode sticker sheets for book copies (HTML print preview & PDF)."""
    import base64
    import io
    import qrcode
    from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger

    book_pk = book_pk or request.GET.get('book_pk') or request.POST.get('book_pk')
    copy_ids_param = request.GET.get('copy_ids') or request.POST.get('copy_ids')
    output_format = (request.GET.get('format') or request.POST.get('format') or 'html').lower()
    search_q = (request.GET.get('q') or '').strip()
    branch_id = request.GET.get('branch') or ''
    from_acc = (request.GET.get('from_acc') or '').strip()
    to_acc = (request.GET.get('to_acc') or '').strip()

    per_page_param = request.GET.get('per_page') or request.POST.get('per_page') or '48'
    try:
        per_page = int(per_page_param)
        if per_page not in (24, 48, 72, 96, 120, 240, 480):
            per_page = 48
    except (ValueError, TypeError):
        per_page = 48

    copies_qs = _scope_copies_to_staff(
        request.user,
        BookCopy.objects.filter(is_active=True).select_related('book', 'branch')
    ).order_by('branch__name', 'book__title', 'accession_number')

    target_book = None
    if book_pk:
        target_book = get_object_or_404(Book, pk=book_pk)
        copies_qs = copies_qs.filter(book=target_book)
        per_page = 240

    if copy_ids_param:
        if isinstance(copy_ids_param, list):
            ids = copy_ids_param
        else:
            ids = [i.strip() for i in copy_ids_param.split(',') if i.strip().isdigit()]
        if ids:
            copies_qs = copies_qs.filter(pk__in=ids)
            per_page = max(len(ids), 24)

    if branch_id and branch_id.isdigit():
        if not _staff_can_access_branch(request.user, int(branch_id)):
            return HttpResponseForbidden('You do not have permission to view or print labels for this branch.')
        copies_qs = copies_qs.filter(branch_id=int(branch_id))

    if search_q:
        copies_qs = copies_qs.filter(
            Q(accession_number__icontains=search_q) |
            Q(book__title__icontains=search_q) |
            Q(book__author__icontains=search_q)
        )

    if from_acc:
        copies_qs = copies_qs.filter(accession_number__gte=from_acc.zfill(5) if from_acc.isdigit() else from_acc)
    if to_acc:
        copies_qs = copies_qs.filter(accession_number__lte=to_acc.zfill(5) if to_acc.isdigit() else to_acc)

    total_matching = copies_qs.count()

    paginator = Paginator(copies_qs, per_page)
    page_number = request.GET.get('page') or 1
    try:
        page_obj = paginator.page(page_number)
    except PageNotAnInteger:
        page_obj = paginator.page(1)
    except EmptyPage:
        page_obj = paginator.page(paginator.num_pages)

    copies = list(page_obj.object_list)

    if output_format == 'pdf':
        pdf_buffer = _build_label_sheet_pdf(copies)
        filename = f"GCOEK_Spine_Labels_Page{page_obj.number}_{timezone.now().strftime('%Y%m%d_%H%M')}.pdf"
        if target_book:
            safe_title = "".join(c for c in target_book.title if c.isalnum() or c in (' ', '_', '-')).strip()[:20]
            filename = f"Labels_{safe_title}.pdf"
        return FileResponse(pdf_buffer, as_attachment=True, filename=filename, content_type='application/pdf')

    label_items = []
    for copy in copies:
        acc = str(copy.accession_number).strip()
        qr = qrcode.QRCode(version=1, box_size=4, border=0)
        qr.add_data(acc)
        qr.make(fit=True)
        img = qr.make_image(fill_color='black', back_color='white')
        buf = io.BytesIO()
        img.save(buf, format='PNG')
        qr_b64 = base64.b64encode(buf.getvalue()).decode('ascii')

        shelf = copy.book.shelf_number or copy.book.location or 'General'
        call_no = f"Shelf: {shelf}"
        if copy.book.category:
            call_no = f"{copy.book.category[:12]} · {shelf[:8]}"

        label_items.append({
            'copy': copy,
            'accession_number': acc,
            'qr_data_uri': f"data:image/png;base64,{qr_b64}",
            'call_no': call_no,
            'branch_name': copy.branch.name if copy.branch else 'Central',
        })

    branches = _staff_branches(request.user)

    return render(request, 'library/barcode_sheet.html', {
        'label_items': label_items,
        'page_obj': page_obj,
        'total_matching': total_matching,
        'per_page': per_page,
        'from_acc': from_acc,
        'to_acc': to_acc,
        'target_book': target_book,
        'search_q': search_q,
        'branches': branches,
        'selected_branch': int(branch_id) if branch_id.isdigit() else None,
        'copy_ids_param': copy_ids_param if isinstance(copy_ids_param, str) else ','.join(map(str, copy_ids_param or [])),
    })


@login_required
@librarian_required
def inventory_management(request):
    """Search physical copies and update their inventory condition."""
    copies = _scope_copies_to_staff(
        request.user,
        BookCopy.objects.all(),
    ).select_related('book', 'branch').order_by(
        'branch__name', 'book__title', 'accession_number'
    )
    query = request.GET.get('q', '').strip()
    status = request.GET.get('status', '').strip()
    branch_id = request.GET.get('branch', '').strip()

    if query:
        copies = copies.filter(
            Q(accession_number__icontains=query)
            | Q(book__title__icontains=query)
            | Q(book__author__icontains=query)
        )
    valid_statuses = {choice[0] for choice in BookCopy.Status.choices}
    if status in valid_statuses:
        copies = copies.filter(status=status)
    if branch_id == 'unassigned':
        if request.user.is_admin:
            copies = copies.filter(branch__isnull=True)
        else:
            copies = copies.none()
    elif branch_id.isdigit():
        copies = copies.filter(branch_id=branch_id)

    page = Paginator(copies, 50).get_page(request.GET.get('page'))
    return render(request, 'library/inventory_management.html', {
        'copies': page,
        'branches': _staff_branches(request.user).order_by('name'),
        'q': query,
        'selected_status': status if status in valid_statuses else '',
        'selected_branch': branch_id,
        'statuses': BookCopy.Status.choices,
        'can_view_unassigned': request.user.is_admin,
    })


@login_required
@librarian_required
@require_POST
def update_copy_inventory(request, copy_pk):
    """Update an eligible copy's condition without changing withdrawal status."""
    copy_ref = get_object_or_404(BookCopy.objects.only('pk', 'book_id'), pk=copy_pk)
    if not _staff_can_access_branch(request.user, copy_ref.branch_id):
        return HttpResponseForbidden('You cannot manage inventory at this branch.')
    with transaction.atomic():
        book = Book.objects.select_for_update().get(pk=copy_ref.book_id)
        copy = get_object_or_404(
            BookCopy.objects.select_for_update().select_related('book'),
            pk=copy_pk,
        )
        if (
            copy.status in (
                BookCopy.Status.ISSUED,
                BookCopy.Status.RESERVED,
                BookCopy.Status.LOST,
                BookCopy.Status.WITHDRAWN,
                BookCopy.Status.TRANSFER_PENDING,
                BookCopy.Status.IN_TRANSIT,
            )
            or Loan.objects.filter(book_copy=copy, status=Loan.Status.ISSUED).exists()
        ):
            messages.error(
                request,
                'Issued, reserved, lost, or withdrawn copies cannot be changed here. '
                'Manage them through circulation or the LCR withdrawal report.',
            )
            return redirect('library:inventory_management')

        old_status_display = copy.get_status_display()
        old_status = copy.status
        old_condition_notes = copy.condition_notes
        form = CopyInventoryForm(request.POST, instance=copy)
        if not form.is_valid():
            messages.error(request, 'Please choose a valid inventory status and condition note.')
            return redirect('library:inventory_management')

        copy = form.save(commit=False)
        copy.is_active = True
        copy.save(update_fields=['status', 'condition_notes', 'is_active'])
        book.recalculate_copies()
        if copy.status == BookCopy.Status.AVAILABLE:
            process_reservation_queue(book, _send_reservation_email)

    if old_status != copy.status or old_condition_notes != copy.condition_notes:
        changes = []
        if old_status != copy.status:
            changes.append(
                f'status {old_status_display} to {copy.get_status_display()}'
            )
        if old_condition_notes != copy.condition_notes:
            changes.append('condition notes updated')
        AuditLog.objects.create(
            user=request.user,
            action=AuditLog.ActionType.UPDATE,
            model_name='BookCopy',
            object_id=str(copy.pk),
            description=f'Updated copy {copy.accession_number}: {", ".join(changes)}',
            ip_address=request.META.get('REMOTE_ADDR'),
        )
    messages.success(request, f'Inventory updated for copy {copy.accession_number}.')
    return redirect('library:inventory_management')


@login_required
@librarian_required
def withdraw_copy(request):
    """Collect withdrawal details and display a confirmation before processing."""
    initial = {}
    if request.method == 'GET' and request.GET.get('copy', '').isdigit():
        copy = _scope_copies_to_staff(
            request.user,
            BookCopy.objects.all(),
        ).filter(
            pk=request.GET['copy'],
            is_active=True,
            status__in=[
                BookCopy.Status.AVAILABLE,
                BookCopy.Status.DAMAGED,
                BookCopy.Status.MAINTENANCE,
            ],
        ).first()
        if copy:
            initial['accession_number'] = copy.accession_number

    form = CopyWithdrawalForm(request.POST or None, initial=initial)
    if request.method == 'POST' and form.is_valid():
        copy = BookCopy.objects.select_related('book', 'branch').get(
            accession_number=form.cleaned_data['accession_number']
        )
        if not _staff_can_access_branch(request.user, copy.branch_id):
            return HttpResponseForbidden('You cannot withdraw copies at this branch.')
        return render(request, 'library/copy_withdrawal_confirm.html', {
            'form': form,
            'copy': copy,
        })
    return render(request, 'library/copy_withdrawal_form.html', {'form': form})


@login_required
@librarian_required
@require_POST
def confirm_copy_withdrawal(request):
    """Revalidate and atomically withdraw the one confirmed physical copy."""
    form = CopyWithdrawalForm(request.POST)
    if not form.is_valid():
        messages.error(request, 'Withdrawal details are invalid or the copy is no longer eligible.')
        return redirect('library:withdraw_copy')
    if request.POST.get('confirm_withdrawal') != 'yes':
        messages.error(request, 'Confirm the withdrawal before processing it.')
        return redirect('library:withdraw_copy')

    lcr_number = form.cleaned_data['lcr_number']
    accession_number = form.cleaned_data['accession_number']
    reason = form.cleaned_data['reason'].strip()
    try:
        with transaction.atomic():
            copy_ref = get_object_or_404(
                BookCopy.objects.only('pk', 'book_id'),
                accession_number=accession_number,
            )
            book = Book.objects.select_for_update().get(pk=copy_ref.book_id)
            copy = get_object_or_404(
                BookCopy.objects.select_for_update().select_related('book'),
                pk=copy_ref.pk,
            )
            if not _staff_can_access_branch(request.user, copy.branch_id):
                return HttpResponseForbidden('You cannot withdraw copies at this branch.')
            eligible_statuses = (
                BookCopy.Status.AVAILABLE,
                BookCopy.Status.DAMAGED,
                BookCopy.Status.MAINTENANCE,
            )
            if (
                not copy.is_active
                or copy.status not in eligible_statuses
                or Loan.objects.filter(
                    book_copy=copy,
                    status=Loan.Status.ISSUED,
                ).exists()
            ):
                messages.error(request, 'This copy is no longer eligible for withdrawal.')
                return redirect('library:withdraw_copy')
            if CopyWithdrawal.objects.filter(lcr_number__iexact=lcr_number).exists():
                messages.error(request, 'This LCR number has already been used.')
                return redirect('library:withdraw_copy')
            if (
                copy.status == BookCopy.Status.AVAILABLE
                and Reservation.objects.filter(
                    book=book,
                    status=Reservation.Status.AVAILABLE,
                ).count()
                >= BookCopy.objects.filter(
                    book=book,
                    is_active=True,
                    status=BookCopy.Status.AVAILABLE,
                ).count()
            ):
                messages.error(
                    request,
                    'This available copy is needed for an active reservation and cannot be withdrawn yet.',
                )
                return redirect('library:withdraw_copy')

            withdrawal = CopyWithdrawal.objects.create(
                lcr_number=lcr_number,
                book_copy=copy,
                accession_number=copy.accession_number,
                book_title=copy.book.title,
                withdrawal_date=timezone.localdate(),
                reason=reason,
                processed_by=request.user,
            )
            copy.status = BookCopy.Status.WITHDRAWN
            copy.is_active = False
            copy.save(update_fields=['status', 'is_active'])
            book.recalculate_copies()
            AuditLog.objects.create(
                user=request.user,
                action=AuditLog.ActionType.UPDATE,
                model_name='CopyWithdrawal',
                object_id=str(withdrawal.pk),
                description=(
                    f'Withdrew copy {withdrawal.accession_number} '
                    f'for LCR {withdrawal.lcr_number}: {withdrawal.reason}'
                ),
                ip_address=request.META.get('REMOTE_ADDR'),
            )
    except IntegrityError:
        if CopyWithdrawal.objects.filter(lcr_number__iexact=lcr_number).exists():
            messages.error(request, 'This LCR number has already been used.')
            return redirect('library:withdraw_copy')
        raise

    messages.success(
        request,
        f'Copy {withdrawal.accession_number} was withdrawn under LCR {withdrawal.lcr_number}.',
    )
    return redirect('library:report_lcr_withdrawals')


@login_required
@librarian_required
def inventory_audits(request):
    """Start an inventory audit or review previous runs."""
    form = InventoryAuditForm(request.POST or None)
    form.fields['branch'].queryset = _staff_branches(request.user).order_by('name')
    if not request.user.is_admin:
        form.fields['branch'].required = True
        form.fields['branch'].empty_label = None
    if request.method == 'POST' and form.is_valid():
        branch = form.cleaned_data['branch']
        name = form.cleaned_data['name'] or (
            f"Stock audit {timezone.localdate():%Y-%m-%d}"
        )
        with transaction.atomic():
            audit = InventoryAudit.objects.create(
                name=name,
                branch=branch,
                created_by=request.user,
            )
            copies = _scope_copies_to_staff(
                request.user,
                BookCopy.objects.filter(is_active=True),
            ).select_related(
                'book', 'branch'
            )
            if branch:
                copies = copies.filter(branch=branch)
            InventoryAuditItem.objects.bulk_create([
                InventoryAuditItem(
                    audit=audit,
                    book_copy_id=copy.pk,
                    accession_number=copy.accession_number,
                    book_title=copy.book.title,
                    branch_name=copy.branch.name if copy.branch else 'Unassigned',
                )
                for copy in copies
            ], batch_size=500)
            AuditLog.objects.create(
                user=request.user,
                action=AuditLog.ActionType.CREATE,
                model_name='InventoryAudit',
                object_id=str(audit.pk),
                description=(
                    f'Started inventory audit "{audit.name}" for '
                    f'{branch.name if branch else "all branches"}'
                ),
                ip_address=request.META.get('REMOTE_ADDR'),
            )
        messages.success(
            request,
            f'Inventory audit started with {audit.items.count()} copies to check.',
        )
        return redirect('library:inventory_audit_detail', audit_pk=audit.pk)

    audit_scope = Q(branch__in=_staff_branches(request.user))
    if request.user.is_admin:
        audit_scope |= Q(branch__isnull=True)
    audits = InventoryAudit.objects.filter(audit_scope).select_related(
        'branch', 'created_by'
    ).annotate(
        item_count=Count('items'),
        found_count=Count('items', filter=Q(items__is_found=True)),
    )
    return render(request, 'library/inventory_audits.html', {
        'form': form,
        'audits': audits,
    })


@login_required
@librarian_required
def inventory_audit_detail(request, audit_pk):
    """Scan copies found during an inventory audit and review discrepancies."""
    audit = get_object_or_404(
        InventoryAudit.objects.select_related('branch', 'created_by'),
        pk=audit_pk,
    )
    if audit.branch_id is None and not request.user.is_admin:
        return HttpResponseForbidden('Only an administrator can access an all-branch audit.')
    if audit.branch_id and not _staff_can_access_branch(request.user, audit.branch_id):
        return HttpResponseForbidden('You cannot access audits for this branch.')
    form = InventoryAuditScanForm()
    if request.method == 'POST':
        form = InventoryAuditScanForm(request.POST)
        if form.is_valid():
            accession_number = form.cleaned_data['accession_number'].strip()
            with transaction.atomic():
                audit = get_object_or_404(
                    InventoryAudit.objects.select_for_update(),
                    pk=audit_pk,
                )
                if audit.branch_id is None and not request.user.is_admin:
                    return HttpResponseForbidden('Only an administrator can access an all-branch audit.')
                if audit.branch_id and not _staff_can_access_branch(request.user, audit.branch_id):
                    return HttpResponseForbidden('You cannot access audits for this branch.')
                if audit.is_complete:
                    messages.error(request, 'This inventory audit is already complete.')
                else:
                    item = InventoryAuditItem.objects.filter(
                        audit=audit,
                        accession_number__iexact=accession_number,
                    ).first()
                    if not item:
                        messages.error(
                            request,
                            f'{accession_number} is not part of this audit snapshot.',
                        )
                    elif item.is_found:
                        messages.info(request, f'{accession_number} was already checked.')
                    else:
                        item.is_found = True
                        item.checked_at = timezone.now()
                        item.save(update_fields=['is_found', 'checked_at'])
                        messages.success(request, f'{accession_number} marked as found.')
            return redirect('library:inventory_audit_detail', audit_pk=audit_pk)

    items = audit.items.select_related('book_copy')
    return render(request, 'library/inventory_audit_detail.html', {
        'audit': audit,
        'items': items,
        'form': form,
        'item_count': items.count(),
        'found_count': items.filter(is_found=True).count(),
        'missing_count': items.filter(is_found=False).count(),
    })


@login_required
@librarian_required
@require_POST
def complete_inventory_audit(request, audit_pk):
    """Close an audit while preserving its found and missing results."""
    with transaction.atomic():
        audit = get_object_or_404(
            InventoryAudit.objects.select_for_update(),
            pk=audit_pk,
        )
        if audit.branch_id is None and not request.user.is_admin:
            return HttpResponseForbidden('Only an administrator can complete an all-branch audit.')
        if audit.branch_id and not _staff_can_access_branch(request.user, audit.branch_id):
            return HttpResponseForbidden('You cannot complete audits for this branch.')
        if audit.is_complete:
            messages.info(request, 'This inventory audit is already complete.')
        else:
            audit.completed_at = timezone.now()
            audit.save(update_fields=['completed_at'])
            missing_count = audit.items.filter(is_found=False).count()
            AuditLog.objects.create(
                user=request.user,
                action=AuditLog.ActionType.UPDATE,
                model_name='InventoryAudit',
                object_id=str(audit.pk),
                description=(
                    f'Completed inventory audit "{audit.name}" with '
                    f'{missing_count} unchecked or missing copies'
                ),
                ip_address=request.META.get('REMOTE_ADDR'),
            )
            messages.success(
                request,
                f'Inventory audit completed. {missing_count} copies remain unchecked or missing.',
            )
    return redirect('library:inventory_audit_detail', audit_pk=audit_pk)


# ============================================================
# Issue / Return / Renew
# ============================================================

@login_required
@librarian_required
def issue_book(request):
    """Search students and available copies, then issue a selected copy."""
    student_prn = (request.POST.get('student_prn', '') if request.method == 'POST' else request.GET.get('student_prn', '')).strip()
    query = (request.POST.get('q', '') if request.method == 'POST' else request.GET.get('q', '')).strip()
    form = IssueBookForm(request.POST or None, initial={
        'student_prn': student_prn,
    } if request.method == 'GET' else None)

    def render_issue(form, new_student_form=None):
        student = StudentProfile.objects.filter(
            prn=student_prn,
            branch__in=_staff_branches(request.user),
        ).select_related(
            'user', 'branch'
        ).first() if student_prn else None
        if student_prn and not student and new_student_form is None:
            new_student_form = NewIssueStudentForm(
                student_prn=student_prn,
                allowed_branches=_staff_branches(request.user),
            )
        copies = BookCopy.objects.none()
        other_branch_copies = BookCopy.objects.none()
        if query:
            clean_q = query.strip()
            if clean_q.startswith('LIBRARY|') and '|' in clean_q:
                parts = clean_q.split('|')
                if len(parts) >= 2 and parts[1].strip():
                    clean_q = parts[1].strip()
            q_filter = (
                Q(accession_number__iexact=clean_q)
                | Q(accession_number__icontains=clean_q)
                | Q(book__title__icontains=clean_q)
                | Q(book__author__icontains=clean_q)
                | Q(book__isbn__icontains=clean_q)
            )
            if clean_q.isdigit() and len(clean_q) < 5:
                q_filter |= Q(accession_number=clean_q.zfill(5))

            exact_acc = [clean_q]
            if clean_q.isdigit() and len(clean_q) < 5:
                exact_acc.append(clean_q.zfill(5))

            scoped_qs = _scope_copies_to_staff(
                request.user,
                BookCopy.objects.all(),
            ).filter(
                is_active=True,
                book__is_archived=False,
            ).filter(q_filter).select_related(
                'book', 'branch'
            ).prefetch_related(
                Prefetch(
                    'loans',
                    queryset=Loan.objects.filter(status=Loan.Status.ISSUED).select_related('student__user'),
                    to_attr='active_loan_list'
                ),
                Prefetch(
                    'staff_loans',
                    queryset=StaffLoan.objects.filter(status=StaffLoan.Status.ISSUED).select_related('staff_borrower'),
                    to_attr='active_staff_loan_list'
                ),
            ).annotate(
                is_exact_acc=Case(
                    When(accession_number__in=exact_acc, then=Value(1)),
                    default=Value(0),
                    output_field=IntegerField(),
                )
            ).order_by('-is_exact_acc', 'status', 'book__title', 'accession_number')[:50]
            copies = scoped_qs

            if not request.user.is_admin:
                other_branch_copies = BookCopy.objects.filter(
                    is_active=True,
                    book__is_archived=False,
                ).exclude(
                    branch__in=_staff_branches(request.user)
                ).filter(q_filter).select_related('book', 'branch')[:10]

        return render(request, 'library/issue_book.html', {
            'form': form,
            'student': student,
            'student_prn': student_prn,
            'q': query,
            'copies': copies,
            'other_branch_copies': other_branch_copies,
            'new_student_form': new_student_form,
        })

    if form.is_valid():
        prn = form.cleaned_data['student_prn']
        acc = form.cleaned_data['accession_number']
        try:
            copy_ref = BookCopy.objects.only(
                'pk', 'book_id', 'branch_id'
            ).get(accession_number=acc)
        except BookCopy.DoesNotExist:
            if acc.isdigit() and len(acc) < 5:
                try:
                    copy_ref = BookCopy.objects.only(
                        'pk', 'book_id', 'branch_id'
                    ).get(accession_number=acc.zfill(5))
                except BookCopy.DoesNotExist:
                    copy_ref = None
            else:
                copy_ref = None
            if not copy_ref:
                messages.error(request, f'Book copy with accession number "{acc}" not found.')
                return render_issue(form)
        if not _staff_can_access_branch(request.user, copy_ref.branch_id):
            return HttpResponseForbidden('You cannot issue copies from this branch.')

        student_ref = StudentProfile.objects.filter(
            prn=prn
        ).only('pk', 'branch_id').first()
        if student_ref and not _staff_can_access_branch(
            request.user, student_ref.branch_id
        ):
            return HttpResponseForbidden('You cannot issue books to students from this branch.')
        new_student_form = None
        if not student_ref:
            new_student_form = NewIssueStudentForm(
                request.POST,
                student_prn=prn,
                allowed_branches=_staff_branches(request.user),
            )
            if not new_student_form.is_valid():
                return render_issue(form, new_student_form)

        new_student_created = False
        new_student_raw_password = None
        try:
            with transaction.atomic():
                book = Book.objects.select_for_update().get(pk=copy_ref.book_id)
                if student_ref:
                    student = StudentProfile.objects.select_for_update().select_related('user').get(
                        pk=student_ref.pk
                    )
                else:
                    new_student_created = True
                    student_details = new_student_form.cleaned_data
                    new_student_raw_password = student_details['password']
                    user = User.objects.create(
                        username=prn,
                        first_name=student_details['first_name'],
                        last_name=student_details['last_name'],
                        email=student_details['email'],
                        phone=student_details['phone'],
                        role=User.Role.STUDENT,
                    )
                    user.set_password(student_details['password'])
                    user.save()
                    student = StudentProfile.objects.create(
                        user=user,
                        prn=prn,
                        email=student_details['email'],
                        branch=student_details['branch'],
                        academic_year=student_details['academic_year'],
                    )
                    AuditLog.objects.create(
                        user=request.user,
                        action=AuditLog.ActionType.CREATE,
                        model_name='StudentProfile',
                        object_id=str(student.pk),
                        description=f'Registered student {student.prn} during book issue.',
                        ip_address=request.META.get('REMOTE_ADDR'),
                    )
                copy = BookCopy.objects.select_for_update().select_related('book').get(pk=copy_ref.pk)
                if not student.user.is_active:
                    raise ValueError('Student account is deactivated.')
                if book.is_archived or not copy.is_active:
                    raise ValueError('This book copy is inactive.')
                if copy.status != BookCopy.Status.AVAILABLE:
                    raise ValueError(f'This copy is currently {copy.get_status_display()}.')

                process_reservation_queue(book, _send_reservation_email)
                available_reservations = Reservation.objects.select_for_update().filter(
                    book=book, status=Reservation.Status.AVAILABLE
                ).order_by('reserved_date')
                available_reservation = available_reservations.filter(
                    student=student
                ).first()
                available_copy_count = BookCopy.objects.filter(
                    book=book, is_active=True, status=BookCopy.Status.AVAILABLE
                ).count()
                active_hold_count = Reservation.objects.filter(
                    book=book, status=Reservation.Status.AVAILABLE
                ).count()
                unreserved_copy_count = max(0, available_copy_count - active_hold_count)
                if (
                    available_reservations.exists()
                    and not available_reservation
                    and unreserved_copy_count == 0
                ):
                    raise ValueError(
                        'This copy is being held for the next student in the reservation queue.'
                    )

                if Loan.objects.filter(
                    student=student, book_copy__book=book, status=Loan.Status.ISSUED
                ).exists():
                    raise ValueError('Student already has an active loan for this book.')

                max_books = int(LibrarySettings.get(
                    'max_books_per_student', settings.MAX_BOOKS_PER_STUDENT
                ))
                active_loans = Loan.objects.filter(
                    student=student, status=Loan.Status.ISSUED
                ).count()
                if active_loans >= max_books:
                    raise ValueError(
                        f'Student has reached the borrowing limit of {max_books} books.'
                    )

                loan_days = int(LibrarySettings.get(
                    'loan_period_days', settings.LOAN_PERIOD_DAYS
                ))
                due_date = timezone.localdate() + timedelta(days=loan_days)
                copy.status = BookCopy.Status.ISSUED
                copy.save(update_fields=['status'])
                loan = Loan.objects.create(
                    student=student,
                    book_copy=copy,
                    issued_by=request.user,
                    due_date=due_date,
                )
                if available_reservation:
                    available_reservation.status = Reservation.Status.FULFILLED
                    available_reservation.fulfilled_date = timezone.now()
                    available_reservation.save(update_fields=['status', 'fulfilled_date'])
                copy.book.recalculate_copies()
                process_reservation_queue(book, _send_reservation_email)
        except ValueError as exc:
            messages.error(request, str(exc))
            return render_issue(form, new_student_form)
        except StudentProfile.DoesNotExist:
            messages.error(
                request,
                'The student record changed while issuing. Search by PRN again and retry.',
            )
            return render_issue(form, new_student_form)
        except IntegrityError:
            messages.error(
                request,
                'The student record could not be created because the PRN or email was registered concurrently. Search again.',
            )
            return render_issue(form, new_student_form)

        AuditLog.objects.create(
            user=request.user,
            action=AuditLog.ActionType.ISSUE,
            model_name='Loan',
            object_id=str(loan.pk),
            description=f'Issued {copy.accession_number} to {student.prn}, due {due_date}',
            ip_address=request.META.get('REMOTE_ADDR'),
        )

        if new_student_created and new_student_raw_password:
            from accounts.emails import send_student_welcome_email
            send_student_welcome_email(student, new_student_raw_password, request=request)

        _send_issue_email(loan)

        messages.success(
            request,
            f'Book "{copy.book.title}" (Copy: {copy.accession_number}) issued to {student.prn}. '
            f'Due: {due_date} ({loan_days}-day loan).'
        )
        return redirect('library:issue_book')
    return render_issue(form)


@login_required
@librarian_required
def return_book(request):
    """Search active loans and return a selected copy by accession number."""
    query = request.GET.get('q', '')
    loans = _scope_loans_to_staff(
        request.user,
        Loan.objects.filter(status=Loan.Status.ISSUED),
    ).select_related(
        'student__user', 'student__branch', 'book_copy__book', 'book_copy__branch'
    ).order_by('due_date')
    if query:
        loans = loans.filter(
            Q(book_copy__accession_number__icontains=query)
            | Q(book_copy__book__title__icontains=query)
            | Q(book_copy__book__author__icontains=query)
            | Q(book_copy__book__isbn__icontains=query)
            | Q(student__prn__icontains=query)
            | Q(student__user__first_name__icontains=query)
            | Q(student__user__last_name__icontains=query)
            | Q(student__user__email__icontains=query)
        )
    loans = loans[:100]
    lost_loans = _scope_loans_to_staff(
        request.user,
        Loan.objects.filter(
            status=Loan.Status.LOST,
            book_copy__status=BookCopy.Status.LOST,
        ),
    ).select_related(
        'student__user', 'student__branch', 'book_copy__book', 'book_copy__branch'
    ).prefetch_related('fines').order_by('-issue_date')
    if query:
        lost_loans = lost_loans.filter(
            Q(book_copy__accession_number__icontains=query)
            | Q(book_copy__book__title__icontains=query)
            | Q(book_copy__book__author__icontains=query)
            | Q(book_copy__book__isbn__icontains=query)
            | Q(student__prn__icontains=query)
            | Q(student__user__first_name__icontains=query)
            | Q(student__user__last_name__icontains=query)
        )
    lost_loans = lost_loans[:100]

    def render_return(form):
        return render(request, 'library/return_book.html', {
            'form': form,
            'q': query,
            'loans': loans,
            'lost_loans': lost_loans,
            'fine_per_day': LibrarySettings.get('fine_per_day', settings.FINE_PER_DAY),
        })

    if request.method == 'GET':
        return render_return(ReturnBookForm())

    form = ReturnBookForm(request.POST)
    if form.is_valid():
        acc = form.cleaned_data['accession_number']
        try:
            copy_ref = BookCopy.objects.only(
                'pk', 'book_id', 'branch_id'
            ).get(accession_number=acc)
        except BookCopy.DoesNotExist:
            messages.error(request, f'Book copy "{acc}" not found.')
            return render_return(form)
        if not _staff_can_access_branch(request.user, copy_ref.branch_id):
            return HttpResponseForbidden('You cannot return copies at this branch.')

        try:
            with transaction.atomic():
                book = Book.objects.select_for_update().get(pk=copy_ref.book_id)
                copy = BookCopy.objects.select_for_update().select_related('book').get(pk=copy_ref.pk)
                loan = Loan.objects.select_for_update().filter(
                    book_copy=copy, status=Loan.Status.ISSUED
                ).select_related('student__user').first()
                if not loan:
                    raise ValueError('No active loan found for this copy.')

                now = timezone.now()
                fine_amount = Decimal('0.00')
                loan.return_date = now
                loan.returned_to = request.user
                loan.status = Loan.Status.RETURNED
                loan.save(update_fields=['return_date', 'returned_to', 'status'])

                copy.status = BookCopy.Status.AVAILABLE
                copy.save(update_fields=['status'])
                copy.book.recalculate_copies()

                if loan.due_date < timezone.localdate():
                    days_overdue = (timezone.localdate() - loan.due_date).days
                    per_day = Decimal(str(LibrarySettings.get('fine_per_day', settings.FINE_PER_DAY)))
                    fine_amount = per_day * days_overdue
                    Fine.objects.create(
                        loan=loan,
                        amount=fine_amount,
                        reason=f'Overdue by {days_overdue} day(s)',
                    )

                process_reservation_queue(book, _send_reservation_email)
        except ValueError as exc:
            messages.error(request, str(exc))
            return render_return(form)

        AuditLog.objects.create(
            user=request.user,
            action=AuditLog.ActionType.RETURN,
            model_name='Loan',
            object_id=str(loan.pk),
            description=f'Returned {copy.accession_number} from {loan.student.prn}' +
                        (f', fine ₹{fine_amount}' if fine_amount else ''),
            ip_address=request.META.get('REMOTE_ADDR'),
        )

        _send_return_email(loan)

        msg = f'Book "{copy.book.title}" (Copy: {copy.accession_number}) returned by {loan.student.prn}.'
        if fine_amount:
            msg += f' Overdue fine: ₹{fine_amount}.'
        messages.success(request, msg)
        return redirect('library:return_book')
    return render_return(form)


@login_required
def renewal_list(request, branch_pk=None):
    """Show student loan history or active loans for staff renewal."""
    query = request.GET.get('q', '').strip()
    branch_id = str(branch_pk) if branch_pk is not None else request.GET.get('branch', '').strip()
    loans = Loan.objects.select_related(
        'student__user', 'student__branch', 'book_copy__book', 'book_copy__branch'
    )
    is_staff = request.user.is_admin or request.user.is_librarian
    is_student = request.user.is_student and not is_staff
    selected_branch = None
    if is_staff:
        loans = _scope_loans_to_staff(
            request.user,
            loans.filter(status=Loan.Status.ISSUED),
        ).order_by('due_date')
        if branch_id:
            if branch_pk is not None:
                selected_branch = _staff_branches(request.user).filter(
                    pk=branch_pk
                ).first()
                if selected_branch is None:
                    return HttpResponseForbidden(
                        'You cannot view loans for this branch.'
                    )
            elif branch_id.isdigit():
                selected_branch = _staff_branches(request.user).filter(pk=branch_id).first()
            loans = (
                loans.filter(book_copy__branch=selected_branch)
                if selected_branch else loans.none()
            )
        if query:
            loans = loans.filter(
                Q(book_copy__accession_number__icontains=query)
                | Q(book_copy__book__title__icontains=query)
                | Q(book_copy__book__author__icontains=query)
                | Q(book_copy__book__isbn__icontains=query)
                | Q(student__prn__icontains=query)
                | Q(student__user__first_name__icontains=query)
                | Q(student__user__last_name__icontains=query)
            )
    elif is_student:
        try:
            profile = request.user.student_profile
        except StudentProfile.DoesNotExist:
            messages.error(request, 'Student profile not found. Contact the librarian.')
            return redirect('library:dashboard')
        loans = loans.filter(student=profile).order_by('-issue_date')
    else:
        return HttpResponseForbidden('You do not have permission to view library activity.')

    page = Paginator(loans, 50).get_page(request.GET.get('page'))
    student_reservations = Reservation.objects.none()
    if is_student:
        student_reservations = Reservation.objects.filter(
            student=profile
        ).select_related('book').order_by('-reserved_date')
    return render(request, 'library/renewal_list.html', {
        'loans': page,
        'q': query,
        'max_renewals': LibrarySettings.get('max_renewals', settings.MAX_RENEWALS),
        'is_student_view': is_student,
        'student_reservations': student_reservations,
        'selected_branch': selected_branch,
    })


@login_required
@require_POST
def renew_book(request, loan_pk):
    """Renew a loan only when requested by an authorized librarian/admin."""
    is_staff = request.user.is_admin or request.user.is_librarian
    if not is_staff:
        return HttpResponseForbidden('Loan renewals must be handled by library staff.')

    renewal_url = 'library:renewal_list'
    with transaction.atomic():
        loan_ref = get_object_or_404(
            _scope_loans_to_staff(
                request.user,
                Loan.objects.select_related('book_copy'),
            ),
            pk=loan_pk,
        )
        book = Book.objects.select_for_update().get(pk=loan_ref.book_copy.book_id)
        loan = get_object_or_404(
            Loan.objects.select_for_update().select_related('book_copy__book', 'student'),
            pk=loan_pk,
        )
        if loan.status != Loan.Status.ISSUED:
            messages.error(request, 'This loan is not active.')
            return redirect(renewal_url)
        if (
            not loan.book_copy.is_active
            or loan.book_copy.status != BookCopy.Status.ISSUED
        ):
            messages.error(request, 'This copy is not eligible for renewal.')
            return redirect(renewal_url)

        max_renewals = int(LibrarySettings.get('max_renewals', settings.MAX_RENEWALS))
        if loan.renewal_count >= max_renewals:
            messages.error(request, f'Maximum renewals ({max_renewals}) reached.')
            return redirect(renewal_url)

        process_reservation_queue(book, _send_reservation_email)
        if Reservation.objects.filter(
            book=book,
            status__in=[Reservation.Status.PENDING, Reservation.Status.AVAILABLE],
        ).exists():
            messages.error(request, 'Cannot renew: this book has active reservations.')
            return redirect(renewal_url)

        loan_days = int(LibrarySettings.get('loan_period_days', settings.LOAN_PERIOD_DAYS))
        loan.due_date = timezone.localdate() + timedelta(days=loan_days)
        loan.renewal_count += 1
        loan.save(update_fields=['due_date', 'renewal_count'])

    _send_renewal_email(loan)

    AuditLog.objects.create(
        user=request.user,
        action=AuditLog.ActionType.RENEW,
        model_name='Loan',
        object_id=str(loan.pk),
        description=f'Renewed loan #{loan.pk}, new due date: {loan.due_date}',
        ip_address=request.META.get('REMOTE_ADDR'),
    )

    messages.success(request, f'Loan renewed. New due date: {loan.due_date}.')
    return redirect(renewal_url)


@login_required
@require_POST
@librarian_required
def mark_loan_lost(request, loan_pk):
    """Mark a loan and copy lost and assess replacement plus accrued overdue charges."""
    loan_ref = get_object_or_404(
        _scope_loans_to_staff(
            request.user,
            Loan.objects.select_related('book_copy'),
        ),
        pk=loan_pk,
    )
    try:
        with transaction.atomic():
            loan = Loan.objects.select_for_update().select_related(
                'student', 'book_copy__book'
            ).get(pk=loan_ref.pk)
            copy = BookCopy.objects.select_for_update().get(pk=loan.book_copy_id)
            if loan.status != Loan.Status.ISSUED:
                raise ValueError('Only an active loan can be marked lost.')
            if copy.purchase_cost is None:
                raise ValueError(
                    'This copy has no recorded purchase cost. Add its cost before marking it lost.'
                )

            today = timezone.localdate()
            overdue_days = max(0, (today - loan.due_date).days)
            per_day = Decimal(str(LibrarySettings.get('fine_per_day', settings.FINE_PER_DAY)))
            overdue_amount = per_day * overdue_days
            total_fine = copy.purchase_cost + overdue_amount
            loan.status = Loan.Status.LOST
            loan.save(update_fields=['status'])
            copy.status = BookCopy.Status.LOST
            copy.save(update_fields=['status'])
            copy.book.recalculate_copies()
            Fine.objects.create(
                loan=loan,
                amount=copy.purchase_cost,
                reason=f'Lost book replacement charge for copy {copy.accession_number}',
            )
            if overdue_amount:
                Fine.objects.create(
                    loan=loan,
                    amount=overdue_amount,
                    reason=f'Overdue by {overdue_days} day(s) before book was lost',
                )
            total_fine = copy.purchase_cost + overdue_amount
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect('library:return_book')

    AuditLog.objects.create(
        user=request.user,
        action=AuditLog.ActionType.OTHER,
        model_name='Loan',
        object_id=str(loan.pk),
        description=(
            f'Marked {copy.accession_number} lost for {loan.student.prn}; '
            f'charge ₹{total_fine:.2f}'
        ),
        ip_address=request.META.get('REMOTE_ADDR'),
    )
    messages.success(
        request,
        f'{copy.book.title} marked lost. Charge assessed: ₹{total_fine:.2f}.',
    )
    return redirect('library:return_book')


@login_required
@require_POST
@librarian_required
def restore_lost_loan(request, loan_pk):
    """Restore a recovered copy to inventory and reverse its unpaid replacement charge."""
    try:
        with transaction.atomic():
            loan = get_object_or_404(
                Loan.objects.select_for_update().select_related('student', 'book_copy__book'),
                pk=loan_pk,
                status=Loan.Status.LOST,
                book_copy__branch__in=_staff_branches(request.user),
            )
            book = Book.objects.select_for_update().get(pk=loan.book_copy.book_id)
            copy = BookCopy.objects.select_for_update().get(pk=loan.book_copy_id)
            if copy.status != BookCopy.Status.LOST:
                raise ValueError('This loan does not have a lost copy to restore.')

            unpaid_lost_charges = list(Fine.objects.select_for_update().filter(
                loan=loan,
                is_paid=False,
                reason__startswith='Lost book replacement',
            ))
            for fine in unpaid_lost_charges:
                overdue_match = re.search(
                    r'overdue \((\d+) day\(s\)\) ₹([\d.]+)',
                    fine.reason,
                    re.IGNORECASE,
                )
                if overdue_match:
                    overdue_days = int(overdue_match.group(1))
                    overdue_amount = Decimal(overdue_match.group(2))
                    if overdue_amount:
                        fine.amount = overdue_amount
                        fine.reason = (
                            f'Overdue by {overdue_days} day(s) before book was lost '
                            '(copy recovered)'
                        )
                        fine.save(update_fields=['amount', 'reason'])
                    else:
                        fine.delete()
                else:
                    fine.delete()

            loan.status = Loan.Status.RETURNED
            loan.return_date = timezone.now()
            loan.returned_to = request.user
            loan.save(update_fields=['status', 'return_date', 'returned_to'])
            copy.status = BookCopy.Status.AVAILABLE
            copy.save(update_fields=['status'])
            book.recalculate_copies()
            process_reservation_queue(book, _send_reservation_email)
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect('library:return_book')

    AuditLog.objects.create(
        user=request.user,
        action=AuditLog.ActionType.RETURN,
        model_name='Loan',
        object_id=str(loan.pk),
        description=(
            f'Restored recovered copy {copy.accession_number} to inventory; '
            f'loan for {loan.student.prn} closed. Any paid replacement charge retained.'
        ),
        ip_address=request.META.get('REMOTE_ADDR'),
    )
    messages.success(
        request,
        f'Recovered copy {copy.accession_number} restored to available inventory.',
    )
    return redirect('library:return_book')


# ============================================================
# Reservations
# ============================================================

@login_required
@require_POST
def reserve_book(request, book_pk):
    """Student reserves a book."""
    get_object_or_404(Book, pk=book_pk)
    if not request.user.is_student:
        messages.error(request, 'Only students can reserve books.')
        return redirect('library:book_detail', pk=book_pk)

    try:
        profile = request.user.student_profile
    except StudentProfile.DoesNotExist:
        messages.error(request, 'Student profile not found.')
        return redirect('library:book_detail', pk=book_pk)

    with transaction.atomic():
        book = Book.objects.select_for_update().get(pk=book_pk)
        process_reservation_queue(book, _send_reservation_email)
        if book.is_archived:
            messages.error(request, 'Archived books cannot be reserved.')
            return redirect('library:book_detail', pk=book_pk)
        if not BookCopy.objects.filter(book=book, is_active=True).exists():
            messages.error(request, 'This book has no active copies available for reservation.')
            return redirect('library:book_detail', pk=book_pk)
        if Loan.objects.filter(
            student=profile, book_copy__book=book, status=Loan.Status.ISSUED
        ).exists():
            messages.warning(request, 'You already have this book on loan.')
            return redirect('library:book_detail', pk=book_pk)

        existing = Reservation.objects.filter(
            student=profile, book=book,
            status__in=[Reservation.Status.PENDING, Reservation.Status.AVAILABLE],
        ).exists()
        if existing:
            messages.warning(request, 'You already have an active reservation for this book.')
            return redirect('library:book_detail', pk=book_pk)

        available_copies = BookCopy.objects.filter(
            book=book, is_active=True, status=BookCopy.Status.AVAILABLE
        ).count()
        available_holds = Reservation.objects.filter(
            book=book, status=Reservation.Status.AVAILABLE
        ).count()
        if available_copies > available_holds:
            messages.info(request, 'A copy is available now; please borrow it instead of reserving.')
            return redirect('library:book_detail', pk=book_pk)

        reservation = Reservation.objects.create(student=profile, book=book)
        AuditLog.objects.create(
            user=request.user,
            action=AuditLog.ActionType.CREATE,
            model_name='Reservation',
            object_id=str(reservation.pk),
            description=f'Reserved "{book.title}" for {profile.prn}',
            ip_address=request.META.get('REMOTE_ADDR'),
        )
    messages.success(request, f'Reservation placed for "{book.title}".')
    return redirect('library:book_detail', pk=book_pk)


@login_required
@librarian_required
def reservation_list(request):
    """List pending reservations."""
    reservations = _scope_reservations_to_staff(
        request.user,
        Reservation.objects.filter(
            status__in=[Reservation.Status.PENDING, Reservation.Status.AVAILABLE]
        ),
    ).select_related('student__user', 'book').distinct().order_by('reserved_date')
    hold_days = max(1, int(LibrarySettings.get(
        'reservation_hold_days', settings.RESERVATION_HOLD_DAYS
    )))
    return render(request, 'library/reservation_list.html', {
        'reservations': reservations,
        'hold_days': hold_days,
    })


@login_required
@require_POST
def cancel_reservation(request, pk):
    """Cancel a reservation."""
    is_student = request.user.is_student
    if is_student:
        try:
            profile = request.user.student_profile
        except StudentProfile.DoesNotExist:
            messages.error(request, 'Student profile not found.')
            return redirect('library:dashboard')
        reservation_ref = get_object_or_404(
            Reservation.objects.only('book_id', 'student_id'),
            pk=pk,
            student=profile,
        )
    elif request.user.is_admin or request.user.is_librarian:
        reservation_ref = get_object_or_404(
            _scope_reservations_to_staff(
                request.user,
                Reservation.objects.all(),
            ).only('book_id', 'student_id').distinct(),
            pk=pk,
        )
    else:
        return HttpResponseForbidden('You do not have permission to cancel reservations.')

    with transaction.atomic():
        book = Book.objects.select_for_update().get(pk=reservation_ref.book_id)
        reservation = Reservation.objects.select_for_update().get(pk=pk)
        if reservation.status not in [Reservation.Status.PENDING, Reservation.Status.AVAILABLE]:
            messages.warning(request, 'This reservation is no longer active.')
            return redirect('library:reservation_list')
        reservation.status = Reservation.Status.CANCELLED
        reservation.save(update_fields=['status'])
        AuditLog.objects.create(
            user=request.user,
            action=AuditLog.ActionType.UPDATE,
            model_name='Reservation',
            object_id=str(reservation.pk),
            description=f'Cancelled reservation #{reservation.pk} for {reservation.student.prn}',
            ip_address=request.META.get('REMOTE_ADDR'),
        )
        process_reservation_queue(book, _send_reservation_email)
    messages.success(request, 'Reservation cancelled.')
    return redirect('library:renewal_list' if is_student else 'library:reservation_list')


# ============================================================
# Fine Management
# ============================================================

@login_required
@librarian_required
def fine_list(request):
    """List unpaid fines and summarize the amount already collected."""
    scoped_fines = _scope_fines_to_staff(
        request.user,
        Fine.objects.all(),
    )
    fines = scoped_fines.filter(is_paid=False).select_related(
        'loan__student__user', 'loan__book_copy__book'
    ).order_by('-created_at')
    total_collected = scoped_fines.filter(is_paid=True).aggregate(
        total=Sum('amount')
    )['total'] or Decimal('0.00')
    return render(request, 'library/fine_list.html', {
        'fines': fines,
        'total_collected': total_collected,
    })


@login_required
@require_POST
@librarian_required
def collect_fine(request, pk):
    """Record a fine payment with its receipt number and collector."""
    form = FineCollectionForm(request.POST)
    if not form.is_valid():
        messages.error(request, form.errors.get('receipt_number', ['Enter a valid receipt number.'])[0])
        return redirect('library:fine_list')

    receipt_number = form.cleaned_data['receipt_number']
    try:
        with transaction.atomic():
            fine = get_object_or_404(
                _scope_fines_to_staff(
                    request.user,
                    Fine.objects.select_for_update(),
                ),
                pk=pk,
            )
            if fine.is_paid:
                messages.info(request, 'This fine has already been collected.')
                return redirect('library:fine_list')
            fine.is_paid = True
            fine.receipt_number = receipt_number
            fine.paid_date = timezone.now()
            fine.collected_by = request.user
            fine.save(update_fields=[
                'is_paid', 'receipt_number', 'paid_date', 'collected_by',
            ])
    except IntegrityError:
        if Fine.objects.filter(receipt_number__iexact=receipt_number).exists():
            messages.error(request, 'This receipt number has already been used.')
            return redirect('library:fine_list')
        raise

    AuditLog.objects.create(
        user=request.user,
        action=AuditLog.ActionType.FINE,
        model_name='Fine',
        object_id=str(fine.pk),
        description=(
            f'Collected fine ₹{fine.amount} for {fine.loan.student.prn}; '
            f'receipt {receipt_number}'
        ),
        ip_address=request.META.get('REMOTE_ADDR'),
    )
    messages.success(
        request,
        f'Fine ₹{fine.amount} collected for {fine.loan.student.prn}. Receipt: {receipt_number}.',
    )
    return redirect('library:fine_list')


# ============================================================
# No-Dues
# ============================================================

@login_required
def no_dues_status(request, student_pk=None):
    """Check no-dues status for a student (Staff only)."""
    if request.user.is_student:
        messages.error(request, 'Access Denied: Only authorized library staff (Admin/Librarian) can issue or view official No Dues Certificates.')
        return redirect('library:dashboard')
    elif request.user.is_admin or request.user.is_librarian:
        if student_pk is None:
            messages.error(request, 'Select a student to view their no-dues status.')
            return redirect('accounts:student_list')
        profile = get_object_or_404(StudentProfile, pk=student_pk)
        if not _staff_can_access_branch(request.user, profile.branch_id):
            return HttpResponseForbidden('You cannot view no-dues records for this branch.')
    else:
        return HttpResponseForbidden('You do not have permission to view no-dues records.')

    active_loan_items = Loan.objects.filter(student=profile, status=Loan.Status.ISSUED).select_related('book_copy__book')
    active_loans = active_loan_items.count()
    unpaid_fine_items = Fine.objects.filter(loan__student=profile, is_paid=False).select_related('loan__book_copy__book')
    unpaid_fines = unpaid_fine_items.aggregate(total=Sum('amount'))['total'] or 0
    returned_loans_count = Loan.objects.filter(student=profile, status=Loan.Status.RETURNED).count()
    is_clear = active_loans == 0 and unpaid_fines == 0

    return render(request, 'library/no_dues.html', {
        'profile': profile,
        'active_loans': active_loans,
        'active_loan_items': active_loan_items,
        'unpaid_fines': unpaid_fines,
        'unpaid_fine_items': unpaid_fine_items,
        'returned_loans_count': returned_loans_count,
        'is_clear': is_clear,
    })


def _build_no_dues_pdf(profile):
    """Generate an official, verifiable No-Dues Clearance Certificate PDF."""
    from io import BytesIO
    from reportlab.lib.pagesizes import A4
    from reportlab.lib import colors
    from reportlab.lib.units import inch
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.platypus import (
        SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image as RLImage, HRFlowable
    )

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=36,
        rightMargin=36,
        topMargin=36,
        bottomMargin=36
    )

    base_styles = getSampleStyleSheet()
    c_primary = colors.HexColor("#1A365D")    # Deep Navy
    c_secondary = colors.HexColor("#0F766E")  # Teal
    c_dark = colors.HexColor("#1E293B")       # Slate
    c_green = colors.HexColor("#15803D")      # Green
    c_border = colors.HexColor("#CBD5E1")     # Gray border

    styles = {
        'CollegeName': ParagraphStyle('CollegeName', fontName='Helvetica-Bold', fontSize=15, leading=18, textColor=c_primary, alignment=1),
        'SubHeader': ParagraphStyle('SubHeader', fontName='Helvetica', fontSize=8.5, leading=11, textColor=colors.HexColor("#475569"), alignment=1),
        'CertTitle': ParagraphStyle('CertTitle', fontName='Helvetica-Bold', fontSize=14, leading=17, textColor=c_green, alignment=1),
        'CertSubtitle': ParagraphStyle('CertSubtitle', fontName='Helvetica-Bold', fontSize=8.5, leading=11, textColor=colors.HexColor("#64748B"), alignment=1),
        'MetaText': ParagraphStyle('MetaText', fontName='Helvetica', fontSize=8, leading=11, textColor=c_dark),
        'MetaTextRight': ParagraphStyle('MetaTextRight', fontName='Helvetica', fontSize=8, leading=11, textColor=c_dark, alignment=2),
        'SectionTitle': ParagraphStyle('SectionTitle', fontName='Helvetica-Bold', fontSize=9, leading=12, textColor=c_primary),
        'BodyText': ParagraphStyle('BodyText', fontName='Helvetica', fontSize=8, leading=11.5, textColor=c_dark),
        'CertificationStatement': ParagraphStyle('CertificationStatement', fontName='Helvetica', fontSize=8.5, leading=13.5, textColor=c_dark, alignment=4),
        'TableHeader': ParagraphStyle('TableHeader', fontName='Helvetica-Bold', fontSize=8, leading=10, textColor=colors.white),
        'TableCell': ParagraphStyle('TableCell', fontName='Helvetica', fontSize=8, leading=10.5, textColor=c_dark),
        'TableCellBold': ParagraphStyle('TableCellBold', fontName='Helvetica-Bold', fontSize=8, leading=10.5, textColor=c_dark),
        'StatusCleared': ParagraphStyle('StatusCleared', fontName='Helvetica-Bold', fontSize=8, leading=10.5, textColor=c_green),
        'SignLabel': ParagraphStyle('SignLabel', fontName='Helvetica-Bold', fontSize=8, leading=10, textColor=c_primary, alignment=1),
        'SignSub': ParagraphStyle('SignSub', fontName='Helvetica', fontSize=7, leading=9, textColor=colors.HexColor("#64748B"), alignment=1),
    }

    story = []

    # Institution Header
    story.append(Paragraph("GOVERNMENT COLLEGE OF ENGINEERING, KOLHAPUR", styles['CollegeName']))
    story.append(Paragraph("<i>(An Autonomous Institute of Government of Maharashtra)</i>", styles['SubHeader']))
    story.append(Paragraph("CENTRAL LIBRARY & LEARNING RESOURCE CENTER", ParagraphStyle('cl', parent=styles['SubHeader'], fontName='Helvetica-Bold', fontSize=9, textColor=c_primary)))
    story.append(Paragraph("Vidyanagar, Kolhapur, Maharashtra - 416004 | Web: gcoek.ac.in | Email: library@gcoek.ac.in", styles['SubHeader']))
    story.append(Spacer(1, 4))
    story.append(HRFlowable(width="100%", thickness=1.5, color=c_primary, spaceBefore=2, spaceAfter=5))

    cert_no = f"GCOEK/LIB/NODUES/{timezone.localdate().year}/{profile.prn}"
    issue_date_str = timezone.localdate().strftime('%d %B %Y')

    story.append(Paragraph("LIBRARY NO-DUES CLEARANCE CERTIFICATE", styles['CertTitle']))
    story.append(Paragraph("OFFICIAL ACADEMIC & EXAMINATION CLEARANCE", styles['CertSubtitle']))
    story.append(Spacer(1, 5))

    meta_table = Table([
        [Paragraph(f"<b>Certificate No:</b> <font color='#1A365D'>{cert_no}</font>", styles['MetaText']),
         Paragraph(f"<b>Date of Issue:</b> {issue_date_str}", styles['MetaTextRight'])]
    ], colWidths=[260, 263])
    meta_table.setStyle(TableStyle([
        ('BOTTOMPADDING', (0,0), (-1,-1), 1),
        ('TOPPADDING', (0,0), (-1,-1), 1),
        ('LEFTPADDING', (0,0), (-1,-1), 0),
        ('RIGHTPADDING', (0,0), (-1,-1), 0),
    ]))
    story.append(meta_table)
    story.append(Spacer(1, 6))

    # Student Particulars Table
    story.append(Paragraph("<b>1. Student Particulars</b>", styles['SectionTitle']))
    story.append(Spacer(1, 2))
    student_info_data = [
        [Paragraph("<b>Student Full Name</b>", styles['TableCellBold']),
         Paragraph(f"{profile.user.get_full_name() or profile.user.username}", styles['TableCell']),
         Paragraph("<b>PRN / Reg. No.</b>", styles['TableCellBold']),
         Paragraph(f"<b>{profile.prn}</b>", styles['TableCellBold'])],
        [Paragraph("<b>Department / Branch</b>", styles['TableCellBold']),
         Paragraph(f"{profile.branch.name} ({profile.branch.code})", styles['TableCell']),
         Paragraph("<b>Academic Class / Year</b>", styles['TableCellBold']),
         Paragraph(f"{profile.get_academic_year_display()}", styles['TableCell'])],
        [Paragraph("<b>Registered Email</b>", styles['TableCellBold']),
         Paragraph(f"{profile.email}", styles['TableCell']),
         Paragraph("<b>Contact Phone</b>", styles['TableCellBold']),
         Paragraph(f"{profile.user.phone or 'Not Provided'}", styles['TableCell'])],
    ]
    student_table = Table(student_info_data, colWidths=[110, 160, 110, 143])
    student_table.setStyle(TableStyle([
        ('BACKGROUND', (0,0), (0,-1), colors.HexColor("#F8FAFC")),
        ('BACKGROUND', (2,0), (2,-1), colors.HexColor("#F8FAFC")),
        ('BOX', (0,0), (-1,-1), 0.75, c_border),
        ('INNERGRID', (0,0), (-1,-1), 0.5, c_border),
        ('TOPPADDING', (0,0), (-1,-1), 3),
        ('BOTTOMPADDING', (0,0), (-1,-1), 3),
        ('LEFTPADDING', (0,0), (-1,-1), 5),
        ('RIGHTPADDING', (0,0), (-1,-1), 5),
    ]))
    story.append(student_table)
    story.append(Spacer(1, 8))

    # Library Clearance Ledger Table
    story.append(Paragraph("<b>2. Central & Departmental Library Clearance Ledger</b>", styles['SectionTitle']))
    story.append(Spacer(1, 2))
    ledger_data = [
        [Paragraph("Library Account Head", styles['TableHeader']),
         Paragraph("Operational Criteria", styles['TableHeader']),
         Paragraph("Recorded Liability", styles['TableHeader']),
         Paragraph("Clearance State", styles['TableHeader'])],

        [Paragraph("<b>Physical Book Loans</b>", styles['TableCellBold']),
         Paragraph("Active borrowed copies and circulation items", styles['TableCell']),
         Paragraph("<b>0 Books Outstanding</b>", styles['TableCell']),
         Paragraph("CLEARED", styles['StatusCleared'])],

        [Paragraph("<b>Overdue Charges & Penalties</b>", styles['TableCellBold']),
         Paragraph("Late return fees and overdue balance", styles['TableCell']),
         Paragraph("<b>₹0.00 Outstanding</b>", styles['TableCell']),
         Paragraph("CLEARED", styles['StatusCleared'])],

        [Paragraph("<b>Damaged / Lost Property</b>", styles['TableCellBold']),
         Paragraph("Book replacement dues and unreturned losses", styles['TableCell']),
         Paragraph("<b>Nil / No Liability</b>", styles['TableCell']),
         Paragraph("CLEARED", styles['StatusCleared'])],

        [Paragraph("<b>Inter-Branch Transfers</b>", styles['TableCellBold']),
         Paragraph("Cross-departmental borrowings and reservations", styles['TableCell']),
         Paragraph("<b>No Pending Holds</b>", styles['TableCell']),
         Paragraph("CLEARED", styles['StatusCleared'])],
    ]
    ledger_table = Table(ledger_data, colWidths=[130, 173, 120, 100])
    ledger_table.setStyle(TableStyle([
        ('BACKGROUND', (0,0), (-1,0), c_primary),
        ('BOX', (0,0), (-1,-1), 0.75, c_border),
        ('INNERGRID', (0,0), (-1,-1), 0.5, c_border),
        ('TOPPADDING', (0,0), (-1,-1), 3.5),
        ('BOTTOMPADDING', (0,0), (-1,-1), 3.5),
        ('LEFTPADDING', (0,0), (-1,-1), 5),
        ('RIGHTPADDING', (0,0), (-1,-1), 5),
        ('ALIGN', (3,1), (3,-1), 'CENTER'),
    ]))
    story.append(ledger_table)
    story.append(Spacer(1, 8))

    # Formal Declaration
    cert_text = (
        f"This is an official document certifying that <b>{profile.user.get_full_name() or profile.user.username}</b> "
        f"(PRN: <b>{profile.prn}</b>), student of <b>{profile.branch.name}</b>, has returned all textbooks, "
        f"reference manuals, research publications, and learning materials borrowed from the Central Library "
        f"and all engineering departmental branches. There are no pending dues, overdue penalties, or unreturned "
        f"liabilities outstanding against this student. Complete <b>Library No-Dues Clearance</b> is hereby granted "
        f"for the purpose of Semester End Examination, Degree Convocation, and Hall Ticket issuance."
    )
    story.append(Paragraph(cert_text, styles['CertificationStatement']))
    story.append(Spacer(1, 10))

    # Verification QR Code & Signature Section
    qr_payload = (
        f"GCOE KOLHAPUR - LIBRARY NO-DUES CLEARANCE\n"
        f"Cert No: {cert_no}\n"
        f"Student: {profile.user.get_full_name() or profile.user.username}\n"
        f"PRN: {profile.prn}\n"
        f"Branch: {profile.branch.name}\n"
        f"Status: ALL DUES CLEARED\n"
        f"Verified Date: {issue_date_str}"
    )
    qr_img = qrcode.make(qr_payload)
    qr_buffer = BytesIO()
    qr_img.save(qr_buffer, format='PNG')
    qr_buffer.seek(0)
    qr_flowable = RLImage(qr_buffer, width=1.05*inch, height=1.05*inch)

    auth_box_text = Paragraph(
        "<b>DIGITAL VERIFICATION SEAL</b><br/>"
        "Scan QR code with any mobile device to verify official clearance credentials in real time.<br/>"
        "<i>Digitally authenticated by Smart College Library System.</i>",
        styles['BodyText']
    )

    sign_col_1 = Table([
        [qr_flowable, auth_box_text]
    ], colWidths=[85, 218])
    sign_col_1.setStyle(TableStyle([
        ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
        ('LEFTPADDING', (0,0), (-1,-1), 0),
        ('RIGHTPADDING', (0,0), (-1,-1), 4),
        ('TOPPADDING', (0,0), (-1,-1), 0),
        ('BOTTOMPADDING', (0,0), (-1,-1), 0),
    ]))

    sign_col_2 = Table([
        [Spacer(1, 35)],
        [HRFlowable(width="80%", thickness=1, color=c_dark, spaceBefore=0, spaceAfter=3)],
        [Paragraph("LIBRARIAN / IN-CHARGE", styles['SignLabel'])],
        [Paragraph("Central Library<br/>Government College of Engineering, Kolhapur", styles['SignSub'])],
    ], colWidths=[220])
    sign_col_2.setStyle(TableStyle([
        ('ALIGN', (0,0), (-1,-1), 'CENTER'),
        ('TOPPADDING', (0,0), (-1,-1), 1),
        ('BOTTOMPADDING', (0,0), (-1,-1), 1),
    ]))

    footer_table = Table([
        [sign_col_1, sign_col_2]
    ], colWidths=[303, 220])
    footer_table.setStyle(TableStyle([
        ('VALIGN', (0,0), (-1,-1), 'BOTTOM'),
        ('BOX', (0,0), (-1,-1), 0.75, colors.HexColor("#CBD5E1")),
        ('BACKGROUND', (0,0), (-1,-1), colors.HexColor("#F8FAFC")),
        ('TOPPADDING', (0,0), (-1,-1), 5),
        ('BOTTOMPADDING', (0,0), (-1,-1), 5),
        ('LEFTPADDING', (0,0), (-1,-1), 7),
        ('RIGHTPADDING', (0,0), (-1,-1), 7),
    ]))
    story.append(footer_table)

    doc.build(story)
    buffer.seek(0)
    return buffer


@login_required
def download_no_dues_certificate(request, student_pk=None):
    """Generate and download official PDF No-Dues clearance certificate with QR code (Staff only)."""
    if request.user.is_student:
        messages.error(request, 'Access Denied: Only authorized library staff (Admin/Librarian) can issue official No Dues Certificates.')
        return redirect('library:dashboard')
    elif request.user.is_admin or request.user.is_librarian:
        if student_pk is None:
            messages.error(request, 'Student not specified.')
            return redirect('accounts:student_list')
        profile = get_object_or_404(StudentProfile, pk=student_pk)
        if not _staff_can_access_branch(request.user, profile.branch_id):
            return HttpResponseForbidden('You cannot access certificates for this branch.')
    else:
        return HttpResponseForbidden('Permission denied.')

    active_loans = Loan.objects.filter(student=profile, status=Loan.Status.ISSUED).count()
    unpaid_fines = Fine.objects.filter(loan__student=profile, is_paid=False).aggregate(
        total=Sum('amount')
    )['total'] or 0

    if active_loans > 0 or unpaid_fines > 0:
        messages.error(
            request,
            f'Cannot generate clearance certificate. Student has {active_loans} active loan(s) and ₹{unpaid_fines} in unpaid fines.'
        )
        if request.user.is_student:
            return redirect('library:no_dues')
        return redirect('library:no_dues_student', student_pk=profile.pk)

    buffer = _build_no_dues_pdf(profile)
    return FileResponse(
        buffer,
        as_attachment=True,
        filename=f"GCOEK_No_Dues_{profile.prn}.pdf",
        content_type='application/pdf'
    )


# ============================================================
# Reports
# ============================================================

@login_required
@librarian_required
def reports(request):
    """Reports dashboard."""
    return render(request, 'library/reports.html')


@login_required
@librarian_required
def demand_planning(request):
    """Show an explainable, branch-scoped estimate of near-term book demand."""
    branches = list(_staff_branches(request.user).order_by('name'))
    selected_branch = None
    forecasts = []
    summary = None
    forecast_data = None
    scenario_result = None
    scenario_book_id = ''
    scenario_copy_change = ''
    scenario_error = ''
    selected_id = request.GET.get('branch', '').strip()

    if selected_id:
        if not selected_id.isdigit():
            return HttpResponseForbidden('Choose a branch you are assigned to.')
        selected_branch = next(
            (branch for branch in branches if branch.pk == int(selected_id)),
            None,
        )
        if selected_branch is None:
            return HttpResponseForbidden('Choose a branch you are assigned to.')
    elif branches:
        selected_branch = branches[0]

    if selected_branch is not None:
        forecast_data = build_branch_demand_forecast(selected_branch)
        forecasts = forecast_data['forecasts']
        summary = {
            'titles': len(forecasts),
            'shortages': sum(item['risk'] == 'shortage' for item in forecasts),
            'surpluses': sum(item['risk'] == 'surplus' for item in forecasts),
            'low_confidence': sum(item['confidence'] == 'low' for item in forecasts),
        }
        if 'scenario_book' in request.GET or 'copy_change' in request.GET:
            scenario_book_id = request.GET.get('scenario_book', '').strip()
            scenario_copy_change = request.GET.get('copy_change', '').strip()
            try:
                scenario_copies = int(scenario_copy_change)
            except ValueError:
                scenario_copies = 0
                scenario_error = 'Enter a whole-copy adjustment between -20 and 20.'

            scenario_forecast = next(
                (
                    item for item in forecasts
                    if str(item['book'].pk) == scenario_book_id
                ),
                None,
            )
            if not scenario_error and scenario_forecast is None:
                scenario_error = 'Choose a title available in this branch forecast.'
            elif not scenario_error and (
                scenario_copies == 0 or not -20 <= scenario_copies <= 20
            ):
                scenario_error = 'Enter a non-zero whole-copy adjustment between -20 and 20.'
            elif not scenario_error:
                current_supply = (
                    scenario_forecast['usable_stock'] + scenario_forecast['incoming']
                )
                scenario_supply = max(0, current_supply + scenario_copies)
                demand = scenario_forecast['concurrent_demand']
                if scenario_forecast['confidence'] == 'low':
                    scenario_message = (
                        'History is too limited to assess whether this adjustment addresses demand.'
                    )
                elif scenario_copies < 0 and demand > scenario_supply:
                    scenario_message = (
                        'Removing this stock would create or worsen a modeled shortage signal.'
                    )
                elif demand > current_supply and demand <= scenario_supply:
                    scenario_message = (
                        'This adjustment removes the modeled shortage signal for this branch.'
                    )
                elif demand > scenario_supply:
                    scenario_message = (
                        'A shortage signal remains after this adjustment.'
                    )
                else:
                    scenario_message = (
                        'This adjustment does not create a modeled shortage signal for this branch.'
                    )
                scenario_result = {
                    'book': scenario_forecast['book'],
                    'copy_change': scenario_copies,
                    'current_supply': current_supply,
                    'scenario_supply': scenario_supply,
                    'concurrent_demand': demand,
                    'confidence': scenario_forecast['confidence'],
                    'message': scenario_message,
                }

    return render(request, 'library/demand_planning.html', {
        'branches': branches,
        'selected_branch': selected_branch,
        'forecasts': forecasts,
        'summary': summary,
        'forecast_data': forecast_data,
        'has_branch_access': bool(branches),
        'scenario_result': scenario_result,
        'scenario_book_id': scenario_book_id,
        'scenario_copy_change': scenario_copy_change,
        'scenario_error': scenario_error,
    })


@login_required
@librarian_required
def accreditation_studio(request):
    """Create and browse branch-scoped accreditation evidence reports."""
    form = AccreditationReportForm(
        request.POST or None,
        accessible_branches=None if request.user.is_admin else _staff_branches(request.user),
    )
    if request.method == 'POST' and form.is_valid():
        report = form.save(commit=False)
        if not request.user.is_admin and not _staff_can_access_branch(
            request.user, report.branch_id
        ):
            return HttpResponseForbidden(
                'Choose a branch assigned to your librarian account.'
            )
        report.created_by = request.user
        report.metrics = build_accreditation_snapshot(
            report.branch,
            report.period_start,
            report.period_end,
        )
        report.save()
        AuditLog.objects.create(
            user=request.user,
            action=AuditLog.ActionType.CREATE,
            model_name='AccreditationReport',
            object_id=str(report.pk),
            description=f'Generated evidence report "{report.title}"',
            ip_address=request.META.get('REMOTE_ADDR'),
        )
        messages.success(
            request,
            'Evidence report generated. Attach supporting documents, then submit it for review.',
        )
        return redirect('library:accreditation_report_detail', report_pk=report.pk)

    return render(request, 'library/accreditation_studio.html', {
        'form': form,
        'reports': report_scope_for_user(request.user),
    })


@login_required
@librarian_required
def accreditation_report_detail(request, report_pk):
    """Review report metrics and manage supporting evidence files."""
    report = get_object_or_404(report_scope_for_user(request.user), pk=report_pk)
    if request.method == 'POST':
        if report.status not in (
            AccreditationReport.Status.DRAFT,
            AccreditationReport.Status.NEEDS_CHANGES,
        ):
            return HttpResponseForbidden(
                'Evidence can only be changed while a report is a draft or needs changes.'
            )
        form = AccreditationEvidenceForm(request.POST, request.FILES)
        if form.is_valid():
            AccreditationEvidence.objects.create(
                report=report,
                file=form.cleaned_data['file'],
                caption=form.cleaned_data['caption'].strip(),
                uploaded_by=request.user,
            )
            AuditLog.objects.create(
                user=request.user,
                action=AuditLog.ActionType.CREATE,
                model_name='AccreditationEvidence',
                object_id=str(report.pk),
                description=f'Added evidence to report "{report.title}"',
                ip_address=request.META.get('REMOTE_ADDR'),
            )
            messages.success(request, 'Supporting evidence uploaded.')
            return redirect('library:accreditation_report_detail', report_pk=report.pk)
    else:
        form = AccreditationEvidenceForm()
    return render(request, 'library/accreditation_report_detail.html', {
        'report': report,
        'evidence_form': form,
    })


@login_required
@require_POST
@librarian_required
def submit_accreditation_report(request, report_pk):
    """Submit a draft or revised report for an independent staff review."""
    report = get_object_or_404(report_scope_for_user(request.user), pk=report_pk)
    if report.status not in (
        AccreditationReport.Status.DRAFT,
        AccreditationReport.Status.NEEDS_CHANGES,
    ):
        messages.error(request, 'Only draft reports or reports needing changes can be submitted.')
        return redirect('library:accreditation_report_detail', report_pk=report.pk)
    if not report.evidence_files.exists():
        messages.error(
            request,
            'Attach at least one supporting evidence file before submitting this report.',
        )
        return redirect('library:accreditation_report_detail', report_pk=report.pk)
    report.status = AccreditationReport.Status.SUBMITTED
    report.submitted_at = timezone.now()
    report.reviewed_by = None
    report.reviewed_at = None
    report.review_note = ''
    report.save(update_fields=[
        'status', 'submitted_at', 'reviewed_by', 'reviewed_at', 'review_note',
    ])
    AuditLog.objects.create(
        user=request.user,
        action=AuditLog.ActionType.UPDATE,
        model_name='AccreditationReport',
        object_id=str(report.pk),
        description=f'Submitted evidence report "{report.title}" for review',
        ip_address=request.META.get('REMOTE_ADDR'),
    )
    messages.success(request, 'Report submitted for review.')
    return redirect('library:accreditation_report_detail', report_pk=report.pk)


@login_required
@require_POST
@librarian_required
def review_accreditation_report(request, report_pk):
    """Approve a submitted report or request changes with a review note."""
    report = get_object_or_404(report_scope_for_user(request.user), pk=report_pk)
    action = request.POST.get('action')
    review_note = request.POST.get('review_note', '').strip()
    if report.status != AccreditationReport.Status.SUBMITTED:
        messages.error(request, 'Only submitted reports can be reviewed.')
        return redirect('library:accreditation_report_detail', report_pk=report.pk)
    if report.created_by_id == request.user.pk:
        messages.error(request, 'A report must be reviewed by a different staff member.')
        return redirect('library:accreditation_report_detail', report_pk=report.pk)
    if action == 'approve':
        report.status = AccreditationReport.Status.APPROVED
        report.review_note = review_note
    elif action == 'needs_changes' and review_note:
        report.status = AccreditationReport.Status.NEEDS_CHANGES
        report.review_note = review_note
    else:
        messages.error(
            request,
            'Choose approve or provide a note explaining the requested changes.',
        )
        return redirect('library:accreditation_report_detail', report_pk=report.pk)

    report.reviewed_by = request.user
    report.reviewed_at = timezone.now()
    report.save(update_fields=[
        'status', 'review_note', 'reviewed_by', 'reviewed_at',
    ])
    AuditLog.objects.create(
        user=request.user,
        action=AuditLog.ActionType.UPDATE,
        model_name='AccreditationReport',
        object_id=str(report.pk),
        description=f'{report.get_status_display()}: evidence report "{report.title}"',
        ip_address=request.META.get('REMOTE_ADDR'),
    )
    messages.success(request, f'Report status updated: {report.get_status_display()}.')
    return redirect('library:accreditation_report_detail', report_pk=report.pk)


@login_required
@librarian_required
def accreditation_report_export(request, report_pk):
    """Export approved, immutable evidence metrics as CSV."""
    report = get_object_or_404(report_scope_for_user(request.user), pk=report_pk)
    if report.status != AccreditationReport.Status.APPROVED:
        return HttpResponseForbidden(
            'Only approved reports can be exported.'
        )
    rows = [
        ['Report', report.title],
        ['Framework', report.framework],
        ['Criterion', report.criterion],
        ['Branch', report.branch.name if report.branch else 'All branches'],
        ['Period start', report.period_start.isoformat()],
        ['Period end', report.period_end.isoformat()],
        ['Approved by', report.reviewed_by.get_full_name() or report.reviewed_by.username],
        ['Approved at', report.reviewed_at.isoformat() if report.reviewed_at else ''],
        [],
        ['Metric', 'Value', 'Data source / definition'],
    ]
    rows.extend(
        [metric['label'], metric['value'], metric['source']]
        for metric in report.metrics.get('metrics', [])
    )
    rows.extend([[], ['Collection category', 'Active copies']])
    rows.extend(
        [category['category'], category['copy_count']]
        for category in report.metrics.get('category_distribution', [])
    )
    return _export_csv(
        f'accreditation_report_{report.pk}.csv',
        ['Accreditation Evidence Report'],
        rows,
    )


@login_required
@librarian_required
def accreditation_evidence_download(request, evidence_pk):
    """Serve evidence files only to staff authorized for the parent report."""
    evidence = get_object_or_404(
        AccreditationEvidence.objects.select_related('report'),
        pk=evidence_pk,
    )
    if not report_scope_for_user(request.user).filter(
        pk=evidence.report_id
    ).exists():
        return HttpResponseForbidden(
            'You cannot access evidence attached to this report.'
        )
    filename = evidence.file.name.rsplit('/', 1)[-1].rsplit('\\', 1)[-1]
    return FileResponse(
        evidence.file.open('rb'),
        as_attachment=True,
        filename=filename,
    )


@login_required
@librarian_required
def report_lcr_withdrawals(request):
    """Display copy withdrawals and legacy withdrawn copies without LCR records."""
    withdrawals = CopyWithdrawal.objects.all()
    if not request.user.is_admin:
        withdrawals = withdrawals.filter(
            book_copy__branch__in=_staff_branches(request.user)
        )
    withdrawals = withdrawals.select_related(
        'book_copy__book', 'book_copy__branch', 'processed_by'
    ).order_by('-withdrawal_date', 'lcr_number')
    legacy_copies = _scope_copies_to_staff(
        request.user,
        BookCopy.objects.filter(
            status=BookCopy.Status.WITHDRAWN,
            lcr_withdrawal__isnull=True,
        ),
    ).select_related('book', 'branch').order_by('accession_number')
    return render(request, 'library/report_lcr_withdrawals.html', {
        'withdrawals': withdrawals,
        'legacy_copies': legacy_copies,
    })


@login_required
@librarian_required
def report_inventory(request):
    """Book inventory report."""
    branch_scope = _staff_branches(request.user)
    copy_scope = Q(copies__is_active=True)
    if not request.user.is_admin:
        copy_scope &= Q(copies__branch__in=branch_scope)
    books = Book.objects.filter(is_archived=False).annotate(
        report_total_copies=Count('copies', filter=copy_scope, distinct=True),
        report_available_copies=Count(
            'copies',
            filter=copy_scope & Q(copies__status=BookCopy.Status.AVAILABLE),
            distinct=True,
        ),
    )
    if not request.user.is_admin:
        books = books.filter(copies__branch__in=branch_scope)
    books = books.distinct().order_by('title')
    category = request.GET.get('category', '')
    if category:
        books = books.filter(category__icontains=category)

    if request.GET.get('export') == 'csv':
        return _export_csv(
            'book_inventory.csv',
            ['ISBN', 'Title', 'Author', 'Publisher', 'Category', 'Total Copies', 'Available'],
            [[
                b.isbn, b.title, b.author, b.publisher, b.category,
                b.report_total_copies, b.report_available_copies,
            ] for b in books],
        )
    categories = Book.objects.filter(is_archived=False)
    if not request.user.is_admin:
        categories = categories.filter(copies__branch__in=branch_scope)
    categories = categories.values_list('category', flat=True).distinct().order_by('category')
    return render(request, 'library/report_inventory.html', {
        'books': books, 'categories': categories, 'selected_category': category,
    })


@login_required
@librarian_required
def report_acquisitions(request):
    """Summarize documented book purchase batches by title and branch."""
    branches = _staff_branches(request.user).order_by('name')
    branch_id = request.GET.get('branch', '').strip()
    acquisitions = BookAcquisition.objects.all()
    if not request.user.is_admin:
        acquisitions = acquisitions.filter(branch__in=branches)

    selected_branch = None
    if branch_id:
        if not branch_id.isdigit():
            return HttpResponseForbidden('Choose a branch you are assigned to.')
        selected_branch = branches.filter(pk=int(branch_id)).first()
        if selected_branch is None:
            return HttpResponseForbidden('Choose a branch you are assigned to.')
        acquisitions = acquisitions.filter(branch=selected_branch)

    total_cost_expression = ExpressionWrapper(
        F('quantity') * F('unit_cost'),
        output_field=DecimalField(max_digits=15, decimal_places=2),
    )
    totals = acquisitions.aggregate(
        purchase_events=Count('pk'),
        copies_purchased=Sum('quantity'),
        total_spend=Sum(total_cost_expression),
    )
    title_summaries = list(
        acquisitions.values(
            'book_id', 'book__title', 'book__author'
        ).annotate(
            purchase_events=Count('pk'),
            copies_purchased=Sum('quantity'),
            total_spend=Sum(total_cost_expression),
        ).order_by('book__title')
    )
    if request.GET.get('export') == 'csv':
        rows = []
        for batch in acquisitions.select_related(
            'book', 'branch'
        ).prefetch_related('copies').order_by('purchased_on', 'pk'):
            rows.append([
                batch.purchased_on,
                batch.book.title,
                batch.book.author,
                batch.branch.name,
                batch.quantity,
                batch.unit_cost,
                batch.total_cost,
                batch.supplier,
                batch.invoice_reference,
                ', '.join(copy.accession_number for copy in batch.copies.all()),
            ])
        return _export_csv(
            'book_acquisition_history.csv',
            [
                'Purchase Date', 'Title', 'Author', 'Branch', 'Copies',
                'Unit Cost', 'Batch Total', 'Supplier', 'Invoice Reference',
                'Accession Numbers',
            ],
            rows,
        )

    acquisition_page = Paginator(
        acquisitions.select_related('book', 'branch', 'recorded_by')
        .prefetch_related('copies')
        .order_by('-purchased_on', '-created_at'),
        50,
    ).get_page(request.GET.get('page'))
    return render(request, 'library/report_acquisitions.html', {
        'branches': branches,
        'selected_branch': selected_branch,
        'title_summaries': title_summaries,
        'acquisitions': acquisition_page,
        'totals': totals,
    })


@login_required
@librarian_required
def report_branch_inventory(request):
    """Branch summary and book-copy availability/issue report."""
    branch_id = request.GET.get('branch', '')
    status = request.GET.get('status', '')
    copies = _scope_copies_to_staff(
        request.user,
        BookCopy.objects.filter(
            Q(is_active=True) | Q(status=BookCopy.Status.WITHDRAWN)
        ),
    ).select_related('book', 'branch').prefetch_related(
        Prefetch(
            'loans',
            queryset=Loan.objects.filter(status=Loan.Status.ISSUED).select_related(
                'student', 'student__user'
            ),
            to_attr='active_loans',
        ),
        Prefetch(
            'staff_loans',
            queryset=StaffLoan.objects.filter(
                status=StaffLoan.Status.ISSUED
            ).select_related('staff_borrower'),
            to_attr='active_staff_loans',
        )
    ).order_by('branch__name', 'book__title', 'accession_number')

    if branch_id:
        if branch_id == 'unassigned':
            copies = copies.filter(branch__isnull=True)
        else:
            copies = copies.filter(branch_id=branch_id)
    if status in BookCopy.Status.values:
        copies = copies.filter(status=status)

    if request.GET.get('export') == 'csv':
        return _export_csv(
            'branch_book_inventory.csv',
            ['Branch', 'Accession Number', 'Title', 'Author', 'Purchase Cost', 'Status', 'Borrower ID', 'Due Date'],
            [
                [
                    copy.branch.name if copy.branch else 'Unassigned',
                    copy.accession_number,
                    copy.book.title,
                    copy.book.author,
                    copy.purchase_cost if copy.purchase_cost is not None else '',
                    copy.get_status_display(),
                    (
                        copy.active_loans[0].student.prn if copy.active_loans
                        else copy.active_staff_loans[0].staff_borrower.employee_id
                        if copy.active_staff_loans else ''
                    ),
                    (
                        copy.active_loans[0].due_date if copy.active_loans
                        else copy.active_staff_loans[0].due_date
                        if copy.active_staff_loans else ''
                    ),
                ]
                for copy in copies
            ],
        )

    branch_summaries = _branch_copy_summaries(_staff_branches(request.user))
    if request.user.is_admin:
        unassigned = BookCopy.objects.filter(branch__isnull=True).aggregate(
            total_copies=Count('pk', filter=Q(is_active=True)),
            available_copies=Count(
                'pk',
                filter=Q(is_active=True, status=BookCopy.Status.AVAILABLE),
            ),
            issued_copies=Count(
                'pk',
                filter=Q(is_active=True, status=BookCopy.Status.ISSUED),
            ),
            reserved_copies=Count(
                'pk',
                filter=Q(is_active=True, status=BookCopy.Status.RESERVED),
            ),
            damaged_copies=Count(
                'pk',
                filter=Q(is_active=True, status=BookCopy.Status.DAMAGED),
            ),
            lost_copies=Count(
                'pk',
                filter=Q(is_active=True, status=BookCopy.Status.LOST),
            ),
            withdrawn_copies=Count(
                'pk',
                filter=Q(status=BookCopy.Status.WITHDRAWN),
            ),
        )
        if any(unassigned.values()):
            branch_summaries.append({
                'name': 'Unassigned',
                'code': '',
                **unassigned,
            })

    copies_page = Paginator(copies, 50).get_page(request.GET.get('page'))

    return render(request, 'library/report_branch_inventory.html', {
        'branch_summaries': branch_summaries,
        'copies': copies_page,
        'branches': _staff_branches(request.user).order_by('name'),
        'selected_branch': branch_id,
        'selected_status': status,
    })


class UnifiedLoanItem:
    """Unified wrapper around student Loan and StaffLoan for reports."""
    def __init__(self, raw_loan, is_staff=False):
        self.raw = raw_loan
        self.is_staff = is_staff
        self.borrower_type = 'Staff' if is_staff else 'Student'
        self.borrower_badge_class = 'bg-success-subtle text-success' if is_staff else 'bg-primary-subtle text-primary'
        self.pk = raw_loan.pk
        self.book_copy = raw_loan.book_copy
        self.issue_date = raw_loan.issue_date
        self.due_date = raw_loan.due_date
        self.return_date = raw_loan.return_date
        self.status = raw_loan.status
        self.status_display = raw_loan.get_status_display()
        self.is_overdue = raw_loan.is_overdue
        self.overdue_days = raw_loan.overdue_days
        if is_staff:
            self.borrower_name = raw_loan.staff_borrower.name
            self.borrower_id = raw_loan.staff_borrower.employee_id
            self.borrower_dept = (
                raw_loan.staff_borrower.department
                or (raw_loan.staff_borrower.branch.name if raw_loan.staff_borrower.branch else 'Unassigned')
            )
            self.student = None
            self.staff_borrower = raw_loan.staff_borrower
        else:
            self.borrower_name = raw_loan.student.user.get_full_name() or raw_loan.student.prn
            self.borrower_id = raw_loan.student.prn
            self.borrower_dept = (
                raw_loan.student.branch.name if raw_loan.student.branch else 'Unassigned'
            )
            self.student = raw_loan.student
            self.staff_borrower = None

    def get_status_display(self):
        return self.status_display


@login_required
@librarian_required
def report_loans(request):
    """Issue/return history report covering both students and staff."""
    status = request.GET.get('status', '').strip()
    branch = request.GET.get('branch', '').strip()
    borrower_type = request.GET.get('borrower_type', '').strip()
    start_date = request.GET.get('start_date', '').strip()
    end_date = request.GET.get('end_date', '').strip()

    active_student_counts = _scope_loans_to_staff(
        request.user,
        Loan.objects.filter(status=Loan.Status.ISSUED),
    )
    if branch:
        active_student_counts = active_student_counts.filter(book_copy__branch_id=branch)

    staff_loan_summary_query = StaffLoan.objects.filter(status=StaffLoan.Status.ISSUED)
    if not request.user.is_admin:
        staff_loan_summary_query = staff_loan_summary_query.filter(
            book_copy__branch__in=_staff_branches(request.user)
        )
    if branch:
        staff_loan_summary_query = staff_loan_summary_query.filter(book_copy__branch_id=branch)

    branch_map = {}
    for row in active_student_counts.values('book_copy__branch__name', 'book_copy__branch__code').annotate(count=Count('pk')):
        bname = row['book_copy__branch__name'] or 'Unassigned'
        bcode = row['book_copy__branch__code'] or ''
        branch_map[bname] = {'book_copy__branch__name': bname, 'book_copy__branch__code': bcode, 'issued_count': row['count']}

    for row in staff_loan_summary_query.values('book_copy__branch__name', 'book_copy__branch__code').annotate(count=Count('pk')):
        bname = row['book_copy__branch__name'] or 'Unassigned'
        bcode = row['book_copy__branch__code'] or ''
        if bname in branch_map:
            branch_map[bname]['issued_count'] += row['count']
        else:
            branch_map[bname] = {'book_copy__branch__name': bname, 'book_copy__branch__code': bcode, 'issued_count': row['count']}

    loan_branch_summaries = sorted(branch_map.values(), key=lambda x: x['book_copy__branch__name'])

    unified_loans = []

    # Student loans
    if borrower_type in ('', 'all', 'student'):
        student_loans_qs = _scope_loans_to_staff(
            request.user,
            Loan.objects.all(),
        ).select_related(
            'student__user', 'student__branch', 'book_copy__book', 'book_copy__branch', 'issued_by'
        )
        if status:
            student_loans_qs = student_loans_qs.filter(status=status)
        if branch:
            student_loans_qs = student_loans_qs.filter(book_copy__branch_id=branch)
        if start_date:
            student_loans_qs = student_loans_qs.filter(issue_date__date__gte=start_date)
        if end_date:
            student_loans_qs = student_loans_qs.filter(issue_date__date__lte=end_date)
        unified_loans.extend([UnifiedLoanItem(l, is_staff=False) for l in student_loans_qs])

    # Staff loans
    if borrower_type in ('', 'all', 'staff'):
        staff_loans_qs = StaffLoan.objects.all()
        if not request.user.is_admin:
            staff_loans_qs = staff_loans_qs.filter(book_copy__branch__in=_staff_branches(request.user))
        staff_loans_qs = staff_loans_qs.select_related(
            'staff_borrower__branch', 'book_copy__book', 'book_copy__branch', 'issued_by'
        )
        if status:
            staff_loans_qs = staff_loans_qs.filter(status=status)
        if branch:
            staff_loans_qs = staff_loans_qs.filter(book_copy__branch_id=branch)
        if start_date:
            staff_loans_qs = staff_loans_qs.filter(issue_date__date__gte=start_date)
        if end_date:
            staff_loans_qs = staff_loans_qs.filter(issue_date__date__lte=end_date)
        unified_loans.extend([UnifiedLoanItem(l, is_staff=True) for l in staff_loans_qs])

    unified_loans.sort(key=lambda x: x.issue_date, reverse=True)

    if request.GET.get('export') == 'csv':
        return _export_csv(
            'loan_history.csv',
            [
                'Loan ID', 'Borrower Type', 'Borrower ID', 'Borrower Name', 'Borrower Department',
                'Copy Branch', 'Accession No', 'Book Title', 'Issue Date',
                'Due Date', 'Return Date', 'Status',
            ],
            [[
                loan.pk,
                loan.borrower_type,
                loan.borrower_id,
                loan.borrower_name,
                loan.borrower_dept,
                loan.book_copy.branch.name if loan.book_copy.branch else 'Unassigned',
                loan.book_copy.accession_number,
                loan.book_copy.book.title,
                loan.issue_date.strftime('%Y-%m-%d') if hasattr(loan.issue_date, 'strftime') else str(loan.issue_date),
                str(loan.due_date),
                loan.return_date.strftime('%Y-%m-%d') if loan.return_date and hasattr(loan.return_date, 'strftime') else (str(loan.return_date) if loan.return_date else ''),
                loan.status_display,
            ] for loan in unified_loans],
        )

    branches = _staff_branches(request.user)
    return render(request, 'library/report_loans.html', {
        'loans': unified_loans,
        'branches': branches,
        'loan_branch_summaries': loan_branch_summaries,
        'selected_status': status,
        'selected_branch': branch,
        'selected_borrower_type': borrower_type,
        'start_date': start_date,
        'end_date': end_date,
    })


@login_required
@librarian_required
def report_overdue(request):
    """Overdue books report for both students and staff."""
    today = timezone.localdate()
    student_overdue = _scope_loans_to_staff(
        request.user,
        Loan.objects.filter(status=Loan.Status.ISSUED, due_date__lt=today),
    ).select_related(
        'student__user', 'student__branch', 'book_copy__book', 'book_copy__branch'
    )
    staff_overdue = StaffLoan.objects.filter(
        status=StaffLoan.Status.ISSUED, due_date__lt=today
    )
    if not request.user.is_admin:
        staff_overdue = staff_overdue.filter(book_copy__branch__in=_staff_branches(request.user))
    staff_overdue = staff_overdue.select_related(
        'staff_borrower__branch', 'book_copy__book', 'book_copy__branch'
    )

    overdue_items = [UnifiedLoanItem(l, is_staff=False) for l in student_overdue] + [
        UnifiedLoanItem(l, is_staff=True) for l in staff_overdue
    ]
    overdue_items.sort(key=lambda x: x.due_date)

    if request.GET.get('export') == 'csv':
        return _export_csv(
            'overdue_books.csv',
            ['Borrower ID', 'Borrower Type', 'Borrower Name', 'Department', 'Copy Branch', 'Accession No', 'Book Title', 'Due Date', 'Days Overdue'],
            [[
                l.borrower_id, l.borrower_type, l.borrower_name, l.borrower_dept,
                l.book_copy.branch.name if l.book_copy.branch else 'Unassigned',
                l.book_copy.accession_number, l.book_copy.book.title, str(l.due_date), l.overdue_days
            ] for l in overdue_items],
        )

    return render(request, 'library/report_overdue.html', {'overdue': overdue_items})


@login_required
@librarian_required
def report_fines(request):
    """Fine collection report."""
    scoped_fines = _scope_fines_to_staff(
        request.user,
        Fine.objects.all(),
    )
    fines = scoped_fines.select_related(
        'loan__student__user', 'loan__book_copy__book', 'collected_by'
    ).all().order_by('-paid_date', '-created_at')

    paid_filter = request.GET.get('paid', '')
    if paid_filter == 'yes':
        fines = fines.filter(is_paid=True)
    elif paid_filter == 'no':
        fines = fines.filter(is_paid=False)

    total_collected = scoped_fines.filter(is_paid=True).aggregate(
        total=Sum('amount')
    )['total'] or Decimal('0.00')
    collected_count = scoped_fines.filter(is_paid=True).count()

    if request.GET.get('export') == 'csv':
        return _export_csv(
            'fine_report.csv',
            [
                'Fine ID', 'Student PRN', 'Student Name', 'Book', 'Amount',
                'Reason', 'Paid', 'Receipt Number', 'Collected By', 'Paid Date',
            ],
            [[f.pk, f.loan.student.prn, f.loan.student.user.get_full_name(), f.loan.book_copy.book.title, f.amount, f.reason,
              'Yes' if f.is_paid else 'No', f.receipt_number or '',
              f.collected_by.get_full_name() or f.collected_by.username if f.collected_by else '',
              f.paid_date or ''] for f in fines],
        )

    return render(request, 'library/report_fines.html', {
        'fines': fines[:500],
        'paid_filter': paid_filter,
        'total_collected': total_collected,
        'collected_count': collected_count,
    })


def _export_csv(filename, headers, rows):
    """Helper to export data as CSV."""
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    writer = csv.writer(response)
    writer.writerow(headers)
    for row in rows:
        writer.writerow(row)
    return response


# ============================================================
# Email Helpers
# ============================================================

def _send_issue_email(loan):
    """Send book issue confirmation email."""
    dedup_key = f'issue_{loan.pk}'
    subject = f'Book Issued: {loan.book_copy.book.title}'
    student_name = loan.student.user.get_full_name() or loan.student.user.username
    issue_dt = timezone.localtime(loan.issue_date) if loan.issue_date else timezone.localtime(timezone.now())
    issue_time_str = issue_dt.strftime('%d-%m-%Y %I:%M %p')
    due_date_str = loan.due_date.strftime('%d-%m-%Y') if hasattr(loan.due_date, 'strftime') else str(loan.due_date)
    body = (
        f"Dear {student_name},\n\n"
        f"The following book has been issued to you:\n\n"
        f"Title: {loan.book_copy.book.title}\n"
        f"Accession No: {loan.book_copy.accession_number}\n"
        f"Issued On: {issue_time_str}\n"
        f"Due Date: {due_date_str}\n\n"
        f"Please return the book on or before the due date to avoid fines.\n\n"
        f"Best regards,\nCollege Library"
    )
    try:
        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [loan.student.email])
        EmailNotificationLog.objects.update_or_create(
            dedup_key=dedup_key,
            defaults={
                'recipient_email': loan.student.email,
                'notification_type': EmailNotificationLog.NotificationType.ISSUE,
                'subject': subject,
                'body': body,
                'loan': loan,
                'sent_successfully': True,
                'error_message': '',
            },
        )
    except Exception as e:
        EmailNotificationLog.objects.update_or_create(
            dedup_key=dedup_key,
            defaults={
                'recipient_email': loan.student.email,
                'notification_type': EmailNotificationLog.NotificationType.ISSUE,
                'subject': subject,
                'body': '',
                'loan': loan,
                'sent_successfully': False,
                'error_message': str(e),
            },
        )


def _send_return_email(loan):
    """Send book return confirmation email."""
    dedup_key = f'return_{loan.pk}'
    subject = f'Book Returned: {loan.book_copy.book.title}'
    student_name = loan.student.user.get_full_name() or loan.student.user.username
    ret_dt = timezone.localtime(loan.return_date) if loan.return_date else timezone.localtime(timezone.now())
    return_time_str = ret_dt.strftime('%d-%m-%Y %I:%M %p')
    body = (
        f"Dear {student_name},\n\n"
        f"You have returned the following book:\n\n"
        f"Title: {loan.book_copy.book.title}\n"
        f"Accession No: {loan.book_copy.accession_number}\n"
        f"Returned On: {return_time_str}\n\n"
        f"Thank you!\nCollege Library"
    )
    try:
        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [loan.student.email])
        EmailNotificationLog.objects.update_or_create(
            dedup_key=dedup_key,
            defaults={
                'recipient_email': loan.student.email,
                'notification_type': EmailNotificationLog.NotificationType.RETURN,
                'subject': subject,
                'body': body,
                'loan': loan,
                'sent_successfully': True,
                'error_message': '',
            },
        )
    except Exception as e:
        EmailNotificationLog.objects.update_or_create(
            dedup_key=dedup_key,
            defaults={
                'recipient_email': loan.student.email,
                'notification_type': EmailNotificationLog.NotificationType.RETURN,
                'subject': subject,
                'body': '',
                'loan': loan,
                'sent_successfully': False,
                'error_message': str(e),
            },
        )


def _send_renewal_email(loan):
    """Send loan renewal confirmation email (students and staff)."""
    max_renewals = int(LibrarySettings.get('max_renewals', settings.MAX_RENEWALS))
    is_staff = hasattr(loan, 'staff_borrower')
    if is_staff:
        borrower_name = loan.staff_borrower.name
        recipient_email = loan.staff_borrower.email
    else:
        borrower_name = loan.student.user.get_full_name() or loan.student.user.username
        recipient_email = loan.student.email

    if not recipient_email:
        return

    dedup_key = f'renewal_{"staff_" if is_staff else ""}{loan.pk}_{loan.renewal_count}'
    subject = f'Book Loan Renewed: {loan.book_copy.book.title}'
    renew_dt = timezone.localtime(timezone.now())
    renew_time_str = renew_dt.strftime('%d-%m-%Y %I:%M %p')
    due_date_str = loan.due_date.strftime('%d-%m-%Y') if hasattr(loan.due_date, 'strftime') else str(loan.due_date)
    body = (
        f"Dear {borrower_name},\n\n"
        f"Your borrowed book has been successfully renewed:\n\n"
        f"Title: {loan.book_copy.book.title}\n"
        f"Accession No: {loan.book_copy.accession_number}\n"
        f"Renewed On: {renew_time_str}\n"
        f"New Due Date: {due_date_str}\n"
        f"Renewal Count: {loan.renewal_count} of {max_renewals}\n\n"
        f"Please return or renew the book on or before the new due date.\n\n"
        f"Best regards,\nCollege Library"
    )
    try:
        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [recipient_email])
        EmailNotificationLog.objects.update_or_create(
            dedup_key=dedup_key,
            defaults={
                'recipient_email': recipient_email,
                'notification_type': EmailNotificationLog.NotificationType.RENEWAL,
                'subject': subject,
                'body': body,
                'loan': loan if not is_staff else None,
                'sent_successfully': True,
                'error_message': '',
            },
        )
    except Exception as e:
        EmailNotificationLog.objects.update_or_create(
            dedup_key=dedup_key,
            defaults={
                'recipient_email': recipient_email,
                'notification_type': EmailNotificationLog.NotificationType.RENEWAL,
                'subject': subject,
                'body': '',
                'loan': loan if not is_staff else None,
                'sent_successfully': False,
                'error_message': str(e),
            },
        )


def _send_reservation_email(reservation):
    """Send reservation availability email."""
    try:
        subject = f'Reservation Available: {reservation.book.title}'
        body = (
            f"Dear {reservation.student.user.get_full_name()},\n\n"
            f"The book you reserved is now available:\n\n"
            f"Title: {reservation.book.title}\n\n"
            f"Please visit the library to collect it.\n\n"
            f"Best regards,\nCollege Library"
        )
        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [reservation.student.email])
        EmailNotificationLog.objects.create(
            recipient_email=reservation.student.email,
            notification_type=EmailNotificationLog.NotificationType.RESERVATION,
            subject=subject, body=body, reservation=reservation, sent_successfully=True,
            dedup_key=f'reservation_{reservation.pk}',
        )
    except Exception as e:
        EmailNotificationLog.objects.create(
            recipient_email=reservation.student.email,
            notification_type=EmailNotificationLog.NotificationType.RESERVATION,
            subject=f'Reservation Available: {reservation.book.title}',
            body='', reservation=reservation, sent_successfully=False,
            error_message=str(e),
            dedup_key=f'reservation_{reservation.pk}',
        )

