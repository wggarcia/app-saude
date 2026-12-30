from django.conf import settings
from django.http import JsonResponse, HttpResponse
from django.shortcuts import render, redirect
from django.views.decorators.csrf import csrf_exempt, ensure_csrf_cookie
from django.db.models import Count, Avg
from django.utils import timezone
from django.utils.html import strip_tags
from datetime import timedelta
import json
from .models import RegistroSintoma, DispositivoAutorizado, EmpresaUsuario, FinanceiroEventoSaaS, DonoAuditoriaAcao, AlertaGovernamental, DonoSaaS
from .inteligencia import nivel_risco
from .services.public_integrity import q_registro_sintoma_sintetico
from .models import Empresa
from .planos import PACOTES_SAAS, detalhes_pacote, normalizar_ciclo, normalizar_codigo_pacote, pacote_padrao, pacote_governo_padrao
from .push_service import enviar_alerta_governamental, push_disponivel
from .governanca import registrar_auditoria_institucional
from .command_ai import build_command_ai_payload
from .access_control import (
    api_requer_operacao_ou_gerencia,
    contexto_navegacao_setorial,
    destino_por_perfil,
    get_setor,
    MODULOS_INFO,
    MODULOS_POR_SETOR,
    perfil_principal,
    principal_pode_configurar_ti,
    principal_tem_modulo,
    requer_gerencia_page,
    requer_operacao_page,
    requer_permissao_modulo,
    requer_plataforma_ti_page,
    requer_rh_page,
    requer_setor,
)
from .services.auth_session import dono_autenticado_from_request, empresa_autenticada_from_request
from .services.dashboard_core import (
    build_owner_resumo_payload,
    dono_autorizado,
    dashboard_return_url,
    dashboard_url_por_setor,
    onboarding_eventos,
    onboarding_cliente,
    onboarding_snapshot,
    playbook_cliente,
    segmento_empresa,
    setor_conta,
    setor_label,
    status_contrato,
)
import csv



# API (JSON)
def dados_dashboard(request):
    total = RegistroSintoma.objects.exclude(q_registro_sintoma_sintetico()).count()

    return JsonResponse({
        "total_casos": total,
        "risco": nivel_risco()
    })


def _empresa_autenticada(request):
    return empresa_autenticada_from_request(request)


def _dono_autenticado(request):
    return dono_autenticado_from_request(request)


def _principal_label(request):
    principal = getattr(request, "principal", None)
    if principal:
        return getattr(principal, "nome", "") or getattr(principal, "email", "") or str(principal.id)
    empresa = getattr(request, "empresa", None)
    if empresa:
        return empresa.nome
    return "sistema"


def _empresa_publica_app():
    from .views import _empresa_app_publico
    return _empresa_app_publico()


def _sincronizar_alerta_no_app_publico(alerta):
    if not alerta.protocolo or not alerta.empresa_id:
        return None

    empresa_publica = _empresa_publica_app()
    if alerta.empresa_id == empresa_publica.id:
        return alerta

    from api.middleware import _rls_set_empresa

    empresa_origem_id = alerta.empresa_id
    _rls_set_empresa(empresa_publica.id)
    try:
        espelho = (
            AlertaGovernamental.objects
            .filter(empresa=empresa_publica, protocolo=alerta.protocolo)
            .order_by("-id")
            .first()
        )
        dados = {
            "titulo": alerta.titulo,
            "mensagem": alerta.mensagem,
            "estado": alerta.estado,
            "cidade": alerta.cidade,
            "bairro": alerta.bairro,
            "nivel": alerta.nivel,
            "ativo": alerta.ativo,
            "status": alerta.status,
            "justificativa": alerta.justificativa,
            "criado_por": alerta.criado_por,
            "revisado_por": alerta.revisado_por,
            "aprovado_por": alerta.aprovado_por,
            "aprovado_em": alerta.aprovado_em,
            "publicado_em": alerta.publicado_em,
            "revogado_em": alerta.revogado_em,
        }
        if espelho is None:
            espelho = AlertaGovernamental.objects.create(
                empresa=empresa_publica,
                protocolo=alerta.protocolo,
                **dados,
            )
        else:
            for campo, valor in dados.items():
                setattr(espelho, campo, valor)
            espelho.save(update_fields=[*dados.keys()])
        return espelho
    finally:
        _rls_set_empresa(empresa_origem_id)


def _remover_alerta_do_app_publico(alerta):
    if not alerta.protocolo or not alerta.empresa_id:
        return

    empresa_publica = _empresa_publica_app()
    if alerta.empresa_id == empresa_publica.id:
        return

    from api.middleware import _rls_set_empresa

    empresa_origem_id = alerta.empresa_id
    _rls_set_empresa(empresa_publica.id)
    try:
        AlertaGovernamental.objects.filter(
            empresa=empresa_publica,
            protocolo=alerta.protocolo,
        ).delete()
    finally:
        _rls_set_empresa(empresa_origem_id)


def _principal_pode_configurar_ti(request, empresa):
    if not empresa:
        return False
    return principal_pode_configurar_ti(request)


def _atribuir_permissao_ti(empresa, usuario, concedido_por):
    try:
        from .models import RBACAtribuicao, RBACPermissao

        permissao, _ = RBACPermissao.objects.get_or_create(
            codigo="plataforma_ti",
            defaults={
                "descricao": "Acesso exclusivo à Plataforma TI",
                "modulo": "ti",
            },
        )
        atribuicao, criada = RBACAtribuicao.objects.get_or_create(
            empresa=empresa,
            usuario=usuario,
            permissao=permissao,
            defaults={"concedido_por": concedido_por, "ativo": True},
        )
        if not criada and not atribuicao.ativo:
            atribuicao.ativo = True
            atribuicao.concedido_por = concedido_por or atribuicao.concedido_por
            atribuicao.save(update_fields=["ativo", "concedido_por", "atualizado_em"])
    except Exception:
        # Ambiente sem tabela RBAC migrada continua funcional via cargo TI.
        pass


def _status_contrato(empresa, agora):
    return status_contrato(empresa, agora)


def _segmento_empresa(empresa):
    return segmento_empresa(empresa)


def _setor_conta(empresa):
    return setor_conta(empresa)


def _dashboard_url_por_setor(setor):
    return dashboard_url_por_setor(setor)


def _url_pagamento(empresa):
    setor = _setor_conta(empresa)
    pacote = getattr(empresa, "pacote_codigo", "") or ""
    return f"/pagamento/?setor={setor}&pacote={pacote}"


def _setor_label(setor):
    return setor_label(setor)


def _registrar_auditoria_dono(dono, acao, empresa=None, detalhes=""):
    DonoAuditoriaAcao.objects.create(
        dono=dono,
        empresa=empresa,
        acao=acao,
        detalhes=detalhes or "",
    )


def _playbook_cliente(status_contrato, uso_usuarios, uso_dispositivos, dias_para_expirar, registros_24h, suspeitos_24h):
    return playbook_cliente(status_contrato, uso_usuarios, uso_dispositivos, dias_para_expirar, registros_24h, suspeitos_24h)


def _onboarding_eventos(empresa):
    return onboarding_eventos(empresa)


def _onboarding_cliente(empresa, usuarios_ativos, dispositivos_ativos, registros_24h):
    return onboarding_cliente(empresa, usuarios_ativos, dispositivos_ativos, registros_24h)


# HTML (dashboard)
def _panorama_endpoint_para(empresa):
    """Todas as telas usam o panorama REAL. (A simulação de focos foi removida a
    pedido — o mapa mostra só dado real, inclusive nas contas demo.)"""
    return "/api/epidemiologia"


def _render_dashboard(request, variant):
    empresa = _empresa_autenticada(request)
    empresa_id = request.GET.get("empresa_id") or request.COOKIES.get("empresa_id")

    if empresa is None and not empresa_id:
        return redirect("/")

    if empresa is None:
        empresa = Empresa.objects.filter(id=empresa_id).first()

    if not empresa:
        return redirect("/")

    # 🔥 BLOQUEIO CORRETO
    if not empresa.ativo:
        if empresa.tipo_conta == Empresa.TIPO_GOVERNO:
            return redirect("/contrato-governo/")
        return redirect(_url_pagamento(empresa))

    # ⏰ verifica trial expirado — bloqueia e desativa a conta
    if empresa.ativo and empresa.tipo_conta != Empresa.TIPO_GOVERNO:
        trial = getattr(empresa, "trial", None)
        if trial and not trial.convertido and trial.expira_em < timezone.now():
            empresa.ativo = False
            empresa.save(update_fields=["ativo"])
            return redirect(_url_pagamento(empresa))

    if empresa.tipo_conta == Empresa.TIPO_GOVERNO and variant != "governo":
        return redirect("/dashboard-governo/")

    if empresa.tipo_conta != Empresa.TIPO_GOVERNO and variant == "governo":
        return redirect(_dashboard_url_por_setor(_setor_conta(empresa)))

    principal = getattr(request, "principal", None)
    perfil = perfil_principal(request)
    if principal and principal.__class__.__name__ == "EmpresaUsuario" and perfil in {"ti", "rh", "gerencia"}:
        destino = destino_por_perfil(request, empresa)
        if destino and destino != request.path:
            return redirect(destino)

    # acesso_governo gate removed — any tipo_conta == governo account has full access

    setor_conta = _setor_conta(empresa)
    if setor_conta == "empresa":
        return redirect("/dashboard-empresa/")
    if setor_conta != "governo":
        variant_permitida = setor_conta
        if variant != variant_permitida:
            return redirect(_dashboard_url_por_setor(setor_conta))

    template_by_variant = {
        "governo": "dashboard_governo.html",
        "farmacia": "dashboard_farmacia.html",
        "hospital": "dashboard_hospital.html",
    }
    template_name = template_by_variant.get(variant, "dashboard_unificado.html")

    panorama_endpoint = _panorama_endpoint_para(empresa)

    response = render(request, template_name, {
        "empresa_id": str(empresa.id),
        "empresa_nome": empresa.nome,
        "dashboard_variant": variant,
        "setor_conta": setor_conta,
        "setor_label": _setor_label(setor_conta),
        "acesso_governo": empresa.acesso_governo,
        "tipo_conta": empresa.tipo_conta,
        "panorama_endpoint": panorama_endpoint,
    })
    response.set_cookie("empresa_id", str(empresa.id), samesite="Lax", secure=not settings.DEBUG)
    return response


def dashboard(request):
    return _render_dashboard(request, "populacao")

def global_paises(request):

    dados = RegistroSintoma.objects.exclude(q_registro_sintoma_sintetico()).values("pais")\
        .annotate(total=Count("id"))\
        .order_by("-total")

    resultado = []

    for d in dados:
        if not d["pais"]:
            continue

        resultado.append({
            "pais": d["pais"],
            "total": d["total"]
        })

    return JsonResponse(resultado, safe=False)


