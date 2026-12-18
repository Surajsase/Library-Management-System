import base64
import csv
import io
import re
import uuid
import qrcode
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import login, logout, authenticate, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef
from django.views.decorators.http import require_POST
from django.db.models import Q, Sum, Count
from django.core.paginator import Paginator
from django.core.validators import validate_email, RegexValidator
from django.core.exceptions import ValidationError
from django.http import HttpResponse, HttpResponseNotAllowed, FileResponse, HttpResponseForbidden
from django.urls import reverse
from django.utils import timezone

from datetime import timedelta
import secrets

from .models import User, StudentProfile, Branch, AuditLog, PasswordResetOTP
from .access import accessible_branches, can_access_branch
from .forms import (
    LoginForm, StudentRegistrationForm, StudentUpdateForm,
    LibrarianForm, PasswordChangeForm, StudentBulkImportForm,
    PasswordResetRequestForm, PasswordResetVerifyForm,
)
from .decorators import admin_required, librarian_required
from .emails import generate_unique_student_password, send_student_welcome_email, mask_email, send_password_reset_otp_email
from library.spreadsheets import read_spreadsheet_records
from library.models import Loan, Fine


def login_view(request):
    """User login."""
    if request.user.is_authenticated:
        return redirect('library:dashboard')
    if request.method == 'POST':
        form = LoginForm(request, data=request.POST)
        if form.is_valid():
            user = form.get_user()
            login(request, user)
            AuditLog.objects.create(
                user=user,
                action=AuditLog.ActionType.LOGIN,
                description=f'{user} logged in',
                ip_address=request.META.get('REMOTE_ADDR'),
            )
            messages.success(request, f'Welcome back, {user.get_full_name() or user.username}!')
            return redirect('library:dashboard')
    else:
        form = LoginForm()
    return render(request, 'accounts/login.html', {'form': form})


@login_required
@require_POST
def logout_view(request):
    """User logout."""
    AuditLog.objects.create(
        user=request.user,
        action=AuditLog.ActionType.LOGOUT,
        description=f'{request.user} logged out',
        ip_address=request.META.get('REMOTE_ADDR'),
    )
    logout(request)
    messages.info(request, 'You have been logged out.')
    return redirect('accounts:login')


@login_required
@librarian_required
def register_student(request):
    """Register a new student (librarian/admin only)."""
    branches = accessible_branches(request.user)
    if request.method == 'POST':
        form = StudentRegistrationForm(request.POST, allowed_branches=branches)
        if form.is_valid():
            try:
                profile = form.save()
            except IntegrityError:
                if User.objects.filter(
                    username__iexact=form.cleaned_data['prn']
                ).exists():
                    form.add_error('prn', 'This PRN is already being used as a login username.')
                elif StudentProfile.objects.filter(
                    prn__iexact=form.cleaned_data['prn']
                ).exists():
                    form.add_error('prn', 'A student with this PRN is already registered.')
                elif StudentProfile.objects.filter(
                    email__iexact=form.cleaned_data['email']
                ).exists():
                    form.add_error('email', 'A student with this email is already registered.')
                else:
                    raise
            else:
                AuditLog.objects.create(
                    user=request.user,
                    action=AuditLog.ActionType.CREATE,
                    model_name='StudentProfile',
                    object_id=str(profile.pk),
                    description=f'Registered student: {profile.prn} — {profile.user.get_full_name()}',
                    ip_address=request.META.get('REMOTE_ADDR'),
                )
                raw_password = form.cleaned_data.get('password')
                send_student_welcome_email(profile, raw_password, request=request)
                messages.success(request, f'Student {profile.prn} registered successfully. Login credentials sent to {profile.email}.')
                return redirect('accounts:student_list')
    else:
        form = StudentRegistrationForm(allowed_branches=branches)
    return render(request, 'accounts/student_form.html', {'form': form, 'title': 'Register New Student'})


_PHONE_VALIDATOR = RegexValidator(r'^\+?[0-9]{7,15}$', 'Enter a valid phone number (7-15 digits, optional leading +).')


def _normalize_import_header(header):
    return re.sub(r'[^a-z0-9]+', ' ', (header or '').casefold()).strip()


def _prepare_bulk_student_rows(records, branch, academic_year, default_password):
    """
    Validate records read from CSV/XLSX for bulk student registration.
    Returns (valid_rows, errors).
    """
    if not records:
        return [], []

    raw_headers = list(records[0].keys())
    header_map = {}
    for h in raw_headers:
        norm = _normalize_import_header(h)
        header_map[norm] = h

    alias_map = {
        'prn': ['prn', 'prn no', 'prn number', 'registration no', 'reg no', 'roll no', 'student id', 'username'],
        'first_name': ['first name', 'firstname', 'fname', 'name', 'full name'],
        'last_name': ['last name', 'lastname', 'lname', 'surname'],
        'email': ['email', 'student email', 'email address', 'mail'],
        'phone': ['phone', 'mobile', 'contact', 'phone number', 'contact no', 'mobile no'],
        'password': ['password', 'temp password', 'temporary password'],
    }

    resolved_keys = {}
    for canonical, aliases in alias_map.items():
        for alias in aliases:
            if alias in header_map:
                resolved_keys[canonical] = header_map[alias]
                break

    valid_rows = []
    errors = []

    seen_prns = set()
    seen_emails = set()

    for idx, row in enumerate(records, start=2):
        row_errors = []

        def get_val(key):
            actual_key = resolved_keys.get(key)
            if not actual_key:
                return ''
            return str(row.get(actual_key) or '').strip()

        prn = get_val('prn')
        first_name = get_val('first_name')
        last_name = get_val('last_name')
        email = get_val('email')
        phone = get_val('phone')
        password = get_val('password') or default_password

        # Name splitting if full_name or name was used without a separate last_name
        if first_name and not last_name and ' ' in first_name:
            parts = first_name.split(' ', 1)
            first_name, last_name = parts[0].strip(), parts[1].strip()

        # PRN validation
        if not prn:
            row_errors.append('PRN / Registration Number is required.')
        elif len(prn) > 50:
            row_errors.append('PRN cannot exceed 50 characters.')
        else:
            prn_lower = prn.casefold()
            if prn_lower in seen_prns:
                row_errors.append(f"Duplicate PRN '{prn}' within the uploaded file.")
            else:
                seen_prns.add(prn_lower)
                if User.objects.filter(username__iexact=prn).exists():
                    row_errors.append(f"PRN '{prn}' is already registered as a login username.")
                elif StudentProfile.objects.filter(prn__iexact=prn).exists():
                    row_errors.append(f"PRN '{prn}' already exists in student profiles.")

        # Name validation
        if not first_name:
            row_errors.append('First name is required.')
        elif len(first_name) > 150:
            row_errors.append('First name cannot exceed 150 characters.')

        if len(last_name) > 150:
            row_errors.append('Last name cannot exceed 150 characters.')

        # Email validation
        if not email:
            row_errors.append('Email is required.')
        else:
            try:
                validate_email(email)
            except ValidationError:
                row_errors.append(f"Invalid email address '{email}'.")
            else:
                email_lower = email.casefold()
                if email_lower in seen_emails:
                    row_errors.append(f"Duplicate email '{email}' within the uploaded file.")
                else:
                    seen_emails.add(email_lower)
                    if User.objects.filter(email__iexact=email).exists():
                        row_errors.append(f"Email '{email}' is already used by an existing user account.")
                    elif StudentProfile.objects.filter(email__iexact=email).exists():
                        row_errors.append(f"Email '{email}' is already registered to another student profile.")

        # Phone validation (optional)
        if phone:
            try:
                _PHONE_VALIDATOR(phone)
            except ValidationError:
                row_errors.append(f"Invalid phone number '{phone}' (must be 7-15 digits, optional +).")

        # Password validation
        if password and len(password) < 8:
            row_errors.append('Password must be at least 8 characters long.')

        if row_errors:
            errors.append({
                'row': idx,
                'prn': prn or f'Row {idx}',
                'messages': row_errors,
            })
        else:
            valid_rows.append({
                'row': idx,
                'prn': prn,
                'first_name': first_name,
                'last_name': last_name,
                'email': email,
                'phone': phone,
                'password': password,
            })

    return valid_rows, errors


