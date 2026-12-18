"""
WSGI config for smart_college_library project.
"""
import os
from django.core.wsgi import get_wsgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'smart_college_library.settings')
application = get_wsgi_application()
