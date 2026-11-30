"""Scoped, read-only XLSX/PDF export for retired equipment, using existing Inventory permissions."""
from io import BytesIO
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse, HttpResponseBadRequest
from django.db.models import Q
from labs.inventory import scoped_items
from labs.asset_types import ASSET_TYPE_CHOICES
from labs.models import AssetMovement


def _filtered(user, params=None):
    """EVERY retired record the user may see: Admin all laboratories, a Lab
    In-Charge their own. Search, filters, pagination and checkbox selections
    on the page do not narrow it, and rows removed from the list with
    "Remove Selected" are included (they are only hidden from the list)."""
    return (scoped_items(user).filter(status='retired').select_related('lab', 'retired_by')
            .order_by('-retired_at', '-pk'))


def _rows(qs):
    items=list(qs)
    asset_ids=[o.pk for o in items]
    latest={}
    moves=(AssetMovement.objects.filter(asset_id__in=asset_ids,from_pc__isnull=False)
           .select_related('from_pc').order_by('asset_id','-moved_on','-pk'))
    for mv in moves:
        if mv.asset_id not in latest: latest[mv.asset_id]=str(mv.from_pc.pc_id)
    # Replacement history: the same saved link that shows "Replaced by ..." in the list.
    replaced_by={}
    links=(AssetMovement.objects.filter(asset_id__in=asset_ids,kind='replaced',related_asset__isnull=False)
           .select_related('related_asset').order_by('asset_id','-moved_on','-pk'))
    for mv in links:
        if mv.asset_id not in replaced_by:
            replaced_by[mv.asset_id]=str(mv.related_asset.asset_tag or mv.related_asset.name)
    for obj in items:
        date=obj.retired_at.strftime('%Y-%m-%d') if obj.retired_at else ''
        yield [str(obj.asset_tag or ''),str(obj.get_asset_type_display()),
               str(obj.brand or ''),str(obj.model_name or ''),
               latest.get(obj.pk,''),str(obj.lab.name if obj.lab else ''),
               date,str(obj.retirement_reason or ''),replaced_by.get(obj.pk,'Awaiting replacement'),'Retired']

HEADERS=['Asset Tag','Equipment Type','Brand','Model','Previous PC','Laboratory','Retired Date','Retirement Reason','Replaced By','Status']

@login_required
def export_retired_equipment(request):
    if request.user.role not in ('admin','incharge'): raise PermissionDenied
    fmt=request.GET.get('format','').lower()
    if fmt not in ('xlsx','pdf'): return HttpResponseBadRequest('Unsupported export format')
    records=list(_rows(_filtered(request.user)))
    if fmt=='xlsx':
        from openpyxl import Workbook
        from openpyxl.styles import Font,PatternFill,Alignment
        from openpyxl.utils import get_column_letter
        wb=Workbook(); ws=wb.active; ws.title='Retired Equipment'
        ws.append(['SCLAMS — RETIRED EQUIPMENT REGISTER']); ws.merge_cells(start_row=1,start_column=1,end_row=1,end_column=len(HEADERS))
        ws['A1'].font=Font(size=15,bold=True,color='FFFFFF'); ws['A1'].fill=PatternFill('solid',fgColor='315CF5')
        ws.append(['Read-only inventory history']);ws.merge_cells(start_row=2,start_column=1,end_row=2,end_column=len(HEADERS))
        ws.append(HEADERS)
        for c in ws[3]: c.font=Font(bold=True,color='FFFFFF');c.fill=PatternFill('solid',fgColor='263A60');c.alignment=Alignment(wrap_text=True)
        for row in records: ws.append(row)
        widths=[20,20,23,26,18,24,18,45,22,14]
        for i,w in enumerate(widths,1): ws.column_dimensions[get_column_letter(i)].width=w
        ws.freeze_panes='A4';ws.auto_filter.ref=f'A3:{get_column_letter(len(HEADERS))}{max(3,ws.max_row)}'
        bio=BytesIO();wb.save(bio)
        response=HttpResponse(bio.getvalue(),content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        response['Content-Disposition']='attachment; filename="sclams_retired_equipment.xlsx"'
        return response
    from reportlab.lib.pagesizes import landscape,A4
    from reportlab.lib import colors
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import SimpleDocTemplate,Table,TableStyle,Paragraph,Spacer
    from reportlab.lib.enums import TA_LEFT
    from xml.sax.saxutils import escape
    bio=BytesIO(); doc=SimpleDocTemplate(bio,pagesize=landscape(A4),leftMargin=26,rightMargin=26,topMargin=28,bottomMargin=28)
    styles=getSampleStyleSheet();story=[Paragraph('SCLAMS — Retired Equipment Register',styles['Heading2']),Spacer(1,10)]
    # Wrap long text rather than overflowing the PDF cell.
    def cell(s): return Paragraph(escape(str(s or '')),styles['BodyText'])
    table_data=[[cell(h) for h in HEADERS]]+[[cell(v) for v in row] for row in records]
    widths=[62,70,66,70,58,70,58,140,70,52]
    from reportlab.lib.styles import ParagraphStyle
    white=ParagraphStyle('HeaderWhite',parent=styles['BodyText'],textColor=colors.white,fontSize=8,leading=10)
    table_data[0]=[Paragraph(escape(h),white) for h in HEADERS]
    tbl=Table(table_data,colWidths=widths,repeatRows=1,hAlign='LEFT')
    tbl.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#263A60')),
      ('TEXTCOLOR',(0,0),(-1,0),colors.white),('VALIGN',(0,0),(-1,-1),'TOP'),
      ('ROWBACKGROUNDS',(0,1),(-1,-1),[colors.white,colors.HexColor('#F2F5FB')]),
      ('GRID',(0,0),(-1,-1),0.3,colors.HexColor('#D8DFE9')),
      ('LEFTPADDING',(0,0),(-1,-1),5),('RIGHTPADDING',(0,0),(-1,-1),5),('TOPPADDING',(0,0),(-1,-1),6),('BOTTOMPADDING',(0,0),(-1,-1),6)]))
    story.append(tbl);doc.build(story)
    response=HttpResponse(bio.getvalue(),content_type='application/pdf')
    response['Content-Disposition']='attachment; filename="sclams_retired_equipment.pdf"'
    return response
