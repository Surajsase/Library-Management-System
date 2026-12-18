from django import forms
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.password_validation import validate_password
from django.db import transaction
from .models import User, StudentProfile, Branch


class LoginForm(AuthenticationForm):
    """Styled login form."""
    username = forms.CharField(widget=forms.TextInput(attrs={
        'class': 'form-control', 'placeholder': 'Username', 'autofocus': True,
    }))
    password = forms.CharField(widget=forms.PasswordInput(attrs={
        'class': 'form-control', 'placeholder': 'Password',
    }))


class StudentRegistrationForm(forms.ModelForm):
    """Form for registering a new student (used by librarian/admin)."""
    first_name = forms.CharField(max_length=150, widget=forms.TextInput(attrs={'class': 'form-control'}))
    last_name = forms.CharField(max_length=150, widget=forms.TextInput(attrs={'class': 'form-control'}))
    password = forms.CharField(
        label='Temporary password (Optional)',
        required=False,
        help_text='Leave blank to automatically generate a unique, secure temporary password and email it to the student.',
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Leave blank to auto-generate', 'autocomplete': 'new-password'}),
    )
    phone = forms.CharField(
        max_length=15,
        required=False,
        validators=User._meta.get_field('phone').validators,
        widget=forms.TextInput(attrs={'class': 'form-control'}),
    )

    class Meta:
        model = StudentProfile
        fields = ['prn', 'email', 'branch', 'academic_year']
        widgets = {
            'prn': forms.TextInput(attrs={'class': 'form-control'}),
            'email': forms.EmailInput(attrs={'class': 'form-control', 'autocomplete': 'email'}),
            'branch': forms.Select(attrs={'class': 'form-select'}),
            'academic_year': forms.Select(attrs={'class': 'form-select'}),
        }

    def __init__(self, *args, allowed_branches=None, **kwargs):
        super().__init__(*args, **kwargs)
        if allowed_branches is not None:
            self.fields['branch'].queryset = allowed_branches.order_by('name')

    def clean_password(self):
        pwd = (self.cleaned_data.get('password') or '').strip()
        if not pwd:
            from .emails import generate_unique_student_password
            return generate_unique_student_password()
        validate_password(pwd)
        return pwd

    def clean_prn(self):
        prn = self.cleaned_data['prn'].strip()
        if User.objects.filter(username__iexact=prn).exists():
            raise forms.ValidationError(
                'This PRN is already being used as a login username. Check the student record.'
            )
        return prn

    @transaction.atomic
    def save(self, commit=True):
        profile = super().save(commit=False)
        user = User(
            username=self.cleaned_data['prn'],
            first_name=self.cleaned_data['first_name'],
            last_name=self.cleaned_data['last_name'],
            email=self.cleaned_data['email'],
            phone=self.cleaned_data.get('phone', ''),
            role=User.Role.STUDENT,
        )
        user.set_password(self.cleaned_data['password'])
        profile.user = user
        if commit:
            user.save()
            profile.save()
        return profile


class StudentUpdateForm(forms.ModelForm):
    """Form for updating student profile."""
    first_name = forms.CharField(max_length=150, widget=forms.TextInput(attrs={'class': 'form-control'}))
    last_name = forms.CharField(max_length=150, widget=forms.TextInput(attrs={'class': 'form-control'}))
    phone = forms.CharField(
        max_length=15,
        required=False,
        validators=User._meta.get_field('phone').validators,
        widget=forms.TextInput(attrs={'class': 'form-control'}),
    )

    class Meta:
        model = StudentProfile
        fields = ['branch', 'academic_year', 'email']
        widgets = {
            'email': forms.EmailInput(attrs={'class': 'form-control', 'autocomplete': 'email'}),
            'branch': forms.Select(attrs={'class': 'form-select'}),
            'academic_year': forms.Select(attrs={'class': 'form-select'}),
        }

    def __init__(self, *args, allowed_branches=None, **kwargs):
        super().__init__(*args, **kwargs)
        if allowed_branches is not None:
            self.fields['branch'].queryset = allowed_branches.order_by('name')
        if self.instance and self.instance.user:
            self.fields['first_name'].initial = self.instance.user.first_name
            self.fields['last_name'].initial = self.instance.user.last_name
            self.fields['phone'].initial = self.instance.user.phone

    @transaction.atomic
    def save(self, commit=True):
        profile = super().save(commit=False)
        user = profile.user
        user.first_name = self.cleaned_data['first_name']
        user.last_name = self.cleaned_data['last_name']
        user.phone = self.cleaned_data.get('phone', '')
        user.email = self.cleaned_data['email']
        if commit:
            user.save()
            profile.save()
        return profile


class LibrarianForm(forms.ModelForm):
    """Form for creating/editing librarian accounts."""
    password = forms.CharField(widget=forms.PasswordInput(attrs={'class': 'form-control'}), required=False)
    managed_branches = forms.ModelMultipleChoiceField(
        queryset=Branch.objects.order_by('name'),
        required=False,
        label='Authorized branches',
        help_text='Librarians can only manage operational data at selected branches.',
        widget=forms.SelectMultiple(attrs={
            'class': 'form-select',
            'size': 6,
        }),
    )

    class Meta:
        model = User
        fields = [
            'username', 'first_name', 'last_name', 'email', 'phone',
            'managed_branches',
        ]
        widgets = {
            'username': forms.TextInput(attrs={'class': 'form-control'}),
            'first_name': forms.TextInput(attrs={'class': 'form-control'}),
            'last_name': forms.TextInput(attrs={'class': 'form-control'}),
            'email': forms.EmailInput(attrs={'class': 'form-control'}),
            'phone': forms.TextInput(attrs={'class': 'form-control'}),
        }

    def save(self, commit=True):
        user = super().save(commit=False)
        user.role = User.Role.LIBRARIAN
        password = self.cleaned_data.get('password')
        if password:
            user.set_password(password)
        if commit:
            user.save()
            self.save_m2m()
        return user


