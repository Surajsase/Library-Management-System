import io
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from accounts.models import Branch, StudentProfile, User, AuditLog


class BulkStudentImportTests(TestCase):
    def setUp(self):
        self.branch_aids = Branch.objects.create(name='AI & Data Science', code='AIDS')
        self.branch_cse = Branch.objects.create(name='Computer Science', code='CSE')

        self.librarian = User.objects.create_user(
            username='librarian_aids',
            email='librarian_aids@example.com',
            password='Password123!',
            role=User.Role.LIBRARIAN,
        )
        self.librarian.managed_branches.add(self.branch_aids)

        self.admin = User.objects.create_superuser(
            username='superadmin',
            email='admin@example.com',
            password='AdminPass123!',
        )

        self.student_user = User.objects.create_user(
            username='existing_student',
            email='existing@example.com',
            password='Password123!',
            role=User.Role.STUDENT,
        )
        self.student_profile = StudentProfile.objects.create(
            user=self.student_user,
            prn='EXISTING001',
            branch=self.branch_aids,
            academic_year=StudentProfile.AcademicYear.FIRST,
            email='existing@example.com',
        )

    def test_student_bulk_import_template_download(self):
        self.client.force_login(self.librarian)
        url = reverse('accounts:bulk_student_import_template')
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'text/csv; charset=utf-8')
        content = response.content.decode('utf-8')
        self.assertIn('prn,first_name,last_name,email,phone,password', content)

    def test_student_bulk_import_access_control(self):
        url = reverse('accounts:bulk_student_import')

        # Anonymous user redirected to login
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)

        # Student user redirected with permission error
        self.client.force_login(self.student_user)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertRedirects(response, reverse('library:dashboard'))

        # Librarian has access
        self.client.force_login(self.librarian)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        # Librarian only sees authorized branch
        self.assertContains(response, 'AI &amp; Data Science')
        self.assertNotContains(response, 'Computer Science')

    def test_preview_valid_csv_and_confirm_import(self):
        self.client.force_login(self.librarian)
        url = reverse('accounts:bulk_student_import')

        csv_content = (
            "prn,first_name,last_name,email,phone,password\n"
            "AIDS2026001,Aarav,Sharma,aarav.sharma@example.com,9876543210,CustomPass123!\n"
            "AIDS2026002,Diya,Patil,diya.patil@example.com,9876543211,\n"
        ).encode('utf-8')

        uploaded = SimpleUploadedFile(
            'students.csv',
            csv_content,
            content_type='text/csv'
        )

        # 1. Preview
        response = self.client.post(url, {
            'action': 'preview',
            'branch': self.branch_aids.pk,
            'academic_year': StudentProfile.AcademicYear.THIRD,
            'default_password': 'DefaultPass123!',
            'file': uploaded,
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Import Preview & Verification')
        self.assertContains(response, 'AIDS2026001')
        self.assertContains(response, 'AIDS2026002')
        self.assertContains(response, 'Confirm & Import 2 Students')

        # Check session preview
        session = self.client.session
        self.assertIn('student_bulk_import_preview', session)
        preview = session['student_bulk_import_preview']
        token = preview['token']
        self.assertEqual(len(preview['rows']), 2)
        self.assertEqual(len(preview['errors']), 0)

        # 2. Confirm Import
        confirm_response = self.client.post(url, {
            'action': 'confirm',
            'token': token,
        })
        self.assertEqual(confirm_response.status_code, 302)
        expected_redirect = f"{reverse('accounts:student_list')}?branch={self.branch_aids.pk}&year={StudentProfile.AcademicYear.THIRD}"
        self.assertRedirects(confirm_response, expected_redirect)

        # Verify DB records
        student1 = StudentProfile.objects.get(prn='AIDS2026001')
        self.assertEqual(student1.branch, self.branch_aids)
        self.assertEqual(student1.academic_year, StudentProfile.AcademicYear.THIRD)
        self.assertEqual(student1.email, 'aarav.sharma@example.com')
        self.assertEqual(student1.user.first_name, 'Aarav')
        self.assertEqual(student1.user.last_name, 'Sharma')
        self.assertEqual(student1.user.phone, '9876543210')
        self.assertEqual(student1.user.role, User.Role.STUDENT)
        self.assertTrue(student1.user.check_password('CustomPass123!'))

        student2 = StudentProfile.objects.get(prn='AIDS2026002')
        self.assertEqual(student2.branch, self.branch_aids)
        self.assertEqual(student2.academic_year, StudentProfile.AcademicYear.THIRD)
        self.assertTrue(student2.user.check_password('DefaultPass123!'))

        # Verify AuditLog created
        audit = AuditLog.objects.filter(model_name='StudentBulkImport').first()
        self.assertIsNotNone(audit)
        self.assertIn('Bulk imported 2 students', audit.description)

    def test_preview_flags_duplicates_and_validation_errors(self):
        self.client.force_login(self.librarian)
        url = reverse('accounts:bulk_student_import')

        csv_content = (
            "prn,first_name,last_name,email,phone,password\n"
            "EXISTING001,Dup,PRN,new.email@example.com,9876543210,\n"  # Duplicate PRN in DB
            "NEW001,Dup,Email,existing@example.com,9876543211,\n"       # Duplicate Email in DB
            "NEW002,,NoFirstName,valid1@example.com,9876543212,\n"      # Missing First Name
            ",Jane,NoPRN,valid2@example.com,9876543213,\n"             # Missing PRN
            "NEW003,John,Doe,notanemail,9876543214,\n"                 # Invalid Email
            "NEW004,Valid,Student,valid3@example.com,9876543215,\n"    # Valid
            "NEW004,Duplicate,WithinBatch,valid4@example.com,,\n"      # Duplicate PRN within batch
        ).encode('utf-8')

        uploaded = SimpleUploadedFile(
            'students_with_errors.csv',
            csv_content,
            content_type='text/csv'
        )

        response = self.client.post(url, {
            'action': 'preview',
            'branch': self.branch_aids.pk,
            'academic_year': StudentProfile.AcademicYear.SECOND,
            'default_password': 'DefaultPass123!',
            'file': uploaded,
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'contain validation errors and will be skipped')

        session = self.client.session
        preview = session['student_bulk_import_preview']
        # Valid row: NEW004 (first occurrence)
        self.assertEqual(len(preview['rows']), 1)
        self.assertEqual(preview['rows'][0]['prn'], 'NEW004')
        # Errors: 6 rows
        self.assertEqual(len(preview['errors']), 6)

    def test_librarian_cannot_import_to_unauthorized_branch(self):
        self.client.force_login(self.librarian)
        url = reverse('accounts:bulk_student_import')

        csv_content = "prn,first_name,last_name,email\nPRN100,Test,User,test100@example.com\n".encode('utf-8')
        uploaded = SimpleUploadedFile('test.csv', csv_content, content_type='text/csv')

        # Post with CSE branch (librarian only has AIDS)
        response = self.client.post(url, {
            'action': 'preview',
            'branch': self.branch_cse.pk,
            'academic_year': StudentProfile.AcademicYear.FIRST,
            'default_password': 'Student@123',
            'file': uploaded,
        })
        self.assertEqual(response.status_code, 200)
        # Form validation should fail because branch_cse is not in librarian's allowed_branches
        form = response.context['form']
        self.assertFalse(form.is_valid())
        self.assertIn('branch', form.errors)
