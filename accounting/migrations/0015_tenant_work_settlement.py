import uuid
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('accounting','0016_polish_admin_labels'),
        ('maintenance','0019_work_completion_evidence'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]
    operations = [
        migrations.CreateModel(name='WorkSettlement',fields=[
            ('id',models.BigAutoField(auto_created=True,primary_key=True,serialize=False,verbose_name='ID')),
            ('token',models.UUIDField(default=uuid.uuid4,unique=True,editable=False)),
            ('decision',models.CharField(max_length=12,choices=[('approved','Approved'),('none','No reimbursement')])),
            ('amount',models.DecimalField(max_digits=14,decimal_places=2,default=0)),
            ('service_start',models.DateField(blank=True,null=True)),
            ('service_end',models.DateField(blank=True,null=True)),
            ('recognition_date',models.DateField(blank=True,null=True)),
            ('due_date',models.DateField(blank=True,null=True)),
            ('approval_reference',models.CharField(max_length=180)),
            ('reason',models.TextField()),
            ('approved_at',models.DateTimeField(auto_now_add=True)),
            ('work_order',models.OneToOneField(on_delete=django.db.models.deletion.PROTECT,related_name='settlement_review',to='maintenance.workorder')),
            ('lease',models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,to='leasing.lease')),
            ('tenant',models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,to='tenants.tenantprofile')),
            ('expense_account',models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,blank=True,null=True,to='accounting.chartaccount')),
            ('approved_by',models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,to=settings.AUTH_USER_MODEL)),
        ],options={'constraints':[models.CheckConstraint(condition=(models.Q(decision='none',amount=0)|models.Q(decision='approved',amount__gt=0)),name='work_settlement_valid_decision')]}),
        migrations.CreateModel(name='WorkSettlementPayment',fields=[
            ('id',models.BigAutoField(auto_created=True,primary_key=True,serialize=False,verbose_name='ID')),
            ('token',models.UUIDField(default=uuid.uuid4,unique=True,editable=False)),
            ('method',models.CharField(max_length=12,choices=[('bank','Reimburse tenant'),('credit','Apply rent credit')])),
            ('date',models.DateField()),('reference',models.CharField(max_length=180)),
            ('recorded_at',models.DateTimeField(auto_now_add=True)),
            ('review',models.OneToOneField(on_delete=django.db.models.deletion.PROTECT,related_name='payment',to='accounting.worksettlement')),
            ('bank',models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,blank=True,null=True,to='accounting.financialaccount')),
            ('charge',models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,blank=True,null=True,to='accounting.rentcharge')),
            ('funds_event',models.OneToOneField(on_delete=django.db.models.deletion.PROTECT,blank=True,null=True,to='accounting.fundsevent')),
            ('recorded_by',models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,to=settings.AUTH_USER_MODEL)),
        ],options={'constraints':[models.CheckConstraint(condition=(models.Q(method='bank',bank__isnull=False,charge__isnull=True,funds_event__isnull=True)|models.Q(method='credit',bank__isnull=True,charge__isnull=False,funds_event__isnull=False)),name='work_settlement_payment_target')]}),
    ]
