import json
from datetime import date, timedelta

from django.db.models import Avg, Count, Q
from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from .models import (
    AfastamentoSST,
    ASOOcupacional,
    CheckinDiarioCorporativo,
    CheckinSemanalCorporativo,
    ColaboradorAliasCorporativo,
    ConteudoSSTPublicado,
    EmpresaSetor,
    PedidoApoioCorporativo,
    ProgramaCorporativo,
    RegistroConflitoCultural,
)
from .views_dashboard import _empresa_autenticada


# ─── pages ────────────────────────────────────────────────────────────────────

from .access_control import requer_permissao_modulo


@requer_permissao_modulo("sst.operacional")
def sst_saude_comunicacao_page(request):
    empresa = _empresa_autenticada(request)
    if not empresa:
        return __import__("django.shortcuts", fromlist=["redirect"]).redirect("/login-empresa/")
    setores = list(EmpresaSetor.objects.filter(empresa=empresa).values("id", "nome"))
    return render(request, "sst_saude_comunicacao.html", {
        "empresa_nome": empresa.nome,
        "setores_json": json.dumps(setores),
    })


# ─── wellness dashboard (SST gestor) ──────────────────────────────────────────

def api_wellness_resumo(request):
    empresa = _empresa_autenticada(request)
    if not empresa:
        return JsonResponse({"erro": "não autenticado"}, status=401)

    hoje = date.today()
    semana_ini = hoje - timedelta(days=6)

    checkins = CheckinDiarioCorporativo.objects.filter(
        empresa=empresa, data_referencia__gte=semana_ini
    )
    total = checkins.count()
    agg = checkins.aggregate(
        humor=Avg("humor"),
        energia=Avg("energia"),
        estresse=Avg("estresse"),
        fadiga=Avg("fadiga"),
        ansiedade=Avg("ansiedade"),
        dor_fisica=Avg("dor_fisica"),
    )

    apoios = PedidoApoioCorporativo.objects.filter(
        empresa=empresa,
        status__in=[PedidoApoioCorporativo.STATUS_NOVO, PedidoApoioCorporativo.STATUS_EM_ANALISE]
    ).count()

    conflitos = RegistroConflitoCultural.objects.filter(
        empresa=empresa,
        status__in=[RegistroConflitoCultural.STATUS_NOVO, RegistroConflitoCultural.STATUS_EM_ANALISE]
    ).count()

    burnout_alto = CheckinSemanalCorporativo.objects.filter(
        empresa=empresa, semana_referencia__gte=hoje - timedelta(days=7), risco_burnout__gte=4
    ).count()

    def _ravg(v):
        return round(v, 1) if v else None

    # Índice sintético (0-100): maiores humor/energia elevam, estresse/fadiga/ansiedade reduzem.
    if total:
        score_1a5 = (
            (agg.get("humor") or 0) * 0.30
            + (agg.get("energia") or 0) * 0.20
            + (6 - (agg.get("estresse") or 0)) * 0.20
            + (6 - (agg.get("fadiga") or 0)) * 0.15
            + (6 - (agg.get("ansiedade") or 0)) * 0.15
        )
        indice_bem_estar = int(round(max(0, min(100, (score_1a5 / 5.0) * 100))))
    else:
        indice_bem_estar = None

    ult_30 = hoje - timedelta(days=30)
    ult_90 = hoje - timedelta(days=90)

    consultas = ASOOcupacional.objects.filter(
        empresa=empresa, data_emissao__gte=ult_30
    ).count()
    retornos_previstos = AfastamentoSST.objects.filter(
        empresa=empresa,
        status__in=["ativo", "retorno_programado"],
        data_prevista_retorno__gte=hoje,
        data_prevista_retorno__lte=hoje + timedelta(days=14),
    ).count()
    afastamentos_periodo = AfastamentoSST.objects.filter(
        empresa=empresa, data_inicio__gte=ult_30
    ).count()
    total_func = max(1, ColaboradorAliasCorporativo.objects.filter(empresa=empresa, ativo=True).count())
    absenteismo = round((afastamentos_periodo / total_func) * 100, 1)
    encaminhamentos = PedidoApoioCorporativo.objects.filter(
        empresa=empresa, status=PedidoApoioCorporativo.STATUS_ENCAMINHADO
    ).count()

    # Dias perdidos REAIS: duração de cada afastamento pelas datas do próprio
    # registro (retorno real quando encerrado; senão a previsão; senão, para um
    # afastamento ativo sem previsão, conta até hoje). Antes isto era casos*2 —
    # um multiplicador inventado que aparecia na tela como métrica real.
    afastamentos_90 = AfastamentoSST.objects.filter(
        empresa=empresa, data_inicio__gte=ult_90
    ).only("motivo", "data_inicio", "data_prevista_retorno", "data_retorno_real")
    _agg_causas = {}  # motivo -> {"casos": n, "dias_perdidos": n}
    for af in afastamentos_90:
        fim = af.data_retorno_real or af.data_prevista_retorno or hoje
        dias = max(0, (fim - af.data_inicio).days)
        slot = _agg_causas.setdefault(af.motivo or "outro", {"casos": 0, "dias_perdidos": 0})
        slot["casos"] += 1
        slot["dias_perdidos"] += dias
    afastamentos_causas = [
        {
            "causa": dict(AfastamentoSST.MOTIVO).get(motivo, motivo),
            "cid": "",
            "dias_perdidos": dados["dias_perdidos"],
            "casos": dados["casos"],
        }
        for motivo, dados in sorted(
            _agg_causas.items(), key=lambda kv: kv[1]["casos"], reverse=True
        )[:6]
    ]

    programas_qs = ProgramaCorporativo.objects.filter(
        empresa=empresa,
        tipo__in=[ProgramaCorporativo.TIPO_FADIGA, ProgramaCorporativo.TIPO_PSICOSSOCIAL, ProgramaCorporativo.TIPO_ERGONOMIA],
    ).order_by("-atualizado_em")[:8]
    # Adesão/participantes reais exigiriam um model de inscrição ligado a
    # ProgramaCorporativo — que não existe (InscricaoPrograma liga a ProgramaSaude,
    # outro fluxo). Em vez de fabricar adesão por status (era 82/49/31 fixos, sem
    # relação com dado real), reporta honestamente indisponível — mesmo padrão de
    # NPS/cobertura_acs no restante do sistema (valor 0 + _fonte explícita).
    programas_saude = []
    for p in programas_qs:
        programas_saude.append({
            "nome": p.titulo,
            "status": p.status,
            "participantes": 0,
            "adesao": 0,
            "metricas_fonte": "indisponivel_sem_model_inscricao",
        })

    triagens_recentes = []
    for ch in checkins.select_related("setor", "alias").order_by("-criado_em")[:12]:
        pontuacao = (
            ch.humor + ch.energia + (6 - ch.estresse) + (6 - ch.fadiga) + (6 - ch.ansiedade)
        )
        if pontuacao <= 13:
            resultado = "critico"
        elif pontuacao <= 18:
            resultado = "atencao"
        else:
            resultado = "estavel"
        triagens_recentes.append({
            "funcionario": ch.alias.alias_publico if ch.apoio_solicitado else "Anônimo",
            "setor": ch.setor.nome if ch.setor else "",
            "data": ch.criado_em.isoformat() if ch.criado_em else None,
            "resultado": resultado,
            "pontuacao": pontuacao,
        })

    return JsonResponse({
        "total_checkins_7d": total,
        "indice_bem_estar": indice_bem_estar,
        "medias": {k: _ravg(v) for k, v in agg.items()},
        "apoios_pendentes": apoios,
        "conflitos_pendentes": conflitos,
        "burnout_alto_7d": burnout_alto,
        "resumo_periodo": {
            "consultas": consultas,
            "retornos": retornos_previstos,
            "absenteismo": absenteismo,
            "encaminhamentos": encaminhamentos,
        },
        "afastamentos_causas": afastamentos_causas,
        "programas_saude": programas_saude,
        "triagens_recentes": triagens_recentes,
    })


