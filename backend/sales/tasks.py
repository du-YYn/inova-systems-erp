import logging
import re
from celery import shared_task
from datetime import timedelta, date
from django.db import transaction

# Tarefas da prospecção outbound Fase 2: o autodiscover do Celery só importa
# `sales.tasks`, então o import abaixo registra as tarefas do submódulo.
from .outbound_fase2.tasks import (  # noqa: F401
    process_email_sequence,
    process_whatsapp_message,
    retry_safe_failures,
    send_meeting_reminders,
)

logger = logging.getLogger('sales')


@shared_task
def check_contract_renewals():
    """Verifica contratos próximos do vencimento e processa renovações automáticas."""
    from .models import Contract
    today = date.today()

    # Contratos que vencem nos próximos 30 dias
    expiring_soon = Contract.objects.filter(
        status='active',
        end_date__isnull=False,
        end_date__lte=today + timedelta(days=30),
        end_date__gte=today,
    )

    for contract in expiring_soon:
        days_until_expiry = (contract.end_date - today).days
        logger.info(f"Contrato {contract.number} vence em {days_until_expiry} dias")

        # Cria notificação (se o app notifications existir)
        try:
            from notifications.models import Notification
            from django.contrib.auth import get_user_model
            User = get_user_model()
            # Notifica admins e managers
            for user in User.objects.filter(role__in=['admin', 'manager'], is_active=True):
                Notification.objects.get_or_create(
                    user=user,
                    object_type='contract',
                    object_id=contract.id,
                    notification_type='contract_expiring',
                    defaults={
                        'title': f'Contrato {contract.number} vence em {days_until_expiry} dias',
                        'message': (
                            f'O contrato de {contract.customer.company_name or contract.customer.name}'
                            f' vence em {contract.end_date.strftime("%d/%m/%Y")}.'
                        ),
                    }
                )
        except (ImportError, AttributeError) as e:
            logger.warning(f"Não foi possível criar notificação: {e}")

    # Contratos vencidos - atualiza status
    expired = Contract.objects.filter(
        status='active',
        end_date__isnull=False,
        end_date__lt=today,
    )
    expired_count = expired.update(status='expired')
    if expired_count:
        logger.info(f"{expired_count} contratos marcados como expirados")

    # Renovação automática
    auto_renew_contracts = Contract.objects.filter(
        status='expired',
        auto_renew=True,
        end_date__isnull=False,
    )

    # Imports locais para evitar circular imports
    from .models import ContractPaymentPlan, ContractService

    renewed_count = 0
    for contract in auto_renew_contracts:
        duration = contract.end_date - contract.start_date
        new_start = contract.end_date
        new_end = new_start + duration

        base_number = re.sub(r'-R\d+$', '', contract.number)
        renewal_num = Contract.objects.filter(number__startswith=base_number).count()
        new_number = f"{base_number}-R{renewal_num}"

        # Bug #6: copia payment_plan e service_items dentro de uma transacao
        # unica com a criacao do novo contrato. Sem isso, o Financeiro fica
        # com um Contract 'active' SEM payment_plan — MRR aparece no
        # dashboard mas faturas recorrentes nunca sao geradas.
        with transaction.atomic():
            renewed = Contract.objects.create(
                proposal=None,
                customer=contract.customer,
                number=new_number,
                title=f"{contract.title} (Renovação)",
                contract_type=contract.contract_type,
                billing_type=contract.billing_type,
                start_date=new_start,
                end_date=new_end,
                auto_renew=contract.auto_renew,
                renewal_days=contract.renewal_days,
                monthly_value=contract.monthly_value,
                hourly_rate=contract.hourly_rate,
                total_hours_monthly=contract.total_hours_monthly,
                status='active',
                notes=f"Renovação automática de {contract.number}",
                terms=contract.terms,
                created_by=contract.created_by,
            )

            # Copia services (escopo do contrato)
            for item in contract.service_items.all():
                ContractService.objects.create(
                    contract=renewed,
                    service=item.service,
                    notes=item.notes,
                    display_order=item.display_order,
                )

            # Copia payment_plan (OneToOne — pode nao existir em contratos legados)
            src_plan = getattr(contract, 'payment_plan', None)
            if src_plan is not None:
                ContractPaymentPlan.objects.create(
                    contract=renewed,
                    plan_type=src_plan.plan_type,
                    one_time_amount=src_plan.one_time_amount,
                    one_time_method=src_plan.one_time_method,
                    one_time_installments=src_plan.one_time_installments,
                    one_time_first_due=src_plan.one_time_first_due,
                    one_time_notes=src_plan.one_time_notes,
                    recurring_amount=src_plan.recurring_amount,
                    recurring_method=src_plan.recurring_method,
                    recurring_day_of_month=src_plan.recurring_day_of_month,
                    recurring_duration_months=src_plan.recurring_duration_months,
                    recurring_first_due=src_plan.recurring_first_due,
                    recurring_notes=src_plan.recurring_notes,
                )

            contract.status = 'renewed'
            contract.save(update_fields=['status'])

        renewed_count += 1
        logger.info(f"Contrato {contract.number} renovado automaticamente como {new_number}")

    return {
        'expiring_soon': expiring_soon.count(),
        'expired': expired_count,
        'renewed': renewed_count,
    }