def dashboard_farmacia(request):
    return _render_dashboard(request, "farmacia")


def dashboard_hospital(request):
    return _render_dashboard(request, "hospital")


def dashboard_governo(request):
    return _render_dashboard(request, "governo")


@ensure_csrf_cookie
@requer_setor('farmacia')
@requer_operacao_page
@requer_permissao_modulo("farmacia.gestao")
def farmacia_gestao_page(request):
    return render(request, "farmacia_gestao.html", contexto_navegacao_setorial(request, "farmacia"))


@ensure_csrf_cookie
@requer_setor('hospital')
@requer_operacao_page
@requer_permissao_modulo("hospital.operacional")
def hospital_gestao_page(request):
    return render(request, "hospital_gestao.html", contexto_navegacao_setorial(request, "hospital"))


@ensure_csrf_cookie
@requer_setor('governo')
@requer_operacao_page
def governo_gestao_page(request):
    return render(request, "governo_gestao.html", contexto_navegacao_setorial(request, "governo"))


@ensure_csrf_cookie
@requer_setor('governo')
@requer_plataforma_ti_page
def governo_plataforma_page(request):
    return render(request, "governo_plataforma.html")


@ensure_csrf_cookie
@requer_setor('farmacia', 'hospital')
@requer_operacao_page
def rede_gestao_page(request):
    empresa = getattr(request, "empresa", None)
    setor = get_setor(empresa) if empresa else "farmacia"
    codigo_modulo = f"{setor}.rede"
    principal = getattr(request, "principal", None) or empresa
    if not principal_tem_modulo(empresa, principal, codigo_modulo):
        info = MODULOS_INFO.get(codigo_modulo, {})
        return render(request, "modulo_credencial.html", {
            "codigo_modulo": codigo_modulo,
            "modulo_label": info.get("label", codigo_modulo),
            "modulo_funcao": info.get("funcao", ""),
            "modulo_area": info.get("area", ""),
            "return_url": request.path,
        }, status=403)
    return render(request, "rede_gestao.html", {"setor": setor, **contexto_navegacao_setorial(request, setor)})


_PS_MODALIDADE_LABEL = {
    "cooperativa":  "Operadora · Cooperativa Médica",
    "autogestao":   "Operadora · Autogestão",
    "seguradora":   "Seguradora Especializada em Saúde",
    "filantropico": "Operadora Filantrópica",
    "outro":        "Operadora de Saúde",
}


def _ps_operadora_label(empresa):
    """Rótulo de identidade da operadora conforme a modalidade cadastrada
    (PlanoSaude.modalidade). Antes era fixo 'Operadora Cooperativa' — o que
    só servia cooperativas. Agora reflete a modalidade real; sem modalidade
    definida cai no rótulo neutro 'Operadora de Saúde'."""
    if not empresa:
        return "Operadora de Saúde"
    try:
        from .models import PlanoSaude
        modalidade = (
            PlanoSaude.objects.filter(empresa=empresa)
            .exclude(modalidade="")
            .values_list("modalidade", flat=True)
            .first()
        )
        return _PS_MODALIDADE_LABEL.get(modalidade or "", "Operadora de Saúde")
    except Exception:
        return "Operadora de Saúde"


@ensure_csrf_cookie
@requer_setor('plano_saude')
@requer_operacao_page
def plano_saude_gestao_page(request):
    ctx = contexto_navegacao_setorial(request, "plano_saude")
    ctx["ps_operadora_label"] = _ps_operadora_label(getattr(request, "empresa", None))
    return render(request, "plano_saude_gestao.html", ctx)


@ensure_csrf_cookie
@requer_gerencia_page
def gerencia_executiva_page(request):
    empresa = _empresa_autenticada(request)
    if not empresa:
        return redirect("/")
    return render(request, "gerencia_executiva.html", {
        "empresa_id": str(empresa.id),
        "empresa_nome": empresa.nome,
        "setor_label": _setor_label(_setor_conta(empresa)),
        "setor_conta": _setor_conta(empresa),
        "return_url": _dashboard_return_url(empresa),
        "logout_url": "/logout-governo/" if empresa.tipo_conta == Empresa.TIPO_GOVERNO else "/logout/",
        **contexto_navegacao_setorial(request),
    })


@ensure_csrf_cookie
@requer_rh_page
def portal_rh_page(request):
    return redirect("/usuarios/")


@ensure_csrf_cookie
@requer_setor('plano_saude')
@requer_operacao_page
def dashboard_plano_saude(request):
    return render(request, "dashboard_plano_saude.html", {
        "panorama_endpoint": _panorama_endpoint_para(_empresa_autenticada(request)),
    })


def _dashboard_return_url(empresa):
    return dashboard_return_url(empresa)


@ensure_csrf_cookie
def command_ai(request):
    empresa = _empresa_autenticada(request)
    if not empresa:
        return redirect("/")
    if not empresa.ativo:
        if empresa.tipo_conta == Empresa.TIPO_GOVERNO:
            return redirect("/contrato-governo/")
        return redirect(_url_pagamento(empresa))
    return render(request, "command_ai.html", {
        "empresa_id": str(empresa.id),
        "empresa_nome": empresa.nome,
        "setor_label": _setor_label(_setor_conta(empresa)),
        "setor_conta": _setor_conta(empresa),
        "return_url": _dashboard_return_url(empresa),
        "logout_url": "/logout-governo/" if empresa.tipo_conta == Empresa.TIPO_GOVERNO else "/logout/",
    })


def api_command_ai(request):
    if request.method != "GET":
        return JsonResponse({"erro": "metodo nao permitido"}, status=405)
    empresa = _empresa_autenticada(request)
    if not empresa:
        return JsonResponse({"erro": "nao autenticado"}, status=401)
    if not empresa.ativo:
        return JsonResponse({"erro": "assinatura ou contrato inativo"}, status=403)
    return JsonResponse(build_command_ai_payload(empresa))


def api_command_ai_feedback(request):
    empresa = _empresa_autenticada(request)
    if not empresa:
        return JsonResponse({"erro": "nao autenticado"}, status=401)
    if request.method != "POST":
        return JsonResponse({"erro": "metodo nao permitido"}, status=405)
    try:
        dados = json.loads(request.body.decode("utf-8") or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"erro": "json invalido"}, status=400)
    feedback = (dados.get("feedback") or "").strip().lower()
    if feedback not in {"util", "ajustar", "nao_aplica"}:
        return JsonResponse({"erro": "feedback invalido"}, status=400)
    request.empresa = empresa
    if not getattr(request, "principal", None):
        request.principal = empresa
    registrar_auditoria_institucional(
        request,
        "command_ai_feedback",
        detalhes={
            "insight_id": str(dados.get("insight_id") or "")[:120],
            "feedback": feedback,
            "observacao": str(dados.get("observacao") or "")[:500],
            "origem": "command_ai",
        },
    )
    return JsonResponse({"ok": True, "feedback": feedback})


def contrato_governo(request):
    empresa = _empresa_autenticada(request)

    if empresa and empresa.tipo_conta != Empresa.TIPO_GOVERNO:
        return redirect(_dashboard_return_url(empresa))

    return render(request, "contrato_governo.html", {
        "empresa_nome": empresa.nome if empresa else "Orgao Governamental",
    })


@api_requer_operacao_ou_gerencia
def api_alertas_governo(request):
    empresa = _empresa_autenticada(request)
    if not empresa:
        return JsonResponse({"erro": "não autenticado"}, status=401)
    if empresa.tipo_conta != Empresa.TIPO_GOVERNO:
        return JsonResponse({"erro": "acesso restrito ao governo"}, status=403)

    alertas = AlertaGovernamental.objects.filter(empresa=empresa).order_by("-criado_em")[:30]
    return JsonResponse({
        "alertas": [
            {
                "id": alerta.id,
                "titulo": alerta.titulo,
                "mensagem": alerta.mensagem,
                "estado": alerta.estado,
                "cidade": alerta.cidade,
                "bairro": alerta.bairro,
                "nivel": alerta.nivel,
                "ativo": alerta.ativo,
                "status": alerta.status,
                "protocolo": alerta.protocolo,
                "justificativa": alerta.justificativa,
                "criado_por": alerta.criado_por,
                "revisado_por": alerta.revisado_por,
                "aprovado_por": alerta.aprovado_por,
                "aprovado_em": alerta.aprovado_em.isoformat() if alerta.aprovado_em else None,
                "publicado_em": alerta.publicado_em.isoformat() if alerta.publicado_em else None,
                "revogado_em": alerta.revogado_em.isoformat() if alerta.revogado_em else None,
                "criado_em": alerta.criado_em.isoformat(),
            }
            for alerta in alertas
        ]
    })


@csrf_exempt
@api_requer_operacao_ou_gerencia
def api_criar_alerta_governo(request):
    empresa = _empresa_autenticada(request)
    if not empresa:
        return JsonResponse({"erro": "não autenticado"}, status=401)
    if empresa.tipo_conta != Empresa.TIPO_GOVERNO:
        return JsonResponse({"erro": "acesso restrito ao governo"}, status=403)
    if request.method != "POST":
        return JsonResponse({"erro": "use POST"}, status=405)

    try:
        dados = json.loads(request.body or "{}")
    except Exception:
        return JsonResponse({"erro": "json inválido"}, status=400)

    # strip_tags remove qualquer marcação HTML — estes campos são texto puro
    # (título/mensagem de alerta), nunca deveriam conter HTML. Sanitização na
    # escrita, em vez de só confiar em escape na exibição, porque o mesmo
    # dado é servido sem autenticação em /api/public/alertas e espelhado
    # entre tenants por _sincronizar_alerta_no_app_publico.
    titulo = strip_tags((dados.get("titulo") or "").strip())
    mensagem = strip_tags((dados.get("mensagem") or "").strip())
    if not titulo or not mensagem:
        return JsonResponse({"erro": "titulo e mensagem são obrigatórios"}, status=400)

    # "publicar_agora" NÃO publica mais direto — isso permitia ao próprio
    # autor se auto-aprovar (revisado_por/aprovado_por = ele mesmo) e ir ao ar
    # sem segundo revisor. Agora só avança pra EM_REVISAO; publicar de fato
    # exige passar por api_fluxo_alerta_governo (ação "aprovar" depois
    # "publicar"), que já checa status=APROVADO antes de liberar.
    enviar_para_revisao = bool(dados.get("publicar_agora"))
    status_inicial = AlertaGovernamental.STATUS_EM_REVISAO if enviar_para_revisao else AlertaGovernamental.STATUS_RASCUNHO
    agora = timezone.now()
    alerta = AlertaGovernamental.objects.create(
        empresa=empresa,
        titulo=titulo[:160],
        mensagem=mensagem,
        estado=(dados.get("estado") or "").strip() or None,
        cidade=(dados.get("cidade") or "").strip() or None,
        bairro=(dados.get("bairro") or "").strip() or None,
        nivel=((dados.get("nivel") or "moderado").strip() or "moderado")[:20],
        ativo=False,
        status=status_inicial,
        protocolo=f"ALR-{agora.strftime('%Y%m%d%H%M%S')}",
        justificativa=strip_tags((dados.get("justificativa") or "").strip()),
        criado_por=_principal_label(request),
        revisado_por=_principal_label(request) if enviar_para_revisao else "",
    )
    registrar_auditoria_institucional(
        request,
        "alerta_governo_criado",
        alerta,
        {
            "status": alerta.status,
            "nivel": alerta.nivel,
            "escopo": {"estado": alerta.estado, "cidade": alerta.cidade, "bairro": alerta.bairro},
        },
    )
    return JsonResponse({
        "status": "ok",
        "alerta_id": alerta.id,
        "alerta_status": alerta.status,
        "protocolo": alerta.protocolo,
        "push": {"status": "aguardando_aprovacao", "enviados": 0},
        "push_configurado": push_disponivel(),
    })