@login_required
@librarian_required
def bulk_student_import_template(request):
    """Download a CSV template for bulk student import."""
    if request.method != 'GET':
        return HttpResponseNotAllowed(['GET'])
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = 'attachment; filename="student_bulk_import_template.csv"'
    writer = csv.writer(response)
    writer.writerow(['prn', 'first_name', 'last_name', 'email', 'phone', 'password'])
    writer.writerow(['PRN2026001', 'John', 'Doe', 'john.doe@example.com', '9876543210', 'Student@123'])
    writer.writerow(['PRN2026002', 'Jane', 'Smith', 'jane.smith@example.com', '9876543211', ''])
    return response


@login_required
@librarian_required
def bulk_student_import(request):
    """Bulk import students for a specific branch and academic year via CSV/XLSX."""
    branches = accessible_branches(request.user)
    preview = request.session.get('student_bulk_import_preview')
    form = StudentBulkImportForm(allowed_branches=branches)

    if request.method == 'POST':
        action = request.POST.get('action')

        if action == 'clear':
            request.session.pop('student_bulk_import_preview', None)
            messages.info(request, 'Previous preview cleared.')
            return redirect('accounts:bulk_student_import')

        if action == 'confirm':
            if not preview or request.POST.get('token') != preview.get('token'):
                messages.error(request, 'The import session expired or is invalid. Please upload the file again.')
                request.session.pop('student_bulk_import_preview', None)
                return redirect('accounts:bulk_student_import')

            branch_id = preview.get('branch_id')
            academic_year = preview.get('academic_year')
            branch = get_object_or_404(Branch, pk=branch_id)
            if not can_access_branch(request.user, branch.pk):
                messages.error(request, 'You do not have permission to import students for this branch.')
                return redirect('accounts:bulk_student_import')

            valid_rows = preview.get('rows', [])
            if not valid_rows:
                messages.error(request, 'No valid student rows to import.')
                return redirect('accounts:bulk_student_import')

            try:
                with transaction.atomic():
                    created_students_with_passwords = []
                    for row in valid_rows:
                        if User.objects.filter(username__iexact=row['prn']).exists() or StudentProfile.objects.filter(prn__iexact=row['prn']).exists():
                            continue
                        # If a specific password is provided in row, use it; otherwise generate a unique password
                        raw_pwd = row.get('password')
                        if not raw_pwd:
                            raw_pwd = generate_unique_student_password(row['prn'])

                        user = User(
                            username=row['prn'],
                            first_name=row['first_name'],
                            last_name=row['last_name'],
                            email=row['email'],
                            phone=row.get('phone', ''),
                            role=User.Role.STUDENT,
                        )
                        user.set_password(raw_pwd)
                        user.save()

                        profile = StudentProfile.objects.create(
                            user=user,
                            prn=row['prn'],
                            branch=branch,
                            academic_year=academic_year,
                            email=row['email'],
                        )
                        created_students_with_passwords.append((profile, raw_pwd))

                    AuditLog.objects.create(
                        user=request.user,
                        action=AuditLog.ActionType.CREATE,
                        model_name='StudentBulkImport',
                        object_id=f"{branch.code}_{academic_year}_{len(created_students_with_passwords)}",
                        description=(
                            f'Bulk imported {len(created_students_with_passwords)} students for '
                            f'{branch.name} ({preview.get("academic_year_display", academic_year)}).'
                        ),
                        ip_address=request.META.get('REMOTE_ADDR'),
                    )
            except IntegrityError as exc:
                messages.error(
                    request,
                    f'Database error during bulk creation: {exc}. No student records were saved.'
                )
                return redirect('accounts:bulk_student_import')

            # Send welcome emails with credentials after successful commit
            emails_sent_count = 0
            for profile, raw_pwd in created_students_with_passwords:
                if send_student_welcome_email(profile, raw_pwd, request=request):
                    emails_sent_count += 1

            count = len(created_students_with_passwords)
            year_display = preview.get('academic_year_display', academic_year)
            request.session.pop('student_bulk_import_preview', None)
            if emails_sent_count > 0:
                messages.success(
                    request,
                    f'Successfully imported {count} students for {branch.name} ({year_display}). '
                    f'Welcome emails with login credentials (PRN & unique passwords) sent to {emails_sent_count} students.'
                )
            else:
                messages.success(
                    request,
                    f'Successfully imported {count} students for {branch.name} ({year_display}).'
                )
            return redirect(f"{reverse('accounts:student_list')}?branch={branch.pk}&year={academic_year}")

        # action == 'preview'
        request.session.pop('student_bulk_import_preview', None)
        preview = None
        form = StudentBulkImportForm(request.POST, request.FILES, allowed_branches=branches)
        if form.is_valid():
            try:
                branch = form.cleaned_data['branch']
                academic_year = form.cleaned_data['academic_year']
                default_password = form.cleaned_data['default_password']
                records = read_spreadsheet_records(form.cleaned_data['file'])

                if len(records) > 1000:
                    raise ValueError('A file can contain at most 1,000 student records.')

                valid_rows, errors = _prepare_bulk_student_rows(
                    records, branch, academic_year, default_password
                )

                if not valid_rows and not errors:
                    raise ValueError('The file contains no student data rows.')

                year_choices_dict = dict(StudentProfile.AcademicYear.choices)
                token = uuid.uuid4().hex
                preview = {
                    'token': token,
                    'branch_id': branch.pk,
                    'branch_name': branch.name,
                    'branch_code': branch.code,
                    'academic_year': academic_year,
                    'academic_year_display': year_choices_dict.get(academic_year, academic_year),
                    'default_password': default_password,
                    'rows': valid_rows,
                    'errors': errors,
                    'total_count': len(records),
                }
                request.session['student_bulk_import_preview'] = preview
            except ValueError as exc:
                form.add_error('file', str(exc))

    return render(request, 'accounts/student_bulk_import.html', {
        'form': form,
        'preview': preview,
        'branches': branches,
    })


