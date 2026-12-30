"""Fase 4 — a confirmação do diagnóstico alcança os envios do app, e só os que pode."""
import json
import uuid

from django.contrib.auth.hashers import make_password
from django.core.cache import cache
from django.test import Client, TestCase

from api.models import (
    AuditoriaInstitucional, DonoAuditoriaAcao, DonoSaaS, Empresa, EmpresaUsuario,
    RegistroSintoma,
)
from api.services.desfecho import (
    calibracao_da_conta, hipotese_do_motor, localizar_envio,
    territorio_da_conta,
)
from api.views import _empresa_app_publico

LISTAR = "/api/registro/desfecho/envios"
GRAVAR = "/api/registro/desfecho"
SENHA = "senha-teste-123"


def _governo(slug, cidade="", uf="", pacote="governo_municipio_pequeno", **extra):
    return Empresa.objects.create(
        nome=f"Conta {slug}", email=f"{slug}@teste.com", senha=make_password(SENHA),
        ativo=True, acesso_governo=True, tipo_conta=Empresa.TIPO_GOVERNO,
        cidade=cidade, uf=uf, pacote_codigo=pacote, max_dispositivos=10, **extra)


def _post(cliente, url, corpo):
    return cliente.post(url, json.dumps(corpo), content_type="application/json")


def _logar(email, senha=SENHA):
    c = Client()
    r = _post(c, "/api/login", {"email": email, "senha": senha, "device_id": f"dev-{email}"})
    assert r.status_code == 200, r.content
    return c