@csrf_exempt
@api_requer_operacao_ou_gerencia
def api_toggle_alerta_governo(request):
    empresa = _empresa_autenticada(request)
    if not empresa:
        return JsonResponse({"erro": "não autenticado"}, status=401)
    if empresa.tipo_conta != Empresa.TIPO_GOVERNO:
        return JsonResponse({"erro": "acesso restrito ao governo"}, status=403)
    if request.method != "POST":
        return JsonResponse({"erro": "use POST"}, status=405)

    try:
        dados = json.loads(request.body or "{}")
    except Exception:
        return JsonResponse({"erro": "json inválido"}, status=400)

    alerta = AlertaGovernamental.objects.filter(id=dados.get("alerta_id"), empresa=empresa).first()
    if not alerta:
        return JsonResponse({"erro": "alerta não encontrado"}, status=404)

    alerta.ativo = bool(dados.get("ativo", not alerta.ativo))
    if alerta.ativo:
        alerta.status = AlertaGovernamental.STATUS_PUBLICADO
        alerta.publicado_em = alerta.publicado_em or timezone.now()
    else:
        alerta.status = AlertaGovernamental.STATUS_REVOGADO
        alerta.revogado_em = timezone.now()
    alerta.save(update_fields=["ativo", "status", "publicado_em", "revogado_em"])
    _sincronizar_alerta_no_app_publico(alerta)
    registrar_auditoria_institucional(
        request,
        "alerta_governo_toggle",
        alerta,
        {"ativo": alerta.ativo, "status": alerta.status},
    )
    return JsonResponse({"status": "ok"})


@csrf_exempt
@api_requer_operacao_ou_gerencia
def api_fluxo_alerta_governo(request):
    empresa = _empresa_autenticada(request)
    if not empresa:
        return JsonResponse({"erro": "não autenticado"}, status=401)
    if empresa.tipo_conta != Empresa.TIPO_GOVERNO:
        return JsonResponse({"erro": "acesso restrito ao governo"}, status=403)
    if request.method != "POST":
        return JsonResponse({"erro": "use POST"}, status=405)

    try:
        dados = json.loads(request.body or "{}")
    except Exception:
        return JsonResponse({"erro": "json inválido"}, status=400)

    alerta = AlertaGovernamental.objects.filter(id=dados.get("alerta_id"), empresa=empresa).first()
    if not alerta:
        return JsonResponse({"erro": "alerta não encontrado"}, status=404)

    acao = (dados.get("acao") or "").strip()
    justificativa = strip_tags((dados.get("justificativa") or "").strip())
    agora = timezone.now()
    push_resultado = {"status": "nao_enviado", "enviados": 0}
    update_fields = [
        "status",
        "ativo",
        "justificativa",
        "revisado_por",
        "aprovado_por",
        "aprovado_em",
        "publicado_em",
        "revogado_em",
        "protocolo",
    ]
    if not alerta.protocolo:
        alerta.protocolo = f"ALR-{agora.strftime('%Y%m%d%H%M%S')}"

    if acao == "rascunho":
        alerta.status = AlertaGovernamental.STATUS_RASCUNHO
        alerta.ativo = False
    elif acao == "enviar_revisao":
        alerta.status = AlertaGovernamental.STATUS_EM_REVISAO
        alerta.ativo = False
        alerta.revisado_por = _principal_label(request)
    elif acao == "aprovar":
        alerta.status = AlertaGovernamental.STATUS_APROVADO
        alerta.ativo = False
        alerta.aprovado_por = _principal_label(request)
        alerta.aprovado_em = agora
    elif acao == "publicar":
        if alerta.status not in {AlertaGovernamental.STATUS_APROVADO, AlertaGovernamental.STATUS_PUBLICADO}:
            return JsonResponse({"erro": "alerta precisa estar aprovado antes da publicação"}, status=400)
        alerta.status = AlertaGovernamental.STATUS_PUBLICADO
        alerta.ativo = True
        alerta.publicado_em = agora
        push_resultado = enviar_alerta_governamental(alerta)
    elif acao == "revogar":
        alerta.status = AlertaGovernamental.STATUS_REVOGADO
        alerta.ativo = False
        alerta.revogado_em = agora
    elif acao == "excluir":
        if alerta.status != AlertaGovernamental.STATUS_REVOGADO:
            return JsonResponse({"erro": "somente alertas revogados podem ser excluidos"}, status=400)
        alerta_id = alerta.id
        protocolo = alerta.protocolo
        _remover_alerta_do_app_publico(alerta)
        registrar_auditoria_institucional(
            request,
            "alerta_governo_excluir",
            alerta,
            {"status": alerta.status, "protocolo": protocolo},
        )
        alerta.delete()
        return JsonResponse({
            "status": "ok",
            "alerta_id": alerta_id,
            "alerta_status": "excluido",
            "ativo": False,
            "push": push_resultado,
        })
    else:
        return JsonResponse({"erro": "ação inválida"}, status=400)

    if justificativa:
        alerta.justificativa = justificativa

    alerta.save(update_fields=update_fields)
    if acao in {"publicar", "revogar"}:
        _sincronizar_alerta_no_app_publico(alerta)
    registrar_auditoria_institucional(
        request,
        f"alerta_governo_{acao}",
        alerta,
        {"status": alerta.status, "justificativa": justificativa},
    )
    return JsonResponse({
        "status": "ok",
        "alerta_id": alerta.id,
        "alerta_status": alerta.status,
        "ativo": alerta.ativo,
        "push": push_resultado,
        "push_configurado": push_disponivel(),
    })


def licencas(request):
    empresa = _empresa_autenticada(request)
    if not empresa:
        return redirect("/")
    return render(request, "licencas.html", {
        "empresa_nome": empresa.nome,
        "tipo_conta": empresa.tipo_conta,
        "max_dispositivos": empresa.max_dispositivos,
    })


def seguranca(request):
    empresa = _empresa_autenticada(request)
    if not empresa:
        return redirect("/")
    return render(request, "seguranca.html", {
        "empresa_nome": empresa.nome,
        "tipo_conta": empresa.tipo_conta,
    })


def api_dispositivos(request):
    empresa = _empresa_autenticada(request)
    if not empresa:
        return JsonResponse({"erro": "não autenticado"}, status=401)

    dispositivos = DispositivoAutorizado.objects.filter(empresa=empresa).order_by("-ultimo_acesso")
    payload = [
        {
            "id": device.id,
            "device_id": device.device_id,
            "apelido": device.apelido or "Sem apelido",
            "ip": device.ip,
            "ativo": device.ativo,
            "ultimo_acesso": device.ultimo_acesso.isoformat(),
            "criado_em": device.criado_em.isoformat(),
            "user_agent": (device.user_agent or "")[:180],
        }
        for device in dispositivos
    ]

    return JsonResponse({
        "empresa": empresa.nome,
        "tipo_conta": empresa.tipo_conta,
        "max_dispositivos": empresa.max_dispositivos,
        "ativos_em_uso": dispositivos.filter(ativo=True).count(),
        "dispositivos": payload,
    })


@csrf_exempt
def api_revogar_dispositivo(request):
    empresa = _empresa_autenticada(request)
    if not empresa:
        return JsonResponse({"erro": "não autenticado"}, status=401)
    if request.method != "POST":
        return JsonResponse({"erro": "use POST"}, status=405)

    try:
        dados = json.loads(request.body or "{}")
    except Exception:
        return JsonResponse({"erro": "json inválido"}, status=400)

    dispositivo_id = dados.get("device_id")
    if not dispositivo_id:
        return JsonResponse({"erro": "device_id obrigatório"}, status=400)

    dispositivo = DispositivoAutorizado.objects.filter(empresa=empresa, device_id=dispositivo_id, ativo=True).first()
    if not dispositivo:
        return JsonResponse({"erro": "dispositivo não encontrado"}, status=404)

    dispositivo.ativo = False
    dispositivo.save(update_fields=["ativo", "ultimo_acesso"])
    return JsonResponse({"status": "ok"})


def api_auditoria_seguranca(request):
    empresa = _empresa_autenticada(request)
    if not empresa:
        return JsonResponse({"erro": "não autenticado"}, status=401)

    agora = timezone.now()
    base = RegistroSintoma.objects.filter(empresa=empresa)
    janela_24h = base.filter(data_registro__gte=agora - timedelta(hours=24))
    suspeitos = base.filter(suspeito=True)

    top_ips = (
        suspeitos.exclude(ip__isnull=True).exclude(ip="")
        .values("ip")
        .annotate(total=Count("id"), media_confianca=Avg("confianca"))
        .order_by("-total")[:8]
    )
    top_devices = (
        suspeitos.exclude(device_id__isnull=True).exclude(device_id="")
        .values("device_id")
        .annotate(total=Count("id"), media_confianca=Avg("confianca"))
        .order_by("-total")[:8]
    )
    recentes = base.order_by("-data_registro")[:20]

    return JsonResponse({
        "summary": {
            "total_registros": base.count(),
            "registros_24h": janela_24h.count(),
            "suspeitos_total": suspeitos.count(),
            "suspeitos_24h": janela_24h.filter(suspeito=True).count(),
            "confianca_media": round(float(base.aggregate(media=Avg("confianca"))["media"] or 0.0), 2),
        },
        "top_ips": [
            {
                "ip": item["ip"],
                "total": item["total"],
                "media_confianca": round(float(item["media_confianca"] or 0.0), 2),
            }
            for item in top_ips
        ],
        "top_devices": [
            {
                "device_id": item["device_id"],
                "total": item["total"],
                "media_confianca": round(float(item["media_confianca"] or 0.0), 2),
            }
            for item in top_devices
        ],
        "recentes": [
            {
                "data_registro": item.data_registro.isoformat(),
                "cidade": item.cidade,
                "estado": item.estado,
                "bairro": item.bairro,
                "grupo": item.grupo,
                "classificacao": item.classificacao,
                "confianca": item.confianca,
                "suspeito": item.suspeito,
                "ip": item.ip,
                "device_id": item.device_id,
            }
            for item in recentes
        ],
    })


