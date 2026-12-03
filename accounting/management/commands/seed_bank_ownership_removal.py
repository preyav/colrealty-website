from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from common.models import FormFieldSetting

OPTIONS = {'ownership_remove': 'Remove ownership assignment', 'ownership_help': 'Remove this unused bank assignment from the accounting entity. The inactive bank account, chart account and voided receipt history remain unchanged.', 'ownership_confirm': 'I confirm this bank does not belong to this accounting entity.', 'ownership_required': 'Confirm the ownership removal before submitting.', 'ownership_removed': 'Bank ownership assignment removed. Bank and receipt history preserved.', 'ownership_active': 'Inactivate the bank account before removing its ownership assignment.', 'ownership_journals': 'This bank ledger has journal history. Its ownership assignment cannot be removed.', 'ownership_property': 'This bank is selected in property accounting settings. Review those settings before removing its ownership assignment.', 'ownership_history': 'This ownership assignment has linked history, including reconciliation records, and cannot be removed.', 'ownership_transactions': 'This bank has linked transactions other than voided rent receipts. Its ownership assignment cannot be removed.', 'ownership_audit_reason': 'Unused bank ownership assignment removed through Portal settings; bank and voided receipt history retained.'}

class Command(BaseCommand):
    help = 'Initialize bank ownership removal wording without changing financial records.'
    @transaction.atomic
    def handle(self, *args, **kwargs):
        row = FormFieldSetting.objects.select_for_update().filter(form_key='portal_settings', field_key='ui').first()
        if row is None:
            raise CommandError('Run seed_portal_settings first.')
        labels = dict(row.option_labels or {})
        for key, value in OPTIONS.items():
            labels.setdefault(key, value)
        row.option_labels = labels
        row.save(update_fields=['option_labels'])
        self.stdout.write('Bank ownership removal wording initialized; existing edits preserved. No financial records changed.')
