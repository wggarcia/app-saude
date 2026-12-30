"""
Fase 4 — quem pode ver e confirmar o diagnóstico de qual envio do app.

Os envios do app da população ficam no tenant público (_empresa_app_publico),
não no tenant do governo. A conta de governo lista os envios do próprio
território, e só eles:

  - conta com cidade: envios daquela cidade;
  - conta estadual sem cidade: envios do estado;
  - conta sem território definido: nenhum (fail-closed).

Quem define o território é o dono, no console operacional. A conta não altera
o próprio território.
"""
import uuid
from dataclasses import dataclass

from django.db.models import Q

from ..classificador_doencas import DOENCAS_BRASIL
from ..epidemiologia import NOME_ESTADO_PARA_UF
from ..models import Empresa, RegistroSintoma
from ..push_service import _normalize_text
from .public_integrity import q_registro_sintoma_sintetico
from .rls import tenant_temporario

PACOTE_ESTADUAL = "governo_estado"


def _uf(valor) -> str:
    texto = _normalize_text(valor).upper()
    return texto if len(texto) == 2 else NOME_ESTADO_PARA_UF.get(texto, "")


@dataclass(frozen=True)
class Territorio:
    uf: str
    cidade: str  # vazio = estado inteiro

    def cobre(self, estado, cidade) -> bool:
        if _uf(estado) != self.uf:
            return False
        return not self.cidade or _normalize_text(cidade) == self.cidade


def territorio_da_conta(empresa):
    """Território da conta, ou None quando ela não pode abrir envios do app."""
    if empresa.tipo_conta != Empresa.TIPO_GOVERNO:
        return None
    uf = _uf(empresa.uf)
    if not uf:
        return None
    cidade = _normalize_text(empresa.cidade)
    # Sem cidade, só o pacote estadual vale para o estado inteiro. Um município
    # com o cadastro incompleto não pode ganhar o estado por acidente.
    if not cidade and empresa.pacote_codigo != PACOTE_ESTADUAL:
        return None
    return Territorio(uf=uf, cidade=cidade)


def _tenant_publico():
    from ..views import _empresa_app_publico
    return _empresa_app_publico()


def _envios_do_territorio(empresa_dona, territorio):
    """Envios reais do território. Chamar com o tenant de empresa_dona fixado.

    A cidade é gravada com e sem acento, e o estado por extenso ou em sigla:
    por isso compara os pares distintos em Python e filtra pelos que batem.
    """
    envios = RegistroSintoma.objects.filter(empresa=empresa_dona)
    pares = envios.order_by().values_list("estado", "cidade").distinct()
    filtro = Q(pk__in=[])
    for estado, cidade in pares:
        if territorio.cobre(estado, cidade):
            filtro |= Q(estado=estado, cidade=cidade)
    # Simulado fica fora: confirmar caso inventado falsearia a acurácia.
    return envios.filter(filtro).exclude(q_registro_sintoma_sintetico())


def listar_envios(empresa, *, desde, situacao="pendentes", pagina=1, por_pagina=30):
    """(registros da página, total) dos envios que a conta alcança."""
    territorio = territorio_da_conta(empresa)
    if not territorio:
        return [], 0
    publica = _tenant_publico()
    confirmado = Q(doenca_confirmada__isnull=False) & ~Q(doenca_confirmada="")
    with tenant_temporario(publica.id):
        qs = _envios_do_territorio(publica, territorio).filter(data_registro__gte=desde)
        if situacao == "pendentes":
            qs = qs.exclude(confirmado)
        elif situacao == "confirmados":
            qs = qs.filter(confirmado)
        inicio = (pagina - 1) * por_pagina
        return list(qs.order_by("-data_registro", "-pk")[inicio:inicio + por_pagina]), qs.count()


def localizar_envio(empresa, registro_id):
    """Envio que esta conta pode confirmar, ou None.

    Não diferencia "não existe" de "é de outra cidade".
    """
    try:
        id_anonimo = uuid.UUID(str(registro_id))
    except ValueError:
        return None
    territorio = territorio_da_conta(empresa)
    if not territorio:
        return None
    publica = _tenant_publico()
    with tenant_temporario(publica.id):
        return _envios_do_territorio(publica, territorio).filter(id_anonimo=id_anonimo).first()


def gravar_desfecho(registro, doenca):
    # update() direto: não dispara save() nem recalcula classificação. O
    # desfecho é verdade de fora; ele não deve reescrever o que o motor disse,
    # senão a comparação entre os dois perde o sentido.
    with tenant_temporario(registro.empresa_id):
        return RegistroSintoma.objects.filter(pk=registro.pk).update(
            doenca_confirmada=doenca or None
        )


def hipotese_do_motor(registro):
    """Primeira hipótese do motor.

    Não procurar o nome dentro de `classificacao`: aquele texto também cita as
    hipóteses seguintes, e um erro contaria como acerto.
    """
    if registro.diferencial:
        return registro.diferencial[0].get("doenca")
    # Registro anterior ao campo `diferencial`: "Dengue (82% confiança) — ..."
    texto = (registro.classificacao or "").split(" (")[0].split(" — ")[-1].strip()
    return texto if texto in DOENCAS_BRASIL else None


def calibracao_da_conta(empresa):
    """Acurácia sobre os casos confirmados no território da conta."""
    from ..classificador_doencas import calibrar_pesos_feedback

    territorio = territorio_da_conta(empresa)
    if not territorio:
        return calibrar_pesos_feedback(RegistroSintoma.objects.none())
    publica = _tenant_publico()
    with tenant_temporario(publica.id):
        return calibrar_pesos_feedback(_envios_do_territorio(publica, territorio))
