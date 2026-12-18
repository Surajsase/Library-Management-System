from django import forms
from django.contrib.auth.password_validation import validate_password
from django.db.models.functions import Lower
from django.utils import timezone
from accounts.models import Branch, StudentProfile, User
from .models import (
    AccreditationReport, Book, BookAcquisition, BookCopy, CopyWithdrawal,
    Fine, StaffBorrower,
)


class AccreditationReportForm(forms.ModelForm):
    class Meta:
        model = AccreditationReport
        fields = [
            'title', 'framework', 'criterion', 'branch',
            'period_start', 'period_end', 'narrative',
        ]
        widgets = {
            'title': forms.TextInput(attrs={'class': 'form-control'}),
            'framework': forms.TextInput(attrs={
                'class': 'form-control',
                'placeholder': 'e.g. NAAC, NBA, institutional review',
            }),
            'criterion': forms.TextInput(attrs={
                'class': 'form-control',
                'placeholder': 'Optional criterion or indicator',
            }),
            'branch': forms.Select(attrs={'class': 'form-select'}),
            'period_start': forms.DateInput(
                attrs={'class': 'form-control', 'type': 'date'}
            ),
            'period_end': forms.DateInput(
                attrs={'class': 'form-control', 'type': 'date'}
            ),
            'narrative': forms.Textarea(attrs={
                'class': 'form-control',
                'rows': 4,
                'placeholder': 'Context, explanation, or interpretation of this evidence',
            }),
        }

    def __init__(self, *args, accessible_branches=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['branch'].queryset = (
            accessible_branches.order_by('name')
            if accessible_branches is not None
            else Branch.objects.order_by('name')
        )
        self.fields['branch'].required = accessible_branches is not None
        self.fields['branch'].empty_label = 'All branches (administrator only)'

    def clean(self):
        cleaned_data = super().clean()
        start = cleaned_data.get('period_start')
        end = cleaned_data.get('period_end')
        if start and end and start > end:
            self.add_error('period_end', 'The end date must be on or after the start date.')
        return cleaned_data


class AccreditationEvidenceForm(forms.Form):
    caption = forms.CharField(
        required=False,
        max_length=200,
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': 'What this file supports',
        }),
    )
    file = forms.FileField(
        widget=forms.ClearableFileInput(attrs={'class': 'form-control'}),
        help_text='PDF, Excel, CSV, Word, or image file; maximum 10 MB.',
    )

    def clean_file(self):
        uploaded = self.cleaned_data['file']
        allowed_extensions = {
            '.pdf', '.xlsx', '.xls', '.csv', '.docx', '.doc',
            '.png', '.jpg', '.jpeg',
        }
        extension = '.' + uploaded.name.rsplit('.', 1)[-1].lower() if '.' in uploaded.name else ''
        if extension not in allowed_extensions:
            raise forms.ValidationError(
                'Use a PDF, Excel, CSV, Word, PNG, or JPEG evidence file.'
            )
        if uploaded.size > 10 * 1024 * 1024:
            raise forms.ValidationError('Evidence files must be 10 MB or smaller.')
        return uploaded


class BookForm(forms.ModelForm):
    """Form for adding/editing a book."""
    class Meta:
        model = Book
        fields = [
            'isbn', 'title', 'author', 'publisher', 'edition',
            'publication_year', 'category', 'shelf_number', 'location',
            'is_universal', 'applicable_branches',
            'description', 'cover_image',
        ]
        widgets = {
            'isbn': forms.TextInput(attrs={'class': 'form-control'}),
            'title': forms.TextInput(attrs={'class': 'form-control'}),
            'author': forms.TextInput(attrs={'class': 'form-control'}),
            'publisher': forms.TextInput(attrs={'class': 'form-control'}),
            'edition': forms.TextInput(attrs={'class': 'form-control'}),
            'publication_year': forms.NumberInput(attrs={'class': 'form-control'}),
            'category': forms.TextInput(attrs={'class': 'form-control'}),
            'shelf_number': forms.TextInput(attrs={'class': 'form-control'}),
            'location': forms.TextInput(attrs={'class': 'form-control'}),
            'is_universal': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'applicable_branches': forms.SelectMultiple(attrs={'class': 'form-select', 'size': 4}),
            'description': forms.Textarea(attrs={'class': 'form-control', 'rows': 3}),
            'cover_image': forms.ClearableFileInput(attrs={'class': 'form-control'}),
        }


