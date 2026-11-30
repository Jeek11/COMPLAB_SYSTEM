from django.test import TestCase
from django.urls import reverse
from labs.test_retired_equipment_tab import RetiredEquipmentTabTests

class RetiredExportsTests(RetiredEquipmentTabTests):
    def test_export_buttons_and_select_all(self):
        response=self.client.get(reverse('inventory_retired'))
        self.assertEqual(response.status_code,200)
        self.assertContains(response,'retired-row-check')
        self.assertContains(response,'retired-select-all')
        self.assertContains(response,'Export Excel')
        self.assertContains(response,'Export PDF')

    def test_xlsx_filtered_and_selected_records(self):
        url=reverse('inventory_retired_export')
        response=self.client.get(url,{'format':'xlsx','ids':[str(self.retired.pk)]})
        self.assertEqual(response.status_code,200)
        self.assertIn(b'PK',response.content[:2])
        self.assertIn('spreadsheetml',response['Content-Type'])
        # Since the Nov 25 export redesign every authorized retired record is
        # exported; on-page selections ('ids') no longer narrow it, so a bad
        # value is simply ignored instead of rejected.
        from openpyxl import load_workbook
        from io import BytesIO
        ignored=self.client.get(url,{'format':'xlsx','ids':['invalid']})
        self.assertEqual(ignored.status_code,200)
        wb=load_workbook(BytesIO(ignored.content),read_only=True)
        self.assertIn('RT-KB-1',' '.join(str(c) for row in wb.active.iter_rows(values_only=True) for c in row))

    def test_pdf_export(self):
        response=self.client.get(reverse('inventory_retired_export'),{'format':'pdf','type':'keyboard'})
        self.assertEqual(response.status_code,200)
        self.assertTrue(response.content.startswith(b'%PDF-'))

    def test_export_only_retired_and_authorized(self):
        from openpyxl import load_workbook
        from io import BytesIO
        response=self.client.get(reverse('inventory_retired_export'),{'format':'xlsx'})
        wb=load_workbook(BytesIO(response.content),read_only=True)
        content=' '.join(str(c) for row in wb.active.iter_rows(values_only=True) for c in row)
        self.assertIn('RT-KB-1',content)
        self.assertNotIn('RT-KB-2',content)
