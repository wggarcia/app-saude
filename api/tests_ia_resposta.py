"""Respostas da IA com bloco de pensamento, usando o SDK real sem rede."""
import json
from io import StringIO
from unittest.mock import patch

import anthropic
import httpx
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings

from .email_ai import gerar_email
from .ia_resposta import RespostaIAInvalidaError, texto_da_resposta
from .models import EmailProspeccao, LeadProspeccao

PENSAMENTO = {"type": "thinking", "thinking": "", "signature": "abc"}
EMAIL = {"type": "text", "text": (
    "---ASSUNTO---\nTeste\n---CORPO_HTML---\n<p>Oi</p>\n"
    "---CORPO_TEXTO---\nOi\n---FIM---"
)}


class APIFalsa:
    """Troca o cliente da Anthropic por um que responde localmente."""

    def __init__(self, content, stop_reason="end_turn"):
        self.pedidos = []
        self._corpo = {
            "id": "msg_1", "type": "message", "role": "assistant",
            "model": "claude-haiku-5-5", "content": content,
            "stop_reason": stop_reason, "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        self._cliente = anthropic.Anthropic(
            api_key="teste",
            http_client=httpx.Client(transport=httpx.MockTransport(self._responder)),
        )

    def _responder(self, request):
        self.pedidos.append(json.loads(request.content))
        return httpx.Response(200, json=self._corpo)

    def ativar(self):
        return patch("anthropic.Anthropic", return_value=self._cliente)


def _lead(n=1, **extra):
    return LeadProspeccao(
        segmento="sst", tipo="clinica_ocupacional", nome=f"Lead {n}",
        empresa=f"Clinica {n}", email=f"lead{n}@example.com", **extra,
    )


@override_settings(ANTHROPIC_API_KEY="teste")
class GerarEmailTests(SimpleTestCase):
    def test_le_o_texto_depois_do_bloco_de_pensamento(self):
        api = APIFalsa([PENSAMENTO, EMAIL])
        with api.ativar():
            r = gerar_email(_lead())
        self.assertEqual(r, {"assunto": "Teste", "corpo_html": "<p>Oi</p>", "corpo_texto": "Oi"})
        self.assertEqual(api.pedidos[0]["thinking"], {"type": "disabled"})

    def test_recusa_resposta_que_nao_pode_virar_email(self):
        casos = {
            "so pensamento": ([PENSAMENTO], "max_tokens"),
            "cortada": ([EMAIL], "max_tokens"),
            "sem marcadores": ([{"type": "text", "text": "Oi"}], "end_turn"),
        }
        for nome, (content, stop) in casos.items():
            with self.subTest(nome), APIFalsa(content, stop).ativar():
                with self.assertRaises(RespostaIAInvalidaError):
                    gerar_email(_lead())

    def test_texto_vazio_quando_so_ha_pensamento(self):
        api = APIFalsa([PENSAMENTO])
        r = api._cliente.messages.create(model="x", max_tokens=1, messages=[])
        self.assertEqual(texto_da_resposta(r), "")


@override_settings(ANTHROPIC_API_KEY="teste")
class LoteProspeccaoTests(TestCase):
    def setUp(self):
        for n in range(8):
            _lead(n).save()

    def _rodar(self, comando, api):
        # enviar_email é sempre trocado: teste nunca fala com o Brevo.
        with api.ativar(), \
                patch("api.management.commands.enviar_prospeccao_diaria.enviar_email", return_value=True) as e1, \
                patch("api.brevo_service.enviar_email", return_value=True) as e2, \
                patch("api.management.commands.enviar_prospeccao_diaria.time.sleep"):
            call_command(comando, stdout=StringIO(), stderr=StringIO())
        return e1.call_count + e2.call_count

    def test_envio_para_apos_cinco_falhas_seguidas(self):
        api = APIFalsa([PENSAMENTO], "max_tokens")
        self.assertEqual(self._rodar("enviar_prospeccao_diaria", api), 0)
        self.assertEqual(len(api.pedidos), 5)
        self.assertEqual(EmailProspeccao.objects.count(), 0)

    def test_envio_segue_quando_a_ia_responde(self):
        api = APIFalsa([PENSAMENTO, EMAIL])
        self.assertEqual(self._rodar("enviar_prospeccao_diaria", api), 8)
        self.assertEqual(LeadProspeccao.objects.filter(status="email_enviado").count(), 8)

    def test_followup_para_apos_cinco_falhas_seguidas(self):
        from django.utils import timezone
        LeadProspeccao.objects.update(status="email_enviado", proximo_followup_em=timezone.now())
        api = APIFalsa([PENSAMENTO], "max_tokens")
        self.assertEqual(self._rodar("processar_followups", api), 0)
        self.assertEqual(len(api.pedidos), 5)
