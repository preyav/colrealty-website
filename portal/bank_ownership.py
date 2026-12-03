"""Remove unused entity assignments while retaining bank and receipt history."""
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.contrib.auth import get_user_model
from accounting.models import FinancialAccount, ChartAccount, RentReceipt
from accounting.book_models import EntityBank, PropertyBooks
from common.audit.services import record_event
from .settings_access import allowed

SALT = 'portal-bank-ownership-removal'

def token(mapping, actor):
    return signing.dumps({'id': mapping.pk, 'entity': mapping.entity_id,
        'bank': mapping.bank_id, 'ledger': mapping.bank.ledger_account_id,
        'active': mapping.bank.is_active, 'actor': actor.pk}, salt=SALT)

def blockers(mapping, ui):
    bank = mapping.bank
    errors = []
    if bank.is_active:
        errors.append(ui['ownership_active'])
    if bank.ledger_account.journal_lines.exists():
        errors.append(ui['ownership_journals'])
    # PropertyBooks uses hidden reverse relations, so inspect these explicitly.
    if PropertyBooks.objects.filter(Q(operating_bank=bank) | Q(deposit_bank=bank)).exists():
        errors.append(ui['ownership_property'])
    for relation in EntityBank._meta.related_objects:
        if relation.related_model._default_manager.filter(**{relation.field.name: mapping}).exists():
            errors.append(ui['ownership_history'])
            break
    for relation in FinancialAccount._meta.related_objects:
        if relation.related_model is EntityBank:
            continue
        query = relation.related_model._default_manager.filter(**{relation.field.name: bank})
        if relation.related_model is RentReceipt:
            query = query.exclude(status='void')
        if query.exists():
            errors.append(ui['ownership_transactions'])
            break
    return errors

@transaction.atomic
def remove_assignment(mapping_id, version, actor, ui, request=None):
    actor = get_user_model().objects.get(pk=actor.pk)
    if not allowed(actor, 'banks') or not allowed(actor, 'banks', 'delete'):
        raise PermissionDenied
    try:
        expected = signing.loads(version, salt=SALT, max_age=3600)
    except signing.BadSignature:
        raise ValidationError(ui['stale'])
    initial = EntityBank.objects.filter(pk=mapping_id).first()
    if initial is None:
        raise ValidationError(ui['stale'])
    # Match the bank configuration action lock order.
    bank = FinancialAccount.objects.select_for_update().get(pk=initial.bank_id)
    ChartAccount.objects.select_for_update().get(pk=bank.ledger_account_id)
    mapping = EntityBank.objects.select_for_update().filter(pk=mapping_id).first()
    if mapping is None or mapping.bank_id != bank.pk:
        raise ValidationError(ui['stale'])
    mapping.bank = bank
    current = signing.loads(token(mapping, actor), salt=SALT)
    if expected != current:
        raise ValidationError(ui['stale'])
    errors = blockers(mapping, ui)
    if errors:
        raise ValidationError(errors)
    record_event(action='ENTITY_BANK_DELETED', instance=mapping, actor=actor,
        request=request, old_values={'entity': mapping.entity_id, 'bank': bank.pk},
        new_values={}, reason=ui['ownership_audit_reason'])
    mapping.delete()
