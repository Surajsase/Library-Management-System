from django.urls import path
from . import views

app_name = 'library'

urlpatterns = [
    # Dashboard
    path('', views.dashboard, name='home'),
    path('dashboard/', views.dashboard, name='dashboard'),

    # Books
    path('books/', views.book_list, name='book_list'),
    path('books/add/', views.book_create, name='book_create'),
    path('books/import/', views.bulk_book_import, name='bulk_book_import'),
    path('books/import/template/', views.bulk_book_import_template, name='bulk_book_import_template'),
    path('books/archived/', views.archived_books, name='archived_books'),
    path('books/<int:pk>/', views.book_detail, name='book_detail'),
    path('books/<int:pk>/edit/', views.book_edit, name='book_edit'),
    path('books/<int:pk>/archive/', views.book_archive, name='book_archive'),
    path('books/<int:pk>/restore/', views.book_restore, name='book_restore'),
    path('books/<int:book_pk>/add-copy/', views.add_copy, name='add_copy'),
    path('books/<int:book_pk>/purchase/', views.record_book_acquisition, name='record_book_acquisition'),
    path('books/copy/<int:copy_pk>/qr/', views.print_qr, name='print_qr'),
    path('books/labels/', views.print_barcode_sheet, name='print_barcode_sheet'),
    path('books/<int:book_pk>/labels/', views.print_barcode_sheet, name='print_book_labels'),

    # Inventory management and stock audits
    path('inventory/', views.inventory_management, name='inventory_management'),
    path('operations/', views.operations_center, name='operations_center'),
    path('operations/transfers/<int:transfer_pk>/dispatch/', views.dispatch_copy_transfer, name='dispatch_copy_transfer'),
    path('operations/transfers/<int:transfer_pk>/receive/', views.receive_copy_transfer, name='receive_copy_transfer'),
    path('operations/transfers/<int:transfer_pk>/cancel/', views.cancel_copy_transfer, name='cancel_copy_transfer'),
    path('inventory/copies/<int:copy_pk>/update/', views.update_copy_inventory, name='update_copy_inventory'),
    path('inventory/withdraw/', views.withdraw_copy, name='withdraw_copy'),
    path('inventory/withdraw/confirm/', views.confirm_copy_withdrawal, name='confirm_copy_withdrawal'),
    path('inventory/audits/', views.inventory_audits, name='inventory_audits'),
    path('inventory/audits/<int:audit_pk>/', views.inventory_audit_detail, name='inventory_audit_detail'),
    path('inventory/audits/<int:audit_pk>/complete/', views.complete_inventory_audit, name='complete_inventory_audit'),

    # Issue / Return / Renew
    path('issue/', views.issue_book, name='issue_book'),
    path('staff-circulation/', views.staff_circulation, name='staff_circulation'),
    path('return/', views.return_book, name='return_book'),
    path('renewals/', views.renewal_list, name='renewal_list'),
    path('operations/branches/<int:branch_pk>/loans/', views.renewal_list, name='branch_active_loans'),
    path('notifications/', views.student_notifications, name='student_notifications'),
    path('ebook-portals/', views.ebook_portals, name='ebook_portals'),
    path('renew/<int:loan_pk>/', views.renew_book, name='renew_book'),
    path('loans/<int:loan_pk>/lost/', views.mark_loan_lost, name='mark_loan_lost'),
    path('loans/<int:loan_pk>/restore/', views.restore_lost_loan, name='restore_lost_loan'),

    # Reservations
    path('reserve/<int:book_pk>/', views.reserve_book, name='reserve_book'),
    path('reservations/', views.reservation_list, name='reservation_list'),
    path('reservations/<int:pk>/cancel/', views.cancel_reservation, name='cancel_reservation'),

    # Fines
    path('fines/', views.fine_list, name='fine_list'),
    path('fines/<int:pk>/collect/', views.collect_fine, name='collect_fine'),

    # No-dues
    path('no-dues/', views.no_dues_status, name='no_dues'),
    path('no-dues/<int:student_pk>/', views.no_dues_status, name='no_dues_student'),
    path('no-dues/certificate/', views.download_no_dues_certificate, name='download_no_dues_certificate_self'),
    path('no-dues/<int:student_pk>/certificate/', views.download_no_dues_certificate, name='download_no_dues_certificate'),

    # Reports
    path('reports/', views.reports, name='reports'),
    path('reports/demand-planning/', views.demand_planning, name='demand_planning'),
    path('reports/accreditation/', views.accreditation_studio, name='accreditation_studio'),
    path('reports/accreditation/<int:report_pk>/', views.accreditation_report_detail, name='accreditation_report_detail'),
    path('reports/accreditation/<int:report_pk>/submit/', views.submit_accreditation_report, name='submit_accreditation_report'),
    path('reports/accreditation/<int:report_pk>/review/', views.review_accreditation_report, name='review_accreditation_report'),
    path('reports/accreditation/<int:report_pk>/export/', views.accreditation_report_export, name='accreditation_report_export'),
    path('reports/accreditation/evidence/<int:evidence_pk>/download/', views.accreditation_evidence_download, name='accreditation_evidence_download'),
    path('reports/inventory/', views.report_inventory, name='report_inventory'),
    path('reports/acquisitions/', views.report_acquisitions, name='report_acquisitions'),
    path('reports/branches/', views.report_branch_inventory, name='report_branch_inventory'),
    path('reports/loans/', views.report_loans, name='report_loans'),
    path('reports/overdue/', views.report_overdue, name='report_overdue'),
    path('reports/fines/', views.report_fines, name='report_fines'),
    path('reports/lcr-withdrawals/', views.report_lcr_withdrawals, name='report_lcr_withdrawals'),
]