def usuarios_empresa(request):
    empresa = _empresa_autenticada(request)
    if not empresa:
        return redirect("/")
    if perfil_principal(request) == "ti":
        return redirect(destino_por_perfil(request, empresa))
    pode_configurar_ti = _principal_pode_configurar_ti(request, empresa)
    if not pode_configurar_ti:
        return redirect(destino_por_perfil(request, empresa))
    return render(request, "usuarios_empresa.html", {
        "empresa_nome": empresa.nome,
        "tipo_conta": empresa.tipo_conta,
        "max_usuarios": empresa.max_usuarios,
        "pacote": detalhes_pacote(empresa.pacote_codigo),
        "pode_configurar_ti": pode_configurar_ti,
    })


def api_usuarios_empresa(request):
    empresa = _empresa_autenticada(request)
    if not empresa:
        return JsonResponse({"erro": "não autenticado"}, status=401)
    if not _principal_pode_configurar_ti(request, empresa):
        return JsonResponse({"erro": "Acesso restrito a RH/gerência."}, status=403)

    from .models import RBACAtribuicao

    usuarios = EmpresaUsuario.objects.filter(empresa=empresa).order_by("nome")
    modulos_por_usuario = {}
    for atrib in RBACAtribuicao.objects.filter(empresa=empresa, ativo=True, usuario__in=usuarios).select_related("permissao"):
        modulos_por_usuario.setdefault(atrib.usuario_id, []).append(atrib.permissao.codigo)

    return JsonResponse({
        "max_usuarios": empresa.max_usuarios,
        "usuarios_ativos": usuarios.filter(ativo=True).count(),
        "pode_configurar_ti": _principal_pode_configurar_ti(request, empresa),
        "modulos_setor": MODULOS_POR_SETOR.get(get_setor(empresa), []),
        "usuarios": [
            {
                "id": usuario.id,
                "nome": usuario.nome,
                "email": usuario.email,
                "cargo": usuario.cargo,
                "perfil": usuario.perfil or "",
                "ativo": usuario.ativo,
                "is_admin": usuario.is_admin,
                "criado_em": usuario.criado_em.isoformat(),
                "modulos": modulos_por_usuario.get(usuario.id, []),
            }
            for usuario in usuarios
        ],
    })


@csrf_exempt
def api_criar_usuario_empresa(request):
    empresa = _empresa_autenticada(request)
    if not empresa:
        return JsonResponse({"erro": "não autenticado"}, status=401)
    if not _principal_pode_configurar_ti(request, empresa):
        return JsonResponse({"erro": "Acesso restrito a RH/gerência."}, status=403)
    if request.method != "POST":
        return JsonResponse({"erro": "use POST"}, status=405)

    try:
        from django.contrib.auth.hashers import make_password
        dados = json.loads(request.body or "{}")
    except Exception:
        return JsonResponse({"erro": "json inválido"}, status=400)

    nome = (dados.get("nome") or "").strip()
    email = (dados.get("email") or "").strip().lower()
    senha = dados.get("senha") or ""
    cargo = (dados.get("cargo") or "").strip()
    perfil = (dados.get("perfil") or "").strip() or None

    PERFIS_VALIDOS = {"admin", "gestor", "medico", "tecnico_sesmt", "rh", "ti", "auxiliar"}
    if perfil and perfil not in PERFIS_VALIDOS:
        return JsonResponse({"erro": f"perfil inválido. Use: {', '.join(sorted(PERFIS_VALIDOS))}"}, status=400)

    if not nome or not email or not senha:
        return JsonResponse({"erro": "nome, email e senha são obrigatórios"}, status=400)

    if EmpresaUsuario.objects.filter(email=email).exists() or Empresa.objects.filter(email=email).exists():
        return JsonResponse({"erro": "email já cadastrado"}, status=400)

    ativos = EmpresaUsuario.objects.filter(empresa=empresa, ativo=True).count()
    if ativos >= empresa.max_usuarios:
        return JsonResponse({"erro": "limite de usuários do pacote atingido"}, status=403)

    usuario = EmpresaUsuario.objects.create(
        empresa=empresa,
        nome=nome,
        email=email,
        senha=make_password(senha),
        cargo=cargo,
        perfil=perfil,
    )

    return JsonResponse({"status": "ok", "usuario_id": usuario.id})


@csrf_exempt
def api_criar_credencial_ti(request):
    empresa = _empresa_autenticada(request)
    if not empresa:
        return JsonResponse({"erro": "não autenticado"}, status=401)
    if request.method != "POST":
        return JsonResponse({"erro": "use POST"}, status=405)
    if not _principal_pode_configurar_ti(request, empresa):
        return JsonResponse({
            "erro": "Apenas RH ou administrador da empresa pode configurar credenciais de TI.",
        }, status=403)

    try:
        from django.contrib.auth.hashers import make_password
        dados = json.loads(request.body or "{}")
    except Exception:
        return JsonResponse({"erro": "json inválido"}, status=400)

    nome = (dados.get("nome") or "Responsável TI").strip()
    email = (dados.get("email") or "").strip().lower()
    senha = dados.get("senha") or ""

    if not email or not senha:
        return JsonResponse({"erro": "email e senha são obrigatórios"}, status=400)
    if len(senha) < 8:
        return JsonResponse({"erro": "senha deve ter pelo menos 8 caracteres"}, status=400)

    usuario_empresa = EmpresaUsuario.objects.filter(empresa=empresa, email=email).first()
    email_em_outra_empresa = EmpresaUsuario.objects.filter(email=email).exclude(empresa=empresa).exists()
    email_conta_empresa = Empresa.objects.filter(email=email).exists()

    if email_em_outra_empresa or email_conta_empresa:
        return JsonResponse({"erro": "email já cadastrado em outra conta"}, status=400)

    criado = False
    if usuario_empresa:
        usuario_empresa.nome = nome
        usuario_empresa.cargo = "TI"
        usuario_empresa.senha = make_password(senha)
        usuario_empresa.ativo = True
        usuario_empresa.sessao_ativa_chave = None
        usuario_empresa.sessao_ativa_device_id = None
        usuario_empresa.sessao_ativa_em = None
        usuario_empresa.save(update_fields=[
            "nome", "cargo", "senha", "ativo",
            "sessao_ativa_chave", "sessao_ativa_device_id", "sessao_ativa_em",
        ])
    else:
        ativos = EmpresaUsuario.objects.filter(empresa=empresa, ativo=True).count()
        if ativos >= empresa.max_usuarios:
            return JsonResponse({"erro": "limite de usuários do pacote atingido"}, status=403)
        usuario_empresa = EmpresaUsuario.objects.create(
            empresa=empresa,
            nome=nome,
            email=email,
            senha=make_password(senha),
            cargo="TI",
            ativo=True,
        )
        criado = True

    _atribuir_permissao_ti(
        empresa,
        usuario_empresa,
        concedido_por=_principal_label(request),
    )

    return JsonResponse({
        "status": "ok",
        "acao": "criado" if criado else "atualizado",
        "usuario_id": usuario_empresa.id,
        "usuario_email": usuario_empresa.email,
    })


@csrf_exempt
def api_desativar_usuario_empresa(request):
    empresa = _empresa_autenticada(request)
    if not empresa:
        return JsonResponse({"erro": "não autenticado"}, status=401)
    if not _principal_pode_configurar_ti(request, empresa):
        return JsonResponse({"erro": "Acesso restrito a RH/gerência."}, status=403)
    if request.method != "POST":
        return JsonResponse({"erro": "use POST"}, status=405)

    try:
        dados = json.loads(request.body or "{}")
    except Exception:
        return JsonResponse({"erro": "json inválido"}, status=400)

    usuario_id = dados.get("usuario_id")
    usuario = EmpresaUsuario.objects.filter(id=usuario_id, empresa=empresa, ativo=True).first()
    if not usuario:
        return JsonResponse({"erro": "usuário não encontrado"}, status=404)

    usuario.ativo = False
    usuario.sessao_ativa_chave = None
    usuario.sessao_ativa_device_id = None
    usuario.sessao_ativa_em = None
    usuario.save(update_fields=["ativo", "sessao_ativa_chave", "sessao_ativa_device_id", "sessao_ativa_em"])
    return JsonResponse({"status": "ok"})


@csrf_exempt
def api_atribuir_modulos_usuario(request):
    """POST /api/usuarios/modulos — RH/gerência concede/revoga acesso por módulo a um EmpresaUsuario."""
    empresa = _empresa_autenticada(request)
    if not empresa:
        return JsonResponse({"erro": "não autenticado"}, status=401)
    if not _principal_pode_configurar_ti(request, empresa):
        return JsonResponse({"erro": "Acesso restrito a RH/gerência."}, status=403)
    if request.method != "POST":
        return JsonResponse({"erro": "use POST"}, status=405)

    try:
        dados = json.loads(request.body or "{}")
    except Exception:
        return JsonResponse({"erro": "json inválido"}, status=400)

    usuario_id = dados.get("usuario_id")
    codigos_marcados = set(dados.get("modulos") or [])

    usuario = EmpresaUsuario.objects.filter(id=usuario_id, empresa=empresa).first()
    if not usuario:
        return JsonResponse({"erro": "usuário não encontrado"}, status=404)

    codigos_validos = {m["codigo"] for m in MODULOS_POR_SETOR.get(get_setor(empresa), [])}
    codigos_marcados &= codigos_validos

    from .models import RBACPermissao, RBACAtribuicao

    for codigo in codigos_marcados:
        modulo = codigo.split(".", 1)[0]
        permissao, _ = RBACPermissao.objects.get_or_create(
            codigo=codigo, defaults={"descricao": codigo, "modulo": modulo},
        )
        RBACAtribuicao.objects.update_or_create(
            empresa=empresa, usuario=usuario, permissao=permissao,
            defaults={"ativo": True, "concedido_por": _principal_label(request)},
        )

    RBACAtribuicao.objects.filter(
        empresa=empresa, usuario=usuario, permissao__codigo__in=codigos_validos - codigos_marcados,
    ).update(ativo=False)

    return JsonResponse({"status": "ok", "modulos": sorted(codigos_marcados)})


