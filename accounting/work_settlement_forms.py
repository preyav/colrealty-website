from django import forms
from django.core.exceptions import ValidationError
from .models import ChartAccount, FinancialAccount
from .rent_models import RentCharge
from .book_models import PropertyBooks
from .work_settlements import wording


class ApprovalForm(forms.Form):
    decision=forms.ChoiceField(choices=[])
    amount=forms.DecimalField(required=False,min_value=0,max_digits=14,decimal_places=2)
    expense_account=forms.ModelChoiceField(queryset=ChartAccount.objects.none(),required=False)
    service_start=forms.DateField(required=False,widget=forms.DateInput(attrs={'type':'date'}))
    service_end=forms.DateField(required=False,widget=forms.DateInput(attrs={'type':'date'}))
    recognition_date=forms.DateField(required=False,widget=forms.DateInput(attrs={'type':'date'}))
    due_date=forms.DateField(required=False,widget=forms.DateInput(attrs={'type':'date'}))
    approval_reference=forms.CharField(max_length=180)
    reason=forms.CharField(widget=forms.Textarea(attrs={'rows':3}))
    confirmed=forms.BooleanField()

    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs);ui=wording()
        self.fields['decision'].choices=[('approved',ui['approve_choice']),('none',ui['none_choice'])]
        self.fields['expense_account'].queryset=ChartAccount.objects.filter(is_active=True,account_type='expense').order_by('name')
        for name,field in self.fields.items():field.label=ui[name];field.help_text=ui.get(name+'_help','')

    def clean(self):
        data=super().clean();ui=wording()
        if data.get('decision')=='approved':
            for key in ['amount','expense_account','service_start','service_end','recognition_date','due_date']:
                if data.get(key) is None:self.add_error(key,ui['required'])
        return data


class PaymentForm(forms.Form):
    method=forms.ChoiceField(choices=[])
    date=forms.DateField(widget=forms.DateInput(attrs={'type':'date'}))
    bank=forms.ModelChoiceField(queryset=FinancialAccount.objects.none(),required=False)
    charge=forms.ModelChoiceField(queryset=RentCharge.objects.none(),required=False)
    reference=forms.CharField(max_length=180)
    confirmed=forms.BooleanField()

    def __init__(self,*args,review,**kwargs):
        super().__init__(*args,**kwargs);ui=wording()
        self.fields['method'].choices=[('bank',ui['bank_choice']),('credit',ui['credit_choice'])]
        config=PropertyBooks.objects.filter(property_id=review.work_order.unit.property_id).first()
        if config:self.fields['bank'].queryset=FinancialAccount.objects.filter(is_active=True,entity_book__entity_id=config.entity_id).exclude(kind='credit_card').order_by('name')
        self.fields['charge'].queryset=RentCharge.objects.filter(lease_id=review.lease_id,status='posted').order_by('period_start','pk')
        for name,field in self.fields.items():field.label=ui[name];field.help_text=ui.get(name+'_help','')

    def clean(self):
        data=super().clean();ui=wording()
        method=data.get('method')
        if method=='bank':
            if not data.get('bank'):self.add_error('bank',ui['required'])
            if data.get('charge'):self.add_error('charge',ui['target_exclusive'])
        elif method=='credit':
            if not data.get('charge'):self.add_error('charge',ui['required'])
            if data.get('bank'):self.add_error('bank',ui['target_exclusive'])
        return data
