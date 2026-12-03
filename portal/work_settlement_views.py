import uuid
from django.core import signing
from django.core.exceptions import ValidationError,PermissionDenied
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.shortcuts import get_object_or_404,redirect
from django.views.decorators.http import require_POST
from maintenance.models import WorkOrder
from accounting.work_settlements import approve_work,settle_work,wording
from accounting.work_settlement_forms import ApprovalForm,PaymentForm


@staff_member_required(login_url='/accounts/login/')
@require_POST
def work_settlement(request,work_order_id):
    wo=get_object_or_404(WorkOrder,pk=work_order_id);ui=wording()
    try:
        stamp=signing.loads(request.POST.get('settlement_version',''),salt='work-settlement',max_age=3600)
        if stamp['id']!=wo.pk:raise signing.BadSignature
        mode=stamp['mode'];token=uuid.UUID(stamp['token'])
        if mode=='approve':form=ApprovalForm(request.POST)
        elif mode=='settle':form=PaymentForm(request.POST,review=wo.settlement_review)
        else:raise signing.BadSignature
        if not form.is_valid():raise ValidationError([f'{form.fields[k].label}: {e}' for k,errors in form.errors.items() for e in errors])
        data={k:v for k,v in form.cleaned_data.items() if k!='confirmed'}
        if mode=='approve':approve_work(wo.pk,data,token,stamp['values'],request.user)
        else:settle_work(wo.pk,data,token,request.user)
    except (signing.BadSignature,KeyError,ValueError):messages.error(request,ui['stale'])
    except ValidationError as exc:messages.error(request,' '.join(exc.messages))
    else:messages.success(request,ui['saved'])
    return redirect('portal:work_order_detail',work_order_id=wo.pk)
