# src/routes/admin.py
import os
import unicodedata
import re
import uuid
import csv
import io
import logging
from datetime import date as _date
from functools import wraps

import requests
from flask import Blueprint, request, jsonify, current_app, Response
from flask_cors import CORS
import psycopg2
import psycopg2.extras

from gotrue.errors import AuthApiError

from ..utils.helpers import get_db_connection, get_user_id_from_token, supabase, supabase_admin, _extract_bearer_token, gotrue_admin, gotrue_logout
from ..utils.audit import log_admin_action, log_admin_action_auto
from ..utils.email_service import send_email, render_simple
from ..utils.platform_settings import get_settings
# Import na MESMA edição do uso. Sobe arquivo com a chave de serviço
# explícita, sem depender da sessão do cliente — ver utils/storage.py.
from ..utils.storage import upload as storage_upload
from src.extensions import limiter

logger = logging.getLogger(__name__)

admin_bp = Blueprint("admin_bp", __name__)

CORS(
    admin_bp,
    origins=[
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        re.compile(r"^https://.*\.vercel\.app$"),
        "https://admin.inksadelivery.com.br",
        "https://clientes.inksadelivery.com.br",
        "https://restaurantes.inksadelivery.com.br",
        "https://entregadores.inksadelivery.com.br",
    ],
    supports_credentials=True,
)

ORDERS_TABLE = "orders"
CLIENTS_TABLE = "client_profiles"
RESTAURANTS_TABLE = "restaurant_profiles"
DELIVERY_TABLE = "delivery_profiles"

# --------- helpers de auth ---------
def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        auth_header = request.headers.get("Authorization")
        user_id, user_type, error_response = get_user_id_from_token(auth_header)
        if error_response:
            return error_response
        if user_type != "admin":
            return jsonify({"status": "error", "message": "Acesso não autorizado."}), 403
        return fn(*args, **kwargs)
    return wrapper

# --------- helpers de SQL resilientes (cada select no seu cursor) ---------
def _safe_float(v, default=0.0):
    try:
        return float(v or 0)
    except Exception:
        return default

def _safe_int(v, default=0):
    try:
        return int(v or 0)
    except Exception:
        return default

def _painel_de(p):
    """Onde o parceiro recebe o aviso de pedido novo, em uma palavra.

    Fica no nivel do modulo de proposito: em 14/12/2026 esta funcao nasceu
    aninhada dentro de outra rota e `lojas_agora` quebrou com NameError 500 —
    o Python so acusa isso quando a rota e chamada, nao no import.
    """
    return {
        'android': 'app', 'ios': 'app',
        'web-desktop': 'pc', 'web-mobile': 'celular-web',
    }.get(p)

def _fetchval(conn, sql, params=None, default=None):
    params = params or ()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(sql, params)
            row = cur.fetchone()
            if not row:
                return default
            return list(row.values())[0] if isinstance(row, dict) else row[0]
    except Exception:
        logger.exception("SQL falhou (fetchval)")
        try: conn.rollback()
        except Exception: pass
        return default

def _fetchrow(conn, sql, params=None):
    params = params or ()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(sql, params)
            row = cur.fetchone()
            return dict(row) if row else None
    except Exception:
        logger.exception("SQL falhou (fetchrow)")
        try: conn.rollback()
        except Exception: pass
        return None

def _fetchall(conn, sql, params=None):
    params = params or ()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]
    except Exception:
        logger.exception("SQL falhou (fetchall)")
        try: conn.rollback()
        except Exception: pass
        return []

def _HOJE_SP(coluna):
    """Predicado SQL: a coluna (timestamptz) cai no dia de HOJE em São Paulo.

    O banco roda em UTC, então CURRENT_DATE vira o dia seguinte às 21h de SP —
    bem no pico do delivery. Isso zerava os contadores de "hoje" no meio do
    movimento (crítico no painel de TV, que fica aberto direto).
    """
    tz = "America/Sao_Paulo"
    return (f"({coluna} AT TIME ZONE '{tz}')::date "
            f"= (now() AT TIME ZONE '{tz}')::date")


# Espelha a trava do motor de despacho (orders.py `_run_dispatch_tick`, CTE
# `elegiveis`). Estar "online" NÃO é o mesmo que estar apto a receber pedido:
# o entregador liga o botão, o app diz que ele está trabalhando, e ele fica
# fora de todas as ofertas porque falta coordenada ou dado do cadastro. Ele
# espera a tarde inteira sem entender por quê.
#
# ⚠️ A coluna de "está online" é `is_available`. `is_online` existe na tabela
# mas é ESCRITA UMA VEZ no cadastro (auth.py, sempre False) e nunca mais —
# contar por ela dá zero pra sempre.
_GATE_COORD = ("COALESCE(current_lat, latitude) IS NOT NULL "
               "AND COALESCE(current_lng, longitude) IS NOT NULL")
_GATE_CADASTRO = ("NULLIF(TRIM(first_name),'') IS NOT NULL "
                  "AND NULLIF(TRIM(cpf),'') IS NOT NULL "
                  "AND NULLIF(TRIM(vehicle_type),'') IS NOT NULL "
                  "AND (vehicle_type NOT IN ('moto','carro') "
                  "     OR (NULLIF(TRIM(vehicle_plate),'') IS NOT NULL "
                  "         AND NULLIF(TRIM(cnh),'') IS NOT NULL))")
_SQL_ENTREGADORES = f"""
    SELECT
      COUNT(*) FILTER (WHERE _on)::int                                   AS online,
      COUNT(*) FILTER (WHERE _on AND {_GATE_COORD} AND {_GATE_CADASTRO})::int AS aptos,
      COUNT(*) FILTER (WHERE _on AND NOT ({_GATE_COORD}))::int           AS sem_coord,
      COUNT(*) FILTER (WHERE _on AND {_GATE_COORD}
                             AND NOT ({_GATE_CADASTRO}))::int            AS incompletos
      FROM (SELECT *, (is_available IS TRUE AND approved IS TRUE) AS _on
              FROM delivery_profiles) d
"""


def _build_dashboard_payload(conn, date_from=None, date_to=None, limit=10,
                             with_operacao=False, kpis_periodo=False):
    # leitura apenas -> autocommit evita “aborted transaction”
    try: conn.autocommit = True
    except Exception: pass

    payload = {
        "kpis": {
            "totalRevenue": 0.0,
            "ordersToday": 0,
            "averageTicket": 0.0,
            "newClientsToday": 0,
            "ordersInProgress": 0,
            "ordersCanceled": 0,
            "restaurantsPending": 0,
            "activeDeliverymen": 0,
            # Receita REAL da plataforma = comissão + margem de frete
            "platformCommission": 0.0,
            "deliveryMargin": 0.0,
            "platformRevenue": 0.0,
            "platformUnassigned": 0.0,
            "platformNet": 0.0,
            "platformNoSplitCount": 0,
            "platformNoSplitAmount": 0.0,
        },
        "chartData": [],
        "recentOrders": [],
        "ordersStatus": {},
        "clientsGrowth": [],
    }

    # ------------------------------------------------------------------
    # A JANELA DO PERÍODO.
    #
    # ⚠️ Até 08/12/2026 o `date_from`/`date_to` só era usado na série de
    # receita e na lista de pedidos. Os KPIs ignoravam o período inteiro:
    # uns eram HOJE (`ordersToday`, `newClientsToday`), outros eram
    # desde-sempre (receita, ticket, comissão, margem, cancelados). A tela
    # de Relatórios mostrava "Pedidos no período: 0" ao lado de uma aba que
    # dizia R$ 505,88 no MESMO período — o rótulo mentia, não a conta.
    #
    # ⚠️ 08/12/2026, MESMO DIA: a primeira versão disto ligava o período
    # sozinha quando `date_from`/`date_to` chegavam. Isso QUEBROU o
    # /dashboard, que também manda from/to (pro gráfico e pra lista) mas tem
    # cartões escritos "Pedidos HOJE" e "Volume vendido" no sentido de tudo.
    # Resultado: "Pedidos hoje" passou a mostrar os 8 dos últimos 7 dias, e o
    # volume caiu de R$ 1.179,41 pra R$ 505,88. O Diego viu na hora.
    #
    # Então o período é OPT-IN: só vale com `kpis_periodo=True`, que só a
    # tela de Relatórios pede (`?kpis=periodo`). Mandar data continua
    # afetando só a série e a lista, como sempre foi.
    #
    # `restaurantsPending`, `activeDeliverymen` e `ordersInProgress` NÃO
    # entram aqui de propósito: são estado de AGORA, não acumulado de
    # período. O front marca esses três com a etiqueta "agora".
    # ------------------------------------------------------------------
    tem_periodo = bool(date_from and date_to and kpis_periodo)
    _JAN = ("(created_at AT TIME ZONE 'America/Sao_Paulo')::date BETWEEN %s AND %s"
            if tem_periodo else "TRUE")
    _JANP = (date_from, date_to) if tem_periodo else ()

    # KPIs
    payload["kpis"]["totalRevenue"] = _safe_float(_fetchval(
        conn, f"SELECT COALESCE(SUM(total_amount),0) FROM {ORDERS_TABLE} "
              f"WHERE status IN ('delivered','completed') AND {_JAN}",
        _JANP, default=0.0))
    payload["kpis"]["averageTicket"] = _safe_float(_fetchval(
        conn, f"SELECT COALESCE(AVG(total_amount),0) FROM {ORDERS_TABLE} "
              f"WHERE status IN ('delivered','completed') AND {_JAN}",
        _JANP, default=0.0))
    payload["kpis"]["ordersToday"] = _safe_int(_fetchval(
        conn, f"SELECT COUNT(*)::int FROM {ORDERS_TABLE} WHERE "
              + (_JAN if tem_periodo else _HOJE_SP('created_at')),
        _JANP, default=0))
    payload["kpis"]["newClientsToday"] = _safe_int(_fetchval(
        conn, f"SELECT COUNT(*)::int FROM {CLIENTS_TABLE} WHERE "
              + (_JAN if tem_periodo else _HOJE_SP('created_at')),
        _JANP, default=0))

    # "Em andamento" = TODO estado em voo, não só o preparo.
    #
    # A lista antiga era ('preparing','on_the_way','in_progress'). Os dois
    # últimos NUNCA existiram no sistema — o vocabulário real está no
    # STATUS_DISPLAY_MAP do orders.py, e lá o "saiu para entrega" chama
    # `delivering`. Resultado: dos seis estados em voo o painel enxergava um
    # só, e um pedido aceito, pronto, aguardando retirada ou já na rua
    # aparecia como zero. Foi o que aconteceu no primeiro pedido real.
    #
    # Ao mexer aqui, conferir contra o STATUS_DISPLAY_MAP: quem inventar
    # status novo e esquecer desta lista some do painel sem avisar ninguém.
    #
    # `archived_at IS NULL`: arquivar é a única forma de tirar um pedido da
    # vista (nunca mexer no status — ver o comentário em archive_order). Sem
    # este filtro o cartão "Pedidos cancelados" contava o que já tinha sido
    # arquivado, então o Diego arquivava e o número não se movia. Foi
    # exatamente o que aconteceu com o #1030 e o #1031 em 02/12/2026: os dois
    # arquivados, o painel teimando em dizer 3.
    # 🔑 07/12/2026: o cartão e a LISTA agora leem a MESMA constante.
    # Eram duas listas escritas à mão (o cartão com 6 estados, a lista com 9) e
    # é assim que o número e a tela passam a discordar sem ninguém notar — o
    # mesmo erro que fez o cartão de cancelados mentir por meses. Quem inventar
    # estado novo mexe em TETO_POR_STATUS e os dois lados andam juntos.
    #
    # ⚠️ Isto acrescenta `awaiting_payment` ao cartão: um PIX que nunca caiu
    # passa a contar como pedido em andamento. É de propósito — ele está mesmo
    # em voo e hoje não aparecia em lugar nenhum. A lista marca como TRAVADO
    # depois de 20 min, que é o sinal pra arquivar.
    #
    # "Em andamento" é sempre AGORA (é estado vivo, não acumulado), então
    # fica fora da janela do período mesmo na tela de Relatórios.
    # "Cancelados" é contagem de pedido, então segue o período quando tem um
    # — e aí SEM o `archived_at IS NULL`: relatório de período não pode
    # esconder pedido só porque alguém arquivou. No dashboard (sem período)
    # continua escondendo, que é o comportamento que o Diego pediu em 02/12.
    row = _fetchrow(conn, f"""
        SELECT
          SUM(CASE WHEN status = ANY(%s) AND archived_at IS NULL
                   THEN 1 ELSE 0 END)::int                            AS in_progress,
          SUM(CASE WHEN status IN ('cancelled','canceled')
                    AND ({'TRUE' if tem_periodo else 'archived_at IS NULL'})
                    AND {_JAN}
                   THEN 1 ELSE 0 END)::int                            AS canceled
        FROM {ORDERS_TABLE}
    """, (list(EM_VOO), *_JANP)) or {}
    payload["kpis"]["ordersInProgress"] = _safe_int(row.get("in_progress"))
    payload["kpis"]["ordersCanceled"]   = _safe_int(row.get("canceled"))

    # IS NOT TRUE (nao IS FALSE): as colunas aceitam NULL, e um restaurante com
    # approved NULL esta esperando aprovacao igual aos outros.
    #
    # DESATIVADO NAO ESPERA APROVACAO. Sem o filtro de active, os 4 parceiros
    # de teste que o Diego desativou em 18/08 continuaram aparecendo como
    # "aguardando aprovacao" no painel — alerta que ninguem pode resolver, e
    # que treina a pessoa a ignorar o contador.
    payload["kpis"]["restaurantsPending"] = _safe_int(_fetchval(
        conn,
        f"""SELECT COUNT(*)::int FROM {RESTAURANTS_TABLE}
             WHERE ((approved IS NOT TRUE) OR (status='pending'))
               AND COALESCE(active, TRUE) = TRUE""",
        default=0))
    payload["kpis"]["activeDeliverymen"] = _safe_int(_fetchval(
        conn, f"SELECT COUNT(*)::int FROM {DELIVERY_TABLE} WHERE active IS TRUE", default=0))

    # Receita REAL da plataforma (comissão + margem de frete) sobre pedidos
    # concluídos. Mesma janela dos demais KPIs, pra ficar coerente com
    # "Receita Total" exibida ao lado. margem_frete pode ser negativa.
    #
    # `unassigned` = o que o cliente pagou MENOS tudo que foi atribuído a
    # alguém (loja + entregador + comissão + margem). Vem de graça na mesma
    # query, sem round-trip novo.
    #
    # NEGATIVO = a plataforma bancou a diferença e isso não tem coluna no
    # pedido: desconto do Clube (o nível Prata dá 2% do subtotal), cupom da
    # plataforma, frete grátis de indicação. Dois casos reais: o #1001
    # (frete grátis de indicação, −R$ 5,00) e o #1037 (Clube, −R$ 1,72).
    # Esse valor É custo da plataforma e por isso entra no platformNet.
    #
    # ⚠️ SÓ ENTRA NA CONTA O PEDIDO QUE TEVE RATEIO (`tem_rateio`). Pedido
    # com as QUATRO colunas zeradas não tem rateio nenhum pra comparar — e
    # o caso real não é bug, é dinheiro que nunca passou pela Inksa:
    # #1027, Ka lanches, R$ 26,00 em espécie numa ENTREGA PRÓPRIA. A loja
    # entregou e recebeu na mão. Somar isso dava "+R$ 19,28 não atribuído"
    # all-time, e subtrair esse número da receita teria INVENTADO
    # R$ 19,28 de faturamento. Agora esse pedido sai da conta de dinheiro e
    # vira contagem à parte (platformNoSplit*), à vista e sem virar receita.
    #
    # ⛔ A cura ERRADA seria "preencher o rateio que falta no #1027": o
    # filtro do motor de repasses aceita `pending_cash` de propósito (ver
    # payout_processor._get_eligible_orders), então gravar
    # valor_repassado_restaurante ali faria a Inksa mandar um PIX de R$ 26
    # pra uma loja que já está com os R$ 26 em caixa.
    rev_row = _fetchrow(conn, f"""
        SELECT COALESCE(SUM(comissao_plataforma),0) AS commission,
               COALESCE(SUM(margem_frete),0)        AS margin,
               -- 30/12/2026: o beneficio do Clube (desconto de nivel + frete
               -- gratis) sai da PLATAFORMA. Ate ter coluna propria ele caia
               -- inteiro dentro de `unassigned`, que e rotulado como "pedido
               -- sem rateio" -- ou seja, um custo conhecido aparecia como se
               -- fosse defeito de rateio. Em dezembro/2026 foram R$ 67,08.
               COALESCE(SUM(desconto_clube),0)      AS club_discount,
               -- A MESMA soma, mas so dos pedidos COM rateio. E com esta que
               -- `unassigned` se concilia: ele tambem ignora pedido sem rateio.
               -- Hoje as duas dao igual (nenhum pedido tem desconto do Clube e
               -- rateio zerado ao mesmo tempo), mas sem este recorte a conta
               -- platformUnexplained passaria a mentir no dia em que tiver.
               COALESCE(SUM(CASE WHEN tem_rateio THEN desconto_clube
                                 ELSE 0 END),0)     AS club_discount_rateado,
               COALESCE(SUM(CASE WHEN tem_rateio THEN
                     total_amount
                     - COALESCE(comissao_plataforma,0)
                     - COALESCE(margem_frete,0)
                     - COALESCE(valor_repassado_restaurante,0)
                     - COALESCE(valor_repassado_entregador,0)
                   ELSE 0 END),0)                   AS unassigned,
               COUNT(*) FILTER (WHERE NOT tem_rateio AND NOT dinheiro_sem_entregador)::int
                                                        AS no_split_count,
               COALESCE(SUM(CASE WHEN tem_rateio OR dinheiro_sem_entregador THEN 0
                                 ELSE total_amount END),0) AS no_split_amount
          FROM (
            SELECT total_amount, comissao_plataforma, margem_frete, desconto_clube,
                   valor_repassado_restaurante, valor_repassado_entregador,
                   (COALESCE(comissao_plataforma,0) <> 0
                    OR COALESCE(margem_frete,0) <> 0
                    OR COALESCE(valor_repassado_restaurante,0) <> 0
                    OR COALESCE(valor_repassado_entregador,0) <> 0) AS tem_rateio,
                   -- Dinheiro SEM entregador da plataforma = entrega propria ou
                   -- retirada: o cliente pagou na mao da loja e nada passou pela
                   -- Inksa. Zero nas quatro colunas e o valor CERTO, nao rateio
                   -- que faltou. Sem este recorte o #1027 (Ka lanches, R$ 26,00)
                   -- ficava para sempre no aviso "pedidos sem rateio" do painel,
                   -- e o Diego conferia o mesmo pedido a cada vez que o via.
                   -- O aviso continua valendo para todo o resto.
                   (COALESCE(payment_method,'') = 'cash'
                    AND delivery_id IS NULL) AS dinheiro_sem_entregador
              FROM {ORDERS_TABLE}
             WHERE status IN ('delivered','completed') AND {_JAN}
          ) t
    """, _JANP) or {}
    _commission = _safe_float(rev_row.get("commission"))
    _margin = _safe_float(rev_row.get("margin"))
    _unassigned = round(_safe_float(rev_row.get("unassigned")), 2)
    payload["kpis"]["platformCommission"] = _commission
    payload["kpis"]["deliveryMargin"] = _margin
    # platformRevenue segue sendo o BRUTO (comissão + margem) — é o que o
    # contador usa e o que a tela de Relatórios já mostra. O líquido vai
    # separado em platformNet, pra ninguém ter que refazer a conta no front.
    payload["kpis"]["platformRevenue"] = round(_commission + _margin, 2)
    payload["kpis"]["platformUnassigned"] = _unassigned
    payload["kpis"]["platformNet"] = round(_commission + _margin + _unassigned, 2)
    # ⚠️ CHAVES NOVAS, as de cima ficam como estavam (a tela ja le aquelas, e
    # mudar o significado de uma delas foi o que quebrou o /dashboard antes).
    #
    # platformClubDiscount NOMEIA o que a plataforma bancou de Clube.
    # platformUnexplained e o que sobra de `unassigned` DEPOIS de descontar o
    # Clube: se der ~0, todo o "sem rateio" era beneficio e nao ha defeito
    # nenhum a investigar. Era exatamente o caso em dezembro/2026
    # (unassigned -67,08 + clube 67,08 = 0,00).
    _club = round(_safe_float(rev_row.get("club_discount")), 2)
    payload["kpis"]["platformClubDiscount"] = _club
    payload["kpis"]["platformUnexplained"] = round(
        _unassigned + round(_safe_float(rev_row.get("club_discount_rateado")), 2), 2)
    payload["kpis"]["platformNoSplitCount"] = _safe_int(rev_row.get("no_split_count"), default=0)
    payload["kpis"]["platformNoSplitAmount"] = round(_safe_float(rev_row.get("no_split_amount")), 2)

    # Série receita.
    #
    # `formatted_date` sai 'DD/MM' porque é o rótulo do eixo X do gráfico do
    # dashboard. ⚠️ NÃO é data: quem fizer `new Date("01/12")` no front ganha
    # 12 de JANEIRO de 2001, que foi o que a tabela da aba Receita mostrou
    # até 08/12/2026. Por isso vai junto o `dia` em ISO — quem precisa de
    # data usa esse, quem precisa de rótulo usa o outro.
    if date_from and date_to:
        chart_rows = _fetchall(conn, f"""
            SELECT to_char(d::date,'DD/MM')     AS formatted_date,
                   to_char(d::date,'YYYY-MM-DD') AS dia,
                   COALESCE(SUM(o.total_amount),0) AS daily_revenue,
                   (SELECT COUNT(*) FROM {CLIENTS_TABLE} c
                     WHERE (c.created_at AT TIME ZONE 'America/Sao_Paulo')::date <= d::date)::int AS total_clients
              FROM generate_series(%s::date, %s::date, '1 day') AS d
         LEFT JOIN {ORDERS_TABLE} o
                ON (o.created_at AT TIME ZONE 'America/Sao_Paulo')::date = d::date
               AND o.status IN ('delivered','completed')
          GROUP BY d ORDER BY d
        """, (date_from, date_to))
    else:
        chart_rows = _fetchall(conn, f"""
            WITH hoje AS (
              SELECT (now() AT TIME ZONE 'America/Sao_Paulo')::date AS d0
            ), days AS (
              SELECT generate_series(d0 - INTERVAL '6 day', d0, INTERVAL '1 day')::date AS d
                FROM hoje
            )
            SELECT to_char(d,'DD/MM')     AS formatted_date,
                   to_char(d,'YYYY-MM-DD') AS dia,
                   COALESCE((
                     SELECT SUM(o.total_amount)
                       FROM {ORDERS_TABLE} o
                      WHERE o.status IN ('delivered','completed')
                        AND (o.created_at AT TIME ZONE 'America/Sao_Paulo')::date = d
                   ),0) AS daily_revenue,
                   (SELECT COUNT(*) FROM {CLIENTS_TABLE} c
                     WHERE (c.created_at AT TIME ZONE 'America/Sao_Paulo')::date <= d)::int AS total_clients
              FROM days ORDER BY d
        """)
    for r in chart_rows:
        r["daily_revenue"] = _safe_float(r.get("daily_revenue"))
        r["total_clients"] = _safe_int(r.get("total_clients"))
    payload["chartData"] = chart_rows

    # Recentes
    # Arquivado não aparece no PAINEL: ali a vista é operacional.
    #
    # ⚠️ Mas a aba "Transações" da tela de Relatórios lê esta mesma lista, e
    # ali esconder arquivado fazia a tela discordar da planilha do contador
    # (o export CSV sempre contou o arquivado). Arquivar é "tira da minha
    # frente", não "não aconteceu". Então: COM período (relatório) o
    # arquivado entra; SEM período (dashboard, TV) continua escondido.
    params, where = [], ([] if tem_periodo else ["o.archived_at IS NULL"])
    if date_from:
        where.append("(o.created_at AT TIME ZONE 'America/Sao_Paulo')::date >= %s"); params.append(date_from)
    if date_to:
        where.append("(o.created_at AT TIME ZONE 'America/Sao_Paulo')::date <= %s"); params.append(date_to)
    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    # client_name/restaurant_name NÃO existem em orders — vêm dos perfis via
    # JOIN (senão caía sempre no fallback "Cliente"/"Restaurante").
    recent_rows = _fetchall(conn, f"""
        SELECT o.id,
               NULLIF(TRIM(CONCAT_WS(' ', cp.first_name, cp.last_name)), '') AS client_name,
               rp.restaurant_name AS restaurant_name,
               o.total_amount, o.status, o.created_at,
               o.payment_method,
               o.comissao_plataforma, o.margem_frete, o.desconto_clube
          FROM {ORDERS_TABLE} o
          LEFT JOIN client_profiles cp     ON o.client_id = cp.id
          LEFT JOIN restaurant_profiles rp ON o.restaurant_id = rp.id
        {where_sql}
      ORDER BY o.created_at DESC
         LIMIT %s
    """, (*params, limit))
    payload["recentOrders"] = [{
        "id": str(r.get("id")),
        "client_name": r.get("client_name") or "Cliente",
        "restaurant_name": r.get("restaurant_name") or "Restaurante",
        "total_amount": _safe_float(r.get("total_amount")),
        "payment_method": r.get("payment_method") or "—",
        "platform_commission": _safe_float(r.get("comissao_plataforma")),
        "delivery_margin": _safe_float(r.get("margem_frete")),
        # Alimenta a aba Transacoes da tela de Relatorios, que monta as colunas
        # a partir das chaves deste dict (Object.keys da primeira linha). Sem
        # esta chave nao havia como ver, pedido a pedido, quanto a plataforma
        # bancou de Clube -- so a comissao bruta aparecia, e ela sozinha mente:
        # no pedido #1061 a comissao foi R$ 6,14 e a receita real, R$ 3,69.
        "club_discount": _safe_float(r.get("desconto_clube")),
        "status": r.get("status") or "desconhecido",
        "created_at": r["created_at"].isoformat() if r.get("created_at") else None,
    } for r in recent_rows]

    # Status
    status_rows = _fetchall(conn, f"SELECT status, COUNT(*)::int AS c FROM {ORDERS_TABLE} WHERE archived_at IS NULL GROUP BY status")
    payload["ordersStatus"] = {(r.get("status") or "desconhecido"): _safe_int(r.get("c")) for r in status_rows}

    # Crescimento clientes
    payload["clientsGrowth"] = _fetchall(conn, f"""
        WITH hoje AS (
          SELECT (now() AT TIME ZONE 'America/Sao_Paulo')::date AS d0
        ), days AS (
          SELECT generate_series(d0 - INTERVAL '6 day', d0, INTERVAL '1 day')::date AS d
            FROM hoje
        )
        SELECT to_char(d,'DD/MM') AS formatted_date,
               COALESCE((SELECT COUNT(*) FROM {CLIENTS_TABLE} c
                          WHERE (c.created_at AT TIME ZONE 'America/Sao_Paulo')::date <= d),0)::int AS total_clients
          FROM days ORDER BY d
    """)

    # --------- Operação: o que precisa de AÇÃO agora ---------
    # KPI é retrovisor; isto é a lista de pendências. Cada item vira um card
    # clicável no dashboard que leva direto pra página onde se resolve.
    # Os helpers _fetch* já engolem erro e devolvem default, então uma tabela
    # que mude de schema derruba só o próprio número, não o dashboard.
    # `with_operacao=False` por padrão: /metrics, /revenue-series e
    # /transactions NÃO usam este bloco, e o backend tem 1 worker com o banco
    # do outro lado do continente — cada query é uma ida-e-volta cara. Só
    # /overview e /tv/stats (que a TV do escritório chama a cada 30s, 24/7)
    # pedem o bloco.
    if with_operacao:
        # TUDO num round-trip só. Antes eram 9 queries separadas; multiplicado
        # pelo polling da TV, virava carga constante no worker único.
        row = _fetchrow(conn, f"""
            SELECT
              (SELECT COUNT(*)::int FROM payouts
                WHERE status IN ('pending','processing'))                    AS repasses,
              (SELECT COALESCE(SUM(COALESCE(total_net, amount)),0) FROM payouts
                WHERE status IN ('pending','processing'))                    AS repasses_valor,
              (SELECT COUNT(*)::int FROM delivery_incidents
                WHERE resolved_at IS NULL)                                   AS ocorrencias,
              (SELECT COUNT(*)::int FROM support_tickets
                WHERE status IN ('open','pending','in_progress'))            AS tickets,
              -- Dinheiro que a plataforma tem A RECEBER (pedido em dinheiro).
              (SELECT COALESCE(SUM(commission_debt),0) FROM {RESTAURANTS_TABLE}
                WHERE COALESCE(commission_debt,0) > 0)                       AS divida_parceiros,
              (SELECT COALESCE(SUM(cash_debt),0) FROM {DELIVERY_TABLE}
                WHERE COALESCE(cash_debt,0) > 0)                             AS divida_entregadores,
              -- Loja aberta agora: zero em horário de pico = nada entra, e o
              -- motivo não aparecia em lugar nenhum.
              (SELECT COUNT(*)::int FROM {RESTAURANTS_TABLE}
                WHERE is_open IS TRUE AND approved IS TRUE AND active IS TRUE) AS lojas_abertas,
              (SELECT COUNT(*)::int FROM {RESTAURANTS_TABLE}
                WHERE approved IS TRUE AND active IS TRUE)                   AS lojas_aprovadas,
              -- CLIENTE: "online" aqui não é um botão que ele aperta (não
              -- existe); é presença — app aberto batendo heartbeat.
              (SELECT COUNT(*)::int FROM {CLIENTS_TABLE}
                WHERE last_seen > NOW() - INTERVAL '5 minutes')              AS clientes_online,
              (SELECT COUNT(*)::int FROM {CLIENTS_TABLE}
                WHERE (last_seen AT TIME ZONE 'America/Sao_Paulo')::date
                      = (NOW() AT TIME ZONE 'America/Sao_Paulo')::date)      AS clientes_hoje,
              -- CARRINHO PARADO: montou o pedido e não finalizou. É o número
              -- que denuncia atrito no checkout ANTES de alguém reclamar —
              -- cliente que desiste não abre ticket, só some.
              --
              -- TETO DE 48h. Antes só havia piso (15 min), e carrinho de 5 dias
              -- ficava no painel pra sempre — o alerta de "precisa de você"
              -- enchia de entulho que não é trabalho de ninguém, e número que
              -- nunca zera é número que se aprende a ignorar. A janela é a de
              -- quem ainda dá pra recuperar; a lista completa, com idade e sem
              -- corte, fica em /api/admin/carrinhos.
              (SELECT COUNT(*)::int FROM {CLIENTS_TABLE}
                WHERE COALESCE(cart_items_count, 0) > 0
                  AND cart_updated_at <  NOW() - INTERVAL '15 minutes'
                  AND cart_updated_at >= NOW() - INTERVAL '48 hours')        AS carrinhos_parados,
              (SELECT COALESCE(SUM(cart_value), 0) FROM {CLIENTS_TABLE}
                WHERE COALESCE(cart_items_count, 0) > 0
                  AND cart_updated_at <  NOW() - INTERVAL '15 minutes'
                  AND cart_updated_at >= NOW() - INTERVAL '48 hours')        AS carrinhos_valor
        """) or {}
        ent = _fetchrow(conn, _SQL_ENTREGADORES) or {}

        payload["operacao"] = {
            "parceirosPendentes":        payload["kpis"]["restaurantsPending"],
            "repassesPendentes":         _safe_int(row.get("repasses")),
            "repassesValor":             _safe_float(row.get("repasses_valor")),
            "ocorrenciasAbertas":        _safe_int(row.get("ocorrencias")),
            "ticketsAbertos":            _safe_int(row.get("tickets")),
            "dividaParceiros":           _safe_float(row.get("divida_parceiros")),
            "dividaEntregadores":        _safe_float(row.get("divida_entregadores")),
            "lojasAbertas":              _safe_int(row.get("lojas_abertas")),
            "lojasAprovadas":            _safe_int(row.get("lojas_aprovadas")),
            "entregadoresOnline":        _safe_int(ent.get("online")),
            "entregadoresAptos":         _safe_int(ent.get("aptos")),
            "entregadoresSemCoordenada": _safe_int(ent.get("sem_coord")),
            "entregadoresIncompletos":   _safe_int(ent.get("incompletos")),
            "clientesOnline":            _safe_int(row.get("clientes_online")),
            "clientesHoje":              _safe_int(row.get("clientes_hoje")),
            "carrinhosParados":          _safe_int(row.get("carrinhos_parados")),
            "carrinhosValor":            _safe_float(row.get("carrinhos_valor")),
        }

    return payload

