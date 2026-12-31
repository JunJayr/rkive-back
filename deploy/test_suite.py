"""CI only: keep the production password algorithm with fewer test iterations."""
import os
from pathlib import Path
import sys

from django.contrib.auth.hashers import PBKDF2PasswordHasher
from django.core.management import execute_from_command_line

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ['DJANGO_SETTINGS_MODULE'] = 'rkive.settings'
PBKDF2PasswordHasher.iterations = 12000
execute_from_command_line(['manage.py', 'test', 'users', '--noinput'])
