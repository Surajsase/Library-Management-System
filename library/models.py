import uuid
from django.db import models
from django.conf import settings
from django.core.validators import MinValueValidator, MaxValueValidator
from django.core.validators import RegexValidator
from django.utils import timezone
from accounts.models import Branch, StudentProfile


class Book(models.Model):
    """Master record for a book title."""
    isbn = models.CharField(max_length=20, unique=True, blank=True, null=True, verbose_name='ISBN')
    title = models.CharField(max_length=300)
    author = models.CharField(max_length=300)
    publisher = models.CharField(max_length=200, blank=True)
    edition = models.CharField(max_length=50, blank=True)
    publication_year = models.PositiveIntegerField(
        null=True, blank=True,
        validators=[MinValueValidator(1800), MaxValueValidator(2100)],
    )
    category = models.CharField(max_length=100, blank=True, db_index=True)
    shelf_number = models.CharField(max_length=50, blank=True)
    location = models.CharField(max_length=100, blank=True)
    description = models.TextField(blank=True)
    cover_image = models.ImageField(upload_to='book_covers/', blank=True, null=True)
    total_copies = models.PositiveIntegerField(default=0)
    available_copies = models.PositiveIntegerField(default=0)
    is_universal = models.BooleanField(
        default=False,
        db_index=True,
        verbose_name='Common to all branches',
        help_text='Check if this title is common to all engineering branches (e.g. First-Year subjects, GATE, soft skills).'
    )
    applicable_branches = models.ManyToManyField(
        Branch,
        blank=True,
        related_name='multidisciplinary_books',
        verbose_name='Target branches',
        help_text='Select specific branches if this title is multidisciplinary (leave blank if Common to All).'
    )
    is_archived = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'books'
        ordering = ['title']
        indexes = [
            models.Index(fields=['title']),
            models.Index(fields=['author']),
            models.Index(fields=['isbn']),
        ]

    def __str__(self):
        return f"{self.title} by {self.author}"

    def recalculate_copies(self):
        """Recalculate total and available from physical copies."""
        copies = self.copies.filter(is_active=True)
        self.total_copies = copies.count()
        self.available_copies = copies.filter(status=BookCopy.Status.AVAILABLE).count()
        self.save(update_fields=['total_copies', 'available_copies'])


class BookCopy(models.Model):
    """Individual physical copy of a book."""
    class Status(models.TextChoices):
        AVAILABLE = 'available', 'Available'
        ISSUED = 'issued', 'Issued'
        RESERVED = 'reserved', 'Reserved'
        LOST = 'lost', 'Lost'
        DAMAGED = 'damaged', 'Damaged'
        MAINTENANCE = 'maintenance', 'Under Maintenance'
        TRANSFER_PENDING = 'transfer_pending', 'Transfer Pending'
        IN_TRANSIT = 'in_transit', 'In Transit'
        WITHDRAWN = 'withdrawn', 'Withdrawn'

    book = models.ForeignKey(Book, on_delete=models.CASCADE, related_name='copies')
    acquisition = models.ForeignKey(
        'BookAcquisition',
        on_delete=models.PROTECT,
        related_name='copies',
        null=True,
        blank=True,
    )
    branch = models.ForeignKey(
        Branch,
        on_delete=models.PROTECT,
        related_name='book_copies',
        blank=True,
        null=True,
    )
    accession_number = models.CharField(max_length=50, unique=True, help_text='Unique barcode/accession number')
    purchase_cost = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.AVAILABLE, db_index=True)
    condition_notes = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    qr_code = models.ImageField(upload_to='qr_codes/', blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'book_copies'
        verbose_name_plural = 'Book copies'
        ordering = ['accession_number']

    def __str__(self):
        return f"{self.accession_number} — {self.book.title}"


class BookAcquisition(models.Model):
    """A documented purchase batch and the physical copies acquired."""
    book = models.ForeignKey(
        Book,
        on_delete=models.PROTECT,
        related_name='acquisitions',
    )
    branch = models.ForeignKey(
        Branch,
        on_delete=models.PROTECT,
        related_name='book_acquisitions',
    )
    purchased_on = models.DateField(default=timezone.localdate, db_index=True)
    quantity = models.PositiveIntegerField(validators=[MinValueValidator(1)])
    unit_cost = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(0)],
    )
    supplier = models.CharField(max_length=200, blank=True)
    invoice_reference = models.CharField(max_length=100, blank=True)
    notes = models.TextField(blank=True)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='book_acquisitions_recorded',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-purchased_on', '-created_at']
        indexes = [
            models.Index(fields=['book', 'purchased_on']),
            models.Index(fields=['branch', 'purchased_on']),
        ]

    @property
    def total_cost(self):
        return self.unit_cost * self.quantity

    def __str__(self):
        return f"{self.book.title}: {self.quantity} copies on {self.purchased_on}"