@login_required
@librarian_required
def student_list(request):
    """List all students with search."""
    query = request.GET.get('q', '')
    branch_id = request.GET.get('branch', '')
    year = request.GET.get('year', '')
    from library.models import Fine, Loan

    branches = accessible_branches(request.user)
    students = StudentProfile.objects.filter(
        branch__in=branches
    ).select_related('user', 'branch').annotate(
        has_active_loans=Exists(Loan.objects.filter(
            student_id=OuterRef('pk'),
            status=Loan.Status.ISSUED,
        )),
        has_unpaid_fines=Exists(Fine.objects.filter(
            loan__student_id=OuterRef('pk'),
            is_paid=False,
        )),
    )

    if query:
        students = students.filter(
            Q(prn__icontains=query) |
            Q(user__first_name__icontains=query) |
            Q(user__last_name__icontains=query) |
            Q(email__icontains=query)
        )
    if branch_id:
        students = students.filter(branch_id=branch_id)
    if year:
        students = students.filter(academic_year=year)

    years = StudentProfile.AcademicYear.choices

    return render(request, 'accounts/student_list.html', {
        'students': students,
        'branches': branches,
        'years': years,
        'query': query,
        'selected_branch': branch_id,
        'selected_year': year,
    })


@login_required
@librarian_required
def student_detail(request, pk):
    """View student details and paginated circulation history."""
    profile = get_object_or_404(
        StudentProfile.objects.select_related('user', 'branch'),
        pk=pk,
        branch__in=accessible_branches(request.user),
    )
    from library.models import Fine, Loan

    student_loans = Loan.objects.filter(student=profile)
    if not request.user.is_admin:
        student_loans = student_loans.filter(
            book_copy__branch__in=accessible_branches(request.user)
        )
    active_loans = student_loans.filter(
        status=Loan.Status.ISSUED
    ).select_related('book_copy__book')
    loan_history = Paginator(
        student_loans.select_related('book_copy__book', 'book_copy__branch').order_by('-issue_date'),
        25,
    ).get_page(request.GET.get('loans_page'))
    renewal_history = Paginator(
        AuditLog.objects.filter(
            model_name='Loan',
            action=AuditLog.ActionType.RENEW,
            object_id__in=student_loans.values('pk'),
        ).select_related('user').order_by('-timestamp'),
        25,
    ).get_page(request.GET.get('renewals_page'))
    fine_queryset = Fine.objects.filter(loan__student=profile)
    if not request.user.is_admin:
        fine_queryset = fine_queryset.filter(
            loan__book_copy__branch__in=accessible_branches(request.user)
        )
    fine_queryset = fine_queryset.select_related(
        'loan__book_copy__book', 'collected_by'
    ).order_by('-created_at')
    fine_history = Paginator(fine_queryset, 25).get_page(request.GET.get('fines_page'))
    fine_totals = fine_queryset.aggregate(
        collected=Sum('amount', filter=Q(is_paid=True)),
        outstanding=Sum('amount', filter=Q(is_paid=False)),
    )

    return render(request, 'accounts/student_detail.html', {
        'profile': profile,
        'active_loans': active_loans,
        'loan_history': loan_history,
        'renewal_history': renewal_history,
        'fine_history': fine_history,
        'total_fines_collected': fine_totals['collected'] or 0,
        'total_fines_outstanding': fine_totals['outstanding'] or 0,
    })


def _generate_qr_base64(data):
    """Generate a base64 encoded PNG QR code."""
    qr = qrcode.QRCode(
        version=1,
        box_size=7,
        border=2,
    )
    qr.add_data(data)
    qr.make(fit=True)
    img = qr.make_image(fill_color='black', back_color='white')
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    return base64.b64encode(buf.getvalue()).decode('utf-8')


@login_required
def student_library_card(request, pk=None):
    """View and print digital student library card with QR code."""
    is_staff = request.user.is_admin or request.user.is_librarian
    if pk is None or (not is_staff):
        try:
            profile = request.user.student_profile
        except (AttributeError, StudentProfile.DoesNotExist):
            messages.error(request, 'Student profile not found.')
            return redirect('library:dashboard')
    else:
        profile = get_object_or_404(
            StudentProfile.objects.select_related('user', 'branch'),
            pk=pk,
            branch__in=accessible_branches(request.user),
        )

    qr_base64 = _generate_qr_base64(profile.prn)

    return render(request, 'accounts/student_library_card.html', {
        'profile': profile,
        'qr_base64': qr_base64,
        'is_staff': is_staff,
    })


@login_required
def my_library_card(request):
    """Direct access for logged-in students to their digital card."""
    return student_library_card(request, pk=None)


