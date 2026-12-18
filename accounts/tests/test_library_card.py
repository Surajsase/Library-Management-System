import base64
from django.test import TestCase
from django.urls import reverse

from accounts.models import Branch, StudentProfile, User
from accounts.views import _generate_qr_base64


class StudentLibraryCardTests(TestCase):
    def setUp(self):
        self.branch_aids = Branch.objects.create(name='AI & Data Science', code='AIDS')
        self.branch_cse = Branch.objects.create(name='Computer Science', code='CSE')

        self.librarian_aids = User.objects.create_user(
            username='lib_aids',
            email='lib_aids@example.com',
            password='Password123!',
            role=User.Role.LIBRARIAN,
        )
        self.librarian_aids.managed_branches.add(self.branch_aids)

        self.student_user_1 = User.objects.create_user(
            username='student001',
            first_name='Suraj',
            last_name='Sase',
            email='suraj@example.com',
            password='Password123!',
            role=User.Role.STUDENT,
        )
        self.student_1 = StudentProfile.objects.create(
            user=self.student_user_1,
            prn='PRN001',
            branch=self.branch_aids,
            academic_year=StudentProfile.AcademicYear.THIRD,
            email='suraj@example.com',
        )

        self.student_user_2 = User.objects.create_user(
            username='student002',
            first_name='Rahul',
            last_name='Patil',
            email='rahul@example.com',
            password='Password123!',
            role=User.Role.STUDENT,
        )
        self.student_2 = StudentProfile.objects.create(
            user=self.student_user_2,
            prn='PRN002',
            branch=self.branch_cse,
            academic_year=StudentProfile.AcademicYear.FIRST,
            email='rahul@example.com',
        )

    def test_qr_code_generator_returns_valid_png_base64(self):
        b64_str = _generate_qr_base64('PRN001')
        self.assertIsInstance(b64_str, str)
        self.assertTrue(len(b64_str) > 50)
        # Verify it decodes into PNG signature
        decoded = base64.b64decode(b64_str)
        self.assertTrue(decoded.startswith(b'\x89PNG\r\n\x1a\n'))

    def test_student_can_view_own_card_via_my_card_url(self):
        self.client.force_login(self.student_user_1)
        url = reverse('accounts:my_library_card')
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Digital Student Library Card')
        self.assertContains(response, 'Suraj Sase')
        self.assertContains(response, 'PRN001')
        self.assertContains(response, 'AIDS')
        self.assertContains(response, 'Third Year')
        self.assertContains(response, 'data:image/png;base64,')

    def test_librarian_can_view_accessible_student_card(self):
        self.client.force_login(self.librarian_aids)
        url = reverse('accounts:student_library_card', args=[self.student_1.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Suraj Sase')
        self.assertContains(response, 'PRN001')
        self.assertContains(response, 'Print / Save as PDF')

    def test_librarian_cannot_view_unauthorized_branch_student_card(self):
        self.client.force_login(self.librarian_aids)
        # student_2 is in CSE, librarian_aids only has AIDS
        url = reverse('accounts:student_library_card', args=[self.student_2.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 404)

    def test_student_list_has_barcode_scanner_for_prn_search(self):
        """Verify student list page contains the camera scanner button and modal for search."""
        self.client.force_login(self.librarian_aids)
        url = reverse('accounts:student_list')
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="student-search-input"')
        self.assertContains(response, 'data-barcode-scan data-target="student-search-input"')
        self.assertContains(response, 'id="cameraScannerModal"')
        self.assertContains(response, 'Scan Card')
        self.assertContains(response, 'barcode_scanner.js')
