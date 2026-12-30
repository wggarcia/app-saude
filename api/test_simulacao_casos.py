"""Simulação de casos: horário plausível e nenhum efeito sobre indicador real."""
import json
import random
import secrets
from datetime import datetime, timedelta
from io import StringIO
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth.hashers import make_password
from django.core.cache import cache
from django.core.management import call_command
from django.test import RequestFactory, TestCase
from django.utils import timezone

from api import epidemiologia
from api.fontes_oficiais_brasil import _municipios_por_sinal
from api.governanca import api_matriz_decisao
from api.inteligencia import casos_ultimas_24h
from api.management.commands.simular_casos_brasil import repartir_casos
from api.models import Empresa, RegistroSintoma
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


class DemonstracaoGovernoTests(_OwnerSharesDefaultMixin, TestCase):
    databases = {"default", "owner"}
    ROTA = "/api/epidemiologia/demonstracao"

    def setUp(self):
        super().setUp()
        cache.clear()
        epidemiologia.clear_panorama_cache()
        _empresa_app_publico()

    def _entrar(self, tipo):
        senha = secrets.token_hex(8)
        conta = Empresa.objects.create(
            nome="Conta", email="conta@teste.com", senha=make_password(senha),
            ativo=True, tipo_conta=tipo, acesso_governo=tipo == Empresa.TIPO_GOVERNO)
        self.client.post("/api/login", data=json.dumps({
            "email": conta.email, "senha": senha, "device_id": "dev"}),
            content_type="application/json")

    def test_governo_ve_os_simulados_so_na_demonstracao(self):
        self._entrar(Empresa.TIPO_GOVERNO)
        vazio = self.client.get(self.ROTA).json()
        self.assertEqual(vazio["casos_simulados_30d"], 0)

        call_command("simular_casos_mpox_covid", total=20, mpox=10, dias=2,
                     aplicar=True, stdout=StringIO())
        demo = self.client.get(self.ROTA)
        self.assertEqual(demo.json()["casos_simulados_30d"], 20)
        self.assertTrue(demo.json()["simulacao_incluida"])
        self.assertIn("no-store", demo["Cache-Control"])

        publico = self.client.get("/api/epidemiologia").json()
        self.assertEqual(publico["overview"]["raw_total_cases"], 0)
        self.assertNotIn("simulacao_incluida", publico)

        painel = self.client.get("/dashboard-governo/")
        self.assertContains(painel, 'id="demoBtn"')
        self.assertContains(painel, 'id="demoBanner"')

    def test_outras_contas_nao_abrem_a_demonstracao(self):
        self.assertEqual(self.client.get(self.ROTA).status_code, 401)
        self._entrar(Empresa.TIPO_EMPRESA)
        self.assertEqual(self.client.get(self.ROTA).status_code, 403)


class SimulacaoEstandeTests(_OwnerSharesDefaultMixin, TestCase):
    databases = {"default", "owner"}
    COMANDO = "api.management.commands.simulacao_estande_riw.time.sleep"

    def setUp(self):
        super().setUp()
        cache.clear()
        epidemiologia.clear_panorama_cache()
        self.empresa = _empresa_app_publico()
        RegistroSintoma.objects.create(
            empresa=self.empresa, febre=True, cidade="Niterói", estado="Rio de Janeiro")

    def _rodar(self):
        call_command("simulacao_estande_riw", duracao=10, pico=2,
                     stdout=StringIO(), stderr=StringIO())

    def test_ciclo_completo_remove_so_os_simulados(self):
        with patch(self.COMANDO):
            self._rodar()
        self.assertEqual(RegistroSintoma.objects.count(), 1)

    def test_interrupcao_remove_os_simulados(self):
        for erro in (KeyboardInterrupt, SystemExit(129)):
            with patch(self.COMANDO, side_effect=[None, None, erro]):
                with self.assertRaises((KeyboardInterrupt, SystemExit)):
                    self._rodar()
            self.assertEqual(RegistroSintoma.objects.count(), 1)


class SimulacaoBrasilTests(_OwnerSharesDefaultMixin, TestCase):
    databases = {"default", "owner"}

    def setUp(self):
        super().setUp()
        cache.clear()
        epidemiologia.clear_panorama_cache()
        self.empresa = _empresa_app_publico()
        self.real = RegistroSintoma.objects.create(
            empresa=self.empresa, febre=True, cidade="Niterói", estado="Rio de Janeiro",
            bairro="Icaraí", latitude=-22.9, longitude=-43.1)

    def _rodar(self, **opcoes):
        saida = StringIO()
        opcoes = {"total": 160, "rj": 100, "mpox": 60, "aplicar": True, "semente": 1, **opcoes}
        call_command("simular_casos_brasil", stdout=saida, **opcoes)
        return saida.getvalue()

    def _simulados(self):
        return RegistroSintoma.objects.filter(fonte_referencia__startswith="simulacao-brasil-")

    def test_divisao_padrao_cobre_todo_o_rj_e_todos_os_estados(self):
        casos = repartir_casos(random.Random(1), 5000, 1000)
        rj = [m for m in casos if m["codigo_uf"] == 33]
        self.assertEqual((len(casos), len(rj)), (5000, 1000))
        self.assertEqual(len({m["codigo_ibge"] for m in rj}), 92)
        self.assertEqual(len({m["codigo_uf"] for m in casos}), 27)

    def test_sem_aplicar_nao_grava(self):
        self._rodar(aplicar=False)
        self.assertEqual(self._simulados().count(), 0)

    def test_nova_rodada_substitui_a_anterior_e_preserva_o_real(self):
        self._rodar()
        antigos = set(self._simulados().values_list("pk", flat=True))
        self._rodar()
        self.assertEqual(self._simulados().count(), 160)
        self.assertFalse(antigos & set(self._simulados().values_list("pk", flat=True)))
        self.assertTrue(RegistroSintoma.objects.filter(pk=self.real.pk).exists())
        datas = self._simulados().values_list("data_registro", flat=True)
        self.assertLessEqual(max(datas), timezone.now())
        self.assertGreater(len({d.date() for d in datas}), 3)

        self._rodar(limpar=True)
        self.assertEqual(list(RegistroSintoma.objects.values_list("pk", flat=True)), [self.real.pk])

    def test_so_repete_depois_do_prazo(self):
        self._rodar(a_cada=20)
        hoje = timezone.localdate()
        self._simulados().update(
            fonte_referencia=f"simulacao-brasil-{hoje - timedelta(days=19):%Y%m%d}")
        self.assertIn("Próxima em 1 dias", self._rodar(a_cada=20))
        self._simulados().update(
            fonte_referencia=f"simulacao-brasil-{hoje - timedelta(days=20):%Y%m%d}")
        self.assertIn("160 casos gravados; 160", self._rodar(a_cada=20))

    def test_nao_aparece_no_app_nem_nos_indicadores_reais(self):
        self._rodar()
        resumo = self.client.get("/api/public/resumo").json()["resumo"]
        self.assertEqual(resumo["registros_30d"], 1)
        publico = self.client.get("/api/epidemiologia").json()
        self.assertEqual(publico["overview"]["raw_total_cases"], 1)
        self.assertEqual(casos_ultimas_24h(), 1)
        self.assertEqual([m["total"] for m in _municipios_por_sinal() if m["total"]], [1])
