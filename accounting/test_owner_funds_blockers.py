from unittest.mock import patch, MagicMock
from django.test import SimpleTestCase
from accounting import book_reports

class OwnerFundsBlockerTests(SimpleTestCase):
    def report(self, enabled=True, bank_count=1, finalized=True, uncleared=0, missing=None, legacy=False):
        config=MagicMock(enabled=enabled,reserve=book_reports.ZERO)
        bank=MagicMock()
        with patch.object(book_reports.EntityBank.objects,'filter') as banks, patch.object(book_reports,'account_balance',return_value=book_reports.ZERO), patch.object(book_reports,'coverage',return_value={'missing':missing or [],'legacy':legacy,'complete':not missing and not legacy}), patch.object(book_reports.BankReconciliation.objects,'filter') as statements, patch.object(book_reports.JournalLine.objects,'filter') as lines, patch('accounting.reimbursement_models.ReimbursementPayer.objects.filter') as payers, patch('accounting.models.ChartAccount.objects.filter') as reimbursement_accounts:
            payers.return_value.values_list.return_value.distinct.return_value=[]
            reimbursement_accounts.return_value=[]
            banks.return_value.select_related.return_value=([bank] if bank_count else [])
            statements.return_value.exists.return_value=finalized
            lines.return_value.count.return_value=uncleared
            return book_reports.owner_funds(config)

    def test_shared_bank_blockers_remain_visible_and_hold_funds(self):
        result=self.report(finalized=False,uncleared=21)
        self.assertEqual([b['code'] for b in result['blockers']],['funds_no_statement','funds_uncleared'])
        self.assertEqual(result['blockers'][1]['count'],21)
        self.assertFalse(result['reconciled'])
        self.assertEqual(result['available'],0)

    def test_setup_and_posting_blockers_are_separate(self):
        result=self.report(enabled=False,bank_count=0,missing=['rent-charge:1'],legacy=True)
        self.assertEqual([b['code'] for b in result['blockers']],['funds_disabled','funds_missing_sources','funds_legacy','funds_no_banks'])

    def test_clear_bank_preserves_existing_success_path(self):
        result=self.report()
        self.assertEqual(result['blockers'],[])
        self.assertTrue(result['reconciled'])
