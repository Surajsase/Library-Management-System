import csv
import io
import tempfile
from datetime import timedelta

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import Branch, User
from library.models import (
    AccreditationEvidence,
    AccreditationReport,
    Book,
    BookCopy,
    Loan,
)


class AccreditationStudioTests(TestCase):
    def setUp(self):
        self.media_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.media_dir.cleanup)
        media_override = override_settings(MEDIA_ROOT=self.media_dir.name)
        media_override.enable()
        self.addCleanup(media_override.disable)

        self.branch = Branch.objects.create(name='Engineering', code='ENG')
        self.other_branch = Branch.objects.create(name='Science', code='SCI')
        self.admin = User.objects.create_superuser(
            username='admin',
            email='admin@example.edu',
            password='TestPass123!',
        )
        self.librarian = self.create_librarian(
            'librarian', 'librarian@example.edu', self.branch
        )
        self.reviewer = self.create_librarian(
            'reviewer', 'reviewer@example.edu', self.branch
        )
        self.other_librarian = self.create_librarian(
            'other-librarian', 'other@example.edu', self.other_branch
        )

        self.book = Book.objects.create(
            title='Evidence Book',
            author='Library Author',
            category='Engineering',
        )
        self.copy = BookCopy.objects.create(
            book=self.book,
            branch=self.branch,
            accession_number='ACC-EVIDENCE',
            status=BookCopy.Status.ISSUED,
        )
        self.other_copy = BookCopy.objects.create(
            book=self.book,
            branch=self.other_branch,
            accession_number='ACC-OTHER-EVIDENCE',
        )
        self.loan = Loan.objects.create(
            student=self.create_student(),
            book_copy=self.copy,
            issued_by=self.librarian,
            due_date=timezone.localdate() + timedelta(days=7),
        )

    def create_librarian(self, username, email, branch):
        user = User.objects.create_user(
            username=username,
            email=email,
            password='TestPass123!',
            role=User.Role.LIBRARIAN,
        )
        user.managed_branches.add(branch)
        return user

    def create_student(self):
        from accounts.models import StudentProfile

        user = User.objects.create_user(
            username='student',
            email='student@example.edu',
            password='TestPass123!',
            role=User.Role.STUDENT,
        )
        return StudentProfile.objects.create(
            user=user,
            prn='STU-001',
            email='student@example.edu',
            branch=self.branch,
            academic_year=StudentProfile.AcademicYear.FIRST,
        )

    def report_data(self, **overrides):
        today = timezone.localdate()
        data = {
            'title': 'Annual library evidence',
            'framework': 'Institutional review',
            'criterion': 'Library resources',
            'branch': self.branch.pk,
            'period_start': (today - timedelta(days=30)).isoformat(),
            'period_end': today.isoformat(),
            'narrative': 'Evidence summary for the period.',
        }
        data.update(overrides)
        return data

    def create_report(self):
        self.client.force_login(self.librarian)
        response = self.client.post(
            '/reports/accreditation/',
            self.report_data(),
        )
        self.assertEqual(response.status_code, 302)
        return AccreditationReport.objects.get(title='Annual library evidence')

    def attach_evidence(self, report):
        return self.client.post(
            f'/reports/accreditation/{report.pk}/',
            {
                'caption': 'Signed stock audit',
                'file': SimpleUploadedFile(
                    'audit.pdf',
                    b'%PDF-1.4 example evidence',
                    content_type='application/pdf',
                ),
            },
        )

    def test_librarian_report_snapshots_only_the_selected_branch(self):
        self.client.force_login(self.librarian)

        response = self.client.post(
            '/reports/accreditation/',
            self.report_data(),
        )

        self.assertEqual(response.status_code, 302)
        report = AccreditationReport.objects.get()
        metrics = {
            metric['label']: metric['value']
            for metric in report.metrics['metrics']
        }
        self.assertEqual(report.branch, self.branch)
        self.assertEqual(metrics['Active physical copies'], 1)
        self.assertEqual(
            metrics['Loans issued in period'],
            1,
            f'Issue date {self.loan.issue_date}; period {report.period_start} to {report.period_end}',
        )
        self.assertEqual(
            report.metrics['category_distribution'],
            [{'category': 'Engineering', 'copy_count': 1}],
        )

    def test_report_requires_valid_period_and_assigned_branch(self):
        self.client.force_login(self.librarian)

        reversed_period = self.client.post(
            '/reports/accreditation/',
            self.report_data(
                period_start=timezone.localdate().isoformat(),
                period_end=(timezone.localdate() - timedelta(days=1)).isoformat(),
            ),
        )
        foreign_branch = self.client.post(
            '/reports/accreditation/',
            self.report_data(branch=self.other_branch.pk),
        )

        self.assertEqual(reversed_period.status_code, 200)
        self.assertContains(reversed_period, 'end date must be on or after')
        self.assertEqual(foreign_branch.status_code, 200)
        self.assertFalse(AccreditationReport.objects.exists())

    def test_report_requires_evidence_and_independent_approval_before_export(self):
        report = self.create_report()
        self.client.force_login(self.librarian)

        no_evidence_submit = self.client.post(
            f'/reports/accreditation/{report.pk}/submit/'
        )
        report.refresh_from_db()
        self.assertEqual(no_evidence_submit.status_code, 302)
        self.assertEqual(report.status, AccreditationReport.Status.DRAFT)

        evidence_upload = self.attach_evidence(report)
        self.assertEqual(evidence_upload.status_code, 302)
        report.refresh_from_db()
        preapproval_export = self.client.get(
            f'/reports/accreditation/{report.pk}/export/'
        )
        self.assertEqual(preapproval_export.status_code, 403)

        submitted = self.client.post(
            f'/reports/accreditation/{report.pk}/submit/'
        )
        self.assertEqual(submitted.status_code, 302)
        report.refresh_from_db()
        self.assertEqual(report.status, AccreditationReport.Status.SUBMITTED)

        self.client.force_login(self.reviewer)
        approved = self.client.post(
            f'/reports/accreditation/{report.pk}/review/',
            {'action': 'approve', 'review_note': 'Verified against source records.'},
        )
        self.assertEqual(approved.status_code, 302)
        report.refresh_from_db()
        self.assertEqual(report.status, AccreditationReport.Status.APPROVED)
        self.assertEqual(report.reviewed_by, self.reviewer)

        exported = self.client.get(
            f'/reports/accreditation/{report.pk}/export/'
        )
        self.assertEqual(exported.status_code, 200)
        rows = list(csv.reader(io.StringIO(exported.content.decode('utf-8-sig'))))
        self.assertTrue(any('Loans issued in period' in row for row in rows))
        self.assertTrue(any('Data source / definition' in row for row in rows))

    def test_report_owner_cannot_review_and_reviewer_can_request_changes(self):
        report = self.create_report()
        self.attach_evidence(report)
        self.client.post(f'/reports/accreditation/{report.pk}/submit/')

        self.client.force_login(self.librarian)
        self.client.post(
            f'/reports/accreditation/{report.pk}/review/',
            {'action': 'approve'},
        )
        report.refresh_from_db()
        self.assertEqual(report.status, AccreditationReport.Status.SUBMITTED)

        self.client.force_login(self.reviewer)
        requested = self.client.post(
            f'/reports/accreditation/{report.pk}/review/',
            {
                'action': 'needs_changes',
                'review_note': 'Please attach the signed audit record.',
            },
        )
        self.assertEqual(requested.status_code, 302)
        report.refresh_from_db()
        self.assertEqual(report.status, AccreditationReport.Status.NEEDS_CHANGES)
        self.assertIn('signed audit', report.review_note)

    def test_report_and_its_evidence_are_branch_scoped(self):
        report = self.create_report()
        self.attach_evidence(report)
        evidence = AccreditationEvidence.objects.get(report=report)
        self.client.force_login(self.other_librarian)

        detail = self.client.get(f'/reports/accreditation/{report.pk}/')
        download = self.client.get(
            f'/reports/accreditation/evidence/{evidence.pk}/download/'
        )
        studio = self.client.get('/reports/accreditation/')

        self.assertEqual(detail.status_code, 404)
        self.assertEqual(download.status_code, 403)
        self.assertNotContains(studio, report.title)

    def test_admin_can_create_all_branch_snapshot(self):
        self.client.force_login(self.admin)

        response = self.client.post(
            '/reports/accreditation/',
            self.report_data(branch=''),
        )

        self.assertEqual(response.status_code, 302)
        report = AccreditationReport.objects.get()
        metrics = {
            metric['label']: metric['value']
            for metric in report.metrics['metrics']
        }
        self.assertIsNone(report.branch)
        self.assertEqual(metrics['Active physical copies'], 2)
