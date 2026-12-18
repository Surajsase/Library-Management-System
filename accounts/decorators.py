from functools import wraps
from django.shortcuts import redirect
from django.contrib import messages


def role_required(*roles):
    """Decorator to restrict views to specific roles."""
    def decorator(view_func):
        @wraps(view_func)
        def wrapper(request, *args, **kwargs):
            if not request.user.is_authenticated:
                return redirect('accounts:login')
            user_role = request.user.role
            if request.user.is_superuser or user_role in roles:
                return view_func(request, *args, **kwargs)
            messages.error(request, 'You do not have permission to access this page.')
            return redirect('library:dashboard')
        return wrapper
    return decorator


def admin_required(view_func):
    """Allow only admins."""
    return role_required('admin')(view_func)


def librarian_required(view_func):
    """Allow admins and librarians."""
    return role_required('admin', 'librarian')(view_func)


def student_required(view_func):
    """Allow only students."""
    return role_required('student')(view_func)