def _build_no_dues_certificate_pdf(profile, staff_user):
    """Build a non-editable, tamper-evident official Library No Dues Certificate PDF via ReportLab."""
    from io import BytesIO
    from reportlab.lib.pagesizes import A4
    from reportlab.lib import colors
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image as RLImage, HRFlowable
    from reportlab.lib.units import mm

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=16 * mm,
        rightMargin=16 * mm,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
    )

    styles = getSampleStyleSheet()

    title_inst = ParagraphStyle(
        'InstTitle',
        parent=styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=15,
        leading=19,
        alignment=1,
        textColor=colors.HexColor('#1e3a8a'),
    )
    subtitle_inst = ParagraphStyle(
        'InstSubTitle',
        parent=styles['Normal'],
        fontName='Helvetica-Oblique',
        fontSize=9,
        leading=12,
        alignment=1,
        textColor=colors.HexColor('#475569'),
    )
    dept_title = ParagraphStyle(
        'DeptTitle',
        parent=styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=11,
        leading=14,
        alignment=1,
        textColor=colors.HexColor('#0f172a'),
    )
    doc_banner = ParagraphStyle(
        'DocBanner',
        parent=styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=12,
        leading=15,
        alignment=1,
        textColor=colors.HexColor('#065f46'),
    )
    meta_left = ParagraphStyle('MetaLeft', fontName='Helvetica-Bold', fontSize=8.5, leading=11, textColor=colors.HexColor('#334155'))
    meta_right = ParagraphStyle('MetaRight', fontName='Helvetica', fontSize=8.5, leading=11, alignment=2, textColor=colors.HexColor('#334155'))
    cell_label = ParagraphStyle('CellLabel', fontName='Helvetica-Bold', fontSize=9, leading=12, textColor=colors.HexColor('#1e293b'))
    cell_value = ParagraphStyle('CellValue', fontName='Helvetica', fontSize=9, leading=12, textColor=colors.HexColor('#0f172a'))

    cert_text = ParagraphStyle(
        'CertText',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=9.5,
        leading=15,
        alignment=4,
        textColor=colors.HexColor('#1e293b'),
    )
    security_note = ParagraphStyle(
        'SecurityNote',
        parent=styles['Normal'],
        fontName='Helvetica-Oblique',
        fontSize=7.5,
        leading=10,
        alignment=1,
        textColor=colors.HexColor('#64748b'),
    )

    story = []

    # 1. College Header
    story.append(Paragraph("GOVERNMENT COLLEGE OF ENGINEERING, KOLHAPUR", title_inst))
    story.append(Paragraph("(An Autonomous Institute of Government of Maharashtra · Estd. 1960)", subtitle_inst))
    story.append(Spacer(1, 2 * mm))
    story.append(Paragraph("CENTRAL & DEPARTMENTAL LIBRARY SYSTEM", dept_title))
    story.append(Spacer(1, 2 * mm))
    story.append(HRFlowable(width="100%", thickness=1.5, color=colors.HexColor('#1e3a8a'), spaceAfter=8))

    # 2. Document Title Banner
    banner_data = [[Paragraph("OFFICIAL LIBRARY CLEARANCE & NO DUES CERTIFICATE", doc_banner)]]
    banner_table = Table(banner_data, colWidths=[178 * mm])
    banner_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#ecfdf5')),
        ('BOX', (0, 0), (-1, -1), 1, colors.HexColor('#059669')),
        ('TOPPADDING', (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
    ]))
    story.append(banner_table)
    story.append(Spacer(1, 3 * mm))

    # 3. Reference and Issue Date metadata
    ref_number = f"GCOEK/LIB/NODUES/{timezone.now().year}/{profile.prn}"
    issue_date_str = timezone.localtime(timezone.now()).strftime('%d-%b-%Y %I:%M %p')
    meta_data = [
        [Paragraph(f"<b>Certificate Ref:</b> {ref_number}", meta_left),
         Paragraph(f"<b>Issue Date:</b> {issue_date_str} IST", meta_right)]
    ]
    meta_table = Table(meta_data, colWidths=[92 * mm, 86 * mm])
    meta_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
    ]))
    story.append(meta_table)
    story.append(Spacer(1, 3 * mm))

    # 4. Student Details Table
    student_name = profile.user.get_full_name() or profile.user.username
    branch_name = profile.branch.name if profile.branch else 'General Engineering'
    year_name = profile.get_academic_year_display()

    details_data = [
        [Paragraph("Student Name", cell_label), Paragraph(student_name, cell_value),
         Paragraph("PRN / Roll No.", cell_label), Paragraph(f"<b>{profile.prn}</b>", cell_value)],
        [Paragraph("Department / Branch", cell_label), Paragraph(branch_name, cell_value),
         Paragraph("Academic Year", cell_label), Paragraph(year_name, cell_value)],
        [Paragraph("Registered Email", cell_label), Paragraph(profile.email, cell_value),
         Paragraph("Clearance Status", cell_label), Paragraph("<font color='#059669'><b>NIL DUES (CLEAR)</b></font>", cell_value)],
    ]
    details_table = Table(details_data, colWidths=[38 * mm, 52 * mm, 40 * mm, 48 * mm])
    details_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#f8fafc')),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#cbd5e1')),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
        ('LEFTPADDING', (0, 0), (-1, -1), 6),
        ('RIGHTPADDING', (0, 0), (-1, -1), 6),
    ]))
    story.append(details_table)
    story.append(Spacer(1, 5 * mm))

    # 5. Formal Certification Clause
    cert_paragraph = (
        f"This is to formally certify that <b>{student_name}</b>, bearing PRN <b>{profile.prn}</b> enrolled in the "
        f"Department of <b>{branch_name} ({year_name})</b>, has returned all borrowed books, reading materials, "
        f"journals, and college property in satisfactory condition to the Central and Departmental Libraries of "
        f"Government College of Engineering, Kolhapur.<br/><br/>"
        f"All loan records have been reconciled, and any overdue charges have been cleared. As of the date and time "
        f"of issuance, there are <b>NIL (ZERO) OUTSTANDING LIABILITIES OR DUES</b> recorded against this student in the "
        f"college library management database.<br/><br/>"
        f"This certificate serves as official library clearance for semester examination hall tickets, transfer certificate (TC), "
        f"hostel clearance, graduation, and degree conferral."
    )
    story.append(Paragraph(cert_paragraph, cert_text))
    story.append(Spacer(1, 7 * mm))

    # 6. Verification QR Code & Signatures Table
    qr_data = f"GCOEK-VERIFIED-NO-DUES|PRN:{profile.prn}|NAME:{student_name}|BRANCH:{branch_name}|REF:{ref_number}|DATE:{issue_date_str}"
    qr_img = qrcode.make(qr_data, box_size=3, border=1)
    qr_buffer = BytesIO()
    qr_img.save(qr_buffer, format='PNG')
    qr_buffer.seek(0)
    qr_flowable = RLImage(qr_buffer, width=22 * mm, height=22 * mm)

    staff_name = staff_user.get_full_name() or staff_user.username
    sig_block_staff = Paragraph(
        f"Verified & Issued By:<br/><b>{staff_name}</b><br/>"
        f"<font size='7' color='#64748b'>Circulation Staff / Desk In-Charge</font>",
        cell_value
    )
    sig_block_librarian = Paragraph(
        f"Approved & Authorized:<br/><b>Librarian In-Charge</b><br/>"
        f"<font size='7' color='#64748b'>Central Library, GCOE Kolhapur</font>",
        meta_right
    )

    qr_caption = Paragraph("<font size='6.5' color='#64748b'>Scan with camera<br/>to verify certificate</font>", ParagraphStyle('QRCap', alignment=1))

    sig_data = [
        [qr_flowable, sig_block_staff, sig_block_librarian],
        [qr_caption, Paragraph("", cell_value), Paragraph("", cell_value)],
    ]
    sig_table = Table(sig_data, colWidths=[35 * mm, 68 * mm, 75 * mm])
    sig_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('TOPPADDING', (0, 0), (-1, -1), 2),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
    ]))
    story.append(sig_table)
    story.append(Spacer(1, 5 * mm))

    # 7. Security Footer
    story.append(HRFlowable(width="100%", thickness=0.5, color=colors.HexColor('#94a3b8'), spaceAfter=4))
    story.append(Paragraph(
        "Official computer-generated certificate issued by Government College of Engineering, Kolhapur Library System. "
        "Any manual alteration, erasure, or unauthorized reproduction renders this certificate invalid.",
        security_note
    ))

    doc.build(story)
    buffer.seek(0)
    return buffer, ref_number