def login_operacao(request):
    return render(request, "login_dono.html")


def console_operacional(request):
    dono = getattr(request, "dono_saas", None) or _dono_autenticado(request)
    if not dono:
        return redirect("/operacao-central/")
    return render(request, "painel_dono.html", {
        "owner_nome": dono.nome,
        "pacotes_json": json.dumps(PACOTES_SAAS),
    })


login_dono = login_operacao
painel_dono = console_operacional


def api_dono_resumo(request):
    dono = getattr(request, "dono_saas", None) or _dono_autenticado(request)
    if not dono:
        return JsonResponse({"erro": "não autenticado"}, status=401)
    return JsonResponse(build_owner_resumo_payload(dono))


def api_dono_financeiro_real(request):
    dono = getattr(request, "dono_saas", None) or _dono_autenticado(request)
    if not dono:
        return JsonResponse({"erro": "não autenticado"}, status=401)
    from .services.dashboard_core import build_owner_financeiro_real
    return JsonResponse(build_owner_financeiro_real(dono))


def api_dono_saude(request):
    dono = getattr(request, "dono_saas", None) or _dono_autenticado(request)
    if not dono:
        return JsonResponse({"erro": "não autenticado"}, status=401)
    from .services.dashboard_core import build_owner_saude_sistema
    return JsonResponse(build_owner_saude_sistema(dono))


def api_dono_app_funcionario(request):
    dono = getattr(request, "dono_saas", None) or _dono_autenticado(request)
    if not dono:
        return JsonResponse({"erro": "não autenticado"}, status=401)
    from .services.dashboard_core import build_owner_app_funcionario
    return JsonResponse(build_owner_app_funcionario(dono))


def api_dono_operadores(request):
    dono = getattr(request, "dono_saas", None) or _dono_autenticado(request)
    if not dono:
        return JsonResponse({"erro": "não autenticado"}, status=401)
    from .services.dashboard_core import build_owner_operadores_payload
    return JsonResponse(build_owner_operadores_payload(dono))


@csrf_exempt
def api_dono_operador_acao(request):
    dono = getattr(request, "dono_saas", None) or _dono_autenticado(request)
    if not dono:
        return JsonResponse({"erro": "não autenticado"}, status=401)
    if request.method != "POST":
        return JsonResponse({"erro": "use POST"}, status=405)
    # RBAC: só administradores gerenciam operadores
    if dono.papel != DonoSaaS.PAPEL_ADMIN:
        return JsonResponse({"erro": "apenas administradores podem gerenciar operadores"}, status=403)

    try:
        dados = json.loads(request.body or "{}")
    except Exception:
        return JsonResponse({"erro": "json inválido"}, status=400)

    from django.contrib.auth.hashers import make_password
    acao = (dados.get("acao") or "").strip()
    papeis_validos = {p[0] for p in DonoSaaS.PAPEIS}

    if acao == "criar":
        nome = (dados.get("nome") or "").strip()
        email = (dados.get("email") or "").strip().lower()
        senha = dados.get("senha") or ""
        papel = (dados.get("papel") or "leitura").strip()
        if not nome or not email or not senha:
            return JsonResponse({"erro": "nome, email e senha são obrigatórios"}, status=400)
        if papel not in papeis_validos:
            papel = "leitura"
        if DonoSaaS.objects.filter(email=email).exists():
            return JsonResponse({"erro": "já existe um operador com este email"}, status=409)
        op = DonoSaaS.objects.create(
            nome=nome, email=email, senha=make_password(senha), papel=papel, ativo=True
        )
        _registrar_auditoria_dono(dono, "operador_criado", detalhes=f"{email} ({papel})")
        return JsonResponse({"status": "ok", "id": op.id})

    op = DonoSaaS.objects.filter(id=dados.get("operador_id")).first()
    if not op:
        return JsonResponse({"erro": "operador não encontrado"}, status=404)
    if op.id == dono.id and acao in {"desativar"}:
        return JsonResponse({"erro": "você não pode desativar a si mesmo"}, status=400)

    if acao == "desativar":
        op.ativo = False
        op.sessao_ativa_chave = None
        op.save(update_fields=["ativo", "sessao_ativa_chave"])
        _registrar_auditoria_dono(dono, "operador_desativado", detalhes=op.email)
    elif acao == "reativar":
        op.ativo = True
        op.save(update_fields=["ativo"])
        _registrar_auditoria_dono(dono, "operador_reativado", detalhes=op.email)
    elif acao == "papel":
        novo = (dados.get("papel") or "").strip()
        if novo not in papeis_validos:
            return JsonResponse({"erro": "papel inválido"}, status=400)
        op.papel = novo
        op.save(update_fields=["papel"])
        _registrar_auditoria_dono(dono, "operador_papel", detalhes=f"{op.email} -> {novo}")
    else:
        return JsonResponse({"erro": "ação inválida"}, status=400)

    return JsonResponse({"status": "ok"})


@csrf_exempt
def api_dono_atualizar_cliente(request):
    dono = getattr(request, "dono_saas", None) or _dono_autenticado(request)
    if not dono:
        return JsonResponse({"erro": "não autenticado"}, status=401)
    if not dono_autorizado(dono, "cliente_editar"):
        return JsonResponse({"erro": "seu papel não permite editar clientes"}, status=403)
    if request.method != "POST":
        return JsonResponse({"erro": "use POST"}, status=405)

    try:
        dados = json.loads(request.body or "{}")
    except Exception:
        return JsonResponse({"erro": "json inválido"}, status=400)

    empresa = Empresa.objects.filter(id=dados.get("empresa_id")).first()
    if not empresa:
        return JsonResponse({"erro": "cliente não encontrado"}, status=404)

    pacote_codigo = normalizar_codigo_pacote(dados.get("pacote_codigo") or empresa.pacote_codigo)
    pacote = detalhes_pacote(pacote_codigo)
    plano = "anual" if empresa.tipo_conta == Empresa.TIPO_GOVERNO or pacote.get("setor") == "governo" else normalizar_ciclo(pacote_codigo, dados.get("plano") or empresa.plano or "mensal")
    ativo_raw = dados.get("ativo", empresa.ativo)
    if isinstance(ativo_raw, str):
        ativo = ativo_raw.lower() == "true"
    else:
        ativo = bool(ativo_raw)

    empresa.pacote_codigo = pacote_codigo
    empresa.max_usuarios = pacote["usuarios"]
    empresa.max_dispositivos = pacote["dispositivos"]
    empresa.plano = plano
    empresa.ativo = ativo
    update_fields = ["pacote_codigo", "max_usuarios", "max_dispositivos", "plano", "ativo"]

    if dados.get("data_expiracao"):
        from django.utils import timezone as tz
        from datetime import datetime as _dt
        try:
            nova_exp = _dt.fromisoformat(dados["data_expiracao"])
            if nova_exp.tzinfo is None:
                nova_exp = tz.make_aware(nova_exp)
            empresa.data_expiracao = nova_exp
            update_fields.append("data_expiracao")
        except ValueError:
            pass

    empresa.save(update_fields=update_fields)

    FinanceiroEventoSaaS.objects.create(
        empresa=empresa,
        tipo_evento="ajuste_owner",
        pacote_codigo=empresa.pacote_codigo,
        ciclo=empresa.plano,
        valor=0,
        status="manual",
        observacao=f"Ajuste operacional para pacote {pacote['label']} / ativo={empresa.ativo}",
    )
    _registrar_auditoria_dono(
        dono,
        "ajuste_cliente",
        empresa=empresa,
        detalhes=f"Pacote={empresa.pacote_codigo}; plano={empresa.plano}; ativo={empresa.ativo}",
    )

    return JsonResponse({"status": "ok"})


@csrf_exempt
def api_dono_criar_cliente(request):
    dono = getattr(request, "dono_saas", None) or _dono_autenticado(request)
    if not dono:
        return JsonResponse({"erro": "não autenticado"}, status=401)
    if not dono_autorizado(dono, "cliente_criar"):
        return JsonResponse({"erro": "seu papel não permite criar clientes"}, status=403)
    if request.method != "POST":
        return JsonResponse({"erro": "use POST"}, status=405)

    try:
        dados = json.loads(request.body or "{}")
    except Exception:
        return JsonResponse({"erro": "json inválido"}, status=400)

    nome = (dados.get("nome") or "").strip()
    email = (dados.get("email") or "").strip().lower()
    senha = dados.get("senha") or ""
    tipo_conta = dados.get("tipo_conta") or Empresa.TIPO_EMPRESA

    if not nome or not email or not senha:
        return JsonResponse({"erro": "nome, email e senha são obrigatórios"}, status=400)
    if tipo_conta not in (Empresa.TIPO_EMPRESA, Empresa.TIPO_GOVERNO):
        return JsonResponse({"erro": "tipo_conta inválido"}, status=400)
    if Empresa.objects.filter(email=email).exists():
        return JsonResponse({"erro": "já existe uma conta com esse e-mail"}, status=409)

    pacote_solicitado = dados.get("pacote_codigo") or (
        pacote_governo_padrao() if tipo_conta == Empresa.TIPO_GOVERNO else pacote_padrao()
    )
    pacote_codigo = normalizar_codigo_pacote(pacote_solicitado)
    pacote = detalhes_pacote(pacote_codigo)
    plano = (
        "anual"
        if tipo_conta == Empresa.TIPO_GOVERNO or pacote.get("setor") == "governo"
        else normalizar_ciclo(pacote_codigo, dados.get("plano") or "mensal")
    )

    from django.contrib.auth.hashers import make_password

    empresa = Empresa.objects.create(
        nome=nome,
        email=email,
        senha=make_password(senha),
        tipo_conta=tipo_conta,
        acesso_governo=(tipo_conta == Empresa.TIPO_GOVERNO),
        pacote_codigo=pacote_codigo,
        plano=plano,
        ativo=True,
        max_usuarios=pacote["usuarios"],
        max_dispositivos=pacote["dispositivos"],
    )

    FinanceiroEventoSaaS.objects.create(
        empresa=empresa,
        tipo_evento="criacao_owner",
        pacote_codigo=empresa.pacote_codigo,
        ciclo=empresa.plano,
        valor=0,
        status="manual",
        observacao=f"Conta criada manualmente via operação central (pacote {pacote['label']})",
    )
    _registrar_auditoria_dono(
        dono,
        "criar_cliente",
        empresa=empresa,
        detalhes=f"tipo_conta={tipo_conta}; pacote={empresa.pacote_codigo}; plano={empresa.plano}",
    )

    return JsonResponse({"status": "ok", "empresa_id": empresa.id})