# --------- Auth ---------
@admin_bp.route("/login", methods=["POST"])
@limiter.limit("10 per minute")
def admin_login():
    data = request.get_json() or {}
    email = data.get("email")
    password = data.get("password")
    if not email or not password:
        return jsonify({"status": "error", "message": "Email e senha são obrigatórios"}), 400

    # ⚠️ Declarado ANTES do try por causa do `finally` lá embaixo: se o
    # sign_in_with_password levantar, o finally roda e `conn` precisa existir.
    conn = None
    try:
        response = supabase.auth.sign_in_with_password({"email": email, "password": password})
        user = response.user

        conn = get_db_connection()
        if not conn:
            return jsonify({"status": "error", "message": "Falha na conexão com a base de dados."}), 500

        with conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("SELECT user_type FROM users WHERE id = %s", (str(user.id),))
            db_user = cur.fetchone()

        if not db_user or db_user["user_type"] != "admin":
            # ⚠️ Era `supabase.auth.sign_out()`, que desloga a sessão do cliente
            # COMPARTILHADO — ou seja, de quem logou por último, não de quem
            # acabou de tentar entrar aqui (ver gotrue_logout em helpers.py).
            # Este ponto era o pior dos três: bastava alguém que não é admin
            # tentar o painel para derrubar outra pessoa. Escopo 'local': tira
            # só a sessão recém-criada por esta tentativa, sem mexer nos outros
            # aparelhos de quem tentou.
            gotrue_logout(response.session.access_token, scope="local")
            return jsonify({"status": "error", "message": "Acesso permitido apenas a administradores."}), 403

        log_admin_action(user.email, "Login", "Admin login successful", request)

        return jsonify({
            "status": "success",
            "message": "Login de administrador realizado",
            "access_token": response.session.access_token,
            # Sem o refresh_token o front não consegue renovar a sessão e o
            # admin caía no login quando o access_token expirava (~1h). Isso
            # inviabilizava o painel de TV, que fica aberto 24/7.
            "refresh_token": response.session.refresh_token,
            "data": {"user": {"id": user.id, "email": user.email, "user_type": db_user["user_type"]}},
        }), 200
    except AuthApiError:
        return jsonify({"status": "error", "message": "Credenciais inválidas"}), 401
    except Exception as e:
        logger.exception("Erro no admin_login")
        return jsonify({"status": "error", "message": f"Erro inesperado: {str(e)}"}), 500
    finally:
        # DEVOLVE A CONEXÃO AO POOL (03/12/2026).
        #
        # Esta era a ÚNICA das 50 rotas de admin.py sem `conn.close()`. O
        # `with conn:` acima cuida da TRANSAÇÃO e não devolve nada — quem
        # chama `putconn` é só `_PooledConn.close()`. Resultado: cada login de
        # admin queimava uma vaga pra sempre.
        #
        # Com DB_POOL_MAXCONN=20, depois de ~20 logins desde o último restart
        # o pool fica cheio em definitivo: TODA requisição da plataforma passa
        # a esperar DB_POOL_WAIT_SECONDS por uma vaga que não volta e depois
        # abre conexão direta — cerca de 2s a mais em tudo, não só no admin.
        # Mesma classe de bug que derrubou a API em 06/09/2026.
        if conn:
            conn.close()


# A renovação de sessão vive em POST /api/auth/refresh (auth.py), que é o login
# usado pelos 4 apps — não duplicar aqui.

@admin_bp.route("/logout", methods=["POST"])
@admin_required
def admin_logout():
    try:
        from ..utils.audit import log_admin_action_auto
        log_admin_action_auto("Logout", "Admin logout")
        # ⚠️ Era `supabase.auth.sign_out()`, que derrubava quem logou por último
        # na plataforma em vez do admin que está saindo (ver gotrue_logout em
        # helpers.py). Agora desloga o dono DESTE token — e SÓ esta sessão dele,
        # não as outras abas/aparelhos (o padrão do gotrue_logout virou 'local'
        # em 30/09/2026, porque 'global' derrubava o celular do entregador).
        auth_header = request.headers.get("Authorization") or ""
        if auth_header.startswith("Bearer "):
            gotrue_logout(auth_header.split("Bearer ")[1])
        return jsonify({"status": "success", "message": "Logout realizado com sucesso"}), 200
    except Exception as e:
        return jsonify({"status": "error", "message": f"Erro durante logout: {str(e)}"}), 500

# --------- Users / Restaurants ---------
@admin_bp.route("/users", methods=["GET"])
@admin_required
def get_all_users():
    filter_user_type = request.args.get("user_type")
    filter_city = request.args.get("city")

    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Erro de conexão com o banco de dados"}), 500

    try:
        with conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            params, where = [], []
            sql = """
                SELECT
                    u.id, u.email, u.user_type, u.created_at, u.is_active,
                    COALESCE(cp.first_name || ' ' || cp.last_name,
                             rp.restaurant_name,
                             dp.first_name || ' ' || dp.last_name) AS full_name,
                    COALESCE(cp.address_city, rp.address_city, dp.address_city) AS city,
                    COALESCE(cp.phone, rp.phone, dp.phone) AS phone,
                    COALESCE(rp.fundador, false) AS fundador,
                    COALESCE(dp.approved, false) AS courier_approved
                FROM users u
                LEFT JOIN client_profiles   cp ON u.id = cp.user_id AND u.user_type = 'client'
                LEFT JOIN restaurant_profiles rp ON u.id = rp.user_id AND u.user_type = 'restaurant'
                LEFT JOIN delivery_profiles   dp ON u.id = dp.user_id AND u.user_type = 'delivery'
            """
            if filter_user_type and filter_user_type.lower() != "todos":
                where.append("u.user_type = %s"); params.append(filter_user_type)
            if filter_city:
                where.append("COALESCE(cp.address_city, rp.address_city, dp.address_city) ILIKE %s")
                params.append(f"%{filter_city}%")
            if where:
                sql += " WHERE " + " AND ".join(where)
            sql += " ORDER BY u.created_at DESC;"
            cur.execute(sql, params)
            rows = [dict(r) for r in cur.fetchall()]
        return jsonify({"status": "success", "data": rows}), 200
    except Exception as e:
        logger.exception("Erro em get_all_users")
        return jsonify({"status": "error", "message": "Erro interno ao buscar usuários.", "detail": str(e)}), 500
    finally:
        conn.close()

@admin_bp.route("/restaurants", methods=["GET"])
@admin_required
def get_all_restaurants():
    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Erro de conexão com o banco de dados"}), 500
    try:
        with conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("""
                SELECT rp.*, u.created_at,
                       COALESCE(rr.avg_rating, 0)::float AS average_rating,
                       COALESCE(rr.review_count, 0)::int AS total_reviews,
                       up.total_points AS gamification_points,
                       l.level_name AS gamification_level
                  FROM restaurant_profiles rp
                  JOIN users u ON rp.user_id = u.id
                  LEFT JOIN (
                      SELECT restaurant_id, AVG(rating) AS avg_rating, COUNT(*) AS review_count
                        FROM restaurant_reviews
                       GROUP BY restaurant_id
                  ) rr ON rr.restaurant_id = rp.id
                  LEFT JOIN public.user_points up ON up.user_id = rp.id
                  LEFT JOIN public.levels l ON l.level_number = up.current_level
              ORDER BY u.created_at DESC;
            """)
            rows = [dict(r) for r in cur.fetchall()]
        return jsonify({"status": "success", "data": rows}), 200
    except Exception as e:
        logger.exception("Erro em get_all_restaurants")
        return jsonify({"status": "error", "message": "Erro interno ao buscar restaurantes.", "detail": str(e)}), 500
    finally:
        conn.close()


def _send_restaurant_welcome_email(to_email: str, restaurant_name: str) -> None:
    """E-mail de boas-vindas quando o restaurante é aprovado: explica o app, a
    comissão (puxada do platform_settings, nunca desatualiza) e os repasses.
    Nunca levanta — o chamador envolve em try/except pra não afetar a aprovação."""
    from decimal import Decimal
    try:
        rate = Decimal(str(get_settings().get("commission_rate") or "0.15"))
    except Exception:
        rate = Decimal("0.15")
    pct = (f"{rate * 100:.2f}".rstrip("0").rstrip(".")).replace(".", ",") + "%"
    nome = (restaurant_name or "Seu restaurante").strip()

    body = f"""
      <p>Boa notícia! O seu restaurante <strong>{nome}</strong> foi <strong>aprovado</strong>
      e já aparece para os clientes no app Inksa. 🚀</p>

      <div style="background:#FFF4EC;border-left:4px solid #FF6B35;padding:12px 16px;border-radius:8px;margin:18px 0">
        <strong>Sem mensalidade.</strong> Você só paga quando vende — nada de taxa fixa no fim do mês.
      </div>

      <p><strong>Como funciona</strong><br>
      Os pedidos chegam no app <strong>Inksa Restaurante</strong>: você aceita → prepara →
      o entregador retira → o cliente acompanha a entrega em tempo real. Você controla
      quando fica <strong>aberto/fechado</strong>.</p>

      <p><strong>Comissão de {pct}</strong><br>
      A Inksa cobra <strong>{pct} sobre o valor dos itens</strong> de cada pedido. O
      <strong>frete é pago à parte pelo cliente e vai integral para o entregador</strong> —
      não sai da sua comissão.</p>

      <p><strong>Repasses</strong><br>
      São <strong>semanais e automáticos, via PIX</strong> na chave que você cadastrar.
      Você recebe o valor dos pedidos do período menos a comissão. Acompanhe tudo na aba
      <strong>Financeiro</strong> do app.</p>

      <p><strong>Primeiros passos</strong><br>
      1) Cadastre sua <strong>chave PIX</strong> (é como você recebe)<br>
      2) Monte o <strong>cardápio</strong> (fotos e preços)<br>
      3) Configure os <strong>horários</strong><br>
      4) <strong>Abra</strong> o restaurante para começar a vender</p>

      <p>Qualquer dúvida, responda este e-mail ou fale com
      <strong>suporte@inksadelivery.com.br</strong>. Bem-vindo(a) à Inksa! 🧡</p>
    """
    html = render_simple(
        title=f"{nome} foi aprovado! 🎉",
        body_html=body,
        cta_text="Acessar meu painel",
        cta_url="https://restaurantes.inksadelivery.com.br",
    )
    send_email(
        to=to_email,
        subject=f"🎉 {nome} foi aprovado na Inksa Delivery!",
        html=html,
        reply_to="suporte@inksadelivery.com.br",
    )


@admin_bp.route("/couriers/<uuid:user_id>/approve", methods=["POST"])
@admin_required
def set_courier_approval(user_id):
    """Aprova ou reprova um entregador (delivery_profiles.approved). Entregador
    não aprovado NÃO recebe pedidos (o gate em get_available_orders bloqueia).
    Body opcional: {"approved": bool} — default true. Chaveado por user_id."""
    data = request.get_json(silent=True) or {}
    approved = bool(data.get("approved", True))
    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Erro de conexão com o banco de dados"}), 500
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(
                """UPDATE delivery_profiles
                      SET approved = %s, updated_at = NOW()
                    WHERE user_id = %s
                RETURNING user_id, approved""",
                (approved, str(user_id)),
            )
            row = cur.fetchone()
        if not row:
            conn.rollback()
            return jsonify({"status": "error", "message": "Entregador não encontrado"}), 404
        conn.commit()
        try:
            log_admin_action_auto(
                "ApproveCourier" if approved else "UnapproveCourier",
                f"{'Aprovou' if approved else 'Reprovou'} o entregador {user_id}",
            )
        except Exception:
            pass
        return jsonify({
            "status": "success",
            "message": "Entregador aprovado." if approved else "Aprovação removida.",
            "data": {"approved": approved},
        }), 200
    except Exception as e:
        if conn:
            conn.rollback()
        return jsonify({"status": "error", "message": "Erro ao aprovar entregador.", "detail": str(e)}), 500
    finally:
        if conn:
            conn.close()


@admin_bp.route("/restaurants/<uuid:restaurant_id>/approve", methods=["POST"])
@admin_required
def set_restaurant_approval(restaurant_id):
    """Aprova ou reprova um restaurante. Controla a visibilidade pública
    (o cardápio público filtra por approved). Body opcional: {"approved": bool}
    — default true. Reprovar (approved=false) some o restaurante do app do cliente."""
    data = request.get_json(silent=True) or {}
    approved = bool(data.get("approved", True))
    # Mantém o `status` coerente com o flag: aprovar sai de 'pending' (senão o
    # card "Restaurantes Pendentes" continua contando, pois ele olha
    # approved IS FALSE OR status='pending'). Reprovar volta pra 'pending'.
    new_status = "approved" if approved else "pending"
    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Erro de conexão com o banco de dados"}), 500
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            # Estado anterior — o e-mail de boas-vindas só dispara na TRANSIÇÃO
            # de não-aprovado -> aprovado (não reenvia se reclicar em Aprovar).
            cur.execute("SELECT approved FROM restaurant_profiles WHERE id = %s", (str(restaurant_id),))
            _prev = cur.fetchone()
            was_approved = bool(_prev and _prev["approved"])

            cur.execute(
                """UPDATE restaurant_profiles
                      SET approved = %s, status = %s, updated_at = NOW()
                    WHERE id = %s
                RETURNING id, restaurant_name, approved, status""",
                (approved, new_status, str(restaurant_id)),
            )
            row = cur.fetchone()
        if not row:
            conn.rollback()
            return jsonify({"status": "error", "message": "Restaurante não encontrado"}), 404
        conn.commit()
        try:
            log_admin_action_auto(
                "ApproveRestaurant" if approved else "UnapproveRestaurant",
                f"{'Aprovou' if approved else 'Reprovou'} o restaurante {row['restaurant_name']} ({restaurant_id})",
            )
        except Exception:
            pass
        # E-mail de boas-vindas ao aprovar — nunca bloqueia a resposta da aprovação
        if approved and not was_approved:
            try:
                with conn.cursor() as _ec:
                    _ec.execute(
                        """SELECT u.email FROM public.users u
                             JOIN restaurant_profiles rp ON rp.user_id = u.id
                            WHERE rp.id = %s""",
                        (str(restaurant_id),),
                    )
                    _er = _ec.fetchone()
                _to = _er[0] if _er else None
                if _to:
                    _send_restaurant_welcome_email(_to, row["restaurant_name"])
                else:
                    logger.warning("Aprovação: sem e-mail p/ restaurante %s — boas-vindas não enviado", restaurant_id)
            except Exception:
                logger.exception("Falha ao enviar e-mail de boas-vindas ao restaurante %s", restaurant_id)
        return jsonify({"status": "success", "data": dict(row)}), 200
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        logger.exception("Erro ao aprovar/reprovar restaurante")
        return jsonify({"status": "error", "message": "Erro interno ao atualizar aprovação."}), 500
    finally:
        conn.close()


@admin_bp.route("/restaurants/<uuid:restaurant_id>/founding", methods=["POST"])
@admin_required
def set_restaurant_founding(restaurant_id):
    """Marca/desmarca o restaurante como Parceiro Fundador (campanha: comissão
    pela metade até a data global configurada). Body: {"fundador": bool}."""
    data = request.get_json(silent=True) or {}
    fundador = bool(data.get("fundador", True))
    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Erro de conexão com o banco de dados"}), 500
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(
                """UPDATE restaurant_profiles
                      SET fundador = %s,
                          -- A JANELA É DE 6 MESES A PARTIR DA MARCAÇÃO, por
                          -- parceiro. Antes só existia a data global
                          -- (founding_partner_until = 31/01/2027), o que fazia
                          -- a campanha encolher conforme o tempo passava: quem
                          -- entrasse em agosto ganhava 5 meses, em novembro
                          -- ganharia 2. O site promete "6 meses"; o sistema
                          -- passa a cumprir 6 meses pra qualquer um que entre.
                          --
                          -- DESMARCAR LIMPA AS DATAS, e é isso que permite
                          -- reiniciar a contagem: desmarcar e marcar de novo
                          -- dá 6 meses a partir de hoje.
                          --
                          -- Antes o ELSE preservava fundador_desde, então o
                          -- COALESCE abaixo sempre reencontrava a data velha e
                          -- o relógio NUNCA podia ser reiniciado pelo admin.
                          -- Isso virou problema concreto: o Diego prometeu a
                          -- dois parceiros que a contagem começaria quando eles
                          -- entrassem no ar, e a tela não tinha como cumprir.
                          -- Promessa que o sistema não executa é promessa
                          -- quebrada com data marcada.
                          fundador_desde = CASE WHEN %s THEN COALESCE(fundador_desde, NOW()) ELSE NULL END,
                          fundador_ate   = CASE WHEN %s
                                                THEN (COALESCE(fundador_desde, NOW())::date + INTERVAL '6 months')::date
                                                ELSE NULL END,
                          updated_at = NOW()
                    WHERE id = %s
                RETURNING id, restaurant_name, fundador, fundador_ate""",
                (fundador, fundador, fundador, str(restaurant_id)),
            )
            row = cur.fetchone()
        if not row:
            conn.rollback()
            return jsonify({"status": "error", "message": "Restaurante não encontrado"}), 404
        conn.commit()
        try:
            log_admin_action_auto(
                "SetRestaurantFounding",
                f"{'Marcou' if fundador else 'Removeu'} o selo de Parceiro Fundador do restaurante {row['restaurant_name']} ({restaurant_id})",
            )
        except Exception:
            pass
        return jsonify({"status": "success", "data": dict(row)}), 200
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        logger.exception("Erro ao atualizar selo de fundador")
        return jsonify({"status": "error", "message": "Erro interno ao atualizar fundador."}), 500
    finally:
        conn.close()


@admin_bp.route("/restaurants/<uuid:restaurant_id>/embaixador", methods=["POST"])
@admin_required
def set_restaurant_embaixador(restaurant_id):
    """Marca/desmarca o restaurante como Parceiro Embaixador (não paga NADA até
    a data da campanha). Body: {"embaixador": bool, "ate": "2026-12-31"}.

    ⚠️ NÃO É O FUNDADOR COM OUTRO NOME, e a diferença está na forma da janela:

      • Fundador: 6 meses CONTADOS DA MARCAÇÃO. Janela por parceiro — quem
        entra em novembro ganha os mesmos 6 meses de quem entrou em agosto.
      • Embaixador: uma DATA FIXA que vale pra todo mundo (a campanha acaba no
        dia 31/12 pra quem entrou em setembro e pra quem entrou em dezembro).

    Por isso aqui não existe `embaixador_desde` nem `INTERVAL`: quem manda é a
    data, e o padrão dela mora em platform_settings.embaixador_padrao_ate — um
    lugar só pra esticar a campanha inteira, sem passar parceiro por parceiro.

    `ate` no body é a exceção (um parceiro que negociou prazo diferente); sem
    ele vale o padrão da plataforma.
    """
    data = request.get_json(silent=True) or {}
    embaixador = bool(data.get("embaixador", True))

    ate = None
    if embaixador:
        bruto = (data.get("ate") or "").strip()
        if not bruto:
            # Sem data no body: usa o padrão da campanha.
            try:
                bruto = str(get_settings().get("embaixador_padrao_ate") or "").strip()
            except Exception:
                logger.exception("set_restaurant_embaixador: não li o padrão da campanha")
                bruto = ""
        try:
            ate = _date.fromisoformat(bruto[:10])
        except Exception:
            # FALHA FECHADA. Sem data válida NÃO marca: um `embaixador_ate`
            # nulo ou torto significaria isenção sem prazo, ou seja, a loja
            # deixaria de pagar pra sempre e ninguém veria isso acontecer.
            return jsonify({"status": "error",
                            "message": "Defina até quando vale (ex.: 2026-12-31) "
                                       "ou configure embaixador_padrao_ate."}), 400

    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Erro de conexão com o banco de dados"}), 500
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(
                """UPDATE restaurant_profiles
                      SET embaixador_ate = %s, updated_at = NOW()
                    WHERE id = %s
                RETURNING id, restaurant_name, embaixador_ate""",
                (ate, str(restaurant_id)),
            )
            row = cur.fetchone()
        if not row:
            conn.rollback()
            return jsonify({"status": "error", "message": "Restaurante não encontrado"}), 404
        conn.commit()
        try:
            log_admin_action_auto(
                "SetRestaurantEmbaixador",
                f"{'Marcou' if embaixador else 'Removeu'} o selo de Parceiro Embaixador "
                f"do restaurante {row['restaurant_name']} ({restaurant_id})"
                + (f" até {ate.isoformat()}" if ate else ""),
            )
        except Exception:
            pass
        d = dict(row)
        if d.get("embaixador_ate"):
            d["embaixador_ate"] = d["embaixador_ate"].isoformat()
        return jsonify({"status": "success", "data": d}), 200
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        logger.exception("Erro ao atualizar selo de embaixador")
        return jsonify({"status": "error", "message": "Erro interno ao atualizar embaixador."}), 500
    finally:
        conn.close()


@admin_bp.route("/restaurants/<uuid:restaurant_id>", methods=["PUT"])
@admin_required
def update_restaurant(restaurant_id):
    """Edita os dados do restaurante pelo admin (modal 'Editar Restaurante').

    Esta rota nao existia: o front chamava PUT /api/admin/restaurants/<id> e
    tomava 404 ('Endpoint nao encontrado'). So havia GET e /approve.

    Allowlist obrigatoria: o front manda o objeto inteiro do GET (id, user_id,
    latitude, created_at, average_rating de JOIN...) — escrever isso quebraria.
    Mapeia tambem address_postal_code (nome do form) -> address_zipcode (coluna
    real), senao o CEP nao salvaria mesmo com a rota existindo.
    """
    data = request.get_json(silent=True) or {}

    # front -> coluna real. So o que esta aqui pode ser gravado.
    CAMPOS = {
        "restaurant_name": "restaurant_name",
        "cnpj": "cnpj",
        "phone": "phone",
        "address_postal_code": "address_zipcode",
        "address_zipcode": "address_zipcode",
        "address_city": "address_city",
        "address_street": "address_street",
        "address_number": "address_number",
        "address_neighborhood": "address_neighborhood",
        "address_complement": "address_complement",
        "address_state": "address_state",
        # PAGAMENTO EM DINHEIRO passou a ser controle exclusivo do admin em
        # 06/09/2026: saiu do app do Parceiro porque o dono ligava entendendo
        # que o entregador traria o dinheiro dele, quando na verdade o
        # entregador fica com o dinheiro e devolve pela via do repasse.
        # Sem esta linha o botão novo do admin salvaria e não mudaria nada —
        # a mesma armadilha de whitelist que já mordeu o accepts_cash no
        # caminho do parceiro (ver restaurant.py).
        "accepts_cash": "accepts_cash",
    }

    sets, params = [], []
    for campo, coluna in CAMPOS.items():
        if campo in data and coluna not in [s.split(" =")[0] for s in sets]:
            sets.append(f"{coluna} = %s")
            v = data.get(campo)
            params.append(v.strip() if isinstance(v, str) else v)

    if not sets:
        return jsonify({"status": "error", "message": "Nenhum campo editável enviado"}), 400

    sets.append("updated_at = NOW()")
    params.append(str(restaurant_id))

    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Erro de conexão com o banco de dados"}), 500
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(
                f"""UPDATE restaurant_profiles
                       SET {", ".join(sets)}
                     WHERE id = %s
                 RETURNING id, restaurant_name""",
                tuple(params),
            )
            row = cur.fetchone()
        if not row:
            conn.rollback()
            return jsonify({"status": "error", "message": "Restaurante não encontrado"}), 404
        conn.commit()
        try:
            log_admin_action_auto(
                "UpdateRestaurant",
                f"Editou o restaurante {row['restaurant_name']} ({restaurant_id})",
            )
        except Exception:
            pass
        return jsonify({"status": "success", "data": dict(row)}), 200
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        logger.exception("Erro ao atualizar restaurante")
        return jsonify({"status": "error", "message": "Erro interno ao atualizar restaurante."}), 500
    finally:
        conn.close()


# --------- Dashboard + rotas de compat ---------
def _is_admin(user_type: str) -> bool:
    return user_type == "admin"

@admin_bp.route("/dashboard", methods=["GET", "OPTIONS"])
def admin_dashboard():
    if request.method == "OPTIONS":
        return jsonify({}), 204
    _, user_type, error = get_user_id_from_token(request.headers.get("Authorization"))
    if error: return error
    if not _is_admin(user_type):
        return jsonify({"error": "Acesso negado"}), 403

    conn = get_db_connection()
    if not conn:
        return jsonify({"error": "Erro de conexão com banco"}), 500
    try:
        data = _build_dashboard_payload(conn)
        return jsonify(data), 200
    except Exception:
        logger.exception("Erro no /api/admin/dashboard")
        return jsonify({"kpis":{}, "chartData":[], "recentOrders":[], "ordersStatus":{}, "clientsGrowth":[]}), 200
    finally:
        conn.close()


# ─── LISTA POR TRÁS DO CARD "ENTREGADORES APTOS" (17/09/2026) ──────────────
#
# O card dizia "1 de 1 — Todos os online recebem pedido" e parava ali. Era um
# número sem porta: o admin via que havia UM entregador e não tinha como saber
# QUEM, nem se ele estava mesmo lá. No mesmo dia em que isto nasceu, o único
# "apto" estava online desde a tarde e sem dar sinal de vida havia 5 horas.
#
# ⚠️ O MOTOR DE DESPACHO NÃO OLHA O SINAL. `_run_dispatch_tick` exige
# is_available = TRUE e não confere last_heartbeat — então quem esqueceu o
# botão ligado continua recebendo oferta, e cada oferta queima 60 s até
# repassar. A coluna "último sinal" desta lista é o que torna isso visível.
#
# As travas de "apto" são `_GATE_COORD` e `_GATE_CADASTRO`, as MESMAS do número
# do card (`_SQL_ENTREGADORES`). Se a lista tivesse a regra dela, um dia o card
# diria "2 aptos" e a lista mostraria 1 — e ninguém saberia em qual acreditar.
#
# Régua do sinal (o app bate a cada 2 min com a tela ligada — ver
# carga.esta_trabalhando):
#   ≤ 5 min   → app aberto agora
#   ≤ 3 h     → app em segundo plano (o push ainda considera "trabalhando")
#   > 3 h     → sem sinal: se está online, recebe oferta e provavelmente não vê
_SQL_ENTREGADORES_LISTA = f"""
    SELECT dp.id,
           NULLIF(TRIM(CONCAT_WS(' ', dp.first_name, dp.last_name)), '') AS nome,
           dp.vehicle_type,
           dp.phone,
           (dp.is_available IS TRUE)                              AS online,
           ({_GATE_COORD})                                         AS tem_coord,
           ({_GATE_CADASTRO})                                      AS cadastro_ok,
           (NULLIF(TRIM(dp.fcm_token), '') IS NOT NULL)            AS tem_push,
           dp.online_desde,
           dp.last_heartbeat,
           dp.location_updated_at,
           CASE WHEN dp.dispatch_cooldown_until > now()
                THEN dp.dispatch_cooldown_until END                AS em_pausa_ate,
           floor(EXTRACT(EPOCH FROM (now() - dp.last_heartbeat)) / 60)::int AS min_sem_sinal,
           floor(EXTRACT(EPOCH FROM (now() - dp.online_desde))   / 60)::int AS min_online,
           (SELECT COUNT(*) FROM orders o
             WHERE o.delivery_id = dp.id AND o.status = 'delivered'
               AND {_HOJE_SP('o.updated_at')})::int                AS entregas_hoje,
           EXISTS (SELECT 1 FROM orders o
                    WHERE o.delivery_id = dp.id
                      AND o.status IN ('accepted_by_delivery', 'delivering')) AS em_entrega,
           -- offer_courier_id guarda o USER_ID, não o id do perfil.
           EXISTS (SELECT 1 FROM orders o
                    WHERE o.offer_courier_id = dp.user_id
                      AND o.offer_expires_at > now()
                      AND o.delivery_id IS NULL)                   AS com_oferta
      FROM delivery_profiles dp
     WHERE dp.approved IS TRUE
       AND (dp.is_available IS TRUE
            OR dp.last_heartbeat > now() - interval '7 days')
     ORDER BY dp.is_available DESC, dp.last_heartbeat DESC NULLS LAST
"""


@admin_bp.route("/entregadores/agora", methods=["GET", "OPTIONS"])
def admin_entregadores_agora():
    """Quem está online, quem está apto, e há quanto tempo sem dar sinal."""
    if request.method == "OPTIONS":
        return jsonify({}), 204
    _, user_type, error = get_user_id_from_token(request.headers.get("Authorization"))
    if error:
        return error
    if not _is_admin(user_type):
        return jsonify({"error": "Acesso negado"}), 403

    conn = get_db_connection()
    if not conn:
        return jsonify({"error": "Erro de conexão com banco"}), 500
    try:
        try:
            conn.autocommit = True  # só leitura
        except Exception:
            pass
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(_SQL_ENTREGADORES_LISTA)
            linhas = cur.fetchall()

        def iso(v):
            return v.isoformat() if v else None

        lista = []
        for r in linhas:
            faltas = []
            if not r["tem_coord"]:
                faltas.append("sem localização")
            if not r["cadastro_ok"]:
                faltas.append("cadastro incompleto")
            lista.append({
                "id": str(r["id"]),
                "nome": r["nome"] or "(sem nome)",
                "veiculo": r["vehicle_type"],
                "telefone": r["phone"],
                "online": r["online"],
                # Mesma conta do card: online E com localização E com cadastro.
                "apto": bool(r["online"] and r["tem_coord"] and r["cadastro_ok"]),
                "faltas": faltas,
                "tem_push": r["tem_push"],
                "online_desde": iso(r["online_desde"]) if r["online"] else None,
                "min_online": r["min_online"] if (r["online"] and r["online_desde"]) else None,
                "ultimo_sinal": iso(r["last_heartbeat"]),
                "min_sem_sinal": r["min_sem_sinal"],
                "ultima_posicao": iso(r["location_updated_at"]),
                "em_pausa_ate": iso(r["em_pausa_ate"]),
                "entregas_hoje": r["entregas_hoje"],
                "em_entrega": r["em_entrega"],
                "com_oferta": r["com_oferta"],
            })

        return jsonify({
            "online": [e for e in lista if e["online"]],
            "offline": [e for e in lista if not e["online"]],
        }), 200
    except Exception:
        logger.exception("Erro no /api/admin/entregadores/agora")
        return jsonify({"error": "Não foi possível carregar os entregadores"}), 500
    finally:
        conn.close()


@admin_bp.route("/alerts-summary", methods=["GET", "OPTIONS"])
def admin_alerts_summary():
    """Contadores leves pros AVISOS do admin (sino + badges do menu): tickets de
    suporte não resolvidos (e quantos AGUARDANDO resposta do admin), ocorrências
    de entrega pendentes e restaurantes aguardando aprovação. Uma chamada barata
    (só COUNTs) que o front faz em polling — cada COUNT no seu cursor, então se
    uma tabela não existir o resto ainda responde."""
    if request.method == "OPTIONS":
        return jsonify({}), 204
    _, user_type, error = get_user_id_from_token(request.headers.get("Authorization"))
    if error:
        return error
    if not _is_admin(user_type):
        return jsonify({"error": "Acesso negado"}), 403

    conn = get_db_connection()
    if not conn:
        return jsonify({"error": "Erro de conexão com banco"}), 500
    try:
        tickets_open = _safe_int(_fetchval(
            conn, "SELECT COUNT(*)::int FROM support_tickets WHERE status <> 'resolvido'", default=0))
        tickets_waiting = _safe_int(_fetchval(
            conn, "SELECT COUNT(*)::int FROM support_tickets WHERE status = 'aguardando'", default=0))
        incidents_pending = _safe_int(_fetchval(
            conn, "SELECT COUNT(*)::int FROM delivery_incidents WHERE resolution = 'pending'", default=0))
        restaurants_pending = _safe_int(_fetchval(
            conn,
            f"""SELECT COUNT(*)::int FROM {RESTAURANTS_TABLE}
                 WHERE ((approved IS NOT TRUE) OR (status='pending'))
                   AND COALESCE(active, TRUE) = TRUE""",
            default=0))
        return jsonify({
            "tickets_open": tickets_open,
            "tickets_waiting": tickets_waiting,
            "incidents_pending": incidents_pending,
            "restaurants_pending": restaurants_pending,
            "total": tickets_open + incidents_pending + restaurants_pending,
        }), 200
    except Exception:
        logger.exception("Erro no /api/admin/alerts-summary")
        return jsonify({"tickets_open": 0, "tickets_waiting": 0,
                        "incidents_pending": 0, "restaurants_pending": 0, "total": 0}), 200
    finally:
        conn.close()