def api_wellness_por_setor(request):
    empresa = _empresa_autenticada(request)
    if not empresa:
        return JsonResponse({"erro": "não autenticado"}, status=401)

    hoje = date.today()
    semana_ini = hoje - timedelta(days=6)

    por_setor = (
        CheckinDiarioCorporativo.objects
        .filter(empresa=empresa, data_referencia__gte=semana_ini, setor__isnull=False)
        .values("setor__id", "setor__nome")
        .annotate(
            total=Count("id"),
            humor=Avg("humor"),
            energia=Avg("energia"),
            estresse=Avg("estresse"),
            fadiga=Avg("fadiga"),
            ansiedade=Avg("ansiedade"),
        )
        .order_by("setor__nome")
    )

    return JsonResponse({"setores": [
        {
            "id": s["setor__id"],
            "setor": s["setor__nome"],
            "nome": s["setor__nome"],
            "total": s["total"],
            "humor": round(s["humor"], 1) if s["humor"] else None,
            "energia": round(s["energia"], 1) if s["energia"] else None,
            "estresse": round(s["estresse"], 1) if s["estresse"] else None,
            "fadiga": round(s["fadiga"], 1) if s["fadiga"] else None,
            "ansiedade": round(s["ansiedade"], 1) if s["ansiedade"] else None,
            "indice": int(round(max(0, min(100, (
                ((s["humor"] or 0) * 0.30)
                + ((s["energia"] or 0) * 0.20)
                + ((6 - (s["estresse"] or 0)) * 0.20)
                + ((6 - (s["fadiga"] or 0)) * 0.15)
                + ((6 - (s["ansiedade"] or 0)) * 0.15)
            ) / 5 * 100)))),
        }
        for s in por_setor
    ]})


