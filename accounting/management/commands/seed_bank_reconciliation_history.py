from django.core.management.base import BaseCommand
from django.db import transaction
from common.models import FormFieldSetting

LABELS = {
    'adjacent': 'A historical statement must end the day before the next finalized statement starts.',
    'closing': 'The historical closing balance must match the opening balance of the next finalized statement.',
    'later_clearance': 'A later finalized statement already cleared earlier transactions. Review that reconciliation before adding historical statements.',
}

class Command(BaseCommand):
    help = 'Initialize historical reconciliation messages; no financial records are changed.'
    @transaction.atomic
    def handle(self, *args, **kwargs):
        row, _ = FormFieldSetting.objects.get_or_create(form_key='bank_reconciliation_history', field_key='ui', defaults={'label':'Historical bank reconciliation', 'option_labels':{}})
        labels = dict(row.option_labels or {})
        for key, value in LABELS.items(): labels.setdefault(key, value)
        row.option_labels = labels
        row.save(update_fields=['option_labels'])
        self.stdout.write('Historical reconciliation wording initialized; existing edits preserved. No financial records changed.')