class BookContentGuide(models.Model):
    """Branch-specific learning guidance for a catalogue title."""
    book = models.ForeignKey(
        Book,
        on_delete=models.CASCADE,
        related_name='content_guides',
    )
    branch = models.ForeignKey(
        Branch,
        on_delete=models.PROTECT,
        related_name='book_content_guides',
    )
    summary = models.TextField()
    branch_usefulness = models.TextField()
    also_useful_for = models.CharField(max_length=300, blank=True)
    level = models.CharField(max_length=100, blank=True)

    class Meta:
        ordering = ['book__title', 'branch__name']
        constraints = [
            models.UniqueConstraint(
                fields=['book', 'branch'],
                name='unique_book_content_guide_per_branch',
            ),
        ]

    def __str__(self):
        return f"{self.book.title} — {self.branch.name}"


class CopyWithdrawal(models.Model):
    """LCR record for withdrawing one physical book copy."""
    lcr_number = models.CharField(max_length=50, unique=True)
    book_copy = models.OneToOneField(
        BookCopy,
        on_delete=models.PROTECT,
        related_name='lcr_withdrawal',
    )
    accession_number = models.CharField(max_length=50)
    book_title = models.CharField(max_length=300)
    withdrawal_date = models.DateField(default=timezone.localdate)
    reason = models.TextField()
    processed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='copy_withdrawals',
    )

    class Meta:
        ordering = ['-withdrawal_date', 'lcr_number']

    def __str__(self):
        return f"{self.lcr_number} — {self.accession_number}"


class CopyTransfer(models.Model):
    """Track a physical copy while it moves between library branches."""
    class Status(models.TextChoices):
        REQUESTED = 'requested', 'Requested'
        IN_TRANSIT = 'in_transit', 'In Transit'
        RECEIVED = 'received', 'Received'
        CANCELLED = 'cancelled', 'Cancelled'

    book_copy = models.ForeignKey(
        BookCopy,
        on_delete=models.PROTECT,
        related_name='transfers',
    )
    source_branch = models.ForeignKey(
        Branch,
        on_delete=models.PROTECT,
        related_name='outgoing_copy_transfers',
    )
    destination_branch = models.ForeignKey(
        Branch,
        on_delete=models.PROTECT,
        related_name='incoming_copy_transfers',
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='copy_transfers_requested',
    )
    dispatched_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='copy_transfers_dispatched',
    )
    received_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='copy_transfers_received',
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.REQUESTED,
        db_index=True,
    )
    notes = models.TextField(blank=True)
    requested_at = models.DateTimeField(auto_now_add=True)
    dispatched_at = models.DateTimeField(null=True, blank=True)
    received_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-requested_at']

    def __str__(self):
        return f"{self.book_copy.accession_number}: {self.source_branch.code} to {self.destination_branch.code}"


class AccreditationReport(models.Model):
    """Saved, reviewable snapshot of library evidence for a reporting period."""
    class Status(models.TextChoices):
        DRAFT = 'draft', 'Draft'
        SUBMITTED = 'submitted', 'Submitted for review'
        APPROVED = 'approved', 'Approved'
        NEEDS_CHANGES = 'needs_changes', 'Changes requested'

    title = models.CharField(max_length=200)
    framework = models.CharField(max_length=100)
    criterion = models.CharField(max_length=100, blank=True)
    branch = models.ForeignKey(
        Branch,
        on_delete=models.PROTECT,
        related_name='accreditation_reports',
        null=True,
        blank=True,
    )
    period_start = models.DateField()
    period_end = models.DateField()
    narrative = models.TextField(blank=True)
    metrics = models.JSONField(default=dict)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.DRAFT,
        db_index=True,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='accreditation_reports_created',
    )
    submitted_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='accreditation_reports_reviewed',
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_note = models.TextField(blank=True)
    generated_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.title} ({self.period_start} to {self.period_end})'