@admin_bp.route("/tv/stats", methods=["GET", "OPTIONS"])
@admin_required
def admin_tv_stats():
    """Painel de TV do escritório (rota /tv do admin).

    Reaproveita o _build_dashboard_payload (KPIs, status e feed) e complementa
    com os recortes que só fazem sentido num painel ao vivo: faturamento de
    HOJE (o payload padrão é all-time) e quem está online AGORA.
    """
    if request.method == "OPTIONS":
        return jsonify({}), 204

    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "DB connection error"}), 500
    try:
        base = _build_dashboard_payload(conn, limit=8, with_operacao=True)
        k = base.get("kpis", {})

        # "Sua receita" no painel de parede é LÍQUIDA, igual ao cartão do
        # /dashboard. Mesma regra: o desconto que a plataforma bancou entra
        # (é custo real), e pedido SEM rateio nenhum fica de fora da conta —
        # ver o comentário longo em _build_dashboard_payload. Se as duas telas
        # usassem contas diferentes pro mesmo rótulo, a parede e o painel
        # mostrariam números diferentes pro Diego no mesmo minuto.
        today = _fetchrow(conn, f"""
            SELECT COALESCE(SUM(total_amount),0)        AS revenue,
                   COALESCE(SUM(comissao_plataforma),0) AS commission,
                   COALESCE(SUM(margem_frete),0)        AS margin,
                   COALESCE(SUM(desconto_clube),0)      AS club_discount,
                   COALESCE(SUM(CASE WHEN tem_rateio THEN
                         total_amount
                         - COALESCE(comissao_plataforma,0)
                         - COALESCE(margem_frete,0)
                         - COALESCE(valor_repassado_restaurante,0)
                         - COALESCE(valor_repassado_entregador,0)
                       ELSE 0 END),0)                   AS unassigned
              FROM (
                SELECT total_amount, comissao_plataforma, margem_frete, desconto_clube,
                       valor_repassado_restaurante, valor_repassado_entregador,
                       (COALESCE(comissao_plataforma,0) <> 0
                        OR COALESCE(margem_frete,0) <> 0
                        OR COALESCE(valor_repassado_restaurante,0) <> 0
                        OR COALESCE(valor_repassado_entregador,0) <> 0) AS tem_rateio
                  FROM {ORDERS_TABLE}
                 WHERE {_HOJE_SP('created_at')}
                   AND status IN ('delivered','completed')
              ) t
        """) or {}
        revenue_today = _safe_float(today.get("revenue"))
        platform_today = round(
            _safe_float(today.get("commission"))
            + _safe_float(today.get("margin"))
            + _safe_float(today.get("unassigned")), 2
        )
        club_today = round(_safe_float(today.get("club_discount")), 2)

        # "Online" não quer dizer que recebe pedido. `aptos` aplica a mesma
        # trava do motor de despacho; a diferença entre os dois é gente que
        # ligou o app e está invisível sem saber.
        ent = _fetchrow(conn, _SQL_ENTREGADORES) or {}
        deliverymen_online = _safe_int(ent.get("online"))
        deliverymen_eligible = _safe_int(ent.get("aptos"))

        restaurants_open = _safe_int(_fetchval(
            conn,
            f"SELECT COUNT(*)::int FROM {RESTAURANTS_TABLE} "
            f"WHERE is_open IS TRUE AND active IS TRUE AND approved IS TRUE",
            default=0))
        restaurants_live = _safe_int(_fetchval(
            conn,
            f"SELECT COUNT(*)::int FROM {RESTAURANTS_TABLE} "
            f"WHERE active IS TRUE AND approved IS TRUE",
            default=0))

        # Placar da base. Antes do lancamento e o unico numero que se move: e o
        # retorno das campanhas de pre-cadastro que aparece aqui, nao em pedidos.
        base_row = _fetchrow(conn, f"""
            SELECT
              (SELECT COUNT(*)::int FROM {RESTAURANTS_TABLE})   AS rest_total,
              (SELECT COUNT(*)::int FROM {DELIVERY_TABLE})      AS deliv_total,
              (SELECT COUNT(*)::int FROM {CLIENTS_TABLE})       AS cli_total,
              (SELECT COUNT(*)::int FROM {RESTAURANTS_TABLE}
                WHERE {_HOJE_SP('created_at')})                 AS rest_hoje,
              (SELECT COUNT(*)::int FROM {DELIVERY_TABLE}
                WHERE {_HOJE_SP('created_at')})                 AS deliv_hoje
        """) or {}

        return jsonify({"status": "success", "data": {
            "ordersToday":          k.get("ordersToday", 0),
            "ordersInProgress":     k.get("ordersInProgress", 0),
            "revenueToday":         revenue_today,
            "platformRevenueToday": platform_today,
            # Chave nova: quanto do dia saiu do nosso bolso em beneficio do
            # Clube. `platformRevenueToday` ja vinha liquido (desconta, porque
            # total_amount ja vem com o desconto), mas sem dizer QUANTO era.
            "clubDiscountToday":    club_today,
            "revenueTotal":         k.get("totalRevenue", 0.0),
            "platformRevenueTotal": k.get("platformNet", k.get("platformRevenue", 0.0)),
            "deliverymenOnline":    deliverymen_online,
            "deliverymenEligible":  deliverymen_eligible,
            "deliverymenNoCoord":   _safe_int(ent.get("sem_coord")),
            "deliverymenIncomplete": _safe_int(ent.get("incompletos")),
            "restaurantsOpen":      restaurants_open,
            "restaurantsLive":      restaurants_live,

            # Pendências — o mesmo bloco do dashboard, pra TV virar painel de
            # status e não só placar. Reaproveita o `operacao` já calculado.
            "pendencias":           base.get("operacao", {}),

            # Base cadastrada (o placar do pre-lancamento)
            "restaurantsTotal":     _safe_int(base_row.get("rest_total")),
            "restaurantsPending":   k.get("restaurantsPending", 0),
            "restaurantsToday":     _safe_int(base_row.get("rest_hoje")),
            "deliverymenTotal":     _safe_int(base_row.get("deliv_total")),
            "deliverymenToday":     _safe_int(base_row.get("deliv_hoje")),
            "clientsTotal":         _safe_int(base_row.get("cli_total")),
            "clientsToday":         k.get("newClientsToday", 0),

            "chartData":            base.get("chartData", []),
            "ordersStatus":         base.get("ordersStatus", {}),
            "recentOrders":         base.get("recentOrders", []),
        }}), 200
    except Exception:
        logger.exception("Erro no /api/admin/tv/stats")
        return jsonify({"status": "error", "message": "Erro ao montar o painel"}), 500
    finally:
        conn.close()


@admin_bp.route("/overview", methods=["GET", "OPTIONS"])
@admin_required
def admin_overview():
    """Dashboard inteiro numa chamada só.

    /metrics, /revenue-series e /transactions montam o MESMO payload cada um
    por sua conta — o conjunto inteiro de queries rodava 3x por carregamento.

    Existia um `analytics_admin.py` com uma cópia paralela destas rotas em
    /api/analytics, sem nenhum chamador — apagado em 08/12/2026. Cópia
    paralela de query de DINHEIRO é armadilha: a regra muda num lado só.
    """
    if request.method == "OPTIONS":
        return jsonify({}), 204
    date_from = request.args.get("from")
    date_to   = request.args.get("to")
    limit     = int(request.args.get("limit", 20))
    # `operacao=0`: a tela de Relatórios usa esta rota pra pegar KPIs, série e
    # lista num round-trip só, mas não mostra o bloco de pendências. Sem isso
    # ela pagaria por uma query que não desenha em lugar nenhum.
    quer_operacao = (request.args.get("operacao") or "1") != "0"
    # `kpis=periodo`: os cartões passam a ser DO PERÍODO. Só a tela de
    # Relatórios pede. Sem isso o /dashboard mantém "hoje"/all-time.
    kpis_periodo = (request.args.get("kpis") or "").lower() == "periodo"
    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "DB connection error"}), 500
    try:
        p = _build_dashboard_payload(conn, date_from, date_to, limit,
                                     with_operacao=quer_operacao,
                                     kpis_periodo=kpis_periodo)
        return jsonify({"status": "success", "data": {
            "kpis": p["kpis"],
            "chartData": p["chartData"],
            "recentOrders": p["recentOrders"],
            # ordersStatus mora FORA de kpis. O front lia kpis.ordersStatus, que
            # nunca existiu — era por isso que a rosca "Pedidos por Status"
            # jamais aparecia. Aqui vai no nível certo.
            "ordersStatus": p["ordersStatus"],
            "clientsGrowth": p["clientsGrowth"],
            "operacao": p.get("operacao", {}),
        }}), 200
    finally:
        conn.close()


@admin_bp.route("/metrics", methods=["GET", "OPTIONS"])
@admin_required
def admin_metrics():
    if request.method == "OPTIONS":
        return jsonify({}), 204
    date_from = request.args.get("from")
    date_to   = request.args.get("to")
    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "DB connection error"}), 500
    try:
        data = _build_dashboard_payload(conn, date_from, date_to)
        return jsonify({"status": "success", "data": data["kpis"]}), 200
    finally:
        conn.close()

@admin_bp.route("/revenue-series", methods=["GET", "OPTIONS"])
@admin_required
def admin_revenue_series():
    if request.method == "OPTIONS":
        return jsonify({}), 204
    date_from = request.args.get("from")
    date_to   = request.args.get("to")
    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "DB connection error"}), 500
    try:
        data = _build_dashboard_payload(conn, date_from, date_to)
        return jsonify({"status": "success", "data": data["chartData"]}), 200
    finally:
        conn.close()

@admin_bp.route("/reports/export", methods=["GET", "OPTIONS"])
@admin_required
def admin_reports_export():
    """CSV dos pedidos do período (from/to em YYYY-MM-DD, dias no fuso de SP).

    O botão "Exportar CSV" da tela de Relatórios chamava esta rota desde
    sempre, mas ela nunca existiu — dava 404 "Endpoint não encontrado".
    Formato pensado pro Excel pt-BR: separador ';', BOM UTF-8 (acentos) e
    valores monetários com vírgula decimal.
    """
    if request.method == "OPTIONS":
        return jsonify({}), 204
    date_from = request.args.get("from")
    date_to = request.args.get("to")
    # 'orders' = uma linha por pedido. 'resumo' = uma linha por parceiro no
    # período, que é o formato que o contador usa pra conferir NFS-e.
    # 'repasses' = uma linha por PIX enviado, com chave e documento de quem
    # recebeu. Pedido e repasse sao documentos contabeis diferentes: o pedido
    # diz o que foi vendido, o repasse diz pra ONDE o dinheiro saiu.
    scope = (request.args.get("scope") or "orders").lower()
    if scope not in ("orders", "resumo", "repasses"):
        scope = "orders"
    # ⚠️ PEDIDO CANCELADO FICAVA NO CSV com o valor cheio. Quem abre a planilha
    # sem ler status por status soma receita que nunca existiu — e é um número
    # que vai pra declaração. Agora cancelado SAI por padrão, e quem quiser a
    # base crua pede de propósito.
    incluir_cancelados = (request.args.get("cancelados") or "").lower() in ("1", "true", "sim")

    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "DB connection error"}), 500
    try:
        # ------------------------------------------------------------------
        # SCOPE 'repasses' — uma linha por PIX, com chave e documento.
        #
        # Sai antes do resto porque é outro documento: as outras duas planilhas
        # partem do PEDIDO (o que foi vendido), esta parte do REPASSE (pra onde
        # o dinheiro saiu). O rodapé de receita não se aplica.
        #
        # ⚠️ A chave PIX e o documento vêm do PERFIL, ou seja, é o cadastro de
        # HOJE — não uma cópia congelada no momento do pagamento. Se o parceiro
        # trocar a chave, a planilha de um repasse antigo passa a mostrar a
        # chave nova. Quem amarra o pagamento de verdade é a `referencia` (o id
        # da transferência no Asaas). Está escrito no rodapé do arquivo.
        #
        # ⚠️ `restaurant_profiles.cnpj` está VAZIO em todas as lojas. Por isso
        # o documento cai pra chave PIX quando o tipo dela é CNPJ ou CPF — que
        # é o caso de todas as lojas hoje.
        if scope == "repasses":
            w_rep, p_rep = ["p.archived_at IS NULL"], []
            if date_from:
                w_rep.append("(COALESCE(p.payment_date, p.updated_at, p.created_at) "
                             "AT TIME ZONE 'America/Sao_Paulo')::date >= %s")
                p_rep.append(date_from)
            if date_to:
                w_rep.append("(COALESCE(p.payment_date, p.updated_at, p.created_at) "
                             "AT TIME ZONE 'America/Sao_Paulo')::date <= %s")
                p_rep.append(date_to)

            rows_rep = _fetchall(conn, f"""
                SELECT to_char(COALESCE(p.payment_date, p.updated_at, p.created_at)
                               AT TIME ZONE 'America/Sao_Paulo', 'DD/MM/YYYY HH24:MI') AS data,
                       CASE p.partner_type WHEN 'restaurant' THEN 'Loja'
                                           WHEN 'delivery'   THEN 'Entregador'
                                           ELSE p.partner_type END                     AS tipo,
                       COALESCE(rp.restaurant_name,
                                NULLIF(TRIM(COALESCE(dp.first_name,'') || ' ' ||
                                            COALESCE(dp.last_name,'')), ''), '')       AS recebedor,
                       COALESCE(NULLIF(rp.cnpj,''), NULLIF(dp.cpf,''),
                                CASE WHEN COALESCE(rp.pix_key_type, dp.pix_key_type)
                                          IN ('CNPJ','CPF')
                                     THEN COALESCE(rp.pix_key, dp.pix_key) END, '')    AS documento,
                       COALESCE(rp.pix_key, dp.pix_key, '')                            AS chave_pix,
                       COALESCE(rp.pix_key_type, dp.pix_key_type, '')                  AS tipo_chave,
                       p.status,
                       COALESCE(p.payment_method, p.method, '')                        AS metodo,
                       COALESCE(p.payment_ref, p.external_ref, '')                     AS referencia,
                       COALESCE(p.total_gross, 0)                                      AS bruto,
                       COALESCE(p.commission_fee, 0)                                   AS comissao_retida,
                       COALESCE(p.cash_debt_deducted, 0)                               AS abatido_dinheiro,
                       COALESCE(p.amount, 0)                                           AS valor_pago,
                       to_char(p.period_start AT TIME ZONE 'America/Sao_Paulo', 'DD/MM/YYYY') AS periodo_de,
                       to_char(p.period_end   AT TIME ZONE 'America/Sao_Paulo', 'DD/MM/YYYY') AS periodo_ate
                  FROM payouts p
                  LEFT JOIN restaurant_profiles rp
                         ON rp.id = p.partner_id AND p.partner_type = 'restaurant'
                  LEFT JOIN delivery_profiles dp
                         ON dp.id = p.partner_id AND p.partner_type = 'delivery'
                 WHERE {" AND ".join(w_rep)}
                 ORDER BY COALESCE(p.payment_date, p.updated_at, p.created_at)
            """, tuple(p_rep))

            cab = ["data", "tipo", "recebedor", "documento", "chave_pix", "tipo_chave",
                   "status", "metodo", "referencia", "bruto", "comissao_retida",
                   "abatido_dinheiro", "valor_pago", "periodo_de", "periodo_ate"]
            dinheiro = {"bruto", "comissao_retida", "abatido_dinheiro", "valor_pago"}

            def _br_rep(v):
                return f"{float(v or 0):.2f}".replace(".", ",")

            buf = io.StringIO()
            wr = csv.writer(buf, delimiter=";", lineterminator="\r\n")
            wr.writerow(cab)
            for r in rows_rep:
                wr.writerow([(_br_rep(r.get(h)) if h in dinheiro else (r.get(h) or ""))
                             for h in cab])

            pagos = [r for r in rows_rep if (r.get("status") or "") == "paid"]
            tot_pago = sum(float(r.get("valor_pago") or 0) for r in pagos)
            tot_aberto = sum(float(r.get("valor_pago") or 0) for r in rows_rep
                             if (r.get("status") or "") in ("pending", "pending_transfer"))

            wr.writerow([])
            wr.writerow(["RESUMO DOS REPASSES", f"{date_from or 'inicio'} a {date_to or 'hoje'}"])
            wr.writerow(["Repasses PAGOS", len(pagos), _br_rep(tot_pago)])
            wr.writerow(["Ainda EM ABERTO", len(rows_rep) - len(pagos), _br_rep(tot_aberto)])
            wr.writerow([])
            wr.writerow(["Isto NAO e despesa da Inksa: e repasse de dinheiro de terceiros"])
            wr.writerow(["que passou pela plataforma. A despesa/receita esta na outra planilha."])
            wr.writerow([])
            wr.writerow(["A chave PIX e o documento vem do CADASTRO DE HOJE, nao de uma copia"])
            wr.writerow(["congelada na hora do pagamento. Quem amarra o pagamento e a coluna"])
            wr.writerow(["'referencia' (id da transferencia no provedor)."])

            # ⚠️ AVISO QUE PRECISA ESTAR NO ARQUIVO, nao so na tela: quem le
            # este CSV e o contador, e ele nao ve a tela.
            antigos = [r for r in rows_rep
                       if r.get("tipo") == "Loja"
                       and float(r.get("comissao_retida") or 0) > 0]
            if antigos:
                wr.writerow([])
                wr.writerow(["ATENCAO as colunas 'bruto' e 'comissao_retida' deste arquivo."])
                wr.writerow(["Repasse criado ate 08/12/2026 gravou uma comissao RECONSTRUIDA a"])
                wr.writerow(["15% quando a comissao real do pedido era ZERO (Parceiro"])
                wr.writerow(["Embaixador). O 'valor_pago' SEMPRE esteve correto; o que estava"])
                wr.writerow(["errado era so o detalhamento. Para esses repasses, considere"])
                wr.writerow(["bruto = valor_pago e comissao_retida = 0,00."])
                wr.writerow(["Linhas afetadas neste periodo", len(antigos)])

            fname = (f"inksa_repasses_pix_{date_from or 'inicio'}_a_{date_to or 'hoje'}.csv")
            return Response(
                "﻿" + buf.getvalue(),
                mimetype="text/csv; charset=utf-8",
                headers={"Content-Disposition": f"attachment; filename={fname}"},
            )

        where, params = ["1=1"], []
        if date_from:
            where.append("(o.created_at AT TIME ZONE 'America/Sao_Paulo')::date >= %s")
            params.append(date_from)
        if date_to:
            where.append("(o.created_at AT TIME ZONE 'America/Sao_Paulo')::date <= %s")
            params.append(date_to)
        if not incluir_cancelados:
            where.append("o.status NOT IN ('cancelled', 'canceled', 'rejected')")

        # DINHEIRO E ONLINE SÃO EVENTOS CONTÁBEIS DIFERENTES, e misturar os dois
        # numa coluna só de "total" faz a planilha mentir:
        #
        #   ONLINE   — o dinheiro ENTRA na Inksa (Asaas), ela repassa pra loja e
        #              pro entregador e fica com a comissão. Tem entrada de caixa
        #              e tem obrigação de repasse.
        #   DINHEIRO — o dinheiro NUNCA passa pela Inksa. Quem recebe é a loja ou
        #              o entregador, na mão. A Inksa fica só com um CRÉDITO a
        #              receber (commission_debt / cash_debt), não com caixa.
        #
        # `pending_cash` entra junto porque é o status que um pedido em dinheiro
        # carrega a vida inteira — ele nunca vira 'approved'.
        tipo_sql = ("CASE WHEN COALESCE(o.payment_method,'') = 'cash' "
                    "          OR COALESCE(o.status_pagamento,'') = 'pending_cash' "
                    "     THEN 'DINHEIRO' ELSE 'ONLINE' END")

        rows_entregador = []
        if scope == "resumo":
            rows = _fetchall(conn, f"""
                SELECT COALESCE(rp.restaurant_name, '(sem parceiro)')          AS restaurante,
                       -- rp.cnpj esta VAZIO em todas as lojas; quando a chave
                       -- PIX e CNPJ/CPF ela serve de documento.
                       COALESCE(NULLIF(rp.cnpj, ''),
                                CASE WHEN rp.pix_key_type IN ('CNPJ','CPF')
                                     THEN rp.pix_key END, '')                  AS cnpj,
                       COALESCE(rp.pix_key, '')                                AS chave_pix,
                       COALESCE(rp.pix_key_type, '')                           AS tipo_chave,
                       {tipo_sql}                                              AS tipo_transacao,
                       COUNT(*)::int                                           AS pedidos,
                       SUM(COALESCE(o.total_amount, 0))                        AS total_transacionado,
                       SUM(COALESCE(o.delivery_fee, 0))                        AS frete,
                       SUM(COALESCE(o.comissao_plataforma, 0))                 AS comissao_inksa,
                       SUM(COALESCE(o.desconto_clube, 0))                      AS desconto_clube,
                       SUM(COALESCE(o.margem_frete, 0))                        AS margem_frete_inksa,
                       SUM(COALESCE(o.valor_repassado_restaurante, 0))         AS repasse_restaurante,
                       SUM(COALESCE(o.valor_repassado_entregador, 0))          AS repasse_entregador
                  FROM {ORDERS_TABLE} o
                  LEFT JOIN {RESTAURANTS_TABLE} rp ON rp.id = o.restaurant_id
                 WHERE {" AND ".join(where)}
                 GROUP BY 1, 2, 3, 4, 5
                 ORDER BY 1, 5
            """, tuple(params))
            headers = ["restaurante", "cnpj", "chave_pix", "tipo_chave",
                       "tipo_transacao", "pedidos",
                       "total_transacionado", "frete", "comissao_inksa",
                       "desconto_clube", "margem_frete_inksa",
                       "repasse_restaurante", "repasse_entregador"]
            money_cols = {"total_transacionado", "frete", "comissao_inksa",
                          "desconto_clube", "margem_frete_inksa",
                          "repasse_restaurante", "repasse_entregador"}

            # ENTREGADOR POR PESSOA, e só no resumo.
            #
            # Entregador é autônomo: o quanto cada um recebeu no período tem
            # implicação fiscal, e o contador precisa do número POR PESSOA —
            # não dá pra deduzir isso de uma coluna de soma. Mas é justamente
            # por ser dado de pessoa que ele fica AGREGADO aqui, uma linha por
            # entregador no período inteiro, e não colado em cada pedido.
            #
            # Pedido em dinheiro aparece em `recebido_em_dinheiro`: ali o
            # entregador pegou o valor na mão e passou a DEVER à plataforma
            # (cash_debt). Somar isso com o repasse seria contar duas vezes.
            rows_entregador = _fetchall(conn, f"""
                SELECT TRIM(COALESCE(dp.first_name,'') || ' ' || COALESCE(dp.last_name,'')) AS entregador,
                       COALESCE(NULLIF(dp.cpf, ''),
                                CASE WHEN dp.pix_key_type IN ('CNPJ','CPF')
                                     THEN dp.pix_key END, '')                  AS cpf,
                       COALESCE(dp.pix_key, '')                                AS chave_pix,
                       COALESCE(dp.pix_key_type, '')                           AS tipo_chave,
                       COUNT(*)::int                                           AS entregas,
                       SUM(CASE WHEN {tipo_sql} = 'ONLINE'
                                THEN COALESCE(o.valor_repassado_entregador, 0)
                                ELSE 0 END)                                    AS repasse_online,
                       SUM(CASE WHEN {tipo_sql} = 'DINHEIRO'
                                THEN COALESCE(o.total_amount, 0)
                                ELSE 0 END)                                    AS recebido_em_dinheiro
                  FROM {ORDERS_TABLE} o
                  JOIN {DELIVERY_TABLE} dp ON dp.id = o.delivery_id
                 WHERE {" AND ".join(where)}
                 GROUP BY 1, 2, 3, 4
                 ORDER BY 1
            """, tuple(params))
        else:
            rows = _fetchall(conn, f"""
                SELECT o.id::text AS id,
                       to_char(o.created_at AT TIME ZONE 'America/Sao_Paulo', 'DD/MM/YYYY HH24:MI') AS criado_em,
                       COALESCE(rp.restaurant_name, '')                       AS restaurante,
                       COALESCE(rp.cnpj, '')                                  AS cnpj,
                       o.status,
                       {tipo_sql}                                             AS tipo_transacao,
                       COALESCE(o.status_pagamento, '')                       AS status_pagamento,
                       COALESCE(o.payment_method, '')                         AS forma_pagamento,
                       COALESCE(o.total_amount_items, 0)                      AS total_itens,
                       COALESCE(o.delivery_fee, 0)                            AS frete,
                       COALESCE(o.total_amount, 0)                            AS total,
                       COALESCE(o.comissao_plataforma, 0)                     AS comissao_plataforma,
                       -- Desconto do Clube: sai da PLATAFORMA, nao da loja.
                       -- `total` ja vem liquido dele; esta coluna diz QUANTO
                       -- foi, que antes so dava pra achar subtraindo.
                       COALESCE(o.desconto_clube, 0)                          AS desconto_clube,
                       COALESCE(o.valor_repassado_restaurante, 0)             AS repasse_restaurante,
                       COALESCE(o.valor_repassado_entregador, 0)              AS repasse_entregador,
                       COALESCE(o.margem_frete, 0)                            AS margem_frete
                  FROM {ORDERS_TABLE} o
                  LEFT JOIN {RESTAURANTS_TABLE} rp ON rp.id = o.restaurant_id
                 WHERE {" AND ".join(where)}
                 ORDER BY o.created_at
            """, tuple(params))
            # SEM NOME DE PESSOA. O cliente nunca esteve aqui; o entregador
            # saiu em 05/11/2026 a pedido do Diego. Esta planilha deixa a
            # empresa e vai pra um terceiro — o contador precisa de QUANTO foi
            # repassado, não de PARA QUEM. O valor continua na coluna
            # `repasse_entregador`; o que sumiu foi só o nome.
            #
            # Se um dia o contador pedir o repasse por entregador (autônomo tem
            # implicação fiscal), isso vira um resumo agregado por pessoa, não
            # o nome colado em cada linha de pedido.
            headers = ["id", "criado_em", "restaurante", "cnpj", "status", "tipo_transacao",
                       "status_pagamento", "forma_pagamento", "total_itens", "frete",
                       "total", "comissao_plataforma", "desconto_clube",
                       "repasse_restaurante", "repasse_entregador", "margem_frete"]
            money_cols = {"total_itens", "frete", "total", "comissao_plataforma",
                          "desconto_clube", "repasse_restaurante",
                          "repasse_entregador", "margem_frete"}

        def _br(valor):
            return f"{float(valor or 0):.2f}".replace(".", ",")

        buf = io.StringIO()
        writer = csv.writer(buf, delimiter=";", lineterminator="\r\n")
        writer.writerow(headers)
        for r in rows:
            writer.writerow([
                (_br(r.get(h)) if h in money_cols else r.get(h, ""))
                for h in headers
            ])

        # ------------------------------------------------------------------
        # O BLOCO QUE O CONTADOR LÊ PRIMEIRO.
        #
        # Sem ele a planilha entrega só o "total" e alguém soma essa coluna
        # achando que é o faturamento da Inksa. NÃO É: a maior parte daquele
        # dinheiro passa pela plataforma e vai pro restaurante e pro
        # entregador. Receita da Inksa é comissão + margem do frete; o resto é
        # repasse de terceiros. Declarar o transacionado como receita é pagar
        # imposto sobre dinheiro dos outros.
        # ------------------------------------------------------------------
        if rows_entregador:
            writer.writerow([])
            writer.writerow(["POR ENTREGADOR (autonomo) — repasse no periodo"])
            cab_e = ["entregador", "cpf", "chave_pix", "tipo_chave", "entregas",
                     "repasse_online", "recebido_em_dinheiro"]
            writer.writerow(cab_e)
            for r in rows_entregador:
                writer.writerow([
                    (_br(r.get(h)) if h in ("repasse_online", "recebido_em_dinheiro")
                     else r.get(h, ""))
                    for h in cab_e
                ])
            writer.writerow(["", "", "", "", "",
                             "o que a Inksa PAGOU",
                             "o que ele pegou na mao (vira divida dele)"])

        def _soma(*chaves, tipo=None):
            t = 0.0
            for r in rows:
                if tipo and (r.get("tipo_transacao") or "") != tipo:
                    continue
                for k in chaves:
                    if k in r:
                        t += float(r.get(k) or 0)
            return t

        comissao = _soma("comissao_plataforma", "comissao_inksa")
        margem = _soma("margem_frete", "margem_frete_inksa")
        rep_rest = _soma("repasse_restaurante")
        rep_entr = _soma("repasse_entregador")
        transacionado = _soma("total", "total_transacionado")
        trans_online = _soma("total", "total_transacionado", tipo="ONLINE")
        trans_dinheiro = _soma("total", "total_transacionado", tipo="DINHEIRO")
        com_online = _soma("comissao_plataforma", "comissao_inksa", tipo="ONLINE")
        com_dinheiro = _soma("comissao_plataforma", "comissao_inksa", tipo="DINHEIRO")

        writer.writerow([])
        writer.writerow(["RESUMO DO PERIODO", f"{date_from or 'inicio'} a {date_to or 'hoje'}"])
        writer.writerow(["Pedidos considerados",
                         len(rows) if scope == "orders" else int(_soma("pedidos"))])
        writer.writerow(["Cancelados incluidos?", "SIM" if incluir_cancelados else "NAO"])
        writer.writerow([])
        # DIFERENCA NAO ATRIBUIDA.
        #
        # O que o cliente pagou menos tudo que foi atribuido a alguem. Se der
        # NEGATIVO, a plataforma bancou a diferenca e nao existe coluna no
        # pedido pra isso: desconto do Clube (nivel Prata = 2% do subtotal),
        # cupom da plataforma, frete gratis de indicacao. Sem esta linha o
        # contador soma comissao + margem e acha que foi o que sobrou.
        nao_atribuido = round(transacionado - (comissao + margem + rep_rest + rep_entr), 2)

        writer.writerow(["RECEITA DA INKSA (e so isto)"])
        writer.writerow(["  Comissao da plataforma", _br(comissao)])
        writer.writerow(["  Margem do frete", _br(margem)])
        writer.writerow(["  TOTAL DE RECEITA", _br(comissao + margem)])
        if abs(nao_atribuido) >= 0.01:
            writer.writerow([])
            writer.writerow(["  Diferenca nao atribuida", _br(nao_atribuido)])
            writer.writerow(["  Negativo = a plataforma bancou (desconto do Clube, cupom da"])
            writer.writerow(["  plataforma, frete gratis de indicacao). Isso NAO tem coluna no"])
            writer.writerow(["  pedido: sai da conta 'o que o cliente pagou' menos a soma dos"])
            writer.writerow(["  repasses. Positivo = pedido com split incompleto, conferir."])
            writer.writerow(["  RESULTADO REAL DO PERIODO", _br(comissao + margem + nao_atribuido)])
        writer.writerow([])
        writer.writerow(["REPASSE A TERCEIROS (nao e receita da Inksa)"])
        writer.writerow(["  Repassado aos restaurantes", _br(rep_rest)])
        writer.writerow(["  Repassado aos entregadores", _br(rep_entr)])
        writer.writerow(["  TOTAL REPASSADO", _br(rep_rest + rep_entr)])
        writer.writerow([])
        # ONLINE x DINHEIRO: o corte que mais confunde quem fecha o mes.
        writer.writerow(["ONLINE x DINHEIRO (eventos contabeis diferentes)"])
        writer.writerow(["  Transacionado ONLINE (entrou na Inksa)", _br(trans_online)])
        writer.writerow(["    comissao desse total (recebida)", _br(com_online)])
        writer.writerow(["  Transacionado em DINHEIRO (nao passou pela Inksa)", _br(trans_dinheiro)])
        writer.writerow(["    comissao desse total (a RECEBER)", _br(com_dinheiro)])
        writer.writerow(["  No pedido em dinheiro o cliente paga na mao da loja ou do"])
        writer.writerow(["  entregador. A Inksa nao tem caixa disso — tem credito a receber."])
        writer.writerow([])
        writer.writerow(["Valor transacionado (GMV)", _br(transacionado)])
        writer.writerow(["ATENCAO: o valor transacionado NAO e faturamento da Inksa."])
        writer.writerow(["A receita a declarar e a comissao + a margem do frete."])

        sufixo = {"resumo": "resumo_parceiro",
                  "repasses": "repasses_pix"}.get(scope, "pedidos")
        fname = f"inksa_{sufixo}_{date_from or 'inicio'}_a_{date_to or 'hoje'}.csv"
        return Response(
            "﻿" + buf.getvalue(),  # BOM: Excel pt-BR abre os acentos certos
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": f"attachment; filename={fname}"},
        )
    except Exception:
        logger.exception("Erro ao gerar o export CSV")
        return jsonify({"status": "error", "message": "Erro ao gerar o CSV"}), 500
    finally:
        conn.close()


