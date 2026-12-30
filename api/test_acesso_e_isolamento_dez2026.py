"""Regressões de acesso, isolamento entre empresas e rotas que recusavam quem tinha direito."""
import json
from datetime import date, timedelta
from unittest import mock

import jwt
from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.test import Client, RequestFactory, SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from . import epidemiologia_ml, middleware
from .models import (
    AuditoriaInstitucional, CentroResponsabilidade, CheckinDiarioCorporativo,
    ColaboradorAliasCorporativo, CustoAssistencial, Empresa, EntregaEPI, EPIItem, FuncionarioSST,
    MensagemChat, PedidoApoioCorporativo, SolicitacaoExame,
)
from .views_comunicacao import _alias_uuid_antigo, alias_do_funcionario
from .views_funcionario_portal import _token_funcionario


def _empresa(nome, pacote="empresa_nacional_1000", sessao=True):
    return Empresa.objects.create(
        nome=nome, email=f"{nome.lower().replace(' ', '')}@x.com", senha=make_password("x"),
        ativo=True, pacote_codigo=pacote, sessao_ativa_chave=f"chave-{nome}" if sessao else None,
    )


def _cliente(empresa, **extra):
    c = Client()
    c.cookies["auth_token"] = jwt.encode({
        "empresa_id": empresa.id, "principal_kind": "empresa", "principal_id": empresa.id,
        "session_key": empresa.sessao_ativa_chave, "exp": timezone.now() + timedelta(hours=1), **extra,
    }, settings.JWT_SECRET_KEY, algorithm="HS256")
    return c


def _func(empresa, nome="Ana", cpf="52998224725"):
    return FuncionarioSST.objects.create(empresa=empresa, nome=nome, cpf=cpf, cargo="Op", ativo=True)


def _bearer(func):
    return {"HTTP_AUTHORIZATION": f"Bearer {_token_funcionario(func)}"}


class TokenDeSessaoTests(TestCase):
    """Só token de sessão da empresa abre o painel da empresa."""

    ROTAS = ("/api/sst/funcionarios", "/api/corporativo/cargos", "/api/governanca/auditoria")

    def test_token_do_trabalhador_nao_abre_o_painel(self):
        for sessao in (False, True):
            func = _func(_empresa(f"Emp {sessao}", sessao=sessao))
            for rota in self.ROTAS:
                self.assertEqual(self.client.get(rota, **_bearer(func)).status_code, 401, rota)
                c = Client()
                c.cookies["auth_token"] = _token_funcionario(func)
                self.assertEqual(c.get(rota).status_code, 401, rota)

    def test_token_antigo_nao_vale_depois_do_logout(self):
        empresa = _empresa("Saiu")
        c = _cliente(empresa)
        self.assertEqual(c.get("/api/corporativo/cargos").status_code, 200)
        Empresa.objects.filter(id=empresa.id).update(sessao_ativa_chave=None)
        for rota in self.ROTAS:
            self.assertEqual(c.get(rota).status_code, 401, rota)


class AuditoriaInstitucionalTests(TestCase):
    def test_empresa_ve_so_a_propria_trilha(self):
        a, b = _empresa("A"), _empresa("B")
        AuditoriaInstitucional.objects.create(empresa=a, acao="da_a")
        AuditoriaInstitucional.objects.create(empresa=b, acao="da_b")
        AuditoriaInstitucional.objects.create(empresa=None, acao="plataforma")
        acoes = {i["acao"] for i in _cliente(a).get("/api/governanca/auditoria").json()["auditoria"]}
        self.assertIn("da_a", acoes)
        self.assertFalse(acoes & {"da_b", "plataforma"})


class VinculoEntreEmpresasTests(TestCase):
    def test_nao_vincula_registro_de_outro_hospital(self):
        a, b = _empresa("HA", "hospital_grupo"), _empresa("HB", "hospital_grupo")
        de_a = CentroResponsabilidade.objects.create(empresa=a, codigo="1", nome="UTI A")
        de_b = CentroResponsabilidade.objects.create(empresa=b, codigo="1", nome="UTI B")
        c = _cliente(a)

        def lancar(centro_id):
            return c.post("/api/hospital/custos/lancamentos/",
                          data=json.dumps({"valor": 10, "centro_id": centro_id}),
                          content_type="application/json").status_code

        self.assertEqual(lancar(de_b.id), 400)
        self.assertEqual(lancar("abc"), 400)
        self.assertFalse(CustoAssistencial.objects.exists())
        self.assertEqual(lancar(de_a.id), 201)
        self.assertEqual(lancar(None), 201)


class PainelCorporativoTests(TestCase):
    def test_empresa_logada_acessa_resumo_de_rh(self):
        c = _cliente(_empresa("RH"))
        self.assertEqual(c.get("/api/corporativo/rh/resumo/").status_code, 200)
        self.assertEqual(self.client.get("/api/corporativo/rh/resumo/").status_code, 401)


