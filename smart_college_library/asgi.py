"""
ASGI config for smart_college_library project.
"""
import os
from django.core.asgi import get_asgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'smart_college_library.settings')
application = get_asgi_application()
