"""Simulação nacional de COVID-19 e Mpox, para demonstração.

Padrão: 5.000 casos, sendo 1.000 no estado do Rio (todos os 92 municípios) e
4.000 nos outros 25 estados e no DF. NÃO é dado real.

    python manage.py simular_casos_brasil                       # só mostra a divisão
    python manage.py simular_casos_brasil --aplicar             # grava
    python manage.py simular_casos_brasil --aplicar --a-cada 20 # para o cron diário
    python manage.py simular_casos_brasil --limpar              # remove tudo

Cada rodada substitui a anterior, na mesma transação: se falhar no meio, os casos
antigos continuam lá. Só apaga registro com a marca desta simulação.

Onde aparece: a marca contém "simulacao", então o mapa público, o app da
população e os indicadores reais ignoram estes casos. Eles só aparecem no painel
do governo, com "Ver demonstração" ligado.

Sobre --a-cada: cron não sabe contar 20 dias ("*/20" roda nos dias 1 e 21). O
cron chama todo dia e o comando só age quando a última rodada completou o prazo.
"""
import random
import uuid
from collections import Counter
from datetime import datetime

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from api.management.commands.simular_casos_mpox_covid import sortear_caso, sortear_data
from api.models import Empresa, RegistroSintoma
from api.pipeline_mobilidade import POPULACAO_HUBS
from api.utils_cidades import carregar_base

MARCA = "simulacao-brasil"
CODIGO_RJ = 33

# código IBGE: (sigla, nome por extenso, população em milhares — Censo 2022, arredondada).
# O nome vai por extenso porque é assim que o geocoder grava os envios reais.
ESTADOS = {
    11: ("RO", "Rondônia", 1581), 12: ("AC", "Acre", 830), 13: ("AM", "Amazonas", 3941),
    14: ("RR", "Roraima", 636), 15: ("PA", "Pará", 8120), 16: ("AP", "Amapá", 733),
    17: ("TO", "Tocantins", 1511), 21: ("MA", "Maranhão", 6775), 22: ("PI", "Piauí", 3271),
    23: ("CE", "Ceará", 8794), 24: ("RN", "Rio Grande do Norte", 3302),
    25: ("PB", "Paraíba", 3974), 26: ("PE", "Pernambuco", 9058), 27: ("AL", "Alagoas", 3127),
    28: ("SE", "Sergipe", 2210), 29: ("BA", "Bahia", 14141), 31: ("MG", "Minas Gerais", 20539),
    32: ("ES", "Espírito Santo", 3833), 33: ("RJ", "Rio de Janeiro", 16055),
    35: ("SP", "São Paulo", 44411), 41: ("PR", "Paraná", 11444),
    42: ("SC", "Santa Catarina", 7610), 43: ("RS", "Rio Grande do Sul", 10882),
    50: ("MS", "Mato Grosso do Sul", 2757), 51: ("MT", "Mato Grosso", 3658),
    52: ("GO", "Goiás", 7056), 53: ("DF", "Distrito Federal", 2817),
}


def _peso_municipio(municipio):
    # Só os polos têm população na base; os demais usam um valor típico. O
    # expoente evita que a capital engula o estado inteiro.
    return POPULACAO_HUBS.get(municipio["codigo_ibge"], 25_000) ** 0.75


