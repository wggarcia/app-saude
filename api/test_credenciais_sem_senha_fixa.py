"""Contas criadas pelo sistema não podem nascer com senha conhecida."""
import os
from io import StringIO
from unittest import mock

from django.contrib.auth.hashers import check_password, is_password_usable, make_password
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings

from api.models import CredencialAppFuncionario, DonoSaaS, Empresa, EmpresaUsuario, FuncionarioSST
from api.services.credenciais import ENV_SENHA_DEMO, ENV_SENHA_DEMO_APP
from api.views import _empresa_app_publico

GETPASS = "api.management.commands.trocar_senha.getpass.getpass"
NOVA = "uma-senha-longa-de-teste"


def _env(**valores):
    base = {k: v for k, v in os.environ.items()
            if k not in (ENV_SENHA_DEMO, ENV_SENHA_DEMO_APP)
            and not k.startswith("SOLUSCRT_BOOTSTRAP_")}
    return mock.patch.dict(os.environ, {**base, **valores}, clear=True)


def _upsert():
    call_command("demo_setup", "--upsert", stdout=StringIO())


class DemoSetupTests(TestCase):
    def test_sem_variavel_contas_nascem_sem_login(self):
        with _env():
            _upsert()
        self.assertEqual(Empresa.objects.filter(email__startswith="demo.").count(), 5)
        for modelo in (Empresa, EmpresaUsuario, CredencialAppFuncionario):
            self.assertTrue(modelo.objects.exists())
            for conta in modelo.objects.all():
                self.assertFalse(is_password_usable(conta.senha), conta.email)

    def test_com_variavel_usa_a_senha_configurada(self):
        with _env(**{ENV_SENHA_DEMO: NOVA, ENV_SENHA_DEMO_APP: NOVA + "-app"}):
            _upsert()
        for conta in [*Empresa.objects.filter(email__startswith="demo."), *EmpresaUsuario.objects.all()]:
            self.assertTrue(check_password(NOVA, conta.senha), conta.email)
        self.assertEqual(CredencialAppFuncionario.objects.count(), 2)
        for cred in CredencialAppFuncionario.objects.all():
            self.assertTrue(check_password(NOVA + "-app", cred.senha), cred.email)

    def test_deploy_sem_variavel_nao_sobrescreve_senha_existente(self):
        with _env(**{ENV_SENHA_DEMO: NOVA, ENV_SENHA_DEMO_APP: NOVA}):
            _upsert()
        with _env():
            _upsert()
        for conta in [*Empresa.objects.filter(email__startswith="demo."),
                      *EmpresaUsuario.objects.all(), *CredencialAppFuncionario.objects.all()]:
            self.assertTrue(check_password(NOVA, conta.senha), conta.email)

    def test_nao_cria_nem_reativa_o_dono(self):
        dono = DonoSaaS.objects.create(nome="D", email="owner@solocrt.com", senha="x", ativo=False)
        with _env():
            _upsert()
        dono.refresh_from_db()
        self.assertFalse(dono.ativo)
        self.assertEqual(DonoSaaS.objects.count(), 1)


class ContaAppPublicoTests(TestCase):
    def test_nasce_sem_login(self):
        self.assertFalse(is_password_usable(_empresa_app_publico().senha))


class TokenSimulacaoTests(TestCase):
    URL = "/api/epidemiologia/simulacao/%s/"

    @override_settings(SIMULACAO_ACCESS_TOKEN="")
    def test_sem_token_configurado_rota_desligada(self):
        self.assertEqual(self.client.get(self.URL % "qualquer").status_code, 404)

    @override_settings(SIMULACAO_ACCESS_TOKEN="token-configurado")
    def test_so_aceita_o_token_configurado(self):
        self.assertEqual(self.client.get(self.URL % "errado").status_code, 404)
        self.assertEqual(self.client.get(self.URL % "inválido").status_code, 404)
        self.assertEqual(self.client.get(self.URL % "token-configurado").status_code, 200)


