from unittest.mock import patch
from django.test import TestCase, Client
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError, PermissionDenied
from django.core.management import call_command
from django.urls import reverse
from common.models import FormFieldSetting
from common.audit.models import AuditEvent
from accounting.models import FinancialAccount, ChartAccount, RentReceipt
from accounting.book_models import EntityBank, BankReconciliation
from accounting.journal_models import JournalEntry, JournalLine
from accounting import test_book_accounting as book_fixture
from portal.bank_ownership import token, remove_assignment
from portal.settings_forms import wording

class BankOwnershipRemovalTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        book_fixture.BookAccountingTests.setUpTestData.__func__(cls)
        call_command('seed_portal_settings', verbosity=0)
        call_command('seed_bank_ownership_removal', verbosity=0)
        cls.admin = get_user_model().objects.create_superuser(username='ownership_admin', email='ownership@example.test', password='example-only')
        cls.ledger = ChartAccount.objects.create(code='9987', name='Unused operating bank', account_type='asset')
        cls.unused_bank = FinancialAccount.objects.create(name='Archived operating bank', kind='bank', ledger_account=cls.ledger, is_active=False)
        cls.mapping = EntityBank.objects.create(entity=cls.entity, bank=cls.unused_bank)
        cls.void_receipt = RentReceipt.objects.create(lease=cls.lease, received_date=cls.today, amount='2400', payment_method='check', financial_account=cls.unused_bank, status='void', void_reason='Duplicate', created_by=cls.staff)

    def url(self):
        return reverse('portal:portal_settings') + '?tab=banks&edit=' + str(self.mapping.pk)

    def remove(self, actor=None, version=None):
        return remove_assignment(self.mapping.pk, version or token(self.mapping, self.admin), actor or self.admin, wording())

    def test_removes_only_assignment_and_preserves_void_receipt_and_bank(self):
        receipt_before = RentReceipt.objects.filter(pk=self.void_receipt.pk).values().get()
        self.remove()
        self.assertFalse(EntityBank.objects.filter(pk=self.mapping.pk).exists())
        self.assertTrue(FinancialAccount.objects.filter(pk=self.unused_bank.pk, is_active=False).exists())
        self.assertTrue(ChartAccount.objects.filter(pk=self.ledger.pk).exists())
        self.assertEqual(RentReceipt.objects.filter(pk=self.void_receipt.pk).values().get(), receipt_before)
        event = AuditEvent.objects.get(action='ENTITY_BANK_DELETED')
        self.assertEqual(event.old_values['bank'], self.unused_bank.pk)

    def test_active_bank_and_live_receipt_block_removal(self):
        self.unused_bank.is_active = True; self.unused_bank.save()
        self.mapping.bank = self.unused_bank
        with self.assertRaises(ValidationError): self.remove()
        self.unused_bank.is_active = False; self.unused_bank.save()
        self.void_receipt.status = 'recorded'; self.void_receipt.save()
        with self.assertRaises(ValidationError): self.remove()
        self.assertTrue(EntityBank.objects.filter(pk=self.mapping.pk).exists())

    def test_hidden_property_bank_reference_blocks_removal(self):
        self.config.operating_bank = self.unused_bank; self.config.save()
        with self.assertRaises(ValidationError): self.remove()

    def test_journal_history_blocks_regardless_of_report_filters(self):
        journal = JournalEntry.objects.create(date=self.today, memo='History', created_by=self.staff)
        JournalLine.objects.create(journal=journal, account=self.ledger, debit=1)
        with self.assertRaises(ValidationError): self.remove()

    def test_draft_reconciliation_blocks_removal(self):
        BankReconciliation.objects.create(entity_bank=self.mapping, statement_start=self.today, statement_end=self.today, opening_balance=0, closing_balance=0)
        with self.assertRaises(ValidationError): self.remove()

    def test_stale_cross_actor_and_expired_tokens_are_rejected(self):
        version = token(self.mapping, self.admin)
        self.unused_bank.is_active = True; self.unused_bank.save()
        with self.assertRaises(ValidationError): self.remove(version=version)
        self.unused_bank.is_active = False; self.unused_bank.save()
        second = get_user_model().objects.create_superuser(username='second_owner_admin', email='second@example.test', password='example-only')
        with self.assertRaises(ValidationError): self.remove(actor=second, version=version)
        from django.core import signing
        with patch('portal.bank_ownership.signing.loads', side_effect=signing.SignatureExpired):
            with self.assertRaises(ValidationError): self.remove(version=version)

    def test_permission_get_confirmation_and_post(self):
        with self.assertRaises(PermissionDenied): self.remove(actor=self.staff)
        self.client.force_login(self.admin)
        response = self.client.get(self.url())
        self.assertContains(response, wording()['ownership_remove'])
        self.assertTrue(EntityBank.objects.filter(pk=self.mapping.pk).exists())
        data = {'operation':'remove_ownership', 'record_id':self.mapping.pk, 'removal_version':response.context['removal_version']}
        self.assertEqual(self.client.post(self.url(), data).status_code, 200)
        self.assertTrue(EntityBank.objects.filter(pk=self.mapping.pk).exists())
        data['confirm_ownership'] = 'on'
        self.assertEqual(self.client.post(self.url(), data).status_code, 302)
        self.assertFalse(EntityBank.objects.filter(pk=self.mapping.pk).exists())

    def test_csrf_and_view_only_staff_cannot_remove(self):
        client = Client(enforce_csrf_checks=True); client.force_login(self.admin)
        data = {'operation':'remove_ownership', 'record_id':self.mapping.pk, 'confirm_ownership':'on', 'removal_version':token(self.mapping, self.admin)}
        self.assertEqual(client.post(self.url(), data).status_code, 403)
        self.staff.user_permissions.add(Permission.objects.get(codename='view_entitybank', content_type__app_label='accounting'))
        self.client.force_login(self.staff)
        self.assertFalse(self.client.get(self.url()).context['can_remove_ownership'])
        self.assertEqual(self.client.post(self.url(), data).status_code, 403)

    def test_audit_failure_rolls_back_assignment_removal(self):
        with patch('portal.bank_ownership.record_event', side_effect=RuntimeError('audit unavailable')):
            with self.assertRaises(RuntimeError): self.remove()
        self.assertTrue(EntityBank.objects.filter(pk=self.mapping.pk).exists())

    def test_seed_preserves_custom_wording(self):
        row = FormFieldSetting.objects.get(form_key='portal_settings', field_key='ui')
        row.option_labels['ownership_remove'] = 'Custom removal label'; row.save()
        call_command('seed_bank_ownership_removal', verbosity=0)
        row.refresh_from_db()
        self.assertEqual(row.option_labels['ownership_remove'], 'Custom removal label')