@csrf_exempt
def api_dono_cobrar_setup(request):
    """
    Cobra a taxa de implantacao (setup fee) de qualquer pacote. Nunca e exibida
    nem cobrada automaticamente pro cliente — o valor (fixo de catalogo ou
    negociado) e sempre informado pelo time comercial por contato direto, e
    cobrado manualmente por aqui via operacao central.
    """
    dono = getattr(request, "dono_saas", None) or _dono_autenticado(request)
    if not dono:
        return JsonResponse({"erro": "não autenticado"}, status=401)
    if not dono_autorizado(dono, "financeiro_acao"):
        return JsonResponse({"erro": "seu papel não permite essa ação"}, status=403)
    if request.method != "POST":
        return JsonResponse({"erro": "use POST"}, status=405)

    try:
        dados = json.loads(request.body or "{}")
    except Exception:
        return JsonResponse({"erro": "json inválido"}, status=400)

    try:
        empresa = Empresa.objects.get(pk=dados.get("empresa_id"))
    except (Empresa.DoesNotExist, ValueError, TypeError):
        return JsonResponse({"erro": "empresa não encontrada"}, status=404)

    ja_cobrado = FinanceiroEventoSaaS.objects.filter(
        empresa=empresa,
        tipo_evento__in=["setup_fee_cobrado", "setup_fee_negociado"],
    ).exists()
    if ja_cobrado and not dados.get("forcar"):
        return JsonResponse({
            "erro": "Taxa de implantacao ja foi cobrada para essa empresa. Envie forcar=true para cobrar de novo.",
        }, status=409)

    try:
        valor = float(dados.get("valor"))
    except (TypeError, ValueError):
        return JsonResponse({"erro": "valor inválido"}, status=400)
    if valor <= 0:
        return JsonResponse({"erro": "valor deve ser positivo"}, status=400)

    cpf_cnpj = (dados.get("cpf_cnpj") or "").strip()

    from .views_pagamento import _asaas_criar_pagamento
    try:
        payment_id, checkout_url = _asaas_criar_pagamento(
            empresa, valor,
            f"Taxa de implantacao negociada - {empresa.nome}",
            cpf_cnpj,
        )
    except Exception as exc:
        return JsonResponse({"erro": f"Asaas: {exc}"}, status=500)

    FinanceiroEventoSaaS.objects.create(
        empresa=empresa,
        tipo_evento="setup_fee_negociado",
        pacote_codigo=empresa.pacote_codigo,
        ciclo=empresa.plano,
        valor=valor,
        status="pendente",
        observacao=f"Taxa de implantacao negociada via operacao central. Asaas payment_id={payment_id}",
    )
    _registrar_auditoria_dono(
        dono,
        "cobrar_setup_fee",
        empresa=empresa,
        detalhes=f"valor={valor}; payment_id={payment_id}",
    )

    return JsonResponse({"status": "ok", "payment_id": payment_id, "init_point": checkout_url})


@csrf_exempt
def api_dono_cortesia_plano(request):
    """
    Aplica ou reverte um upgrade de cortesia para um cliente.

    POST { empresa_id, acao: "aplicar"|"reverter", pacote_codigo?, ciclo?, expira_em? }

    Ao aplicar: salva o plano atual como original, muda para o plano de cortesia e
    define a data de expiração da cortesia.
    Ao reverter: restaura o plano original e limpa os campos de cortesia.
    """
    dono = getattr(request, "dono_saas", None) or _dono_autenticado(request)
    if not dono:
        return JsonResponse({"erro": "não autenticado"}, status=401)
    if not dono_autorizado(dono, "cliente_editar"):
        return JsonResponse({"erro": "seu papel não permite editar clientes"}, status=403)
    if request.method != "POST":
        return JsonResponse({"erro": "use POST"}, status=405)

    try:
        dados = json.loads(request.body or "{}")
    except Exception:
        return JsonResponse({"erro": "json inválido"}, status=400)

    empresa = Empresa.objects.filter(id=dados.get("empresa_id")).first()
    if not empresa:
        return JsonResponse({"erro": "cliente não encontrado"}, status=404)

    acao = dados.get("acao")

    if acao == "aplicar":
        novo_pacote = normalizar_codigo_pacote(dados.get("pacote_codigo"))
        if not novo_pacote:
            return JsonResponse({"erro": "pacote_codigo obrigatório"}, status=400)
        novo_ciclo = normalizar_ciclo(novo_pacote, dados.get("ciclo") or "mensal")

        expira_raw = dados.get("expira_em")
        if not expira_raw:
            return JsonResponse({"erro": "expira_em obrigatório"}, status=400)
        from django.utils import timezone as tz
        from datetime import datetime as _dt
        try:
            expira = _dt.fromisoformat(expira_raw)
            if expira.tzinfo is None:
                expira = tz.make_aware(expira)
        except ValueError:
            return JsonResponse({"erro": "expira_em inválido (use ISO 8601)"}, status=400)

        pacote = detalhes_pacote(novo_pacote)

        empresa.cortesia_plano_original = empresa.pacote_codigo
        empresa.cortesia_ciclo_original = empresa.plano or "mensal"
        empresa.cortesia_ativa = True
        empresa.cortesia_expira_em = expira
        empresa.pacote_codigo = novo_pacote
        empresa.plano = novo_ciclo
        empresa.max_usuarios = pacote["usuarios"]
        empresa.max_dispositivos = pacote["dispositivos"]
        empresa.save(update_fields=[
            "cortesia_plano_original", "cortesia_ciclo_original",
            "cortesia_ativa", "cortesia_expira_em",
            "pacote_codigo", "plano", "max_usuarios", "max_dispositivos",
        ])

        FinanceiroEventoSaaS.objects.create(
            empresa=empresa,
            tipo_evento="cortesia_upgrade",
            pacote_codigo=novo_pacote,
            ciclo=novo_ciclo,
            valor=0,
            status="cortesia",
            observacao=f"Cortesia CEO: {pacote['label']} até {expira.date()}",
        )
        _registrar_auditoria_dono(
            dono, "cortesia_upgrade", empresa=empresa,
            detalhes=f"Cortesia aplicada: {novo_pacote}/{novo_ciclo} — expira {expira.date()}. Original: {empresa.cortesia_plano_original}/{empresa.cortesia_ciclo_original}",
        )
        return JsonResponse({"status": "ok", "mensagem": f"Cortesia aplicada até {expira.date()}"})

    elif acao == "reverter":
        if not empresa.cortesia_ativa:
            return JsonResponse({"erro": "cliente não está em cortesia"}, status=400)

        original_pacote = empresa.cortesia_plano_original or empresa.pacote_codigo
        original_ciclo = empresa.cortesia_ciclo_original or "mensal"
        pacote = detalhes_pacote(original_pacote)

        empresa.pacote_codigo = original_pacote
        empresa.plano = original_ciclo
        empresa.max_usuarios = pacote["usuarios"]
        empresa.max_dispositivos = pacote["dispositivos"]
        empresa.cortesia_ativa = False
        empresa.cortesia_plano_original = None
        empresa.cortesia_ciclo_original = None
        empresa.cortesia_expira_em = None
        empresa.save(update_fields=[
            "pacote_codigo", "plano", "max_usuarios", "max_dispositivos",
            "cortesia_ativa", "cortesia_plano_original",
            "cortesia_ciclo_original", "cortesia_expira_em",
        ])

        FinanceiroEventoSaaS.objects.create(
            empresa=empresa,
            tipo_evento="cortesia_revertida",
            pacote_codigo=original_pacote,
            ciclo=original_ciclo,
            valor=0,
            status="manual",
            observacao=f"Cortesia encerrada. Plano restaurado: {pacote['label']}",
        )
        _registrar_auditoria_dono(
            dono, "cortesia_revertida", empresa=empresa,
            detalhes=f"Cortesia encerrada. Plano restaurado: {original_pacote}/{original_ciclo}",
        )
        return JsonResponse({"status": "ok", "mensagem": "Plano original restaurado"})

    return JsonResponse({"erro": "acao inválida (use 'aplicar' ou 'reverter')"}, status=400)


