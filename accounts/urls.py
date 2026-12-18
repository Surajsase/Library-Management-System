from django.urls import path
from . import views

app_name = 'accounts'

urlpatterns = [
    path('login/', views.login_view, name='login'),
    path('logout/', views.logout_view, name='logout'),
    path('change-password/', views.change_password, name='change_password'),
    path('password-reset/', views.password_reset_request, name='password_reset_request'),
    path('password-reset/verify/', views.password_reset_verify, name='password_reset_verify'),
    path('password-reset/resend/', views.password_reset_resend, name='password_reset_resend'),

    # Student management
    path('students/', views.student_list, name='student_list'),
    path('students/batch-cards/', views.student_batch_cards, name='student_batch_cards'),
    path('students/register/', views.register_student, name='register_student'),
    path('students/bulk-import/', views.bulk_student_import, name='bulk_student_import'),
    path('students/bulk-import/template/', views.bulk_student_import_template, name='bulk_student_import_template'),
    path('students/<int:pk>/', views.student_detail, name='student_detail'),
    path('students/<int:pk>/card/', views.student_library_card, name='student_library_card'),
    path('my-card/', views.my_library_card, name='my_library_card'),
    path('students/<int:pk>/no-dues/', views.student_no_dues_status, name='student_no_dues_status'),
    path('students/<int:pk>/no-dues/pdf/', views.student_no_dues_pdf, name='student_no_dues_pdf'),
    path('students/<int:pk>/edit/', views.student_edit, name='student_edit'),
    path('students/<int:pk>/toggle-status/', views.toggle_student_status, name='toggle_student_status'),
    path('students/<int:pk>/delete/', views.delete_student, name='delete_student'),

    # Staff / Faculty borrower management
    path('staff/', views.staff_list, name='staff_list'),
    path('staff/create/', views.staff_create, name='staff_create'),
    path('staff/<int:pk>/', views.staff_detail, name='staff_detail'),
    path('staff/<int:pk>/edit/', views.staff_edit, name='staff_edit'),
    path('staff/<int:pk>/toggle-status/', views.toggle_staff_status, name='toggle_staff_status'),
    path('staff/<int:pk>/delete/', views.staff_delete, name='staff_delete'),

    # Librarian management (admin only)
    path('librarians/', views.librarian_list, name='librarian_list'),
    path('librarians/create/', views.librarian_create, name='librarian_create'),
    path('librarians/<int:pk>/edit/', views.librarian_edit, name='librarian_edit'),
    path('librarians/<int:pk>/toggle-status/', views.toggle_librarian_status, name='toggle_librarian_status'),

    # Audit logs
    path('audit-logs/', views.audit_log_list, name='audit_logs'),
]