class ConfirmarEpiPeloAppTests(TestCase):
    def setUp(self):
        self.empresa = _empresa("EPI")
        self.func = _func(self.empresa)
        epi = EPIItem.objects.create(empresa=self.empresa, nome="Luva")
        self.entrega = EntregaEPI.objects.create(
            empresa=self.empresa, funcionario=self.func, epi=epi, data_entrega=date.today())

    def _confirmar(self, func):
        return self.client.post(
            f"/api/sst/biometria/entregas/{self.entrega.id}/confirmar/",
            data=json.dumps({"foto_base64": "abc"}), content_type="application/json", **_bearer(func))

    def test_trabalhador_confirma_a_propria_entrega(self):
        self.assertEqual(self._confirmar(self.func).status_code, 200)
        self.entrega.refresh_from_db()
        self.assertTrue(self.entrega.biometria_confirmada)

    def test_trabalhador_nao_confirma_entrega_de_colega(self):
        colega = _func(self.empresa, "Bia", "11144477735")
        self.assertEqual(self._confirmar(colega).status_code, 404)
        self.entrega.refresh_from_db()
        self.assertFalse(self.entrega.biometria_confirmada)


class ChatDoTrabalhadorTests(TestCase):
    def setUp(self):
        self.empresa = _empresa("Chat")
        self.func = _func(self.empresa)

    def test_conversa_pelo_app_chega_ao_painel_e_volta(self):
        c = Client(enforce_csrf_checks=True)
        r = c.post("/api/funcionario/chat", data=json.dumps({"texto": "oi"}),
                   content_type="application/json", **_bearer(self.func))
        self.assertEqual(r.status_code, 200)
        painel = _cliente(self.empresa)
        sala = painel.get("/api/comunicacao/salas/").json()["salas"][0]
        self.assertEqual(sala["nome"], "Ana")
        painel.post(f"/api/comunicacao/sala/{sala['id']}/enviar/", data=json.dumps({"texto": "olá"}),
                    content_type="application/json")
        textos = [m["texto"] for m in c.get("/api/funcionario/chat", **_bearer(self.func)).json()["mensagens"]]
        self.assertEqual(textos, ["oi", "olá"])

    def test_exige_login(self):
        self.assertEqual(self.client.get("/api/funcionario/chat").status_code, 401)

    def test_codigo_previsivel_nao_abre_conversa_e_e_convertido(self):
        antigo = _alias_uuid_antigo(self.empresa.id, self.func.id)
        for codigo in (antigo, f"sst-{self.func.id}"):
            alias = ColaboradorAliasCorporativo.objects.create(empresa=self.empresa, alias_publico=codigo)
            self.assertEqual(self.client.get(f"/api/corporativo/{codigo}/chat/mensagens/").status_code, 404)
            alias.delete()
        alias = ColaboradorAliasCorporativo.objects.create(empresa=self.empresa, alias_publico=antigo)
        novo = alias_do_funcionario(self.func)
        self.assertEqual(novo.pk, alias.pk)
        self.assertNotEqual(novo.alias_publico, antigo)
        self.assertEqual(alias_do_funcionario(self.func).pk, alias.pk)
        url = f"/api/corporativo/{novo.alias_publico}/chat/enviar/"
        r = Client(enforce_csrf_checks=True).post(url, data='{"texto": "a"}', content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(MensagemChat.objects.count(), 1)


class AppWebDoColaboradorTests(TestCase):
    def test_checkins_do_dia_se_somam_e_apoio_e_registrado(self):
        empresa = _empresa("Web")
        codigo = empresa.codigo_acesso_corporativo
        c = Client(enforce_csrf_checks=True)

        def post(rota, corpo):
            return c.post(f"/api/colab/{codigo}/{rota}/", data=json.dumps(corpo),
                          content_type="application/json").status_code

        self.assertEqual(post("checkin-diario", {}), 404)  # ainda sem abrir o app
        self.assertEqual(c.get(f"/colaborador/c/{codigo}/").status_code, 200)
        self.assertEqual(post("checkin-diario", {"humor": 5}), 201)
        self.assertEqual(post("checkin-diario", {"dor_fisica": 4, "febre": True}), 200)
        ck = CheckinDiarioCorporativo.objects.get(empresa=empresa)
        self.assertEqual((ck.humor, ck.dor_fisica, ck.febre), (5, 4, True))
        self.assertEqual(post("checkin-semanal", {"carga_emocional": 2}), 201)
        self.assertEqual(post("conflito", {"descricao": "x"}), 201)
        self.assertEqual(post("apoio", {"relato": "ajuda", "deseja_contato": True}), 201)
        self.assertEqual(PedidoApoioCorporativo.objects.get().empresa_id, empresa.id)
        self.assertEqual(c.get(f"/api/colab/{codigo}/conteudos/").status_code, 200)
        r = c.get(f"/colaborador/c/{codigo}/chat/", follow=True)
        self.assertContains(r, "chat/enviar")

    def test_codigo_inexistente(self):
        self.assertEqual(self.client.get("/api/colab/naoexiste/conteudos/").status_code, 404)


class LinkDaClinicaTests(TestCase):
    def test_clinica_sem_login_envia_o_resultado(self):
        empresa = _empresa("Cli")
        sol = SolicitacaoExame.objects.create(empresa=empresa, funcionario=_func(empresa))
        link = _cliente(empresa).post(f"/api/sst/solicitacoes-exame/{sol.id}/link-resultado",
                                      data="{}", content_type="application/json").json()["link"]
        caminho = "/clinica/" + link.split("/clinica/", 1)[1]
        c = Client(enforce_csrf_checks=True)
        self.assertEqual(c.get(caminho).status_code, 200)
        r = c.post(caminho, data='{"resposta_clinica": "Apto"}', content_type="application/json")
        self.assertEqual(r.status_code, 200)
        sol.refresh_from_db()
        self.assertEqual((sol.status, sol.resposta_clinica), ("realizado", "Apto"))
        self.assertEqual(c.get(f"/clinica/resultado/{sol.id}/ffffffff.abc/").status_code, 403)


class PaginaExecutivaTests(TestCase):
    def test_empresa_e_redirecionada_sem_erro(self):
        self.assertEqual(_cliente(_empresa("Exec")).get("/executive/").status_code, 302)


class LimiteDeLoginTests(SimpleTestCase):
    @override_settings(TRUST_X_FORWARDED_FOR=False)
    def test_chave_por_ip_nunca_e_compartilhada_por_falta_de_ip(self):
        rf = RequestFactory()
        sem_ip = rf.post("/api/login", REMOTE_ADDR="")
        self.assertEqual(middleware._rate_limit_keys(sem_ip), [])
        cf = rf.post("/api/login", REMOTE_ADDR="", HTTP_CF_CONNECTING_IP="203.0.113.7")
        self.assertEqual(middleware._rate_limit_keys(cf), ["login_attempts:ip:203.0.113.7"])


class RiscoOficialEmLoteTests(TestCase):
    def test_um_chamado_ao_modelo_por_doenca(self):
        import numpy as np
        serie = [(2026, s, float(s)) for s in range(1, 9)]
        por_estado = {"SP": serie, "RJ": serie, "XX": serie[:2]}
        modelo = mock.Mock(classes_=np.array([0, 1]))
        modelo.predict_proba.return_value = np.array([[0.8, 0.2], [0.3, 0.7]])
        bundle = {"fonte_id": "f", "indicador": "i", "model": modelo, "estados": ["RJ", "SP", "XX"]}
        with mock.patch.object(epidemiologia_ml, "_carregar_modelo", return_value=bundle), \
             mock.patch.object(epidemiologia_ml, "_coletar_series", return_value=por_estado):
            mapa = epidemiologia_ml.mapa_risco_oficial_por_estado("f", "i")
        self.assertEqual(mapa, {"SP": 0.2, "RJ": 0.7})
        modelo.predict_proba.assert_called_once()


class DadoInvalidoTests(TestCase):
    """Formulário incompleto ou filtro errado responde 400 com explicação, não erro interno."""

    def setUp(self):
        self.c = _cliente(_empresa("Inv", "hospital_grupo"))
        self.url = "/api/hospital/ccih/isolamentos"

    def _post(self, corpo):
        return self.c.post(self.url, data=corpo, content_type="application/json")

    def test_campo_faltando(self):
        r = self._post("{}")
        self.assertEqual(r.status_code, 400)
        self.assertIn("paciente_nome", r.json()["erro"])

    def test_json_quebrado_ou_lista(self):
        self.assertEqual(self._post("{nao").status_code, 400)
        self.assertEqual(self._post("[]").status_code, 400)
        # rota que ainda lê o JSON por conta própria
        for corpo in ("{nao", "[]"):
            r = self.c.post("/api/contratos/", data=corpo, content_type="application/json")
            self.assertEqual(r.status_code, 400)

    def test_filtro_que_nao_e_numero(self):
        self.assertEqual(self.c.get("/api/ia/populacao?dias=abc").status_code, 400)

    def test_erro_do_sistema_continua_500(self):
        c = _cliente(_empresa("Inv2", "hospital_grupo"))
        c.raise_request_exception = False
        with mock.patch("api.views_hospital_ccih.ler_corpo", side_effect=KeyError("bug")):
            r = c.post(self.url, data="{}", content_type="application/json")
        self.assertEqual(r.status_code, 500)


class LimiteDeLoginPorContaTests(TestCase):
    def test_login_do_trabalhador_limita_a_conta_e_nao_o_wifi(self):
        from django.core.cache import cache
        cache.clear()
        rf = RequestFactory()

        def tentar(email):
            req = rf.post("/api/funcionario/login", data=json.dumps({"email": email}),
                          content_type="application/json", REMOTE_ADDR="203.0.113.9")
            return middleware._rate_limit_login(req, so_conta=True)

        with mock.patch.object(middleware.sys, "argv", ["x"]), override_settings(DJANGO_ENV="production"):
            limite = middleware._LOGIN_MAX_ATTEMPTS
            self.assertFalse(any(tentar("a@x.com") for _ in range(limite)))
            self.assertTrue(tentar("a@x.com"))
            self.assertFalse(tentar("b@x.com"))
        cache.clear()