# Nos testes, "owner" é outra conexão e não enxerga a transação aberta do caso.
@mock.patch("api.management.commands.trocar_senha.BANCO", "default")
class TrocarSenhaTests(TestCase):

    def _rodar(self, *args, digitado=(NOVA, NOVA)):
        saida = StringIO()
        with mock.patch(GETPASS, side_effect=list(digitado)):
            call_command("trocar_senha", *args, stdout=saida)
        self.assertNotIn(NOVA, saida.getvalue())
        return saida.getvalue()

    def _dono(self, email="dono@teste.com"):
        return DonoSaaS.objects.create(
            nome="D", email=email, senha=make_password("antiga"), sessao_ativa_chave="aberta")

    def test_dono_troca_e_encerra_sessao(self):
        dono = self._dono()
        with _env():
            self._rodar("dono")
        dono.refresh_from_db()
        self.assertTrue(check_password(NOVA, dono.senha))
        self.assertNotIn(dono.sessao_ativa_chave, (None, "", "aberta"))
        r = self.client.post("/api/operacao-central/login", data={"email": dono.email, "senha": "antiga"},
                             content_type="application/json")
        self.assertNotEqual(r.status_code, 200)

    def test_dono_avisa_quando_variavel_mantem_senha_antiga(self):
        self._dono()
        with _env(SOLUSCRT_BOOTSTRAP_OWNER_EMAIL="dono@teste.com",
                  SOLUSCRT_BOOTSTRAP_OWNER_PASSWORD="antiga"):
            self.assertIn("SOLUSCRT_BOOTSTRAP_OWNER_PASSWORD", self._rodar("dono"))

    def test_mais_de_um_dono_exige_email(self):
        a, b = self._dono("a@teste.com"), self._dono("b@teste.com")
        with self.assertRaises(CommandError):
            self._rodar("dono")
        self._rodar("dono", "--email", "B@teste.com")
        a.refresh_from_db(), b.refresh_from_db()
        self.assertTrue(check_password("antiga", a.senha))
        self.assertTrue(check_password(NOVA, b.senha))

    def test_senha_curta_ou_diferente_nao_altera_nada(self):
        dono = self._dono()
        for digitado in (("curta",), (NOVA, "outra-coisa")):
            with self.assertRaises(CommandError):
                self._rodar("dono", digitado=digitado)
        dono.refresh_from_db()
        self.assertTrue(check_password("antiga", dono.senha))

    def test_app_publico_vira_inutilizavel_nos_dois_dominios(self):
        for email in ("populacao@solocrt.com", "populacao@soluscrt.com"):
            Empresa.objects.create(nome="P", email=email, senha=make_password("antiga"))
        self._rodar("app-publico", digitado=())
        for e in Empresa.objects.filter(email__startswith="populacao@"):
            self.assertFalse(is_password_usable(e.senha))

    def test_demo_so_mexe_em_conta_demo(self):
        demo = Empresa.objects.create(nome="D", email="demo.sst@solocrt.com", senha="x")
        real = Empresa.objects.create(nome="R", email="real@cliente.com", senha=make_password("antiga"))
        sub_demo = EmpresaUsuario.objects.create(empresa=demo, nome="u", email="u@d.com", senha="x")
        sub_real = EmpresaUsuario.objects.create(empresa=real, nome="u", email="u@r.com", senha=make_password("antiga"))
        self._rodar("demo")
        for conta, senha in ((demo, NOVA), (sub_demo, NOVA), (real, "antiga"), (sub_real, "antiga")):
            conta.refresh_from_db()
            self.assertTrue(check_password(senha, conta.senha), conta.email)

    def test_demo_app_so_mexe_nos_trabalhadores_demo(self):
        emp = Empresa.objects.create(nome="R", email="real@cliente.com", senha="x")
        creds = {}
        for email in ("luiz@app.local", "maria@cliente.com"):
            f = FuncionarioSST.objects.create(empresa=emp, nome=email, cpf=email[:11])
            creds[email] = CredencialAppFuncionario.objects.create(
                funcionario=f, email=email, senha=make_password("antiga"))
        self._rodar("demo-app")
        for email, senha in (("luiz@app.local", NOVA), ("maria@cliente.com", "antiga")):
            creds[email].refresh_from_db()
            self.assertTrue(check_password(senha, creds[email].senha), email)
