from django.core.management.base import BaseCommand
from common.models import FormFieldSetting

DEFAULTS={
 'title':'Tenant work settlement','pending':'Available after actual completion is recorded and verified.',
 'review_action':'Approve settlement','settle_action':'Record settlement','approve_choice':'Approve reimbursement or rent credit','none_choice':'No reimbursement',
 'decision':'Decision','amount':'Approved amount ($)','expense_account':'Expense account',
 'service_start':'Service period from','service_end':'Service period until','recognition_date':'Expense recognition date','due_date':'Payment due date',
 'approval_reference':'Approval / agreement reference','reason':'Review details','confirmed':'I have verified the completed work, supporting evidence and approval.',
 'bank_choice':'Reimburse tenant','credit_choice':'Apply rent credit',
 'method':'Settlement method','date':'Actual settlement date','bank':'Paid from','charge':'Rent charge','reference':'Payment / credit reference',
 'approved_by':'Approved by','approved_at':'Approved at','tenant':'Tenant','property':'Property','outstanding':'Outstanding ($)','unpaid':'Unpaid tenant work',
 'method_help':'Reimburse tenant records an actual outgoing payment. Apply rent credit settles the approved work against an unpaid rent charge. Do not record both.',
 'bank_help':'Select the actual paying bank for reimbursement. Leave blank for rent credit. This records a payment already made; it does not send money.',
 'charge_help':'Select an unpaid, non-itemized charge for this lease whose service period has started. Leave blank for bank reimbursement. The approved amount must fit the remaining balance.',
 'amount_help':'Cannot exceed actual cost or the agreed total. Full settlement only; partial or split settlements require a separate reviewed workflow.',
 'approval_reference_help':'Reference the written owner approval or work agreement. The Portal records who performs this review.',
 'service_start_help':'Enter the actual service period; dates are not inferred from the request or schedule.',
 'service_end_help':'Must follow service start and cannot be later than actual completion.',
 'recognition_date_help':'The date this approved expense belongs in accrual reports, on or after service end and no later than today.',
 'due_date_help':'When reimbursement is due, on or after expense recognition. This is separate from the actual payment date.',
 'date_help':'Use the actual payment or agreed credit date, no earlier than completion and expense recognition and no later than today.',
 'reason_help':'Confirm the agreed work was completed and explain the approved amount or no-reimbursement decision.',
 'confirmed_help':'Approval creates an accrued obligation, not a bank payment. Settlement records the payment or credit after review.',
 'books_required':'Configure and enable property accounting before approving a reimbursable expense.',
 'required':'This field is required.','saved':'Settlement review recorded. No external bank transfer was initiated.',
 'immutable':'Settlement records are locked. A correction requires reviewed reversing entries and a linked subledger correction; do not delete or edit posted history.',
 'not_completed':'Record and verify actual tenant-performed completion before settlement.',
 'vendor_conflict':'This work order already has vendor records. Review them before tenant settlement.',
 'lease_required':'The performer must be linked to the work order request lease and unit.',
 'invalid':'Review the settlement decision, method and target fields.',
 'reason_required':'Enter the approval reference and review details.',
 'already_reviewed':'This work order has already been reviewed, or this submission belongs to another review. Reload the work order.',
 'already_settled':'This work order has already been settled, or the submission has changed. Reload before continuing.',
 'stale':'The work order changed or this form expired. Reload and review.',
 'amount_limit':'Approved amount cannot exceed the actual cost or agreed total.',
 'expense_required':'Select an active expense account.',
 'dates_invalid':'Review service, recognition and due dates. Service must end by completion, recognition must follow service and not be in the future, and due date must follow recognition.',
 'payment_date_invalid':'Use an actual settlement date on or after completion and recognition and no later than today.',
 'reference_required':'Enter the payment confirmation or agreed credit reference.',
 'charge_required':'Select a live unpaid charge for this lease.',
 'itemized_block':'This charge has multiple income items. Item-level credits need a reviewed correction; no settlement has been posted. Use a non-itemized charge or reimburse the tenant.',
 'target_exclusive':'Use a bank for reimbursement or a charge for credit, never both.',
}

class Command(BaseCommand):
    def handle(self,*args,**options):
        row,created=FormFieldSetting.objects.get_or_create(form_key='work_settlement',field_key='ui',defaults={'label':'Tenant work settlement','option_labels':DEFAULTS})
        if not created:
            row.option_labels={**DEFAULTS,**row.option_labels};row.save(update_fields=['option_labels'])
        self.stdout.write('Tenant-work settlement labels initialized; existing edits preserved. No business records changed.')