def api_wellness_alertas(request):
    empresa = _empresa_autenticada(request)
    if not empresa:
        return JsonResponse({"erro": "não autenticado"}, status=401)

    hoje = date.today()

    apoios = list(
        PedidoApoioCorporativo.objects
        .filter(
            empresa=empresa,
            status__in=[PedidoApoioCorporativo.STATUS_NOVO, PedidoApoioCorporativo.STATUS_EM_ANALISE]
        )
        .select_related("alias", "setor")
        .values("id", "alias__alias_publico", "setor__nome", "relato", "criado_em", "deseja_contato", "status")
        .order_by("-criado_em")[:20]
    )

    conflitos = list(
        RegistroConflitoCultural.objects
        .filter(
            empresa=empresa,
            status__in=[RegistroConflitoCultural.STATUS_NOVO, RegistroConflitoCultural.STATUS_EM_ANALISE]
        )
        .select_related("alias", "setor")
        .values("id", "tipo", "ambiente", "descricao", "anonimo", "setor__nome", "criado_em")
        .order_by("-criado_em")[:20]
    )

    burnout = list(
        CheckinSemanalCorporativo.objects
        .filter(empresa=empresa, semana_referencia__gte=hoje - timedelta(days=14), risco_burnout__gte=4)
        .select_related("alias", "setor")
        .values("id", "alias__alias_publico", "setor__nome", "risco_burnout", "semana_referencia")
        .order_by("-semana_referencia")[:20]
    )

    return JsonResponse({
        "apoios": [
            {
                **{
                    **a,
                    "alias__nome": a.get("alias__alias_publico"),
                },
                "criado_em": a["criado_em"].strftime("%d/%m/%Y %H:%M") if a["criado_em"] else None,
            }
            for a in apoios
        ],
        "conflitos": [
            {
                **c,
                "criado_em": c["criado_em"].strftime("%d/%m/%Y %H:%M") if c["criado_em"] else None,
            }
            for c in conflitos
        ],
        "burnout": [
            {
                "id": b["id"],
                "alias__nome": b.get("alias__alias_publico"),
                "setor__nome": b.get("setor__nome"),
                "risco_burnout": b["risco_burnout"],
                "semana_referencia": b["semana_referencia"].strftime("%d/%m/%Y") if b["semana_referencia"] else None,
            }
            for b in burnout
        ],
        "burnout_alto": len(burnout),
    })


# ─── conteúdo SST ─────────────────────────────────────────────────────────────