@csrf_exempt
def api_dono_financeiro_acao(request):
    dono = getattr(request, "dono_saas", None) or _dono_autenticado(request)
    if not dono:
        return JsonResponse({"erro": "não autenticado"}, status=401)
    if not dono_autorizado(dono, "financeiro_acao"):
        return JsonResponse({"erro": "seu papel não permite ações financeiras"}, status=403)
    if request.method != "POST":
        return JsonResponse({"erro": "use POST"}, status=405)

    try:
        dados = json.loads(request.body or "{}")
    except Exception:
        return JsonResponse({"erro": "json inválido"}, status=400)

    empresa = Empresa.objects.filter(id=dados.get("empresa_id")).first()
    if not empresa:
        return JsonResponse({"erro": "cliente não encontrado"}, status=404)

    acao = (dados.get("acao") or "").strip()
    if not acao:
        return JsonResponse({"erro": "ação obrigatória"}, status=400)

    pacote = detalhes_pacote(empresa.pacote_codigo)
    plano_atual = "anual" if empresa.tipo_conta == Empresa.TIPO_GOVERNO else normalizar_ciclo(empresa.pacote_codigo, empresa.plano)
    valor = pacote["anual"] if plano_atual == "anual" else pacote["mensal"]
    observacao = ""

    if acao == "marcar_cobranca":
        FinanceiroEventoSaaS.objects.create(
            empresa=empresa,
            tipo_evento="cobranca_manual",
            pacote_codigo=empresa.pacote_codigo,
            ciclo=plano_atual,
            valor=valor,
            status="cobranca",
            observacao="Cobrança manual iniciada pelo console operacional",
        )
        observacao = "Cobrança manual registrada"
    elif acao == "marcar_inadimplente":
        empresa.ativo = False
        empresa.save(update_fields=["ativo"])
        FinanceiroEventoSaaS.objects.create(
            empresa=empresa,
            tipo_evento="inadimplencia",
            pacote_codigo=empresa.pacote_codigo,
            ciclo=plano_atual,
            valor=valor,
            status="inadimplente",
            observacao="Cliente marcado como inadimplente pelo console operacional",
        )
        observacao = "Cliente marcado como inadimplente"
    elif acao == "reativar":
        empresa.ativo = True
        if not empresa.data_expiracao or empresa.data_expiracao < timezone.now():
            dias = 365 if plano_atual == "anual" else 30
            empresa.data_expiracao = timezone.now() + timedelta(days=dias)
        empresa.save(update_fields=["ativo", "data_expiracao"])
        FinanceiroEventoSaaS.objects.create(
            empresa=empresa,
            tipo_evento="reativacao_manual",
            pacote_codigo=empresa.pacote_codigo,
            ciclo=plano_atual,
            valor=valor,
            status="manual",
            observacao="Cliente reativado pelo console operacional",
        )
        observacao = "Cliente reativado"
    elif acao == "renovar_30":
        if empresa.tipo_conta == Empresa.TIPO_GOVERNO:
            return JsonResponse({"erro": "governo possui somente contrato anual fechado"}, status=400)
        base = empresa.data_expiracao if empresa.data_expiracao and empresa.data_expiracao > timezone.now() else timezone.now()
        empresa.ativo = True
        empresa.data_expiracao = base + timedelta(days=30)
        empresa.save(update_fields=["ativo", "data_expiracao"])
        FinanceiroEventoSaaS.objects.create(
            empresa=empresa,
            tipo_evento="renovacao_manual",
            pacote_codigo=empresa.pacote_codigo,
            ciclo="mensal",
            valor=pacote["mensal"],
            status="manual",
            observacao="Renovação manual de 30 dias",
        )
        observacao = "Contrato renovado por 30 dias"
    elif acao == "renovar_365":
        base = empresa.data_expiracao if empresa.data_expiracao and empresa.data_expiracao > timezone.now() else timezone.now()
        empresa.ativo = True
        empresa.data_expiracao = base + timedelta(days=365)
        empresa.plano = "anual"
        empresa.save(update_fields=["ativo", "data_expiracao", "plano"])
        FinanceiroEventoSaaS.objects.create(
            empresa=empresa,
            tipo_evento="renovacao_manual",
            pacote_codigo=empresa.pacote_codigo,
            ciclo="anual",
            valor=pacote["anual"],
            status="manual",
            observacao="Renovação manual de 365 dias",
        )
        observacao = "Contrato renovado por 365 dias"
    elif acao == "carencia_7":
        base = empresa.data_expiracao if empresa.data_expiracao and empresa.data_expiracao > timezone.now() else timezone.now()
        empresa.ativo = True
        empresa.data_expiracao = base + timedelta(days=7)
        empresa.save(update_fields=["ativo", "data_expiracao"])
        FinanceiroEventoSaaS.objects.create(
            empresa=empresa,
            tipo_evento="carencia_operacional",
            pacote_codigo=empresa.pacote_codigo,
            ciclo=plano_atual,
            valor=0,
            status="manual",
            observacao="Carencia operacional de 7 dias concedida pelo console",
        )
        observacao = "Carencia operacional de 7 dias concedida"
    elif acao == "cancelar":
        empresa.ativo = False
        empresa.data_expiracao = timezone.now()
        empresa.sessao_ativa_chave = None
        empresa.sessao_ativa_device_id = None
        empresa.sessao_ativa_em = None
        empresa.save(update_fields=["ativo", "data_expiracao", "sessao_ativa_chave", "sessao_ativa_device_id", "sessao_ativa_em"])
        EmpresaUsuario.objects.filter(empresa=empresa).update(
            sessao_ativa_chave=None,
            sessao_ativa_device_id=None,
            sessao_ativa_em=None,
        )
        FinanceiroEventoSaaS.objects.create(
            empresa=empresa,
            tipo_evento="cancelamento_operacional",
            pacote_codigo=empresa.pacote_codigo,
            ciclo=plano_atual,
            valor=valor,
            status="cancelado",
            observacao="Contrato cancelado pelo console operacional",
        )
        observacao = "Contrato cancelado e sessoes encerradas"
    else:
        return JsonResponse({"erro": "ação inválida"}, status=400)

    _registrar_auditoria_dono(
        dono,
        f"financeiro_{acao}",
        empresa=empresa,
        detalhes=observacao,
    )
    return JsonResponse({"status": "ok", "observacao": observacao})


@csrf_exempt
def api_dono_onboarding_acao(request):
    dono = getattr(request, "dono_saas", None) or _dono_autenticado(request)
    if not dono:
        return JsonResponse({"erro": "não autenticado"}, status=401)
    if not dono_autorizado(dono, "onboarding_acao"):
        return JsonResponse({"erro": "seu papel não permite ações de onboarding"}, status=403)
    if request.method != "POST":
        return JsonResponse({"erro": "use POST"}, status=405)

    try:
        dados = json.loads(request.body or "{}")
    except Exception:
        return JsonResponse({"erro": "json inválido"}, status=400)

    empresa = Empresa.objects.filter(id=dados.get("empresa_id")).first()
    if not empresa:
        return JsonResponse({"erro": "cliente não encontrado"}, status=404)

    acoes = {
        "kickoff": ("onboarding_kickoff", "Kickoff de implantacao registrado"),
        "treinamento": ("onboarding_treinamento", "Treinamento operacional realizado"),
        "validacao": ("onboarding_validacao", "Validacao com dados reais concluida"),
        "go_live": ("onboarding_go_live", "Go-live aprovado pelo console operacional"),
    }
    acao = (dados.get("acao") or "").strip()
    if acao not in acoes:
        return JsonResponse({"erro": "ação inválida"}, status=400)

    tipo_evento, observacao = acoes[acao]
    detalhe_extra = (dados.get("observacao") or "").strip()[:240]
    observacao_final = observacao if not detalhe_extra else f"{observacao}. {detalhe_extra}"
    plano_atual = "anual" if empresa.tipo_conta == Empresa.TIPO_GOVERNO else normalizar_ciclo(empresa.pacote_codigo, empresa.plano)

    FinanceiroEventoSaaS.objects.create(
        empresa=empresa,
        tipo_evento=tipo_evento,
        pacote_codigo=empresa.pacote_codigo,
        ciclo=plano_atual,
        valor=0,
        status="manual",
        observacao=observacao_final,
    )
    _registrar_auditoria_dono(
        dono,
        f"onboarding_{acao}",
        empresa=empresa,
        detalhes=observacao_final,
    )

    return JsonResponse({
        "status": "ok",
        "observacao": observacao_final,
        "onboarding": onboarding_snapshot(empresa),
    })


def api_dono_exportar(request):
    dono = getattr(request, "dono_saas", None) or _dono_autenticado(request)
    if not dono:
        return JsonResponse({"erro": "não autenticado"}, status=401)
    if not dono_autorizado(dono, "exportar"):
        return JsonResponse({"erro": "seu papel não permite exportar dados"}, status=403)

    tipo = (request.GET.get("tipo") or "clientes").strip()
    formato = (request.GET.get("formato") or "csv").strip()
    if formato != "csv":
        return JsonResponse({"erro": "somente csv disponível no momento"}, status=400)

    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="soluscrt_{tipo}.csv"'
    response.write("\ufeff")
    writer = csv.writer(response)

    if tipo == "clientes":
        writer.writerow(["cliente", "email", "segmento", "pacote", "plano", "ativo", "usuarios", "dispositivos", "registros_24h", "suspeitos_24h", "expira_em"])
        for empresa in Empresa.objects.order_by("nome"):
            writer.writerow([
                empresa.nome,
                empresa.email,
                _segmento_empresa(empresa),
                empresa.pacote_codigo,
                empresa.plano or "",
                "sim" if empresa.ativo else "nao",
                empresa.max_usuarios,
                empresa.max_dispositivos,
                RegistroSintoma.objects.filter(empresa=empresa, data_registro__gte=timezone.now() - timedelta(hours=24)).count(),
                RegistroSintoma.objects.filter(empresa=empresa, data_registro__gte=timezone.now() - timedelta(hours=24), suspeito=True).count(),
                empresa.data_expiracao.isoformat() if empresa.data_expiracao else "",
            ])
    elif tipo == "financeiro":
        writer.writerow(["cliente", "tipo_evento", "pacote", "ciclo", "valor", "status", "observacao", "criado_em"])
        for evento in FinanceiroEventoSaaS.objects.select_related("empresa").order_by("-criado_em")[:1000]:
            writer.writerow([
                evento.empresa.nome,
                evento.tipo_evento,
                evento.pacote_codigo or "",
                evento.ciclo or "",
                float(evento.valor),
                evento.status,
                evento.observacao or "",
                evento.criado_em.isoformat(),
            ])
    elif tipo == "auditoria":
        writer.writerow(["operador", "empresa", "acao", "detalhes", "criado_em"])
        for item in DonoAuditoriaAcao.objects.select_related("empresa", "dono").order_by("-criado_em")[:1000]:
            writer.writerow([
                item.dono.email,
                item.empresa.nome if item.empresa else "Plataforma",
                item.acao,
                item.detalhes,
                item.criado_em.isoformat(),
            ])
    else:
        return JsonResponse({"erro": "tipo de exportação inválido"}, status=400)

    _registrar_auditoria_dono(dono, f"exportacao_{tipo}", detalhes=f"Formato={formato}")
    return response


@csrf_exempt
def api_dono_excluir_cliente(request):
    """
    POST /api/operacao-central/cliente/excluir
    Exclui permanentemente uma conta e todos os seus dados.
    Libera o email para novo cadastro.
    Requer confirmação via campo 'confirmar_email' igual ao email da empresa.
    """
    dono = getattr(request, "dono_saas", None) or _dono_autenticado(request)
    if not dono:
        return JsonResponse({"erro": "não autenticado"}, status=401)
    if not dono_autorizado(dono, "cliente_excluir"):
        return JsonResponse({"erro": "apenas administradores podem excluir contas"}, status=403)
    if request.method != "POST":
        return JsonResponse({"erro": "use POST"}, status=405)

    try:
        dados = json.loads(request.body or "{}")
    except Exception:
        return JsonResponse({"erro": "json inválido"}, status=400)

    empresa_id = dados.get("empresa_id")
    confirmar_email = (dados.get("confirmar_email") or "").strip().lower()

    empresa = Empresa.objects.filter(id=empresa_id).first()
    if not empresa:
        return JsonResponse({"erro": "cliente não encontrado"}, status=404)

    if confirmar_email != empresa.email.strip().lower():
        return JsonResponse({
            "erro": "Confirmação inválida. Digite o email exato da conta para confirmar a exclusão."
        }, status=400)

    nome_backup = empresa.nome
    email_backup = empresa.email

    # RLS exige empresa_id não-nulo no INSERT de DonoAuditoriaAcao.
    # Passamos empresa=empresa (não None) e o SET_NULL do FK preserva o log após o delete.
    from api.middleware import _rls_set_empresa
    _rls_set_empresa(empresa.id)

    _registrar_auditoria_dono(
        dono,
        "exclusao_conta",
        empresa=empresa,
        detalhes=(
            f"Conta excluída: id={empresa.id} | nome={empresa.nome} | "
            f"email={empresa.email} | setor={empresa.pacote_codigo} | "
            f"ativo={empresa.ativo} | criado_em={empresa.criado_em.isoformat() if hasattr(empresa, 'criado_em') and empresa.criado_em else 'N/A'}"
        ),
    )

    # FK com SET_NULL (DonoAuditoriaAcao, AuditoriaInstitucional) precisam ser tratados antes
    # do empresa.delete() porque o RLS WITH CHECK bloqueia o UPDATE empresa_id→NULL gerado
    # pelo cascade do Django. Deleta diretamente para evitar esse bloqueio.
    from api.models import DonoAuditoriaAcao, AuditoriaInstitucional
    DonoAuditoriaAcao.objects.filter(empresa_id=empresa.id).delete()
    AuditoriaInstitucional.objects.filter(empresa_id=empresa.id).delete()

    from django.db.models import ProtectedError
    try:
        for _tentativa in range(5):
            try:
                empresa.delete()
                break
            except ProtectedError as e:
                for obj in list(e.protected_objects):
                    try:
                        obj.delete()
                    except Exception:
                        pass
        else:
            return JsonResponse({"erro": "Não foi possível excluir — há dados vinculados bloqueando a remoção."}, status=409)
    except Exception as e:
        return JsonResponse({
            "erro": "Erro inesperado ao excluir conta.",
            "detalhe": str(e)[:400],
        }, status=500)

    return JsonResponse({
        "status": "ok",
        "mensagem": f"Conta '{nome_backup}' ({email_backup}) excluída com sucesso. O email está livre para novo cadastro.",
    })


