"""
Leitura segura das respostas da API da Anthropic.

Os modelos atuais (Haiku 5.5, Sonnet 5.5) pensam por padrão. Isso quebra de duas
formas o código escrito para os modelos anteriores:

1. O primeiro bloco da resposta passa a ser o de pensamento. No SDK 0.40, que não
   conhece esse tipo de bloco, `response.content[0].text` devolve None em vez de
   dar erro ali mesmo ('NoneType' object has no attribute 'index').
2. O pensamento sai do MESMO orçamento do max_tokens. Na prospecção ele consumia
   os 1500 tokens inteiros: a chamada era cobrada e voltava sem texto nenhum.

Por isso toda chamada passa SEM_PENSAMENTO[modelo] em extra_body, e todo texto é
lido por texto_da_resposta().
"""
from __future__ import annotations

HAIKU = "claude-haiku-5-5"
SONNET = "claude-sonnet-5-5"

# Vai por extra_body porque o SDK 0.40 rejeita o parâmetro `thinking`.
# O valor muda por modelo: o Sonnet 5.5 recusa "disabled" com erro 400.
SEM_PENSAMENTO = {
    HAIKU: {"thinking": {"type": "disabled"}},
    SONNET: {"thinking": {"type": "between_tools"}},
}


class RespostaIAInvalidaError(RuntimeError):
    """A IA respondeu, mas o texto veio vazio, cortado ou fora do formato."""


def texto_da_resposta(response) -> str:
    """Junta os blocos de texto da resposta. Devolve "" se não houver nenhum."""
    return "".join(
        b.text for b in (response.content or [])
        if getattr(b, "type", None) == "text" and getattr(b, "text", None)
    ).strip()


def texto_completo(response) -> str:
    """Como texto_da_resposta, mas recusa resposta vazia ou interrompida.

    Para texto que sai sem revisão humana (e-mail, post): meia mensagem é pior
    do que nenhuma.
    """
    motivo = getattr(response, "stop_reason", None)
    texto = texto_da_resposta(response)
    if motivo != "end_turn" or not texto:
        raise RespostaIAInvalidaError(
            f"resposta da IA incompleta (stop_reason={motivo}, {len(texto)} caracteres)"
        )
    return texto
