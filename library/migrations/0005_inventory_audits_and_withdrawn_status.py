import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('accounts', '0002_rename_college_email_to_email'),
        ('library', '0004_fine_receipt_number'),
    ]

    operations = [
        migrations.AlterField(
            model_name='bookcopy',
            name='status',
            field=models.CharField(
                choices=[
                    ('available', 'Available'),
                    ('issued', 'Issued'),
                    ('reserved', 'Reserved'),
                    ('lost', 'Lost'),
                    ('damaged', 'Damaged'),
                    ('maintenance', 'Under Maintenance'),
                    ('withdrawn', 'Withdrawn'),
                ],
                db_index=True,
                default='available',
                max_length=20,
            ),
        ),
        migrations.CreateModel(
            name='InventoryAudit',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('name', models.CharField(max_length=150)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('completed_at', models.DateTimeField(blank=True, null=True)),
                ('branch', models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name='inventory_audits',
                    to='accounts.branch',
                )),
                ('created_by', models.ForeignKey(
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name='inventory_audits',
                    to=settings.AUTH_USER_MODEL,
                )),
            ],
            options={
                'ordering': ['-created_at'],
            },
        ),
        migrations.CreateModel(
            name='InventoryAuditItem',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('accession_number', models.CharField(max_length=50)),
                ('book_title', models.CharField(max_length=300)),
                ('branch_name', models.CharField(blank=True, max_length=200)),
                ('is_found', models.BooleanField(default=False)),
                ('checked_at', models.DateTimeField(blank=True, null=True)),
                ('audit', models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name='items',
                    to='library.inventoryaudit',
                )),
                ('book_copy', models.ForeignKey(
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name='audit_items',
                    to='library.bookcopy',
                )),
            ],
            options={
                'ordering': ['branch_name', 'book_title', 'accession_number'],
            },
        ),
        migrations.AddConstraint(
            model_name='inventoryaudititem',
            constraint=models.UniqueConstraint(
                fields=('audit', 'book_copy'),
                name='unique_copy_per_inventory_audit',
            ),
        ),
    ]