@require_http_methods(["GET"])
def api_conteudos_listar(request):
    empresa = _empresa_autenticada(request)
    if not empresa:
        return JsonResponse({"erro": "não autenticado"}, status=401)

    tipo = request.GET.get("tipo")
    ambiente = request.GET.get("ambiente")
    qs = ConteudoSSTPublicado.objects.filter(empresa=empresa, ativo=True)
    if tipo:
        qs = qs.filter(tipo=tipo)
    if ambiente and ambiente != "ambos":
        qs = qs.filter(Q(ambiente=ambiente) | Q(ambiente="ambos"))

    items = list(qs.values(
        "id", "titulo", "tipo", "descricao", "url_conteudo",
        "setor_alvo__nome", "ambiente", "publicado_por", "visualizacoes", "publicado_em"
    )[:50])
    for i in items:
        i["publicado_em"] = i["publicado_em"].strftime("%d/%m/%Y") if i["publicado_em"] else None

    return JsonResponse({"conteudos": items})


@require_http_methods(["POST"])
def api_conteudos_criar(request):
    empresa = _empresa_autenticada(request)
    if not empresa:
        return JsonResponse({"erro": "não autenticado"}, status=401)

    try:
        d = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"erro": "JSON inválido"}, status=400)

    setor = None
    if d.get("setor_id"):
        setor = EmpresaSetor.objects.filter(empresa=empresa, id=d["setor_id"]).first()

    c = ConteudoSSTPublicado.objects.create(
        empresa=empresa,
        titulo=d.get("titulo", "").strip()[:200],
        tipo=d.get("tipo", ConteudoSSTPublicado.TIPO_COMUNICADO),
        descricao=d.get("descricao", "").strip(),
        url_conteudo=d.get("url_conteudo", "").strip(),
        setor_alvo=setor,
        ambiente=d.get("ambiente", ConteudoSSTPublicado.AMBIENTE_AMBOS),
        publicado_por=d.get("publicado_por", "Gestor SST"),
    )
    return JsonResponse({"id": c.id, "titulo": c.titulo}, status=201)


@require_http_methods(["POST"])
def api_conteudos_remover(request, conteudo_id):
    empresa = _empresa_autenticada(request)
    if not empresa:
        return JsonResponse({"erro": "não autenticado"}, status=401)

    c = ConteudoSSTPublicado.objects.filter(empresa=empresa, id=conteudo_id).first()
    if not c:
        return JsonResponse({"erro": "não encontrado"}, status=404)
    c.ativo = False
    c.save(update_fields=["ativo"])
    return JsonResponse({"ok": True})


# ─── conflitos culturais ───────────────────────────────────────────────────────

@require_http_methods(["GET"])
def api_conflitos_listar(request):
    empresa = _empresa_autenticada(request)
    if not empresa:
        return JsonResponse({"erro": "não autenticado"}, status=401)

    status = request.GET.get("status")
    qs = RegistroConflitoCultural.objects.filter(empresa=empresa)
    if status:
        qs = qs.filter(status=status)

    items = list(qs.select_related("alias", "setor").values(
        "id", "tipo", "ambiente", "descricao", "paises_envolvidos",
        "anonimo", "alias__alias_publico", "setor__nome", "status", "observacao_gestor", "criado_em"
    )[:50])
    for i in items:
        i["alias__nome"] = i.pop("alias__alias_publico", "")
        if i["anonimo"]:
            i["alias__nome"] = "Anônimo"
        i["criado_em"] = i["criado_em"].strftime("%d/%m/%Y %H:%M") if i["criado_em"] else None

    return JsonResponse({"conflitos": items})


@require_http_methods(["POST"])
def api_conflito_atualizar(request, conflito_id):
    empresa = _empresa_autenticada(request)
    if not empresa:
        return JsonResponse({"erro": "não autenticado"}, status=401)

    c = RegistroConflitoCultural.objects.filter(empresa=empresa, id=conflito_id).first()
    if not c:
        return JsonResponse({"erro": "não encontrado"}, status=404)

    try:
        d = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"erro": "JSON inválido"}, status=400)

    if "status" in d:
        c.status = d["status"]
    if "observacao_gestor" in d:
        c.observacao_gestor = d["observacao_gestor"][:280]
    c.save(update_fields=["status", "observacao_gestor", "atualizado_em"])
    return JsonResponse({"ok": True})


