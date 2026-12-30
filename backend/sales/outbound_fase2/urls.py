"""URLs da Prospecção Outbound — Fase 2."""
from django.urls import path

from .views import (
    EmailSequenceTickView,
    OutboundConfigView,
    OutboundOpsDashboardView,
    ProspectAISimulateView,
    ProspectCallAttemptView,
    ProspectConfirmAttendanceView,
    ProspectConfirmSlotView,
    ProspectEmailEnrollView,
    ProspectEmailEventView,
    ProspectNoShowView,
    ProspectOfferSlotsView,
    ProspectRemindersView,
    ProspectUniversalOptOutView,
    ProspectVoiceDispatchView,
    ProspectWhatsAppOptInView,
    ProspectWhatsAppSendView,
    WhatsAppWebhookView,
)

urlpatterns = [
    path('config/', OutboundConfigView.as_view(), name='outbound-f2-config'),
    path('ops-dashboard/', OutboundOpsDashboardView.as_view(), name='outbound-f2-ops-dashboard'),
    path('whatsapp-webhook/', WhatsAppWebhookView.as_view(), name='outbound-f2-whatsapp-webhook'),
    path('email-sequence/tick/', EmailSequenceTickView.as_view(), name='outbound-f2-email-tick'),
    path('prospects/<int:prospect_id>/call-attempt/', ProspectCallAttemptView.as_view(), name='outbound-f2-call-attempt'),
    path('prospects/<int:prospect_id>/voice-dispatch/', ProspectVoiceDispatchView.as_view(), name='outbound-f2-voice-dispatch'),
    path('prospects/<int:prospect_id>/whatsapp-opt-in/', ProspectWhatsAppOptInView.as_view(), name='outbound-f2-whatsapp-opt-in'),
    path('prospects/<int:prospect_id>/whatsapp-send/', ProspectWhatsAppSendView.as_view(), name='outbound-f2-whatsapp-send'),
    path('prospects/<int:prospect_id>/opt-out/', ProspectUniversalOptOutView.as_view(), name='outbound-f2-opt-out'),
    path('prospects/<int:prospect_id>/ai-simulate/', ProspectAISimulateView.as_view(), name='outbound-f2-ai-simulate'),
    path('prospects/<int:prospect_id>/offer-slots/', ProspectOfferSlotsView.as_view(), name='outbound-f2-offer-slots'),
    path('prospects/<int:prospect_id>/confirm-slot/', ProspectConfirmSlotView.as_view(), name='outbound-f2-confirm-slot'),
    path('prospects/<int:prospect_id>/confirm-attendance/', ProspectConfirmAttendanceView.as_view(), name='outbound-f2-confirm-attendance'),
    path('prospects/<int:prospect_id>/no-show/', ProspectNoShowView.as_view(), name='outbound-f2-no-show'),
    path('prospects/<int:prospect_id>/reminders/', ProspectRemindersView.as_view(), name='outbound-f2-reminders'),
    path('prospects/<int:prospect_id>/email-enroll/', ProspectEmailEnrollView.as_view(), name='outbound-f2-email-enroll'),
    path('prospects/<int:prospect_id>/email-event/', ProspectEmailEventView.as_view(), name='outbound-f2-email-event'),
]
