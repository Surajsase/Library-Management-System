from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from accounts.models import Branch, StudentProfile


class SeedBranchesCommandTests(TestCase):
    def test_academic_years_are_already_defined(self):
        output = StringIO()

        call_command('seed_branches', stdout=output)

        self.assertIn('FY (First Year)', output.getvalue())
        self.assertIn('Supply one or more --branch', output.getvalue())
        self.assertEqual(len(StudentProfile.AcademicYear.choices), 4)

    def test_explicit_branches_can_be_seeded_repeatedly(self):
        call_command('seed_branches', '--branch=Computer Science:CS')
        call_command('seed_branches', '--branch=Computer Science:CS')

        self.assertEqual(Branch.objects.count(), 1)
        self.assertEqual(Branch.objects.get().code, 'CS')

    def test_existing_code_cannot_be_silently_renamed(self):
        Branch.objects.create(name='Computer Science', code='CS')

        with self.assertRaises(CommandError):
            call_command('seed_branches', '--branch=Computing:CS')

