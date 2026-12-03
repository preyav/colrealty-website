import uuid
from django import template
from django.core import signing
from accounting.work_settlements import WorkSettlement,WorkSettlementPayment,wording,work_version
from accounting.work_settlement_forms import ApprovalForm,PaymentForm
register=template.Library()


@register.inclusion_tag('portal/work_settlement_panel.html')
def work_settlement_panel(wo,user):
    if not wo.performer_tenant_id:return {}
    ui=wording();review=WorkSettlement.objects.select_related('expense_account','approved_by','tenant').filter(work_order=wo).first()
    payment=WorkSettlementPayment.objects.select_related('bank','charge').filter(review=review).first() if review else None
    form=None;mode=None
    if wo.status=='completed' and user.has_perm('accounting.add_worksettlement'):
        if not review:mode='approve';form=ApprovalForm(initial={'amount':wo.actual_cost,'approval_reference':wo.tenant_work_document if len(wo.tenant_work_document or '')<=180 else ''})
        elif review.decision=='approved' and not payment:mode='settle';form=PaymentForm(review=review)
    stamp=signing.dumps({'id':wo.pk,'mode':mode,'token':str(uuid.uuid4()),'values':work_version(wo)},salt='work-settlement') if form else ''
    return {'wo':wo,'ui':ui,'review':review,'payment':payment,'form':form,'mode':mode,'stamp':stamp}


@register.simple_tag
def work_settlement_labels():return wording()