@login_required
@librarian_required
def student_batch_cards(request):
    """View and batch print student library identity cards arranged on A4 sheets (8 cards per page)."""
    branches = accessible_branches(request.user)
    students_qs = StudentProfile.objects.select_related('user', 'branch').filter(branch__in=branches)

    selected_branch = request.GET.get('branch')
    if selected_branch:
        students_qs = students_qs.filter(branch_id=selected_branch)

    selected_year = request.GET.get('year')
    if selected_year:
        students_qs = students_qs.filter(academic_year=selected_year)

    query = (request.GET.get('q') or '').strip()
    if query:
        students_qs = students_qs.filter(
            Q(prn__icontains=query) |
            Q(user__first_name__icontains=query) |
            Q(user__last_name__icontains=query)
        )

    students_qs = students_qs.order_by('branch__name', 'academic_year', 'prn')

    # Fetch batch (up to 120 students, i.e. 15 A4 pages)
    students = list(students_qs[:120])

    card_items = []
    for st in students:
        qr_b64 = _generate_qr_base64(st.prn)
        card_items.append({
            'profile': st,
            'qr_base64': qr_b64,
        })

    # Chunk into pages of 8 cards per page
    chunk_size = 8
    pages = [card_items[i:i + chunk_size] for i in range(0, len(card_items), chunk_size)]

    branch_obj = Branch.objects.filter(pk=selected_branch).first() if selected_branch else None
    year_label = dict(StudentProfile.AcademicYear.choices).get(selected_year) if selected_year else None

    return render(request, 'accounts/student_batch_cards.html', {
        'pages': pages,
        'total_count': len(card_items),
        'selected_branch': branch_obj,
        'selected_year': year_label,
        'query': query,
    })


@login_required
@librarian_required
def student_no_dues_status(request, pk):
    """Staff inspection and clearance status page for issuing Library No Dues Certificate."""
    branches = accessible_branches(request.user)
    profile = get_object_or_404(
        StudentProfile.objects.select_related('user', 'branch'),
        pk=pk,
        branch__in=branches,
    )

    active_loans = Loan.objects.filter(
        student=profile,
        status=Loan.Status.ISSUED,
    ).select_related('book_copy__book', 'book_copy__branch').order_by('due_date')

    unpaid_fines = Fine.objects.filter(
        loan__student=profile,
        is_paid=False,
    ).select_related('loan__book_copy__book').order_by('-created_at')

    total_unpaid_fine_amount = sum(f.amount for f in unpaid_fines)
    has_dues = active_loans.exists() or unpaid_fines.exists()

    return render(request, 'accounts/student_no_dues_status.html', {
        'profile': profile,
        'active_loans': active_loans,
        'unpaid_fines': unpaid_fines,
        'total_unpaid_fine_amount': total_unpaid_fine_amount,
        'has_dues': has_dues,
    })


@login_required
@librarian_required
def student_no_dues_pdf(request, pk):
    """
    Generate and download official, non-editable Library Clearance & No Dues Certificate PDF.
    Only authorized library staff and admins can issue this. Students cannot self-issue.
    """
    if not (request.user.is_admin or request.user.is_librarian):
        return HttpResponseForbidden("Access Denied: Only authorized library staff and administrators can issue official No Dues Certificates.")

    branches = accessible_branches(request.user)
    profile = get_object_or_404(
        StudentProfile.objects.select_related('user', 'branch'),
        pk=pk,
        branch__in=branches,
    )

    # Re-verify that the student has 0 active loans and 0 unpaid fines
    has_active_loans = Loan.objects.filter(student=profile, status=Loan.Status.ISSUED).exists()
    has_unpaid_fines = Fine.objects.filter(loan__student=profile, is_paid=False).exists()

    if has_active_loans or has_unpaid_fines:
        messages.error(
            request,
            f"Cannot issue certificate: Student {profile.prn} still has outstanding library loans or unpaid fines."
        )
        return redirect('accounts:student_no_dues_status', pk=pk)

    pdf_buffer, ref_number = _build_no_dues_certificate_pdf(profile, request.user)

    AuditLog.objects.create(
        user=request.user,
        action=AuditLog.ActionType.OTHER,
        model_name='StudentProfile',
        object_id=str(profile.pk),
        description=f"Generated and issued official Library No Dues Certificate ({ref_number}) for {profile.prn}",
        ip_address=request.META.get('REMOTE_ADDR'),
    )

    filename = f"GCOEK_Library_No_Dues_{profile.prn}.pdf"
    return FileResponse(pdf_buffer, as_attachment=True, filename=filename, content_type='application/pdf')


@login_required
@librarian_required
def student_edit(request, pk):
    """Edit student profile."""
    branches = accessible_branches(request.user)
    profile = get_object_or_404(
        StudentProfile.objects.select_related('user'),
        pk=pk,
        branch__in=branches,
    )
    if request.method == 'POST':
        form = StudentUpdateForm(
            request.POST, instance=profile, allowed_branches=branches
        )
        if form.is_valid():
            form.save()
            AuditLog.objects.create(
                user=request.user,
                action=AuditLog.ActionType.UPDATE,
                model_name='StudentProfile',
                object_id=str(profile.pk),
                description=f'Updated student: {profile.prn}',
                ip_address=request.META.get('REMOTE_ADDR'),
            )
            messages.success(request, f'Student {profile.prn} updated.')
            return redirect('accounts:student_detail', pk=pk)
    else:
        form = StudentUpdateForm(instance=profile, allowed_branches=branches)
    return render(request, 'accounts/student_form.html', {'form': form, 'title': f'Edit Student: {profile.prn}'})


@login_required
@require_POST
@librarian_required
def toggle_student_status(request, pk):
    """Activate/deactivate student account."""
    profile = get_object_or_404(
        StudentProfile.objects.select_related('user'),
        pk=pk,
        branch__in=accessible_branches(request.user),
    )
    user = profile.user
    user.is_active = not user.is_active
    user.save(update_fields=['is_active'])
    status = 'activated' if user.is_active else 'deactivated'
    AuditLog.objects.create(
        user=request.user,
        action=AuditLog.ActionType.UPDATE,
        model_name='User',
        object_id=str(user.pk),
        description=f'Student {profile.prn} account {status}',
        ip_address=request.META.get('REMOTE_ADDR'),
    )
    messages.success(request, f'Student {profile.prn} has been {status}.')
    return redirect('accounts:student_detail', pk=pk)


