"""Tenant work approval and full settlement; no fictitious vendor or cash receipt."""
import uuid
from decimal import Decimal
from django.conf import settings
from django.db import models, transaction
from django.core.exceptions import PermissionDenied, ValidationError
from django.utils import timezone
from common.models import FormFieldSetting
from common.audit.services import record_event





def wording():
    return FormFieldSetting.objects.get(form_key='work_settlement', field_key='ui').option_labels


class WorkSettlement(models.Model):
    work_order = models.OneToOneField('maintenance.WorkOrder', on_delete=models.PROTECT, related_name='settlement_review')
    token = models.UUIDField(unique=True, default=uuid.uuid4, editable=False)
    lease = models.ForeignKey('leasing.Lease', on_delete=models.PROTECT)
    tenant = models.ForeignKey('tenants.TenantProfile', on_delete=models.PROTECT)
    decision = models.CharField(max_length=12, choices=[('approved', 'Approved'), ('none', 'No reimbursement')])
    amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    expense_account = models.ForeignKey('accounting.ChartAccount', blank=True, null=True, on_delete=models.PROTECT)
    service_start = models.DateField(blank=True, null=True)
    service_end = models.DateField(blank=True, null=True)
    recognition_date = models.DateField(blank=True, null=True)
    due_date = models.DateField(blank=True, null=True)
    approval_reference = models.CharField(max_length=180)
    reason = models.TextField()
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    approved_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=(models.Q(decision='none', amount=0) | models.Q(decision='approved', amount__gt=0)), name='work_settlement_valid_decision')]

    def save(self, *args, **kwargs):
        if not self._state.adding:raise ValidationError(wording()['immutable'])
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):raise ValidationError(wording()['immutable'])


class WorkSettlementPayment(models.Model):
    review = models.OneToOneField(WorkSettlement, on_delete=models.PROTECT, related_name='payment')
    token = models.UUIDField(unique=True, default=uuid.uuid4, editable=False)
    method = models.CharField(max_length=12, choices=[('bank', 'Reimburse tenant'), ('credit', 'Apply rent credit')])
    date = models.DateField()
    bank = models.ForeignKey('accounting.FinancialAccount', blank=True, null=True, on_delete=models.PROTECT)
    charge = models.ForeignKey('accounting.RentCharge', blank=True, null=True, on_delete=models.PROTECT)
    funds_event = models.OneToOneField('accounting.FundsEvent', blank=True, null=True, on_delete=models.PROTECT)
    reference = models.CharField(max_length=180)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    recorded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=(models.Q(method='bank', bank__isnull=False, charge__isnull=True, funds_event__isnull=True) | models.Q(method='credit', bank__isnull=True, charge__isnull=False, funds_event__isnull=False)), name='work_settlement_payment_target')]

    def save(self, *args, **kwargs):
        if not self._state.adding:raise ValidationError(wording()['immutable'])
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):raise ValidationError(wording()['immutable'])


def authorize(actor):
    if not actor or not actor.is_active or not actor.is_staff or not actor.has_perm('accounting.add_worksettlement'):
        raise PermissionDenied


def work_version(wo):
    from .book_services import snapshot
    return snapshot(wo, ['updated_at', 'status', 'completed_at', 'actual_cost', 'estimated_cost', 'performer_tenant_id', 'performer_owner_id', 'unit_id', 'maintenance_request_id', 'notes', 'completion_evidence_url', 'tenant_work_terms', 'tenant_work_document'])


def approval_payload(data):
    keys=['decision','amount','expense_account','service_start','service_end','recognition_date','due_date','approval_reference','reason']
    result={k: str(getattr(data.get(k), 'pk', data.get(k))) for k in keys}
    if data.get('decision')=='none':
        result.update(amount='0.00',expense_account='None',service_start='None',service_end='None',recognition_date='None',due_date='None')
    elif data.get('amount') is not None:
        result['amount']=format(Decimal(str(data['amount'])),'.2f')
    return result


