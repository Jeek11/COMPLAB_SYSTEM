"""{% lab_schedule_hint form %} — a small hint under a reservation form's
Date field showing the selected laboratory's operating days/hours, and a
warning when the picked date is a closed day. Client-side convenience only:
the form (WithinLabHoursMixin) and scheduling.views._slot_error enforce the
same rule on the server."""
from django import template

from labs.operating_schedule import CLOSED_DAY_MESSAGE, schedule_payload

register = template.Library()


@register.inclusion_tag('labs/partials/lab_schedule_hint.html')
def lab_schedule_hint(form):
    lab_field = form.fields.get('lab')
    labs = list(lab_field.queryset) if lab_field is not None else []
    date_id = form['date'].id_for_label if 'date' in form.fields else ''
    return {
        'lab_id': form['lab'].id_for_label if lab_field is not None else '',
        'date_id': date_id,
        'data_id': f'{date_id}-lab-schedules',
        'schedules': {str(lab.pk): schedule_payload(lab) for lab in labs},
        'closed_message': CLOSED_DAY_MESSAGE,
    }
