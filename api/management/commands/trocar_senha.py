"""Troca, no banco, a senha das contas criadas pelo próprio sistema.

  python manage.py trocar_senha dono --email voce@exemplo.com
  python manage.py trocar_senha app-publico
  python manage.py trocar_senha demo
  python manage.py trocar_senha demo-app

A senha é digitada no terminal, sem aparecer na tela, no histórico do shell nem
no código. Sessões web abertas dessas contas são encerradas.
"""
import getpass
import os
import secrets

from django.contrib.auth.hashers import make_password
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from api.models import CredencialAppFuncionario, DonoSaaS, Empresa, EmpresaUsuario
from api.services.credenciais import (
    ENV_SENHA_DEMO,
    ENV_SENHA_DEMO_APP,
    hash_senha_inutilizavel,
    senha_do_ambiente,
)
from api.utils import EMAILS_CONTAS_DEMO

# Papel dono do banco: sem contexto de tenant, o papel restrito não enxerga
# sub-usuários nem credenciais do app (RLS) e a troca sairia zerada sem erro.
BANCO = "owner"
MINIMO = 14


def _dois_dominios(emails):
    """O produto mudou de domínio; um banco antigo pode ter as duas grafias."""
    return {
        e.replace(antigo, novo)
        for e in emails
        for antigo, novo in (("", ""), ("@solocrt.com", "@soluscrt.com"))
    }


EMAILS_DEMO = _dois_dominios(EMAILS_CONTAS_DEMO)
EMAILS_APP_PUBLICO = _dois_dominios({"populacao@solocrt.com"})
EMAILS_DEMO_APP = {
    "luiz@app.local", "carlos@app.local",
    "colaborador.demo@app.local", "ana.demo@app.local",
}


class Command(BaseCommand):
    help = "Troca no banco a senha do dono, da conta do app público ou das contas demo."

    def add_arguments(self, parser):
        parser.add_argument("conta", choices=["dono", "app-publico", "demo", "demo-app"])
        parser.add_argument("--email", default="", help="Obrigatório para 'dono' se houver mais de um.")

    def handle(self, *args, **options):
        conta = options["conta"]
        with transaction.atomic(using=BANCO):
            {
                "dono": self._dono,
                "app-publico": self._app_publico,
                "demo": self._demo,
                "demo-app": self._demo_app,
            }[conta](options["email"].strip().lower())

    # ── contas ────────────────────────────────────────────────────────────────
    def _dono(self, email):
        donos = DonoSaaS.objects.using(BANCO).order_by("email")
        if email:
            donos = donos.filter(email__iexact=email)
        donos = list(donos)
        if not donos:
            raise CommandError("Nenhum acesso de dono encontrado.")
        if len(donos) > 1:
            lista = "\n".join(
                f"  - {d.email} ({'ativo' if d.ativo else 'desativado'})" for d in donos
            )
            raise CommandError(f"Há mais de um acesso. Repita com --email:\n{lista}")

        dono = donos[0]
        senha = self._pedir_senha(f"Nova senha de {dono.email}")
        self._gravar(DonoSaaS.objects.using(BANCO).filter(pk=dono.pk), make_password(senha))
        self._avisar_ambiente_do_dono(dono.email, senha)

    def _app_publico(self, _email):
        # Conta técnica que guarda os envios do app da população: ninguém entra.
        self._gravar(
            Empresa.objects.using(BANCO).filter(email__in=EMAILS_APP_PUBLICO),
            hash_senha_inutilizavel(),
        )
        self.stdout.write("O app da população continua funcionando; só o login foi desativado.")

    def _demo(self, _email):
        empresas = Empresa.objects.using(BANCO).filter(email__in=EMAILS_DEMO)
        if not empresas.exists():
            raise CommandError("Nenhuma conta de demonstração encontrada.")
        senha = self._pedir_senha("Nova senha das contas de demonstração")
        hash_ = make_password(senha)
        self._gravar(empresas, hash_)
        self._gravar(
            EmpresaUsuario.objects.using(BANCO).filter(empresa__email__in=EMAILS_DEMO), hash_,
        )
        self._avisar_ambiente(ENV_SENHA_DEMO, senha)

    def _demo_app(self, _email):
        credenciais = CredencialAppFuncionario.objects.using(BANCO).filter(email__in=EMAILS_DEMO_APP)
        if not credenciais.exists():
            raise CommandError("Nenhum trabalhador de demonstração encontrado.")
        senha = self._pedir_senha("Nova senha dos trabalhadores de demonstração do app")
        self._gravar(credenciais, make_password(senha), encerra_sessao=False)
        self._avisar_ambiente(ENV_SENHA_DEMO_APP, senha)

    # ── apoio ─────────────────────────────────────────────────────────────────
    def _pedir_senha(self, rotulo):
        senha = getpass.getpass(f"{rotulo} (mínimo {MINIMO} caracteres): ")
        if senha != senha.strip():
            raise CommandError("A senha não pode começar nem terminar com espaço. Nada foi alterado.")
        if len(senha) < MINIMO:
            raise CommandError(f"Use pelo menos {MINIMO} caracteres. Nada foi alterado.")
        if getpass.getpass("Repita a senha: ") != senha:
            raise CommandError("As senhas não são iguais. Nada foi alterado.")
        return senha

    def _gravar(self, contas, hash_, encerra_sessao=True):
        campos = {"senha": hash_}
        if encerra_sessao:
            # Chave nova, e não None: parte do código só compara a sessão quando
            # há chave gravada, e None deixaria um token antigo passar.
            campos["sessao_ativa_chave"] = secrets.token_urlsafe(24)
            campos["sessao_ativa_em"] = None
            if any(f.name == "sessao_ativa_device_id" for f in contas.model._meta.fields):
                campos["sessao_ativa_device_id"] = None
        emails = sorted(contas.values_list("email", flat=True))
        contas.update(**campos)
        for email in emails:
            self.stdout.write(self.style.SUCCESS(f"  ✓ {email}"))
        if not emails:
            self.stdout.write(self.style.WARNING("  Nenhuma conta deste tipo no banco."))

    def _avisar_ambiente(self, nome, senha):
        atual = senha_do_ambiente(nome)
        if atual != senha:
            self.stdout.write(self.style.WARNING(
                f"Atualize {nome} no servidor com a mesma senha; "
                "se ficar diferente, o próximo demo_setup volta a senha para a da variável."
            ))

    def _avisar_ambiente_do_dono(self, email, senha):
        """O login do dono aceita também a senha da variável de bootstrap."""
        env_email = os.environ.get("SOLUSCRT_BOOTSTRAP_OWNER_EMAIL", "").strip().lower()
        env_senha = os.environ.get("SOLUSCRT_BOOTSTRAP_OWNER_PASSWORD", "").strip()
        if env_senha and env_email == email.lower() and env_senha != senha:
            self.stdout.write(self.style.WARNING(
                "ATENÇÃO: SOLUSCRT_BOOTSTRAP_OWNER_PASSWORD ainda tem outra senha, e ela "
                "continua abrindo o console. Atualize a variável e reinicie o serviço."
            ))