@admin_bp.route("/user-metrics", methods=["GET", "OPTIONS"])
@admin_required
def admin_user_metrics():
    """Métricas agregadas de usuários: totais por tipo, ativos, novos cadastros."""
    if request.method == "OPTIONS":
        return jsonify({}), 204
    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "DB connection error"}), 500
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            # Tipo de usuário vem de public.users (fonte autoritativa usada no
            # resto do app); auth.users.raw_user_meta_data->>'user_type' é NULL
            # para alguns cadastros (ex.: admins), o que zerava o card.
            cur.execute("""
                SELECT
                  COUNT(*) AS total,
                  COUNT(*) FILTER (WHERE COALESCE(pu.user_type, au.raw_user_meta_data->>'user_type') = 'client') AS clientes,
                  COUNT(*) FILTER (WHERE COALESCE(pu.user_type, au.raw_user_meta_data->>'user_type') = 'restaurant') AS restaurantes,
                  COUNT(*) FILTER (WHERE COALESCE(pu.user_type, au.raw_user_meta_data->>'user_type') = 'delivery') AS entregadores,
                  COUNT(*) FILTER (WHERE COALESCE(pu.user_type, au.raw_user_meta_data->>'user_type') = 'admin') AS admins,
                  COUNT(*) FILTER (WHERE au.last_sign_in_at > NOW() - INTERVAL '15 minutes') AS online_agora,
                  COUNT(*) FILTER (WHERE au.last_sign_in_at > NOW() - INTERVAL '24 hours') AS ativos_24h,
                  COUNT(*) FILTER (WHERE au.last_sign_in_at > NOW() - INTERVAL '7 days') AS ativos_7d,
                  COUNT(*) FILTER (WHERE au.created_at > NOW() - INTERVAL '24 hours') AS novos_24h,
                  COUNT(*) FILTER (WHERE au.created_at > NOW() - INTERVAL '7 days') AS novos_7d,
                  COUNT(*) FILTER (WHERE au.created_at > NOW() - INTERVAL '30 days') AS novos_30d
                FROM auth.users au
                LEFT JOIN public.users pu ON pu.id = au.id
                WHERE au.deleted_at IS NULL;
            """)
            totals = dict(cur.fetchone())

            cur.execute("""
                SELECT
                  TO_CHAR((created_at AT TIME ZONE 'America/Sao_Paulo')::date, 'YYYY-MM-DD') AS dia,
                  TO_CHAR((created_at AT TIME ZONE 'America/Sao_Paulo')::date, 'DD/MM') AS rotulo,
                  COUNT(*) AS qtd
                FROM auth.users
                WHERE deleted_at IS NULL
                  AND created_at > NOW() - INTERVAL '14 days'
                GROUP BY 1, 2
                ORDER BY 1 ASC;
            """)
            serie = [dict(r) for r in cur.fetchall()]

            cur.execute("""
                SELECT
                  au.email,
                  COALESCE(pu.user_type, au.raw_user_meta_data->>'user_type') AS tipo,
                  TO_CHAR(au.created_at AT TIME ZONE 'America/Sao_Paulo', 'YYYY-MM-DD"T"HH24:MI:SS') AS criado_em,
                  TO_CHAR(au.last_sign_in_at AT TIME ZONE 'America/Sao_Paulo', 'YYYY-MM-DD"T"HH24:MI:SS') AS ultimo_login
                FROM auth.users au
                LEFT JOIN public.users pu ON pu.id = au.id
                WHERE au.deleted_at IS NULL
                ORDER BY au.created_at DESC
                LIMIT 10;
            """)
            recentes = [dict(r) for r in cur.fetchall()]

            return jsonify({
                "status": "success",
                "data": {
                    "totals": totals,
                    "registros_por_dia": serie,
                    "cadastros_recentes": recentes,
                }
            }), 200
    except Exception:
        logger.exception("Erro em admin_user_metrics")
        return jsonify({"status": "error", "message": "Erro ao buscar métricas"}), 500
    finally:
        conn.close()


@admin_bp.route("/transactions", methods=["GET", "OPTIONS"])
@admin_required
def admin_transactions():
    if request.method == "OPTIONS":
        return jsonify({}), 204
    date_from = request.args.get("from")
    date_to   = request.args.get("to")
    limit     = int(request.args.get("limit", 20))
    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "DB connection error"}), 500
    try:
        data = _build_dashboard_payload(conn, date_from, date_to, limit=limit)
        return jsonify({"status": "success", "data": data["recentOrders"]}), 200
    finally:
        conn.close()

# --------- Profile ---------

@admin_bp.route("/profile", methods=["GET"])
@admin_required
def get_admin_profile():
    token = _extract_bearer_token(request.headers.get("Authorization"))
    try:
        user_resp = supabase.auth.get_user(token)
        user = getattr(user_resp, "user", None)
        if not user:
            return jsonify({"status": "error", "message": "Usuário não encontrado"}), 404

        user_id = str(user.id)
        email = user.email

        conn = get_db_connection()
        if not conn:
            return jsonify({"status": "error", "message": "Erro de conexão"}), 500

        try:
            user_row = _fetchrow(conn, "SELECT user_type, created_at FROM users WHERE id = %s", (user_id,))
            extra = _fetchrow(conn, "SELECT name, cargo, phone, avatar_url FROM admin_profiles WHERE user_id = %s", (user_id,)) or {}
            recent_logs = _fetchall(conn, """
                SELECT timestamp, action, details
                  FROM admin_logs
                 WHERE admin = %s
              ORDER BY timestamp DESC
                 LIMIT 10
            """, (email,))

            profile = {
                "id": user_id,
                "email": email,
                "user_type": user_row.get("user_type", "admin") if user_row else "admin",
                "created_at": user_row["created_at"].isoformat() if user_row and user_row.get("created_at") else None,
                "name": extra.get("name"),
                "cargo": extra.get("cargo"),
                "phone": extra.get("phone"),
                "avatar_url": extra.get("avatar_url"),
                "recent_actions": [
                    {
                        "timestamp": r["timestamp"].isoformat() if r.get("timestamp") else None,
                        "action": r.get("action"),
                        "details": (r.get("details") or "")[:120],
                    }
                    for r in recent_logs
                ],
            }
            return jsonify({"status": "success", "data": profile}), 200
        finally:
            conn.close()
    except Exception as e:
        logger.exception("Erro em get_admin_profile")
        return jsonify({"status": "error", "message": str(e)}), 500


@admin_bp.route("/profile", methods=["PUT"])
@admin_required
def update_admin_profile():
    data = request.get_json() or {}
    name = (data.get("name") or "").strip() or None
    cargo = (data.get("cargo") or "").strip() or None
    phone = (data.get("phone") or "").strip() or None

    token = _extract_bearer_token(request.headers.get("Authorization"))
    try:
        user_resp = supabase.auth.get_user(token)
        user = getattr(user_resp, "user", None)
        if not user:
            return jsonify({"status": "error", "message": "Usuário não encontrado"}), 404

        user_id = str(user.id)
        conn = get_db_connection()
        if not conn:
            return jsonify({"status": "error", "message": "Erro de conexão"}), 500
        try:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO admin_profiles (user_id, name, cargo, phone, updated_at)
                    VALUES (%s, %s, %s, %s, NOW())
                    ON CONFLICT (user_id) DO UPDATE
                        SET name = EXCLUDED.name,
                            cargo = EXCLUDED.cargo,
                            phone = EXCLUDED.phone,
                            updated_at = NOW()
                """, (user_id, name, cargo, phone))
            conn.commit()
            log_admin_action_auto("UpdateProfile", f"Atualizou perfil: nome={name}, cargo={cargo}")
            return jsonify({"status": "success", "data": {"name": name, "cargo": cargo, "phone": phone}}), 200
        finally:
            conn.close()
    except Exception as e:
        logger.exception("Erro em update_admin_profile")
        return jsonify({"status": "error", "message": str(e)}), 500


@admin_bp.route("/profile/avatar", methods=["POST"])
@admin_required
def upload_admin_avatar():
    if "avatar" not in request.files:
        return jsonify({"status": "error", "message": "Nenhum arquivo enviado"}), 400

    file = request.files["avatar"]
    if not file or file.filename == "":
        return jsonify({"status": "error", "message": "Arquivo inválido"}), 400

    ext = file.filename.rsplit(".", 1)[-1].lower() if "." in file.filename else "png"
    if ext not in {"png", "jpg", "jpeg", "gif", "webp"}:
        return jsonify({"status": "error", "message": "Tipo de arquivo não permitido"}), 400

    file.seek(0, 2)
    size = file.tell()
    file.seek(0)
    if size > 5 * 1024 * 1024:
        return jsonify({"status": "error", "message": "Arquivo muito grande (máx 5MB)"}), 400

    token = _extract_bearer_token(request.headers.get("Authorization"))
    try:
        user_resp = supabase.auth.get_user(token)
        user = getattr(user_resp, "user", None)
        if not user:
            return jsonify({"status": "error", "message": "Usuário não encontrado"}), 404

        user_id = str(user.id)
        import uuid as _uuid
        filename = f"admin_{user_id}_{_uuid.uuid4().hex}.{ext}"

        # utils/storage: a chave de serviço vai em toda chamada. O cliente
        # Supabase carrega sessão que muda conforme quem logou no worker —
        # ver o cabeçalho de utils/storage.py.
        avatar_url = storage_upload("banner-images", filename, file.read(),
                                    content_type=f"image/{ext}")

        conn = get_db_connection()
        if not conn:
            return jsonify({"status": "error", "message": "Erro de conexão"}), 500
        try:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO admin_profiles (user_id, avatar_url, updated_at)
                    VALUES (%s, %s, NOW())
                    ON CONFLICT (user_id) DO UPDATE
                        SET avatar_url = EXCLUDED.avatar_url,
                            updated_at = NOW()
                """, (user_id, avatar_url))
            conn.commit()
            log_admin_action_auto("UpdateAvatar", "Admin atualizou foto de perfil")
            return jsonify({"status": "success", "data": {"avatar_url": avatar_url}}), 200
        finally:
            conn.close()
    except Exception as e:
        logger.exception("Erro em upload_admin_avatar")
        return jsonify({"status": "error", "message": str(e)}), 500
    except Exception as e:
        logger.exception("Erro em get_admin_profile")
        return jsonify({"status": "error", "message": str(e)}), 500


@admin_bp.route("/profile/change-password", methods=["POST"])
@admin_required
def change_admin_password():
    data = request.get_json() or {}
    new_password = (data.get("new_password") or "").strip()

    if len(new_password) < 6:
        return jsonify({"status": "error", "message": "A senha deve ter pelo menos 6 caracteres"}), 400

    token = _extract_bearer_token(request.headers.get("Authorization"))
    try:
        user_resp = supabase.auth.get_user(token)
        user = getattr(user_resp, "user", None)
        if not user:
            return jsonify({"status": "error", "message": "Usuário não encontrado"}), 404

        r = gotrue_admin("PUT", f"users/{user.id}", {"password": new_password})
        if r.status_code not in (200, 204):
            logger.error("Admin trocar senha: GoTrue %s — %s", r.status_code, (r.text or "")[:300])
            return jsonify({"status": "error", "message": "Não foi possível alterar a senha"}), 502
        log_admin_action_auto("ChangePassword", "Admin alterou sua senha")
        return jsonify({"status": "success", "message": "Senha alterada com sucesso"}), 200
    except Exception as e:
        logger.exception("Erro ao alterar senha do admin")
        return jsonify({"status": "error", "message": str(e)}), 500


# --------- Admins management ---------

@admin_bp.route("/admins", methods=["GET"])
@admin_required
def list_admins():
    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Erro de conexão"}), 500
    try:
        rows = _fetchall(conn, """
            SELECT id, email, user_type, created_at
              FROM users
             WHERE user_type = 'admin'
          ORDER BY created_at DESC
        """)
        result = [
            {
                "id": str(r.get("id")),
                "email": r.get("email") or "",
                "user_type": r.get("user_type"),
                "role": "Administrador",
                "status": "active",
                "created_at": r["created_at"].isoformat() if r.get("created_at") else None,
            }
            for r in rows
        ]
        return jsonify({"status": "success", "data": result}), 200
    except Exception as e:
        logger.exception("Erro em list_admins")
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        conn.close()