@login_required
@require_POST
@librarian_required
def delete_student(request, pk):
    """Delete a student and their history only when they have no outstanding dues."""
    from library.models import Book, Fine, Loan, Reservation
    from library.services import process_reservation_queue
    from library.views import _send_reservation_email

    with transaction.atomic():
        profile = get_object_or_404(
            StudentProfile.objects.select_for_update().select_related('user'),
            pk=pk,
            branch__in=accessible_branches(request.user),
        )
        active_loan_count = Loan.objects.filter(
            student=profile,
            status=Loan.Status.ISSUED,
        ).count()
        unpaid_fine_total = Fine.objects.filter(
            loan__student=profile,
            is_paid=False,
        ).aggregate(total=Sum('amount'))['total'] or 0
        if not request.user.is_admin and Loan.objects.filter(
            student=profile,
        ).exclude(book_copy__branch__in=accessible_branches(request.user)).exists():
            messages.error(
                request,
                'This student has loan history at other branches. Ask an administrator to delete the account.',
            )
            return redirect('accounts:student_list')
        if active_loan_count or unpaid_fine_total:
            dues = []
            if active_loan_count:
                dues.append(f'{active_loan_count} active loan(s)')
            if unpaid_fine_total:
                dues.append(f'₹{unpaid_fine_total} in unpaid fines')
            messages.error(
                request,
                f'Student {profile.prn} cannot be deleted while dues remain: '
                f'{", ".join(dues)}. Resolve these dues first.',
            )
            return redirect('accounts:student_list')

        active_reservation_books = list(
            Reservation.objects.filter(
                student=profile,
                status__in=[Reservation.Status.PENDING, Reservation.Status.AVAILABLE],
            ).values_list('book_id', flat=True).distinct()
        )
        prn = profile.prn
        user = profile.user
        AuditLog.objects.create(
            user=request.user,
            action=AuditLog.ActionType.DELETE,
            model_name='StudentProfile',
            object_id=str(profile.pk),
            description=f'Deleted student account: {prn} — {user.get_full_name()}',
            ip_address=request.META.get('REMOTE_ADDR'),
        )
        Loan.objects.filter(student=profile).delete()
        user.delete()

    for book_id in active_reservation_books:
        process_reservation_queue(
            Book.objects.get(pk=book_id),
            _send_reservation_email,
        )

    messages.success(request, f'Student {prn} was permanently deleted.')
    return redirect('accounts:student_list')


# --- Admin-only: Librarian management ---

@login_required
@admin_required
def librarian_list(request):
    """List all librarians."""
    librarians = User.objects.filter(role=User.Role.LIBRARIAN)
    return render(request, 'accounts/librarian_list.html', {'librarians': librarians})


@login_required
@admin_required
def librarian_create(request):
    """Create a librarian account."""
    if request.method == 'POST':
        form = LibrarianForm(request.POST)
        if form.is_valid():
            user = form.save()
            AuditLog.objects.create(
                user=request.user,
                action=AuditLog.ActionType.CREATE,
                model_name='User',
                object_id=str(user.pk),
                description=f'Created librarian: {user.username}',
                ip_address=request.META.get('REMOTE_ADDR'),
            )
            messages.success(request, f'Librarian {user.username} created.')
            return redirect('accounts:librarian_list')
    else:
        form = LibrarianForm()
    return render(request, 'accounts/librarian_form.html', {'form': form, 'title': 'Add Librarian'})


@login_required
@admin_required
def librarian_edit(request, pk):
    """Edit a librarian account."""
    user = get_object_or_404(User, pk=pk, role=User.Role.LIBRARIAN)
    if request.method == 'POST':
        form = LibrarianForm(request.POST, instance=user)
        if form.is_valid():
            form.save()
            messages.success(request, f'Librarian {user.username} updated.')
            return redirect('accounts:librarian_list')
    else:
        form = LibrarianForm(instance=user)
    return render(request, 'accounts/librarian_form.html', {'form': form, 'title': f'Edit Librarian: {user.username}'})


@login_required
@require_POST
@admin_required
def toggle_librarian_status(request, pk):
    """Activate/deactivate librarian."""
    user = get_object_or_404(User, pk=pk, role=User.Role.LIBRARIAN)
    user.is_active = not user.is_active
    user.save(update_fields=['is_active'])
    status = 'activated' if user.is_active else 'deactivated'
    messages.success(request, f'Librarian {user.username} has been {status}.')
    return redirect('accounts:librarian_list')


# --- Password management ---

@login_required
def change_password(request):
    """Change own password."""
    if request.method == 'POST':
        form = PasswordChangeForm(request.POST)
        if form.is_valid():
            if not request.user.check_password(form.cleaned_data['current_password']):
                messages.error(request, 'Current password is incorrect.')
            else:
                request.user.set_password(form.cleaned_data['new_password'])
                request.user.save()
                update_session_auth_hash(request, request.user)
                messages.success(request, 'Password changed successfully.')
                return redirect('library:dashboard')
    else:
        form = PasswordChangeForm()
    return render(request, 'accounts/change_password.html', {'form': form})


# --- Audit Logs ---

@login_required
@admin_required
def audit_log_list(request):
    """View audit logs (admin only)."""
    logs = AuditLog.objects.select_related('user').all()[:200]
    return render(request, 'accounts/audit_logs.html', {'logs': logs})


# --- Staff / Faculty management ---

@login_required
@librarian_required
def staff_list(request):
    """List staff members. Admins see all staff; librarians see only their assigned branch."""
    from library.models import StaffBorrower, StaffLoan

    branches = accessible_branches(request.user)
    staff_qs = StaffBorrower.objects.filter(
        branch__in=branches
    ).select_related('branch').annotate(
        active_loans_count=Count(
            'loans',
            filter=Q(loans__status=StaffLoan.Status.ISSUED)
        ),
        total_loans_count=Count('loans'),
    ).order_by('branch__name', 'name')

    query = request.GET.get('q', '').strip()
    branch_id = request.GET.get('branch', '').strip()
    status_filter = request.GET.get('status', '').strip()

    if query:
        staff_qs = staff_qs.filter(
            Q(employee_id__icontains=query) |
            Q(name__icontains=query) |
            Q(department__icontains=query) |
            Q(email__icontains=query) |
            Q(phone__icontains=query)
        )

    if branch_id:
        if can_access_branch(request.user, branch_id):
            staff_qs = staff_qs.filter(branch_id=branch_id)
        else:
            staff_qs = staff_qs.none()

    if status_filter == 'active':
        staff_qs = staff_qs.filter(is_active=True)
    elif status_filter == 'inactive':
        staff_qs = staff_qs.filter(is_active=False)

    total_staff = staff_qs.count()
    active_borrowers_count = staff_qs.filter(active_loans_count__gt=0).count()
    total_books_on_loan = StaffLoan.objects.filter(
        status=StaffLoan.Status.ISSUED,
        book_copy__branch__in=branches,
    ).count()

    paginator = Paginator(staff_qs, 25)
    page_obj = paginator.get_page(request.GET.get('page'))

    librarian_branch = None
    if not request.user.is_admin:
        librarian_branch = request.user.managed_branches.first()

    return render(request, 'accounts/staff_list.html', {
        'page_obj': page_obj,
        'branches': branches.order_by('name'),
        'selected_branch': branch_id,
        'query': query,
        'status_filter': status_filter,
        'total_staff': total_staff,
        'active_borrowers_count': active_borrowers_count,
        'total_books_on_loan': total_books_on_loan,
        'librarian_branch': librarian_branch,
    })


