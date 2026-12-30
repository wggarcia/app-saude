"""Leitura do corpo JSON de uma requisição, com erro 400 em vez de 500.

Uso na view:
    data = ler_corpo(request)
    nome = data["nome"]      # ausente → 400 "Campo obrigatório: nome"

CorpoInvalido vira resposta 400 em EmpresaMiddleware.process_exception.
"""
import json


class CorpoInvalido(ValueError, KeyError):
    """Também é ValueError e KeyError para os `except` que as views já tinham."""

    def __init__(self, mensagem):
        super().__init__(mensagem)
        self.mensagem = mensagem

    def __str__(self):
        return self.mensagem


class Corpo(dict):
    def __missing__(self, campo):
        raise CorpoInvalido(f"Campo obrigatório: {campo}")


def ler_corpo(request):
    if not request.body:
        return Corpo()
    try:
        dados = json.loads(request.body)
    except ValueError:
        raise CorpoInvalido("JSON inválido") from None
    if not isinstance(dados, dict):
        raise CorpoInvalido("O corpo deve ser um objeto JSON")
    return Corpo(dados)
