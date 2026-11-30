"""Database-free regression coverage for enrolled-only summaries and exports."""
from datetime import date, time
from io import BytesIO
from types import SimpleNamespace as NS
from unittest import TestCase, skipUnless
from importlib.util import find_spec

from accounts.attendance.summary_report import enrolled_summary_students, export_summary


class EnrolledSummaryTests(TestCase):
    def row(self, future=False):
        members = [NS(id_number='ST-01', full_name='Ana Enrolled'),
                   NS(id_number='ST-02', full_name='Ben Enrolled'),
                   NS(id_number='ST-03', full_name='Cara Enrolled')]
        session = NS(roster_id=7, roster=NS(students=NS(all=lambda: members)),
                     subject='Capstone 2', lab=NS(name='Lab 01'),
                     start_time=time(8), end_time=time(9))
        row = dict(session=session, not_started=future,
                   present=[{'id_number': ' st-01 '}, {'id_number': 'OUTSIDER'}],
                   late=[{'id_number': 'ST-02'}], absent=[{'id_number': 'ST-03'}],
                   present_count=1, late_count=1, absent_count=1, expected_count=3)
        row['students'] = enrolled_summary_students(row)
        return row

    def test_all_enrolled_only_with_normalized_matching(self):
        students = self.row()['students']
        self.assertEqual([s['id_number'] for s in students], ['ST-01', 'ST-02', 'ST-03'])
        self.assertEqual([s['status'] for s in students], ['present', 'late', 'absent'])

    def test_future_session_never_labels_students_absent(self):
        self.assertEqual({s['status_label'] for s in self.row(True)['students']}, {'Not started yet'})

    def test_no_roster_has_no_official_students(self):
        row = self.row(); row['session'].roster_id = None
        self.assertEqual(enrolled_summary_students(row), [])

    def test_excel_has_all_students_and_totals_for_each_session(self):
        from openpyxl import load_workbook
        row = self.row()
        second = self.row(True)
        second['session'].start_time = time(10)
        response = export_summary([row, second], date(2026, 11, 11), 'excel')
        ws = load_workbook(BytesIO(response.content)).active
        cells = [cell.value for line in ws for cell in line]
        for student in row['students']:
            self.assertEqual(cells.count(student['id_number']), 2)
        self.assertNotIn('OUTSIDER', cells)
        self.assertIn('Present: 1 | Late: 1 | Absent: 1 | Expected: 3', cells)
        self.assertEqual(cells.count('Not started yet'), 3)

    def test_excel_preserves_formula_like_names_as_text(self):
        from openpyxl import load_workbook
        row = self.row(); row['students'][0]['name'] = '=1+1'
        response = export_summary([row], date.today(), 'excel')
        ws = load_workbook(BytesIO(response.content)).active
        cell = next(c for line in ws for c in line if c.value == '=1+1')
        self.assertEqual(cell.data_type, 's')

    @skipUnless(find_spec("pypdf"), "Optional PDF text inspection requires pypdf")
    def test_pdf_all_students_without_outsiders_and_future_status(self):
        from pypdf import PdfReader
        row = self.row(True)
        response = export_summary([row], date(2026, 11, 11), 'pdf')
        text = '\n'.join(p.extract_text() for p in PdfReader(BytesIO(response.content)).pages)
        for student in row['students']:
            self.assertIn(student['id_number'], text)
            self.assertIn(student['name'], text)
        self.assertNotIn('OUTSIDER', text)
        self.assertNotIn('Absent:', text)
        self.assertIn('Not started yet', text)

    def test_empty_exports(self):
        for fmt in ('pdf', 'excel'):
            self.assertEqual(export_summary([], date.today(), fmt).status_code, 200)