@require_http_methods(["POST"])
def api_conflito_registrar(request):
    empresa = _empresa_autenticada(request)
    if not empresa:
        return JsonResponse({"erro": "não autenticado"}, status=401)

    alias = (
        ColaboradorAliasCorporativo.objects
        .filter(empresa=empresa, ativo=True)
        .select_related("setor")
        .order_by("-atualizado_em")
        .first()
    )
    if not alias:
        return JsonResponse({"erro": "cadastre ao menos um colaborador no app para registrar conflito"}, status=400)

    try:
        d = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"erro": "JSON inválido"}, status=400)

    tipo = (d.get("tipo") or RegistroConflitoCultural.TIPO_OUTRO).strip().lower()
    tipo_map = {
        "legal": RegistroConflitoCultural.TIPO_COMPORTAMENTO,
        "cultural": RegistroConflitoCultural.TIPO_COMUNICACAO,
        "operacional": RegistroConflitoCultural.TIPO_COMPORTAMENTO,
        "saude": RegistroConflitoCultural.TIPO_COMPORTAMENTO,
    }
    if tipo in tipo_map:
        tipo = tipo_map[tipo]
    tipos_validos = {k for k, _v in RegistroConflitoCultural.TIPO_CHOICES}
    if tipo not in tipos_validos:
        tipo = RegistroConflitoCultural.TIPO_OUTRO

    c = RegistroConflitoCultural.objects.create(
        empresa=empresa,
        alias=alias,
        setor=alias.setor,
        tipo=tipo,
        ambiente=d.get("ambiente", RegistroConflitoCultural.AMBIENTE_ONSHORE),
        descricao=((d.get("titulo") or "") + " " + (d.get("descricao") or "")).strip()[:500],
        paises_envolvidos=d.get("paises_envolvidos", "").strip()[:200],
        anonimo=False,
    )
    return JsonResponse({"id": c.id, "ok": True}, status=201)


# ─── colaborador: identificação ───────────────────────────────────────────────

def _colaborador(request, codigo):
    """(empresa, alias) a partir do código do URL: o do colaborador ou o da empresa."""
    from .views_comunicacao import _resolve_alias
    from .views_corporativo import alias_do_navegador
    alias = _resolve_alias(codigo)
    if alias:
        return alias.empresa, alias
    return alias_do_navegador(request, codigo)


def _nota_1_a_5(valor, padrao=3):
    try:
        return max(1, min(5, int(valor)))
    except (TypeError, ValueError):
        return padrao


# ─── colaborador: conteúdo (leitura no app) ───────────────────────────────────

def api_colab_conteudos(request, codigo):
    empresa, _alias = _colaborador(request, codigo)
    if not empresa:
        return JsonResponse({"erro": "não encontrado"}, status=404)

    tipo = request.GET.get("tipo")
    ambiente = request.GET.get("ambiente")
    qs = ConteudoSSTPublicado.objects.filter(empresa=empresa, ativo=True)
    if tipo:
        qs = qs.filter(tipo=tipo)
    if ambiente and ambiente != "ambos":
        qs = qs.filter(Q(ambiente=ambiente) | Q(ambiente="ambos"))

    items = list(qs.values(
        "id", "titulo", "tipo", "descricao", "url_conteudo",
        "ambiente", "publicado_por", "publicado_em"
    )[:30])
    for i in items:
        i["publicado_em"] = i["publicado_em"].strftime("%d/%m/%Y") if i["publicado_em"] else None

    return JsonResponse({"conteudos": items})


# ─── colaborador: conflito cultural (envio no app) ────────────────────────────

@csrf_exempt  # rota pública por código, sem sessão
@require_http_methods(["POST"])
def api_colab_conflito_registrar(request, codigo):
    _empresa, alias = _colaborador(request, codigo)
    if not alias:
        return JsonResponse({"erro": "não encontrado"}, status=404)

    try:
        d = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"erro": "JSON inválido"}, status=400)

    c = RegistroConflitoCultural.objects.create(
        empresa=alias.empresa,
        alias=alias,
        setor=alias.setor,
        tipo=d.get("tipo", RegistroConflitoCultural.TIPO_OUTRO),
        ambiente=d.get("ambiente", RegistroConflitoCultural.AMBIENTE_ONSHORE),
        descricao=d.get("descricao", "").strip()[:500],
        paises_envolvidos=d.get("paises_envolvidos", "").strip()[:200],
        anonimo=d.get("anonimo", True),
    )
    return JsonResponse({"id": c.id, "ok": True}, status=201)