class BookBulkImportForm(forms.Form):
    file = forms.FileField(
        widget=forms.ClearableFileInput(attrs={
            'class': 'form-control',
            'accept': '.csv,.xlsx',
        }),
        help_text='Upload a CSV or Excel .xlsx file with one physical copy per row. Maximum 5 MB.',
    )

    def clean_file(self):
        uploaded = self.cleaned_data['file']
        extension = uploaded.name.rsplit('.', 1)[-1].lower() if '.' in uploaded.name else ''
        if extension not in {'csv', 'xlsx'}:
            raise forms.ValidationError('Upload a .csv or .xlsx file.')
        if uploaded.size > 5 * 1024 * 1024:
            raise forms.ValidationError('The upload must be 5 MB or smaller.')
        return uploaded


class StaffBorrowerForm(forms.ModelForm):
    class Meta:
        model = StaffBorrower
        fields = ['employee_id', 'name', 'email', 'phone', 'department', 'branch']
        widgets = {
            'employee_id': forms.TextInput(attrs={'class': 'form-control'}),
            'name': forms.TextInput(attrs={'class': 'form-control'}),
            'email': forms.EmailInput(attrs={'class': 'form-control'}),
            'phone': forms.TelInput(attrs={
                'class': 'form-control',
                'autocomplete': 'tel',
                'placeholder': 'e.g. +919876543210',
            }),
            'department': forms.TextInput(attrs={'class': 'form-control'}),
            'branch': forms.Select(attrs={'class': 'form-select'}),
        }

    def __init__(self, *args, accessible_branches=None, **kwargs):
        super().__init__(*args, **kwargs)
        if accessible_branches is not None:
            self.fields['branch'].queryset = accessible_branches.order_by('name')


class BookCopyForm(forms.ModelForm):
    """Form for adding a physical copy."""
    class Meta:
        model = BookCopy
        fields = ['accession_number', 'branch', 'purchase_cost', 'condition_notes']
        widgets = {
            'accession_number': forms.TextInput(attrs={'class': 'form-control'}),
            'branch': forms.Select(attrs={'class': 'form-select'}),
            'purchase_cost': forms.NumberInput(attrs={'class': 'form-control', 'min': '0', 'step': '0.01'}),
            'condition_notes': forms.Textarea(attrs={'class': 'form-control', 'rows': 2}),
        }