def require_completed(wo, ui):
    if wo.status!='completed' or not wo.completed_at or wo.completed_at>timezone.now() or not wo.performer_tenant_id or wo.performer_owner_id:
        raise ValidationError(ui['not_completed'])
    if wo.vendor_invoices.exists() or wo.vendor_assignments.exists() or wo.vendor_awards.exists():raise ValidationError(ui['vendor_conflict'])


def property_config(property_id):
    from .book_services import books_for
    from .book_models import PropertyBooks
    try:return books_for(property_id)
    except PropertyBooks.DoesNotExist as exc:raise ValidationError(wording()['books_required']) from exc


@transaction.atomic
def approve_work(pk, data, token, expected, actor):
    from .book_services import books_for, bank_account, _book, record_funds, snapshot
    from .reimbursements import money
    from maintenance.models import WorkOrder
    authorize(actor);ui=wording()
    wo=WorkOrder.objects.select_for_update(of=('self',)).select_related('unit__property','maintenance_request__lease').get(pk=pk)
    prior=WorkSettlement.objects.filter(work_order=wo).first()
    if prior:
        if prior.token!=token or approval_payload(prior.__dict__ | {'expense_account':prior.expense_account})!=approval_payload(data):raise ValidationError(ui['already_reviewed'])
        return prior
    if WorkSettlement.objects.filter(token=token).exists():raise ValidationError(ui['already_reviewed'])
    if work_version(wo)!=expected:raise ValidationError(ui['stale'])
    require_completed(wo,ui)
    mr=wo.maintenance_request
    if not mr or not mr.lease_id or mr.lease.unit_id!=wo.unit_id:raise ValidationError(ui['lease_required'])
    from leasing.models import LeaseTenant
    if not LeaseTenant.objects.filter(lease_id=mr.lease_id,tenant_id=wo.performer_tenant_id).exists():raise ValidationError(ui['lease_required'])
    if data['decision'] not in ('approved','none'):raise ValidationError(ui['invalid'])
    if not data['reason'].strip() or not data['approval_reference'].strip():raise ValidationError(ui['reason_required'])
    proposed=dict(data)
    if data['decision']=='none':
        proposed.update(amount=Decimal('0'),expense_account=None,service_start=None,service_end=None,recognition_date=None,due_date=None)
    else:
        amount=money(data['amount']);proposed['amount']=amount
        if wo.actual_cost is None or amount>wo.actual_cost or (wo.estimated_cost is not None and amount>wo.estimated_cost):raise ValidationError(ui['amount_limit'])
        expense=data['expense_account']
        if not expense or not expense.is_active or expense.account_type!='expense':raise ValidationError(ui['expense_required'])
        start,end,recognized,due=[data.get(k) for k in ['service_start','service_end','recognition_date','due_date']]
        if not all([start,end,recognized,due]) or end<start or end>timezone.localtime(wo.completed_at).date() or recognized<end or recognized>timezone.localdate() or due<recognized:raise ValidationError(ui['dates_invalid'])
    row=WorkSettlement(work_order=wo,lease=mr.lease,tenant_id=wo.performer_tenant_id,token=token,approved_by=actor,**proposed)
    row.full_clean();row.save()
    if row.decision=='approved':
        config=property_config(wo.unit.property_id)
        source=snapshot(row,['amount','expense_account_id','service_start','service_end','recognition_date','due_date','tenant_id','lease_id','approval_reference'])
        _book(config,'accrual','tenant-work:'+str(row.pk),row.recognition_date,[(row.expense_account,row.amount),(config.payable,-row.amount)],actor,source,row.approval_reference,wo.unit)
    record_event(action='TENANT_WORK_REVIEWED',instance=row,actor=actor,property_id=wo.unit.property_id,new_values=snapshot(row,['work_order_id','decision','amount','tenant_id','lease_id','approval_reference']),reason=row.reason)
    return row