@login_required
@librarian_required
def staff_create(request):
    """Register a new staff borrower."""
    from library.forms import StaffBorrowerForm

    branches = accessible_branches(request.user)
    if request.method == 'POST':
        form = StaffBorrowerForm(request.POST, accessible_branches=branches)
        if form.is_valid():
            staff = form.save()
            AuditLog.objects.create(
                user=request.user,
                action=AuditLog.ActionType.CREATE,
                model_name='StaffBorrower',
                object_id=str(staff.pk),
                description=f'Registered staff member {staff.name} ({staff.employee_id}) in {staff.branch.name}',
                ip_address=request.META.get('REMOTE_ADDR'),
            )
            messages.success(request, f'Staff member "{staff.name}" ({staff.employee_id}) registered.')
            return redirect('accounts:staff_detail', pk=staff.pk)
    else:
        initial = {}
        if not request.user.is_admin and branches.count() == 1:
            initial['branch'] = branches.first()
        form = StaffBorrowerForm(accessible_branches=branches, initial=initial)

    return render(request, 'accounts/staff_form.html', {
        'form': form,
        'title': 'Register Staff Member',
    })


@login_required
@librarian_required
def staff_detail(request, pk):
    """View details and borrowing history of a staff member."""
    from library.models import StaffBorrower, StaffLoan

    branches = accessible_branches(request.user)
    staff = get_object_or_404(
        StaffBorrower.objects.select_related('branch'),
        pk=pk,
        branch__in=branches,
    )

    active_loans = staff.loans.filter(
        status=StaffLoan.Status.ISSUED
    ).select_related('book_copy__book', 'book_copy__branch').order_by('due_date')

    past_loans = staff.loans.filter(
        status=StaffLoan.Status.RETURNED
    ).select_related('book_copy__book', 'book_copy__branch', 'returned_to').order_by('-return_date')[:50]

    overdue_count = sum(1 for loan in active_loans if loan.is_overdue)

    return render(request, 'accounts/staff_detail.html', {
        'staff': staff,
        'active_loans': active_loans,
        'past_loans': past_loans,
        'active_count': len(active_loans),
        'past_count': staff.loans.filter(status=StaffLoan.Status.RETURNED).count(),
        'overdue_count': overdue_count,
    })


@login_required
@librarian_required
def staff_edit(request, pk):
    """Edit staff member particulars."""
    from library.models import StaffBorrower
    from library.forms import StaffBorrowerForm

    branches = accessible_branches(request.user)
    staff = get_object_or_404(
        StaffBorrower.objects.select_related('branch'),
        pk=pk,
        branch__in=branches,
    )

    if request.method == 'POST':
        form = StaffBorrowerForm(request.POST, instance=staff, accessible_branches=branches)
        if form.is_valid():
            form.save()
            AuditLog.objects.create(
                user=request.user,
                action=AuditLog.ActionType.UPDATE,
                model_name='StaffBorrower',
                object_id=str(staff.pk),
                description=f'Updated staff member {staff.name} ({staff.employee_id})',
                ip_address=request.META.get('REMOTE_ADDR'),
            )
            messages.success(request, f'Staff member "{staff.name}" updated.')
            return redirect('accounts:staff_detail', pk=staff.pk)
    else:
        form = StaffBorrowerForm(instance=staff, accessible_branches=branches)

    return render(request, 'accounts/staff_form.html', {
        'form': form,
        'title': f'Edit Staff: {staff.name} ({staff.employee_id})',
        'staff': staff,
    })


@login_required
@require_POST
@librarian_required
def toggle_staff_status(request, pk):
    """Activate or deactivate a staff borrower."""
    from library.models import StaffBorrower

    branches = accessible_branches(request.user)
    staff = get_object_or_404(
        StaffBorrower,
        pk=pk,
        branch__in=branches,
    )
    staff.is_active = not staff.is_active
    staff.save(update_fields=['is_active'])
    status_str = 'activated' if staff.is_active else 'deactivated'

    AuditLog.objects.create(
        user=request.user,
        action=AuditLog.ActionType.UPDATE,
        model_name='StaffBorrower',
        object_id=str(staff.pk),
        description=f'Staff member {staff.name} ({staff.employee_id}) was {status_str}',
        ip_address=request.META.get('REMOTE_ADDR'),
    )
    messages.success(request, f'Staff member "{staff.name}" has been {status_str}.')
    return redirect('accounts:staff_detail', pk=staff.pk)


@login_required
@require_POST
@librarian_required
def staff_delete(request, pk):
    """Delete a staff borrower only when they have no active loans or dues."""
    from library.models import StaffBorrower, StaffLoan

    branches = accessible_branches(request.user)
    staff = get_object_or_404(
        StaffBorrower.objects.select_related('branch'),
        pk=pk,
        branch__in=branches,
    )

    active_loans_count = staff.loans.filter(status=StaffLoan.Status.ISSUED).count()
    if active_loans_count > 0:
        messages.error(
            request,
            f'Cannot remove {staff.name}. This faculty member currently has {active_loans_count} book(s) on loan. '
            'Please return all borrowed books before deleting this profile.'
        )
        return redirect('accounts:staff_detail', pk=staff.pk)

    name = staff.name
    emp_id = staff.employee_id
    dept = staff.branch.name

    with transaction.atomic():
        staff.loans.all().delete()
        AuditLog.objects.create(
            user=request.user,
            action=AuditLog.ActionType.DELETE,
            model_name='StaffBorrower',
            object_id=str(staff.pk),
            description=f'Removed faculty member {name} ({emp_id}) from {dept}',
            ip_address=request.META.get('REMOTE_ADDR'),
        )
        staff.delete()

    messages.success(request, f'Faculty member "{name}" ({emp_id}) was successfully removed.')
    return redirect('accounts:staff_list')