def _repartir(rnd, total, chaves, pesos, minimo):
    """Garante `minimo` por chave e sorteia o resto conforme o peso."""
    minimo = min(minimo, total // len(chaves))
    contagem = Counter({chave: minimo for chave in chaves})
    contagem.update(rnd.choices(chaves, weights=pesos, k=total - minimo * len(chaves)))
    return contagem


def repartir_casos(rnd, total, no_rio):
    """Devolve a lista de municípios, um item por caso."""
    por_estado = {}
    for municipio in carregar_base():
        por_estado.setdefault(municipio["codigo_uf"], []).append(municipio)

    outros = [uf for uf in ESTADOS if uf != CODIGO_RJ]
    por_uf = _repartir(rnd, total - no_rio, outros, [ESTADOS[uf][2] for uf in outros], 20)

    casos = []
    for uf, quantidade in [(CODIGO_RJ, no_rio), *por_uf.items()]:
        municipios = por_estado[uf]
        # No RJ todo município recebe caso; nos demais, o sorteio decide.
        divisao = _repartir(rnd, quantidade, range(len(municipios)),
                            [_peso_municipio(m) for m in municipios],
                            5 if uf == CODIGO_RJ else 0)
        for indice, n in divisao.items():
            casos += [municipios[indice]] * n
    return casos


class Command(BaseCommand):
    help = "Simula casos de COVID-19 e Mpox no Brasil inteiro (demonstração)."

    def add_arguments(self, parser):
        parser.add_argument("--total", type=int, default=5000)
        parser.add_argument("--rj", type=int, default=1000, help="quantos do total são do RJ")
        parser.add_argument("--mpox", type=int, default=2000,
                            help="quantos do total são Mpox; o resto é COVID-19")
        # 10 dias: com nova rodada a cada 20, nenhum caso passa dos 30 dias da
        # janela do mapa antes de ser substituído.
        parser.add_argument("--dias", type=int, default=10,
                            help="os casos se espalham pelos últimos N dias")
        parser.add_argument("--semente", type=int, default=None)
        parser.add_argument("--a-cada", type=int, default=0, metavar="DIAS",
                            help="não faz nada se a última rodada tem menos de DIAS dias")
        parser.add_argument("--aplicar", action="store_true", help="grava (sem isto, só mostra)")
        parser.add_argument("--limpar", action="store_true", help="remove esta simulação e sai")

    def handle(self, *args, **o):
        total, no_rio, n_mpox = o["total"], o["rj"], o["mpox"]
        if not (0 <= no_rio <= total and 0 <= n_mpox <= total and o["dias"] >= 1):
            raise CommandError("--rj e --mpox vão de 0 até --total, e --dias começa em 1.")

        empresa = Empresa.objects.using("owner").filter(email="populacao@solocrt.com").first()
        if not empresa:
            raise CommandError("Conta pública (populacao@solocrt.com) não encontrada.")
        anteriores = RegistroSintoma.objects.using("owner").filter(
            empresa=empresa, fonte_referencia__startswith=MARCA + "-")

        if o["limpar"]:
            self.stdout.write(f"{anteriores.delete()[0]} casos simulados removidos.")
            return

        agora = timezone.localtime()
        if o["a_cada"]:
            ultima = anteriores.order_by("-fonte_referencia").values_list(
                "fonte_referencia", flat=True).first()
            if ultima:
                feita_em = datetime.strptime(ultima[-8:], "%Y%m%d").date()
                passados = (agora.date() - feita_em).days
                if passados < o["a_cada"]:
                    self.stdout.write(f"Última rodada há {passados} dias. Próxima em "
                                      f"{o['a_cada'] - passados} dias.")
                    return

        rnd = random.Random(o["semente"])
        municipios = repartir_casos(rnd, total, no_rio)
        doencas = ["Mpox"] * n_mpox + ["COVID-19"] * (total - n_mpox)
        rnd.shuffle(doencas)

        por_estado = Counter(ESTADOS[m["codigo_uf"]][1] for m in municipios)
        cidades_rj = {m["codigo_ibge"] for m in municipios if m["codigo_uf"] == CODIGO_RJ}
        self.stdout.write(f"{total} casos: {total - n_mpox} de COVID-19 e {n_mpox} de Mpox, em "
                          f"{len({m['codigo_ibge'] for m in municipios})} municípios.")
        self.stdout.write(f"RJ: {no_rio} casos em {len(cidades_rj)} municípios.")
        for estado, n in por_estado.most_common():
            self.stdout.write(f"   {estado:<22} {n:>5}")
        if not o["aplicar"]:
            self.stdout.write("Nada gravado. Use --aplicar para gravar.")
            return

        marca = f"{MARCA}-{agora:%Y%m%d}"
        registros, datas, divergentes = [], [], 0
        for doenca, municipio in zip(doencas, municipios):
            sigla, estado, _ = ESTADOS[municipio["codigo_uf"]]
            dados, grupo, classificacao, diferencial, saiu = sortear_caso(
                rnd, doenca, sigla, municipio["nome"])
            divergentes += saiu != doenca
            datas.append(sortear_data(rnd, agora, o["dias"]))
            registros.append(RegistroSintoma(
                id_anonimo=uuid.uuid4(), empresa=empresa,
                latitude=round(municipio["latitude"] + rnd.uniform(-0.009, 0.009), 6),
                longitude=round(municipio["longitude"] + rnd.uniform(-0.009, 0.009), 6),
                pais="Brasil", estado=estado, cidade=municipio["nome"], bairro="Centro",
                grupo=grupo, classificacao=classificacao, diferencial=diferencial,
                fonte_referencia=marca, origem_dado=RegistroSintoma.ORIGEM_CIDADAO,
                device_id=f"sim-{uuid.uuid4().hex[:12]}", confianca=0.9, suspeito=False,
                **{k: v for k, v in dados.items() if hasattr(RegistroSintoma, k)},
            ))

        with transaction.atomic(using="owner"):
            removidos = anteriores.delete()[0]
            RegistroSintoma.objects.using("owner").bulk_create(registros, batch_size=500)
            # data_registro é auto_now_add: o insert ignora o valor passado, então
            # a data sorteada só entra num update depois.
            for registro, quando in zip(registros, datas):
                registro.data_registro = quando
            RegistroSintoma.objects.using("owner").bulk_update(
                registros, ["data_registro"], batch_size=500)

        self.stdout.write(self.style.SUCCESS(
            f"{len(registros)} casos gravados; {removidos} da rodada anterior removidos."))
        if divergentes:
            self.stdout.write(f"{divergentes} casos saíram com outra doença no classificador.")
