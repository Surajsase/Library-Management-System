from django.contrib.auth.models import AbstractUser
from django.db import models
from django.core.validators import RegexValidator


class User(AbstractUser):
    """Custom user with role support."""
    class Role(models.TextChoices):
        ADMIN = 'admin', 'Administrator'
        LIBRARIAN = 'librarian', 'Librarian'
        STUDENT = 'student', 'Student'

    role = models.CharField(
        max_length=20,
        choices=Role.choices,
        default=Role.STUDENT,
    )
    phone = models.CharField(
        max_length=15,
        blank=True,
        validators=[RegexValidator(r'^\+?[0-9]{7,15}$', 'Enter a valid phone number.')],
    )
    is_active = models.BooleanField(default=True)
    managed_branches = models.ManyToManyField(
        'Branch',
        blank=True,
        related_name='librarians',
        help_text='Branches this librarian is authorized to operate.',
    )

    class Meta:
        db_table = 'users'
        ordering = ['username']

    def __str__(self):
        return f"{self.get_full_name() or self.username} ({self.get_role_display()})"

    @property
    def is_admin(self):
        return self.role == self.Role.ADMIN or self.is_superuser

    @property
    def is_librarian(self):
        return self.role == self.Role.LIBRARIAN

    @property
    def is_student(self):
        return self.role == self.Role.STUDENT and not self.is_superuser


class Branch(models.Model):
    """College branch / department."""
    name = models.CharField(max_length=200, unique=True)
    code = models.CharField(max_length=20, unique=True, help_text='Branch code e.g. 603624210')

    class Meta:
        db_table = 'branches'
        verbose_name_plural = 'Branches'
        ordering = ['name']

    def __str__(self):
        return f"{self.name} ({self.code})"


class StudentProfile(models.Model):
    """Extended profile for students."""
    class AcademicYear(models.TextChoices):
        FIRST = 'FY', 'First Year'
        SECOND = 'SY', 'Second Year'
        THIRD = 'TY', 'Third Year'
        FOURTH = 'FINAL', 'Fourth Year'

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='student_profile')
    prn = models.CharField(max_length=50, unique=True, verbose_name='PRN / Registration No.')
    branch = models.ForeignKey(Branch, on_delete=models.PROTECT, related_name='students')
    academic_year = models.CharField(max_length=10, choices=AcademicYear.choices)
    email = models.EmailField(unique=True, verbose_name='Student email')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'student_profiles'
        ordering = ['prn']

    def __str__(self):
        return f"{self.prn} — {self.user.get_full_name()}"


class AuditLog(models.Model):
    """Audit trail for important actions."""
    class ActionType(models.TextChoices):
        CREATE = 'create', 'Create'
        UPDATE = 'update', 'Update'
        DELETE = 'delete', 'Delete'
        LOGIN = 'login', 'Login'
        LOGOUT = 'logout', 'Logout'
        ISSUE = 'issue', 'Book Issued'
        RETURN = 'return', 'Book Returned'
        RENEW = 'renew', 'Book Renewed'
        FINE = 'fine', 'Fine Collected'
        OTHER = 'other', 'Other'

    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='audit_logs')
    action = models.CharField(max_length=20, choices=ActionType.choices)
    model_name = models.CharField(max_length=100, blank=True)
    object_id = models.CharField(max_length=100, blank=True)
    description = models.TextField()
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    timestamp = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'audit_logs'
        ordering = ['-timestamp']

    def __str__(self):
        return f"[{self.timestamp:%Y-%m-%d %H:%M}] {self.user} — {self.action}: {self.description[:80]}"


class PasswordResetOTP(models.Model):
    """6-digit Email OTP for student & user self-service password reset."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='password_reset_otps')
    otp_code = models.CharField(max_length=6)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    is_used = models.BooleanField(default=False)
    attempts = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = 'password_reset_otps'
        ordering = ['-created_at']

    def is_valid(self):
        from django.utils import timezone
        return not self.is_used and self.attempts < 5 and timezone.now() <= self.expires_at

    def __str__(self):
        return f"OTP for {self.user.username} (Used: {self.is_used})"

