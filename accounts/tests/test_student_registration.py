from unittest.mock import patch
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from accounts.forms import StudentRegistrationForm
from accounts.models import Branch, StudentProfile, User
from library.models import Book, BookCopy, Fine, Loan, Reservation


class StudentRegistrationTests(TestCase):
    def setUp(self):
        self.branch = Branch.objects.create(name='Engineering', code='ENG')
        self.librarian = User.objects.create_user(
            username='librarian',
            email='librarian@example.com',
            password='TestPass123!',
            role=User.Role.LIBRARIAN,
        )
        self.librarian.managed_branches.add(self.branch)
        self.client.force_login(self.librarian)

    def registration_data(self, **overrides):
        data = {
            'prn': 'PRN001',
            'email': 'student@gmail.com',
            'branch': self.branch.pk,
            'academic_year': StudentProfile.AcademicYear.FIRST,
            'first_name': 'Test',
            'last_name': 'Student',
            'password': 'TestPass123!',
            'phone': '9876543210',
        }
        data.update(overrides)
        return data

    def test_prn_is_used_as_username_and_login_password_works(self):
        form = StudentRegistrationForm(self.registration_data())

        self.assertTrue(form.is_valid(), form.errors)
        student = form.save()

        self.assertEqual(student.user.username, 'PRN001')
        self.assertTrue(student.user.check_password('TestPass123!'))

    def test_prn_already_used_as_username_is_rejected_case_insensitively(self):
        User.objects.create_user(
            username='prn001',
            password='TestPass123!',
            role=User.Role.STUDENT,
        )

        form = StudentRegistrationForm(self.registration_data())

        self.assertFalse(form.is_valid())
        self.assertIn('prn', form.errors)

    def test_prn_username_unique_race_returns_form_error_instead_of_server_error(self):
        User.objects.create_user(
            username='PRN001',
            password='TestPass123!',
            role=User.Role.STUDENT,
        )

        with patch.object(StudentRegistrationForm, 'clean_prn', return_value='PRN001'):
            response = self.client.post(
                '/accounts/students/register/',
                self.registration_data(),
            )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'already being used as a login username')
        self.assertEqual(User.objects.filter(username='PRN001').count(), 1)
        self.assertFalse(StudentProfile.objects.filter(prn='PRN001').exists())

    def create_student(self, prn):
        user = User.objects.create_user(
            username=prn,
            password='TestPass123!',
            role=User.Role.STUDENT,
        )
        return StudentProfile.objects.create(
            user=user,
            prn=prn,
            email=f'{prn.lower()}@example.com',
            branch=self.branch,
            academic_year=StudentProfile.AcademicYear.FIRST,
        )

    def test_student_without_circulation_history_can_be_permanently_deleted(self):
        student = self.create_student('PRN-DELETE')
        list_response = self.client.get('/accounts/students/')
        self.assertContains(list_response, 'Permanently delete this student and all past loan')

        get_response = self.client.get(f'/accounts/students/{student.pk}/delete/')
        self.assertEqual(get_response.status_code, 405)

        response = self.client.post(f'/accounts/students/{student.pk}/delete/', follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(StudentProfile.objects.filter(pk=student.pk).exists())
        self.assertFalse(User.objects.filter(pk=student.user_id).exists())
        self.assertContains(response, 'was permanently deleted')

    def test_student_with_returned_history_and_paid_fines_can_be_deleted(self):
        student = self.create_student('PRN-HISTORY')
        book = Book.objects.create(
            title='History Book',
            author='Library Author',
            isbn='9780000000099',
        )
        copy = BookCopy.objects.create(
            book=book, branch=self.branch, accession_number='ACC-HISTORY'
        )
        loan = Loan.objects.create(
            student=student,
            book_copy=copy,
            issued_by=self.librarian,
            due_date=timezone.localdate(),
            status=Loan.Status.RETURNED,
            return_date=timezone.now(),
        )
        fine = Fine.objects.create(
            loan=loan,
            amount=Decimal('10.00'),
            reason='Historical paid fine',
            is_paid=True,
            receipt_number='HISTORY-PAID-FINE',
            paid_date=timezone.now(),
        )
        Reservation.objects.create(
            student=student,
            book=book,
            status=Reservation.Status.CANCELLED,
        )
        list_response = self.client.get('/accounts/students/')
        self.assertContains(list_response, 'Permanently delete this student and all past loan')
        self.assertNotContains(list_response, 'Dues must be cleared')

        response = self.client.post(f'/accounts/students/{student.pk}/delete/', follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'was permanently deleted')
        self.assertFalse(StudentProfile.objects.filter(pk=student.pk).exists())
        self.assertFalse(User.objects.filter(pk=student.user_id).exists())
        self.assertFalse(Loan.objects.filter(pk=loan.pk).exists())
        self.assertFalse(Fine.objects.filter(pk=fine.pk).exists())
        self.assertFalse(Reservation.objects.filter(student_id=student.pk).exists())

    def test_student_with_active_loan_cannot_be_deleted(self):
        student = self.create_student('PRN-ACTIVE-DUE')
        book = Book.objects.create(title='Active Due Book', author='Library Author')
        copy = BookCopy.objects.create(
            book=book, branch=self.branch, accession_number='ACC-ACTIVE-DUE'
        )
        loan = Loan.objects.create(
            student=student,
            book_copy=copy,
            issued_by=self.librarian,
            due_date=timezone.localdate(),
            status=Loan.Status.ISSUED,
        )

        list_response = self.client.get('/accounts/students/')
        self.assertContains(list_response, 'Dues must be cleared')
        response = self.client.post(f'/accounts/students/{student.pk}/delete/', follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '1 active loan(s)')
        self.assertTrue(StudentProfile.objects.filter(pk=student.pk).exists())
        self.assertTrue(User.objects.filter(pk=student.user_id).exists())
        self.assertTrue(Loan.objects.filter(pk=loan.pk).exists())

    def test_student_with_unpaid_fine_cannot_be_deleted(self):
        student = self.create_student('PRN-UNPAID-FINE')
        book = Book.objects.create(title='Paid Fine Book', author='Library Author')
        copy = BookCopy.objects.create(
            book=book, branch=self.branch, accession_number='ACC-UNPAID-FINE'
        )
        loan = Loan.objects.create(
            student=student,
            book_copy=copy,
            issued_by=self.librarian,
            due_date=timezone.localdate(),
            status=Loan.Status.RETURNED,
            return_date=timezone.now(),
        )
        fine = Fine.objects.create(
            loan=loan,
            amount=Decimal('25.00'),
            reason='Unpaid fine',
        )

        list_response = self.client.get('/accounts/students/')
        self.assertContains(list_response, 'Dues must be cleared')
        response = self.client.post(f'/accounts/students/{student.pk}/delete/', follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '₹25.00 in unpaid fines')
        self.assertTrue(StudentProfile.objects.filter(pk=student.pk).exists())
        self.assertTrue(User.objects.filter(pk=student.user_id).exists())
        self.assertTrue(Fine.objects.filter(pk=fine.pk, is_paid=False).exists())

    def test_deleting_student_with_reservation_promotes_next_student(self):
        to_delete = self.create_student('PRN-RESERVE-DELETE')
        waiting_student = self.create_student('PRN-RESERVE-WAITING')
        book = Book.objects.create(
            title='Reserved Book',
            author='Queue Author',
            isbn='9780000000098',
        )
        BookCopy.objects.create(
            book=book, branch=self.branch, accession_number='ACC-RESERVATION'
        )
        Reservation.objects.create(
            student=to_delete,
            book=book,
            status=Reservation.Status.AVAILABLE,
            notified_date=timezone.now(),
        )
        waiting_reservation = Reservation.objects.create(
            student=waiting_student,
            book=book,
            status=Reservation.Status.PENDING,
        )

        response = self.client.post(
            f'/accounts/students/{to_delete.pk}/delete/',
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(StudentProfile.objects.filter(pk=to_delete.pk).exists())
        waiting_reservation.refresh_from_db()
        self.assertEqual(waiting_reservation.status, Reservation.Status.AVAILABLE)
        self.assertIsNotNone(waiting_reservation.notified_date)
