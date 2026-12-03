import uuid
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from django.test import TestCase, TransactionTestCase
from django.core.management import call_command
from django.core.exceptions import ValidationError,PermissionDenied
from django.db import connection,connections
from django.utils import timezone
from django.urls import reverse
from django.core import signing
from . import test_book_accounting
from .models import ChartAccount,FinancialAccount
from .book_models import BookPosting,FundsEvent,AccountingEntity,EntityBank
from .book_reports import account_balance,owner_funds,operational_balances
from .rent_services import ledger_data
from .rent_models import RentCharge,RentReceipt
from .work_settlements import WorkSettlement,WorkSettlementPayment,approve_work,settle_work,work_version
from maintenance.models import WorkOrder,MaintenanceRequest
from tenants.models import TenantProfile
from leasing.models import LeaseTenant


def prepare(case):
    case.staff.is_superuser=True;case.staff.save()
    case.tenant=TenantProfile.objects.create(first_name='Test',last_name='Performer')
    LeaseTenant.objects.create(lease=case.lease,tenant=case.tenant)
    case.mr=MaintenanceRequest.objects.create(unit=case.unit,lease=case.lease,title='Repair',description='Test',status='completed')
    case.wo=WorkOrder.objects.create(unit=case.unit,maintenance_request=case.mr,title='Repair',description='Test',status='completed',performer_tenant=case.tenant,estimated_cost=Decimal('300'),actual_cost=Decimal('300'),completed_at=timezone.now()-timedelta(days=1))
    case.expense=ChartAccount.objects.create(code='TEST-EXP',name='Test repair expense',account_type='expense')
    case.data={'decision':'approved','amount':Decimal('300'),'expense_account':case.expense,'service_start':case.today-timedelta(days=2),'service_end':case.today-timedelta(days=1),'recognition_date':case.today-timedelta(days=1),'due_date':case.today,'approval_reference':'Test written approval','reason':'Work and evidence verified'}
    case.pay={'method':'bank','date':case.today,'bank':case.bank,'charge':None,'reference':'Test bank confirmation'}


class WorkSettlementTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        test_book_accounting.BookAccountingTests.setUpTestData.__func__(cls)
        call_command('seed_work_settlements',verbosity=0)

    def setUp(self):prepare(self)

    def approve(self):return approve_work(self.wo.pk,self.data,uuid.uuid4(),work_version(self.wo),self.staff)

    def bal(self,account,basis='accrual'):
        return account_balance(self.entity,account,self.today,self.property.pk,basis)

    def test_approval_reserves_owner_funds_and_lists_unpaid_without_cash_or_vendor(self):
        review=self.approve()
        self.assertEqual(self.bal(self.expense),300)
        self.assertEqual(self.bal(self.expense,'cash'),0)
        self.assertEqual(owner_funds(self.config)['payable'],300)
        self.assertEqual(list(operational_balances(self.entity)['work_bills']),[review])
        self.assertFalse(self.wo.vendor_invoices.exists())
        self.assertFalse(RentReceipt.objects.exists())

    def test_bank_settlement_and_retry_post_once_in_both_books(self):
        review=self.approve();token=uuid.uuid4()
        row=settle_work(self.wo.pk,self.pay,token,self.staff)
        count=BookPosting.objects.count()
        self.assertEqual(settle_work(self.wo.pk,self.pay,token,self.staff).pk,row.pk)
        self.assertEqual(BookPosting.objects.count(),count)
        self.assertEqual(self.bal(self.expense,'cash'),300)
        self.assertEqual(self.bal(self.expense),300)
        self.assertEqual(self.bal(self.config.payable),0)
        self.assertEqual(self.bal(self.asset,'cash'),-300)
        self.assertFalse(operational_balances(self.entity)['work_bills'].exists())
        with self.assertRaises(ValidationError):settle_work(self.wo.pk,self.pay,uuid.uuid4(),self.staff)
        with self.assertRaises(ValidationError):settle_work(self.wo.pk,{**self.pay,'reference':'Different'},token,self.staff)

    def test_bank_settlement_inherits_approval_fund_with_unclassified_controls(self):
        for account in [self.asset,self.config.payable]:
            account.fund_type='';account.save(update_fields=['fund_type'])
        self.expense.fund_type='operating';self.expense.save(update_fields=['fund_type'])
        review=self.approve()
        approval=BookPosting.objects.get(source_key='tenant-work:'+str(review.pk),basis='accrual')
        self.assertEqual(approval.journal.fund_type,'operating')
        payment=settle_work(self.wo.pk,self.pay,uuid.uuid4(),self.staff)
        postings=BookPosting.objects.filter(source_key='tenant-work-payment:'+str(payment.pk))
        self.assertEqual(set(postings.values_list('basis','journal__fund_type')),
                         {('cash','operating'),('accrual','operating')})

    def test_changed_payable_fund_rolls_back_entire_bank_settlement(self):
        for account in [self.asset,self.config.payable]:
            account.fund_type='';account.save(update_fields=['fund_type'])
        self.expense.fund_type='operating';self.expense.save(update_fields=['fund_type'])
        self.approve()
        self.config.payable.fund_type='other';self.config.payable.save(update_fields=['fund_type'])
        before=BookPosting.objects.count()
        with self.assertRaises(ValidationError):
            settle_work(self.wo.pk,self.pay,uuid.uuid4(),self.staff)
        self.assertFalse(WorkSettlementPayment.objects.exists())
        self.assertEqual(BookPosting.objects.count(),before)
        self.assertEqual(self.bal(self.asset,'cash'),0)

    def test_credit_reduces_tenant_balance_and_preserves_gross_income_and_expense(self):
        self.approve()
        charge=RentCharge.objects.create(lease=self.lease,period_start=self.today,period_end=self.today,due_date=self.today,amount=Decimal('1800'),created_by=self.staff)
        row=settle_work(self.wo.pk,{'method':'credit','date':self.today,'bank':None,'charge':charge,'reference':'Test credit approval'},uuid.uuid4(),self.staff)
        self.assertIsNotNone(row.funds_event_id)
        self.assertEqual(ledger_data(self.lease)['outstanding'],1500)
        self.assertEqual(self.bal(self.income),1800)
        self.assertEqual(self.bal(self.income,'cash'),300)
        self.assertEqual(self.bal(self.expense),300)
        self.assertEqual(self.bal(self.expense,'cash'),300)
        self.assertEqual(self.bal(self.asset,'cash'),0)
        self.assertEqual(self.bal(self.config.payable),0)
        self.assertFalse(RentReceipt.objects.exists())

    def test_no_reimbursement_is_audited_without_journals_and_is_idempotent(self):
        from common.audit.models import AuditEvent
        self.data.update(decision='none',amount=None,expense_account=None)
        token=uuid.uuid4();before=BookPosting.objects.count()
        review=approve_work(self.wo.pk,self.data,token,work_version(self.wo),self.staff)
        self.assertEqual(review.amount,0)
        self.assertEqual(approve_work(self.wo.pk,self.data,token,work_version(self.wo),self.staff).pk,review.pk)
        self.assertEqual(BookPosting.objects.count(),before)
        self.assertTrue(AuditEvent.objects.filter(action='TENANT_WORK_REVIEWED').exists())
        with self.assertRaises(ValidationError):settle_work(self.wo.pk,self.pay,uuid.uuid4(),self.staff)

    def test_pending_stale_permission_amount_and_dates_rejected(self):
        with self.assertRaises(PermissionDenied):approve_work(self.wo.pk,self.data,uuid.uuid4(),work_version(self.wo),self.regular)
        old=work_version(self.wo)
        WorkOrder.objects.filter(pk=self.wo.pk).update(notes='Concurrent edit')
        with self.assertRaises(ValidationError):approve_work(self.wo.pk,self.data,uuid.uuid4(),old,self.staff)
        self.wo.refresh_from_db()
        for changes in [{'amount':Decimal('301')},{'service_end':self.today},{'recognition_date':self.today+timedelta(days=1)}]:
            with self.assertRaises(ValidationError):approve_work(self.wo.pk,{**self.data,**changes},uuid.uuid4(),work_version(self.wo),self.staff)
        self.wo.status='assigned';self.wo.save()
        with self.assertRaises(ValidationError):self.approve()
        self.assertFalse(WorkSettlement.objects.exists())

    def test_wrong_entity_bank_and_itemized_credit_leave_review_unpaid(self):
        self.approve()
        other=AccountingEntity.objects.create(name='Other settlement entity')
        account=ChartAccount.objects.create(code='OTHER-BANK',name='Other bank',account_type='asset')
        bank=FinancialAccount.objects.create(name='Other',kind='trust',ledger_account=account)
        EntityBank.objects.create(entity=other,bank=bank)
        with self.assertRaises(ValidationError):settle_work(self.wo.pk,{**self.pay,'bank':bank},uuid.uuid4(),self.staff)
        charge=RentCharge.objects.create(lease=self.lease,period_start=self.today,period_end=self.today,due_date=self.today,amount=300,income_items=[{'account_id':self.income.pk,'amount':'300.00','description':'Rent'}],created_by=self.staff)
        with self.assertRaises(ValidationError):settle_work(self.wo.pk,{'method':'credit','date':self.today,'bank':None,'charge':charge,'reference':'Credit'},uuid.uuid4(),self.staff)
        self.assertFalse(WorkSettlementPayment.objects.exists());self.assertFalse(FundsEvent.objects.exists())

    def test_credit_must_fit_balance_and_cannot_use_a_future_service_period(self):
        self.approve()
        charge=RentCharge.objects.create(lease=self.lease,period_start=self.today,period_end=self.today,due_date=self.today,amount=Decimal('200'),created_by=self.staff)
        data={'method':'credit','date':self.today,'bank':None,'charge':charge,'reference':'Test credit'}
        with self.assertRaises(ValidationError):settle_work(self.wo.pk,data,uuid.uuid4(),self.staff)
        RentCharge.objects.filter(pk=charge.pk).update(amount=Decimal('300'),period_start=self.today+timedelta(days=1),period_end=self.today+timedelta(days=1))
        charge.refresh_from_db()
        with self.assertRaises(ValidationError):settle_work(self.wo.pk,{**data,'charge':charge},uuid.uuid4(),self.staff)
        self.assertFalse(WorkSettlementPayment.objects.exists());self.assertFalse(FundsEvent.objects.exists())

    def test_approval_retry_requires_identical_payload(self):
        token=uuid.uuid4();version=work_version(self.wo)
        review=approve_work(self.wo.pk,self.data,token,version,self.staff)
        self.assertEqual(approve_work(self.wo.pk,self.data,token,version,self.staff).pk,review.pk)
        with self.assertRaises(ValidationError):approve_work(self.wo.pk,{**self.data,'amount':Decimal('299')},token,version,self.staff)
        self.assertEqual(WorkSettlement.objects.count(),1)

    def test_audit_failure_rolls_back_approval_and_payment(self):
        with patch('accounting.work_settlements.record_event',side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):self.approve()
        self.assertFalse(WorkSettlement.objects.exists())
        self.assertFalse(BookPosting.objects.filter(source_key__startswith='tenant-work:').exists())
        self.approve();count=BookPosting.objects.count()
        with patch('accounting.work_settlements.record_event',side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):settle_work(self.wo.pk,self.pay,uuid.uuid4(),self.staff)
        self.assertFalse(WorkSettlementPayment.objects.exists());self.assertEqual(BookPosting.objects.count(),count)

    def test_panel_is_embedded_and_post_returns_to_work_order(self):
        from django.template.loader import render_to_string
        html=render_to_string('portal/work_settlement_panel.html',{'wo':self.wo,'ui':__import__('accounting.work_settlements',fromlist=['wording']).wording()})
        self.assertIn('Tenant work settlement',html)
        self.client.force_login(self.staff)
        stamp=signing.dumps({'id':self.wo.pk,'mode':'approve','token':str(uuid.uuid4()),'values':work_version(self.wo)},salt='work-settlement')
        payload={**self.data,'expense_account':self.expense.pk,'confirmed':'on','settlement_version':stamp}
        response=self.client.post(reverse('portal:work_settlement',args=[self.wo.pk]),payload)
        self.assertEqual(response.status_code,302)
        self.assertEqual(WorkSettlement.objects.get().amount,300)

    def test_approved_panel_renders_payment_method_choices(self):
        from portal.templatetags.work_settlement import work_settlement_panel
        from django.template.loader import render_to_string
        self.approve()
        panel=work_settlement_panel(self.wo,self.staff)
        self.assertEqual(panel['mode'],'settle')
        self.assertEqual(dict(panel['form'].fields['method'].choices),
                         {'bank':'Reimburse tenant','credit':'Apply rent credit'})
        html=render_to_string('portal/work_settlement_panel.html',panel)
        self.assertIn('Reimburse tenant',html)
        self.assertIn('Apply rent credit',html)

    def test_seed_adds_missing_method_labels_preserving_custom_wording(self):
        from common.models import FormFieldSetting
        from accounting.work_settlement_forms import PaymentForm
        review=self.approve()
        row=FormFieldSetting.objects.get(form_key='work_settlement',field_key='ui')
        labels=dict(row.option_labels)
        labels.pop('bank_choice',None);labels.pop('credit_choice',None)
        labels['title']='Custom settlement title'
        row.option_labels=labels;row.save(update_fields=['option_labels'])
        call_command('seed_work_settlements',verbosity=0)
        row.refresh_from_db()
        self.assertEqual(row.option_labels['title'],'Custom settlement title')
        self.assertEqual(dict(PaymentForm(review=review).fields['method'].choices),
                         {'bank':'Reimburse tenant','credit':'Apply rent credit'})


