# Generated for feat/proposta-planejado-realizado — Parte 1 (Comercial).
# ADITIVA: só AddField com null/blank/default seguros. Nenhuma coluna
# existente é alterada, renomeada ou removida. Reversa = drop das colunas novas.
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('sales', '0037_prospect_status_opt_out'),
    ]

    operations = [
        # --- Proposal: momento PLANEJADO + timestamp do REALIZADO ---
        migrations.AddField(
            model_name='proposal',
            name='table_value',
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=12, null=True),
        ),
        migrations.AddField(
            model_name='proposal',
            name='discount_margin_pct',
            field=models.DecimalField(decimal_places=2, default=0, max_digits=5),
        ),
        migrations.AddField(
            model_name='proposal',
            name='inclusions',
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name='proposal',
            name='closed_value_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        # --- ProposalPaymentPlan: modos do pagamento Único (D5) ---
        migrations.AddField(
            model_name='proposalpaymentplan',
            name='one_time_mode',
            field=models.CharField(blank=True, choices=[('avista', 'À vista (PIX)'), ('metade_entrega', '50% início + 50% na entrega'), ('entrada_parcelas', 'Entrada + parcelas'), ('boleto', 'Boleto parcelado'), ('cartao', 'Cartão de crédito')], default='', max_length=20),
        ),
        migrations.AddField(
            model_name='proposalpaymentplan',
            name='one_time_entry_amount',
            field=models.DecimalField(decimal_places=2, default=0, max_digits=12),
        ),
        migrations.AddField(
            model_name='proposalpaymentplan',
            name='split_start_pct',
            field=models.DecimalField(decimal_places=2, default=50, max_digits=5),
        ),
        migrations.AddField(
            model_name='proposalpaymentplan',
            name='final_on_delivery',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='proposalpaymentplan',
            name='card_interest_mode',
            field=models.CharField(blank=True, choices=[('sem', 'Sem juros (taxa nossa)'), ('com', 'Com juros (repassa ao cliente)')], default='', max_length=5),
        ),
        migrations.AddField(
            model_name='proposalpaymentplan',
            name='card_fee_pct',
            field=models.DecimalField(decimal_places=2, default=0, max_digits=5),
        ),
    ]