class DesfechoConfirmadoTests(TestCase):
    def setUp(self):
        cache.clear()
        self.publica = _empresa_app_publico()
        self.niteroi = _governo("niteroi", "Niteroi", "RJ")
        self.envio = self._envio("Niterói", "Rio de Janeiro")
        self.id = str(self.envio.id_anonimo)

    def _envio(self, cidade, estado, **extra):
        campos = {
            "febre": True, "dor_corpo": True, "device_id": "aparelho-secreto", "ip": "10.1.2.3",
            "bairro": "Icaraí", "classificacao": "Dengue (70% confiança) — também Zika",
            "diferencial": [{"doenca": "Dengue", "confianca": 70}, {"doenca": "Zika", "confianca": 20}],
            "fonte_referencia": "app_saude 1.0.31",
        }
        campos.update(extra)
        return RegistroSintoma.objects.create(
            empresa=self.publica, cidade=cidade, estado=estado, **campos)

    # ── o defeito original ───────────────────────────────────────────────────
    def test_governo_da_cidade_confirma_envio_do_app(self):
        c = _logar("niteroi@teste.com")
        r = c.get(LISTAR)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual([e["registro_id"] for e in r.json()["envios"]], [self.id])
        self.assertIn("Febre", r.json()["envios"][0]["sintomas"])

        r = _post(c, GRAVAR, {"registro_id": self.id, "doenca_confirmada": "Dengue"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.json()["acertou"])
        self.envio.refresh_from_db()
        self.assertEqual(self.envio.doenca_confirmada, "Dengue")

        r = c.get("/api/classificador/calibracao")
        self.assertEqual(r.json()["total_confirmados"], 1)

    def test_fluxo_completo_a_partir_do_app(self):
        r = Client().post("/api/public/registrar", json.dumps({
            "febre": True, "dor_corpo": True, "dor_cabeca": True,
            "latitude": -22.9068, "longitude": -43.1729,
        }), content_type="application/json", HTTP_X_DEVICE_ID="aparelho-novo")
        self.assertEqual(r.status_code, 200, r.content)
        d = r.json()
        _governo("local", d["local"]["cidade"], "RJ")
        c = _logar("local@teste.com")
        self.assertIn(d["registro_id"], c.get(LISTAR).content.decode())
        r = _post(c, GRAVAR,
                  {"registro_id": d["registro_id"], "doenca_confirmada": "Dengue"})
        self.assertEqual(r.status_code, 200, r.content)

    # ── quem não pode ────────────────────────────────────────────────────────
    def test_outra_cidade_nao_abre_nem_grava(self):
        _governo("guaruja", "Guarujá", "SP")
        c = _logar("guaruja@teste.com")
        self.assertEqual(c.get(LISTAR).json()["total"], 0)
        corpo = {"registro_id": self.id, "doenca_confirmada": "Zika"}
        r = _post(c, GRAVAR, corpo)
        self.assertEqual(r.status_code, 404)
        inexistente = _post(c, GRAVAR, {**corpo, "registro_id": str(uuid.uuid4())})
        self.assertEqual(r.json(), inexistente.json())
        self.envio.refresh_from_db()
        self.assertIsNone(self.envio.doenca_confirmada)

    def test_mesma_cidade_em_outro_estado_nao_abre(self):
        conta = _governo("homonima", "Niterói", "SP")
        self.assertIsNone(localizar_envio(conta, self.id))

    def test_conta_sem_territorio_nao_abre_nada(self):
        _governo("vazia")
        c = _logar("vazia@teste.com")
        self.assertEqual(c.get(LISTAR).status_code, 409)
        r = _post(c, GRAVAR, {"registro_id": self.id, "doenca_confirmada": "Zika"})
        self.assertEqual(r.status_code, 404)
        # UF sem cidade só vale para o pacote estadual
        self.assertIsNone(territorio_da_conta(_governo("incompleta", "", "RJ")))

    def test_conta_estadual_cobre_so_o_proprio_estado(self):
        rj = _governo("rj", "", "RJ", pacote="governo_estado")
        sp = _governo("sp", "", "SP", pacote="governo_estado")
        self.assertEqual(localizar_envio(rj, self.id), self.envio)
        self.assertIsNone(localizar_envio(sp, self.id))

    def test_conta_publica_e_empresa_privada_nao_entram(self):
        # A conta pública usa pacote de governo, mas é do tipo empresa.
        Empresa.objects.filter(pk=self.publica.pk).update(senha=make_password(SENHA))
        Empresa.objects.create(
            nome="Privada", email="privada@teste.com", senha=make_password(SENHA),
            ativo=True, cidade="Niteroi", uf="RJ")
        for email in (self.publica.email, "privada@teste.com"):
            c = _logar(email)
            self.assertEqual(c.get(LISTAR).status_code, 403, email)
            self.assertEqual(_post(c, GRAVAR, {"registro_id": self.id}).status_code, 403, email)
            self.assertEqual(c.get("/api/classificador/calibracao").status_code, 403, email)

    def test_sem_login(self):
        self.assertEqual(Client().get(LISTAR).status_code, 401)

    def test_usuario_sem_o_modulo_nao_abre(self):
        self.niteroi.rbac_estrito = True
        self.niteroi.save(update_fields=["rbac_estrito"])
        EmpresaUsuario.objects.create(
            empresa=self.niteroi, nome="Recepção", email="recepcao@teste.com",
            senha=make_password(SENHA), cargo="Recepcionista", ativo=True)
        c = _logar("recepcao@teste.com")
        self.assertEqual(c.get(LISTAR).status_code, 403)

    # ── privacidade ──────────────────────────────────────────────────────────
    def test_consulta_nao_expoe_identificadores_nem_a_hipotese(self):
        r = _logar("niteroi@teste.com").get(LISTAR)
        self.assertEqual(r.json()["total"], 1)
        for proibido in ("aparelho-secreto", "10.1.2.3", "Icara", "latitude", "Dengue"):
            self.assertNotIn(proibido, r.content.decode())

    def test_consulta_e_confirmacao_ficam_auditadas(self):
        c = _logar("niteroi@teste.com")
        c.get(LISTAR)
        _post(c, GRAVAR, {"registro_id": self.id, "doenca_confirmada": "Zika"})
        acoes = AuditoriaInstitucional.objects.filter(empresa=self.niteroi)
        self.assertEqual(acoes.get(acao="desfecho_envios_listados").detalhes["envios"], [self.id])
        self.assertEqual(acoes.get(acao="desfecho_confirmado").detalhes["depois"], "Zika")

    def test_filtros_e_paginacao(self):
        for _ in range(31):
            self._envio("Niterói", "RJ")
        self._envio("Niterói", "RJ", doenca_confirmada="Zika")
        self._envio("Niterói", "RJ", fonte_referencia="simulacao mpox")
        c = _logar("niteroi@teste.com")
        d = c.get(LISTAR, {"pagina": 2}).json()
        self.assertEqual((d["total"], d["paginas"], len(d["envios"])), (32, 2, 2))
        self.assertEqual(c.get(LISTAR, {"situacao": "confirmados"}).json()["total"], 1)
        self.assertEqual(c.get(LISTAR, {"situacao": "todos", "dias": "x"}).json()["total"], 33)

    # ── gravação ─────────────────────────────────────────────────────────────
    def test_corrige_e_desfaz_mas_nao_apaga_por_engano(self):
        c = _logar("niteroi@teste.com")
        _post(c, GRAVAR, {"registro_id": self.id, "doenca_confirmada": "Dengue"})
        self.assertEqual(_post(c, GRAVAR, {"registro_id": self.id}).status_code, 400)
        self.assertEqual(
            _post(c, GRAVAR, {"registro_id": self.id, "doenca_confirmada": "Gripe comum"}).status_code, 400)
        self.envio.refresh_from_db()
        self.assertEqual(self.envio.doenca_confirmada, "Dengue")
        _post(c, GRAVAR, {"registro_id": self.id, "doenca_confirmada": ""})
        self.envio.refresh_from_db()
        self.assertIsNone(self.envio.doenca_confirmada)

    def test_segunda_hipotese_nao_conta_como_acerto(self):
        r = _post(_logar("niteroi@teste.com"), GRAVAR,
                  {"registro_id": self.id, "doenca_confirmada": "Zika"})
        self.assertFalse(r.json()["acertou"])

    def test_hipotese_de_registro_antigo_sem_diferencial(self):
        for texto, esperado in (
            ("Dengue (70% confiança) — também Zika", "Dengue"),
            ("URGÊNCIA: Rigidez de nuca — Meningite (80% confiança)", "Meningite"),
            ("Sintomas insuficientes para classificação", None),
        ):
            r = RegistroSintoma(classificacao=texto)
            self.assertEqual(hipotese_do_motor(r), esperado, texto)

    def test_entradas_invalidas_nao_derrubam_a_rota(self):
        c = _logar("niteroi@teste.com")
        self.assertEqual(_post(c, GRAVAR, []).status_code, 400)
        self.assertEqual(_post(c, GRAVAR, {}).status_code, 400)
        for id_ in ("x", 123, [1], str(uuid.uuid4())):
            r = _post(c, GRAVAR, {"registro_id": id_, "doenca_confirmada": "Zika"})
            self.assertEqual(r.status_code, 404, id_)

    def test_calibracao_so_conta_o_territorio_e_ignora_simulados(self):
        self._envio("Niterói", "RJ", doenca_confirmada="Dengue")
        self._envio("São Paulo", "SP", doenca_confirmada="Dengue")
        self._envio("Niterói", "RJ", doenca_confirmada="Dengue", fonte_referencia="simulacao mpox")
        self.assertEqual(calibracao_da_conta(self.niteroi)["total_confirmados"], 1)

    # ── tela e console ───────────────────────────────────────────────────────
    def test_tela_abre_e_aparece_no_menu(self):
        r = _logar("niteroi@teste.com").get("/governo/epidemiologia/confirmar-diagnostico/")
        self.assertContains(r, "Niteroi/RJ")
        self.assertContains(r, 'href="/governo/epidemiologia/confirmar-diagnostico/"')

    def test_dono_define_o_territorio_no_console(self):
        DonoSaaS.objects.create(nome="Dono", email="dono@teste.com",
                                senha=make_password(SENHA), ativo=True)
        c = Client()
        _post(c, "/api/operacao-central/login", {"email": "dono@teste.com", "senha": SENHA})
        conta = _governo("nova")
        url = "/api/operacao-central/cliente/atualizar"
        r = _post(c, url, {"empresa_id": conta.id, "cidade": "Niterói", "uf": "xx"})
        self.assertEqual(r.status_code, 400, r.content)
        r = _post(c, url, {"empresa_id": conta.id, "cidade": "Niterói", "uf": "rj"})
        self.assertEqual(r.status_code, 200, r.content)
        conta.refresh_from_db()
        self.assertEqual(localizar_envio(conta, self.id), self.envio)
        self.assertIn("Niterói/RJ", DonoAuditoriaAcao.objects.get(empresa=conta).detalhes)
        # Salvar outro ajuste, sem mandar cidade, não apaga o território.
        _post(c, url, {"empresa_id": conta.id, "ativo": True})
        conta.refresh_from_db()
        self.assertEqual(conta.cidade, "Niterói")
