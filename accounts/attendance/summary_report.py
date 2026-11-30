"""Roster-only student details shared by the attendance page and exports."""
from io import BytesIO
from xml.sax.saxutils import escape


def enrolled_summary_students(row):
    session = row['session']
    if not session.roster_id:
        return []
    statuses, details = {}, {}
    for status in ('present', 'late', 'absent', 'pending'):
        for item in row.get(status) or ():
            key = item['id_number'].strip().casefold()
            statuses[key] = status
            details[key] = item
    # Iterate the roster, never the activity log or manual record list.
    students = {}
    # Anyone not in a list is Absent only once the class is over; while it is
    # still running they simply have not logged in yet.
    missing = 'pending' if row.get('in_progress') else 'absent'
    labels = {'not_started': 'Not started yet', 'pending': 'Not yet logged in'}
    for member in session.roster.students.all():
        key = member.id_number.strip().casefold()
        status = 'not_started' if row['not_started'] else statuses.get(key, missing)
        item = details.get(key) or {}
        attended = status in ('present', 'late')
        pc = item.get('pc') if attended else ''
        students[key] = {
            'id_number': member.id_number,
            'name': member.full_name,
            'status': status,
            'status_label': labels.get(status, status.title()),
            # One row per student (attendance is by ID, not PC): first login,
            # last logout and every PC used, e.g. "PC 01, PC 07".
            'first_login': item.get('time') if attended else None,
            'last_logout': item.get('time_out') if attended else None,
            'pcs': '' if pc in (None, '—') else pc,
        }
    return sorted(students.values(), key=lambda s: (s['name'].casefold(), s['id_number'].casefold()))


def session_caption(row):
    s = row['session']
    return f'{s.subject} | {s.lab.name} | {s.start_time:%I:%M %p} - {s.end_time:%I:%M %p}'


def totals_caption(row):
    if row['not_started']:
        return f"Expected: {row['expected_count']} | Not started yet"
    waiting = f" | Not yet logged in: {row['pending_count']}" if row.get('pending_count') else ''
    return (f"Present: {row['present_count']} | Late: {row['late_count']} | "
            f"Absent: {row['absent_count']}{waiting} | Expected: {row['expected_count']}")


def _clock(value):
    if not value:
        return ''
    from django.utils import timezone
    return timezone.localtime(value).strftime('%I:%M %p').lstrip('0')


def export_summary(rows, day, fmt):
    from django.http import HttpResponse
    if fmt == 'excel':
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
        book = Workbook()
        sheet = book.active
        sheet.title = 'Attendance summary'
        for line in ('DANAO TECHNOLOGICAL COLLEGE', 'CompuLab - Attendance summary',
                     f'Date: {day}', 'Official enrolled students only'):
            sheet.append([line])
        for n in range(1, 5):
            sheet.merge_cells(start_row=n, start_column=1, end_row=n, end_column=7)
        sheet.append([])
        for row in rows:
            sheet.append([session_caption(row)])
            sheet.append([totals_caption(row)])
            for n in (sheet.max_row - 1, sheet.max_row):
                sheet.merge_cells(start_row=n, start_column=1, end_row=n, end_column=7)
                sheet.cell(n, 1).alignment = Alignment(wrap_text=True, vertical='center')
                sheet.row_dimensions[n].height = 30
            sheet.append(['No.', 'Student ID', 'Student name', 'Attendance status', 'First login', 'Last logout', 'PC(s) used'])
            header = sheet.max_row
            for cell in sheet[header]:
                cell.fill = PatternFill('solid', fgColor='4353EF')
                cell.font = Font(bold=True, color='FFFFFF')
            for number, student in enumerate(row['students'], 1):
                sheet.append([number, student['id_number'], student['name'], student['status_label'],
                              _clock(student['first_login']), _clock(student['last_logout']), student['pcs']])
                for cell in sheet[sheet.max_row]:
                    # User supplied IDs/names must be text, never Excel formulas.
                    if isinstance(cell.value, str):
                        cell.data_type = 's'
                    cell.alignment = Alignment(vertical='top', wrap_text=True)
            if not row['students']:
                sheet.append(['No enrolled students.'])
            sheet.append([])
        if not rows:
            sheet.append(['No sessions on this date.'])
        for cells in sheet:
            for cell in cells:
                if isinstance(cell.value, str):
                    cell.data_type = 's'
        for col, width in zip('ABCDEFG', (9, 24, 44, 20, 14, 14, 22)):
            sheet.column_dimensions[col].width = width
        sheet.freeze_panes = 'C9'
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
        sheet.page_setup.orientation = 'landscape'
        sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
        sheet.page_setup.fitToWidth = 1
        sheet.page_setup.fitToHeight = 0
        buffer = BytesIO()
        book.save(buffer)
        response = HttpResponse(buffer.getvalue(), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        response['Content-Disposition'] = 'attachment; filename="my_attendance_summary.xlsx"'
        return response

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=36, rightMargin=36,
                            topMargin=36, bottomMargin=36, title='Attendance summary')
    styles = getSampleStyleSheet()
    styles['BodyText'].fontSize = 9
    styles['BodyText'].leading = 12
    def paragraph(value, style='BodyText'):
        return Paragraph(escape(str(value)), styles[style])
    story = [paragraph('DANAO TECHNOLOGICAL COLLEGE'),
             paragraph('CompuLab - Attendance summary', 'Title'),
             paragraph(f'Date: {day} | Official enrolled students only'), Spacer(1, 16)]
    for row in rows:
        story.extend([paragraph(session_caption(row), 'Heading3'),
                      paragraph(totals_caption(row)), Spacer(1, 8)])
        data = [['No.', 'Student ID', 'Student name', 'Status', 'First login', 'Last logout', 'PC(s) used']]
        for number, student in enumerate(row['students'], 1):
            data.append([paragraph(number), paragraph(student['id_number']),
                         paragraph(student['name']), paragraph(student['status_label']),
                         paragraph(_clock(student['first_login'])), paragraph(_clock(student['last_logout'])),
                         paragraph(student['pcs'])])
        if not row['students']:
            data.append(['', '', 'No enrolled students.', '', '', '', ''])
        table = Table(data, colWidths=[26, 70, doc.width - 376, 66, 56, 56, 102], repeatRows=1, hAlign='LEFT')
        table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#4353ef')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, 0), 9),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f3f6fa')]),
            ('LINEBELOW', (0, 0), (-1, -1), .4, colors.HexColor('#dce2eb')),
            ('TOPPADDING', (0, 0), (-1, -1), 7),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 7),
        ]))
        story.extend([table, Spacer(1, 16)])
    if not rows:
        story.append(paragraph('No sessions on this date.'))
    def footer(canvas, document):
        canvas.setFont('Helvetica', 8)
        canvas.drawString(36, 20, 'CompuLab | Danao Technological College')
        canvas.drawRightString(A4[0] - 36, 20, f'Page {document.page}')
    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="my_attendance_summary.pdf"'
    return response