@csrf_exempt
def api_dono_reset_trial(request):
    """
    POST /api/operacao-central/cliente/reset-trial
    Reseta o trial de uma empresa: exclui o trial existente e cria um novo de 15 dias.
    Útil para dar segunda chance a um cliente em negociação.
    """
    dono = getattr(request, "dono_saas", None) or _dono_autenticado(request)
    if not dono:
        return JsonResponse({"erro": "não autenticado"}, status=401)
    if not dono_autorizado(dono, "cliente_trial"):
        return JsonResponse({"erro": "seu papel não permite resetar trials"}, status=403)
    if request.method != "POST":
        return JsonResponse({"erro": "use POST"}, status=405)

    try:
        dados = json.loads(request.body or "{}")
    except Exception:
        return JsonResponse({"erro": "json inválido"}, status=400)

    from .models import TrialEmpresa
    empresa = Empresa.objects.filter(id=dados.get("empresa_id")).first()
    if not empresa:
        return JsonResponse({"erro": "cliente não encontrado"}, status=404)

    if empresa.tipo_conta == Empresa.TIPO_GOVERNO:
        return JsonResponse({"erro": "Governo não usa trial"}, status=400)

    # Remove trial anterior e cria novo
    TrialEmpresa.objects.filter(empresa=empresa).delete()
    nova_expiracao = timezone.now() + timedelta(days=15)
    TrialEmpresa.objects.create(empresa=empresa, expira_em=nova_expiracao)

    # Garante que a empresa está ativa
    if not empresa.ativo:
        empresa.ativo = True
        empresa.save(update_fields=["ativo"])

    _registrar_auditoria_dono(
        dono,
        "reset_trial",
        empresa=empresa,
        detalhes=f"Trial resetado para 15 dias. Expira em: {nova_expiracao.strftime('%d/%m/%Y')}",
    )

    return JsonResponse({
        "status": "ok",
        "mensagem": f"Trial de '{empresa.nome}' resetado. Novo vencimento: {nova_expiracao.strftime('%d/%m/%Y')}",
        "dias_restantes": 15,
    })


@csrf_exempt
def api_dono_forcar_logout(request):
    """
    POST /api/operacao-central/cliente/forcar-logout
    Encerra todas as sessões ativas da empresa (admin + usuários).
    """
    dono = getattr(request, "dono_saas", None) or _dono_autenticado(request)
    if not dono:
        return JsonResponse({"erro": "não autenticado"}, status=401)
    if not dono_autorizado(dono, "cliente_logout"):
        return JsonResponse({"erro": "seu papel não permite forçar logout"}, status=403)
    if request.method != "POST":
        return JsonResponse({"erro": "use POST"}, status=405)

    try:
        dados = json.loads(request.body or "{}")
    except Exception:
        return JsonResponse({"erro": "json inválido"}, status=400)

    empresa = Empresa.objects.filter(id=dados.get("empresa_id")).first()
    if not empresa:
        return JsonResponse({"erro": "cliente não encontrado"}, status=404)

    # Encerra sessão do admin (Empresa)
    empresa.sessao_ativa_chave = None
    empresa.sessao_ativa_em = None
    update_fields = ["sessao_ativa_chave", "sessao_ativa_em"]
    if hasattr(empresa, "sessao_ativa_device_id"):
        empresa.sessao_ativa_device_id = None
        update_fields.append("sessao_ativa_device_id")
    empresa.save(update_fields=update_fields)

    # Encerra sessão de todos os usuários da empresa
    usuarios_afetados = EmpresaUsuario.objects.filter(empresa=empresa, ativo=True)
    count = usuarios_afetados.count()
    usuarios_afetados.update(sessao_ativa_chave=None, sessao_ativa_em=None)

    _registrar_auditoria_dono(
        dono,
        "forcar_logout",
        empresa=empresa,
        detalhes=f"Sessão encerrada: admin + {count} usuário(s)",
    )

    return JsonResponse({
        "status": "ok",
        "mensagem": f"Todas as sessões de '{empresa.nome}' foram encerradas ({count + 1} sessão(ões)).",
    })


def api_dono_auditoria(request):
    """
    GET /api/operacao-central/auditoria?empresa_id=X&limit=50
    Retorna log de ações do console operacional.
    """
    dono = getattr(request, "dono_saas", None) or _dono_autenticado(request)
    if not dono:
        return JsonResponse({"erro": "não autenticado"}, status=401)

    empresa_id = request.GET.get("empresa_id")
    limit = min(int(request.GET.get("limit", 50)), 200)

    qs = DonoAuditoriaAcao.objects.order_by("-criado_em")
    if empresa_id:
        qs = qs.filter(empresa_id=empresa_id)

    registros = []
    for r in qs[:limit]:
        registros.append({
            "id": r.id,
            "acao": r.acao,
            "empresa_id": r.empresa_id,
            "empresa_nome": r.empresa.nome if r.empresa_id else "—",
            "detalhes": r.detalhes,
            "criado_em": timezone.localtime(r.criado_em).strftime("%d/%m/%Y %H:%M"),
        })

    return JsonResponse({"registros": registros, "total": qs.count()})


# ──────────────────────────────────────────────────────────────────────────────
# FASE 4 — ciclo de aprendizado: a entrada do desfecho confirmado
#
# O consumidor já existia há tempo: `calibrar_pesos_feedback()` no classificador
# compara o que o motor disse com o que foi confirmado e devolve acurácia e os
# erros mais frequentes. Ele nunca teve o que ler — em 2.167 registros de
# produção, ZERO tinham `doenca_confirmada`, porque nenhuma tela ou rota
# gravava o campo. A metade cara estava pronta e sem entrada.
#
# É a Fase 4 que responde à única pergunta que nenhum teste sintético responde:
# o sistema acerta na vida real? Até aqui, tudo o que se pode afirmar é que ele
# faz o que foi projetado para fazer.
# ──────────────────────────────────────────────────────────────────────────────

@csrf_exempt
def api_confirmar_desfecho(request):
    """Grava o desfecho confirmado de um registro (UBS, laboratório, vigilância).

    Só o governo grava, e só no próprio tenant. O campo é livre de escrita
    posterior — desfecho pode ser corrigido quando o exame muda a conclusão.
    """
    empresa = _empresa_autenticada(request)
    if not empresa:
        return JsonResponse({"erro": "não autenticado"}, status=401)
    if empresa.tipo_conta != Empresa.TIPO_GOVERNO:
        return JsonResponse({"erro": "acesso restrito ao governo"}, status=403)
    if request.method != "POST":
        return JsonResponse({"erro": "use POST"}, status=405)

    try:
        dados = json.loads(request.body or "{}")
    except Exception:
        return JsonResponse({"erro": "json inválido"}, status=400)

    id_anonimo = (dados.get("registro_id") or "").strip()
    if not id_anonimo:
        return JsonResponse({"erro": "informe registro_id"}, status=400)

    confirmada = (dados.get("doenca_confirmada") or "").strip()
    from .classificador_doencas import DOENCAS_BRASIL
    # Lista fechada, pela mesma razão que vale para o LLM: nome livre não casa
    # com o catálogo e a calibração descartaria a linha em silêncio.
    # "" é válido e significa desfazer uma confirmação anterior.
    if confirmada and confirmada not in DOENCAS_BRASIL:
        return JsonResponse({
            "erro": "doença fora do catálogo",
            "aceitas": sorted(DOENCAS_BRASIL),
        }, status=400)

    # id_anonimo é UUID: valor malformado faz o ORM levantar ValidationError e
    # a rota devolver 500. Entrada de usuário não pode derrubar o endpoint —
    # id inválido é "não encontrado", não erro de servidor.
    import uuid as _uuid
    try:
        _uuid.UUID(id_anonimo)
    except (ValueError, AttributeError, TypeError):
        return JsonResponse({"erro": "registro não encontrado"}, status=404)

    registro = RegistroSintoma.objects.filter(
        id_anonimo=id_anonimo, empresa=empresa
    ).first()
    if not registro:
        return JsonResponse({"erro": "registro não encontrado"}, status=404)

    # update() direto: não dispara save() nem recalcula classificação. O
    # desfecho é verdade de fora; ele não deve reescrever o que o motor disse,
    # senão a comparação entre os dois perde o sentido.
    RegistroSintoma.objects.filter(pk=registro.pk).update(
        doenca_confirmada=confirmada or None
    )

    return JsonResponse({
        "status": "ok",
        "registro_id": id_anonimo,
        "doenca_confirmada": confirmada or None,
        # Devolve o que o motor e a IA tinham dito, para fechar o laço na tela.
        "motor_disse": registro.classificacao,
        "ia_disse": registro.hipotese_ia or None,
        "acertou": bool(confirmada and registro.classificacao
                        and confirmada.lower() in (registro.classificacao or "").lower()),
    })


def api_calibracao_classificador(request):
    """Relatório de acurácia a partir dos desfechos confirmados.

    Não altera peso nenhum automaticamente — a própria função deixa isso claro.
    Recalibrar motor clínico a partir de dado de campo é decisão humana.
    """
    empresa = _empresa_autenticada(request)
    if not empresa:
        return JsonResponse({"erro": "não autenticado"}, status=401)
    if empresa.tipo_conta != Empresa.TIPO_GOVERNO:
        return JsonResponse({"erro": "acesso restrito ao governo"}, status=403)

    from .classificador_doencas import calibrar_pesos_feedback
    qs = RegistroSintoma.objects.filter(empresa=empresa)
    return JsonResponse(calibrar_pesos_feedback(qs))
