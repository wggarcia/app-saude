"""
ML treinado em dado oficial (DATASUS/SINAN) para a vigilância epidemiológica.

Substitui o limiar fixo usado em epidemiologia.py (ex.: media*1.35) por um
classificador treinado nas series reais de notificacao agregadas em
FonteOficialAgregado (api/pipeline_oficial.py), aprendendo o padrao de canal
endemico (sazonalidade + estado) em vez de aplicar um multiplicador unico
hardcoded para o Brasil inteiro.

Mesmo padrao de bootstrap/persistencia de views_ia_autorizacao_ml.py: cai no
calculo heuristico quando nao ha amostras oficiais suficientes para a
fonte/indicador/estado (ex.: estado sem dado oficial importado ainda).

Suporta multiplas doencas (uma fonte/indicador por doenca, ver
DOENCAS_REGISTRADAS) — cada uma treina e persiste seu proprio modelo,
nomeado pelo indicador, para nao misturar series de doencas diferentes.
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime
from pathlib import Path

import joblib
import numpy as np
from django.conf import settings
from django.core.cache import cache
from django.db.models import Sum

from .models import FonteOficialAgregado

_SERIES_CACHE_TTL = 3600       # 1 hora — série SINAN muda só em importações manuais
_ML_DOENCA_CACHE_TTL = 21600   # 6 horas — predict_proba sobre dados semanais/mensais
_SERIES_CACHE: dict = {}       # (fonte_id, indicador) → por_estado; limpável em testes

# settings.MEDIA_ROOT ja resolve pro disco persistente em produção (Render,
# via MEDIA_ROOT_OVERRIDE) — usar o mesmo caminho evita que o modelo treinado
# seja apagado a cada deploy (BASE_DIR e efemero, recriado do zero no build).
MODELS_DIR = Path(settings.MEDIA_ROOT) / "ml_models" / "epidemiologia"
try:
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    # build/preDeployCommand do Render roda sem o disco persistente montado
    # (so a instancia em execucao tem /var/data gravavel) — nao pode travar
    # a importacao do modulo so porque esse mkdir falhou nesse contexto;
    # o diretorio e recriado defensivamente em treinar_modelo_oficial().
    pass

MIN_AMOSTRAS_TREINO = 40  # minimo de observacoes (estado x semana) reais para treinar
# Auto-treino seguro: um modelo novo só substitui o que está em produção se
# atingir este F1 (cross-val) mínimo E não for uma regressão frente ao atual.
MIN_F1_PROMOCAO = 0.55
TOLERANCIA_REGRESSAO_F1 = 0.05
JANELA_MEDIA_MOVEL = 4

FEATURE_NAMES = ["valor_atual", "media_movel", "desvio_movel", "razao_media", "semana_do_ano", "estado_idx"]

# Doencas com fonte oficial real verificada e wireada em pipeline_oficial.py.
# Cada entrada e (fonte_id, indicador, nome_da_doenca_em_DISEASE_WEIGHTS).
# Doencas que nao tem dataset oficial confirmado (ex.: Resfriado Viral,
# Bronquite, Gastroenterite Viral, Virose — nao sao de notificacao
# compulsoria no Brasil) ficam de fora de proposito: nao ha fonte real para
# treinar, e nao vamos simular uma.
DOENCAS_REGISTRADAS = [
    ("sinan_agravos", "dengue_notificacoes_sinan", "Dengue"),
    ("sinan_chikungunya", "chikungunya_notificacoes_sinan", "Chikungunya"),
    ("sinan_zika", "zika_notificacoes_sinan", "Zika"),
    ("sivep_gripe", "srag_notificacoes_amostra", "Gripe"),
    # ONE HEALTH (Módulo 4): sinal de saúde ANIMAL como alerta precoce do humano.
    # Epizootias de primatas não-humanos precedem o caso humano de febre amarela
    # no ciclo silvestre. Fonte oficial MS/DEMAS, ver api/pipeline_one_health.py.
    # Série esparsa (dezenas/ano) — o treino da IA #5 pode recusar de forma
    # transparente; o dado segue disponível como sinal no mapa de risco oficial.
    ("ms_epizootias_fa", "febre_amarela_epizootias_pnh", "Febre Amarela"),
    # Fontes via TabNet/DATASUS (formulario publico, sem export .csv.zip
    # direto — ver api/pipeline_oficial.py FONTES_TABNET_CONFIG). Treinam e
    # ficam disponiveis em mapa_risco_oficial_por_doenca() normalmente, mas
    # so Meningite/Leptospirose/Hantavirose/Hepatite A/B tem categoria
    # equivalente em DISEASE_WEIGHTS (api/epidemiologia.py) — as outras
    # (Tuberculose, Chagas, Coqueluche, Esquistossomose, Difteria, Febre
    # Maculosa) nao tem sintoma correspondente no app de cidadao hoje, por
    # isso nao aparecem ainda em _build_disease_probabilities. Isso e
    # intencional: nao criamos peso de sintoma artificial so para ter
    # consumidor do modelo.
    ("tabnet_tuberculose", "tuberculose_notificacoes_sinan", "Tuberculose"),
    ("tabnet_meningite", "meningite_notificacoes_sinan", "Meningite"),
    ("tabnet_leptospirose", "leptospirose_notificacoes_sinan", "Leptospirose"),
    ("tabnet_hantavirose", "hantavirose_notificacoes_sinan", "Hantavirose"),
    ("tabnet_chagas", "chagas_notificacoes_sinan", "Doenca de Chagas"),
    ("tabnet_hepatites", "hepatites_virais_notificacoes_sinan", "Hepatite A/B"),
    ("tabnet_coqueluche", "coqueluche_notificacoes_sinan", "Coqueluche"),
    ("tabnet_esquistossomose", "esquistossomose_notificacoes_sinan", "Esquistossomose"),
    ("tabnet_difteria", "difteria_notificacoes_sinan", "Difteria"),
    ("tabnet_febre_maculosa", "febre_maculosa_notificacoes_sinan", "Febre Maculosa"),
    ("tabnet_hanseniase", "hanseniase_notificacoes_sinan", "Hanseniase"),
    ("tabnet_sifilis_gestante", "sifilis_gestante_notificacoes_sinan", "Sifilis em Gestante"),
    ("tabnet_sifilis_congenita", "sifilis_congenita_notificacoes_sinan", "Sifilis Congenita"),
    ("tabnet_sifilis_adquirida", "sifilis_adquirida_notificacoes_sinan", "Sifilis Adquirida"),
    ("tabnet_sarampo_rubeola", "sarampo_rubeola_notificacoes_sinan", "Sarampo e Rubeola"),
    # Malaria fica de fora: unico cubo aberto (sinanwin/malabr.def) so tem
    # ate 2006, vigilancia real migrou para SIVEP-Malaria (exige login).
    ("tabnet_febre_tifoide", "febre_tifoide_notificacoes_sinan", "Febre Tifoide"),
    ("tabnet_leishmaniose_visceral", "leishmaniose_visceral_notificacoes_sinan", "Leishmaniose Visceral"),
    ("tabnet_leishmaniose_tegumentar", "leishmaniose_tegumentar_notificacoes_sinan", "Leishmaniose Tegumentar"),
    ("tabnet_paralisia_flacida_aguda", "paralisia_flacida_aguda_notificacoes_sinan", "Paralisia Flacida Aguda"),
    ("tabnet_varicela", "varicela_notificacoes_sinan", "Varicela"),
    ("tabnet_colera", "colera_notificacoes_sinan", "Colera"),
    ("tabnet_raiva", "raiva_notificacoes_sinan", "Raiva Humana"),
    ("tabnet_peste", "peste_notificacoes_sinan", "Peste"),
    # HIV/Aids: TabNet separado (www2.aids.gov.br), granularidade anual —
    # ver api/pipeline_oficial.py FONTES_TABNET_AIDS_CONFIG.
    ("tabnet_aids", "aids_notificacoes_sinan", "Aids"),
]

_MODELO_CACHE = {}  # indicador -> {"bundle": ..., "mtime": ...}


def _slug(indicador: str) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", (indicador or "").lower()).strip("_") or "default"


def _model_path(indicador: str) -> Path:
    return MODELS_DIR / f"risco_oficial_{_slug(indicador)}_model.joblib"


def _meta_path(indicador: str) -> Path:
    return MODELS_DIR / f"risco_oficial_{_slug(indicador)}_meta.json"


# Compatibilidade com versao anterior (1 doenca so) e com os testes existentes,
# que continuam podendo sobrescrever esses dois caminhos via patch.object.
MODEL_PATH = _model_path("dengue_notificacoes_sinan")
META_PATH = _meta_path("dengue_notificacoes_sinan")


def _parse_periodo(periodo: str):
    """Aceita semana epidemiologica ("AAAA-Sww", fontes .csv.zip do SINAN) e
    mes ("AAAA-Mmm", fontes TabNet) — o numero apos a letra e usado so como
    posicao relativa dentro do ano para a janela movel, a unidade (semana ou
    mes) nao muda o calculo do canal endemico."""
    m = re.match(r"^(\d{4})-[SM](\d{2})$", periodo or "")
    if not m:
        return None, None
    return int(m.group(1)), int(m.group(2))


def _coletar_series(fonte_id: str, indicador: str):
    return _coletar_series_lote([(fonte_id, indicador)])[(fonte_id, indicador)]


def _coletar_series_lote(chaves):
    """{(fonte_id, indicador): {estado: [(ano, semana, total)]}} numa única
    consulta, com cache por processo de _SERIES_CACHE_TTL segundos."""
    agora = time.monotonic()
    faltam = [
        c for c in chaves
        if c not in _SERIES_CACHE or agora - _SERIES_CACHE[c][0] >= _SERIES_CACHE_TTL
    ]
    if faltam:
        series = {c: {} for c in faltam}
        qs = (
            FonteOficialAgregado.objects
            .filter(fonte_id__in={f for f, _ in faltam}, indicador__in={i for _, i in faltam})
            .exclude(estado__isnull=True)
            .exclude(estado="")
            .values("fonte_id", "indicador", "estado", "periodo")
            .annotate(total=Sum("valor"))
            .order_by()
        )
        for row in qs:
            por_estado = series.get((row["fonte_id"], row["indicador"]))
            ano, semana = _parse_periodo(row["periodo"])
            if por_estado is None or ano is None:
                continue
            por_estado.setdefault(row["estado"], []).append((ano, semana, float(row["total"] or 0)))
        for chave, por_estado in series.items():
            for serie in por_estado.values():
                serie.sort(key=lambda t: (t[0], t[1]))
            _SERIES_CACHE[chave] = (agora, por_estado)
    return {c: _SERIES_CACHE[c][1] for c in chaves}


def _janela_stats(valores, fim_idx):
    janela = valores[max(0, fim_idx - JANELA_MEDIA_MOVEL):fim_idx]
    if not janela:
        return 0.0, 1.0
    media = float(np.mean(janela))
    desvio = float(np.std(janela)) or 1.0
    return media, desvio


def _construir_dataset(fonte_id: str, indicador: str):
    por_estado = _coletar_series(fonte_id, indicador)
    estados = sorted(por_estado.keys())
    estado_idx_map = {uf: i for i, uf in enumerate(estados)}

    X, y = [], []
    for estado, serie in por_estado.items():
        valores = [v for _, _, v in serie]
        for i in range(JANELA_MEDIA_MOVEL, len(serie)):
            ano, semana, valor_atual = serie[i]
            media, desvio = _janela_stats(valores, i)
            razao = valor_atual / media if media else 1.0
            label = int(valor_atual > media + 1.5 * desvio)
            X.append([valor_atual, media, desvio, razao, semana, estado_idx_map[estado]])
            y.append(label)

    return np.array(X, dtype=float), np.array(y), estados


def _f1_do_modelo_atual(meta_path):
    """F1 (cross-val) do modelo hoje em produção, se houver meta salva. None caso contrário."""
    try:
        if meta_path.exists():
            with open(meta_path) as f:
                m = json.load(f)
            if m.get("treinado") and m.get("cv_f1_media") is not None:
                return float(m["cv_f1_media"])
    except Exception:
        pass
    return None


def treinar_modelo_oficial(fonte_id="sinan_agravos", indicador="dengue_notificacoes_sinan", validar_promocao=False):
    """Treina (ou recusa treinar, de forma transparente) com dado real oficial.

    validar_promocao=True (usado pelo cron semanal desassistido): só substitui o
    modelo em produção se o novo atingir o F1 mínimo e não regredir frente ao atual.
    Padrão False (treino manual/supervisionado e testes): salva o resultado do
    treino como antes — o humano que roda vê o F1 e decide.
    """
    from sklearn.ensemble import GradientBoostingClassifier, RandomForestClassifier, VotingClassifier
    from sklearn.model_selection import cross_val_score

    X, y = np.empty((0, len(FEATURE_NAMES))), np.empty((0,))
    estados = []
    try:
        X, y, estados = _construir_dataset(fonte_id, indicador)
    except Exception:
        pass

    model_path = MODEL_PATH if indicador == "dengue_notificacoes_sinan" else _model_path(indicador)
    meta_path = META_PATH if indicador == "dengue_notificacoes_sinan" else _meta_path(indicador)

    if len(X) < MIN_AMOSTRAS_TREINO or len(set(y.tolist())) < 2:
        return {
            "treinado": False,
            "motivo": "amostras_oficiais_insuficientes",
            "fonte_id": fonte_id,
            "indicador": indicador,
            "n_amostras": int(len(X)),
            "minimo_necessario": MIN_AMOSTRAS_TREINO,
        }

    rf = RandomForestClassifier(
        n_estimators=150, max_depth=6, min_samples_split=4,
        class_weight="balanced", random_state=42, n_jobs=-1,
    )
    gb = GradientBoostingClassifier(n_estimators=100, learning_rate=0.05, max_depth=3, random_state=42)
    ensemble = VotingClassifier(estimators=[("rf", rf), ("gb", gb)], voting="soft", weights=[2, 1])
    ensemble.fit(X, y)

    cv_folds = min(5, len(X) // 20 + 2)
    cv_scores = cross_val_score(ensemble, X, y, cv=cv_folds, scoring="f1_weighted")
    novo_f1 = float(cv_scores.mean())

    # ── Validação ANTES de promover (só no modo automático/cron) ──────────────
    # O modelo em produção só é substituído se o novo (a) atingir o F1 mínimo e
    # (b) não for pior que o atual. Se falhar, o modelo atual permanece intacto —
    # o treino "falha para o lado seguro" e nunca deixa o sistema pior.
    if validar_promocao:
        if novo_f1 < MIN_F1_PROMOCAO:
            return {
                "treinado": False,
                "motivo": "qualidade_insuficiente",
                "fonte_id": fonte_id,
                "indicador": indicador,
                "n_amostras": int(len(X)),
                "cv_f1_media": novo_f1,
                "minimo_f1": MIN_F1_PROMOCAO,
            }
        f1_atual = _f1_do_modelo_atual(meta_path)
        if f1_atual is not None and novo_f1 < f1_atual - TOLERANCIA_REGRESSAO_F1:
            return {
                "treinado": False,
                "motivo": "regressao_vs_modelo_atual",
                "fonte_id": fonte_id,
                "indicador": indicador,
                "n_amostras": int(len(X)),
                "cv_f1_media": novo_f1,
                "cv_f1_atual": f1_atual,
            }

    # Escrita atômica: grava num arquivo temporário e troca de uma só vez. Se
    # algo falhar no meio, o modelo atual continua íntegro (nunca fica pela metade).
    model_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = model_path.parent / (model_path.name + ".tmp")
    joblib.dump({"model": ensemble, "estados": estados, "fonte_id": fonte_id, "indicador": indicador}, tmp_path)
    os.replace(tmp_path, model_path)

    meta = {
        "treinado": True,
        "treinado_em": datetime.now().isoformat(),
        "fonte_id": fonte_id,
        "indicador": indicador,
        "n_amostras": int(len(X)),
        "estados": estados,
        "cv_f1_media": novo_f1,
        "cv_f1_std": float(cv_scores.std()),
        "dataset_real_oficial": True,
    }
    with open(meta_path, "w") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    return meta


def treinar_todas_doencas_registradas(validar_promocao=False):
    """Treina (ou recusa, de forma transparente) o modelo de cada doenca em
    DOENCAS_REGISTRADAS. Retorna {nome_doenca: meta}."""
    resultados = {}
    for fonte_id, indicador, nome_doenca in DOENCAS_REGISTRADAS:
        resultados[nome_doenca] = treinar_modelo_oficial(
            fonte_id=fonte_id, indicador=indicador, validar_promocao=validar_promocao
        )
    return resultados


def _carregar_modelo(indicador="dengue_notificacoes_sinan"):
    model_path = MODEL_PATH if indicador == "dengue_notificacoes_sinan" else _model_path(indicador)
    if not model_path.exists():
        return None
    mtime = model_path.stat().st_mtime
    cache_key = str(model_path)
    cached = _MODELO_CACHE.get(cache_key)
    if cached is not None and cached["mtime"] == mtime:
        return cached["bundle"]
    try:
        bundle = joblib.load(model_path)
    except Exception:
        return None
    _MODELO_CACHE[cache_key] = {"bundle": bundle, "mtime": mtime}
    return bundle


def mapa_risco_oficial_por_estado(fonte_id="sinan_agravos", indicador="dengue_notificacoes_sinan"):
    """
    Retorna {estado: probabilidade_ml} usando a observacao oficial mais
    recente de cada estado coberto pelo modelo treinado. Dict vazio quando
    nao ha modelo treinado (chamador deve usar so a heuristica nesse caso).
    """
    bundle = _carregar_modelo(indicador)
    if bundle is None or bundle.get("fonte_id") != fonte_id or bundle.get("indicador") != indicador:
        return {}

    por_estado = _coletar_series(fonte_id, indicador)
    model = bundle["model"]
    estados_treino = bundle["estados"]
    estados, linhas = [], []

    for estado, serie in por_estado.items():
        if estado not in estados_treino or len(serie) <= JANELA_MEDIA_MOVEL:
            continue
        valores = [v for _, _, v in serie]
        ano, semana, valor_atual = serie[-1]
        media, desvio = _janela_stats(valores, len(serie) - 1)
        razao = valor_atual / media if media else 1.0
        estados.append(estado)
        linhas.append([valor_atual, media, desvio, razao, semana, estados_treino.index(estado)])

    if not linhas:
        return {}
    # Uma previsão para todos os estados: chamar o modelo estado a estado, em cada
    # uma das doenças, somava centenas de chamadas e dezenas de segundos.
    try:
        proba = model.predict_proba(np.array(linhas, dtype=float))
    except Exception:
        return {}
    classes = list(model.classes_)
    if 1 not in classes:
        return dict.fromkeys(estados, 0.0)
    return {uf: float(p) for uf, p in zip(estados, proba[:, classes.index(1)])}


def mapa_risco_oficial_por_doenca():
    """
    Retorna {nome_doenca: {estado: probabilidade_ml}} para todas as doencas em
    DOENCAS_REGISTRADAS que tem modelo treinado. Doencas sem modelo treinado
    (poucas amostras oficiais ainda) simplesmente nao aparecem no dict — o
    chamador deve usar a heuristica de sintomas para essas.
    """
    cache_key = "epidemiologia:ml:risco_por_doenca"
    try:
        cached = cache.get(cache_key)
        if cached is not None:
            return cached
    except Exception:
        pass

    resultado = {}
    _coletar_series_lote([(f, i) for f, i, _ in DOENCAS_REGISTRADAS])
    for fonte_id, indicador, nome_doenca in DOENCAS_REGISTRADAS:
        mapa = mapa_risco_oficial_por_estado(fonte_id=fonte_id, indicador=indicador)
        if mapa:
            resultado[nome_doenca] = mapa

    try:
        cache.set(cache_key, resultado, _ML_DOENCA_CACHE_TTL)
    except Exception:
        pass
    return resultado


def modelo_info(fonte_id="sinan_agravos", indicador="dengue_notificacoes_sinan"):
    meta_path = META_PATH if indicador == "dengue_notificacoes_sinan" else _meta_path(indicador)
    if not meta_path.exists():
        return {"modelo_treinado": False}
    with open(meta_path) as f:
        meta = json.load(f)
    if meta.get("fonte_id") != fonte_id or meta.get("indicador") != indicador:
        return {"modelo_treinado": False, "meta_desatualizada_para_outra_fonte": True}
    meta["modelo_treinado"] = True
    return meta


# ── Projeção forward 7 / 14 / 30 dias ────────────────────────────────────────

# Horizonte em dias → número de semanas a simular
_HORIZONTE_PARA_SEMANAS = {7: 1, 14: 2, 30: 4}


def _nivel_risco(prob: float) -> str:
    if prob >= 0.75:
        return "critico"
    if prob >= 0.50:
        return "alto"
    if prob >= 0.30:
        return "medio"
    return "baixo"


def projecao_surto(doenca: str, uf: str | None = None, horizonte: int = 30) -> list | dict:
    """
    Projeta risco de surto para os próximos `horizonte` dias usando o RF+GB treinado.

    Estratégia de extrapolação:
    - Slope linear sobre as últimas 8 semanas oficiais disponíveis.
    - Para cada semana futura: valor = último + slope × w (clampado em 0).
    - Features avançam (semana_do_ano +w mod 52) e estatísticas de janela são
      recalculadas sobre a série projetada acumulada.

    Retorna lista de dicts por UF, ou dict com chave "erro" se indisponível.
    """
    entrada = next(
        ((fid, ind) for fid, ind, nome in DOENCAS_REGISTRADAS
         if nome.lower() == doenca.lower()),
        None,
    )
    if entrada is None:
        disponiveis = [nome for _, _, nome in DOENCAS_REGISTRADAS]
        return {"erro": f"Doença '{doenca}' não encontrada.", "disponiveis": disponiveis}

    fonte_id, indicador = entrada
    bundle = _carregar_modelo(indicador)
    if bundle is None:
        return {"erro": f"Modelo não treinado para {doenca}. Execute treinar_modelo_oficial()."}

    model = bundle["model"]
    estados_treino: list = bundle["estados"]
    por_estado = _coletar_series(fonte_id, indicador)

    estados_alvo = [uf.upper()] if uf else estados_treino
    semanas_frente = _HORIZONTE_PARA_SEMANAS.get(horizonte, 4)

    resultado = []
    for estado in estados_alvo:
        if estado not in por_estado or estado not in estados_treino:
            continue
        serie = por_estado[estado]
        if len(serie) < JANELA_MEDIA_MOVEL + 2:
            continue

        valores = [v for _, _, v in serie]
        ultimo_ano, ultima_semana, ultimo_valor = serie[-1]
        estado_idx = estados_treino.index(estado)

        # Tendência linear sobre até 8 semanas recentes
        n_trend = min(8, len(valores))
        trend_vals = np.array(valores[-n_trend:], dtype=float)
        slope = float(np.polyfit(np.arange(n_trend), trend_vals, 1)[0]) if n_trend >= 2 else 0.0

        hist_proj = list(valores)
        projecoes = []

        for w in range(1, semanas_frente + 1):
            valor_proj = max(0.0, ultimo_valor + slope * w)
            semana_proj = ((ultima_semana - 1 + w) % 52) + 1

            hist_proj.append(valor_proj)
            media, desvio = _janela_stats(hist_proj, len(hist_proj) - 1)
            razao = valor_proj / media if media else 1.0

            X = np.array([[valor_proj, media, desvio, razao, semana_proj, estado_idx]], dtype=float)
            try:
                proba = model.predict_proba(X)[0]
                classes = list(model.classes_)
                prob_surto = float(proba[classes.index(1)]) if 1 in classes else 0.0
            except Exception:
                prob_surto = 0.0

            projecoes.append({
                "semanas_frente": w,
                "dias": w * 7,
                "semana_epidemiologica": semana_proj,
                "probabilidade_surto": round(prob_surto, 4),
                "nivel": _nivel_risco(prob_surto),
            })

        resultado.append({
            "uf": estado,
            "doenca": doenca,
            "ultimo_dado_ano": ultimo_ano,
            "ultimo_dado_semana": ultima_semana,
            "ultimo_valor_oficial": round(ultimo_valor, 1),
            "tendencia_semanal": round(slope, 2),
            "horizonte_dias": horizonte,
            "projecoes": projecoes,
        })

    return resultado
