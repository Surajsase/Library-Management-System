from django.contrib import admin
from django import forms
from .models import (
    Book, BookAcquisition, BookCopy, CopyTransfer, CopyWithdrawal, Loan,
    Reservation, Fine, EmailNotificationLog, LibrarySettings,
)


@admin.register(Book)
class BookAdmin(admin.ModelAdmin):
    list_display = ('title', 'author', 'isbn', 'category', 'total_copies', 'available_copies', 'is_archived')
    list_filter = ('category', 'is_archived')
    search_fields = ('title', 'author', 'isbn')


@admin.register(BookCopy)
class BookCopyAdmin(admin.ModelAdmin):
    class CopyForm(forms.ModelForm):
        class Meta:
            model = BookCopy
            fields = '__all__'

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            if self.instance.pk and self.instance.status in (
                BookCopy.Status.WITHDRAWN,
                BookCopy.Status.TRANSFER_PENDING,
                BookCopy.Status.IN_TRANSIT,
            ):
                self.fields['status'].choices = [
                    (self.instance.status, self.instance.get_status_display()),
                ]
                self.fields['status'].disabled = True
                self.fields['is_active'].disabled = True
            else:
                self.fields['status'].choices = [
                    choice for choice in BookCopy.Status.choices
                    if choice[0] not in (
                        BookCopy.Status.WITHDRAWN,
                        BookCopy.Status.TRANSFER_PENDING,
                        BookCopy.Status.IN_TRANSIT,
                    )
                ]

    form = CopyForm
    list_display = ('accession_number', 'book', 'branch', 'status', 'is_active')
    list_filter = ('branch', 'status', 'is_active')
    search_fields = ('accession_number', 'book__title')


@admin.register(BookAcquisition)
class BookAcquisitionAdmin(admin.ModelAdmin):
    list_display = (
        'purchased_on', 'book', 'branch', 'quantity', 'unit_cost',
        'supplier', 'invoice_reference', 'recorded_by',
    )
    list_filter = ('branch', 'purchased_on')
    search_fields = ('book__title', 'supplier', 'invoice_reference')
    readonly_fields = (
        'book', 'branch', 'purchased_on', 'quantity', 'unit_cost',
        'supplier', 'invoice_reference', 'notes', 'recorded_by', 'created_at',
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(CopyWithdrawal)
class CopyWithdrawalAdmin(admin.ModelAdmin):
    list_display = ('lcr_number', 'accession_number', 'book_title', 'withdrawal_date', 'processed_by')
    search_fields = ('lcr_number', 'accession_number', 'book_title')
    list_filter = ('withdrawal_date',)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(CopyTransfer)
class CopyTransferAdmin(admin.ModelAdmin):
    list_display = (
        'book_copy', 'source_branch', 'destination_branch', 'status', 'requested_at',
    )
    list_filter = ('status', 'source_branch', 'destination_branch')
    search_fields = ('book_copy__accession_number', 'book_copy__book__title')
    readonly_fields = (
        'book_copy', 'source_branch', 'destination_branch', 'requested_by',
        'dispatched_by', 'received_by', 'status', 'notes', 'requested_at',
        'dispatched_at', 'received_at',
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Loan)
class LoanAdmin(admin.ModelAdmin):
    list_display = ('id', 'student', 'book_copy', 'issue_date', 'due_date', 'return_date', 'status')
    list_filter = ('status',)
    search_fields = ('student__prn', 'book_copy__accession_number')
    date_hierarchy = 'issue_date'


@admin.register(Reservation)
class ReservationAdmin(admin.ModelAdmin):
    list_display = ('student', 'book', 'reserved_date', 'status')
    list_filter = ('status',)


@admin.register(Fine)
class FineAdmin(admin.ModelAdmin):
    list_display = ('loan', 'amount', 'reason', 'is_paid', 'paid_date')
    list_filter = ('is_paid',)


@admin.register(EmailNotificationLog)
class EmailNotificationLogAdmin(admin.ModelAdmin):
    list_display = ('sent_at', 'notification_type', 'recipient_email', 'subject', 'sent_successfully')
    list_filter = ('notification_type', 'sent_successfully')
    readonly_fields = ('recipient_email', 'notification_type', 'subject', 'body', 'sent_at')


@admin.register(LibrarySettings)
class LibrarySettingsAdmin(admin.ModelAdmin):
    list_display = ('key', 'value', 'updated_at')
    search_fields = ('key',)
