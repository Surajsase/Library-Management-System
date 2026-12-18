"""
Management command: manage_dummy_circulation

Manage dummy issue and return data for circulation velocity charts:
- View status: python manage.py manage_dummy_circulation --status
- Disable dummy velocity in dashboard: python manage.py manage_dummy_circulation --disable
- Enable dummy velocity in dashboard: python manage.py manage_dummy_circulation --enable
"""
import re
from pathlib import Path
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = 'Toggle or delete dummy circulation velocity data for the admin dashboard'

    def add_arguments(self, parser):
        parser.add_argument('--enable', action='store_true', help='Enable dummy circulation velocity data in admin dashboard')
        parser.add_argument('--disable', action='store_true', help='Disable/remove dummy circulation velocity data from admin dashboard')
        parser.add_argument('--status', action='store_true', help='Check whether dummy circulation velocity data is enabled')

    def handle(self, *args, **options):
        views_path = Path(__file__).resolve().parent.parent.parent / 'views.py'
        if not views_path.exists():
            self.stderr.write(self.style.ERROR(f"Could not find views.py at {views_path}"))
            return

        content = views_path.read_text(encoding='utf-8')
        is_enabled = bool(re.search(r'USE_DUMMY_CIRCULATION\s*=\s*True', content))

        if options.get('status') or (not options.get('enable') and not options.get('disable')):
            status_str = self.style.SUCCESS("ENABLED (Active)") if is_enabled else self.style.WARNING("DISABLED (Inactive)")
            self.stdout.write(f"Circulation velocity dummy data is currently: {status_str}")
            self.stdout.write("Use --disable to turn it off, or --enable to activate it.")
            return

        if options.get('disable'):
            if not is_enabled:
                self.stdout.write(self.style.WARNING("Dummy circulation data is already DISABLED."))
                return
            new_content = re.sub(
                r'USE_DUMMY_CIRCULATION\s*=\s*True',
                'USE_DUMMY_CIRCULATION = False',
                content,
                count=1
            )
            views_path.write_text(new_content, encoding='utf-8')
            self.stdout.write(self.style.SUCCESS("Successfully DISABLED dummy circulation velocity data. Dashboard will now only show live database loans."))

        elif options.get('enable'):
            if is_enabled:
                self.stdout.write(self.style.WARNING("Dummy circulation data is already ENABLED."))
                return
            new_content = re.sub(
                r'USE_DUMMY_CIRCULATION\s*=\s*False',
                'USE_DUMMY_CIRCULATION = True',
                content,
                count=1
            )
            views_path.write_text(new_content, encoding='utf-8')
            self.stdout.write(self.style.SUCCESS("Successfully ENABLED dummy circulation velocity data for presentation."))