@admin_bp.route("/admins", methods=["POST"])
@admin_required
def create_admin():
    data = request.get_json() or {}
    email = (data.get("email") or "").strip().lower()

    if not email:
        return jsonify({"status": "error", "message": "Email é obrigatório"}), 400

    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Erro de conexão"}), 500

    try:
        existing = _fetchrow(conn, "SELECT id FROM users WHERE email = %s", (email,))
        if existing:
            return jsonify({"status": "error", "message": "Já existe um usuário com esse email"}), 409

        result = supabase_admin.auth.admin.invite_user_by_email(email)
        invited_user = getattr(result, "user", None)
        if not invited_user:
            return jsonify({"status": "error", "message": "Falha ao enviar convite"}), 500

        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO users (id, email, user_type)
                   VALUES (%s, %s, 'admin')
                   ON CONFLICT (id) DO UPDATE SET user_type = 'admin'""",
                (str(invited_user.id), email),
            )
            conn.commit()

        log_admin_action_auto("InviteAdmin", f"Convidou novo admin: {email}")

        return jsonify({
            "status": "success",
            "message": f"Convite enviado para {email}",
            "data": {"id": str(invited_user.id), "email": email, "status": "invited"},
        }), 201
    except Exception as e:
        logger.exception("Erro ao criar admin")
        try: conn.rollback()
        except Exception: pass
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        conn.close()


# --------- Ocorrências de entrega ---------
@admin_bp.route("/incidents", methods=["GET"])
@admin_required
def list_delivery_incidents():
    """Lista ocorrências de entrega para a equipe tratar."""
    resolution = (request.args.get("resolution") or "").strip()
    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Erro de conexão"}), 500
    try:
        where, params = "", []
        if resolution:
            where = "WHERE di.resolution = %s"
            params.append(resolution)
        rows = _fetchall(conn, f"""
            SELECT di.id, di.order_id, di.delivery_id, di.reason, di.notes, di.photo_url,
                   di.contact_attempts, di.resolution, di.outcome,
                   di.fault, di.refund_amount, di.refund_status, di.created_at, di.resolved_at,
                   di.return_code, di.return_confirmed_at, di.courier_charge, di.auto_decided,
                   o.total_amount, o.status AS order_status,
                   COALESCE(cp.first_name || ' ' || cp.last_name, '') AS client_name,
                   cp.phone AS client_phone,
                   COALESCE(dp.first_name || ' ' || dp.last_name, '') AS courier_name,
                   dp.phone AS courier_phone
              FROM delivery_incidents di
              LEFT JOIN orders o ON o.id = di.order_id
              LEFT JOIN client_profiles cp ON cp.user_id = o.client_id
              LEFT JOIN delivery_profiles dp ON dp.user_id = di.delivery_id
             {where}
          ORDER BY di.created_at DESC
             LIMIT 200
        """, params)
        result = [{
            "id": str(r.get("id")),
            "order_id": str(r.get("order_id")) if r.get("order_id") else None,
            "reason": r.get("reason"),
            "notes": r.get("notes"),
            "photo_url": r.get("photo_url"),
            "contact_attempts": r.get("contact_attempts"),
            "resolution": r.get("resolution"),
            "outcome": r.get("outcome"),
            "fault": r.get("fault"),
            "refund_amount": _safe_float(r.get("refund_amount")),
            "refund_status": r.get("refund_status"),
            "return_code": r.get("return_code"),
            "return_confirmed_at": r["return_confirmed_at"].isoformat() if r.get("return_confirmed_at") else None,
            "courier_charge": _safe_float(r.get("courier_charge")),
            "auto_decided": bool(r.get("auto_decided")),
            "order_status": r.get("order_status"),
            "total_amount": _safe_float(r.get("total_amount")),
            "client_name": (r.get("client_name") or "").strip(),
            "client_phone": r.get("client_phone"),
            "courier_name": (r.get("courier_name") or "").strip(),
            "courier_phone": r.get("courier_phone"),
            "created_at": r["created_at"].isoformat() if r.get("created_at") else None,
            "resolved_at": r["resolved_at"].isoformat() if r.get("resolved_at") else None,
        } for r in rows]
        return jsonify({"status": "success", "data": result}), 200
    except Exception as e:
        logger.exception("Erro em list_delivery_incidents")
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        conn.close()


_INCIDENT_RESOLUTIONS = {"pending", "returned", "discarded", "refunded", "retry", "closed"}

@admin_bp.route("/incidents/<uuid:incident_id>/resolve", methods=["POST"])
@admin_required
def resolve_delivery_incident(incident_id):
    """Define a resolução de uma ocorrência (retornado, reembolsado, etc.)."""
    data = request.get_json() or {}
    resolution = (data.get("resolution") or "").strip()
    if resolution not in _INCIDENT_RESOLUTIONS:
        return jsonify({"status": "error", "message": "Resolução inválida"}), 400
    note = (data.get("note") or "").strip()
    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Erro de conexão"}), 500
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            if note:
                cur.execute(
                    "UPDATE delivery_incidents SET resolution = %s, resolved_at = NOW(), "
                    "notes = COALESCE(notes,'') || %s WHERE id = %s RETURNING id",
                    (resolution, f"\n[admin] {note}", str(incident_id)),
                )
            else:
                cur.execute(
                    "UPDATE delivery_incidents SET resolution = %s, resolved_at = NOW() WHERE id = %s RETURNING id",
                    (resolution, str(incident_id)),
                )
            row = cur.fetchone()
            conn.commit()
            if not row:
                return jsonify({"status": "error", "message": "Ocorrência não encontrada"}), 404
        return jsonify({"status": "success", "message": "Ocorrência atualizada"}), 200
    except Exception as e:
        logger.exception("Erro em resolve_delivery_incident")
        try: conn.rollback()
        except Exception: pass
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        conn.close()


@admin_bp.route("/incidents/<uuid:incident_id>/charge-courier", methods=["POST"])
@admin_required
def charge_incident_courier(incident_id):
    """Desconta um valor do entregador por uma ocorrência (culpa dele): lança na
    dívida (delivery_profiles.cash_debt), abatida do próximo repasse online. Quem
    decide se cabe e quanto é o admin, caso a caso. Idempotente por ocorrência."""
    data = request.get_json() or {}
    try:
        amount = round(float(data.get("amount") or 0), 2)
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "Valor inválido"}), 400
    if amount <= 0:
        return jsonify({"status": "error", "message": "Informe um valor maior que zero"}), 400
    note = (data.get("note") or "").strip()
    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Erro de conexão"}), 500
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("SELECT delivery_id, courier_charge FROM delivery_incidents WHERE id = %s", (str(incident_id),))
            inc = cur.fetchone()
            if not inc:
                return jsonify({"status": "error", "message": "Ocorrência não encontrada"}), 404
            if not inc["delivery_id"]:
                return jsonify({"status": "error", "message": "Ocorrência sem entregador atribuído"}), 400
            if float(inc["courier_charge"] or 0) > 0:
                return jsonify({"status": "error", "message": "Este entregador já foi descontado nesta ocorrência"}), 400
            cur.execute(
                "UPDATE delivery_profiles SET cash_debt = COALESCE(cash_debt,0) + %s WHERE id = %s RETURNING cash_debt",
                (amount, str(inc["delivery_id"])),
            )
            drow = cur.fetchone()
            if not drow:
                return jsonify({"status": "error", "message": "Entregador não encontrado"}), 404
            if note:
                cur.execute(
                    "UPDATE delivery_incidents SET courier_charge = %s, courier_charge_at = NOW(), "
                    "notes = COALESCE(notes,'') || %s WHERE id = %s",
                    (amount, f"\n[admin] desconto do entregador R${amount:.2f}: {note}", str(incident_id)),
                )
            else:
                cur.execute(
                    "UPDATE delivery_incidents SET courier_charge = %s, courier_charge_at = NOW() WHERE id = %s",
                    (amount, str(incident_id)),
                )
            conn.commit()
        return jsonify({"status": "success", "message": "Desconto lançado na dívida do entregador",
                        "new_cash_debt": float(drow["cash_debt"] or 0)}), 200
    except Exception as e:
        logger.exception("Erro em charge_incident_courier")
        try: conn.rollback()
        except Exception: pass
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        conn.close()


@admin_bp.route("/incidents/<uuid:incident_id>/refund", methods=["POST"])
@admin_required
def refund_delivery_incident(incident_id):
    """Processa o reembolso ao cliente (Mercado Pago) de uma ocorrência pendente."""
    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Erro de conexão"}), 500
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("""
                SELECT di.refund_status, di.order_id, o.id_transacao_mp, o.payment_provider
                  FROM delivery_incidents di
                  LEFT JOIN orders o ON o.id = di.order_id
                 WHERE di.id = %s
            """, (str(incident_id),))
            row = cur.fetchone()
            if not row:
                return jsonify({"status": "error", "message": "Ocorrência não encontrada"}), 404
            if row["refund_status"] == "done":
                return jsonify({"status": "error", "message": "Reembolso já processado"}), 400
            if row["refund_status"] != "pending":
                return jsonify({"status": "error", "message": "Sem reembolso pendente para esta ocorrência"}), 400
            payment_id = row["id_transacao_mp"]
            if not payment_id:
                return jsonify({"status": "error", "message": "Pedido sem transação no gateway de pagamento"}), 400

            from ..utils.gateway import refund_order_payment
            ok_refund, refund_detail = refund_order_payment(dict(row), current_app.mp_sdk)
            if not ok_refund:
                logger.error("Gateway recusou reembolso: %s", refund_detail)
                return jsonify({"status": "error", "message": "O gateway de pagamento recusou o reembolso"}), 400

            cur.execute(
                "UPDATE delivery_incidents SET refund_status = 'done', "
                "resolution = CASE WHEN resolution = 'pending' THEN 'refunded' ELSE resolution END, "
                "resolved_at = COALESCE(resolved_at, NOW()) WHERE id = %s",
                (str(incident_id),),
            )
            cur.execute(
                "UPDATE orders SET status_pagamento = 'refunded', updated_at = NOW() WHERE id = %s",
                (str(row["order_id"]),),
            )
            conn.commit()
        return jsonify({"status": "success", "message": "Reembolso processado"}), 200
    except Exception as e:
        logger.exception("Erro em refund_delivery_incident")
        try: conn.rollback()
        except Exception: pass
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        conn.close()


@admin_bp.route("/integrations/asaas/check", methods=["GET"])
@admin_required
def check_asaas_integration():
    """Testa a conexão REAL com o Asaas (não só se a variável existe).

    Existe por causa de uma armadilha concreta: o /api/health responde
    "asaas: configured" olhando apenas se ASAAS_API_KEY está setada. Quando a
    conta muda (PF→PJ, chave regerada, ambiente trocado), a variável continua lá
    e o painel segue verde — o erro só aparece pro cliente no primeiro pedido.

    Aqui a gente bate no Asaas de verdade e devolve de qual conta a chave é,
    junto com o saldo (sem saldo o PIX de repasse falha na hora de pagar).
    A chave nunca é devolvida na resposta.
    """
    from ..utils import asaas

    ok, info = asaas.check_account()
    if not ok:
        return jsonify({"status": "error", "conectado": False, **info}), 200

    saldo_ok, saldo = asaas.get_balance()
    return jsonify({
        "status": "success",
        "conectado": True,
        "conta": info,
        "saldo": saldo if saldo_ok else None,
        "payout_provider": (os.environ.get("PAYOUT_PROVIDER") or "mock").strip().lower(),
        "webhook_token_configurado": bool(os.environ.get("ASAAS_WEBHOOK_TOKEN")),
    }), 200


@admin_bp.route("/integrations/push/check", methods=["GET"])
@admin_required
def check_push_integration():
    """Diz se o push está de pé DOS DOIS LADOS: credencial no servidor e tokens no banco.

    Mesma armadilha do /integrations/asaas/check: dava pra ter tudo "certo" no
    código e nada funcionando. Do lado do aparelho, o token só existia se cinco
    coisas dessem certo em sequência; do lado do servidor, faltando o Secret
    File do Firebase o envio devolve False e ninguém acima olha esse retorno.
    Push que não sai não vira erro em lugar nenhum.
    """
    from ..services.notification_service import status_firebase

    st = status_firebase()
    conn = get_db_connection()
    try:
        tokens = {}
        for rotulo, tabela in (("clientes", CLIENTS_TABLE),
                               ("parceiros", RESTAURANTS_TABLE),
                               ("entregadores", DELIVERY_TABLE)):
            tokens[rotulo] = {
                "com_token": _safe_int(_fetchval(
                    conn, f"SELECT COUNT(*) FROM {tabela} WHERE COALESCE(fcm_token,'') <> ''", default=0)),
                "total": _safe_int(_fetchval(conn, f"SELECT COUNT(*) FROM {tabela}", default=0)),
            }
    finally:
        conn.close()

    return jsonify({
        "status": "success",
        "servidor": st,
        "aparelhos": tokens,
        "pronto": st["pode_enviar"] and any(v["com_token"] > 0 for v in tokens.values()),
    }), 200


@admin_bp.route("/integrations/push/test", methods=["POST"])
@admin_required
def test_push_send():
    """Dispara um push de teste pra um usuário e devolve o MOTIVO se falhar.

    Body: {"user_id": "<uuid>", "user_type": "client|restaurant|delivery"}
    """
    from ..services.notification_service import enviar_teste

    body = request.get_json(silent=True) or {}
    user_id = (body.get("user_id") or "").strip()
    user_type = (body.get("user_type") or "client").strip().lower()
    tabela = {"client": CLIENTS_TABLE,
              "restaurant": RESTAURANTS_TABLE,
              "delivery": DELIVERY_TABLE}.get(user_type)
    if not user_id or not tabela:
        return jsonify({"status": "error", "message": "Informe user_id e user_type válido."}), 400

    conn = get_db_connection()
    try:
        token = _fetchval(conn, f"SELECT fcm_token FROM {tabela} WHERE id = %s", (user_id,))
    finally:
        conn.close()

    if not token:
        return jsonify({"status": "error", "message": "Esse usuário não tem token salvo — o aparelho dele nunca registrou."}), 404

    # Passa o tipo pra o teste sair igual ao push real daquele perfil.
    resultado = enviar_teste(token, user_type)
    log_admin_action_auto(
        "PushTest",
        f"{user_type} {user_id} — enviado={resultado.get('enviado')} {resultado.get('erro') or ''}".strip(),
    )
    return jsonify({"status": "success" if resultado.get("enviado") else "error", **resultado}), 200


# ─────────────────────────────────────────────────────────────────────────────
# PRONTIDÃO DA PRAÇA
# Responde uma pergunta só: "se um cliente abrir o app agora, ele consegue
# pedir?" — e, quando não consegue, QUEM está faltando.
#
# Existe porque os números que importam estavam espalhados e nenhum deles
# aparecia em lugar nenhum. Dava pra ter 12 lojas "aprovadas e ativas" no
# painel e o cliente ver três, sendo uma vazia — e ninguém notava, porque o
# painel contava cadastro, não vitrine.
#
# As regras aqui são as MESMAS da listagem pública (public_restaurants.py):
# aprovada + ativa + dono ativo + COM COORDENADA. Loja sem lat/lng é escondida
# do cliente de propósito (sem coordenada não dá pra calcular frete e ela
# escaparia do filtro de raio), então ela não pode ser contada como pronta.
# ─────────────────────────────────────────────────────────────────────────────


# ── O QUE FALTA PRA COMEÇAR A VENDER / A RECEBER PEDIDO ────────────────────
# Uma função só, usada pela tela de Prontidão E pelo push que cobra o cadastro.
# Duas cópias da mesma regra é o defeito que mais mordeu este projeto: um dia
# uma muda, a outra não, e o push passa a cobrar o que já foi resolvido.
def _faltas_da_loja(l):
    faltas = []
    if not (l["aprovada"] and l["ativa"] and l["dono_ativo"]):
        faltas.append("aprovação/ativação")
    if not l["tem_coordenada"]:
        faltas.append("endereço no mapa")
    if int(l["itens"] or 0) == 0:
        faltas.append("cardápio")
    if not l["uf"]:
        faltas.append("estado (UF)")
    return faltas


def _faltas_do_entregador(e):
    faltas = []
    if not e["aprovado"]:
        faltas.append("aprovação do admin")
    if not e["tem_coordenada"]:
        # É a causa nº1 de "estou online e não chega nada": o filtro de raio
        # precisa saber onde ele está.
        faltas.append("endereço no mapa")
    if not e["veiculo"]:
        # O filtro de carga é fail-closed pra veículo desconhecido: sem isso
        # ele não recebe pedido NENHUM, e em silêncio.
        faltas.append("tipo de veículo")
    if not e["telefone"]:
        faltas.append("telefone")
    if not e["cpf"]:
        faltas.append("CPF")
    return faltas


@admin_bp.route("/prontidao", methods=["GET"])
@admin_required
def readiness():
    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Banco indisponível."}), 500
    try:
        lojas = _fetchall(conn, """
            SELECT rp.id AS id,
                   rp.restaurant_name AS nome,
                   NULLIF(TRIM(rp.address_city), '')  AS cidade,
                   UPPER(NULLIF(TRIM(rp.address_state), '')) AS uf,
                   COALESCE(rp.approved, TRUE)  AS aprovada,
                   COALESCE(rp.active, TRUE)    AS ativa,
                   COALESCE(u.is_active, TRUE)  AS dono_ativo,
                   (rp.latitude IS NOT NULL AND rp.longitude IS NOT NULL) AS tem_coordenada,
                   (SELECT COUNT(*) FROM menu_items m WHERE m.restaurant_id = rp.id) AS itens,
                   COALESCE(rp.delivery_type, 'platform') AS tipo_entrega,
                   (SELECT MAX(c.created_at) FROM cadastro_cobrancas c
                     WHERE c.tipo = 'loja' AND c.alvo_id = rp.id) AS cobrado_em
              FROM restaurant_profiles rp
              LEFT JOIN users u ON u.id = rp.user_id
             ORDER BY rp.restaurant_name
        """)
        for l in lojas:
            l["id"] = str(l["id"])
            l["itens"] = int(l["itens"] or 0)
            l["faltas"] = _faltas_da_loja(l)
            l["cobrado_em"] = l["cobrado_em"].isoformat() if l["cobrado_em"] else None
            # "Vendável" = o cliente VÊ e tem o que pedir. As duas coisas.
            l["vendavel"] = (l["aprovada"] and l["ativa"] and l["dono_ativo"]
                             and l["tem_coordenada"] and l["itens"] > 0)

        entregadores = _fetchall(conn, """
            SELECT dp.id AS id,
                   COALESCE(NULLIF(TRIM(CONCAT_WS(' ', dp.first_name, dp.last_name)), ''),
                            'sem nome') AS nome,
                   NULLIF(TRIM(dp.address_city), '') AS cidade,
                   COALESCE(dp.approved, FALSE) AS aprovado,
                   NULLIF(TRIM(dp.vehicle_type), '') AS veiculo,
                   (dp.latitude IS NOT NULL AND dp.longitude IS NOT NULL) AS tem_coordenada,
                   NULLIF(TRIM(dp.phone), '') AS telefone,
                   NULLIF(TRIM(dp.cpf), '')   AS cpf,
                   dp.app_canal_v2,
                   dp.app_checado_em,
                   (SELECT MAX(c.created_at) FROM cadastro_cobrancas c
                     WHERE c.tipo = 'entregador' AND c.alvo_id = dp.id) AS cobrado_em
              FROM delivery_profiles dp
             ORDER BY 1
        """)
        for e in entregadores:
            e["id"] = str(e["id"])
            e["faltas"] = _faltas_do_entregador(e)
            e["pode_receber"] = not e["faltas"]
            e["cobrado_em"] = e["cobrado_em"].isoformat() if e["cobrado_em"] else None
            e["app_checado_em"] = e["app_checado_em"].isoformat() if e["app_checado_em"] else None

        # ── Quem já está no APK novo ────────────────────────────────────────
        # ⚠️ ISTO DECIDE QUANDO O SOM ALTO PODE SER LIGADO.
        #
        # A chave `push_canal_entregador` só pode apontar para
        # `inksa_urgente_v2` quando NINGUÉM mais estiver no APK velho: canal
        # que não existe no aparelho não deixa a notificação muda — o Android
        # DESCARTA a notificação inteira, em silêncio. O prejuízo aparece como
        # corrida perdida, não como erro no log.
        #
        # Conta só quem está aprovado e ativo: entregador desativado nunca vai
        # abrir o app pra reportar, e ficaria travando o contador pra sempre.
        aptos = [e for e in entregadores if e["aprovado"]]
        app_versao = {
            "prontos":      sum(1 for e in aptos if e["app_canal_v2"] is True),
            "atrasados":    sum(1 for e in aptos if e["app_canal_v2"] is False),
            "sem_resposta": sum(1 for e in aptos if e["app_canal_v2"] is None),
        }
        # ⚠️ EXIGE `sem_resposta == 0`, E ISSO NÃO É RIGOR EXCESSIVO.
        #
        # A primeira versão pedia só `atrasados == 0 and prontos > 0`, e no
        # mesmo dia ela já daria sinal verde com 2 respondidos e 17 calados —
        # sendo que esses 17 podem estar todos no APK velho, só ainda não
        # abriram o app. Quem não respondeu não é "provavelmente ok": é
        # desconhecido, e desconhecido aqui custa oferta que não chega.
        #
        # O custo de errar é assimétrico: esperar demais só adia o som melhor;
        # virar cedo tira o entregador da fila sem ninguém perceber. Então o
        # sinal verde erra para o lado de não virar.
        #
        # Quem nunca vai responder (aparelho Android 6, que não consegue
        # atualizar) trava o contador de propósito — aí é caso de olhar a lista
        # e decidir na mão, não de afrouxar a regra.
        app_versao["pode_ligar_som"] = (app_versao["atrasados"] == 0
                                        and app_versao["sem_resposta"] == 0
                                        and app_versao["prontos"] > 0)

        # Itens sem peso nos segmentos onde ele decide frete e veículo. Sem
        # isso, um pedido de 60 kg calcula 0 kg: sai com frete de moto e a
        # trava de carga (fail-open em peso zero) deixa passar.
        itens_sem_peso = _fetchall(conn, """
            SELECT rp.restaurant_name AS loja,
                   LOWER(TRIM(rp.segment)) AS segmento,
                   COUNT(*) AS itens
              FROM menu_items m
              JOIN restaurant_profiles rp ON rp.id = m.restaurant_id
             WHERE COALESCE(m.peso_kg, 0) <= 0
               AND LOWER(TRIM(COALESCE(rp.segment, ''))) IN
                   ('pet','mercado','agropecuaria','bebidas')
             GROUP BY 1, 2
             ORDER BY 3 DESC
        """)
        for i in itens_sem_peso:
            i["itens"] = int(i["itens"] or 0)

        clientes = _fetchrow(conn, """
            SELECT COUNT(*) AS total,
                   COUNT(*) FILTER (WHERE NULLIF(TRIM(phone), '') IS NOT NULL)     AS com_telefone,
                   COUNT(*) FILTER (WHERE NULLIF(TRIM(fcm_token), '') IS NOT NULL) AS com_push,
                   COUNT(*) FILTER (WHERE EXISTS (
                       SELECT 1 FROM client_addresses ca WHERE ca.user_id = client_profiles.user_id
                   )) AS com_endereco
              FROM client_profiles
        """) or {}

        pedidos = _fetchrow(conn, """
            SELECT COUNT(*) AS total,
                   COUNT(*) FILTER (WHERE status IN ('delivered','completed')) AS entregues,
                   COUNT(*) FILTER (WHERE created_at >= NOW() - INTERVAL '7 days') AS ultimos_7_dias,
                   MAX(created_at) AS ultimo
              FROM orders
        """) or {}
        if pedidos.get("ultimo") is not None:
            pedidos["ultimo"] = pedidos["ultimo"].isoformat()

        # Praças = onde há loja vendável. É a lista que o cliente enxerga,
        # não a lista de cadastros.
        pracas = {}
        for l in lojas:
            if not l["vendavel"]:
                continue
            chave = f'{l["cidade"] or "sem cidade"}{" - " + l["uf"] if l["uf"] else ""}'
            pracas[chave] = pracas.get(chave, 0) + 1

        # CORRIDAS ESPERANDO ENTREGADOR.
        #
        # Pedido pronto, sem ninguém pra buscar. Acontece quando o motor não
        # achou candidato livre (o único entregador online está em outra
        # entrega) ou quando a oferta foi repassada — e o repasse não manda
        # push, buraco registrado em reforco_de_oferta.py.
        #
        # `aptos` é quantos RECEBERIAM o aviso, não quantos estão online: é o
        # mesmo filtro do motor. Mostrar isso antes do clique evita apertar um
        # botão que não vai alcançar ninguém.
        corridas = _fetchall(conn, """
            SELECT o.id, o.items, o.created_at, o.delivery_distance_km,
                   rp.restaurant_name AS loja, rp.latitude, rp.longitude
              FROM orders o
              JOIN restaurant_profiles rp ON rp.id = o.restaurant_id
             WHERE o.status = 'ready'
               AND o.delivery_id IS NULL
               AND COALESCE(rp.delivery_type, 'platform') <> 'own'
               AND o.archived_at IS NULL
             ORDER BY o.created_at
        """)
        if corridas:
            from ..utils.carga import peso_do_pedido, tokens_para_avisar
            _st = get_settings()
            with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as _ccur:
                for c in corridas:
                    c["id"] = str(c["id"])
                    c["loja"] = c["loja"] or "—"
                    c["desde"] = c["created_at"].isoformat() if c["created_at"] else None
                    try:
                        c["peso_kg"] = float(peso_do_pedido(_ccur, c["items"]) or 0)
                    except Exception:
                        c["peso_kg"] = 0.0
                    try:
                        c["aptos"] = len(tokens_para_avisar(
                            c["peso_kg"], c["latitude"], c["longitude"], _st,
                            distancia_km=c["delivery_distance_km"]))
                    except Exception:
                        c["aptos"] = 0
                    for k in ("items", "created_at", "latitude", "longitude",
                              "delivery_distance_km"):
                        c.pop(k, None)

        return jsonify({"status": "success", "data": {
            "lojas": lojas,
            "itens_sem_peso": itens_sem_peso,
            "entregadores": entregadores,
            "corridas_paradas": corridas,
            "clientes": {k: int(v or 0) for k, v in clientes.items()},
            "pedidos": {k: (int(v or 0) if k != "ultimo" else v) for k, v in pedidos.items()},
            "pracas": [{"praca": k, "lojas_vendaveis": v} for k, v in sorted(pracas.items())],
            "app_versao": app_versao,
            "resumo": {
                "lojas_cadastradas": len(lojas),
                "lojas_vendaveis": sum(1 for l in lojas if l["vendavel"]),
                "entregadores_cadastrados": len(entregadores),
                "entregadores_prontos": sum(1 for e in entregadores if e["pode_receber"]),
            },
        }}), 200
    finally:
        try: conn.close()
        except Exception: pass


# ─────────────────────────────────────────────────────────────────────────────
# CAMPANHA DE NÚMEROS (sorteio) — acompanhamento e apuração
#
# ⚠️ A campanha nasce DESLIGADA e só gera número quando `ligada = true`.
# Sorteio de prêmio exige autorização prévia (Lei 5.768/1971). A chave existe
# pra que o sistema fique pronto sem a campanha começar por acidente.
#
# A busca por número é a tela do DIA DA APURAÇÃO: sorteia-se um número e
# precisa-se saber, na hora e sem dúvida, de quem é.
# ─────────────────────────────────────────────────────────────────────────────


@admin_bp.route("/rifa", methods=["GET"])
@admin_required
def rifa_painel():
    """Estado da campanha, totais por público e quem tem mais números."""
    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Banco indisponível."}), 500
    try:
        camp = _fetchall(conn, """
            SELECT campanha, nome, premio, valor_premio, ligada, inicio, fim,
                   reais_por_numero, numero_no_cadastro, teto_numeros_mes,
                   proximo_numero - 1 AS numeros_emitidos
              FROM rifa_campanhas ORDER BY criada_em DESC LIMIT 1
        """)
        if not camp:
            return jsonify({"status": "success", "data": {"campanha": None}}), 200
        c = camp[0]
        c["valor_premio"] = float(c["valor_premio"] or 0)
        c["reais_por_numero"] = float(c["reais_por_numero"] or 0)
        for k in ("inicio", "fim"):
            c[k] = c[k].isoformat() if c[k] else None

        # Totais por público e por origem — mostra se a campanha está premiando
        # CADASTRO ou MOVIMENTO, que é a pergunta de desenho mais importante.
        por_tipo = _fetchall(conn, """
            SELECT tipo, origem, COUNT(*) FILTER (WHERE cancelado_em IS NULL) AS validos,
                   COUNT(*) FILTER (WHERE cancelado_em IS NOT NULL) AS cancelados
              FROM rifa_numeros WHERE campanha = %s
             GROUP BY tipo, origem ORDER BY tipo, origem
        """, (c["campanha"],))

        # Quem tem mais números. É aqui que a arbitragem aparece: se alguém
        # dispara na frente, é sinal de pedido girado na própria loja.
        ranking = _fetchall(conn, """
            SELECT r.tipo, r.perfil_id, COUNT(*) AS numeros,
                   COALESCE(
                     (SELECT TRIM(CONCAT_WS(' ', cp.first_name, cp.last_name))
                        FROM client_profiles cp WHERE cp.id = r.perfil_id),
                     (SELECT rp.restaurant_name FROM restaurant_profiles rp WHERE rp.id = r.perfil_id),
                     (SELECT TRIM(CONCAT_WS(' ', dp.first_name, dp.last_name))
                        FROM delivery_profiles dp WHERE dp.id = r.perfil_id),
                     '—') AS nome
              FROM rifa_numeros r
             WHERE r.campanha = %s AND r.cancelado_em IS NULL
             GROUP BY r.tipo, r.perfil_id ORDER BY numeros DESC LIMIT 20
        """, (c["campanha"],))
        for x in ranking:
            x["perfil_id"] = str(x["perfil_id"])

        return jsonify({"status": "success", "data": {
            "campanha": c, "por_tipo": por_tipo, "ranking": ranking,
        }}), 200
    finally:
        try: conn.close()
        except Exception: pass


@admin_bp.route("/rifa/buscar", methods=["GET"])
@admin_required
def rifa_buscar():
    """De quem é o número sorteado. A tela do dia da apuração.

    Aceita `numero` (o sorteado) ou `nome` (conferir alguém antes). Devolve
    também se o número foi CANCELADO — número estornado não ganha, e isso
    precisa aparecer na hora, não depois.
    """
    numero = (request.args.get("numero") or "").strip()
    nome = (request.args.get("nome") or "").strip()
    if not numero and not nome:
        return jsonify({"status": "error", "message": "Informe o número ou o nome."}), 400

    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Banco indisponível."}), 500
    try:
        nome_sql = """
            COALESCE(
              (SELECT TRIM(CONCAT_WS(' ', cp.first_name, cp.last_name))
                 FROM client_profiles cp WHERE cp.id = r.perfil_id),
              (SELECT rp.restaurant_name FROM restaurant_profiles rp WHERE rp.id = r.perfil_id),
              (SELECT TRIM(CONCAT_WS(' ', dp.first_name, dp.last_name))
                 FROM delivery_profiles dp WHERE dp.id = r.perfil_id),
              '—')
        """
        if numero:
            try:
                n = int(numero)
            except ValueError:
                return jsonify({"status": "error", "message": "Número inválido."}), 400
            linhas = _fetchall(conn, f"""
                SELECT r.numero, r.tipo, r.perfil_id, r.origem, r.created_at,
                       r.cancelado_em, r.motivo_cancel, {nome_sql} AS nome
                  FROM rifa_numeros r WHERE r.numero = %s
            """, (n,))
        else:
            linhas = _fetchall(conn, f"""
                SELECT r.numero, r.tipo, r.perfil_id, r.origem, r.created_at,
                       r.cancelado_em, r.motivo_cancel, {nome_sql} AS nome
                  FROM rifa_numeros r
                 WHERE {nome_sql} ILIKE %s AND r.cancelado_em IS NULL
                 ORDER BY r.numero LIMIT 200
            """, (f"%{nome}%",))

        for l in linhas:
            l["perfil_id"] = str(l["perfil_id"])
            for k in ("created_at", "cancelado_em"):
                l[k] = l[k].isoformat() if l[k] else None
        return jsonify({"status": "success", "data": linhas}), 200
    finally:
        try: conn.close()
        except Exception: pass


@admin_bp.route("/rifa/campanha", methods=["PUT"])
@admin_required
def rifa_configurar():
    """Liga/desliga e ajusta as regras sem deploy.

    ⚠️ LIGAR É O ATO QUE INICIA A CAMPANHA. Só depois da autorização.
    """
    data = request.get_json(silent=True) or {}
    campos, valores = [], []
    for chave, coluna in (("ligada", "ligada"), ("inicio", "inicio"), ("fim", "fim"),
                          ("reais_por_numero", "reais_por_numero"),
                          ("numero_no_cadastro", "numero_no_cadastro"),
                          ("teto_numeros_mes", "teto_numeros_mes"),
                          ("nome", "nome"), ("premio", "premio"),
                          ("valor_premio", "valor_premio")):
        if chave in data:
            campos.append(f"{coluna} = %s")
            valores.append(data[chave])
    if not campos:
        return jsonify({"status": "error", "message": "Nada para alterar."}), 400

    campanha = str(data.get("campanha") or "scooter2026")
    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Banco indisponível."}), 500
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(f"UPDATE rifa_campanhas SET {', '.join(campos)} WHERE campanha = %s "
                        f"RETURNING campanha, nome, ligada", valores + [campanha])
            row = cur.fetchone()
            conn.commit()
        if not row:
            return jsonify({"status": "error", "message": "Campanha não encontrada."}), 404

        # LIGOU? Distribui o número de cadastro a quem já estava aqui.
        #
        # ⚠️ Sem isto, ligar a campanha deixaria as telas VAZIAS para todo
        # mundo: `conceder_cadastro` só pega quem se cadastra DEPOIS, e no dia
        # em que a campanha liga já existem dezenas de cadastrados que nunca
        # passariam por lá. O dono veria tela vazia e concluiria que quebrou.
        #
        # Idempotente (índice único parcial): ligar e desligar várias vezes não
        # duplica número de ninguém.
        distribuidos = 0
        if data.get("ligada") is True:
            try:
                from ..logic.rifa import distribuir_cadastros
                with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur2:
                    distribuidos = distribuir_cadastros(cur2)
                conn.commit()
            except Exception:
                logger.warning("[RIFA] distribuicao de cadastros falhou", exc_info=True)

        log_admin_action_auto(
            "Configurou a campanha de números",
            f"{row['nome']} ({campanha}) — ligada={row['ligada']}; mudou: {', '.join(data.keys())}"
            + (f"; {distribuidos} numeros de cadastro distribuidos" if distribuidos else ""))
        resposta = dict(row)
        resposta["cadastros_distribuidos"] = distribuidos
        return jsonify({"status": "success", "data": resposta}), 200
    finally:
        try: conn.close()
        except Exception: pass


# ─────────────────────────────────────────────────────────────────────────────
# AVISAR ENTREGADORES À MÃO (01/10/2026)
#
# Existe porque o motor tem um buraco que o próprio reforco_de_oferta.py
# registra: `_run_dispatch_tick` NÃO manda push quando REPASSA a oferta. Quem
# recebe a oferta depois do primeiro só descobre se abrir o app por acaso.
# Some a isso o caso de ontem — entregador ocupado com uma entrega, pedido
# seguinte fica `ready` sem oferta atribuída, e não toca nada pra ninguém.
#
# ⚠️ NÃO É UM "ACORDAR TODO MUNDO". Ele usa `tokens_para_avisar`, o MESMO filtro
# do motor (capacidade do veículo, raio, aprovado, sinal de vida em 3h), por uma
# regra que o orders.py já tinha aprendido: *push que leva a uma tela vazia é
# pior que push nenhum*. Acordar a bicicleta pra uma carga de 40 kg só ensina o
# entregador a desligar a notificação — e aí perdemos o canal inteiro.
#
# Por isso o botão é POR CORRIDA, e não um megafone geral: sem o pedido não dá
# pra saber peso nem distância, que é o que decide quem consegue pegar.
_AVISO_CORRIDA_ESPERA_S = 60
_ultimo_aviso_corrida = {}


@admin_bp.route("/prontidao/avisar-entregadores", methods=["POST"])
@admin_required
def avisar_entregadores():
    """Acorda à mão quem PODE pegar esta corrida. Body: {"order_id": uuid}."""
    data = request.get_json(silent=True) or {}
    order_id = str(data.get("order_id") or "").strip()
    if not order_id:
        return jsonify({"status": "error", "message": "Informe o pedido."}), 400

    # Anti-insistência. Em memória de propósito: o estrago de um envio repetido
    # é um push a mais, não vale uma tabela. Morre no restart do worker, e está
    # dito aqui pra ninguém contar com ele como garantia.
    import time as _t
    agora = _t.time()
    faltam = _AVISO_CORRIDA_ESPERA_S - (agora - _ultimo_aviso_corrida.get(order_id, 0))
    if faltam > 0:
        return jsonify({"status": "error",
                        "message": f"Avisado agora há pouco. Espere {int(faltam)}s."}), 429

    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Banco indisponível."}), 500
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("""
                SELECT o.id, o.status, o.items, o.delivery_id, o.delivery_distance_km,
                       rp.latitude, rp.longitude, rp.restaurant_name
                  FROM orders o
                  JOIN restaurant_profiles rp ON rp.id = o.restaurant_id
                 WHERE o.id = %s
            """, (order_id,))
            pedido = cur.fetchone()
            if not pedido:
                return jsonify({"status": "error", "message": "Pedido não encontrado."}), 404
            if pedido["delivery_id"]:
                return jsonify({"status": "error",
                                "message": "Este pedido já tem entregador."}), 409
            if pedido["status"] != "ready":
                return jsonify({"status": "error",
                                "message": "Só dá pra avisar sobre pedido pronto para coleta."}), 409

            from ..utils.carga import peso_do_pedido, tokens_para_avisar
            try:
                peso = float(peso_do_pedido(cur, pedido["items"]) or 0)
            except Exception:
                peso = 0.0

            tokens = tokens_para_avisar(
                peso, pedido["latitude"], pedido["longitude"], get_settings(),
                distancia_km=pedido["delivery_distance_km"])

        if not tokens:
            return jsonify({"status": "success", "data": {"avisados": 0}, "message":
                            "Nenhum entregador apto a esta corrida agora — ninguém "
                            "com veículo, raio e sinal de vida compatíveis."}), 200

        from ..services.notification_service import send_push_notification
        enviados = 0
        for tk in tokens:
            try:
                send_push_notification(
                    tk, "Entrega disponivel! 🛵", "Um pedido esta pronto para coleta",
                    {"order_id": order_id, "status": "ready", "type": "new_delivery"},
                    # Mesmo canal alto e mesma `tag` do aviso automático: se o
                    # entregador já tem o aviso da oferta na barra, este
                    # SUBSTITUI em vez de empilhar.
                    urgente=True, destino='entregador', tag=f"oferta_{order_id}")
                enviados += 1
            except Exception:
                logger.warning("Aviso manual falhou num token do pedido %s", order_id,
                               exc_info=True)

        _ultimo_aviso_corrida[order_id] = agora
        log_admin_action_auto(
            "Avisou entregadores",
            f"Push manual da corrida {order_id} ({pedido['restaurant_name']}): "
            f"{enviados} de {len(tokens)} aptos")
        return jsonify({"status": "success", "data": {"avisados": enviados,
                                                      "aptos": len(tokens)}}), 200
    finally:
        try: conn.close()
        except Exception: pass


# ─────────────────────────────────────────────────────────────────────────────
# CARRINHOS PARADOS
# O alerta do dashboard existia e apontava pra /usuarios — uma lista de gente,
# sem dizer QUEM parou nem deixar fazer nada. Era um aviso sem saída.
#
# Aqui dá pra ver quem é e mandar UM lembrete. O lembrete é sobre o carrinho da
# própria pessoa, não propaganda de terceiro — a mesma distinção que separa
# push de serviço de push de anúncio, e a razão de isto não cair na trava de
# campanha (que existe pra cupom de loja).
# ─────────────────────────────────────────────────────────────────────────────

_CARRINHO_MIN = 15


@admin_bp.route("/prontidao/cobrar", methods=["POST"])
@admin_required
def cobrar_cadastro():
    """Manda um push pedindo pra pessoa terminar o cadastro.

    O QUE FALTA É RECALCULADO AQUI, nunca recebido da tela. Se viesse do front,
    bastaria uma requisição montada à mão pra mandar qualquer texto como push
    em nome da Inksa. E além disso a tela pode estar velha: cobrar cardápio de
    quem já cadastrou é o jeito mais rápido de ensinar a pessoa a ignorar as
    nossas notificações.

    Quem não tem fcm_token (nunca abriu o app, ou recusou notificação) NÃO é
    reportado como enviado — hoje são 3 dos 11 entregadores e 1 das 6 lojas.
    Dizer "enviado" nesses casos faria o admin achar que cobrou e ficar
    esperando resposta que nunca vinha.
    """
    data = request.get_json(silent=True) or {}
    tipo = (data.get("tipo") or "").strip().lower()
    alvo = (data.get("id") or "").strip()
    if tipo not in ("loja", "entregador") or not alvo:
        return jsonify({"status": "error", "message": "Informe tipo (loja|entregador) e id."}), 400

    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Banco indisponível."}), 500
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            if tipo == "loja":
                cur.execute("""
                    SELECT rp.restaurant_name AS nome, rp.fcm_token,
                           UPPER(NULLIF(TRIM(rp.address_state), '')) AS uf,
                           COALESCE(rp.approved, TRUE) AS aprovada,
                           COALESCE(rp.active, TRUE)   AS ativa,
                           COALESCE(u.is_active, TRUE) AS dono_ativo,
                           (rp.latitude IS NOT NULL AND rp.longitude IS NOT NULL) AS tem_coordenada,
                           (SELECT COUNT(*) FROM menu_items m WHERE m.restaurant_id = rp.id) AS itens
                      FROM restaurant_profiles rp
                      LEFT JOIN users u ON u.id = rp.user_id
                     WHERE rp.id = %s::uuid
                """, (alvo,))
                row = cur.fetchone()
                if not row:
                    return jsonify({"status": "error", "message": "Loja não encontrada."}), 404
                faltas = _faltas_da_loja(row)
                titulo = "Sua loja ainda não está vendendo"
                onde = "no app do Parceiro, em Configurações"
            else:
                cur.execute("""
                    SELECT COALESCE(NULLIF(TRIM(CONCAT_WS(' ', first_name, last_name)), ''),
                                    'Entregador') AS nome,
                           fcm_token,
                           COALESCE(approved, FALSE) AS aprovado,
                           NULLIF(TRIM(vehicle_type), '') AS veiculo,
                           (latitude IS NOT NULL AND longitude IS NOT NULL) AS tem_coordenada,
                           NULLIF(TRIM(phone), '') AS telefone,
                           NULLIF(TRIM(cpf), '')   AS cpf
                      FROM delivery_profiles WHERE id = %s::uuid
                """, (alvo,))
                row = cur.fetchone()
                if not row:
                    return jsonify({"status": "error", "message": "Entregador não encontrado."}), 404
                faltas = _faltas_do_entregador(row)
                titulo = "Falta pouco pra você receber corridas"
                onde = "no app do Entregador, em Perfil"

        if not faltas:
            return jsonify({"status": "error",
                            "message": "Cadastro já está completo — não há o que cobrar."}), 409

        # "aprovação do admin" é tarefa NOSSA, não dela. Cobrar isso da pessoa
        # seria pedir que ela resolva algo que só o Diego resolve.
        dela = [f for f in faltas if "aprovação" not in f]
        if not dela:
            return jsonify({"status": "error",
                            "message": "Só falta a aprovação do admin — isso é com você, "
                                       "não com a pessoa."}), 409

        token = (row["fcm_token"] or "").strip()
        if not token:
            return jsonify({"status": "error",
                            "message": f"{row['nome']} ainda não tem notificação ativa "
                                       "(nunca abriu o app ou recusou). Chame por WhatsApp."}), 409

        corpo = ("Falta " + " e ".join([", ".join(dela[:-1]), dela[-1]] if len(dela) > 1 else dela)
                 + f" {onde}. Termine o cadastro pra começar a usar a Inksa.")
        from ..services.notification_service import send_push_notification
        ok = False
        try:
            ok = bool(send_push_notification(token, titulo, corpo,
                                             {"tipo": "cobranca_cadastro"}))
        except Exception:
            logger.exception("Falha ao enviar push de cobrança de cadastro")

        if not ok:
            return jsonify({"status": "error",
                            "message": "O envio falhou (token pode estar vencido). "
                                       "Tente falar por WhatsApp."}), 502

        # SÓ GRAVA DEPOIS DO ENVIO CONFIRMADO. Registrar antes marcaria de verde
        # na tela uma cobrança que o FCM recusou, e aí o Diego pararia de
        # insistir com alguém que nunca recebeu nada.
        cobrado_em = None
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO cadastro_cobrancas (tipo, alvo_id, faltas) "
                    "VALUES (%s, %s::uuid, %s) RETURNING created_at",
                    (tipo, alvo, ", ".join(dela)))
                cobrado_em = cur.fetchone()[0].isoformat()
            conn.commit()
        except Exception:
            # O push JÁ FOI. Falhar aqui não pode virar erro pro admin — o pior
            # que acontece é a tela não marcar de verde e ele cobrar de novo.
            logger.exception("Push enviado, mas o registro da cobrança falhou")
            try: conn.rollback()
            except Exception: pass

        log_admin_action_auto("CobrarCadastro", f"Push para {tipo} {row['nome']}: {', '.join(dela)}")
        return jsonify({"status": "success",
                        "message": f"Push enviado para {row['nome']}.",
                        "cobrado_em": cobrado_em,
                        "enviado": corpo}), 200
    except Exception as e:
        logger.exception("Erro em cobrar_cadastro: %s", e)
        return jsonify({"status": "error", "message": "Erro ao enviar."}), 500
    finally:
        conn.close()


@admin_bp.route("/carrinhos", methods=["GET"])
@admin_required
def carrinhos_parados():
    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Banco indisponível."}), 500
    try:
        linhas = _fetchall(conn, f"""
            SELECT cp.id,
                   COALESCE(NULLIF(TRIM(CONCAT_WS(' ', cp.first_name, cp.last_name)), ''),
                            'sem nome') AS nome,
                   NULLIF(TRIM(cp.phone), '') AS telefone,
                   COALESCE(cp.cart_items_count, 0) AS itens,
                   COALESCE(cp.cart_value, 0)       AS valor,
                   cp.cart_updated_at,
                   ROUND(EXTRACT(EPOCH FROM (NOW() - cp.cart_updated_at)) / 60)::int AS minutos,
                   (NULLIF(TRIM(cp.fcm_token), '') IS NOT NULL) AS tem_push,
                   EXISTS (SELECT 1 FROM push_campaign_log l
                            WHERE l.client_id = cp.id
                              AND l.campanha = 'cart:' ||
                                  (NOW() AT TIME ZONE 'America/Sao_Paulo')::date::text
                   ) AS ja_lembrado_hoje
              FROM {CLIENTS_TABLE} cp
             WHERE COALESCE(cp.cart_items_count, 0) > 0
               AND cp.cart_updated_at < NOW() - INTERVAL '{_CARRINHO_MIN} minutes'
             ORDER BY cp.cart_value DESC NULLS LAST
        """)
        for l in linhas:
            l["id"] = str(l["id"])
            l["valor"] = float(l["valor"] or 0)
            l["itens"] = int(l["itens"] or 0)
            l["minutos"] = int(l["minutos"] or 0)
            l["cart_updated_at"] = (l["cart_updated_at"].isoformat()
                                    if l.get("cart_updated_at") else None)
        return jsonify({"status": "success", "data": {
            "carrinhos": linhas,
            "total_valor": round(sum(l["valor"] for l in linhas), 2),
            "minutos_corte": _CARRINHO_MIN,
        }}), 200
    finally:
        try: conn.close()
        except Exception: pass


@admin_bp.route("/carrinhos/<client_id>/lembrar", methods=["POST"])
@admin_required
@limiter.limit("30 per minute")
def lembrar_carrinho(client_id):
    """Manda UM push sobre o carrinho parado da pessoa.

    Uma vez por dia por pessoa, garantido por índice único em
    push_campaign_log (client_id, campanha) com a campanha carimbada com a
    data. Dois cliques no botão não viram dois pushes.
    """
    from ..services.notification_service import send_campaign

    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Banco indisponível."}), 500
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(f"""
                SELECT id, NULLIF(TRIM(fcm_token), '') AS token,
                       COALESCE(cart_value, 0) AS valor,
                       COALESCE(cart_items_count, 0) AS itens
                  FROM {CLIENTS_TABLE} WHERE id = %s
            """, (client_id,))
            cli = cur.fetchone()
            if not cli:
                return jsonify({"status": "error", "message": "Cliente não encontrado."}), 404
            if not cli["token"]:
                return jsonify({"status": "error",
                                "message": "Este cliente não tem avisos ligados — não dá pra lembrar."}), 400
            if int(cli["itens"] or 0) <= 0:
                return jsonify({"status": "error",
                                "message": "O carrinho já não tem itens."}), 400

            cur.execute("SELECT (NOW() AT TIME ZONE 'America/Sao_Paulo')::date::text AS d")
            campanha = "cart:" + cur.fetchone()["d"]

            # Reserva ANTES de enviar: se dois cliques chegarem juntos, o
            # segundo bate no índice único e não manda. Melhor não lembrar do
            # que lembrar duas vezes.
            cur.execute(
                "INSERT INTO push_campaign_log (client_id, campanha, tipo) "
                "VALUES (%s, %s, 'cart') ON CONFLICT (client_id, campanha) DO NOTHING "
                "RETURNING id",
                (client_id, campanha),
            )
            if cur.fetchone() is None:
                conn.commit()
                return jsonify({"status": "error",
                                "message": "Esta pessoa já foi lembrada hoje."}), 409
            conn.commit()

        itens = int(cli["itens"])
        valor = float(cli["valor"] or 0)
        corpo = (f"{itens} {'item' if itens == 1 else 'itens'} esperando"
                 + (f" — R$ {valor:.2f}".replace(".", ",") if valor > 0 else "")
                 + ". Finalizar agora?")
        res = send_campaign([(client_id, cli["token"])],
                            "Seu pedido ficou pela metade", corpo,
                            {"type": "cart", "url": "/carrinho"})

        # Token recusado = app desinstalado. Limpa e devolve o direito do dia,
        # senão a pessoa fica marcada como lembrada por um push que não saiu.
        if str(client_id) in {str(x) for x in (res.get("invalidos") or [])}:
            with conn.cursor() as cur:
                cur.execute(f"UPDATE {CLIENTS_TABLE} SET fcm_token = NULL WHERE id = %s", (client_id,))
                cur.execute("DELETE FROM push_campaign_log WHERE client_id = %s AND campanha = %s",
                            (client_id, campanha))
            conn.commit()
            return jsonify({"status": "error",
                            "message": "O aparelho recusou o aviso (app desinstalado). Token limpo."}), 400

        return jsonify({"status": "success", "message": "Lembrete enviado."}), 200
    finally:
        try: conn.close()
        except Exception: pass


@admin_bp.route("/carrinhos/<client_id>", methods=["DELETE"])
@admin_required
@limiter.limit("60 per minute")
def descartar_carrinho(client_id):
    """Tira o carrinho da lista, zerando o registro no perfil.

    ⚠️ ISTO NÃO ESVAZIA O CARRINHO DA PESSOA. Estes campos são um ESPELHO: o
    app do cliente manda o conteúdo do carrinho de tempos em tempos
    (`/api/client/heartbeat`), e é isso que preenche as colunas. Zerar aqui
    limpa o painel agora; se a pessoa abrir o app com o carrinho ainda
    montado, o próximo heartbeat regrava e ela reaparece.

    Serve pro que o Diego precisa: sumir com carrinho velho de testador, que
    ninguém vai reabrir. Esvaziar o carrinho de alguém pelas costas seria
    outra coisa — e uma coisa ruim.
    """
    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Banco indisponível."}), 500
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(f"""
                UPDATE {CLIENTS_TABLE}
                   SET cart_items_count = 0, cart_value = 0, cart_updated_at = NULL
                 WHERE id = %s
                RETURNING COALESCE(NULLIF(TRIM(CONCAT_WS(' ', first_name, last_name)), ''),
                                   'sem nome') AS nome
            """, (client_id,))
            linha = cur.fetchone()
            if not linha:
                return jsonify({"status": "error", "message": "Cliente não encontrado."}), 404
            conn.commit()
        log_admin_action_auto("DescartarCarrinho",
                              f"Carrinho parado descartado: {linha['nome']} ({client_id})")
        return jsonify({"status": "success", "message": "Carrinho tirado da lista."}), 200
    finally:
        try: conn.close()
        except Exception: pass


@admin_bp.route("/carrinhos/antigos", methods=["DELETE"])
@admin_required
@limiter.limit("10 per minute")
def descartar_carrinhos_antigos():
    """Tira da lista todos os carrinhos com mais de N horas (padrão 48).

    Mesma ressalva do individual: é o espelho que some, não o carrinho da
    pessoa. Só alcança os ANTIGOS de propósito — um botão que limpasse tudo
    apagaria justamente os recentes, que são os que ainda dá pra recuperar.
    """
    try:
        horas = int(request.args.get("horas", 48))
    except (TypeError, ValueError):
        horas = 48
    horas = max(1, min(horas, 24 * 365))

    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Banco indisponível."}), 500
    try:
        with conn.cursor() as cur:
            cur.execute(f"""
                UPDATE {CLIENTS_TABLE}
                   SET cart_items_count = 0, cart_value = 0, cart_updated_at = NULL
                 WHERE COALESCE(cart_items_count, 0) > 0
                   AND cart_updated_at < NOW() - (%s * INTERVAL '1 hour')
            """, (horas,))
            n = cur.rowcount
            conn.commit()
        log_admin_action_auto("DescartarCarrinhosAntigos",
                              f"{n} carrinho(s) com mais de {horas}h descartado(s)")
        return jsonify({"status": "success", "descartados": n,
                        "message": f"{n} carrinho(s) tirado(s) da lista."}), 200
    finally:
        try: conn.close()
        except Exception: pass


# ---------------------------------------------------------------------------
# Cadastrou e nunca pediu
# ---------------------------------------------------------------------------
#
# O MAIOR BURACO DO FUNIL, E O ÚNICO QUE NÃO CUSTA DINHEIRO PRA TAPAR.
#
# Medido em 18/11/2026, no banco de produção: 60 clientes cadastrados, 4
# pediram. Os outros 56 criaram conta, ganharam número da rifa da scooter e
# nunca voltaram. Até esta tela nascer NÃO HAVIA, em nenhum lugar do admin,
# jeito de falar com eles — o painel sabia quem eles eram e não oferecia nada.
#
# O assunto da chamada é a RIFA, não desconto, por duas razões:
#   1. É por ela que 59 dos 60 entraram. É o que a pessoa reconhece.
#   2. Não custa nada por cabeça. Cupom de frete sai do bolso da plataforma
#      (ver utils/referrals.py); lembrar alguém de um número que ele JÁ TEM
#      custa zero e continua sendo verdade.
#
# ⚠️ A MENSAGEM SÓ PODE DIZER O QUE A TELA DO CLIENTE DIZ. RifaPage.jsx:
# "A cada R$ 50,00 em pedidos entregues você ganha mais um número. O valor é
# cumulativo." Nada de sorteio com data nem de Loteria Federal — a
# autorização federal ainda não voltou, e prometer o rito é prometer o que
# não se tem.

# As contas de revisão do Google Play vivem neste domínio. Elas NÃO devem ser
# apagadas (é por elas que o Play entra no app pra revisar), mas também não
# devem receber campanha.
_EMAIL_DE_TESTE = "%@inksadelivery.com.br"


def _rifa_numeros_do_cliente(conn, client_id):
    """Números vivos desta pessoa, do menor pro maior. Lista vazia se não tem."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT numero FROM rifa_numeros "
            " WHERE perfil_id = %s AND tipo = 'cliente' AND cancelado_em IS NULL "
            " ORDER BY numero", (client_id,))
        return [int(r[0]) for r in cur.fetchall()]


