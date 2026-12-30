"""Dublês de teste da Fase 2 outbound: transporte HTTP e modelo de linguagem roteirizado.

Nenhum deles abre conexão de rede. Servem para verificar a MECÂNICA (montagem do
pedido, leitura da resposta, proteções, passagem para humano) — nunca a qualidade
de um modelo real.
"""
from __future__ import annotations

import json

from sales.outbound_fase2.llm import LLMAdapter, LLMResponse
from sales.outbound_fase2.transport import HttpResponse, HttpTransport


class FakeTransport(HttpTransport):
    """Transporte que devolve respostas enfileiradas e registra cada pedido."""

    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.calls: list[dict] = []

    def queue(self, item) -> None:
        self.responses.append(item)

    def request(self, method, url, *, headers=None, json_body=None, timeout=10.0):
        self.calls.append({
            'method': method,
            'url': url,
            'headers': dict(headers or {}),
            'json': json_body,
            'timeout': timeout,
        })
        if not self.responses:
            raise AssertionError('FakeTransport sem resposta enfileirada para este pedido.')
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def json_response(status: int, payload) -> HttpResponse:
    return HttpResponse(status=status, body=json.dumps(payload).encode('utf-8'))


def model_json(**fields) -> str:
    """Saída JSON do modelo com padrões razoáveis para os campos não informados."""
    data = {
        'intent': 'qualification',
        'reply_text': 'Entendi! Hoje, como vocês acompanham a operação do primeiro contato até a entrega?',
        'action': 'ask_question',
        'slot_index': None,
        'handoff_human': False,
    }
    data.update(fields)
    return json.dumps(data, ensure_ascii=False)


class ScriptedLLMAdapter(LLMAdapter):
    """Modelo falso: devolve, em ordem, os textos (ou exceções) roteirizados.

    `default` (opcional) é usado quando o roteiro acaba. Registra system e messages
    de cada chamada em `calls` para os testes inspecionarem o que iria ao provedor.
    """

    provider_name = 'scripted'

    def __init__(self, outputs=None, *, default: str | None = None, input_tokens: int = 120, output_tokens: int = 60):
        super().__init__(model='scripted-test', api_key='', transport=None, timeout=1.0)
        self.outputs = list(outputs or [])
        self.default = default
        self.calls: list[dict] = []
        self._in = input_tokens
        self._out = output_tokens

    def complete(self, *, system: str, messages: list[dict], max_output_tokens: int) -> LLMResponse:
        self.calls.append({'system': system, 'messages': [dict(m) for m in messages], 'max_output_tokens': max_output_tokens})
        if self.outputs:
            item = self.outputs.pop(0)
        elif self.default is not None:
            item = self.default
        else:
            raise AssertionError('ScriptedLLMAdapter sem saída roteirizada.')
        if isinstance(item, Exception):
            raise item
        if callable(item):
            item = item(system=system, messages=messages)
        return LLMResponse(
            text=item,
            input_tokens=self._in,
            output_tokens=self._out,
            provider=self.provider_name,
            model=self.model,
            finish_reason='end_turn',
        )