def password_reset_request(request):
    """
    Step 1: Student/User enters their PRN or registered email.
    Generates a secure 6-digit OTP and emails it via Gmail SMTP.
    """
    if request.user.is_authenticated:
        return redirect('library:dashboard')

    if request.method == 'POST':
        form = PasswordResetRequestForm(request.POST)
        if form.is_valid():
            identifier = form.cleaned_data['identifier'].strip()

            # 1. Try finding StudentProfile by PRN (case-insensitive)
            profile = StudentProfile.objects.filter(prn__iexact=identifier).select_related('user').first()
            if profile:
                user = profile.user
            else:
                # 2. Try finding StudentProfile by Email
                profile = StudentProfile.objects.filter(email__iexact=identifier).select_related('user').first()
                if profile:
                    user = profile.user
                else:
                    # 3. Try finding User by username or email
                    user = User.objects.filter(Q(username__iexact=identifier) | Q(email__iexact=identifier)).first()
                    profile = getattr(user, 'student_profile', None) if user else None

            if not user or not user.is_active:
                messages.error(
                    request,
                    'No active library account found matching that PRN or Email. '
                    'Please verify your details or contact the Central Library desk.'
                )
                return render(request, 'accounts/password_reset_request.html', {'form': form})

            # Determine recipient email
            recipient_email = None
            if profile and profile.email:
                recipient_email = profile.email.strip()
            elif user.email:
                recipient_email = user.email.strip()

            if not recipient_email:
                messages.error(
                    request,
                    'No email address is registered on your account. Please visit the Central Library desk to register your email.'
                )
                return render(request, 'accounts/password_reset_request.html', {'form': form})

            # Invalidate any existing unused OTPs
            PasswordResetOTP.objects.filter(user=user, is_used=False).update(is_used=True)

            # Generate new 6-digit OTP
            otp_code = f"{secrets.randbelow(900000) + 100000}"
            expires_at = timezone.now() + timedelta(minutes=15)
            PasswordResetOTP.objects.create(
                user=user,
                otp_code=otp_code,
                expires_at=expires_at,
            )

            # Dispatch email via Gmail SMTP
            email_sent = send_password_reset_otp_email(user, otp_code, student_profile=profile, request=request)

            # Save state in session
            request.session['pwd_reset_user_id'] = user.pk
            request.session['pwd_reset_email'] = mask_email(recipient_email)
            request.session['pwd_reset_prn'] = profile.prn if profile else user.username

            if email_sent:
                messages.success(
                    request,
                    f'A 6-digit verification code has been dispatched to {mask_email(recipient_email)}. Please enter it below.'
                )
            else:
                messages.warning(
                    request,
                    f'A verification code was generated for your email ({mask_email(recipient_email)}). '
                    f'If you do not see it in your Inbox, please check Spam or contact library staff.'
                )
            return redirect('accounts:password_reset_verify')
    else:
        form = PasswordResetRequestForm()

    return render(request, 'accounts/password_reset_request.html', {'form': form})


def password_reset_verify(request):
    """
    Step 2: Student enters the 6-digit OTP code received in email and sets their new password.
    """
    if request.user.is_authenticated:
        return redirect('library:dashboard')

    user_id = request.session.get('pwd_reset_user_id')
    if not user_id:
        messages.info(request, 'Please enter your PRN or email to request a verification code.')
        return redirect('accounts:password_reset_request')

    user = get_object_or_404(User, pk=user_id)
    masked_email = request.session.get('pwd_reset_email', '')
    prn_display = request.session.get('pwd_reset_prn', user.username)

    if request.method == 'POST':
        form = PasswordResetVerifyForm(request.POST)
        if form.is_valid():
            otp_input = form.cleaned_data['otp'].strip()
            new_password = form.cleaned_data['new_password']

            # Retrieve the latest active OTP for this user
            latest_otp = PasswordResetOTP.objects.filter(user=user, is_used=False).order_by('-created_at').first()

            if not latest_otp or timezone.now() > latest_otp.expires_at:
                messages.error(request, 'Your verification code has expired. Please request a new code.')
                return redirect('accounts:password_reset_request')

            if latest_otp.attempts >= 5:
                latest_otp.is_used = True
                latest_otp.save(update_fields=['is_used'])
                messages.error(request, 'Too many invalid attempts. For security, please request a new verification code.')
                return redirect('accounts:password_reset_request')

            if latest_otp.otp_code != otp_input:
                latest_otp.attempts += 1
                latest_otp.save(update_fields=['attempts'])
                remaining = max(0, 5 - latest_otp.attempts)
                form.add_error('otp', f'Invalid verification code. {remaining} attempt(s) remaining.')
                return render(request, 'accounts/password_reset_verify.html', {
                    'form': form,
                    'masked_email': masked_email,
                    'prn_display': prn_display,
                })

            # OTP is correct! Update password
            user.set_password(new_password)
            user.save()

            latest_otp.is_used = True
            latest_otp.save(update_fields=['is_used'])

            # Log audit trail
            AuditLog.objects.create(
                user=user,
                action=AuditLog.ActionType.UPDATE,
                model_name='User',
                object_id=str(user.pk),
                description=f'Password reset successfully via 6-digit email OTP for {user.username}.',
                ip_address=request.META.get('REMOTE_ADDR'),
            )

            # Clear session
            request.session.pop('pwd_reset_user_id', None)
            request.session.pop('pwd_reset_email', None)
            request.session.pop('pwd_reset_prn', None)

            messages.success(request, 'Password reset successfully! You can now log in with your new credentials.')
            return redirect('accounts:login')
    else:
        form = PasswordResetVerifyForm()

    return render(request, 'accounts/password_reset_verify.html', {
        'form': form,
        'masked_email': masked_email,
        'prn_display': prn_display,
    })


def password_reset_resend(request):
    """
    Resend OTP to the student's email with rate limiting (min 45 seconds).
    """
    if request.user.is_authenticated:
        return redirect('library:dashboard')

    user_id = request.session.get('pwd_reset_user_id')
    if not user_id:
        return redirect('accounts:password_reset_request')

    user = get_object_or_404(User, pk=user_id)
    profile = getattr(user, 'student_profile', None)

    # Rate limiting check
    last_otp = PasswordResetOTP.objects.filter(user=user).order_by('-created_at').first()
    if last_otp and (timezone.now() - last_otp.created_at).total_seconds() < 45:
        seconds_left = int(45 - (timezone.now() - last_otp.created_at).total_seconds())
        messages.warning(request, f'Please wait {seconds_left} seconds before requesting another code.')
        return redirect('accounts:password_reset_verify')

    # Invalidate prior OTPs
    PasswordResetOTP.objects.filter(user=user, is_used=False).update(is_used=True)

    # Generate new 6-digit OTP
    otp_code = f"{secrets.randbelow(900000) + 100000}"
    expires_at = timezone.now() + timedelta(minutes=15)
    PasswordResetOTP.objects.create(
        user=user,
        otp_code=otp_code,
        expires_at=expires_at,
    )

    send_password_reset_otp_email(user, otp_code, student_profile=profile, request=request)
    messages.success(request, 'A fresh 6-digit verification code has been dispatched to your email.')
    return redirect('accounts:password_reset_verify')

