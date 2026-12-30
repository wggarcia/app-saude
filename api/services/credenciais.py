"""Senhas de contas criadas pelo próprio sistema — nunca escritas no código.

Regra única: a senha vem de variável de ambiente. Sem a variável, a conta nasce
com senha INUTILIZÁVEL (nenhum texto confere com ela), em vez de cair num valor
padrão. E conta que já existe só muda de senha quando a variável está definida:
um deploy não pode sobrescrever em silêncio a senha que alguém trocou à mão.
"""
import os

from django.contrib.auth.hashers import make_password

ENV_SENHA_DEMO = "SOLUSCRT_DEMO_SENHA"          # painéis web de demonstração
ENV_SENHA_DEMO_APP = "SOLUSCRT_DEMO_APP_SENHA"  # trabalhadores do app ocupacional


def senha_do_ambiente(nome):
    return os.environ.get(nome, "").strip()


def hash_senha_do_ambiente(nome):
    """Hash da senha configurada, ou um hash inutilizável se não há nenhuma."""
    return make_password(senha_do_ambiente(nome) or None)


def hash_senha_inutilizavel():
    """Para contas técnicas, em que ninguém deve entrar."""
    return make_password(None)
