"""Lab Utilization Report: "how many of this lab's operating hours were booked?"

Fixture: Lab 01 is open 07:00-21:00 (14 h) every day, so October 2026 (31
days) has 434 operating hours. 21 bookings: 19 of 1 h and 2 of 2 h = 23 booked
hours -> 23 / 434 = 5.3 %.
"""
import re
from datetime import date, time, timedelta
from io import BytesIO

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from labs.models import Lab
from labs.test_retired_list_remove import pdf_text
from scheduling.models import Session

User = get_user_model()
OCT1, OCT31 = date(2026, 10, 1), date(2026, 10, 31)
EVERY_DAY = 'mon,tue,wed,thu,fri,sat,sun'


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class LabUtilizationReportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lab = Lab.objects.create(name='Lab 01', opening_time=time(7), closing_time=time(21), operating_days=EVERY_DAY)
        cls.lab2 = Lab.objects.create(name='Lab 02', opening_time=time(8), closing_time=time(17), operating_days=EVERY_DAY)
        cls.idle = Lab.objects.create(name='Lab Idle', opening_time=time(8), closing_time=time(12), operating_days=EVERY_DAY)
        cls.closed = Lab.objects.create(name='Lab Closed', opening_time=time(8), closing_time=time(12), operating_days='')
        mk = lambda email, role, **kw: User.objects.create_user(email=email, password='pw-12345678', role=role,
                                                                email_verified=True, **kw)
        cls.ic = mk('lu-ic@x.test', 'incharge', assigned_lab=cls.lab)
        cls.ic_none = mk('lu-none@x.test', 'incharge')
        cls.admin = mk('lu-admin@x.test', 'admin')

        def book(lab, day, start, end):
            Session.objects.create(lab=lab, date=day, start_time=time(start), end_time=time(end), subject='Booking')
        # 19 one-hour bookings at 08:00 on Oct 1..19, two 2-hour bookings 08:00-10:00 on Oct 20 and 21
        for i in range(19):
            book(cls.lab, OCT1 + timedelta(days=i), 8, 9)
        book(cls.lab, date(2026, 10, 20), 8, 10)
        book(cls.lab, date(2026, 10, 21), 8, 10)
        book(cls.lab, date(2026, 11, 2), 8, 12)          # outside the period: never counted
        book(cls.lab2, date(2026, 10, 5), 9, 11)          # other lab
        book(cls.closed, date(2026, 10, 5), 9, 10)        # a lab with no operating hours

    def get(self, user, **params):
        self.client.force_login(user)
        return self.client.get(reverse('report_lab_utilization'), params)

    def october(self, **extra):
        return {'date_from': OCT1.isoformat(), 'date_to': OCT31.isoformat(), **extra}

    # ------------------------------------------------------------------ the figure
    def test_23_of_434_hours_reads_5_3_percent(self):
        r = self.get(self.ic, **self.october())
        row = r.context['rows'][0]
        self.assertEqual(len(r.context['rows']), 1)
        self.assertEqual((row['total_sessions'], row['total_hours'], row['capacity_hours']), (21, 23.0, 434.0))
        self.assertEqual((row['utilization_pct'], row['pct_display']), (5.3, '5.3%'))
        html = r.content.decode()
        self.assertIn('<h2 class="lu-panel-title" id="luSummaryTitle">Booking Summary</h2>', html)
        self.assertIn('<strong>5.3%</strong> <span>of operating hours booked</span>', html)
        self.assertIn('<dt>Booked hours</dt><dd>23</dd>', html)
        self.assertIn('<dt>Operating hours</dt><dd>434<small>31 operating days</small></dd>', html)
        self.assertIn('<dt>Bookings</dt><dd>21</dd>', html)
        self.assertIn('class="lu-bar"', html)
        self.assertEqual(html.count('Oct 1, 2026 – Oct 31, 2026'), 1)          # the applied dates, once, in the header
        self.assertIn('<summary>How is this calculated?</summary>', html)
        self.assertIn('class="lu-row"', html)                                   # summary and busiest side by side
        self.assertLess(html.index('luSummaryTitle'), html.index('id="luBusiest"'))
        self.assertEqual(r.context['page_title'], 'Lab Reports')
        self.assertIn('<h1>Lab Utilization Report</h1>', html)
        head = html[html.index('<h1>Lab Utilization Report</h1>'):html.index('<div class="lu-actions">')]
        self.assertIn('Lab 01', head)
        self.assertIn('Oct 1, 2026 – Oct 31, 2026', head)
        for label in ('Back to Reports', 'Export PDF', 'Export Excel', 'Apply dates'):
            self.assertIn(label, html)

    def test_busiest_hours_count_bookings_active_each_hour(self):
        row = self.get(self.ic, **self.october()).context['rows'][0]
        # 8-9: all 21 bookings are active; 9-10: only the two 2-hour bookings
        self.assertEqual([(b['label'], b['count']) for b in row['busiest_hours']],
                         [('8:00 – 9:00 AM', 21), ('9:00 – 10:00 AM', 2)])
        html = self.get(self.ic, **self.october()).content.decode()
        self.assertIn('<h2 class="lu-panel-title" id="luBusiest">Busiest Hours</h2>', html)
        self.assertIn('<th scope="col">Time slot</th><th scope="col" class="num">Bookings in this slot</th>', html)
        self.assertIn('Counts cover the selected dates. A booking spanning two time slots counts in both.', html)
        self.assertNotIn('(21)', html)                                  # no ambiguous "8:00 AM (21)"

    def test_ties_are_kept(self):
        from labs.reports import _busiest_hours
        peak = [(8, 5), (9, 4), (10, 3), (11, 3), (13, 3), (14, 1)]
        self.assertEqual([b['hour'] for b in _busiest_hours(peak)], [8, 9, 10, 11, 13])
        self.assertEqual([b['label'] for b in _busiest_hours([(11, 2), (12, 2)])], ['11:00 AM – 12:00 PM', '12:00 – 1:00 PM'])

    # ------------------------------------------------------------------ dates and empty results
    def test_dates_filter_and_validation(self):
        r = self.get(self.ic, date_from='2026-10-20', date_to='2026-10-21')
        row = r.context['rows'][0]
        self.assertEqual((row['total_sessions'], row['total_hours'], row['capacity_hours']), (2, 4.0, 28.0))
        r = self.get(self.ic, date_from='2026-10-31', date_to='2026-10-01')
        self.assertEqual(r.context['rows'], [])
        self.assertIn('The &quot;To&quot; date can', r.content.decode())
        self.assertNotIn('of lab hours booked', r.content.decode())
        self.client.force_login(self.ic)
        bad = self.client.get(reverse('report_lab_utilization_export'),
                              {'date_from': '2026-10-31', 'date_to': '2026-10-01', 'format': 'excel'})
        self.assertEqual(bad.status_code, 400)

    def test_zero_bookings_and_zero_capacity(self):
        self.client.force_login(self.admin)
        html = self.client.get(reverse('report_lab_utilization'), self.october(lab=self.idle.pk)).content.decode()
        self.assertIn('<strong>0%</strong> <span>of operating hours booked</span>', html)
        self.assertIn('No bookings in this period.', html)
        busiest = html[html.index('id="luBusiest"'):]
        busiest = busiest[:busiest.index('</section>')]
        self.assertIn('No bookings in this period.', busiest)                  # the panel stays, without a table
        self.assertNotIn('<table', busiest)
        html = self.client.get(reverse('report_lab_utilization'), self.october(lab=self.closed.pk)).content.decode()
        self.assertIn('<strong>N/A</strong> <span>of operating hours booked</span>', html)
        self.assertIn('has no operating hours in these dates', html)
        self.assertNotIn('class="lu-bar"', html)
        self.assertIn('<dt>Bookings</dt><dd>1</dd>', html)
        self.assertIn('<dt>Booked hours</dt><dd>1</dd>', html)

    # ------------------------------------------------------------------ access
    def test_incharge_is_locked_to_their_lab(self):
        r = self.get(self.ic, **self.october(lab=self.lab2.pk))
        self.assertEqual([row['lab'].name for row in r.context['rows']], ['Lab 01'])
        self.assertNotIn('Lab 02', r.content.decode())
        self.assertNotIn('name="lab"', r.content.decode())              # no lab picker for an In-Charge
        r = self.get(self.ic_none, **self.october())
        self.assertEqual(r.context['rows'], [])
        self.assertIn('No laboratory assigned', r.content.decode())

    def test_admin_keeps_the_multi_lab_comparison(self):
        r = self.get(self.admin, **self.october())
        names = [row['lab'].name for row in r.context['rows']]
        self.assertEqual(names, ['Lab 01', 'Lab 02', 'Lab Closed', 'Lab Idle'])
        html = r.content.decode()
        self.assertIn('<th class="num">Operating hours booked</th>', html)
        self.assertIn('All laboratories', html)
        self.assertIn('N/A', html)                                      # Lab Closed
        self.assertIn('name="lab"', html)

    # ------------------------------------------------------------------ exports
    def test_exports_match_the_page(self):
        from openpyxl import load_workbook
        self.client.force_login(self.ic)
        x = self.client.get(reverse('report_lab_utilization_export'), self.october(lab=self.lab2.pk, format='excel'))
        cells = [v for row in load_workbook(BytesIO(x.content)).active.iter_rows(values_only=True) for v in row if v is not None]
        for expected in ('Laboratory', 'Bookings', 'Booked hours', 'Operating hours', 'Operating days',
                         'Operating hours booked', 'Busiest time slots (bookings in this slot)', 'Lab 01',
                         21, 23.0, 434.0, 31, '5.3%', '8:00 – 9:00 AM: 21 bookings; 9:00 – 10:00 AM: 2 bookings'):
            self.assertIn(expected, cells)
        self.assertNotIn('Lab 02', ' '.join(map(str, cells)))
        self.assertTrue(any('Oct 1, 2026 – Oct 31, 2026' in str(c) and 'Lab 01' in str(c) for c in cells))
        pdf = self.client.get(reverse('report_lab_utilization_export'), self.october(format='pdf'))
        text = pdf_text(pdf.content)
        for expected in ('5.3%', 'Operating hours booked', '434', 'Oct 1, 2026'):
            self.assertIn(expected, text)
        page = self.get(self.ic, **self.october()).content.decode()
        self.assertIn(f'?date_from=2026-10-01&amp;date_to=2026-10-31&amp;format=pdf', page)   # applied dates

    def test_booking_past_closing_time(self):
        """A 6:20-7:20 PM booking in a lab that closes at 6:00 PM: one booking, one booked hour,
        one entry in each time slot it touches; operating hours stay the lab's own hours."""
        evening = Lab.objects.create(name='Lab Evening', opening_time=time(4), closing_time=time(18),
                                     operating_days=EVERY_DAY)
        Session.objects.create(lab=evening, date=date(2026, 10, 7), start_time=time(18, 20),
                               end_time=time(19, 20), subject='IS Strategy')
        self.client.force_login(self.admin)
        params = self.october(lab=evening.pk)
        r = self.client.get(reverse('report_lab_utilization'), params)
        row = r.context['rows'][0]
        self.assertEqual((row['total_sessions'], row['total_hours'], row['capacity_hours']), (1, 1.0, 434.0))
        self.assertEqual([(b['label'], b['count']) for b in row['busiest_hours']],
                         [('6:00 – 7:00 PM', 1), ('7:00 – 8:00 PM', 1)])
        self.assertEqual((row['outside_hours'], row['outside_bookings']), (1.0, 1))   # all of it after 6:00 PM
        self.assertEqual(row['pct_display'], '0.2%')
        html = r.content.decode()
        self.assertIn('here 1 hour from 1 booking fall outside 4:00 AM &ndash; 6:00 PM', html)
        # the same figures in Excel and PDF
        from openpyxl import load_workbook
        x = self.client.get(reverse('report_lab_utilization_export'), {**params, 'format': 'excel'})
        cells = [v for row_ in load_workbook(BytesIO(x.content)).active.iter_rows(values_only=True)
                 for v in row_ if v is not None]
        for expected in ('Lab Evening', 1, 1.0, 434.0, 31, '0.2%', '6:00 – 7:00 PM: 1 booking; 7:00 – 8:00 PM: 1 booking'):
            self.assertIn(expected, cells)
        text = pdf_text(self.client.get(reverse('report_lab_utilization_export'), {**params, 'format': 'pdf'}).content)
        for expected in ('Lab Evening', '0.2%', '434', '6:00'):
            self.assertIn(expected, text)