# ─── colaborador: checkin diário (usado pelo app) ─────────────────────────────

@csrf_exempt  # rota pública por código, sem sessão
@require_http_methods(["POST"])
def api_colab_checkin_diario(request, codigo):
    _empresa, alias = _colaborador(request, codigo)
    if not alias:
        return JsonResponse({"erro": "não encontrado"}, status=404)

    try:
        d = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"erro": "JSON inválido"}, status=400)

    hoje = date.today()
    # O app envia o check-in em partes no mesmo dia (humor em uma aba, sintomas em
    # outra): só grava o que veio, para uma parte não apagar a outra.
    defaults = {}
    for campo in ("humor", "energia", "estresse", "sono", "dor_fisica", "fadiga",
                  "ansiedade", "tristeza", "irritabilidade"):
        if campo in d:
            defaults[campo] = _nota_1_a_5(d[campo])
    for campo in ("sintomas_respiratorios", "dor_corporal", "dor_cabeca", "febre", "apoio_solicitado"):
        if campo in d:
            defaults[campo] = bool(d[campo])
    observacao = str(d.get("observacao") or "").strip()[:280]
    if observacao:
        defaults["observacao"] = observacao

    obj, created = CheckinDiarioCorporativo.objects.update_or_create(
        empresa=alias.empresa,
        alias=alias,
        data_referencia=hoje,
        defaults={**defaults, "setor": alias.setor, "unidade": alias.unidade if hasattr(alias, "unidade") else None},
    )

    if defaults.get("apoio_solicitado"):
        PedidoApoioCorporativo.objects.get_or_create(
            empresa=alias.empresa,
            alias=alias,
            status=PedidoApoioCorporativo.STATUS_NOVO,
            defaults={"setor": alias.setor, "relato": observacao},
        )

    return JsonResponse({"ok": True, "criado": created}, status=201 if created else 200)


@csrf_exempt  # rota pública por código, sem sessão
@require_http_methods(["POST"])
def api_colab_checkin_semanal(request, codigo):
    _empresa, alias = _colaborador(request, codigo)
    if not alias:
        return JsonResponse({"erro": "não encontrado"}, status=404)

    try:
        d = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"erro": "JSON inválido"}, status=400)

    hoje = date.today()
    ini_semana = hoje - timedelta(days=hoje.weekday())

    defaults = {
        "carga_emocional": _nota_1_a_5(d.get("carga_emocional"), 3),
        "seguranca_psicologica": _nota_1_a_5(d.get("seguranca_psicologica"), 3),
        "apoio_percebido": _nota_1_a_5(d.get("apoio_percebido"), 3),
        "pressao_trabalho": _nota_1_a_5(d.get("pressao_trabalho"), 3),
        "bem_estar_geral": _nota_1_a_5(d.get("bem_estar_geral"), 3),
        "risco_burnout": _nota_1_a_5(d.get("risco_burnout"), 1),
        "observacao": d.get("observacao", "").strip()[:280],
        "setor": alias.setor,
    }

    obj, created = CheckinSemanalCorporativo.objects.update_or_create(
        empresa=alias.empresa,
        alias=alias,
        semana_referencia=ini_semana,
        defaults=defaults,
    )
    return JsonResponse({"ok": True, "criado": created}, status=201 if created else 200)


@csrf_exempt  # rota pública por código, sem sessão
@require_http_methods(["POST"])
def api_colab_apoio(request, codigo):
    """Pedido de apoio enviado pelo app web do colaborador."""
    _empresa, alias = _colaborador(request, codigo)
    if not alias:
        return JsonResponse({"erro": "não encontrado"}, status=404)
    try:
        d = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"erro": "JSON inválido"}, status=400)
    pedido = PedidoApoioCorporativo.objects.create(
        empresa=alias.empresa,
        alias=alias,
        unidade=alias.unidade,
        setor=alias.setor,
        turno=alias.turno,
        deseja_contato=bool(d.get("deseja_contato")),
        canal_preferido=str(d.get("canal_preferido") or "").strip()[:80],
        relato=str(d.get("relato") or "").strip()[:280],
    )
    return JsonResponse({"id": pedido.id, "ok": True}, status=201)
