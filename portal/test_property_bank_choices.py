import json
from django.test import TestCase
from django.core.exceptions import ValidationError
from accounting.book_models import AccountingEntity
from accounting.test_book_accounting import BookAccountingTests
from portal.settings_forms import PropertyAccountingForm, PropertyBankSelect


class PropertyBankChoicesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        BookAccountingTests.setUpTestData.__func__(cls)
        cls.other_entity = AccountingEntity.objects.create(name='Other test entity')

    def test_new_form_exposes_dynamic_choices_without_accepting_unselected_entity(self):
        form = PropertyAccountingForm()
        field = form.fields['operating_bank']
        self.assertIsInstance(field.widget, PropertyBankSelect)
        options = json.loads(field.widget.attrs['data-bank-options'])
        self.assertTrue(any(row['value'] == str(self.bank.pk) and row['entity'] == str(self.entity.pk) for row in options))
        self.assertFalse(field.queryset.exists())

    def test_bound_entity_accepts_owned_bank_and_rejects_other_entity_bank(self):
        for role in ('operating_bank', 'deposit_bank'):
            field = PropertyAccountingForm(data={'entity': self.entity.pk}).fields[role]
            self.assertEqual(field.clean(str(self.bank.pk)), self.bank)
            field = PropertyAccountingForm(data={'entity': self.other_entity.pk}).fields[role]
            with self.assertRaises(ValidationError):
                field.clean(str(self.bank.pk))

    def test_initial_entity_and_prefix_are_supported(self):
        form = PropertyAccountingForm(initial={'entity': self.entity.pk}, prefix='books')
        self.assertTrue(form.fields['operating_bank'].queryset.filter(pk=self.bank.pk).exists())
        self.assertEqual(form.fields['deposit_bank'].widget.attrs['data-entity-field'], 'books-entity')

    def test_invalid_entity_and_inactive_bank_are_not_accepted(self):
        form = PropertyAccountingForm(data={'entity': 'invalid'})
        self.assertFalse(form.fields['operating_bank'].queryset.exists())
        self.bank.is_active = False
        self.bank.save()
        form = PropertyAccountingForm(data={'entity': self.entity.pk})
        self.assertFalse(form.fields['operating_bank'].queryset.filter(pk=self.bank.pk).exists())
        self.assertFalse(any(row['value'] == str(self.bank.pk) for row in json.loads(form.fields['operating_bank'].widget.attrs['data-bank-options'])))

    def test_existing_selection_is_preserved_without_writing_configuration(self):
        self.config.operating_bank = self.bank
        self.config.deposit_bank = self.bank
        self.config.save()
        self.bank.is_active = False
        self.bank.save()
        form = PropertyAccountingForm(instance=self.config)
        self.assertEqual(str(form['operating_bank'].value()), str(self.bank.pk))
        self.assertTrue(form.fields['operating_bank'].queryset.filter(pk=self.bank.pk).exists())
        self.config.refresh_from_db()
        self.assertEqual(self.config.operating_bank_id, self.bank.pk)

    def test_real_widget_render_resolves_project_template_and_escapes_bank_labels(self):
        form = PropertyAccountingForm(initial={'entity': self.entity.pk})
        html = str(form['operating_bank'])
        self.assertIn('<select', html)
        self.assertIn('document.currentScript.previousElementSibling', html)
        self.assertIn('data-bank-options=', html)
        widget = PropertyBankSelect(choices=[('', '---------'), ('1', '<script>unsafe()</script>')])
        html = widget.render('bank', '1', attrs={'data-bank-options': '[]', 'data-entity-field': 'entity'})
        self.assertIn('&lt;script&gt;unsafe()&lt;/script&gt;', html)
        self.assertNotIn('<script>unsafe()</script>', html)