def _texto_chamada_rifa(numeros):
    """Título e corpo do push. Fala do número DELE, não da promoção.

    Promoção em que a pessoa acumula algo invisível não gera a volta — é a
    mesma razão por que a RifaPage existe. Então o número vai no TÍTULO, que é
    a única linha garantida de aparecer na tela bloqueada do celular.
    """
    if not numeros:
        # Sem número não há assunto. Quem chama não deve deixar chegar aqui.
        return (None, None)
    if len(numeros) == 1:
        titulo = "Seu número na rifa: %d" % numeros[0]
    else:
        titulo = "Você tem %d números na rifa" % len(numeros)
    corpo = ("Você está concorrendo a uma scooter elétrica. "
             "A cada R$ 50 em pedidos entregues você ganha mais um número, "
             "e o valor é cumulativo.")
    return (titulo, corpo)


@admin_bp.route("/nunca-pediu", methods=["GET"])
@admin_required
def nunca_pediu():
    """Quem criou conta e nunca fez um pedido.

    Traz só o que decide se vale chamar: quantos números a pessoa tem, se dá
    pra mandar push, se tem telefone pro WhatsApp, de onde ela veio e há
    quantos dias ela está parada.

    ⚠️ A CONTA DE REVISÃO DO PLAY vem marcada em `conta_de_teste` e o front
    não deixa chamar. Ela existe pro Google entrar no app; push pra ela é push
    jogado fora — e ela NÃO deve ser apagada por causa disso.
    """
    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Banco indisponível."}), 500
    try:
        # O padrão do e-mail vai como PARÂMETRO, não escrito na consulta: com
        # `%%` no meio de uma f-string quem lê depois não sabe mais se o
        # psycopg2 vai desdobrar ou não, e um LIKE que não casa nada falha em
        # silêncio — a conta de revisão deixaria de vir marcada.
        linhas = _fetchall(conn, f"""
            SELECT cp.id,
                   COALESCE(NULLIF(TRIM(CONCAT_WS(' ', cp.first_name, cp.last_name)), ''),
                            'sem nome') AS nome,
                   NULLIF(TRIM(cp.phone), '') AS telefone,
                   cp.created_at,
                   cp.last_seen,
                   cp.origem_campanha,
                   (NULLIF(TRIM(cp.fcm_token), '') IS NOT NULL) AS tem_push,
                   COALESCE(u.email ILIKE %s, FALSE) AS conta_de_teste,
                   COALESCE(r.numeros, 0)::int AS numeros,
                   r.primeiro AS primeiro_numero,
                   ROUND(EXTRACT(EPOCH FROM (NOW() - cp.created_at)) / 86400)::int AS dias,
                   EXISTS (SELECT 1 FROM push_campaign_log l
                            WHERE l.client_id = cp.id
                              AND l.campanha = 'rifa:' ||
                                  (NOW() AT TIME ZONE 'America/Sao_Paulo')::date::text
                   ) AS ja_chamado_hoje,
                   (SELECT MAX(l2.sent_at) FROM push_campaign_log l2
                     WHERE l2.client_id = cp.id AND l2.tipo = 'rifa') AS ultimo_chamado
              FROM {CLIENTS_TABLE} cp
              LEFT JOIN users u ON u.id = cp.user_id
              LEFT JOIN (
                   SELECT perfil_id, COUNT(*) AS numeros, MIN(numero) AS primeiro
                     FROM rifa_numeros
                    WHERE tipo = 'cliente' AND cancelado_em IS NULL
                    GROUP BY perfil_id
              ) r ON r.perfil_id = cp.id
             WHERE NOT EXISTS (SELECT 1 FROM {ORDERS_TABLE} o WHERE o.client_id = cp.id)
             ORDER BY cp.created_at DESC
        """, (_EMAIL_DE_TESTE,))
        for l in linhas:
            l["id"] = str(l["id"])
            l["numeros"] = int(l["numeros"] or 0)
            l["dias"] = int(l["dias"] or 0)
            l["primeiro_numero"] = (int(l["primeiro_numero"])
                                    if l.get("primeiro_numero") is not None else None)
            for campo in ("created_at", "last_seen", "ultimo_chamado"):
                l[campo] = l[campo].isoformat() if l.get(campo) else None

        # O resumo é o que se lê primeiro: de quantos dá pra falar hoje.
        # `sem_contato` é o número que dói — gente que entrou e não deixou
        # nenhum caminho de volta. Serve pra decidir o que pedir no cadastro.
        chamaveis = [l for l in linhas
                     if l["tem_push"] and not l["conta_de_teste"]
                     and not l["ja_chamado_hoje"] and l["numeros"] > 0]
        return jsonify({"status": "success", "data": {
            "pessoas": linhas,
            "total": len(linhas),
            "com_push": sum(1 for l in linhas if l["tem_push"] and not l["conta_de_teste"]),
            "com_telefone": sum(1 for l in linhas if l["telefone"] and not l["conta_de_teste"]),
            "sem_contato": sum(1 for l in linhas
                               if not l["tem_push"] and not l["telefone"]
                               and not l["conta_de_teste"]),
            "chamaveis_agora": len(chamaveis),
        }}), 200
    finally:
        try: conn.close()
        except Exception: pass


@admin_bp.route("/nunca-pediu/chamar", methods=["POST"])
@admin_required
@limiter.limit("10 per minute")
def chamar_nunca_pediu():
    """Manda o push da rifa pra uma pessoa ou pra todas as que dá.

    Corpo: {"client_ids": [...]} — uma ou várias.

    UMA VEZ POR DIA POR PESSOA, garantido pelo índice único de
    push_campaign_log (client_id, campanha) com a data no nome da campanha.
    Dois cliques no botão não viram dois pushes, e o "chamar todos" clicado
    duas vezes não repete em ninguém.

    ⚠️ A RESERVA VEM ANTES DO ENVIO, igual ao lembrete de carrinho. Se o push
    falhar depois, a reserva volta atrás (DELETE) — melhor não chamar do que
    marcar como chamado alguém que não recebeu nada.
    """
    from ..services.notification_service import send_campaign

    corpo_req = request.get_json(silent=True) or {}
    ids = corpo_req.get("client_ids") or []
    if isinstance(ids, str):
        ids = [ids]
    ids = [str(x) for x in ids][:200]
    if not ids:
        return jsonify({"status": "error", "message": "Ninguém pra chamar."}), 400

    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Banco indisponível."}), 500
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("SELECT (NOW() AT TIME ZONE 'America/Sao_Paulo')::date::text AS d")
            campanha = "rifa:" + cur.fetchone()["d"]

            # ANY(%s::uuid[]) e não um IN montado à mão: id inválido vira erro
            # de tipo aqui, e não string interpolada dentro da consulta.
            cur.execute(f"""
                SELECT cp.id, NULLIF(TRIM(cp.fcm_token), '') AS token,
                       COALESCE(u.email ILIKE %s, FALSE) AS teste
                  FROM {CLIENTS_TABLE} cp
                  LEFT JOIN users u ON u.id = cp.user_id
                 WHERE cp.id = ANY(%s::uuid[])
                   AND NOT EXISTS (SELECT 1 FROM {ORDERS_TABLE} o WHERE o.client_id = cp.id)
            """, (_EMAIL_DE_TESTE, ids))
            candidatos = cur.fetchall()

        alvos = []
        pulados = {"sem_push": 0, "teste": 0, "sem_numero": 0, "ja_hoje": 0}
        for c in candidatos:
            cid = str(c["id"])
            if c["teste"]:
                pulados["teste"] += 1
                continue
            if not c["token"]:
                pulados["sem_push"] += 1
                continue
            numeros = _rifa_numeros_do_cliente(conn, cid)
            if not numeros:
                pulados["sem_numero"] += 1
                continue
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO push_campaign_log (client_id, campanha, tipo) "
                    "VALUES (%s, %s, 'rifa') ON CONFLICT (client_id, campanha) DO NOTHING "
                    "RETURNING id",
                    (cid, campanha))
                reservado = cur.fetchone() is not None
            conn.commit()
            if not reservado:
                pulados["ja_hoje"] += 1
                continue
            alvos.append((cid, c["token"], numeros))

        if not alvos:
            return jsonify({"status": "error", "pulados": pulados,
                            "message": "Ninguém elegível agora."}), 409

        # O texto é por pessoa (o número é dela), então o envio é por pessoa.
        enviados = 0
        invalidos = []
        for cid, token, numeros in alvos:
            titulo, texto = _texto_chamada_rifa(numeros)
            res = send_campaign([(cid, token)], titulo, texto,
                                {"type": "rifa", "url": "/rifa"})
            enviados += int(res.get("enviados") or 0)
            invalidos += [str(x) for x in (res.get("invalidos") or [])]

        # Token recusado = app desinstalado. Limpa o token e devolve o direito
        # do dia, senão a pessoa fica marcada por um push que não saiu.
        if invalidos:
            with conn.cursor() as cur:
                cur.execute(f"UPDATE {CLIENTS_TABLE} SET fcm_token = NULL "
                            "WHERE id = ANY(%s::uuid[])", (invalidos,))
                cur.execute("DELETE FROM push_campaign_log "
                            "WHERE campanha = %s AND client_id = ANY(%s::uuid[])",
                            (campanha, invalidos))
            conn.commit()

        log_admin_action_auto("ChamarNuncaPediu",
                              f"Push da rifa pra {enviados} de {len(alvos)} "
                              f"(invalidos: {len(invalidos)})")
        recado = f"{enviados} aviso(s) enviado(s)."
        if invalidos:
            recado += f" {len(invalidos)} aparelho(s) recusaram (app desinstalado)."
        return jsonify({"status": "success", "enviados": enviados,
                        "invalidos": len(invalidos), "pulados": pulados,
                        "message": recado}), 200
    except Exception as e:
        logger.exception("Erro em chamar_nunca_pediu: %s", e)
        try: conn.rollback()
        except Exception: pass
        return jsonify({"status": "error", "message": "Erro ao enviar."}), 500
    finally:
        try: conn.close()
        except Exception: pass


# ---------------------------------------------------------------------------
# Quem está no app agora (a lista por trás dos dois cartões do dashboard)
# ---------------------------------------------------------------------------
#
# Os cartões "Clientes com o app aberto" e "Clientes ativos hoje" diziam um
# NÚMERO e paravam ali. Em 18/11/2026, depois do primeiro push da rifa, o
# cartão marcou 1 — e a única pergunta que importava era QUEM: se fosse quem
# recebeu o aviso, o push tinha funcionado; se fosse outra pessoa, não.
#
# Mesma doença da tela de entregadores (17/09) e da de carrinhos: número certo
# escondendo justamente o que decide o que fazer a seguir.
#
# As duas janelas saem do MESMO SQL dos cartões (`last_seen`), de propósito. Se
# cada uma tivesse a sua régua, um dia o cartão diria 3 e a lista mostraria 2.


@admin_bp.route("/clientes/agora", methods=["GET"])
@admin_required
def clientes_agora():
    """Quem abriu o app — agora (≤5 min) e no resto do dia.

    Traz junto o que responde a pergunta seguinte, que vem sempre: a pessoa
    montou carrinho? já pediu alguma vez? recebeu o aviso de hoje?

    ⚠️ `last_seen` é PRESENÇA, não um botão. O app do cliente bate no servidor
    enquanto está aberto; cliente não tem "ficar online" como o entregador
    tem. Então "sem sinal há 2h" aqui não é problema de ninguém — só quer
    dizer que ele fechou o app.
    """
    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Banco indisponível."}), 500
    try:
        linhas = _fetchall(conn, f"""
            SELECT cp.id,
                   COALESCE(NULLIF(TRIM(CONCAT_WS(' ', cp.first_name, cp.last_name)), ''),
                            'sem nome') AS nome,
                   NULLIF(TRIM(cp.phone), '') AS telefone,
                   cp.last_seen,
                   cp.origem_campanha,
                   ROUND(EXTRACT(EPOCH FROM (NOW() - cp.last_seen)) / 60)::int AS min_sem_sinal,
                   COALESCE(cp.cart_items_count, 0) AS itens_carrinho,
                   COALESCE(cp.cart_value, 0)       AS valor_carrinho,
                   (SELECT COUNT(*)::int FROM {ORDERS_TABLE} o
                     WHERE o.client_id = cp.id) AS pedidos,
                   (SELECT COUNT(*)::int FROM {ORDERS_TABLE} o
                     WHERE o.client_id = cp.id
                       AND (o.created_at AT TIME ZONE 'America/Sao_Paulo')::date
                           = (NOW() AT TIME ZONE 'America/Sao_Paulo')::date) AS pedidos_hoje,
                   (SELECT COUNT(*)::int FROM rifa_numeros r
                     WHERE r.perfil_id = cp.id AND r.tipo = 'cliente'
                       AND r.cancelado_em IS NULL) AS numeros,
                   EXISTS (SELECT 1 FROM push_campaign_log l
                            WHERE l.client_id = cp.id
                              AND l.sent_at >= DATE_TRUNC('day',
                                   NOW() AT TIME ZONE 'America/Sao_Paulo')
                                   AT TIME ZONE 'America/Sao_Paulo'
                   ) AS recebeu_aviso_hoje
              FROM {CLIENTS_TABLE} cp
             WHERE cp.last_seen IS NOT NULL
               AND (cp.last_seen AT TIME ZONE 'America/Sao_Paulo')::date
                   = (NOW() AT TIME ZONE 'America/Sao_Paulo')::date
             ORDER BY cp.last_seen DESC
        """)
        for l in linhas:
            l["id"] = str(l["id"])
            l["min_sem_sinal"] = int(l["min_sem_sinal"] or 0)
            l["itens_carrinho"] = int(l["itens_carrinho"] or 0)
            l["valor_carrinho"] = float(l["valor_carrinho"] or 0)
            l["last_seen"] = l["last_seen"].isoformat() if l.get("last_seen") else None

        # O corte de 5 minutos é o MESMO do cartão "com o app aberto".
        agora = [l for l in linhas if l["min_sem_sinal"] <= 5]
        antes = [l for l in linhas if l["min_sem_sinal"] > 5]
        return jsonify({"status": "success", "data": {
            "agora": agora,
            "antes": antes,
            "total_hoje": len(linhas),
            "com_carrinho": sum(1 for l in linhas if l["itens_carrinho"] > 0),
            "pediram_hoje": sum(1 for l in linhas if l["pedidos_hoje"] > 0),
        }}), 200
    finally:
        try: conn.close()
        except Exception: pass


# ---------------------------------------------------------------------------
# Pedidos finalizados: a lista por trás do cartão "Pedidos cancelados"
# ---------------------------------------------------------------------------
# O cartão dizia 3 e parava ali. O Diego ia nos pedidos, arquivava, voltava e
# o cartão continuava dizendo 3 — por duas razões somadas:
#
#   1. o SQL dos KPIs não filtrava `archived_at` (corrigido acima);
#   2. o `DELETE /orders/<id>` (orders.py) só atende `client` e `restaurant`.
#      Admin caía no `else: Acesso negado`. Ou seja: o dono da plataforma era
#      a única pessoa que NÃO conseguia tirar um pedido da vista.
#
# ⚠️ Arquivar é flag de VISIBILIDADE. NUNCA escrever status='archived' —
# ~20 queries de financeiro/repasse filtram status='delivered' e o pedido
# sumiria do dinheiro junto. É reversível de propósito: desarquivar devolve.


@admin_bp.route("/pedidos/finalizados", methods=["GET", "OPTIONS"])
@admin_required
def pedidos_finalizados():
    """Pedidos cancelados e entregados, separados por 'na vista' e 'arquivados'.

    O padrão é só os cancelados, que é o que o cartão do painel conta. Com
    `?status=delivered` traz os entregues, para a faxina pós-teste.
    """
    if request.method == "OPTIONS":
        return jsonify({}), 204

    pedido = (request.args.get("status") or "cancelled").strip().lower()
    if pedido == "delivered":
        estados = ("delivered", "completed")
    else:
        estados = ("cancelled", "canceled")

    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Banco indisponível."}), 500
    try:
        linhas = _fetchall(conn, f"""
            SELECT o.id,
                   o.numero,
                   o.status,
                   o.total_amount,
                   o.payment_method,
                   o.created_at,
                   o.archived_at,
                   rp.restaurant_name AS loja,
                   NULLIF(TRIM(CONCAT_WS(' ', cp.first_name, cp.last_name)), '') AS cliente
              FROM {ORDERS_TABLE} o
              LEFT JOIN restaurant_profiles rp ON o.restaurant_id = rp.id
              LEFT JOIN client_profiles cp     ON o.client_id = cp.id
             WHERE o.status = ANY(%s)
          ORDER BY o.created_at DESC
             LIMIT 200
        """, (list(estados),))

        def monta(r):
            return {
                "id": str(r["id"]),
                "numero": r.get("numero"),
                "status": r.get("status"),
                "total_amount": _safe_float(r.get("total_amount")),
                "payment_method": r.get("payment_method") or "—",
                "loja": r.get("loja") or "—",
                "cliente": r.get("cliente") or "Cliente",
                "created_at": r["created_at"].isoformat() if r.get("created_at") else None,
                "archived_at": r["archived_at"].isoformat() if r.get("archived_at") else None,
            }

        na_vista = [monta(r) for r in linhas if not r.get("archived_at")]
        arquivados = [monta(r) for r in linhas if r.get("archived_at")]
        return jsonify({"status": "success", "data": {
            "na_vista": na_vista,
            "arquivados": arquivados,
            "total": len(linhas),
        }}), 200
    finally:
        try: conn.close()
        except Exception: pass


@admin_bp.route("/pedidos/<uuid:order_id>/arquivar", methods=["POST", "OPTIONS"])
@admin_required
def admin_arquivar_pedido(order_id):
    """Tira (ou devolve) um pedido finalizado da vista do painel.

    Corpo: {"arquivar": true} esconde, {"arquivar": false} devolve.

    Só pedido FINALIZADO. Um pedido em voo não pode sumir do painel — é o
    único lugar onde alguém olha para ele enquanto o cliente espera.
    """
    if request.method == "OPTIONS":
        return jsonify({}), 204

    corpo = request.get_json(silent=True) or {}
    arquivar = bool(corpo.get("arquivar", True))

    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Banco indisponível."}), 500
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(
                f"SELECT status FROM {ORDERS_TABLE} WHERE id = %s",
                (str(order_id),),
            )
            linha = cur.fetchone()
            if not linha:
                return jsonify({"status": "error", "message": "Pedido não encontrado."}), 404

            finalizados = {"delivered", "completed", "cancelled", "canceled",
                           "delivery_failed", "awaiting_payment"}
            if linha["status"] not in finalizados:
                return jsonify({
                    "status": "error",
                    "message": "Este pedido ainda está em andamento — só dá para arquivar depois que ele termina.",
                }), 400

            # status NÃO é tocado: ver o aviso no topo desta seção.
            cur.execute(f"""
                UPDATE {ORDERS_TABLE}
                   SET archived_at = CASE WHEN %s THEN NOW() ELSE NULL END,
                       updated_at = NOW()
                 WHERE id = %s
             RETURNING id, status, numero, archived_at
            """, (arquivar, str(order_id)))
            r = cur.fetchone()
            conn.commit()

        return jsonify({"status": "success", "data": {
            "id": str(r["id"]),
            "numero": r.get("numero"),
            "status": r["status"],
            "arquivado": r["archived_at"] is not None,
        }}), 200
    except Exception as e:
        try: conn.rollback()
        except Exception: pass
        logger.error("Erro em admin_arquivar_pedido: %s", e, exc_info=True)
        return jsonify({"status": "error", "message": "Erro interno do servidor."}), 500
    finally:
        try: conn.close()
        except Exception: pass


# ---------------------------------------------------------------------------
# Pedidos em andamento: a lista por trás do cartão
# ---------------------------------------------------------------------------
# O cartão dizia o número e parava ali. Mas "3 pedidos em andamento" tem uma
# pergunta imediata embaixo, e ela é a única que importa: TEM ALGUM PARADO?
#
# Pedido aceito há 4 minutos é a operação funcionando. O MESMO pedido aceito há
# 50 minutos é um cliente esperando sem ninguém saber. O número sozinho não
# distingue os dois casos — e era nesse ponto cego que o cliente da primeira
# venda orgânica levou dois canos antes de alguém perceber.
#
# Por isso cada linha traz dois relógios:
#   - `minutos`           desde que o pedido entrou (o que o cliente sente);
#   - `minutos_no_status` desde a última mudança     (onde ele empacou).
#
# E `travado` compara o segundo relógio com o que é aceitável PARA AQUELE
# ESTÁGIO: 10 min sem ninguém aceitar é grave, 40 min preparando é normal.
# Teto único trataria os dois igual e não serviria pra nenhum.
# A LISTA de status NÃO se escreve aqui. Ela já existe, e em dois lugares que
# concordam entre si: STATUS_DISPLAY_MAP (routes/orders.py) e as colunas do
# painel do restaurante — Pendente → Aceito → Preparando → Pronto → Aguardando
# Retirada → Saiu para Entrega → Entregue. É essa a fila de verdade, e é ela que
# o parceiro lê na tela dele.
#
# Escrever a lista à mão foi o que me fez inventar "ready_for_pickup" e
# "on_the_way": dois status que NUNCA existiram no sistema, dentro de um filtro
# que por isso não casava com nada. A lista anterior tinha o mesmo defeito, com
# "on_the_way" e "in_progress". Duas listas escritas à mão divergem, e ninguém vê.
#
# Então EM_VOO é DERIVADO do mapa: tudo que o painel conhece, menos o que já
# terminou. Status novo no painel entra aqui sozinho, com o teto padrão. O pior
# erro possível passou a ser "sobra um status na tela" em vez de "o pedido fica
# invisível" — e essa é a direção certa pra errar.
from .orders import STATUS_DISPLAY_MAP

# Fim de linha: aqui o pedido já saiu de voo. ("canceled" com um L é grafia de
# dado antigo que ainda aparece no banco — ver o KPI do dashboard.)
STATUS_TERMINAIS = {
    "delivered", "delivery_failed", "cancelled", "canceled", "archived",
}

EM_VOO = tuple(s for s in STATUS_DISPLAY_MAP if s not in STATUS_TERMINAIS)

# Aqui mora SÓ o tempo que cada estágio aguenta — nunca a lista.
_TETO_MIN = {
    "pending": 10,               # ninguém aceitou ainda — o mais urgente
    "awaiting_payment": 20,      # PIX não caiu
    "accepted": 20,              # aceitou e não começou
    "preparing": 45,             # na cozinha
    "ready": 15,                 # pronto no balcão esperando quem leve
    "accepted_by_delivery": 20,  # entregador aceitou e não saiu
    "delivering": 45,            # na rua
}
TETO_PADRAO_MIN = 30
TETO_POR_STATUS = {s: _TETO_MIN.get(s, TETO_PADRAO_MIN) for s in EM_VOO}


@admin_bp.route("/pedidos/andamento", methods=["GET", "OPTIONS"])
@admin_required
def pedidos_andamento():
    """Os pedidos em voo, com quanto tempo cada um está parado onde está."""
    if request.method == "OPTIONS":
        return jsonify({}), 204

    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Banco indisponível."}), 500
    try:
        # ⚠️ NÃO voltar para _fetchall aqui. Ele devolve [] quando a query
        # falha, e foi exatamente isso que escondeu o defeito abaixo por um dia
        # inteiro: eu tinha escrito `o.delivery_type`, coluna que NÃO existe em
        # orders (ela mora em restaurant_profiles, é atributo da LOJA). A query
        # estourava, o except engolia, a rota devolvia 200 com lista vazia e a
        # tela dizia "Nada em voo" com um pedido de R$ 94,68 na rua.
        # Aqui a falha TEM que subir: lista vazia e consulta quebrada não podem
        # ter a mesma cara. Mesma lição do job de horário que morreu 39 h calado.
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(f"""
            SELECT o.id,
                   o.numero,
                   o.status,
                   o.total_amount,
                   o.payment_method,
                   rp.delivery_type AS delivery_type,
                   o.is_pickup,
                   o.created_at,
                   floor(EXTRACT(EPOCH FROM (now() - o.created_at)) / 60)::int AS minutos,
                   floor(EXTRACT(EPOCH FROM (now() - COALESCE(o.updated_at, o.created_at))) / 60)::int
                     AS minutos_no_status,
                   rp.restaurant_name AS loja,
                   NULLIF(TRIM(CONCAT_WS(' ', cp.first_name, cp.last_name)), '') AS cliente,
                   NULLIF(TRIM(CONCAT_WS(' ', dp.first_name, dp.last_name)), '') AS entregador,
                   -- Há quanto tempo o app do entregador não dá sinal.
                   --
                   -- ⚠️ SILÊNCIO NÃO PROVA QUE ELE SUMIU. O heartbeat é um
                   -- setInterval de 2 min DENTRO do app, e o Android suspende
                   -- isso com a tela apagada: entregador pilotando com o celular
                   -- no bolso fica em silêncio e está trabalhando. Este número
                   -- INFORMA uma pessoa, não decide nada sozinho — é exatamente
                   -- por isso que não existe devolução automática pra fila.
                   floor(EXTRACT(EPOCH FROM (now() - dp.last_heartbeat)) / 60)::int
                     AS sem_sinal_min,
                   -- A loja apertou "meu pedido está parado". É o sinal mais
                   -- confiável desta tela: quem está com a comida na mão vendo
                   -- ela esfriar não se engana. No #1037 a Me Mimei soube em 8
                   -- minutos; o relógio só acusaria em 20. O gatilho do banco
                   -- zera isto sozinho assim que o pedido anda.
                   floor(EXTRACT(EPOCH FROM (now() - o.loja_parado_at)) / 60)::int
                     AS loja_parado_min
              FROM {ORDERS_TABLE} o
              LEFT JOIN restaurant_profiles rp ON o.restaurant_id = rp.id
              LEFT JOIN client_profiles cp     ON o.client_id = cp.id
              LEFT JOIN delivery_profiles dp   ON o.delivery_id = dp.id
             WHERE o.status = ANY(%s)
               AND o.archived_at IS NULL
          ORDER BY o.created_at ASC
             LIMIT 200
            """, (list(EM_VOO),))
            linhas = [dict(r) for r in cur.fetchall()]

        pedidos = []
        for r in linhas:
            status = r.get("status") or ""
            parado = r.get("minutos_no_status") or 0
            teto = TETO_POR_STATUS.get(status, TETO_PADRAO_MIN)
            pedidos.append({
                "id": str(r["id"]),
                "numero": r.get("numero"),
                "status": status,
                "status_label": STATUS_DISPLAY_MAP.get(status, status),
                "total_amount": _safe_float(r.get("total_amount")),
                "payment_method": r.get("payment_method") or "—",
                "entrega_propria": (r.get("delivery_type") or "") == "own",
                "retirada": bool(r.get("is_pickup")),
                "loja": r.get("loja") or "—",
                "cliente": r.get("cliente") or "Cliente",
                "entregador": r.get("entregador"),
                "sem_sinal_min": r.get("sem_sinal_min"),
                "loja_parado_min": r.get("loja_parado_min"),
                "minutos": r.get("minutos") or 0,
                "minutos_no_status": parado,
                "teto": teto,
                "travado": parado > teto,
                "created_at": r["created_at"].isoformat() if r.get("created_at") else None,
            })

        return jsonify({"status": "success", "data": {
            "pedidos": pedidos,
            "total": len(pedidos),
            "travados": sum(1 for p in pedidos if p["travado"]),
            # À parte do relógio de propósito: "a loja avisou" não é a mesma
            # coisa que "passou do tempo", e é mais forte.
            "sinalizados": sum(1 for p in pedidos if p["loja_parado_min"] is not None),
        }}), 200
    except Exception as e:
        logger.error("Erro em pedidos_andamento: %s", e, exc_info=True)
        return jsonify({"status": "error", "message": "Erro interno do servidor."}), 500
    finally:
        try: conn.close()
        except Exception: pass


@admin_bp.route("/pedidos/<uuid:order_id>/devolver-fila", methods=["POST", "OPTIONS"])
@admin_required
@limiter.limit("30 per hour")
def pedido_devolver_fila(order_id):
    """Tira o pedido do entregador que aceitou e devolve pra fila.

    NA MÃO, de propósito — e esta é a parte que não pode virar automática sem
    pensar. Ver o aviso do heartbeat na consulta acima: o silêncio do app não
    distingue "o entregador sumiu" de "o entregador está pilotando com a tela
    apagada". Devolver errado é PIOR que devolver tarde: dois entregadores
    chegam na loja, ela entrega pra quem apareceu primeiro, e o outro rodou de
    graça. Com 3 ou 4 ativos, perder um é um quarto da frota.

    Por isso quem decide é uma pessoa olhando a tela, com o tempo de silêncio e
    o aviso da loja na frente dela.

    O aviso ao entregador anterior NÃO é cortesia: é o que impede os dois na
    loja. Se ele falhar, a resposta diz — quem apertou precisa saber que agora
    tem que ligar.
    """
    if request.method == "OPTIONS":
        return jsonify({}), 204

    from ..utils import push_entregador as pe

    admin_id, _tipo, _err = get_user_id_from_token(request.headers.get("Authorization"))

    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Banco indisponível."}), 500
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            # O entregador tem que ser lido ANTES: o UPDATE apaga o vínculo, e
            # depois dele não há mais pra quem avisar.
            cur.execute(f"""
                SELECT o.id, o.numero, o.status, o.delivery_id,
                       dp.fcm_token,
                       NULLIF(TRIM(CONCAT_WS(' ', dp.first_name, dp.last_name)), '')
                         AS entregador,
                       rp.restaurant_name AS loja
                  FROM {ORDERS_TABLE} o
                  LEFT JOIN delivery_profiles   dp ON o.delivery_id = dp.id
                  LEFT JOIN restaurant_profiles rp ON o.restaurant_id = rp.id
                 WHERE o.id = %s
            """, (str(order_id),))
            ped = cur.fetchone()

            if not ped:
                return jsonify({"status": "error",
                                "message": "Pedido não encontrado."}), 404
            if not ped["delivery_id"]:
                return jsonify({"status": "error",
                                "message": "Este pedido não tem entregador designado."}), 400
            if ped["status"] != "accepted_by_delivery":
                return jsonify({"status": "error",
                                "message": "Só dá pra devolver pedido que o entregador "
                                           "aceitou e ainda NÃO retirou. Este está em "
                                           f'"{STATUS_DISPLAY_MAP.get(ped["status"], ped["status"])}".'}), 400

            # O status no WHERE é o que segura dois cliques ao mesmo tempo: o
            # segundo não encontra linha e sai pelo 409, em vez de devolver duas
            # vezes um pedido que já voltou e foi pego por outro.
            cur.execute(f"""
                UPDATE {ORDERS_TABLE}
                   SET delivery_id = NULL,
                       status = 'ready',
                       updated_at = NOW()
                 WHERE id = %s AND status = 'accepted_by_delivery'
             RETURNING id
            """, (str(order_id),))
            if not cur.fetchone():
                conn.rollback()
                return jsonify({"status": "error",
                                "message": "O pedido mudou de estado agora mesmo. "
                                           "Recarregue a lista."}), 409
        conn.commit()

        # Avisa o entregador anterior. Tag própria: este aviso NÃO pode ser
        # substituído pela chamada genérica de corrida, é o oposto dela.
        avisado, motivo = False, None
        token = (ped["fcm_token"] or "").strip()
        if token:
            r = pe.enviar(
                conn,
                [{"id": ped["delivery_id"], "fcm_token": token,
                  "nome": ped["entregador"] or "entregador"}],
                "Pedido devolvido pra fila",
                f'O pedido #{ped["numero"]} da {ped["loja"] or "loja"} voltou pra fila. '
                f"Não precisa ir buscar.",
                origem="devolucao_fila",
                enviado_por=admin_id,
                dados={"order_id": str(order_id)},
                tag="pedido_devolvido",
            )
            avisado = r["enviados"] > 0
            if not avisado:
                motivo = (r["erros"] or ["o FCM recusou sem dizer o motivo"])[0]
        else:
            motivo = "esse entregador não tem aparelho registrado"

        log_admin_action_auto(
            "DevolverPedidoFila",
            f'Pedido #{ped["numero"]} tirado de {ped["entregador"] or "entregador"} '
            f'e devolvido pra fila. Aviso: {"enviado" if avisado else "FALHOU"}')

        return jsonify({"status": "success", "data": {
            "numero": ped["numero"],
            "entregador_anterior": ped["entregador"],
            "avisado": avisado,
            # Sem o motivo, "não avisado" vira adivinhação na hora errada.
            "aviso_erro": motivo,
        }}), 200
    except Exception as e:
        logger.error("Erro em pedido_devolver_fila: %s", e, exc_info=True)
        try: conn.rollback()
        except Exception: pass
        return jsonify({"status": "error", "message": "Erro interno do servidor."}), 500
    finally:
        try: conn.close()
        except Exception: pass