class AccreditationEvidence(models.Model):
    """A supporting document attached to an accreditation report."""
    report = models.ForeignKey(
        AccreditationReport,
        on_delete=models.CASCADE,
        related_name='evidence_files',
    )
    file = models.FileField(upload_to='accreditation_evidence/%Y/%m/')
    caption = models.CharField(max_length=200, blank=True)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='accreditation_evidence_uploaded',
    )
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['uploaded_at']

    def __str__(self):
        return self.caption or self.file.name.rsplit('/', 1)[-1]


class InventoryAudit(models.Model):
    """A point-in-time stock check for one branch or the whole library."""
    name = models.CharField(max_length=150)
    branch = models.ForeignKey(
        Branch,
        on_delete=models.SET_NULL,
        related_name='inventory_audits',
        blank=True,
        null=True,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='inventory_audits',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return self.name

    @property
    def is_complete(self):
        return self.completed_at is not None


class InventoryAuditItem(models.Model):
    """A snapshotted copy and its result in an inventory audit."""
    audit = models.ForeignKey(
        InventoryAudit,
        on_delete=models.CASCADE,
        related_name='items',
    )
    book_copy = models.ForeignKey(
        BookCopy,
        on_delete=models.PROTECT,
        related_name='audit_items',
    )
    accession_number = models.CharField(max_length=50)
    book_title = models.CharField(max_length=300)
    branch_name = models.CharField(max_length=200, blank=True)
    is_found = models.BooleanField(default=False)
    checked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['branch_name', 'book_title', 'accession_number']
        constraints = [
            models.UniqueConstraint(
                fields=['audit', 'book_copy'],
                name='unique_copy_per_inventory_audit',
            ),
        ]

    def __str__(self):
        return f"{self.accession_number} — {self.audit.name}"


class Loan(models.Model):
    """Book issue / borrowing transaction."""
    class Status(models.TextChoices):
        ISSUED = 'issued', 'Issued'
        RETURNED = 'returned', 'Returned'
        OVERDUE = 'overdue', 'Overdue'
        LOST = 'lost', 'Lost'

    student = models.ForeignKey(StudentProfile, on_delete=models.PROTECT, related_name='loans')
    book_copy = models.ForeignKey(BookCopy, on_delete=models.PROTECT, related_name='loans')
    issued_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, related_name='loans_issued',
    )
    returned_to = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='loans_returned',
    )
    issue_date = models.DateTimeField(auto_now_add=True)
    due_date = models.DateField()
    return_date = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.ISSUED, db_index=True)
    renewal_count = models.PositiveIntegerField(default=0)
    notes = models.TextField(blank=True)

    class Meta:
        db_table = 'loans'
        ordering = ['-issue_date']
        indexes = [
            models.Index(fields=['status', 'due_date']),
        ]

    def __str__(self):
        return f"Loan #{self.pk}: {self.book_copy.accession_number} → {self.student.prn}"

    @property
    def is_overdue(self):
        from django.utils import timezone
        if self.status == self.Status.ISSUED and self.due_date < timezone.now().date():
            return True
        return False

    @property
    def overdue_days(self):
        from django.utils import timezone
        if self.is_overdue:
            return (timezone.now().date() - self.due_date).days
        return 0


class StaffBorrower(models.Model):
    """College employee eligible to borrow library copies."""
    employee_id = models.CharField(max_length=50, unique=True)
    name = models.CharField(max_length=200)
    email = models.EmailField(blank=True)
    phone = models.CharField(
        max_length=15,
        blank=True,
        validators=[
            RegexValidator(
                r'^\+?[0-9]{7,15}$',
                'Enter a valid phone number.',
            ),
        ],
    )
    department = models.CharField(max_length=200, blank=True)
    branch = models.ForeignKey(
        Branch,
        on_delete=models.PROTECT,
        related_name='staff_borrowers',
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name', 'employee_id']

    def __str__(self):
        return f"{self.name} ({self.employee_id})"


class StaffLoan(models.Model):
    """Book issue / borrowing transaction for a college employee."""
    class Status(models.TextChoices):
        ISSUED = 'issued', 'Issued'
        RETURNED = 'returned', 'Returned'

    staff_borrower = models.ForeignKey(
        StaffBorrower,
        on_delete=models.PROTECT,
        related_name='loans',
    )
    book_copy = models.ForeignKey(
        BookCopy,
        on_delete=models.PROTECT,
        related_name='staff_loans',
    )
    issued_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='staff_loans_issued',
    )
    returned_to = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='staff_loans_returned',
    )
    issue_date = models.DateTimeField(auto_now_add=True)
    due_date = models.DateField()
    return_date = models.DateTimeField(null=True, blank=True)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.ISSUED,
        db_index=True,
    )
    renewal_count = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['due_date', '-issue_date']
        indexes = [
            models.Index(fields=['status', 'due_date']),
            models.Index(fields=['book_copy', 'status']),
        ]

    def __str__(self):
        return f"Staff loan #{self.pk}: {self.book_copy.accession_number} → {self.staff_borrower.employee_id}"

    @property
    def is_overdue(self):
        return (
            self.status == self.Status.ISSUED
            and self.due_date < timezone.localdate()
        )

    @property
    def overdue_days(self):
        if self.is_overdue:
            return (timezone.localdate() - self.due_date).days
        return 0