class WorkSettlementConcurrencyTests(TransactionTestCase):
    def setUp(self):
        if connection.vendor!='postgresql':raise RuntimeError('PostgreSQL required; no alternate backend or skipped concurrency checks.')
        test_book_accounting.BookAccountingTests.setUpTestData.__func__(type(self))
        call_command('seed_work_settlements',verbosity=0)
        prepare(self)

    def test_competing_settlements_cannot_pay_twice(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from django.contrib.auth import get_user_model
        approve_work(self.wo.pk,self.data,uuid.uuid4(),work_version(self.wo),self.staff)
        barrier=Barrier(2);pk=self.wo.pk;actor_pk=self.staff.pk;bank_pk=self.bank.pk;today=self.today
        def worker():
            try:
                actor=get_user_model().objects.get(pk=actor_pk)
                bank=FinancialAccount.objects.get(pk=bank_pk)
                barrier.wait(timeout=10)
                try:
                    settle_work(pk,{'method':'bank','date':today,'bank':bank,'charge':None,'reference':'Actual payment'},uuid.uuid4(),actor)
                    return True
                except ValidationError:return False
            finally:connections['default'].close()
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures=[pool.submit(worker) for _ in range(2)]
            results=[f.result(timeout=30) for f in futures]
        self.assertEqual(sorted(results),[False,True])
        self.assertEqual(WorkSettlementPayment.objects.count(),1)
        self.assertEqual(BookPosting.objects.filter(source_key__startswith='tenant-work-payment:').count(),2)