# ---------------------------------------------------------------------------
# Chamar os entregadores: o botão, e o rastro de que chamou
# ---------------------------------------------------------------------------
# Em 06/12/2026 o Diego perguntou "teve um carrinho montado agora, será que foi
# push para o entregador?". A resposta honesta era NÃO DÁ PRA SABER — o
# pré-alerta guarda o sinal em memória e só escreve no log do Render.
#
# Duas rotas:
#   GET  .../push/alvos  → quem receberia, por audiência, e os últimos envios.
#                          NÃO manda nada: é o preview do botão.
#   POST .../push        → manda e grava uma linha por aparelho.
#
# A regra de QUEM mora em utils/push_entregador.py, uma vez só, pra que o
# número do preview e a lista do envio nunca possam divergir.


@admin_bp.route("/entregadores/push/alvos", methods=["GET", "OPTIONS"])
@admin_required
def entregadores_push_alvos():
    """Quem receberia o aviso, em cada audiência. Não envia nada."""
    if request.method == "OPTIONS":
        return jsonify({}), 204

    from ..utils import push_entregador as pe

    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Banco indisponível."}), 500
    try:
        # As TRÊS contagens, sempre. Saber que "7 dias" são 2 pessoas e "todos"
        # são 23 é o que evita apertar o botão achando que falou com a praça —
        # foi exatamente essa surpresa que apareceu hoje.
        opcoes = []
        for chave in pe.AUDIENCIAS:
            _c, rotulo, linhas = pe.listar_alvos(conn, chave)
            opcoes.append({"chave": chave, "rotulo": rotulo, "total": len(linhas)})

        chave, rotulo, linhas = pe.listar_alvos(conn, request.args.get("audiencia"))

        alvos = [{
            "id": str(l["id"]),
            "nome": l.get("nome") or "sem nome",
            "veiculo": l.get("veiculo") or "—",
            "online": bool(l.get("online")),
            "horas_sem_sinal": l.get("horas_sem_sinal"),
        } for l in linhas]

        # Últimos envios, agrupados: uma linha por disparo, não por aparelho.
        ultimos = _fetchall(conn, """
            SELECT origem, audiencia, titulo,
                   MIN(sent_at)                                  AS em,
                   COUNT(*)::int                                 AS aparelhos,
                   COUNT(*) FILTER (WHERE entregue)::int          AS entregues
              FROM courier_push_log
             WHERE sent_at > now() - interval '7 days'
          GROUP BY origem, audiencia, titulo, date_trunc('minute', sent_at)
          ORDER BY MIN(sent_at) DESC
             LIMIT 15
        """) or []

        return jsonify({"status": "success", "data": {
            "audiencia": chave,
            "rotulo": rotulo,
            "total": len(alvos),
            "opcoes": opcoes,
            "alvos": alvos,
            "limites": {"titulo": pe.MAX_TITULO, "corpo": pe.MAX_CORPO},
            "ultimos": [{
                "origem": u["origem"],
                "audiencia": u.get("audiencia"),
                "titulo": u["titulo"],
                "em": u["em"].isoformat() if u.get("em") else None,
                "aparelhos": u["aparelhos"],
                "entregues": u["entregues"],
            } for u in ultimos],
        }}), 200
    except Exception as e:
        logger.error("Erro em entregadores_push_alvos: %s", e, exc_info=True)
        return jsonify({"status": "error", "message": "Erro interno do servidor."}), 500
    finally:
        try: conn.close()
        except Exception: pass


@admin_bp.route("/entregadores/push", methods=["POST", "OPTIONS"])
@admin_required
@limiter.limit("10 per hour")
def entregadores_push_enviar():
    """Manda um aviso escrito à mão para os entregadores da audiência escolhida.

    ⚠️ O teto de 10 por hora é de propósito, e não é sobre carga de servidor:
    é sobre a pessoa do outro lado. Entregador que recebe aviso demais silencia
    a notificação do app — e quem silencia NÃO religa.
    """
    if request.method == "OPTIONS":
        return jsonify({}), 204

    from ..utils import push_entregador as pe

    corpo_req = request.get_json(silent=True) or {}
    titulo = str(corpo_req.get("titulo") or "").strip()
    texto = str(corpo_req.get("corpo") or "").strip()

    if not titulo or not texto:
        return jsonify({"status": "error",
                        "message": "Escreva o título e a mensagem."}), 400
    if len(titulo) > pe.MAX_TITULO or len(texto) > pe.MAX_CORPO:
        return jsonify({"status": "error",
                        "message": f"Título até {pe.MAX_TITULO} e mensagem até "
                                   f"{pe.MAX_CORPO} caracteres."}), 400

    admin_id, _tipo, _err = get_user_id_from_token(request.headers.get("Authorization"))

    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Banco indisponível."}), 500
    try:
        chave, rotulo, linhas = pe.listar_alvos(conn, corpo_req.get("audiencia"))
        if not linhas:
            return jsonify({"status": "error",
                            "message": "Ninguém nesta lista tem aparelho registrado."}), 400

        r = pe.enviar(conn, linhas, titulo, texto,
                      origem="admin", audiencia=chave, enviado_por=admin_id)

        log_admin_action_auto(
            "PushEntregador",
            f'Aviso "{titulo}" para {rotulo}: {r["enviados"]} de {len(linhas)} aparelho(s)')

        return jsonify({"status": "success", "data": {
            "audiencia": chave, "rotulo": rotulo,
            "aparelhos": len(linhas),
            "enviados": r["enviados"],
            "falhas": r["falhas"],
            # O MOTIVO, não só a contagem: "falhou" sem motivo é adivinhação.
            "erros": r["erros"][:10],
        }}), 200
    except Exception as e:
        logger.error("Erro em entregadores_push_enviar: %s", e, exc_info=True)
        return jsonify({"status": "error", "message": "Erro interno do servidor."}), 500
    finally:
        try: conn.close()
        except Exception: pass


# ---------------------------------------------------------------------------
# Lojas agora: a lista por trás do cartão "Lojas abertas agora"
# ---------------------------------------------------------------------------
# "1 de 17" não diz nada acionável. As perguntas que vêm logo atrás são sempre
# as mesmas e nenhuma tinha resposta no painel:
#
#   - quem é a 1?
#   - as 16 estão fechadas porque é domingo, ou porque esqueceram o botão?
#   - alguma delas conseguiria vender se abrisse?
#
# A última é a que dói: em 06/12/2026, SEIS das seventeen tinham cardápio
# VAZIO. Abrir não adiantaria nada — o cliente entra e não acha o que pedir.
# Isso não aparecia em canto nenhum do admin.
#
# ⚠️ `hours_auto` manda no botão: com ele ligado, o job de horário SOBRESCREVE
# o que o parceiro apertou. Saber se a loja é automática ou manual muda
# completamente a conversa com ela — por isso vai na linha.


@admin_bp.route("/lojas/agora", methods=["GET", "OPTIONS"])
@admin_required
def lojas_agora():
    """Quem está aberto, quem está fechado e quem não venderia nem aberto."""
    if request.method == "OPTIONS":
        return jsonify({}), 204

    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Banco indisponível."}), 500
    try:
        linhas = _fetchall(conn, f"""
            SELECT rp.id,
                   rp.restaurant_name AS nome,
                   rp.is_open,
                   rp.hours_auto,
                   rp.delivery_type,
                   rp.last_heartbeat,
                   -- ONDE o parceiro recebe o aviso de pedido novo. 'web-mobile'
                   -- e o unico caso em que o aviso NAO TOCA (o Android mata o
                   -- navegador em segundo plano), e ate 14/12/2026 nao havia
                   -- como listar quem estava nesse grupo.
                   rp.fcm_platform,
                   (SELECT COUNT(*) FROM menu_items mi
                     WHERE mi.restaurant_id = rp.id)::int AS itens,
                   ROUND(EXTRACT(EPOCH FROM (NOW() - rp.last_heartbeat)) / 3600)::int
                     AS horas_sem_painel
              FROM {RESTAURANTS_TABLE} rp
             WHERE rp.approved IS TRUE AND rp.active IS TRUE
          ORDER BY rp.is_open DESC NULLS LAST, itens DESC, rp.restaurant_name
        """) or []

        def monta(r):
            return {
                "id": str(r["id"]),
                "nome": r.get("nome") or "—",
                "aberta": bool(r.get("is_open")),
                "automatico": bool(r.get("hours_auto")),
                "entrega": r.get("delivery_type") or "platform",
                "itens": _safe_int(r.get("itens")),
                "horas_sem_painel": (None if r.get("horas_sem_painel") is None
                                     else _safe_int(r.get("horas_sem_painel"))),
                # painel: 'app' | 'pc' | 'celular-web' | None (nunca registrou).
                # Traduzido aqui, e nao na tela, pra que qualquer consumidor da
                # rota leia a mesma palavra.
                "painel": _painel_de(r.get("fcm_platform")),
                # O que decide se vale telefonar: quem esta em celular-web NAO
                # OUVE o aviso de pedido novo, por mais que o push saia daqui.
                "aviso_toca": r.get("fcm_platform") in ('android', 'ios', 'web-desktop'),
            }

        lojas = [monta(r) for r in linhas]
        # Cardápio vazio é a categoria que importa: abrir não resolve.
        sem_cardapio = [l for l in lojas if l["itens"] == 0]
        abertas      = [l for l in lojas if l["aberta"] and l["itens"] > 0]
        fechadas     = [l for l in lojas if not l["aberta"] and l["itens"] > 0]

        return jsonify({"status": "success", "data": {
            "abertas": abertas,
            "fechadas": fechadas,
            "sem_cardapio": sem_cardapio,
            # O cartão conta is_open sem olhar cardápio — a lista precisa bater
            # com ele, senão um dia o cartão diz 2 e a tela mostra 1.
            "total_abertas": sum(1 for l in lojas if l["aberta"]),
            "total": len(lojas),
        }}), 200
    finally:
        try: conn.close()
        except Exception: pass


# ---------------------------------------------------------------------------
# Monitor de saúde sob demanda
# ---------------------------------------------------------------------------
@admin_bp.route("/monitor", methods=["GET", "OPTIONS"])
def admin_monitor():
    """Roda AGORA as mesmas checagens do monitor horário e devolve o resultado.

    Existe por um motivo prático: um monitor que só se prova de hora em hora é
    um monitor em que ninguém confia. Com isto o Diego abre e vê o que ele
    veria — inclusive quando está tudo certo, que é a resposta mais difícil de
    obter de um sistema de alerta.

    NÃO envia e-mail: é consulta. O envio (com o silêncio de 6h por assunto)
    fica só no ciclo automático, senão testar aqui gastaria o silêncio e o
    alerta de verdade não sairia depois.
    """
    if request.method == "OPTIONS":
        return jsonify({}), 204
    _, user_type, error = get_user_id_from_token(request.headers.get("Authorization"))
    if error:
        return error
    if not _is_admin(user_type):
        return jsonify({"error": "Acesso negado"}), 403

    # Import local (e não no topo): datetime não estava importado neste
    # arquivo, e um NameError aqui só apareceria em execução, no dia em que o
    # Diego abrisse a tela — exatamente o tipo de erro que a compilação não
    # pega e que já mordeu neste projeto.
    import datetime as _dt
    try:
        from src.logic.monitor import coletar_alertas, CRITICO
    except Exception as e:
        return jsonify({"error": f"Monitor indisponível: {e}"}), 500

    alertas = coletar_alertas()
    return jsonify({
        "status": "success",
        "verificado_em": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        "tudo_ok": len(alertas) == 0,
        "criticos": sum(1 for g, _, _ in alertas if g == CRITICO),
        "alertas": [{"gravidade": g, "titulo": t, "detalhe": d} for g, t, d in alertas],
    }), 200


# ---------------------------------------------------------------------------
# Sugestões de restaurante — a fila de prospecção ordenada pela demanda real
# ---------------------------------------------------------------------------
@admin_bp.route("/sugestoes", methods=["GET", "OPTIONS"])
def admin_sugestoes():
    """Quais lojas os clientes estão pedindo, e quantos pediram cada uma.

    É a lista de prospecção que se constrói sozinha. Chegar num restaurante
    dizendo "sete pessoas do meu app pediram vocês esta semana" vale mais que
    qualquer argumento de comissão — deixa de ser venda e vira recado.

    Traz também `ja_existe`: se a loja sugerida JÁ está cadastrada, o problema
    não é falta de parceiro, é a loja estar invisível (sem cardápio, sem
    coordenada ou desativada). São dois problemas diferentes e a mesma tela
    precisa separar, senão o Diego vai prospectar quem já é parceiro.
    """
    if request.method == "OPTIONS":
        return jsonify({}), 204
    _, user_type, error = get_user_id_from_token(request.headers.get("Authorization"))
    if error:
        return error
    if not _is_admin(user_type):
        return jsonify({"error": "Acesso negado"}), 403

    conn = get_db_connection()
    if not conn:
        return jsonify({"error": "Banco indisponível"}), 503
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("""
                SELECT s.nome_chave,
                       MIN(s.nome)              AS nome,
                       count(*)::int            AS pedidos,
                       max(s.created_at)        AS ultimo,
                       count(*) FILTER (WHERE s.contato IS NOT NULL)::int AS com_contato,
                       (array_agg(s.contato) FILTER (WHERE s.contato IS NOT NULL))[1] AS contato,
                       EXISTS (
                         SELECT 1 FROM restaurant_profiles rp
                          WHERE chave_nome_loja(rp.restaurant_name) = s.nome_chave
                       ) AS ja_existe,
                       bool_or(s.atendida_em IS NOT NULL) AS atendida
                  FROM restaurant_suggestions s
                 GROUP BY s.nome_chave
                 ORDER BY count(*) DESC, max(s.created_at) DESC
                 LIMIT 200
            """)
            linhas = [dict(r) for r in cur.fetchall()]
        for l in linhas:
            if l.get("ultimo"):
                l["ultimo"] = l["ultimo"].isoformat()
        return jsonify({"status": "success", "sugestoes": linhas}), 200
    except Exception:
        logger.exception("Erro ao listar sugestões")
        return jsonify({"error": "Erro ao listar sugestões"}), 500
    finally:
        try: conn.close()
        except Exception: pass


@admin_bp.route("/sugestoes/atendida", methods=["POST", "OPTIONS"])
def admin_sugestao_atendida():
    """Marca (ou desmarca) "já falei com esse".

    Sem isto a fila só cresce e some a diferença entre "ninguém procurou ainda"
    e "procurei e não fechou" — que é justamente a informação que decide o que
    fazer amanhã. Marca por nome_chave, não por linha: a tela agrupa as
    sugestões da mesma loja, então desmarcar uma linha e deixar as outras
    marcadas produziria um estado que a tela não sabe mostrar.

    Não apaga nada. O contador de demanda continua valendo depois da visita.
    """
    if request.method == "OPTIONS":
        return jsonify({}), 204
    _, user_type, error = get_user_id_from_token(request.headers.get("Authorization"))
    if error:
        return error
    if not _is_admin(user_type):
        return jsonify({"error": "Acesso negado"}), 403

    body = request.get_json(silent=True) or {}
    chave = (body.get("nome_chave") or "").strip()
    if not chave:
        return jsonify({"error": "nome_chave é obrigatório"}), 400
    atendida = bool(body.get("atendida", True))

    conn = get_db_connection()
    if not conn:
        return jsonify({"error": "Banco indisponível"}), 503
    try:
        with conn.cursor() as cur:
            # NOW() do banco, não do processo: created_at já vem de lá, e duas
            # fontes de relógio numa mesma tabela é o tipo de detalhe que só
            # aparece quando a data fica estranha e ninguém sabe por quê.
            cur.execute(
                """UPDATE restaurant_suggestions
                      SET atendida_em = CASE WHEN %s THEN NOW() ELSE NULL END
                    WHERE nome_chave = %s""",
                (atendida, chave),
            )
            n = cur.rowcount
        conn.commit()
        return jsonify({
            "status": "success",
            "atualizadas": n,
            "message": "Marcada como atendida." if atendida else "Voltou pra fila.",
        }), 200
    except Exception:
        logger.exception("Erro ao marcar sugestão")
        try: conn.rollback()
        except Exception: pass
        return jsonify({"error": "Erro ao marcar sugestão"}), 500
    finally:
        try: conn.close()
        except Exception: pass


@admin_bp.route("/sugestoes", methods=["DELETE", "OPTIONS"])
def admin_apagar_sugestao():
    """Apaga uma sugestão da fila de prospecção.

    Existe porque o campo é texto livre e texto livre gera entulho: erro de
    digitação vira uma loja nova ("Pqdaria mullre" ao lado de "Padaria
    muller"), e duas linhas pra mesma padaria estragam o número que é a razão
    da tela existir.

    Apaga por nome_chave, não por linha: a tela agrupa por nome_chave, então
    apagar uma linha de um grupo deixaria a mesma loja na lista com o contador
    menor — pior que não apagar.

    NÃO é o mesmo que "já atendi". Atendida some da fila e mantém o histórico;
    apagar é pra lixo, e não tem volta.
    """
    if request.method == "OPTIONS":
        return jsonify({}), 204
    _, user_type, error = get_user_id_from_token(request.headers.get("Authorization"))
    if error:
        return error
    if not _is_admin(user_type):
        return jsonify({"error": "Acesso negado"}), 403

    chave = (request.args.get("nome_chave") or "").strip()
    if not chave:
        return jsonify({"error": "nome_chave é obrigatório"}), 400

    conn = get_db_connection()
    if not conn:
        return jsonify({"error": "Banco indisponível"}), 503
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM restaurant_suggestions WHERE nome_chave = %s", (chave,))
            n = cur.rowcount
        conn.commit()
        return jsonify({
            "status": "success",
            "apagadas": n,
            "message": "Sugestão apagada." if n else "Nada para apagar.",
        }), 200
    except Exception:
        logger.exception("Erro ao apagar sugestão")
        try: conn.rollback()
        except Exception: pass
        return jsonify({"error": "Erro ao apagar"}), 500
    finally:
        try: conn.close()
        except Exception: pass


def _centro_do_mapa(parceiros, entregadores):
    """Centro pela média dos pontos reais, com Lages como piso.

    Fixar Lages na mão funcionaria hoje e quebraria no dia da primeira cidade
    vizinha — o painel mostraria a serra enquanto a operação acontece a 40 km
    dali.
    """
    pts = [(p["lat"], p["lng"]) for p in parceiros] + \
          [(e["lat"], e["lng"]) for e in entregadores]
    if not pts:
        return {"lat": -27.8156, "lng": -50.3264}   # Lages, SC
    return {"lat": sum(p[0] for p in pts) / len(pts),
            "lng": sum(p[1] for p in pts) / len(pts)}


def _desloca(uuid_str):
    """Deslocamento fixo de ~50 a 150 m para o ponto do cliente.

    Determinístico a partir do próprio id: o mesmo pedido cai sempre no mesmo
    lugar. Sorteio a cada atualização faria o ponto tremer no mapa e pareceria
    entregador andando.

    Usa os dígitos hexadecimais do uuid direto — já são aleatórios o bastante
    e evitam trazer hashlib só pra isso.
    """
    h = uuid_str.replace("-", "")
    a = int(h[0:6], 16) / 0xFFFFFF - 0.5
    b = int(h[6:12], 16) / 0xFFFFFF - 0.5
    return a * 0.0026, b * 0.0026


@admin_bp.route("/tv/mapa", methods=["GET", "OPTIONS"])
@admin_required
def admin_tv_mapa():
    """Mapa de parede do escritório (rota /tv/mapa do admin).

    Endpoint PRÓPRIO, e não um pedaço do /tv/stats, porque as duas telas ficam
    abertas ao mesmo tempo em TVs diferentes: juntar tudo faria cada uma
    carregar o dobro do que usa.

    Três camadas, todas de dado que já existe:
      • parceiros    — onde a cidade tem loja, e quais estão abertas AGORA;
      • entregadores — quem está em campo, e onde;
      • pedidos de hoje — de onde saiu e pra onde foi.

    A COORDENADA DO CLIENTE SAI DAQUI DESLOCADA. É um painel de parede, e
    parede de escritório é vista por visita, por entregador e por quem passa na
    recepção. O ponto continua contando a história ("saiu do centro pro
    Coral") e para de ser o endereço de alguém.
    """
    if request.method == "OPTIONS":
        return jsonify({}), 204

    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "DB connection error"}), 500
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(f"""
                SELECT id, restaurant_name AS nome, latitude, longitude,
                       COALESCE(is_open,false) AS aberto,
                       COALESCE(NULLIF(TRIM(address_city),''),'') AS cidade
                  FROM {RESTAURANTS_TABLE}
                 WHERE COALESCE(approved,false) AND COALESCE(active,false)
                   AND latitude IS NOT NULL AND longitude IS NOT NULL
            """)
            parceiros = [{
                "id": str(r["id"]), "nome": r["nome"],
                "lat": float(r["latitude"]), "lng": float(r["longitude"]),
                "aberto": bool(r["aberto"]),
                "cidade": r["cidade"] or "",
            } for r in cur.fetchall()]

            # current_lat/lng é a posição de agora; latitude/longitude é o
            # endereço de cadastro. Cai no segundo só pra não sumir do mapa
            # quem ainda não mandou posição.
            #
            # Só entra com sinal de vida recente: ponto de ontem num painel "ao
            # vivo" é pior que ponto nenhum, porque sugere uma cobertura que
            # não existe.
            cur.execute("""
                SELECT id, COALESCE(vehicle_type,'') AS veiculo,
                       COALESCE(current_lat, latitude)  AS lat,
                       COALESCE(current_lng, longitude) AS lng,
                       COALESCE(is_available,false) AS disponivel,
                       COALESCE(NULLIF(TRIM(address_city),''),'') AS cidade
                  FROM delivery_profiles
                 WHERE COALESCE(approved,false)
                   AND COALESCE(current_lat, latitude) IS NOT NULL
                   AND COALESCE(current_lng, longitude) IS NOT NULL
                   AND last_heartbeat >= NOW() - INTERVAL '3 hours'
            """)
            entregadores = [{
                "id": str(r["id"]), "veiculo": (r["veiculo"] or "").lower(),
                "lat": float(r["lat"]), "lng": float(r["lng"]),
                "disponivel": bool(r["disponivel"]),
                "cidade": r["cidade"] or "",
            } for r in cur.fetchall()]

            # Pedidos de hoje: os entregues viram brilho no mapa, os em curso
            # viram linha da loja até o cliente.
            cur.execute(f"""
                SELECT o.id, o.status, o.client_latitude AS clat, o.client_longitude AS clng,
                       r.latitude AS rlat, r.longitude AS rlng,
                       r.restaurant_name AS loja,
                       COALESCE(NULLIF(TRIM(r.address_city),''),'') AS cidade,
                       o.total_amount AS valor, o.created_at
                  FROM {ORDERS_TABLE} o
                  LEFT JOIN {RESTAURANTS_TABLE} r ON r.id = o.restaurant_id
                 WHERE {_HOJE_SP('o.created_at')}
                   AND o.status NOT IN ('cancelled','canceled')
                   AND o.client_latitude IS NOT NULL AND o.client_longitude IS NOT NULL
                 ORDER BY o.created_at DESC
                 LIMIT 120
            """)
            # "Em curso" = aceito pela loja e ainda não entregue.
            #
            # A lista anterior era ("accepted","preparing","ready",
            # "out_for_delivery","picked_up"). Os dois últimos NÃO EXISTEM neste
            # sistema — nunca casaram com nada — e faltavam os dois que
            # importam: 'accepted_by_delivery' (entregador a caminho da loja) e
            # 'delivering' (na rua com o pedido).
            #
            # O efeito era o inverso do que um painel de parede serve: a entrega
            # aparecia enquanto a comida estava na COZINHA e sumia no instante em
            # que saía pra rua. Foi assim que o Diego viu o painel dizer "a
            # cidade pode pedir agora" com uma entrega acontecendo.
            EM_ROTA = ("accepted", "preparing", "ready", "accepted_by_delivery", "delivering")

            # Se alguém renomear um status lá na origem, isto aparece no log em
            # vez de o painel simplesmente ficar vazio de novo — que é um jeito
            # de quebrar que ninguém percebe olhando a tela.
            try:
                from .orders import VALID_STATUSES_INTERNAL as _VALIDOS
                _fantasmas = [s for s in EM_ROTA if s not in _VALIDOS]
                if _fantasmas:
                    logger.warning("tv/mapa: status inexistentes em EM_ROTA: %s", _fantasmas)
            except Exception:
                pass

            pedidos = []
            for r in cur.fetchall():
                oid = str(r["id"])
                dlat, dlng = _desloca(oid)
                pedidos.append({
                    "id": oid[:8],
                    "status": r["status"],
                    "entregue": r["status"] in ("delivered", "completed"),
                    "em_rota": r["status"] in EM_ROTA,
                    "lat": float(r["clat"]) + dlat,
                    "lng": float(r["clng"]) + dlng,
                    "loja": r["loja"] or "",
                    "cidade": r["cidade"] or "",
                    "loja_lat": float(r["rlat"]) if r["rlat"] is not None else None,
                    "loja_lng": float(r["rlng"]) if r["rlng"] is not None else None,
                    "valor": _safe_float(r["valor"]),
                    "hora": r["created_at"].strftime("%H:%M") if r["created_at"] else "",
                })

        try:
            raio = float(get_settings().get("platform_max_delivery_radius") or 15)
        except Exception:
            raio = 15.0

        # ── FILTRO DE CIDADE ────────────────────────────────────────────────
        # Filtra AQUI, e não no SQL, por um motivo: o `resumo` logo abaixo é
        # somado a partir destas listas. Filtrando a lista, os números do
        # painel acompanham o mapa sozinhos. Se o filtro ficasse no SQL de
        # cada consulta, bastaria esquecer um para a TV mostrar o mapa de uma
        # cidade com o "vendido hoje" de todas — que é pior que não filtrar,
        # porque ninguém desconfia de um número.
        #
        # A lista de cidades sai SEMPRE do conjunto inteiro, antes do corte:
        # calculada depois, a cidade escolhida seria a única opção e não daria
        # para voltar.
        def _norm(s):
            s = unicodedata.normalize("NFD", (s or "").strip().lower())
            return "".join(c for c in s if unicodedata.category(c) != "Mn")

        cidades = sorted({p["cidade"] for p in parceiros if p["cidade"]},
                         key=_norm)
        pedida = (request.args.get("cidade") or "").strip()
        # Entregador sem address_city não pertence a cidade nenhuma e sumiria
        # calado. O painel precisa dizer quantos ficaram de fora — ver
        # `ocultos_sem_cidade` no retorno.
        sem_cidade = sum(1 for e in entregadores if not e["cidade"])

        if pedida and _norm(pedida) not in ("", "todas"):
            alvo = _norm(pedida)
            parceiros = [x for x in parceiros if _norm(x["cidade"]) == alvo]
            entregadores = [x for x in entregadores if _norm(x["cidade"]) == alvo]
            pedidos = [x for x in pedidos if _norm(x["cidade"]) == alvo]
        else:
            pedida = ""
            sem_cidade = 0

        entregues = [p for p in pedidos if p["entregue"]]

        return jsonify({
            "status": "success",
            "data": {
                "parceiros": parceiros,
                "entregadores": entregadores,
                "pedidos": pedidos,
                "centro": _centro_do_mapa(parceiros, entregadores),
                "raio_km": raio,
                "cidades": cidades,
                "cidade": pedida,
                "ocultos_sem_cidade": sem_cidade,
                "resumo": {
                    "abertos": sum(1 for p in parceiros if p["aberto"]),
                    "parceiros": len(parceiros),
                    "em_campo": len(entregadores),
                    "disponiveis": sum(1 for e in entregadores if e["disponivel"]),
                    "entregues_hoje": len(entregues),
                    "em_rota": sum(1 for p in pedidos if p["em_rota"]),
                    "valor_hoje": round(sum(p["valor"] for p in entregues), 2),
                },
            },
        }), 200
    except Exception:
        logger.exception("Erro no /api/admin/tv/mapa")
        return jsonify({"status": "error", "message": "Erro ao montar o mapa"}), 500
    finally:
        try: conn.close()
        except Exception: pass


@admin_bp.route("/site-visitas", methods=["GET", "OPTIONS"])
def admin_site_visitas():
    """Quem entrou no site, quanta gente voltou, e de onde veio.

    A pergunta que importa aqui não é "quantas visitas" — é DE ONDE. Número
    total sobe e desce sem dizer o que fazer; origem diz onde investir a
    próxima hora de trabalho.

    `unicos` conta pessoas (anon distinto), `visitas` conta sessões. As duas
    juntas mostram se o site está trazendo gente nova ou a mesma gente
    voltando, que são situações opostas com o mesmo total.
    """
    if request.method == "OPTIONS":
        return jsonify({}), 204
    _, user_type, error = get_user_id_from_token(request.headers.get("Authorization"))
    if error:
        return error
    if not _is_admin(user_type):
        return jsonify({"error": "Acesso negado"}), 403

    try:
        dias = max(1, min(int(request.args.get("dias", 30)), 180))
    except (TypeError, ValueError):
        dias = 30

    conn = get_db_connection()
    if not conn:
        return jsonify({"error": "Banco indisponível"}), 503
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("""
                SELECT
                  count(*) FILTER (WHERE created_at >= NOW() - INTERVAL '1 day')::int      AS visitas_24h,
                  count(DISTINCT anon) FILTER (WHERE created_at >= NOW() - INTERVAL '1 day')::int AS unicos_24h,
                  count(*) FILTER (WHERE created_at >= NOW() - INTERVAL '7 days')::int     AS visitas_7d,
                  count(DISTINCT anon) FILTER (WHERE created_at >= NOW() - INTERVAL '7 days')::int AS unicos_7d,
                  count(*)::int                                                             AS visitas_total,
                  count(DISTINCT anon)::int                                                 AS unicos_total
                  FROM site_visits
            """)
            resumo = dict(cur.fetchone() or {})

            cur.execute("""
                SELECT COALESCE(NULLIF(origem,''), 'direto') AS origem,
                       count(*)::int AS visitas,
                       count(DISTINCT anon)::int AS unicos
                  FROM site_visits
                 WHERE created_at >= NOW() - (%s || ' days')::interval
                 GROUP BY 1 ORDER BY count(*) DESC LIMIT 15
            """, (str(dias),))
            origens = [dict(r) for r in cur.fetchall()]

            cur.execute("""
                SELECT dispositivo, count(*)::int AS visitas
                  FROM site_visits
                 WHERE created_at >= NOW() - (%s || ' days')::interval
                 GROUP BY 1 ORDER BY count(*) DESC
            """, (str(dias),))
            dispositivos = [dict(r) for r in cur.fetchall()]

            # Série diária: sem ela o total é um número solto. É a linha que
            # mostra se a campanha de ontem fez efeito.
            cur.execute("""
                SELECT (created_at AT TIME ZONE 'America/Sao_Paulo')::date AS dia,
                       count(*)::int AS visitas,
                       count(DISTINCT anon)::int AS unicos
                  FROM site_visits
                 WHERE created_at >= NOW() - (%s || ' days')::interval
                 GROUP BY 1 ORDER BY 1
            """, (str(dias),))
            serie = [{"dia": r["dia"].isoformat(), "visitas": r["visitas"],
                      "unicos": r["unicos"]} for r in cur.fetchall()]

        return jsonify({
            "status": "success",
            "dias": dias,
            "resumo": resumo,
            "origens": origens,
            "dispositivos": dispositivos,
            "serie": serie,
        }), 200
    except Exception:
        logger.exception("Erro ao ler visitas do site")
        return jsonify({"error": "Erro ao ler visitas"}), 500
    finally:
        try: conn.close()
        except Exception: pass