@transaction.atomic
def settle_work(pk, data, token, actor):
    from .book_services import books_for, bank_account, _book, record_funds, snapshot
    from .reimbursements import money
    from maintenance.models import WorkOrder
    authorize(actor);ui=wording()
    # Lease lock precedes work order/config locks, matching rent allocation services.
    review=WorkSettlement.objects.select_related('work_order__unit').get(work_order_id=pk)
    from .rent_services import _lock, ledger_data
    _lock(review.lease_id)
    wo=WorkOrder.objects.select_for_update(of=('self',)).get(pk=pk)
    review=WorkSettlement.objects.select_for_update().get(pk=review.pk)
    prior=WorkSettlementPayment.objects.filter(review=review).first()
    if prior:
        if prior.token!=token or any(str(getattr(prior,k))!=str(getattr(data.get(k.removesuffix('_id')), 'pk', data.get(k.removesuffix('_id')))) for k in ['method','date','bank_id','charge_id','reference']):raise ValidationError(ui['already_settled'])
        return prior
    if WorkSettlementPayment.objects.filter(token=token).exists():raise ValidationError(ui['already_settled'])
    require_completed(wo,ui)
    if review.decision!='approved' or review.tenant_id!=wo.performer_tenant_id:raise ValidationError(ui['invalid'])
    if wo.actual_cost is None or review.amount>wo.actual_cost or (wo.estimated_cost is not None and review.amount>wo.estimated_cost):raise ValidationError(ui['amount_limit'])
    if not data.get('date') or data['date']<timezone.localtime(wo.completed_at).date() or data['date']<review.recognition_date or data['date']>timezone.localdate():raise ValidationError(ui['payment_date_invalid'])
    if not data.get('reference','').strip():raise ValidationError(ui['reference_required'])
    config=property_config(wo.unit.property_id)
    amount=review.amount;method=data['method'];event=None
    if method=='bank':
        if data.get('charge'):raise ValidationError(ui['invalid'])
        bank=bank_account(config,data.get('bank'))
        from .book_models import BookPosting
        approval_posting=BookPosting.objects.select_related('journal').filter(
            entity=config.entity,basis='accrual',source_key='tenant-work:'+str(review.pk),
            journal__property_id=wo.unit.property_id,
        ).first()
        if approval_posting is None:raise ValidationError(ui['invalid'])
        settlement_fund_type=approval_posting.journal.fund_type
    elif method=='credit':
        if data.get('bank'):raise ValidationError(ui['invalid'])
        charge=data.get('charge')
        if not charge or charge.lease_id!=review.lease_id or charge.status!='posted':raise ValidationError(ui['charge_required'])
        # Native itemized corrections remain deliberately blocked, rather than misclassifying income.
        if charge.income_items:raise ValidationError(ui['itemized_block'])
        from .book_models import FundsEvent
        if FundsEvent.objects.filter(token=token).exists():raise ValidationError(ui['already_settled'])
        event=record_funds({'property':wo.unit.property,'lease':review.lease,'kind':'rent_credit','date':data['date'],'amount':amount,'bank':None,'charge':charge,'reference':data['reference'],'notes':review.reason},token,actor)
    else:raise ValidationError(ui['invalid'])
    row=WorkSettlementPayment(review=review,token=token,method=method,date=data['date'],bank=data.get('bank'),charge=data.get('charge'),funds_event=event,reference=data['reference'],recorded_by=actor)
    row.full_clean();row.save()
    source=snapshot(row,['review_id','method','date','bank_id','charge_id','funds_event_id','reference'])
    key='tenant-work-payment:'+str(row.pk)
    if method=='bank':
        _book(config,'cash',key,row.date,[(review.expense_account,amount),(bank,-amount)],actor,source,row.reference,wo.unit,fund_type=settlement_fund_type)
        _book(config,'accrual',key,row.date,[(config.payable,amount),(bank,-amount)],actor,source,row.reference,wo.unit,fund_type=settlement_fund_type)
    else:
        # Native rent credit debits income/credits AR in accrual. Reclassify it
        # against the tenant-work payable so earned rent and repair cost stay gross.
        _book(config,'accrual',key,row.date,[(config.payable,amount),(config.rent_income,-amount)],actor,source,row.reference,wo.unit)
        _book(config,'cash',key,row.date,[(review.expense_account,amount),(config.rent_income,-amount)],actor,source,row.reference,wo.unit)
    record_event(action='TENANT_WORK_SETTLED',instance=row,actor=actor,property_id=wo.unit.property_id,new_values={**source,'amount':str(amount)},reason=review.reason)
    return row
