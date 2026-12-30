import json
import jwt
import logging
import re
import sys
import time
from datetime import timedelta
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import DataError
from django.http import JsonResponse
from django.shortcuts import redirect
from django.conf import settings
from django.utils import timezone
from .models import Empresa, EmpresaUsuario, DonoSaaS, DispositivoAutorizado
from .services.corpo_json import CorpoInvalido

logger = logging.getLogger(__name__)
SESSION_IDLE_TIMEOUT = timedelta(minutes=15) if settings.DEBUG else timedelta(hours=8)


def _rls_set_empresa(empresa_id: int) -> None:
    """
    Ativa o tenant boundary RLS para esta requisição.

    Usa is_local=False (SET SESSION) — necessário com psycopg3, cujo modo
    "autobegin" não garante persistência de SET LOCAL entre cursors dentro
    do mesmo atomic(). Deve ser chamado antes de qualquer query de banco
    que toque tabelas protegidas por RLS.

    Em SQLite (dev local) retorna silenciosamente sem erro.
    """
    from django.db import connection
    if connection.vendor != "postgresql":
        return
    # Marca antes de executar: _rls_limpar() confia nesta marca para saber se a
    # conexão pode estar carregando um tenant. Este é o único lugar que grava o valor.
    connection._rls_tenant = empresa_id
    try:
        with connection.cursor() as cur:
            cur.execute(
                "SELECT set_config('app.empresa_id', %s, false)",
                [str(empresa_id)],
            )
    except Exception as exc:
        # Loga mas não quebra a requisição — o RLS do banco ainda protege
        logger.error(
            "RLS set_empresa falhou empresa_id=%s tipo=%s: %s",
            empresa_id, type(exc).__name__, exc,
        )


def _rls_limpar() -> None:
    """
    Zera o tenant RLS no início de cada requisição.

    O valor é de sessão e a conexão é reaproveitada (conn_max_age), então sem
    isto uma requisição que não define tenant herdaria o da requisição anterior
    nessa mesma conexão — enxergando dados de outro cliente.
    """
    from django.db import connection
    if connection.vendor != "postgresql":
        return
    if getattr(connection, "_rls_tenant", None) is None and not getattr(connection, "_rls_bypass", False):
        return
    try:
        with connection.cursor() as cur:
            cur.execute(
                "SELECT set_config('app.empresa_id', '', false), set_config('app.rls_bypass', '', false)"
            )
        connection._rls_tenant = None
        connection._rls_bypass = False
    except Exception as exc:
        # Falhar aqui deixaria o tenant/bypass anterior ativo: derruba a conexão
        # para que a próxima query abra uma nova, sem valor herdado.
        logger.error("RLS limpar falhou tipo=%s: %s", type(exc).__name__, exc)
        connection.close()
        connection._rls_tenant = None
        connection._rls_bypass = False


def _rls_liberar_dono() -> None:
    """
    Libera o RLS para a requisição do dono da plataforma (console operacional),
    que por função lê e grava dados de todos os clientes. A policy tenant_isolation
    aceita app.rls_bypass = 'dono' (ver aplicar_rls_cobertura). Só chamar depois
    de validar o owner_token; _rls_limpar() desfaz na próxima requisição.
    """
    from django.db import connection
    if connection.vendor != "postgresql":
        return
    connection._rls_bypass = True
    try:
        with connection.cursor() as cur:
            cur.execute("SELECT set_config('app.rls_bypass', 'dono', false)")
    except Exception as exc:
        logger.error("RLS liberar dono falhou tipo=%s: %s", type(exc).__name__, exc)
SESSION_TOUCH_INTERVAL = timedelta(minutes=1)
COOKIE_MAX_AGE = 7 * 24 * 60 * 60

# Rate limiting: max tentativas de login por IP
_LOGIN_MAX_ATTEMPTS = 10
_LOGIN_WINDOW_SECONDS = 300  # 5 minutos


def _sessao_expirada(principal):
    if not principal.sessao_ativa_em:
        return False
    return timezone.now() - principal.sessao_ativa_em > SESSION_IDLE_TIMEOUT


def _encerrar_sessao_principal(principal):
    update_fields = ["sessao_ativa_chave", "sessao_ativa_em"]
    principal.sessao_ativa_chave = None
    principal.sessao_ativa_em = None
    if hasattr(principal, "sessao_ativa_device_id"):
        principal.sessao_ativa_device_id = None
        update_fields.append("sessao_ativa_device_id")
    principal.save(update_fields=update_fields)


