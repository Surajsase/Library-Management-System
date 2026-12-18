from .models import Branch


def accessible_branches(user):
    """Return all branches for admins and explicitly assigned branches for staff."""
    if user.is_admin:
        return Branch.objects.all()
    return user.managed_branches.all()


def can_access_branch(user, branch_id):
    """Check branch scope without trusting a client-supplied branch identifier."""
    if user.is_admin:
        return True
    return bool(
        branch_id
        and user.managed_branches.filter(pk=branch_id).exists()
    )
