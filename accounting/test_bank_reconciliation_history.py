from datetime import timedelta
from unittest.mock import patch
from django.test import TestCase
from django.core.management import call_command
from django.core.exceptions import ValidationError
from django.utils import timezone
from common.models import FormFieldSetting
from common.audit.models import AuditEvent
from accounting import test_book_accounting as book_fixture
from accounting.book_models import BankReconciliation, BankClearance, BookPosting
from accounting.journal_models import JournalEntry, JournalLine
from accounting.bank_services import reconcile
from accounting.book_reports import owner_funds

class HistoricalReconciliationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        book_fixture.BookAccountingTests.setUpTestData.__func__(cls)
        call_command('seed_bank_reconciliation_history', verbosity=0)

    def setUp(self):
        self.start = self.today - timedelta(days=60)
        self.cutoff = self.today - timedelta(days=30)
        self.first = self.movement(self.start, '100.00', 'old-first')
        self.second = self.movement(self.cutoff, '200.00', 'old-second')
        self.current = self.movement(self.cutoff + timedelta(days=2), '50.00', 'current')
        self.following = reconcile(self.entity_bank.pk, self.cutoff + timedelta(days=1), self.today, 300, 350, [self.current.pk], self.staff, finalize=True)

    def movement(self, day, amount, key):
        journal = JournalEntry.objects.create(date=day, memo=key, created_by=self.staff, property=self.property)
        line = JournalLine.objects.create(journal=journal, account=self.asset, debit=amount)
        JournalLine.objects.create(journal=journal, account=self.income, credit=amount)
        BookPosting.objects.create(journal=journal, entity=self.entity, basis='cash', source_key=key)
        return line

    def history(self, **changes):
        args = dict(bank_id=self.entity_bank.pk, start=self.start, end=self.cutoff, opening=0, closing=300, line_ids=[self.first.pk,self.second.pk], actor=self.staff, finalize=True)
        args.update(changes)
        return reconcile(**args)

    def test_preview_and_finalization_preserve_following_statement_and_books(self):
        before = BankReconciliation.objects.filter(pk=self.following.pk).values().get()
        counts = (JournalEntry.objects.count(), JournalLine.objects.count(), BookPosting.objects.count())
        self.assertEqual(self.history(finalize=False)['difference'], 0)
        self.assertEqual(BankReconciliation.objects.count(), 1)
        self.assertEqual(owner_funds(self.config)['available'], 0)
        historic = self.history()
        self.assertEqual(BankClearance.objects.filter(reconciliation=historic).count(), 2)
        self.assertEqual(BankReconciliation.objects.filter(pk=self.following.pk).values().get(), before)
        self.assertEqual(BankClearance.objects.get(line=self.current).reconciliation_id, self.following.pk)
        self.assertEqual((JournalEntry.objects.count(), JournalLine.objects.count(), BookPosting.objects.count()), counts)
        self.assertTrue(owner_funds(self.config)['reconciled'])
        self.assertEqual(owner_funds(self.config)['available'], 350)
        event = AuditEvent.objects.filter(action='BANK_RECONCILED').latest('occurred_at')
        self.assertTrue(event.new_values['historical'])
        self.assertEqual(event.new_values['following_statement_id'], self.following.pk)

    def test_wrong_boundary_closing_opening_or_difference_cannot_finalize(self):
        for changes in ({'end':self.cutoff-timedelta(days=1)}, {'closing':301}, {'opening':1}, {'line_ids':[self.first.pk]}):
            with self.subTest(changes=changes):
                with self.assertRaises(ValidationError): self.history(**changes)
        self.assertEqual(BankReconciliation.objects.count(), 1)

    def test_overlap_and_already_cleared_transactions_rejected(self):
        with self.assertRaises(ValidationError): self.history(end=self.today)
        with self.assertRaises(ValidationError): self.history(line_ids=[self.first.pk,self.second.pk,self.current.pk])
        self.history()
        with self.assertRaises(ValidationError): self.history()

    def test_later_statement_clearing_old_lines_blocks_backfill(self):
        BankClearance.objects.create(reconciliation=BankReconciliation.objects.create(entity_bank=self.entity_bank, statement_start=self.today+timedelta(days=1), statement_end=self.today+timedelta(days=1), opening_balance=350, closing_balance=450), line=self.first)
        row=BankReconciliation.objects.latest('pk')
        row.status='final'; row.save()
        with self.assertRaises(ValidationError): self.history()

    def test_audit_failure_rolls_back_new_statement_and_clearances(self):
        with patch('accounting.bank_services.record_event', side_effect=RuntimeError('audit unavailable')):
            with self.assertRaises(RuntimeError): self.history()
        self.assertEqual(BankReconciliation.objects.count(), 1)
        self.assertEqual(BankClearance.objects.count(), 1)

    def test_new_forward_statement_keeps_existing_continuity_rules(self):
        # Move the existing statement end back one day to leave a completed next period.
        # QuerySet update is fixture preparation only; the service never edits finalized rows.
        BankReconciliation.objects.filter(pk=self.following.pk).update(statement_end=self.today-timedelta(days=1))
        self.assertEqual(reconcile(self.entity_bank.pk,self.today,self.today,350,350,[],self.staff,finalize=False)['difference'],0)
        with self.assertRaises(ValidationError): reconcile(self.entity_bank.pk,self.today,self.today,349,349,[],self.staff,finalize=True)

    def test_partial_history_keeps_owner_funds_blocked(self):
        third = self.movement(self.cutoff-timedelta(days=1), '10.00', 'outstanding-plus')
        journal=JournalEntry.objects.create(date=self.cutoff,memo='outstanding-minus',created_by=self.staff,property=self.property)
        JournalLine.objects.create(journal=journal,account=self.asset,credit=10)
        JournalLine.objects.create(journal=journal,account=self.income,debit=10)
        BookPosting.objects.create(journal=journal,entity=self.entity,basis='cash',source_key='outstanding-minus')
        self.history()
        self.assertFalse(owner_funds(self.config)['reconciled'])
        self.assertEqual(owner_funds(self.config)['available'], 0)

    def test_seed_preserves_custom_messages(self):
        row=FormFieldSetting.objects.get(form_key='bank_reconciliation_history',field_key='ui')
        row.option_labels['closing']='Custom closing message';row.save()
        call_command('seed_bank_reconciliation_history',verbosity=0)
        row.refresh_from_db();self.assertEqual(row.option_labels['closing'],'Custom closing message')
