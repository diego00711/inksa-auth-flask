# src/utils/oferta.py
#
# QUAIS PEDIDOS PODEM SER OFERECIDOS A UM ENTREGADOR — a regra, em um lugar só.
#
# ⚠️ POR QUE ISTO VIROU UM ARQUIVO (12/12/2026)
#
# A condição `status IN ('ready','accepted_by_delivery') AND delivery_id IS
# NULL` estava copiada em QUATRO lugares:
#
#   1. _run_dispatch_tick        (routes/orders.py)        -- o motor que oferta
#   2. /orders/available         (routes/orders.py)        -- a lista que o app mostra
#   3. contagem de disponíveis   (delivery_stats_earnings) -- com raio
#   4. contagem de disponíveis   (delivery_stats_earnings) -- sem coordenada
#
# Ao ligar a OFERTA ANTECIPADA (pedido entra na fila ainda em "preparando"),
# mudar só o motor faria o entregador receber push de uma corrida que não
# aparece na lista nem na contagem dele. Essa família de bug já custou caro
# aqui: filtro de carga por veículo que estava no despacho e não no tick.
#
# Mudou a regra? Muda aqui e muda nos quatro.

__all__ = ["sql_status_ofertavel"]


def sql_status_ofertavel(alias: str = "o", minutos: int = 0) -> tuple[str, list]:
    """Devolve (trecho_sql, params) pro WHERE de quem lista/oferta corrida.

    `alias`   : prefixo da tabela orders na consulta ("o", ou "" quando a
                consulta não usa alias — aí sai sem ponto).
    `minutos` : `oferta_antecipada_min`. 0 (ou negativo) = desligado, e o
                trecho volta a ser exatamente o de antes, sem parâmetro
                nenhum. É o jeito de voltar atrás sem deploy.

    NÃO inclui `delivery_id IS NULL` nem os filtros de entrega própria/retirada:
    cada chamador já tem os seus, e misturá-los aqui esconderia regra.
    """
    pre = f"{alias}." if alias else ""
    base = f"{pre}status IN ('ready', 'accepted_by_delivery')"

    try:
        minutos = int(minutos or 0)
    except (TypeError, ValueError):
        minutos = 0
    if minutos <= 0:
        return (f"({base})", [])

    # `preparing_at IS NOT NULL` não é só defesa: pedido que já estava em
    # preparing antes desta coluna existir nunca terá a marca, e tem que
    # continuar no comportamento antigo em vez de ser ofertado na hora.
    antecipada = (
        f"({pre}status = 'preparing' AND {pre}preparing_at IS NOT NULL "
        f"AND {pre}preparing_at < NOW() - make_interval(mins => %s))"
    )
    return (f"({base} OR {antecipada})", [minutos])
