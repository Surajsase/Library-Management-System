from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from .models import User, Branch, StudentProfile, AuditLog


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    list_display = ('username', 'email', 'first_name', 'last_name', 'role', 'is_active')
    list_filter = ('role', 'is_active', 'is_staff')
    fieldsets = BaseUserAdmin.fieldsets + (
        ('Library Role', {'fields': ('role', 'phone', 'managed_branches')}),
    )
    add_fieldsets = BaseUserAdmin.add_fieldsets + (
        ('Library Role', {'fields': ('role', 'phone', 'managed_branches')}),
    )


@admin.register(Branch)
class BranchAdmin(admin.ModelAdmin):
    list_display = ('name', 'code')
    search_fields = ('name', 'code')


@admin.register(StudentProfile)
class StudentProfileAdmin(admin.ModelAdmin):
    list_display = ('prn', 'user', 'branch', 'academic_year', 'email')
    list_filter = ('branch', 'academic_year')
    search_fields = ('prn', 'user__first_name', 'user__last_name', 'email')


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    list_display = ('timestamp', 'user', 'action', 'model_name', 'description')
    list_filter = ('action', 'model_name')
    search_fields = ('description', 'user__username')
    readonly_fields = ('user', 'action', 'model_name', 'object_id', 'description', 'ip_address', 'timestamp')
    date_hierarchy = 'timestamp'