class PasswordChangeForm(forms.Form):
    """Simple password change form."""
    current_password = forms.CharField(widget=forms.PasswordInput(attrs={'class': 'form-control'}))
    new_password = forms.CharField(widget=forms.PasswordInput(attrs={'class': 'form-control'}), min_length=8)
    confirm_password = forms.CharField(widget=forms.PasswordInput(attrs={'class': 'form-control'}))

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('new_password') != cleaned.get('confirm_password'):
            raise forms.ValidationError('New passwords do not match.')
        return cleaned


class StudentBulkImportForm(forms.Form):
    """Form for importing bulk students for a specific branch and academic year."""
    branch = forms.ModelChoiceField(
        queryset=Branch.objects.none(),
        widget=forms.Select(attrs={'class': 'form-select'}),
        label='Branch',
        help_text='Select the branch to which these students will be added.',
    )
    academic_year = forms.ChoiceField(
        choices=StudentProfile.AcademicYear.choices,
        widget=forms.Select(attrs={'class': 'form-select'}),
        label='Academic Year',
        help_text='Select the academic year (e.g. First Year, Second Year, etc.).',
    )
    default_password = forms.CharField(
        initial='',
        required=False,
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Leave blank to auto-generate unique passwords'}),
        label='Default Password Override (Optional)',
        help_text='Leave blank to automatically generate a unique, secure password for every student (recommended).',
    )
    file = forms.FileField(
        widget=forms.ClearableFileInput(attrs={
            'class': 'form-control',
            'accept': '.csv,.xlsx',
        }),
        label='Spreadsheet File (.csv or .xlsx)',
        help_text='Upload a CSV or Excel .xlsx file (max 5 MB, up to 1,000 rows).',
    )

    def __init__(self, *args, allowed_branches=None, **kwargs):
        super().__init__(*args, **kwargs)
        if allowed_branches is not None:
            self.fields['branch'].queryset = allowed_branches.order_by('name')
        else:
            self.fields['branch'].queryset = Branch.objects.all().order_by('name')

    def clean_default_password(self):
        pwd = (self.cleaned_data.get('default_password') or '').strip()
        if not pwd:
            return ''
        if len(pwd) < 8:
            raise forms.ValidationError('Default password must be at least 8 characters long.')
        return pwd

    def clean_file(self):
        uploaded = self.cleaned_data['file']
        extension = uploaded.name.rsplit('.', 1)[-1].lower() if '.' in uploaded.name else ''
        if extension not in {'csv', 'xlsx'}:
            raise forms.ValidationError('Upload a valid .csv or .xlsx file.')
        if uploaded.size > 5 * 1024 * 1024:
            raise forms.ValidationError('The upload must be 5 MB or smaller.')
        return uploaded


class PasswordResetRequestForm(forms.Form):
    """Form to initiate password reset via Student PRN or registered Email."""
    identifier = forms.CharField(
        label='Student PRN or Registered Email',
        widget=forms.TextInput(attrs={
            'class': 'form-control form-control-lg',
            'placeholder': 'Enter your PRN (e.g. 2023BTECS00045) or Email',
            'autofocus': True,
        }),
        help_text='A 6-digit OTP verification code will be sent to your registered Gmail address.'
    )


class PasswordResetVerifyForm(forms.Form):
    """Form to verify 6-digit OTP and set new password."""
    otp = forms.CharField(
        label='6-Digit Verification Code (OTP)',
        max_length=6,
        min_length=6,
        widget=forms.TextInput(attrs={
            'class': 'form-control form-control-lg text-center letter-spacing-lg fw-bold',
            'placeholder': '• • • • • •',
            'maxlength': '6',
            'pattern': '[0-9]{6}',
            'inputmode': 'numeric',
            'autocomplete': 'one-time-code',
            'autofocus': True,
            'style': 'letter-spacing: 0.5em; font-size: 1.5rem;',
        })
    )
    new_password = forms.CharField(
        label='New Password',
        widget=forms.PasswordInput(attrs={
            'class': 'form-control form-control-lg',
            'placeholder': 'Enter new password (min. 8 characters)',
            'autocomplete': 'new-password',
        })
    )
    confirm_password = forms.CharField(
        label='Confirm New Password',
        widget=forms.PasswordInput(attrs={
            'class': 'form-control form-control-lg',
            'placeholder': 'Re-enter new password',
            'autocomplete': 'new-password',
        })
    )

    def clean(self):
        cleaned_data = super().clean()
        p1 = cleaned_data.get('new_password')
        p2 = cleaned_data.get('confirm_password')
        if p1 and p2:
            if p1 != p2:
                self.add_error('confirm_password', 'Passwords do not match.')
            if len(p1) < 8:
                self.add_error('new_password', 'Password must be at least 8 characters long.')
        return cleaned_data


