"""
Fase 4 — confirmação do diagnóstico dos envios do app da população.

  GET  /governo/epidemiologia/confirmar-diagnostico/  → tela
  GET  /api/registro/desfecho/envios                  → envios do território
  POST /api/registro/desfecho                         → grava o diagnóstico
  GET  /api/classificador/calibracao                  → acurácia do classificador

A regra de quem vê o quê está em api/services/desfecho.py.
"""
import json
from datetime import timedelta

from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_POST

from .access_control import (
    api_requer_permissao_modulo, contexto_navegacao_setorial,
    principal_pode_operacao_setorial, requer_operacao_page,
    requer_permissao_modulo, requer_setor,
)
from .classificador_doencas import DOENCAS_BRASIL, TODOS_SINTOMAS
from .epidemiologia import SYMPTOM_LABELS
from .governanca import registrar_auditoria_institucional
from .models import Empresa
from .services.desfecho import (
    calibracao_da_conta, gravar_desfecho, hipotese_do_motor, listar_envios,
    localizar_envio, territorio_da_conta,
)
from .views_dashboard import _empresa_autenticada

MODULOS = ("governo.epidemiologia", "governo.atencao_clinica", "governo.laboratorio")

POR_PAGINA = 30

_ROTULOS_EXTRAS = {
    "sudorese": "Suor intenso",
    "hemoptise": "Tosse com sangue",
    "exantema_vesicular": "Bolhas com líquido na pele",
    "perda_peso": "Perda de peso",
    "ulcera_cutanea": "Ferida que não cicatriza",
    "mancha_anestesia": "Mancha sem sensibilidade",
}


def _conta_governo(request):
    """(empresa, None) ou (None, resposta de erro)."""
    empresa = _empresa_autenticada(request)
    if not empresa:
        return None, JsonResponse({"erro": "não autenticado"}, status=401)
    # tipo_conta, e não get_setor(): o tenant público usa pacote de governo e
    # passaria pelo setor, abrindo todos os envios do app sem território.
    if (empresa.tipo_conta != Empresa.TIPO_GOVERNO
            or not principal_pode_operacao_setorial(request)):
        return None, JsonResponse({"erro": "acesso restrito ao governo"}, status=403)
    return empresa, None


@ensure_csrf_cookie
@requer_setor("governo")
@requer_operacao_page
@requer_permissao_modulo(*MODULOS)
def governo_confirmar_diagnostico_page(request):
    contexto = contexto_navegacao_setorial(request, "governo")
    contexto["doencas"] = sorted(DOENCAS_BRASIL)
    contexto["territorio"] = territorio_da_conta(request.empresa)
    return render(request, "governo_confirmar_diagnostico.html", contexto)


def _inteiro(valor, padrao, minimo, maximo):
    try:
        return max(minimo, min(int(valor), maximo))
    except (TypeError, ValueError):
        return padrao


@require_GET
@api_requer_permissao_modulo(*MODULOS)
def api_listar_envios(request):
    """Lista os envios do território, com o mínimo para reconhecer o caso.

    Não devolve bairro, coordenada, aparelho nem IP. Também não adianta a
    hipótese do motor: vê-la antes de confirmar influenciaria a resposta que
    serve justamente para medir o motor.
    """
    empresa, erro = _conta_governo(request)
    if erro:
        return erro
    if territorio_da_conta(empresa) is None:
        return JsonResponse({
            "erro": "esta conta ainda não tem cidade e estado definidos. "
                    "Peça ao suporte do SolusCRT para configurar.",
            "codigo": "territorio_nao_definido",
        }, status=409)

    dias = _inteiro(request.GET.get("dias"), 30, 1, 365)
    pagina = _inteiro(request.GET.get("pagina"), 1, 1, 10_000)
    situacao = request.GET.get("situacao")
    if situacao not in ("pendentes", "confirmados", "todos"):
        situacao = "pendentes"

    registros, total = listar_envios(
        empresa, desde=timezone.now() - timedelta(days=dias),
        situacao=situacao, pagina=pagina, por_pagina=POR_PAGINA)
    registrar_auditoria_institucional(
        request, "desfecho_envios_listados", None,
        {"dias": dias, "situacao": situacao, "pagina": pagina,
         "envios": [str(r.id_anonimo) for r in registros]})
    return JsonResponse({
        "total": total,
        "pagina": pagina,
        "paginas": max(1, -(-total // POR_PAGINA)),
        "envios": [_envio_json(r) for r in registros],
    })


def _envio_json(r):
    return {
        "registro_id": str(r.id_anonimo),
        "data": timezone.localtime(r.data_registro).strftime("%d/%m/%Y %H:%M"),
        "cidade": r.cidade,
        "dias_sintomas": r.dias_sintomas,
        "sintomas": [
            _ROTULOS_EXTRAS.get(s) or SYMPTOM_LABELS.get(s) or s.replace("_", " ").capitalize()
            for s in TODOS_SINTOMAS if getattr(r, s, False)
        ],
        "doenca_confirmada": r.doenca_confirmada or None,
    }


@require_POST
@api_requer_permissao_modulo(*MODULOS)
def api_confirmar_desfecho(request):
    """Grava, corrige ou (com valor vazio) desfaz o diagnóstico confirmado."""
    empresa, erro = _conta_governo(request)
    if erro:
        return erro
    try:
        dados = json.loads(request.body or "{}")
    except ValueError:
        dados = None
    if not isinstance(dados, dict):
        return JsonResponse({"erro": "json inválido"}, status=400)
    if not dados.get("registro_id"):
        return JsonResponse({"erro": "informe registro_id"}, status=400)
    # A chave precisa vir: esquecê-la não pode apagar uma confirmação.
    if "doenca_confirmada" not in dados:
        return JsonResponse({"erro": "informe doenca_confirmada"}, status=400)
    confirmada = str(dados["doenca_confirmada"] or "").strip()
    # Lista fechada, pela mesma razão que vale para o LLM: nome livre não casa
    # com o catálogo e a calibração descartaria a linha em silêncio.
    if confirmada and confirmada not in DOENCAS_BRASIL:
        return JsonResponse({
            "erro": "doença fora do catálogo",
            "aceitas": sorted(DOENCAS_BRASIL),
        }, status=400)

    registro = localizar_envio(empresa, dados["registro_id"])
    if not registro:
        return JsonResponse({"erro": "envio não encontrado na área desta conta"}, status=404)

    gravar_desfecho(registro, confirmada)
    registrar_auditoria_institucional(
        request, "desfecho_confirmado" if confirmada else "desfecho_desfeito", registro,
        {"registro_id": str(registro.id_anonimo),
         "antes": registro.doenca_confirmada or None, "depois": confirmada or None})

    motor = hipotese_do_motor(registro)
    return JsonResponse({
        "status": "ok",
        "registro_id": str(registro.id_anonimo),
        "doenca_confirmada": confirmada or None,
        # O que o motor e a IA tinham dito, para fechar o laço na tela.
        "motor_disse": motor,
        "ia_disse": registro.hipotese_ia or None,
        "acertou": bool(confirmada and motor == confirmada),
    })


@require_GET
@api_requer_permissao_modulo(*MODULOS)
def api_calibracao_classificador(request):
    """Relatório de acurácia a partir dos desfechos confirmados.

    Não altera peso nenhum automaticamente. Recalibrar motor clínico a partir
    de dado de campo é decisão humana.
    """
    empresa, erro = _conta_governo(request)
    if erro:
        return erro
    return JsonResponse(calibracao_da_conta(empresa))