class BookAcquisitionForm(forms.ModelForm):
    accession_numbers = forms.CharField(
        label='Accession numbers',
        help_text='Enter one accession number per line for each copy in this purchase batch.',
        widget=forms.Textarea(attrs={
            'class': 'form-control',
            'rows': 4,
            'autocomplete': 'off',
        }),
    )

    class Meta:
        model = BookAcquisition
        fields = [
            'branch', 'purchased_on', 'supplier', 'invoice_reference',
            'unit_cost', 'notes',
        ]
        widgets = {
            'branch': forms.Select(attrs={'class': 'form-select'}),
            'purchased_on': forms.DateInput(attrs={
                'class': 'form-control',
                'type': 'date',
            }),
            'supplier': forms.TextInput(attrs={'class': 'form-control'}),
            'invoice_reference': forms.TextInput(attrs={'class': 'form-control'}),
            'unit_cost': forms.NumberInput(attrs={
                'class': 'form-control',
                'min': '0',
                'step': '0.01',
            }),
            'notes': forms.Textarea(attrs={'class': 'form-control', 'rows': 3}),
        }

    def __init__(self, *args, accessible_branches=None, book=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.book = book
        self.fields['branch'].queryset = (
            accessible_branches.order_by('name')
            if accessible_branches is not None
            else Branch.objects.order_by('name')
        )
        self.fields['purchased_on'].initial = timezone.localdate()

    def clean_accession_numbers(self):
        raw_numbers = self.cleaned_data['accession_numbers']
        accession_numbers = [
            value.strip()
            for value in raw_numbers.splitlines()
            if value.strip()
        ]
        if not accession_numbers:
            raise forms.ValidationError('Enter at least one accession number.')
        if len(accession_numbers) > 250:
            raise forms.ValidationError('A single purchase batch can contain at most 250 copies.')

        normalized_numbers = [value.casefold() for value in accession_numbers]
        if len(normalized_numbers) != len(set(normalized_numbers)):
            raise forms.ValidationError('Accession numbers must be unique within this batch.')

        existing_copies = {
            value.casefold(): (book_id, branch_id, acquisition_id)
            for value, book_id, branch_id, acquisition_id in BookCopy.objects.annotate(
                normalized_accession=Lower('accession_number')
            ).filter(
                normalized_accession__in=normalized_numbers
            ).values_list(
                'accession_number', 'book_id', 'branch_id', 'acquisition_id'
            )
        }
        branch = self.cleaned_data.get('branch')
        invalid_numbers = []
        for value in accession_numbers:
            existing = existing_copies.get(value.casefold())
            if not existing:
                continue
            book_id, branch_id, acquisition_id = existing
            if self.book is not None and book_id != self.book.pk:
                invalid_numbers.append(f'{value} belongs to another title')
            elif branch and branch_id != branch.pk:
                invalid_numbers.append(f'{value} is not currently at the selected branch')
            elif acquisition_id is not None:
                invalid_numbers.append(f'{value} is already linked to a purchase batch')
        if invalid_numbers:
            raise forms.ValidationError('; '.join(invalid_numbers[:5]))
        return accession_numbers

    def clean(self):
        cleaned_data = super().clean()
        if cleaned_data.get('accession_numbers'):
            cleaned_data['quantity'] = len(cleaned_data['accession_numbers'])
        return cleaned_data


class CopyInventoryForm(forms.ModelForm):
    """Update a copy's circulation condition without withdrawing it."""
    status = forms.ChoiceField(
        choices=[
            (BookCopy.Status.AVAILABLE, BookCopy.Status.AVAILABLE.label),
            (BookCopy.Status.DAMAGED, BookCopy.Status.DAMAGED.label),
            (BookCopy.Status.MAINTENANCE, BookCopy.Status.MAINTENANCE.label),
        ],
        widget=forms.Select(attrs={'class': 'form-select form-select-sm'}),
    )

    class Meta:
        model = BookCopy
        fields = ['status', 'condition_notes']
        widgets = {
            'condition_notes': forms.Textarea(attrs={
                'class': 'form-control form-control-sm',
                'rows': 2,
            }),
        }


class CopyTransferRequestForm(forms.Form):
    source_branch = forms.ModelChoiceField(
        queryset=Branch.objects.none(),
        widget=forms.Select(attrs={'class': 'form-select'}),
    )
    destination_branch = forms.ModelChoiceField(
        queryset=Branch.objects.order_by('name'),
        widget=forms.Select(attrs={'class': 'form-select'}),
    )
    accession_number = forms.CharField(
        max_length=50,
        label='Accession number',
        widget=forms.TextInput(attrs={'class': 'form-control'}),
    )
    notes = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={'class': 'form-control', 'rows': 2}),
    )

    def __init__(self, *args, accessible_branches=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['source_branch'].queryset = (
            accessible_branches.order_by('name')
            if accessible_branches is not None
            else Branch.objects.order_by('name')
        )

    def clean(self):
        cleaned_data = super().clean()
        source = cleaned_data.get('source_branch')
        destination = cleaned_data.get('destination_branch')
        if source and destination and source.pk == destination.pk:
            self.add_error('destination_branch', 'Choose a different destination branch.')
        return cleaned_data

    def clean_accession_number(self):
        return self.cleaned_data['accession_number'].strip()


class CopyWithdrawalForm(forms.Form):
    lcr_number = forms.CharField(
        max_length=50,
        label='LCR number',
        widget=forms.TextInput(attrs={'class': 'form-control'}),
    )
    accession_number = forms.CharField(
        max_length=50,
        label='Accession number',
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'autocomplete': 'off',
        }),
    )
    reason = forms.CharField(
        label='Withdrawal reason',
        widget=forms.Textarea(attrs={'class': 'form-control', 'rows': 3}),
    )

    def clean_lcr_number(self):
        lcr_number = self.cleaned_data['lcr_number'].strip().upper()
        if not lcr_number:
            raise forms.ValidationError('Enter an LCR number.')
        if CopyWithdrawal.objects.filter(lcr_number__iexact=lcr_number).exists():
            raise forms.ValidationError('This LCR number has already been used.')
        return lcr_number

    def clean_accession_number(self):
        accession_number = self.cleaned_data['accession_number'].strip()
        eligible_statuses = [
            BookCopy.Status.AVAILABLE,
            BookCopy.Status.DAMAGED,
            BookCopy.Status.MAINTENANCE,
        ]
        if not BookCopy.objects.filter(
            accession_number=accession_number,
            is_active=True,
            status__in=eligible_statuses,
        ).exists():
            raise forms.ValidationError(
                'Select an active copy that is available, damaged, or under maintenance.'
            )
        return accession_number

    def clean_reason(self):
        reason = self.cleaned_data['reason'].strip()
        if not reason:
            raise forms.ValidationError('Enter a reason for withdrawal.')
        return reason


class InventoryAuditForm(forms.Form):
    name = forms.CharField(
        max_length=150,
        required=False,
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': 'e.g. October 2026 stock check',
        }),
    )
    branch = forms.ModelChoiceField(
        queryset=Branch.objects.order_by('name'),
        required=False,
        empty_label='All branches',
        widget=forms.Select(attrs={'class': 'form-select'}),
    )


class InventoryAuditScanForm(forms.Form):
    accession_number = forms.CharField(
        max_length=50,
        label='Scan or enter accession number',
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': 'Scan or enter accession number',
            'autofocus': True,
            'data-scan-submit': 'true',
        }),
    )