def _touch_sessao_principal(principal):
    if not principal.sessao_ativa_em or timezone.now() - principal.sessao_ativa_em >= SESSION_TOUCH_INTERVAL:
        principal.sessao_ativa_em = timezone.now()
        principal.save(update_fields=["sessao_ativa_em"])


def _touch_dispositivo_empresa(empresa, device_id):
    if not device_id:
        return True
    dispositivo = DispositivoAutorizado.objects.filter(
        empresa=empresa, device_id=device_id, ativo=True,
    ).first()
    if not dispositivo:
        return False
    if timezone.now() - dispositivo.ultimo_acesso >= SESSION_TOUCH_INTERVAL:
        dispositivo.save(update_fields=["ultimo_acesso"])
    return True


def _client_ip(request):
    """IP do cliente, ou "" quando não dá para saber. Atrás de proxy por socket Unix
    o REMOTE_ADDR vem vazio; a borda do Cloudflare informa o IP real."""
    cf_ip = (request.META.get("HTTP_CF_CONNECTING_IP") or "").strip()
    if cf_ip:
        return cf_ip
    remote_ip = request.META.get("REMOTE_ADDR") or ""
    if not getattr(settings, "TRUST_X_FORWARDED_FOR", False):
        return remote_ip
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR")
    if forwarded:
        return forwarded.split(",")[0].strip() or remote_ip
    return remote_ip


def _login_identifier(request):
    payload = {}
    try:
        if request.content_type and "application/json" in request.content_type:
            bruto = request.body.decode("utf-8") if isinstance(request.body, (bytes, bytearray)) else (request.body or "")
            payload = json.loads(bruto or "{}")
        else:
            payload = request.POST
    except Exception:
        payload = {}

    email = str(payload.get("email") or "").strip().lower()
    if email:
        return f"email:{email}"
    cpf = "".join(ch for ch in str(payload.get("cpf") or "") if ch.isdigit())
    if cpf:
        return f"cpf:{cpf}"
    return ""


def _rate_limit_keys(request):
    # Sem IP não há chave de IP: uma chave vazia seria a mesma para todos os clientes,
    # e dez erros de uma pessoa bloqueariam o login de todas.
    ip = _client_ip(request)
    keys = [f"login_attempts:ip:{ip}"] if ip else []
    identifier = _login_identifier(request)
    if identifier:
        keys.append(f"login_attempts:principal:{identifier}")
    return keys


def _rate_limit_login(request, so_conta=False):
    """True se passou do limite. so_conta ignora o IP: muitos trabalhadores entram
    pelo mesmo Wi-Fi da empresa, e o limite por IP travaria o login de todos."""
    from django.conf import settings
    if getattr(settings, "DJANGO_ENV", "") == "test" or "test" in sys.argv:
        return False
    now_ts = time.time()
    windows = {}
    for cache_key in _rate_limit_keys(request):
        if so_conta and cache_key.startswith("login_attempts:ip:"):
            continue
        attempts = cache.get(cache_key, [])
        attempts = [t for t in attempts if now_ts - t < _LOGIN_WINDOW_SECONDS]
        if len(attempts) >= _LOGIN_MAX_ATTEMPTS:
            return True
        windows[cache_key] = attempts
    for cache_key, attempts in windows.items():
        attempts.append(now_ts)
        cache.set(cache_key, attempts, _LOGIN_WINDOW_SECONDS)
    return False


def clear_login_rate_limit(request):
    """Limpa o histórico de tentativas após um login bem-sucedido."""
    from django.conf import settings
    if getattr(settings, "DJANGO_ENV", "") == "test" or "test" in sys.argv:
        return
    for cache_key in _rate_limit_keys(request):
        cache.delete(cache_key)


def _plano_expirado(empresa):
    if empresa.data_expiracao and empresa.data_expiracao < timezone.now():
        if empresa.ativo:
            empresa.ativo = False
            empresa.save(update_fields=["ativo"])
        return True
    return False


_ROTA_CONFIRMAR_EPI = re.compile(r"^/api/sst/biometria/entregas/\d+/confirmar/?$")


def _corpo_json_invalido(request):
    """True se o cliente mandou JSON quebrado ou uma lista onde se espera um objeto."""
    if "application/json" not in (request.content_type or ""):
        return False
    try:
        return bool(request.body) and not isinstance(json.loads(request.body), dict)
    except ValueError:
        return True
    except Exception:  # corpo já consumido pela view
        return False


