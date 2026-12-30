"""Simulação de casos: horário plausível e nenhum efeito sobre indicador real."""
import json
from datetime import datetime
from io import StringIO
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.core.cache import cache
from django.core.management import call_command
from django.test import RequestFactory, TestCase
from django.utils import timezone

from api.governanca import api_matriz_decisao
from api.models import RegistroSintoma
from api.test_public_integrity import _OwnerSharesDefaultMixin
from api.views import _empresa_app_publico

class SimulacaoCasosTests(_OwnerSharesDefaultMixin, TestCase):
    databases = {"default", "owner"}

    def setUp(self):
        super().setUp()
        cache.clear()
        self.empresa = _empresa_app_publico()

    def _simular(self):
        call_command("simular_casos_mpox_covid", total=40, mpox=20, dias=2,
                     aplicar=True, stdout=StringIO())

    def _matriz(self):
        resposta = api_matriz_decisao(RequestFactory().get("/api/governanca/matriz-decisao"))
        return json.loads(resposta.content)["indicadores"]

    def _radar(self):
        resposta = self.client.get("/api/public/radar-local", {
            "cidade": "Niterói", "estado": "Rio de Janeiro", "bairro": "Icaraí"})
        self.assertEqual(resposta.status_code, 200)
        return resposta.json()

    def test_nenhum_caso_simulado_fica_no_futuro(self):
        # 8h20 em Brasília: quase todo horário sorteado para hoje seria futuro.
        agora = datetime(2026, 12, 30, 8, 20, tzinfo=ZoneInfo("America/Sao_Paulo"))
        with patch.object(timezone, "now", return_value=agora):
            self._simular()
        datas = list(RegistroSintoma.objects.values_list("data_registro", flat=True))
        self.assertEqual(len(datas), 40)
        self.assertLessEqual(max(datas), agora)
        self.assertIn(agora.date(), {timezone.localtime(d).date() for d in datas})

    def test_matriz_de_decisao_ignora_casos_simulados(self):
        self._simular()
        self.assertEqual(self._matriz()["registros_7d"], 0)
        RegistroSintoma.objects.create(
            empresa=self.empresa, febre=True, cidade="Niterói", estado="Rio de Janeiro")
        self.assertEqual(self._matriz()["registros_7d"], 1)

    def test_radar_sem_casos_nao_aponta_doenca(self):
        dados = self._radar()
        self.assertIsNone(dados["radar"]["doenca_dominante"])
        self.assertEqual(dados["doencas_provaveis"], [])

    def test_radar_com_caso_real_continua_apontando_doenca(self):
        RegistroSintoma.objects.create(
            empresa=self.empresa, febre=True, tosse=True, perda_olfato_paladar=True,
            cidade="Niterói", estado="Rio de Janeiro", bairro="Icaraí")
        self.assertTrue(self._radar()["radar"]["doenca_dominante"])