class IssueBookForm(forms.Form):
    """Form for issuing a book to a student."""
    student_prn = forms.CharField(
        max_length=50,
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Enter Student PRN'}),
    )
    accession_number = forms.CharField(
        max_length=50,
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Enter Accession Number'}),
    )

    def clean_student_prn(self):
        return (self.cleaned_data.get('student_prn') or '').strip()

    def clean_accession_number(self):
        val = (self.cleaned_data.get('accession_number') or '').strip()
        if val.startswith('LIBRARY|') and '|' in val:
            parts = val.split('|')
            if len(parts) >= 2 and parts[1].strip():
                return parts[1].strip()
        return val


class NewIssueStudentForm(forms.Form):
    """Collect the required student record details during first-time issue."""
    def __init__(
        self, *args, student_prn='', allowed_branches=None, **kwargs
    ):
        self.student_prn = student_prn
        super().__init__(*args, **kwargs)
        if allowed_branches is not None:
            self.fields['branch'].queryset = allowed_branches.order_by('name')

    first_name = forms.CharField(
        max_length=150,
        label='First name',
        widget=forms.TextInput(attrs={'class': 'form-control', 'autocomplete': 'given-name'}),
    )
    last_name = forms.CharField(
        max_length=150,
        label='Last name',
        widget=forms.TextInput(attrs={'class': 'form-control', 'autocomplete': 'family-name'}),
    )
    email = forms.EmailField(
        label='Email',
        widget=forms.EmailInput(attrs={'class': 'form-control', 'autocomplete': 'email'}),
    )
    phone = forms.CharField(
        max_length=15,
        validators=User._meta.get_field('phone').validators,
        widget=forms.TextInput(attrs={'class': 'form-control', 'autocomplete': 'tel'}),
    )
    password = forms.CharField(
        min_length=8,
        label='Temporary password',
        validators=[validate_password],
        widget=forms.PasswordInput(attrs={
            'class': 'form-control',
            'autocomplete': 'new-password',
        }),
        help_text='Give this temporary password to the student and ask them to change it after signing in.',
    )
    branch = forms.ModelChoiceField(
        queryset=Branch.objects.order_by('name'),
        widget=forms.Select(attrs={'class': 'form-select'}),
    )
    academic_year = forms.ChoiceField(
        choices=StudentProfile.AcademicYear.choices,
        widget=forms.Select(attrs={'class': 'form-select'}),
    )

    def clean_email(self):
        email = self.cleaned_data['email'].strip()
        if StudentProfile.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError('A student is already registered with this email.')
        return email

    def clean(self):
        cleaned_data = super().clean()
        if self.student_prn and User.objects.filter(username__iexact=self.student_prn).exists():
            raise forms.ValidationError(
                'This PRN is already being used as a login username. Check the student record before issuing.'
            )
        return cleaned_data


class ReturnBookForm(forms.Form):
    """Form for returning a book."""
    accession_number = forms.CharField(
        max_length=50,
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Scan or Enter Accession Number'}),
    )

    def clean_accession_number(self):
        val = (self.cleaned_data.get('accession_number') or '').strip()
        if val.startswith('LIBRARY|') and '|' in val:
            parts = val.split('|')
            if len(parts) >= 2 and parts[1].strip():
                return parts[1].strip()
        return val


class BookSearchForm(forms.Form):
    """Form for searching books."""
    q = forms.CharField(
        required=False,
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Search by title, author, ISBN...'}),
    )
    author = forms.CharField(
        required=False,
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Author'}),
    )
    isbn = forms.CharField(
        required=False,
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'ISBN'}),
    )
    category = forms.ChoiceField(
        required=False,
        choices=(),
        widget=forms.Select(attrs={'class': 'form-select'}),
    )
    branch = forms.ModelChoiceField(
        required=False,
        queryset=Branch.objects.order_by('name'),
        empty_label='All branches',
        widget=forms.Select(attrs={'class': 'form-select'}),
    )
    available_only = forms.BooleanField(
        required=False,
        label='Available now',
        widget=forms.CheckboxInput(attrs={'class': 'form-check-input'}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        categories = Book.objects.exclude(category='').values_list(
            'category', flat=True
        ).distinct().order_by('category')
        self.fields['category'].choices = [('', 'All categories')] + [
            (category, category) for category in categories
        ]


class FineCollectionForm(forms.Form):
    """Capture the receipt number used for a fine payment."""
    receipt_number = forms.CharField(
        max_length=50,
        label='Receipt number',
        widget=forms.TextInput(attrs={
            'class': 'form-control form-control-sm',
            'placeholder': 'Enter receipt number',
            'autocomplete': 'off',
        }),
    )

    def clean_receipt_number(self):
        receipt_number = self.cleaned_data['receipt_number'].strip()
        if Fine.objects.filter(receipt_number__iexact=receipt_number).exists():
            raise forms.ValidationError('This receipt number has already been used.')
        return receipt_number