@admin_bp.route("/restaurants/<uuid:restaurant_id>/logo", methods=["POST"])
@admin_required
def admin_upload_logo(restaurant_id):
    """Sobe a capa/logo de UMA loja, pelo admin.

    POR QUE EXISTE

    Até 14/09/2026 só o PARCEIRO conseguia pôr a própria logo (rota
    /api/restaurant/upload-logo, amarrada ao token dele). Quem cadastra loja
    nova é o Diego — e loja sem imagem aparece na vitrine como um quadrado
    laranja com um prato desenhado. Ou seja: a loja estreia parecendo
    abandonada, e fica assim até o lojista lembrar de fazer uma coisa que ele
    nem sabe que existe.

    A Mister fast-food estava exatamente assim, com 60 itens no cardápio e
    `logo_url` nulo.

    ⚠️ NÃO afrouxei a rota do parceiro. Ela continua só dele, amarrada ao
    próprio token; esta aqui é outra porta, com @admin_required. Alargar a
    existente pra aceitar um id de fora seria dar ao parceiro a chance de
    escrever no perfil de outro.

    ⚠️ TETO DE TAMANHO, que a rota do parceiro não tem. Sem isto um arquivo de
    50 MB entra no balde e vira custo de armazenamento e de banda de todo
    cliente que abrir a vitrine. 4 MB é folgado pra uma capa.
    """
    if "logo" not in request.files:
        return jsonify({"status": "error", "error": "Envie o arquivo no campo 'logo'"}), 400

    arquivo = request.files["logo"]
    if not arquivo.filename:
        return jsonify({"status": "error", "error": "Arquivo sem nome"}), 400

    ext = os.path.splitext(arquivo.filename)[1].lower()
    if ext not in (".jpg", ".jpeg", ".png", ".webp"):
        return jsonify({"status": "error", "error": "Use JPG, PNG ou WEBP"}), 400

    dados = arquivo.read()
    TETO = 4 * 1024 * 1024
    if len(dados) > TETO:
        return jsonify({
            "status": "error",
            "error": f"Imagem muito grande ({len(dados)//1024//1024} MB). O limite é 4 MB.",
        }), 400
    if not dados:
        return jsonify({"status": "error", "error": "Arquivo vazio"}), 400

    conn = None
    try:
        if supabase_admin is None:
            return jsonify({"status": "error", "error": "Armazenamento indisponível"}), 503

        # Nome com o id da LOJA na frente: dá pra saber de quem é o arquivo
        # olhando o balde, e o uuid evita que uma troca de capa sobrescreva a
        # anterior enquanto alguém ainda está com a vitrine aberta.
        nome = f"{restaurant_id}_{uuid.uuid4()}{ext}"
        # ⚠️ utils/storage: a chave de serviço vai em toda chamada. O cliente
        # Supabase carrega sessão que vira `authenticated` depois de um login
        # no mesmo worker, e este bucket NÃO tem política de INSERT.
        url = storage_upload("logos", nome, dados,
                             content_type=arquivo.mimetype or "image/jpeg")

        conn = get_db_connection()
        if not conn:
            return jsonify({"status": "error", "error": "Erro de conexão com o banco"}), 500
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE restaurant_profiles SET logo_url = %s, updated_at = NOW() "
                "WHERE id = %s RETURNING restaurant_name",
                (url, str(restaurant_id)),
            )
            linha = cur.fetchone()
            if not linha:
                conn.rollback()
                return jsonify({"status": "error", "error": "Loja não encontrada"}), 404
            conn.commit()

        log_admin_action_auto("restaurante.logo",
                              f"Capa da loja {linha[0]} ({restaurant_id}) atualizada pelo admin")
        return jsonify({"status": "success", "data": {"logo_url": url, "restaurant_name": linha[0]}}), 200

    except Exception as e:
        if conn:
            conn.rollback()
        logging.exception("Falha ao subir logo da loja %s", restaurant_id)
        return jsonify({"status": "error", "error": f"Não foi possível salvar a imagem: {e}"}), 500
    finally:
        if conn:
            conn.close()


@admin_bp.route("/restaurants/<uuid:restaurant_id>/migrar-fotos", methods=["POST"])
@admin_required
def admin_migrar_fotos(restaurant_id):
    """Traz as fotos do cardápio de um servidor de fora pro nosso armazenamento.

    POR QUE EXISTE

    O cardápio da Mister fast-food foi importado em 13/09/2026 e as 60 imagens
    continuaram apontando pro servidor da Come Come — um CONCORRENTE. Se eles
    tirarem as imagens, renomearem a pasta ou bloquearem link de fora, o
    cardápio inteiro fica cego de uma vez, e a gente descobre pelo cliente.

    Serve pra qualquer importação futura: é a mesma situação toda vez que um
    cardápio entra de fora.

    ⚠️ EM LOTES, e não tudo de uma vez. Cada imagem é um download mais um
    upload; 60 delas passam do tempo que o gunicorn dá pra uma requisição
    (ver a nota do apagão de 13/09 — o worker morre em silêncio). `limite`
    controla o lote e a resposta diz quantas faltam: é apertar de novo.

    ⚠️ CONFERE O TIPO DO CONTEÚDO, não o status. Host que devolve página de
    erro com HTTP 200 é comum — este projeto já foi mordido por isso com os
    sons do app do cliente. Sem esta checagem a gente guardaria HTML dentro de
    um arquivo .jpg e a foto sumiria sem erro nenhum.

    Nunca desiste no meio: imagem que falhar fica como está, com o motivo na
    resposta, e as outras seguem.
    """
    corpo = request.get_json(silent=True) or {}
    try:
        limite = max(1, min(int(corpo.get("limite") or 20), 40))
    except (TypeError, ValueError):
        limite = 20

    if supabase_admin is None:
        return jsonify({"status": "error", "error": "Armazenamento indisponível"}), 503

    # O que já é nosso não se toca. Sem isto, apertar duas vezes baixaria e
    # subiria tudo de novo, gerando lixo no balde a cada clique.
    marca_nossa = (os.environ.get("SUPABASE_URL") or "supabase.co").rstrip("/")

    conn = None
    migradas, falhas, restantes = [], [], 0
    try:
        conn = get_db_connection()
        if not conn:
            return jsonify({"status": "error", "error": "Erro de conexão com o banco"}), 500

        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(
                "SELECT id, name, image_url FROM menu_items "
                " WHERE restaurant_id = %s AND image_url IS NOT NULL AND image_url <> '' "
                "   AND image_url NOT LIKE %s "
                " ORDER BY name",
                (str(restaurant_id), f"%{marca_nossa}%"),
            )
            pendentes = [dict(r) for r in cur.fetchall()]

        restantes = max(0, len(pendentes) - limite)

        for item in pendentes[:limite]:
            url_antiga = item["image_url"]
            try:
                r = requests.get(url_antiga, timeout=12, headers={
                    "User-Agent": "InksaDelivery/1.0 (suporte@inksadelivery.com.br)"
                })
                tipo = (r.headers.get("content-type") or "").lower()
                if r.status_code != 200 or not tipo.startswith("image/"):
                    falhas.append({"item": item["name"],
                                   "motivo": f"resposta {r.status_code}, tipo '{tipo or 'desconhecido'}'"})
                    continue
                if len(r.content) > 6 * 1024 * 1024:
                    falhas.append({"item": item["name"], "motivo": "imagem acima de 6 MB"})
                    continue

                ext = {"image/jpeg": ".jpg", "image/jpg": ".jpg", "image/png": ".png",
                       "image/webp": ".webp", "image/gif": ".gif"}.get(tipo.split(";")[0], ".jpg")
                nome = f"{restaurant_id}/{item['id']}{ext}"

                # utils/storage: chave de serviço explícita — ver menu.py.
                nova = storage_upload("menu-images", nome, r.content,
                                      content_type=tipo.split(";")[0])

                with conn.cursor() as cur2:
                    cur2.execute("UPDATE menu_items SET image_url = %s, updated_at = NOW() WHERE id = %s",
                                 (nova, item["id"]))
                conn.commit()
                migradas.append(item["name"])
            except Exception as e:
                conn.rollback()
                falhas.append({"item": item["name"], "motivo": f"{type(e).__name__}: {e}"[:120]})

        log_admin_action_auto(
            "cardapio.migrar-fotos",
            f"Loja {restaurant_id}: {len(migradas)} fotos trazidas, {len(falhas)} falhas, {restantes} restantes")

        return jsonify({"status": "success", "data": {
            "migradas": len(migradas), "falhas": falhas, "restantes": restantes,
            "nomes": migradas,
        }}), 200
    except Exception as e:
        logging.exception("Falha ao migrar fotos da loja %s", restaurant_id)
        return jsonify({"status": "error", "error": str(e)}), 500
    finally:
        if conn:
            conn.close()


@admin_bp.route("/restaurants/<uuid:restaurant_id>/fotos-em-lote", methods=["POST"])
@admin_required
def admin_fotos_em_lote(restaurant_id):
    """Recebe um ZIP de fotos e casa cada uma com o item pelo NOME DO ARQUIVO.

    POR QUE EXISTE

    A outra rota (migrar-fotos) puxa a imagem do endereço que já está no item —
    serve quando o cardápio veio importado com as fotos hospedadas fora. Não
    serve quando a foto está na máquina de quem cadastra, que é o caso comum:
    o lojista manda as fotos por WhatsApp e alguém precisa pô-las no sistema,
    uma a uma, 60 vezes.

    Em 14/09/2026 o Diego pediu explicitamente pra NÃO depender do servidor da
    Come Come (um concorrente) pra montar o cardápio da Mister fast-food. Com
    isto ele sobe um arquivo só, do computador dele.

    COMO CASA: pelo nome do arquivo, comparado ao nome do item sem acento e sem
    pontuação. "x-bacon-com-ovo.jpg" acha "X - bacon com ovo".

    ⚠️ NÃO ADIVINHA POR SEMELHANÇA. Só casa quando bate exatamente (depois de
    normalizar). Tentei casar por aproximação ao montar este cardápio e o
    resultado foi foto de sanduíche numa porção de coração — duas vezes.
    Foto errada num cardápio é pior que foto nenhuma: a pessoa pede achando
    que vem uma coisa e recebe outra. O que não casar volta na resposta, pra
    quem enviou renomear e mandar de novo.
    """
    if "zip" not in request.files:
        return jsonify({"status": "error", "error": "Envie o arquivo .zip no campo 'zip'"}), 400
    envio = request.files["zip"]
    dados = envio.read()
    if len(dados) > 40 * 1024 * 1024:
        return jsonify({"status": "error", "error": "O pacote passa de 40 MB"}), 400
    if supabase_admin is None:
        return jsonify({"status": "error", "error": "Armazenamento indisponível"}), 503

    import zipfile, unicodedata, io as _io

    def chave(t):
        t = unicodedata.normalize("NFD", (t or "").lower())
        t = "".join(c for c in t if unicodedata.category(c) != "Mn")
        return re.sub(r"[^a-z0-9]+", "", t)

    conn = None
    postas, sem_item, falhas = [], [], []
    try:
        conn = get_db_connection()
        if not conn:
            return jsonify({"status": "error", "error": "Erro de conexão com o banco"}), 500
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("SELECT id, name FROM menu_items WHERE restaurant_id = %s", (str(restaurant_id),))
            porchave = {chave(r["name"]): (r["id"], r["name"]) for r in cur.fetchall()}

        with zipfile.ZipFile(_io.BytesIO(dados)) as z:
            for nome_arq in z.namelist():
                if nome_arq.endswith("/"):
                    continue
                base = os.path.splitext(os.path.basename(nome_arq))[0]
                ext = os.path.splitext(nome_arq)[1].lower()
                if ext not in (".jpg", ".jpeg", ".png", ".webp"):
                    continue
                alvo = porchave.get(chave(base))
                if not alvo:
                    sem_item.append(os.path.basename(nome_arq))
                    continue
                item_id, item_nome = alvo
                try:
                    conteudo = z.read(nome_arq)
                    if len(conteudo) > 6 * 1024 * 1024:
                        falhas.append({"arquivo": nome_arq, "motivo": "acima de 6 MB"})
                        continue
                    tipo = {".png": "image/png", ".webp": "image/webp"}.get(ext, "image/jpeg")
                    caminho = f"{restaurant_id}/{item_id}{ext}"
                    url = storage_upload("menu-images", caminho, conteudo,
                                         content_type=tipo)
                    with conn.cursor() as c2:
                        c2.execute("UPDATE menu_items SET image_url = %s, updated_at = NOW() WHERE id = %s",
                                   (url, item_id))
                    conn.commit()
                    postas.append(item_nome)
                except Exception as e:
                    conn.rollback()
                    falhas.append({"arquivo": nome_arq, "motivo": f"{type(e).__name__}: {e}"[:110]})

        log_admin_action_auto("cardapio.fotos-em-lote",
                              f"Loja {restaurant_id}: {len(postas)} fotos aplicadas, "
                              f"{len(sem_item)} sem item correspondente, {len(falhas)} falhas")
        return jsonify({"status": "success", "data": {
            "aplicadas": len(postas), "nomes": postas,
            "sem_item": sem_item, "falhas": falhas,
        }}), 200
    except zipfile.BadZipFile:
        return jsonify({"status": "error", "error": "O arquivo não é um .zip válido"}), 400
    except Exception as e:
        logging.exception("Falha no envio em lote de fotos da loja %s", restaurant_id)
        return jsonify({"status": "error", "error": str(e)}), 500
    finally:
        if conn:
            conn.close()


# ---------------------------------------------------------------------------
# PEDIDOS: a lista e o DOSSIÊ de um pedido
#
# Até 30/12/2026 o detalhe de um pedido não existia em tela nenhuma. A aba
# Transações do /relatorios mostra 8 colunas; `orders` tem 57. Para responder
# "esse pedido saiu certo?" era preciso abrir o banco e escrever SQL à mão —
# foi o que fiz no pedido #1061 da Moretti, e é essa ida ao banco que estas
# duas rotas eliminam.
#
# ⚠️ `delivery_type` é atributo da LOJA, não do pedido. Escrever `o.delivery_type`
# derrubou a rota /pedidos/andamento por um dia inteiro (ver comentário lá).
# O pedido guarda `is_pickup`; quem entrega sai de restaurant_profiles.
#
# ⚠️ Todas as colunas de data de `orders` são timestamptz, então converter para
# America/Sao_Paulo é seguro aqui — diferente de `next_run_time` do scheduler,
# que é timestamp pelado e atrasa 3h.
# ---------------------------------------------------------------------------

def _minutos(inicio, fim):
    """Minutos inteiros entre dois instantes; None se faltar algum dos dois.

    None e 0 dizem coisas diferentes e a tela mostra cada um do seu jeito:
    None é "essa etapa não aconteceu", 0 é "aconteceu na mesma hora".
    """
    if not inicio or not fim:
        return None
    # TRUNCA, nao arredonda: /pedidos/andamento usa floor() no SQL, e o mesmo
    # pedido de 63min36s nao pode aparecer como 63 min num lugar e 64 noutro.
    return int((fim - inicio).total_seconds() // 60)


def _iso(dt):
    """Data em ISO-8601 com fuso, que é o que o `new Date()` do navegador lê."""
    return dt.isoformat() if dt else None


@admin_bp.route("/pedidos", methods=["GET", "OPTIONS"])
@admin_required
def pedidos_lista():
    """Lista de pedidos com busca e filtros, para a tela /pedidos do admin.

    Diferente de /transactions, que devolve um pedaço do payload compartilhado
    do painel e corta em 200: aqui a busca é por número de pedido, loja ou
    pessoa, e a paginação é de verdade.
    """
    if request.method == "OPTIONS":
        return jsonify({}), 204

    date_from = (request.args.get("from") or "").strip() or None
    date_to   = (request.args.get("to") or "").strip() or None
    estado    = (request.args.get("status") or "").strip().lower() or None
    loja_id   = (request.args.get("restaurant_id") or "").strip() or None
    busca     = (request.args.get("q") or "").strip()
    try:
        limite = min(max(int(request.args.get("limit", 50)), 1), 200)
    except (TypeError, ValueError):
        limite = 50
    try:
        pulo = max(int(request.args.get("offset", 0)), 0)
    except (TypeError, ValueError):
        pulo = 0

    where, params = [], []
    if date_from:
        where.append("(o.created_at AT TIME ZONE 'America/Sao_Paulo')::date >= %s")
        params.append(date_from)
    if date_to:
        where.append("(o.created_at AT TIME ZONE 'America/Sao_Paulo')::date <= %s")
        params.append(date_to)
    if estado:
        where.append("LOWER(o.status) = %s")
        params.append(estado)
    if loja_id:
        where.append("o.restaurant_id = %s")
        params.append(loja_id)
    if busca:
        # Só dígitos procura o NÚMERO do pedido; o resto procura gente e loja.
        # O cast para text evita depender do tipo da coluna `numero`.
        if busca.isdigit():
            where.append("o.numero::text = %s")
            params.append(busca)
        else:
            where.append("(rp.restaurant_name ILIKE %s"
                         " OR CONCAT_WS(' ', cp.first_name, cp.last_name) ILIKE %s"
                         " OR CONCAT_WS(' ', dp.first_name, dp.last_name) ILIKE %s)")
            params.extend(["%" + busca + "%"] * 3)
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""

    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Banco indisponível."}), 500
    try:
        # ⚠️ Sem _fetchall aqui, pelo mesmo motivo da rota /pedidos/andamento:
        # ele devolve [] quando a query quebra, e lista vazia não pode ter a
        # mesma cara que consulta com erro.
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(f"""
                SELECT o.id, o.numero, o.status, o.status_pagamento,
                       o.created_at, o.accepted_at, o.preparing_at, o.completed_at,
                       o.total_amount, o.total_amount_items, o.delivery_fee,
                       o.payment_method, o.comissao_plataforma, o.margem_frete,
                       o.desconto_clube, o.desconto_parceiro,
                       o.payout_status, o.archived_at, o.is_pickup,
                       rp.delivery_type AS loja_entrega_tipo,
                       rp.restaurant_name AS loja,
                       NULLIF(TRIM(CONCAT_WS(' ', cp.first_name, cp.last_name)), '') AS cliente,
                       NULLIF(TRIM(CONCAT_WS(' ', dp.first_name, dp.last_name)), '') AS entregador,
                       COUNT(*) OVER () AS total_linhas
                  FROM {ORDERS_TABLE} o
                  LEFT JOIN restaurant_profiles rp ON o.restaurant_id = rp.id
                  LEFT JOIN client_profiles cp     ON o.client_id   = cp.id
                  LEFT JOIN delivery_profiles dp   ON o.delivery_id = dp.id
                {where_sql}
                 ORDER BY o.created_at DESC
                 LIMIT %s OFFSET %s
            """, (*params, limite, pulo))
            linhas = [dict(r) for r in cur.fetchall()]

        total = _safe_int(linhas[0].get("total_linhas")) if linhas else 0
        itens = []
        for r in linhas:
            r.pop("total_linhas", None)
            itens.append({
                "id": str(r["id"]),
                "numero": r.get("numero"),
                "status": r.get("status"),
                "status_pagamento": r.get("status_pagamento"),
                "created_at": _iso(r.get("created_at")),
                "completed_at": _iso(r.get("completed_at")),
                "loja": r.get("loja") or "—",
                "cliente": r.get("cliente") or "—",
                "entregador": r.get("entregador"),
                "quem_entrega": _quem_entrega(r.get("loja_entrega_tipo"), r.get("is_pickup")),
                "total_amount": _safe_float(r.get("total_amount")),
                "total_itens": _safe_float(r.get("total_amount_items")),
                "delivery_fee": _safe_float(r.get("delivery_fee")),
                "payment_method": r.get("payment_method") or "—",
                "comissao": _safe_float(r.get("comissao_plataforma")),
                "margem_frete": _safe_float(r.get("margem_frete")),
                "desconto_clube": _safe_float(r.get("desconto_clube")),
                "desconto_parceiro": _safe_float(r.get("desconto_parceiro")),
                "payout_status": r.get("payout_status"),
                "arquivado": bool(r.get("archived_at")),
                "min_ate_aceite": _minutos(r.get("created_at"), r.get("accepted_at")),
                "min_total": _minutos(r.get("created_at"), r.get("completed_at")),
            })

        return jsonify({"status": "success", "data": {
            "itens": itens, "total": total, "limit": limite, "offset": pulo,
        }}), 200
    except Exception as e:
        logging.exception("Falha ao listar pedidos no admin")
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        conn.close()


def _quem_entrega(delivery_type, is_pickup):
    """Quem leva o pedido, em uma palavra que a tela possa mostrar crua."""
    if is_pickup:
        return "retirada"
    return "loja" if (delivery_type or "").lower() == "own" else "plataforma"


@admin_bp.route("/pedidos/<uuid:order_id>", methods=["GET", "OPTIONS"])
@admin_required
def pedido_dossie(order_id):
    """TUDO que o banco sabe sobre um pedido, numa resposta só.

    Reúne o que antes exigia cinco consultas à mão: o pedido, as pessoas, os
    itens, a decomposição do dinheiro, a linha do tempo, o cupom, os repasses
    e a ocorrência, se houve.

    ⚠️ Esta rota é de LEITURA. Arquivar e devolver à fila continuam nas suas
    próprias rotas, com os seus próprios registros de auditoria.
    """
    if request.method == "OPTIONS":
        return jsonify({}), 204

    # Import na mesma edição do uso: normalizar() aguenta os TRÊS formatos em
    # que `orders.items` aparece (lista, string JSON e {"items": [...]}), e
    # produtos_do_pedido() ainda tira a linha sintética de "Taxa de Entrega".
    from ..utils.pedido_itens import normalizar, produtos_do_pedido

    oid = str(order_id)
    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Banco indisponível."}), 500
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(f"""
                SELECT o.*,
                       rp.restaurant_name AS loja_nome,
                       rp.phone           AS loja_telefone,
                       rp.delivery_type   AS loja_entrega_tipo,
                       rp.fundador        AS loja_fundador,
                       rp.fundador_ate    AS loja_fundador_ate,
                       NULLIF(TRIM(CONCAT_WS(' ', cp.first_name, cp.last_name)), '') AS cliente_nome,
                       cp.phone       AS cliente_telefone,
                       cp.club_level  AS cliente_clube,
                       NULLIF(TRIM(CONCAT_WS(' ', dp.first_name, dp.last_name)), '') AS entregador_nome,
                       dp.phone        AS entregador_telefone,
                       dp.vehicle_type AS entregador_veiculo
                  FROM {ORDERS_TABLE} o
                  LEFT JOIN restaurant_profiles rp ON o.restaurant_id = rp.id
                  LEFT JOIN client_profiles cp     ON o.client_id   = cp.id
                  LEFT JOIN delivery_profiles dp   ON o.delivery_id = dp.id
                 WHERE o.id = %s
            """, (oid,))
            linha = cur.fetchone()
            if not linha:
                return jsonify({"status": "error", "message": "Pedido não encontrado."}), 404
            o = dict(linha)

            cur.execute("""
                SELECT status, de_status, message, created_at
                  FROM order_status_events
                 WHERE order_id = %s
                 ORDER BY created_at ASC
            """, (oid,))
            eventos = [dict(r) for r in cur.fetchall()]

            # O cupom sai de coupon_redemptions; `paid_by` é quem BANCA o
            # desconto (a loja, saindo do repasse dela, ou a plataforma).
            cur.execute("""
                SELECT c.code, c.discount_type, c.discount_value, c.paid_by,
                       c.somente_digitado, cr.created_at
                  FROM coupon_redemptions cr
                  JOIN coupons c ON c.id = cr.coupon_id
                 WHERE cr.order_id = %s
            """, (oid,))
            cupons = [dict(r) for r in cur.fetchall()]

            # O repasse de VERDADE, já liquidado. `payout_status` do pedido diz
            # a intenção; payout_items diz o que de fato foi pago e por quem.
            cur.execute("""
                SELECT pi.partner_type, pi.gross_amount, pi.fee, pi.net_amount,
                       pi.payout_id, p.status AS payout_status, p.created_at
                  FROM payout_items pi
                  LEFT JOIN payouts p ON p.id = pi.payout_id
                 WHERE pi.order_id = %s
            """, (oid,))
            repasses = [dict(r) for r in cur.fetchall()]

            cur.execute("""
                SELECT reason, notes, resolution, outcome, fault,
                       refund_amount, refund_status, courier_charge,
                       created_at, resolved_at, auto_decided
                  FROM delivery_incidents
                 WHERE order_id = %s
                 ORDER BY created_at ASC
            """, (oid,))
            ocorrencias = [dict(r) for r in cur.fetchall()]

        itens_crus = normalizar(o.get("items"))
        produtos   = produtos_do_pedido(o.get("items"))

        # --- o dinheiro, na ordem em que ele acontece -----------------------
        itens_v    = _safe_float(o.get("total_amount_items"))
        frete      = _safe_float(o.get("delivery_fee"))
        d_parceiro = _safe_float(o.get("desconto_parceiro"))
        d_clube    = _safe_float(o.get("desconto_clube"))
        pago       = _safe_float(o.get("total_amount"))
        comissao   = _safe_float(o.get("comissao_plataforma"))
        margem     = _safe_float(o.get("margem_frete"))
        rep_loja   = _safe_float(o.get("valor_repassado_restaurante"))
        rep_entreg = _safe_float(o.get("valor_repassado_entregador"))

        # Confere se a conta fecha: itens + frete - descontos deve dar o pago.
        # Diferença acima de um centavo é defeito, e a tela precisa DIZER isso
        # em vez de mostrar números bonitos que não somam.
        esperado  = round(itens_v + frete - d_parceiro - d_clube, 2)
        diferenca = round(pago - esperado, 2)

        dados = {
            "id": oid,
            "numero": o.get("numero"),
            "status": o.get("status"),
            "status_pagamento": o.get("status_pagamento"),
            "arquivado": bool(o.get("archived_at")),
            "cancelamento": o.get("cancellation_reason"),
            "observacoes": o.get("notes"),

            "quando": {
                "criado": _iso(o.get("created_at")),
                "aceito": _iso(o.get("accepted_at")),
                "em_preparo": _iso(o.get("preparing_at")),
                "entregue": _iso(o.get("completed_at")),
                "atualizado": _iso(o.get("updated_at")),
                "arquivado": _iso(o.get("archived_at")),
                "loja_parada_desde": _iso(o.get("loja_parado_at")),
                "prep_estimado_min": _safe_int(o.get("estimated_prep_time")) or None,
            },
            # Os vãos entre as etapas, que é o que se olha para saber onde
            # o pedido demorou. None = a etapa não aconteceu.
            "tempos_min": {
                "ate_aceite":  _minutos(o.get("created_at"),   o.get("accepted_at")),
                "ate_preparo": _minutos(o.get("accepted_at"),  o.get("preparing_at")),
                "na_entrega":  _minutos(o.get("preparing_at"), o.get("completed_at")),
                "total":       _minutos(o.get("created_at"),   o.get("completed_at")),
            },

            "loja": {
                "id": str(o.get("restaurant_id")) if o.get("restaurant_id") else None,
                "nome": o.get("loja_nome") or o.get("restaurant_name") or "—",
                "telefone": o.get("loja_telefone"),
                "fundador": bool(o.get("loja_fundador")),
                "fundador_ate": _iso(o.get("loja_fundador_ate")) if hasattr(o.get("loja_fundador_ate"), "isoformat") else o.get("loja_fundador_ate"),
            },
            "cliente": {
                "id": str(o.get("client_id")) if o.get("client_id") else None,
                "nome": o.get("cliente_nome") or o.get("client_name") or "—",
                "telefone": o.get("cliente_telefone"),
                "clube": o.get("cliente_clube"),
            },
            "entregador": {
                "id": str(o.get("delivery_id")) if o.get("delivery_id") else None,
                "nome": o.get("entregador_nome") or o.get("deliveryman_name"),
                "telefone": o.get("entregador_telefone"),
                "veiculo": o.get("entregador_veiculo"),
            },

            "entrega": {
                "quem": _quem_entrega(o.get("loja_entrega_tipo"), o.get("is_pickup")),
                "retirada": bool(o.get("is_pickup")),
                "endereco": o.get("delivery_address"),
                "distancia_km": _safe_float(o.get("delivery_distance_km")) or None,
                "lat": _safe_float(o.get("client_latitude")) or None,
                "lng": _safe_float(o.get("client_longitude")) or None,
                "origem_coord": o.get("client_coord_origem"),
                "peso_kg": _safe_float(o.get("peso_total_kg")) or None,
                "confirmada_por": o.get("delivery_confirmed_by"),
                "nota_confirmacao": o.get("delivery_confirm_note"),
                "tentativas_codigo": _safe_int(o.get("code_attempts")),
                "recusas_na_oferta": _safe_int(o.get("offer_pass_count")),
                "restricao_idade": bool(o.get("age_restricted")),
            },

            "dinheiro": {
                "itens": itens_v,
                "frete": frete,
                "desconto_parceiro": d_parceiro,
                "desconto_clube": d_clube,
                # O pedido costuma gravar clube_nivel NULO mesmo quando houve
                # desconto do Clube (conferido no #1061: desconto 2,45 e nivel
                # vazio). Sem a alternativa do perfil, a tela diria "Desconto do
                # Clube" sem dizer de qual nivel -- justo o que se quer saber.
                "clube_nivel": o.get("clube_nivel") or o.get("cliente_clube"),
                "pago_pelo_cliente": pago,
                "comissao_plataforma": comissao,
                "margem_frete": margem,
                "repasse_loja": rep_loja,
                "repasse_entregador": rep_entreg,
                "fica_na_inksa": round(comissao + margem, 2),
                "forma": o.get("payment_method"),
                "gateway": o.get("payment_provider"),
                "troco_para": _safe_float(o.get("change_for")) or None,
                "transacao": o.get("id_transacao_mp"),
                "soma_esperada": esperado,
                "diferenca": diferenca,
                "conta_fecha": abs(diferenca) < 0.011,
            },

            "repasse": {
                "status": o.get("payout_status"),
                "payout_loja": str(o.get("restaurant_payout_id")) if o.get("restaurant_payout_id") else None,
                "payout_entregador": str(o.get("delivery_payout_id")) if o.get("delivery_payout_id") else None,
                "itens": [{
                    "parte": r.get("partner_type"),
                    "bruto": _safe_float(r.get("gross_amount")),
                    "taxa": _safe_float(r.get("fee")),
                    "liquido": _safe_float(r.get("net_amount")),
                    "status": r.get("payout_status"),
                    "quando": _iso(r.get("created_at")),
                } for r in repasses],
            },

            "codigos": {
                "coleta": o.get("pickup_code"),
                "entrega": o.get("delivery_code"),
                "verificacao": o.get("verification_code"),
            },

            "itens": [{
                "nome": i.get("title") or i.get("name") or "—",
                "qtd": _safe_int(i.get("quantity") or i.get("qty") or 1),
                "preco": _safe_float(i.get("price") or i.get("unit_price")),
                "observacao": i.get("notes") or i.get("observacao"),
                # `opcoes` e como o checkout realmente grava (conferido no #1061
                # da Moretti). Os outros dois nomes ficam porque ha tres caminhos
                # de criacao de pedido e cada um grava do seu jeito.
                "adicionais": i.get("opcoes") or i.get("addons") or i.get("adicionais") or [],
            } for i in produtos if isinstance(i, dict)],
            "itens_brutos": len(itens_crus),

            "linha_do_tempo": [{
                "de": e.get("de_status"),
                "para": e.get("status"),
                "mensagem": e.get("message"),
                "quando": _iso(e.get("created_at")),
            } for e in eventos],

            "cupons": [{
                "codigo": c.get("code"),
                "tipo": c.get("discount_type"),
                "valor": _safe_float(c.get("discount_value")),
                "bancado_por": c.get("paid_by"),
                "somente_digitado": bool(c.get("somente_digitado")),
                "quando": _iso(c.get("created_at")),
            } for c in cupons],

            "ocorrencias": [{
                "motivo": x.get("reason"),
                "notas": x.get("notes"),
                "resolucao": x.get("resolution"),
                "desfecho": x.get("outcome"),
                "culpa": x.get("fault"),
                "estorno": _safe_float(x.get("refund_amount")),
                "estorno_status": x.get("refund_status"),
                "cobranca_entregador": _safe_float(x.get("courier_charge")),
                "automatica": bool(x.get("auto_decided")),
                "quando": _iso(x.get("created_at")),
                "resolvida_em": _iso(x.get("resolved_at")),
            } for x in ocorrencias],
        }
        return jsonify({"status": "success", "data": dados}), 200
    except Exception as e:
        logging.exception("Falha ao montar o dossiê do pedido %s", oid)
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        conn.close()