class EmpresaMiddleware:

    def __init__(self, get_response):
        self.get_response = get_response

    def process_exception(self, request, exception):
        """Dado inválido enviado pelo cliente é 400, não erro interno."""
        if not request.path.startswith("/api/"):
            return None
        if isinstance(exception, CorpoInvalido):
            return JsonResponse({"erro": exception.mensagem}, status=400)
        if isinstance(exception, (ValueError, AttributeError, TypeError, KeyError)) and _corpo_json_invalido(request):
            return JsonResponse({"erro": "O corpo da requisição não é um objeto JSON válido."}, status=400)
        # Filtro de URL que não vira número (?ano=abc): a mensagem do erro cita o próprio valor.
        if isinstance(exception, ValueError) and any(v and repr(v) in str(exception) for v in request.GET.values()):
            return JsonResponse({"erro": "Há um filtro com valor inválido."}, status=400)
        if isinstance(exception, (ValidationError, DataError)):
            logger.warning("Dado inválido em %s: %s", request.path, type(exception).__name__)
            return JsonResponse({"erro": "Há um campo com valor inválido (data, número ou texto longo demais)."}, status=400)
        return None

    def __call__(self, request):
        _rls_limpar()
        rotas_livres_exatas = {
            "/",
            "/healthz",   # liveness p/ balanceador — sem login, sem tenant
            "/readyz",    # readiness (DB+cache) p/ monitoramento — sem login
            "/login-empresa/",
            "/login-governo/",
            "/operacao-central/",
            "/contrato-governo/",
            "/pagamento/",
            "/sucesso/",
            "/erro/",
            "/pendente/",
            "/api/platform/status",
            # Logins públicos por caminho exato: um prefixo "/api/login" liberaria também
            # /api/login-modulo, que exige a sessão já aberta (request.empresa).
            "/api/login",
            "/api/login-empresa",
            "/api/login-empresa-api",
            "/api/login-governo",
            "/api/epidemiologia",   # panorama agregado público (DATASUS/SINAN) — consumido cross-segmento; sem dado de tenant. Match exato: /briefing e /projecao-ml seguem protegidos.
            "/api/epidemiologia/dispersao",  # projeção de dispersão (SEIR + mobilidade) — mesmo caráter agregado/público do panorama; sem dado de tenant. Consumida pela sala de situação (Governo) e pelo mapa público.
            "/logout/",
            "/logout-governo/",
            "/logout-operacao/",
            "/cadastro/",
            "/apresentacao/",
            "/riw2026/",
            "/riw2026/sw.js",
            "/privacidade/",
            "/privacidade",        # sem barra — APPEND_SLASH do Django redireciona para /privacidade/
            "/termos/",
            "/termos",
            "/seguranca-lgpd/",
            "/seguranca-lgpd",
            "/metodologia/",
            "/metodologia",
            "/suporte/",
            "/suporte",
            "/sla/",
            "/sla",
            "/status/",
            "/solicitar-reset-senha/",
            "/reset-senha-sucesso/",
            "/verificar-email/",
        }
        rotas_livres_prefixo = (
            "/api/epidemiologia/simulacao/",  # simulação nacional do estande/demo — token fixo no URL (Http404 se inválido); payload isolado "demo": true
            "/clinica/resultado/",  # clínica externa preenche o laudo — token assinado no URL, sem login
            "/api/colab/",          # app web do colaborador — código no URL, sem login
            "/clinica/aceitar/",  # convite publico de vinculo clinica-empresa (sem login pra visualizar)
            "/redefinir-senha/",
            "/api/funcionario/",   # portal do trabalhador — auth própria via Bearer
            "/api/funcionario",
            "/paciente/",          # Portal do Paciente hospitalar — página pública (auth via Bearer no fetch)
            "/api/paciente/",      # Portal do Paciente — APIs com auth própria via Bearer (só Hospital)
            "/exame-compartilhado/",  # exame compartilhado pelo paciente via link assinado (sem login)
            "/api/sst/psicossocial/responder/",  # resposta pública do colaborador (token no URL)
            "/portal-sec/",        # Portal do Cliente SEC — página pública da consultoria (token no URL)
            "/api/portal-sec/",    # Portal do Cliente SEC — APIs públicas via token
            "/api/integracao-sst/",  # API de integração ERP/RH/Folha — auth própria via token no header
            "/api/governo/acs/ingestao/",  # coletor PEC do município — auth própria via ApiKey no header
            "/cipa/votar/",        # Votação CIPA — página pública do eleitor (token no URL)
            "/api/cipa/votar/",    # Votação CIPA — API pública do voto secreto (token no URL)
            "/os/ciencia/",        # Ordem de Serviço — página pública de ciência do trabalhador (token)
            "/api/os/ciencia/",    # Ordem de Serviço — API pública de ciência (token no URL)
            "/api/operacao-central/login",
            "/api/registrar_empresa",
            "/api/email/",
            "/api/corporativo/",
            "/api/corporativo/mobile/",
            "/api/colaborador-mobile/",
            "/api/public/",
            "/teleconsulta/paciente/",   # sala pública do paciente — acesso via token único
            "/api/teleconsulta/paciente/",  # APIs da sala do paciente (TCLE, status, token Jitsi)
            "/assinatura/sst/",    # página pública de assinatura SST (link por e-mail)
            "/validar-assinatura/", # página pública de validação de assinatura SST
            "/sst/aso/portal/",    # portal público de visualização de ASO (LGPD — link por e-mail)
            "/plano-saude/portal-rh/",        # Portal RH B2B — página pública via token (sem login)
            "/api/plano-saude/rh/portal/",    # Portal RH B2B — APIs públicas via token (dados/solicitar)
            "/portal-prestador/",             # Portal do Prestador — página + APIs públicas via token (envio de lote, glosa, recurso)
            "/plano-saude/acesso/",           # Portal do Beneficiário por rosto — página pública via token da operadora
            "/api/plano-saude/acesso/",       # Portal do Beneficiário por rosto — APIs públicas via token (login/enrolar)
            "/api/gestao/integracoes/webhook/",  # webhook de sistemas de RH (auth própria via HMAC)
            "/api/farmacia/ifood/webhook/",      # webhook do iFood (auth própria via assinatura por farmácia)
            "/api/comercial/webhook/",           # webhooks do Brevo (eventos + inbound) — auth própria via secret
            "/api/comercial/social/imagem/",     # imagens de post — a Meta busca sem cookie/token nosso
            "/api/comercial/descadastro/",       # descadastro de 1 clique (List-Unsubscribe) — auth própria via token
            "/api/v1/dados",        # dados via API Key (BI/ERP externo)
            "/api/v1/plano-saude/dados",  # dados via API Key (Plano de Saúde — Enterprise)
            "/api/planos-publicos",
            "/api/status-pagamento",
            "/api/webhook",
            "/colaborador/c/",
            "/mobile/c/",
            "/colaborador-mobile/c/",
            "/static/",
            "/media/",
            "/curso-interno/",       # acesso do funcionário ao curso interno via token — sem login
            "/certificado/verificar/",  # verificação pública do certificado via QR code
            "/materiais/",           # portfólio e catálogo comercial (SST/Farmácia) linkado nos emails de prospecção
        )

        # Rate limiting apenas nas rotas de login
        rotas_login = (
            "/api/login",
            "/api/login-empresa",
            "/api/login-empresa-api",
            "/api/login-governo",
            "/api/operacao-central/login",
            "/solicitar-reset-senha/",
            "/api/funcionario/buscar-cpf",
            "/api/paciente/acessar",
        )
        rotas_login_por_conta = ("/api/funcionario/login", "/api/paciente/login")
        por_conta = request.path.startswith(rotas_login_por_conta)
        if por_conta or any(request.path.startswith(r) for r in rotas_login):
            if _rate_limit_login(request, so_conta=por_conta):
                return JsonResponse({
                    "status": "erro",
                    "mensagem": "Muitas tentativas de acesso. Aguarde alguns minutos.",
                    "codigo": "rate_limit",
                }, status=429)

        # /api/corporativo/ mistura rotas do colaborador (código no URL) com rotas do
        # painel da empresa. As do painel seguem para a autenticação normal: sem ela,
        # request.empresa não existe e a view recusa até quem está logado.
        rotas_painel_corporativo = (
            "/api/corporativo/cargos",
            "/api/corporativo/funcoes-criticas",
            "/api/corporativo/equipamentos",
            "/api/corporativo/trilhas",
            "/api/corporativo/evidencias",
            "/api/corporativo/prontidao",
            "/api/corporativo/rh/",
        )

        if request.path in rotas_livres_exatas:
            return self.get_response(request)

        if not request.path.startswith(rotas_painel_corporativo):
            for rota in rotas_livres_prefixo:
                if request.path.startswith(rota):
                    return self.get_response(request)

        # App do trabalhador confirmando o recebimento do próprio EPI: a rota fica em
        # /api/sst/, mas quem chama é o trabalhador, com o token dele. Só esta rota
        # aceita esse token; a view limita a entrega ao próprio trabalhador.
        if _ROTA_CONFIRMAR_EPI.match(request.path):
            from .views_funcionario_portal import _autenticar_funcionario
            func = _autenticar_funcionario(request)
            if func and func.empresa.ativo:
                request.empresa = func.empresa
                request.funcionario_app = func
                return self.get_response(request)

        # ── VITA OS: pareamento de dispositivo (kiosk) ───────────────────────
        # Rotas de totem/triagem podem autenticar por TOKEN DE DISPOSITIVO
        # (tablet fixo na recepção/PS), sem exigir login de operador. O token
        # identifica o hospital e é escopo-limitado a estas rotas (LGPD).
        # À prova de falha: token ausente/inválido → cai no fluxo normal abaixo.
        _totem_paths = ("/hospital/totem/", "/hospital/ps/", "/hospital/estacao-exame/",
                        "/api/hospital/totem/", "/api/hospital/ps/",
                        "/api/hospital/estacao/", "/api/hospital/exames/")
        # A gestão de dispositivos NUNCA é acessível por token de kiosk
        # (evita escalonamento: um totem não pode criar/revogar dispositivos).
        _totem_admin = "/api/hospital/totem/dispositivos"
        if (any(request.path.startswith(p) for p in _totem_paths)
                and not request.path.startswith(_totem_admin)):
            totem_tok = (request.GET.get("totem_token") or
                         request.COOKIES.get("totem_token") or
                         request.headers.get("X-Totem-Token") or "").strip()
            if totem_tok:
                try:
                    from .models import TotemDispositivo
                    from .services.rls import alias_sem_rls
                    # Ainda não há tenant: a busca do token precisa da conexão sem RLS.
                    disp = (TotemDispositivo.objects.using(alias_sem_rls())
                            .filter(token=totem_tok, ativo=True)
                            .select_related("empresa").first())
                    if disp and disp.empresa and disp.empresa.ativo:
                        _rls_set_empresa(disp.empresa_id)
                        request.empresa = disp.empresa
                        request.totem_dispositivo = disp
                        # último acesso (throttled: no máx. 1 write / 5 min)
                        _agora = timezone.now()
                        if (not disp.ultimo_acesso or
                                (_agora - disp.ultimo_acesso).total_seconds() > 300):
                            TotemDispositivo.objects.filter(pk=disp.pk).update(ultimo_acesso=_agora)
                        resp = self.get_response(request)
                        # Persiste o token como cookie httponly quando veio pela URL,
                        # pra que reloads e chamadas de API do kiosk continuem válidos.
                        if request.GET.get("totem_token"):
                            resp.set_cookie(
                                "totem_token", totem_tok,
                                httponly=True, samesite="Lax",
                                max_age=60 * 60 * 24 * 365,  # 1 ano
                                secure=not settings.DEBUG,
                            )
                        return resp
                except Exception:
                    pass  # qualquer problema → segue autenticação normal

        # Rotas que exigem owner_token incondicionalmente.
        strict_owner_paths = (
            "/console-operacional/",
            "/api/operacao/",
            "/api/operacao-central/",
            "/financeiro/",
            "/governanca/",
            "/gtm/",
            "/comercial/",       # agente comercial (dashboard) — ferramenta do operador
            "/api/comercial/",   # agente comercial (APIs) — webhooks já liberados acima
        )

        # Rotas de API acessadas tanto pelo dono (console) quanto por empresas (JWT).
        # Usa owner auth somente se owner_token estiver presente; senão cai no JWT empresarial.
        shared_owner_api_paths = (
            "/api/governanca/",
            "/api/financeiro/",
            "/api/gtm/",
        )

        owner_token = request.COOKIES.get("owner_token")
        is_strict = any(request.path.startswith(p) for p in strict_owner_paths)
        is_shared_with_token = owner_token and any(request.path.startswith(p) for p in shared_owner_api_paths)

        if is_strict or is_shared_with_token:
            if not owner_token:
                if request.path.startswith("/api/"):
                    return JsonResponse({"erro": "não autenticado"}, status=401)
                return redirect("/operacao-central/")

            try:
                owner_data = jwt.decode(owner_token, settings.JWT_SECRET_KEY, algorithms=["HS256"])
                dono = DonoSaaS.objects.get(id=owner_data["owner_id"], ativo=True)
                if not owner_data.get("session_key") or owner_data["session_key"] != dono.sessao_ativa_chave:
                    if request.path.startswith("/api/"):
                        return JsonResponse({"erro": "sessão operacional encerrada"}, status=401)
                    return redirect("/operacao-central/")
                if _sessao_expirada(dono):
                    _encerrar_sessao_principal(dono)
                    if request.path.startswith("/api/"):
                        return JsonResponse({"erro": "sessão operacional encerrada"}, status=401)
                    return redirect("/operacao-central/")
                _rls_liberar_dono()
                _touch_sessao_principal(dono)
                request.dono_saas = dono
                return self.get_response(request)
            except Exception:
                if request.path.startswith("/api/"):
                    return JsonResponse({"erro": "Token operacional inválido"}, status=401)
                return redirect("/operacao-central/")

        # 🔐 AUTENTICAÇÃO JWT
        auth = request.headers.get("Authorization")
        token = None
        token_from_tab = False

        tab_key = (request.GET.get("tab") or "").strip()
        if tab_key:
            cached_token = cache.get(f"tab_auth:{tab_key}")
            if cached_token:
                token = cached_token
                token_from_tab = True

        if not token and auth:
            auth_norm = auth.strip()
            if auth_norm:
                scheme, sep, credentials = auth_norm.partition(" ")
                if scheme.lower() == "bearer":
                    token = credentials.strip() if sep else ""
        elif not token:
            token = request.COOKIES.get("auth_token")

        if not token:
            if request.path.startswith("/api/"):
                return JsonResponse({"erro": "não autenticado"}, status=401)
            return redirect("/")

        try:
            data = jwt.decode(token, settings.JWT_SECRET_KEY, algorithms=["HS256"])
            # ── RLS: define tenant boundary antes de qualquer query de DB.
            # O JWT já contém empresa_id sem precisar de query.
            # SET SESSION garante persistência com psycopg3 (sem is_local).
            _rls_set_empresa(data["empresa_id"])

            empresa = Empresa.objects.get(id=data["empresa_id"])
            principal_kind = data.get("principal_kind")
            principal_id = data.get("principal_id")
            if principal_kind == "usuario_empresa":
                principal = EmpresaUsuario.objects.get(id=principal_id, empresa=empresa, ativo=True)
            else:
                principal = empresa

            # Só token de sessão da empresa entra aqui. Os tokens do trabalhador e do
            # paciente usam a mesma chave e trazem empresa_id, mas não session_key: sem
            # exigir valor, eles casariam com uma conta sem sessão aberta (None == None).
            if not data.get("session_key") or data["session_key"] != principal.sessao_ativa_chave:
                if request.path.startswith("/api/"):
                    return JsonResponse({"erro": "sessão encerrada ou substituída"}, status=401)
                login_target = "/login-governo/" if empresa.tipo_conta == Empresa.TIPO_GOVERNO else "/login-empresa/"
                return redirect(login_target)

            if _sessao_expirada(principal):
                _encerrar_sessao_principal(principal)
                if request.path.startswith("/api/"):
                    return JsonResponse({"erro": "sessão expirada"}, status=401)
                login_target = "/login-governo/" if empresa.tipo_conta == Empresa.TIPO_GOVERNO else "/login-empresa/"
                return redirect(login_target)

            if not _touch_dispositivo_empresa(empresa, data.get("device_id")):
                _encerrar_sessao_principal(principal)
                if request.path.startswith("/api/"):
                    return JsonResponse({"erro": "dispositivo revogado ou inválido"}, status=401)
                login_target = "/login-governo/" if empresa.tipo_conta == Empresa.TIPO_GOVERNO else "/login-empresa/"
                return redirect(login_target)

            _touch_sessao_principal(principal)
            request.empresa = empresa
            request.principal = principal

            if token_from_tab:
                request._tab_auth_token = token

        except Exception as e:
            logger.warning("Token invalido no middleware: %s", e)
            if request.path.startswith("/api/"):
                return JsonResponse({"erro": "Token inválido"}, status=401)
            if request.path.startswith("/dashboard-governo/") or request.path.startswith("/contrato-governo/"):
                return redirect("/login-governo/")
            return redirect("/login-empresa/")

        # Trial activation é permitido mesmo com empresa inativa
        if request.path == "/api/trial/ativar":
            return self.get_response(request)

        # Endpoints admin de manutenção: bypass de plano (auth por sessão)
        _ADMIN_BYPASS = {"/api/simular-focos", "/api/regeocodificar-focos", "/api/limpar-casos"}
        if request.path in _ADMIN_BYPASS:
            return self.get_response(request)

        # 💣 BLOQUEIO: plano vencido
        if _plano_expirado(empresa) or not empresa.ativo:
            if request.path.startswith("/api/"):
                redirect_target = "/contrato-governo/" if empresa.tipo_conta == Empresa.TIPO_GOVERNO else "/pagamento/"
                return JsonResponse({"erro": "plano não ativo", "redirect": redirect_target}, status=403)
            if empresa.tipo_conta == Empresa.TIPO_GOVERNO:
                return redirect("/contrato-governo/")
            from .services.dashboard_core import setor_conta
            setor_bloquio = setor_conta(empresa)
            pacote_bloqueio = getattr(empresa, "pacote_codigo", "") or ""
            return redirect(f"/pagamento/?setor={setor_bloquio}&pacote={pacote_bloqueio}")

        response = self.get_response(request)
        if getattr(request, "_tab_auth_token", None):
            response.set_cookie(
                "auth_token",
                request._tab_auth_token,
                httponly=True,
                samesite="Lax",
                max_age=COOKIE_MAX_AGE,
                secure=not settings.DEBUG,
            )
            response.set_cookie(
                "empresa_id",
                str(empresa.id),
                samesite="Lax",
                max_age=COOKIE_MAX_AGE,
                secure=not settings.DEBUG,
            )
            response.set_cookie(
                "tipo_conta",
                empresa.tipo_conta,
                samesite="Lax",
                max_age=COOKIE_MAX_AGE,
                secure=not settings.DEBUG,
            )
        return response


