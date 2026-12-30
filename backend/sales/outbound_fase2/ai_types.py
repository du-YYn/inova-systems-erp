"""Tipos compartilhados da assistente do WhatsApp."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class AIQualificationResult:
    intent: str
    reply_text: str
    action: str
    handoff_human: bool = False
    opt_out_triggered: bool = False
    meeting_scheduled: bool = False
    meta: dict = field(default_factory=dict)
