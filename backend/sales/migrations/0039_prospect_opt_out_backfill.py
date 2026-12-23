"""Backfill do opt-out (Prospecção Outbound, Fase 1).

Os prospects que já estavam em ``status='opt_out'`` antes da 0038 ficaram com
``opt_out_requested=False`` (a coluna nasceu com default False). Esta migration
só PREENCHE a coluna nova: ``opt_out_requested=True`` e ``opt_out_at`` = o
``updated_at`` do registro (melhor aproximação disponível da data do pedido).

Usa ``QuerySet.update()``: não passa pelo save() e não mexe em ``updated_at``.
Nenhum dado existente muda. Reverse: no-op (as colunas somem no reverse da 0038).
"""
from django.db import migrations
from django.db.models import F


def backfill_opt_out(apps, schema_editor):
    Prospect = apps.get_model('sales', 'Prospect')
    Prospect.objects.filter(status='opt_out', opt_out_requested=False).update(
        opt_out_requested=True, opt_out_at=F('updated_at'),
    )


class Migration(migrations.Migration):

    dependencies = [
        ('sales', '0038_prospect_outbound_fase1'),
    ]

    operations = [
        migrations.RunPython(backfill_opt_out, migrations.RunPython.noop),
    ]