# ─────────────────────────────────────────────────────────────────────────────
# Fetch 401 interceptor — injeta script em toda resposta HTML para redirecionar
# ao login quando a sessão expirar (token JWT vencido).
# ─────────────────────────────────────────────────────────────────────────────

_FETCH_INTERCEPTOR = b"""
<script>
(function(){
  var _origFetch = window.fetch;
  window.fetch = function(url, opts){
    return _origFetch.apply(this, arguments).then(function(res){
      if(res.status === 401){
        // So derruba a sessao quando a requisicao REALMENTE portava um token
        // (Authorization: Bearer) - sessao valida que o servidor rejeitou
        // (expirada/revogada). 401 de chamada SEM credencial e widget publico/
        // opcional (ex.: panorama epidemiologico) e nao pode chutar a pagina
        // inteira pro login - era a causa do "carrega e cai".
        var sentAuth = false;
        try {
          var h = (opts && opts.headers) || (url && url.headers);
          if (h) {
            if (typeof h.get === 'function') { sentAuth = !!h.get('Authorization'); }
            else { sentAuth = !!(h['Authorization'] || h['authorization']); }
          }
        } catch(e) {}
        if (!sentAuth) { return res; }
        var p = window.location.pathname;
        var destino;
        // Console operacional (dono) tem login proprio - nunca enviar para login-empresa
        if (p.indexOf('/console-operacional') === 0 || p.indexOf('/financeiro') === 0 ||
            p.indexOf('/governanca') === 0 || p.indexOf('/gtm') === 0 || p.indexOf('/operacao-central') === 0) {
          destino = '/operacao-central/';
        } else {
          var tipo = document.cookie.match(/tipo_conta=([^;]+)/);
          destino = (tipo && tipo[1]==='governo') ? '/login-governo/' : '/login-empresa/';
        }
        window.location.href = destino;
        return new Response(null, {status: 401});
      }
      return res;
    });
  };
})();
</script>
"""