class Reservation(models.Model):
    """Book reservation queue."""
    class Status(models.TextChoices):
        PENDING = 'pending', 'Pending'
        AVAILABLE = 'available', 'Available for Pickup'
        FULFILLED = 'fulfilled', 'Fulfilled'
        CANCELLED = 'cancelled', 'Cancelled'
        EXPIRED = 'expired', 'Expired'

    student = models.ForeignKey(StudentProfile, on_delete=models.CASCADE, related_name='reservations')
    book = models.ForeignKey(Book, on_delete=models.CASCADE, related_name='reservations')
    reserved_date = models.DateTimeField(auto_now_add=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    notified_date = models.DateTimeField(null=True, blank=True)
    fulfilled_date = models.DateTimeField(null=True, blank=True)
    notes = models.TextField(blank=True)

    class Meta:
        db_table = 'reservations'
        ordering = ['reserved_date']

    def __str__(self):
        return f"Reservation: {self.student.prn} → {self.book.title}"


class Fine(models.Model):
    """Fine for overdue or lost books."""
    loan = models.ForeignKey(Loan, on_delete=models.CASCADE, related_name='fines')
    amount = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(0)])
    reason = models.CharField(max_length=200, default='Overdue')
    is_paid = models.BooleanField(default=False)
    receipt_number = models.CharField(max_length=50, unique=True, null=True, blank=True)
    paid_date = models.DateTimeField(null=True, blank=True)
    collected_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='fines_collected',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'fines'
        ordering = ['-created_at']

    def __str__(self):
        status = 'Paid' if self.is_paid else 'Unpaid'
        return f"Fine ₹{self.amount} ({status}) — Loan #{self.loan_id}"


class EmailNotificationLog(models.Model):
    """Log of emails sent."""
    class NotificationType(models.TextChoices):
        ISSUE = 'issue', 'Book Issued'
        DUE_ADVANCE = 'due_advance', 'Advance Due Reminder'
        DUE_REMINDER = 'due_reminder', 'Due Reminder'
        DUE_TODAY = 'due_today', 'Due Today'
        OVERDUE = 'overdue', 'Overdue Notice'
        RENEWAL = 'renewal', 'Book Renewed'
        RETURN = 'return', 'Book Returned'
        RESERVATION = 'reservation', 'Reservation Available'
        WELCOME = 'welcome', 'Student Welcome & Credentials'
        PASSWORD_RESET = 'password_reset', 'Password Reset OTP'

    recipient_email = models.EmailField()
    notification_type = models.CharField(max_length=30, choices=NotificationType.choices)
    subject = models.CharField(max_length=300)
    body = models.TextField()
    loan = models.ForeignKey(Loan, on_delete=models.SET_NULL, null=True, blank=True)
    reservation = models.ForeignKey(Reservation, on_delete=models.SET_NULL, null=True, blank=True)
    sent_successfully = models.BooleanField(default=False)
    error_message = models.TextField(blank=True)
    sent_at = models.DateTimeField(auto_now_add=True)
    # Deduplication key
    dedup_key = models.CharField(max_length=255, unique=True, blank=True, null=True)

    class Meta:
        db_table = 'email_notification_logs'
        ordering = ['-sent_at']

    def __str__(self):
        return f"[{self.notification_type}] {self.subject} → {self.recipient_email}"


class LibrarySettings(models.Model):
    """Configurable library policies stored in the database."""
    key = models.CharField(max_length=100, unique=True)
    value = models.CharField(max_length=500)
    description = models.TextField(blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'library_settings'
        verbose_name_plural = 'Library settings'

    def __str__(self):
        return f"{self.key} = {self.value}"

    @classmethod
    def get(cls, key, default=None):
        """Get a setting value by key."""
        try:
            return cls.objects.get(key=key).value
        except cls.DoesNotExist:
            return default