class SegmentoAccessMiddleware:
    """
    Isolamento de segmento por prefixo de URL.

    A SoloCRT tem 5 ambientes healthtech/govtech distintos — cada cliente assina UM segmento.
    Um cliente de Farmácia não pode acessar endpoints de Hospital, e vice-versa.

    Esta middleware garante esse isolamento verificando o prefixo da URL contra
    o setor do plano contratado pela empresa autenticada.

    Prefixos → setor(es) permitido(s):
        /api/hospital/*    → hospital
        /api/farmacia/*    → farmacia
        /api/governo/*     → governo
        /api/plano-saude/* → plano_saude
        /api/plano/*       → plano_saude
        /api/sst/*         → empresa
        /api/rede/*        → rede, hospital, farmacia (endpoints de benchmarking/
                              transferências multi-unidade são compartilhados —
                              ver _verificar_acesso_rede em views_rede.py, que já
                              libera explicitamente os 3 setores)

    Rotas de infraestrutura (/api/governanca/, /api/financeiro/, etc.) são
    protegidas pelos seus próprios decorators (dono_autenticado_from_request)
    e NÃO são alteradas aqui.
    """

    # Mapa de prefixo URL → setor(es) permitido(s)
    _PREFIXO_SETOR = (
        ("/api/hospital/",             {"hospital"}),
        ("/api/farmacia/",             {"farmacia"}),
        ("/api/governo/",              {"governo"}),
        ("/api/plano-saude/",          {"plano_saude"}),
        ("/api/plano/",                {"plano_saude"}),
        ("/api/sst/",                  {"empresa"}),
        ("/api/rede/",                 {"rede", "hospital", "farmacia"}),
        ("/api/assistencia-social/",   {"assistencia_social"}),
    )

    # Subprefixos que são exceção dentro de /api/plano/. Eles servem ao
    # contrato da empresa autenticada, não ao segmento plano_saude.
    _EXCECOES_PLANO = (
        "/api/plano/features",
        "/api/plano/upgrade",
        "/api/planos-publicos",
        "/api/planos-saude",
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path_info

        if any(path.startswith(exc) for exc in self._EXCECOES_PLANO):
            return self.get_response(request)

        # Determina se esta URL exige um setor específico
        setores_permitidos = None
        for prefixo, setores in self._PREFIXO_SETOR:
            if path.startswith(prefixo) or path == prefixo.rstrip("/"):
                setores_permitidos = setores
                break

        if setores_permitidos is None:
            # URL não está numa namespace de segmento — passa direto
            return self.get_response(request)

        # Se não há empresa autenticada, deixa o fluxo normal tratar (retornará 401)
        empresa = getattr(request, "empresa", None)
        if not empresa:
            return self.get_response(request)

        # Verifica o setor da empresa
        from .access_control import get_setor
        setor_empresa = get_setor(empresa)

        if setor_empresa not in setores_permitidos:
            import json
            from django.http import JsonResponse
            setor_requerido = "/".join(sorted(setores_permitidos))
            return JsonResponse(
                {
                    "erro": (
                        f"Módulo '{setor_requerido}' não faz parte do seu plano. "
                        f"Seu segmento: '{setor_empresa}'. "
                        f"Cada cliente da SoloCRT acessa apenas o segmento contratado."
                    ),
                    "setor_empresa": setor_empresa,
                    "setor_requerido": setor_requerido,
                },
                status=403,
            )

        return self.get_response(request)


_PAGINAS_PUBLICAS_SEM_INTERCEPTOR = {
    "/privacidade/",
    "/termos/",
    "/riw2026/",
    "/riw2026/sw.js",
    "/seguranca-lgpd/",
    "/metodologia/",
    "/suporte/",
    "/sla/",
    "/status/",
}


class FetchAuthInterceptorMiddleware:
    """
    Injeta um interceptor de fetch em respostas HTML para redirecionar ao login
    quando qualquer chamada de API retornar 401 (sessão/token expirado).

    Páginas legais/públicas são excluídas para evitar que GTM ou outros scripts
    disparem um fetch que retorne 401 e redirecionem para o login.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if request.path in _PAGINAS_PUBLICAS_SEM_INTERCEPTOR:
            return response
        ct = response.get("Content-Type", "")
        if "text/html" in ct and hasattr(response, "content"):
            # Usa a ÚLTIMA ocorrência de </body>, não a primeira: páginas que
            # montam HTML de impressão/relatório dentro de uma string JS (ex.
            # `const html = \`...</body></html>\`;`) têm um </body> "falso"
            # embutido antes do real — injetar ali quebra o <script> da página
            # (o </body> falso vira parte do texto e nunca fecha nada, mas o
            # HTML tokenizer não sabe que está dentro de uma string JS).
            idx = response.content.rfind(b"</body>")
            if idx != -1:
                response.content = (
                    response.content[:idx] + _FETCH_INTERCEPTOR + response.content[idx:]
                )
        return response


class ContentSecurityPolicyMiddleware:
    """
    Adiciona Content-Security-Policy em modo Report-Only: apenas registra
    violações no console do navegador, sem bloquear nada. Primeiro passo
    de hardening — depois de revisar os relatórios de violação, trocar
    para o header de enforcement (Content-Security-Policy) quando a
    política estiver ajustada às necessidades reais do app.
    """

    def __init__(self, get_response):
        self.get_response = get_response
        self.policy = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' 'unsafe-eval'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: https:; "
            "font-src 'self' data:; "
            "connect-src 'self' https:; "
            "frame-ancestors 'self';"
        )

    def __call__(self, request):
        response = self.get_response(request)
        response["Content-Security-Policy-Report-Only"] = self.policy
        return response
