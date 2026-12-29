"""
Public restaurant endpoints — no authentication required.
Registered at /api/restaurants (plural).

Assumes restaurant_profiles has boolean columns `approved` and `active`.
If those columns don't exist yet, add them via migration:
    ALTER TABLE restaurant_profiles
      ADD COLUMN IF NOT EXISTS approved BOOLEAN DEFAULT TRUE,
      ADD COLUMN IF NOT EXISTS active   BOOLEAN DEFAULT TRUE;
"""

import logging
import traceback
import time as _time  # módulo time. O `time` importado abaixo é a CLASSE do
                     # datetime — não dá pra usar um pelo outro.
from datetime import datetime, date, time

import psycopg2
import psycopg2.extras
from flask import Blueprint, request, jsonify

from ..utils.helpers import get_db_connection
from ..utils.precos import preco_vigente, em_promocao, percentual_desconto

logger = logging.getLogger(__name__)

public_restaurants_bp = Blueprint("public_restaurants", __name__)


# ─── helpers ──────────────────────────────────────────────────────────────────

def _serialize(obj):
    if isinstance(obj, dict):
        return {k: _serialize(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_serialize(i) for i in obj]
    if isinstance(obj, (datetime, date, time)):
        return obj.isoformat()
    return obj


def _get_conn():
    conn = get_db_connection()
    if not conn:
        raise RuntimeError("Erro de conexão com o banco de dados")
    return conn


# ── Quantas cidades a plataforma tem, em cache curto ─────────────────────────
#
# Esta contagem roda no caminho MAIS quente que existe: cliente abrindo o app
# pela primeira vez, antes de a localização resolver. É uma ida a São Paulo
# (~177ms) numa rota que já faz outras — e a resposta só muda quando entra uma
# LOJA DE CIDADE NOVA, o que acontece algumas vezes por ano.
#
# 60s de cache é seguro aqui porque o efeito de errar é minúsculo: uma cidade
# nova demora no máximo um minuto pra passar a contar. Não é preço, não é
# estoque, não é status de pedido.
#
# ⚠️ Cache de processo, não compartilhado: com mais de um worker cada um tem o
# seu. Tudo bem — não precisa ser coerente entre eles.
_CIDADES_CACHE = {"valor": None, "ate": 0.0}
# Vale pros DOIS caches desta vitrine (cidades e limiar de destaque).
_TTL_CACHE_VITRINE_S = 60.0


# ── Limiar do destaque na vitrine, em cache curto ────────────────────────────
#
# Mesma história da contagem de cidades: roda em TODA chamada da vitrine e a
# resposta só muda quando o Diego mexe nos níveis do Clube no admin — algumas
# vezes por ano. Uma ida a São Paulo (~177ms) por requisição, para reler um
# número que não mudou.
#
# 60s é seguro porque errar aqui atrasa no máximo um minuto a entrada de uma
# loja no destaque. Não é preço, não é status de pedido.
_DESTAQUE_CACHE = {"valor": None, "ate": 0.0}


def _limiar_destaque(cur):
    """Menor min_activity entre os níveis com `featured_listing`. None = ninguém."""
    agora = _time.monotonic()
    if agora < _DESTAQUE_CACHE["ate"]:
        return _DESTAQUE_CACHE["valor"]
    cur.execute("""
        SELECT MIN(min_activity) AS t FROM public.club_levels
         WHERE audience = 'restaurant' AND is_active
           AND COALESCE((benefits->>'featured_listing')::boolean, false) = true
    """)
    linha = cur.fetchone()
    # ⚠️ None é resposta VÁLIDA (nenhum nível dá destaque) — por isso a validade
    # do cache é a hora, não "valor is not None". Testar o valor faria a consulta
    # rodar de novo em toda chamada justamente no caso em que ela é inútil.
    _DESTAQUE_CACHE["valor"] = linha['t'] if linha and linha['t'] is not None else None
    _DESTAQUE_CACHE["ate"] = agora + _TTL_CACHE_VITRINE_S
    return _DESTAQUE_CACHE["valor"]


def _contar_cidades(cur):
    agora = _time.monotonic()
    if _CIDADES_CACHE["valor"] is not None and agora < _CIDADES_CACHE["ate"]:
        return _CIDADES_CACHE["valor"]
    cur.execute("""
        SELECT COUNT(DISTINCT LOWER(TRIM(rp.address_city)))
          FROM restaurant_profiles rp
          LEFT JOIN users u ON u.id = rp.user_id
         WHERE COALESCE(rp.approved, TRUE) = TRUE
           AND COALESCE(rp.active, TRUE) = TRUE
           AND COALESCE(u.is_active, TRUE) = TRUE
           AND rp.latitude IS NOT NULL AND rp.longitude IS NOT NULL
           AND NULLIF(TRIM(COALESCE(rp.address_city, '')), '') IS NOT NULL
           AND EXISTS (SELECT 1 FROM menu_items mi
                        WHERE mi.restaurant_id = rp.id
                          AND COALESCE(mi.is_available, TRUE) = TRUE)
    """)
    n = int((cur.fetchone() or [0])[0] or 0)
    _CIDADES_CACHE["valor"] = n
    _CIDADES_CACHE["ate"] = agora + _TTL_CACHE_VITRINE_S
    return n


def _close(conn):
    try:
        conn.close()
    except Exception:
        pass


# ─── vitrine de cupons ───────────────────────────────────────────────────────
# O cupom do parceiro só serve pra trazer pedido se o cliente souber que ele
# existe. Estas funções montam a "etiqueta de promoção" que aparece no card da
# loja e a lista de cupons da página dela.

# Ticket de referência usado só pra ORDENAR cupons entre si (qual vira a
# etiqueta do card). Não entra em nenhum cálculo de cobrança.
_TICKET_REFERENCIA = 50.0


def _rotulo_cupom(c, delivery_fee=0):
    tipo = c.get("discount_type")
    valor = float(c.get("discount_value") or 0)
    if tipo == "free_delivery":
        return "Frete grátis"
    if tipo == "percentage":
        return f"{valor:.0f}% OFF"
    return f"R$ {valor:.2f}".replace(".", ",") + " OFF"


def _peso_cupom(c, delivery_fee=0):
    """Quanto o cupom valeria num pedido de referência — só pra escolher qual
    aparece no card quando a loja tem mais de um."""
    tipo = c.get("discount_type")
    valor = float(c.get("discount_value") or 0)
    if tipo == "percentage":
        return _TICKET_REFERENCIA * valor / 100.0
    if tipo == "free_delivery":
        return float(delivery_fee or 0) or 6.0
    return valor


def _buscar_cupons_ativos(cur, restaurant_ids):
    """{restaurant_id: [cupons ativos]} para as lojas passadas.

    Uma consulta só pra lista inteira — um SELECT por card faria N+1 na home,
    que é a tela mais acessada do app.
    """
    if not restaurant_ids:
        return {}
    cur.execute(
        """
        SELECT id, restaurant_id, code, discount_type, discount_value,
               min_order_value, description
          FROM public.coupons
         -- ::uuid[] é obrigatório: a lista chega como texto e "uuid = text"
         -- não existe no Postgres — sem o cast a home inteira devolvia 500.
         WHERE restaurant_id = ANY(%s::uuid[])
           AND is_active IS TRUE
           -- Cupom de campanha externa (rádio, panfleto) fica FORA da vitrine:
           -- ele só vale pra quem digitar o código. Se aparecesse aqui,
           -- qualquer cliente pegaria e o uso deixaria de provar de onde a
           -- pessoa veio, que é justamente pra isso que ele existe.
           -- Isto NÃO desativa o cupom: /validate continua aceitando.
           AND NOT somente_digitado
           AND (valid_until IS NULL OR valid_until >= NOW())
           AND (max_uses IS NULL OR COALESCE(uses_count, 0) < max_uses)
         ORDER BY created_at DESC
        """,
        (list(restaurant_ids),),
    )
    por_loja = {}
    for row in cur.fetchall():
        c = dict(row)
        c["id"] = str(c["id"])
        rid = str(c.pop("restaurant_id"))
        c["discount_value"] = float(c["discount_value"] or 0)
        c["min_order_value"] = float(c["min_order_value"] or 0)
        c["label"] = _rotulo_cupom(c)
        por_loja.setdefault(rid, []).append(c)
    return por_loja


# ─── GET /api/restaurants/ ───────────────────────────────────────────────────

@public_restaurants_bp.get("/")
@public_restaurants_bp.get("")
def list_restaurants():
    """
    Lista restaurantes aprovados e ativos.

    Query params
    ------------
    category  : filtra por category ou cuisine_type (ILIKE)
    search    : busca em restaurant_name (ILIKE)
    user_lat  : latitude do usuário (para calcular distância)
    user_lon  : longitude do usuário
    """
    category = (request.args.get("category") or "").strip()
    search   = (request.args.get("search")   or "").strip()
    city     = (request.args.get("city")     or "").strip()  # filtra por cidade escolhida
    state    = (request.args.get("state")    or "").strip().upper()  # UF escolhida
    user_lat = request.args.get("user_lat", type=float)
    user_lon = request.args.get("user_lon", type=float)
    # Paginação: cap padrão evita payload ilimitado conforme o catálogo cresce
    limit  = request.args.get("limit",  default=50, type=int)
    offset = request.args.get("offset", default=0,  type=int)
    limit  = max(1, min(limit, 100))
    offset = max(0, offset)

    conn = None
    try:
        conn = _get_conn()
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:

            has_coords = bool(user_lat and user_lon)

            # ⚠️ SEM COORDENADA E SEM CIDADE, O RAIO NÃO É APLICADO — está logo
            # abaixo, no `if has_coords and not city and not state`. O cliente
            # que recusa a permissão de localização, ou que abre pela primeira
            # vez, cai justamente nesse caso e recebe a plataforma INTEIRA.
            #
            # Enquanto só existe Lages isso é inofensivo: "tudo" é Lages mesmo.
            # No dia em que entrar a primeira loja de outra cidade, um cliente
            # de Lages passa a ver loja onde não dá pra pedir — e só descobre no
            # fim do carrinho, que é o pior lugar pra descobrir.
            #
            # Então a regra é: sem como saber ONDE o cliente está, só entrego a
            # lista se a plataforma tiver UMA cidade só (não há o que confundir).
            # Com duas ou mais, devolvo lista vazia e um aviso pro app pedir a
            # cidade — o seletor já existe no topo da tela do cliente.
            #
            # A contagem espelha exatamente o que a consulta principal considera
            # visível: aprovada, ativa, dono ativo, com coordenada e com
            # cardápio. Contar loja escondida faria a trava disparar por causa
            # de quem ninguém vê.
            # 🔴 CORRIGIDO EM 21/10/2026 — A TRAVA ACIMA CUSTAVA 100% DOS
            # VISITANTES NOVOS.
            #
            # Até aqui, este ponto devolvia `data: []` e o app trocava a lista
            # inteira por "De qual cidade você é?". O raciocínio estava certo no
            # papel e errado na prática: o teste do funil de 21/10 mostrou que
            # quem chega pelo link do Instagram NÃO VÊ UMA ÚNICA LOJA — tela
            # vazia, pedindo cidade, com cinco lojas abertas e 165 itens atrás
            # dela. Bate com os números: 53 cadastros, 1 cliente de fora que já
            # pediu, e `cart_items_count = 0` em TODOS os perfis.
            #
            # O risco que a trava evitava (alguém de Lages escolher loja de
            # Fraiburgo e descobrir no fim do carrinho) é real, mas é
            # hipotético e recuperável. A tela vazia é certa e definitiva: a
            # pessoa fecha o app e não volta.
            #
            # Agora a lista VAI, e a flag continua indo junto — virou AVISO, não
            # porta. O app mostra uma faixa convidando a filtrar por cidade, com
            # as lojas visíveis embaixo. Quem quiser filtrar, filtra; quem só
            # quer ver comida, vê comida.
            _precisa_cidade = False
            _n_cidades = 0
            if not has_coords and not city and not state:
                _n_cidades = _contar_cidades(cur)
                if _n_cidades > 1:
                    _precisa_cidade = True
                    logger.info("Listagem sem localização com %s cidades — "
                                "entregando a lista e avisando o app.", _n_cidades)
            dist_expr = (
                "ROUND((earth_distance(ll_to_earth(rp.latitude, rp.longitude),"
                " ll_to_earth(%s, %s)) / 1000)::numeric, 2)"
                if has_coords else "NULL"
            )

            # Só restaurantes aprovados/ativos (e cujo usuário não foi
            # desativado pelo admin) aparecem publicamente.
            where = ["COALESCE(rp.approved, TRUE) = TRUE", "COALESCE(rp.active, TRUE) = TRUE",
                     "COALESCE(u.is_active, TRUE) = TRUE",
                     # SEM COORDENADAS A LOJA NÃO APARECE. Sem lat/lng não dá pra
                     # calcular frete nem distância, e ela escapava do filtro de
                     # raio — uma loja de outra cidade aparecia pra qualquer
                     # cliente. Fica escondida até geocodificar o endereço.
                     "rp.latitude IS NOT NULL", "rp.longitude IS NOT NULL",
                     # LOJA SEM NENHUM ITEM NO CARDÁPIO NÃO APARECE.
                     #
                     # Mesma lógica das coordenadas, um passo adiante: a gente
                     # já escondia o que quebra o FRETE, e deixava passar o que
                     # quebra a VENDA. Loja aberta e vazia é pior que loja
                     # fechada — o cliente entra, não acha nada pra pedir, e
                     # não volta. Aconteceu no primeiro dia do parceiro novo
                     # (18/08): loja aberta, zero itens, ninguém avisado.
                     #
                     # Escondida, não bloqueada: o parceiro segue mexendo no
                     # app à vontade e reaparece sozinho no minuto em que
                     # cadastrar o primeiro item. Bloquear seria receber quem
                     # está chegando com um "não".
                     """EXISTS (SELECT 1 FROM menu_items mi
                                 WHERE mi.restaurant_id = rp.id
                                   AND COALESCE(mi.is_available, TRUE) = TRUE)"""]
            params = []

            # Clube: destaque = parceiros cujo FATURAMENTO do mês alcança um
            # nível com featured_listing. threshold = menor min_activity desses
            # níveis (que para o parceiro é expresso em reais).
            # Volume EFETIVO (maior entre este mês e o anterior), o MESMO que
            # decide a comissão e o nível na tela do parceiro. Usar só o mês
            # corrente aqui faria a loja sumir do destaque todo dia 1º,
            # enquanto o app dela continuaria dizendo "Ouro".
            # Correlacionado por `rp.id`, então não gasta placeholder.
            from ..utils.club import restaurant_volume_efetivo_sql
            _volume_sql = restaurant_volume_efetivo_sql("rp.id")
            featured_threshold = _limiar_destaque(cur)

            if has_coords:
                # params for dist_expr come first in SELECT
                params += [user_lat, user_lon]
            # params do CASE de destaque (logo após o dist_expr, ainda no SELECT)
            params += [featured_threshold, featured_threshold]

            # Filtro por RAIO de atendimento: quando temos as coordenadas do
            # cliente, só mostra lojas dentro do raio da plataforma — é o que
            # separa as cidades (o cliente vê só o que dá pra atender).
            # Quando o cliente ESCOLHE uma cidade no seletor, ignora o raio (ele
            # quer ver aquela cidade, mesmo estando longe/em outro lugar).
            if has_coords and not city and not state:
                from ..utils.platform_settings import get_settings as _get_settings
                radius_km = float(_get_settings()["platform_max_delivery_radius"])
                # A loja de ENTREGA PRÓPRIA pode encurtar esse raio: ela cobra
                # taxa fixa em qualquer distância, então um pedido a 30 km sairia
                # do bolso dela. Quem não configurou (NULL) segue no raio da
                # plataforma — o de menor valor entre os dois é o que vale.
                # O CASE amarra o raio próprio ao delivery_type='own': se a loja
                # voltar pra entrega da plataforma, um valor antigo na coluna
                # não fica limitando ela em silêncio.
                where.append(
                    "earth_distance(ll_to_earth(rp.latitude, rp.longitude), ll_to_earth(%s, %s)) <= "
                    "LEAST(%s, COALESCE(CASE WHEN rp.delivery_type = 'own' "
                    "THEN rp.own_delivery_radius_km END, %s) * 1000.0)"
                )
                params += [user_lat, user_lon, radius_km * 1000.0, radius_km]

            if category:
                where.append("(rp.category ILIKE %s OR rp.cuisine_type ILIKE %s)")
                params += [f"%{category}%", f"%{category}%"]

            if search:
                where.append("rp.restaurant_name ILIKE %s")
                params.append(f"%{search}%")

            if city:
                where.append("rp.address_city ILIKE %s")
                params.append(city)

            # UF sozinha (sem cidade) = "me mostra o estado inteiro". Compara
            # normalizado porque no cadastro isso é texto livre: a base tem
            # 'SP' e 'Sp' hoje, e sem UPPER/TRIM a loja sumiria do filtro.
            if state:
                where.append("UPPER(TRIM(rp.address_state)) = %s")
                params.append(state)

            where_sql  = "WHERE " + " AND ".join(where)
            _base_order = "distance_km ASC NULLS LAST" if has_coords else "rp.restaurant_name"
            order_sql  = f"ORDER BY is_featured DESC, {_base_order}"

            # Busca limit+1 para saber se há próxima página sem um COUNT extra
            params += [limit + 1, offset]

            cur.execute(
                f"""
                SELECT
                    rp.id,
                    rp.restaurant_name,
                    COALESCE(rp.trade_name, rp.business_name)  AS trade_name,
                    rp.logo_url,
                    NULL AS cover_url,
                    COALESCE(rp.cuisine_type, rp.category)     AS cuisine_type,
                    rp.category,
                    COALESCE(rp.segment, 'restaurante')        AS segment,
                    -- CIDADE. Não é dado novo nem sensível: já sai em /cities
                    -- e está na vitrine do cliente. Desce aqui porque quem
                    -- consome esta lista SEM mandar coordenada (o site
                    -- institucional) recebe as lojas de TODAS as cidades, e
                    -- sem este campo não tem como dizer de onde cada uma é —
                    -- "lojas de Lages" vira mentira no dia em que entrar a
                    -- primeira loja de fora.
                    rp.address_city,
                    rp.is_open,
                    COALESCE((SELECT ROUND(AVG(r.rating)::numeric, 1) FROM restaurant_reviews r WHERE r.restaurant_id = rp.id), 0)                     AS rating,
                    COALESCE(rp.delivery_fee, 0)                AS delivery_fee,
                    (jsonb_typeof(rp.delivery_fee_tiers) = 'array'
                     AND jsonb_array_length(rp.delivery_fee_tiers) > 0)               AS frete_por_faixa,
                    COALESCE(rp.minimum_order, 0)                AS minimum_order,
                    rp.delivery_time                            AS delivery_time,
                    rp.delivery_type,
                    -- Retirada no local: a vitrine mostra o selo "retira aqui",
                    -- que é o que faz a loja continuar vendendo quando não há
                    -- entregador online.
                    COALESCE(rp.accepts_pickup, false)          AS accepts_pickup,
                    {dist_expr}                                 AS distance_km,
                    -- O nível do parceiro passou a ser medido em REAIS
                    -- faturados no mês, não em quantidade de pedidos. A conta
                    -- vem de utils/club (restaurant_month_volume_sql) pra ser
                    -- a MESMA que decide o nível na tela dele: se divergisse,
                    -- ele leria "Ouro" no app e não apareceria em destaque.
                    CASE WHEN %s::numeric IS NOT NULL AND (
                            {_volume_sql}
                         ) >= %s::numeric THEN 1 ELSE 0 END       AS is_featured
                FROM restaurant_profiles rp
                LEFT JOIN users u ON u.id = rp.user_id
                {where_sql}
                {order_sql}
                LIMIT %s OFFSET %s
                """,
                params,
            )

            rows = [_serialize(dict(r)) for r in cur.fetchall()]
            has_more = len(rows) > limit
            rows = rows[:limit]

            # Etiqueta de promoção no card: o melhor cupom ativo da loja.
            cupons_por_loja = _buscar_cupons_ativos(cur, [str(r["id"]) for r in rows])
            for r in rows:
                lista = cupons_por_loja.get(str(r["id"])) or []
                r["has_coupon"] = bool(lista)
                r["promo_label"] = (
                    max(lista, key=lambda c: _peso_cupom(c, r.get("delivery_fee")))["label"]
                    if lista else None
                )
        return jsonify({
            "status": "success",
            "data": rows,
            "has_more": has_more,
            "limit": limit,
            "offset": offset,
            # Aviso, não porta: a lista acima vai cheia. O app usa isto pra
            # mostrar uma faixa sugerindo o filtro por cidade. Ver o comentário
            # longo lá em cima.
            "precisa_escolher_cidade": _precisa_cidade,
            "cidades_disponiveis": _n_cidades,
        }), 200

    except Exception as e:
        logger.exception("Erro ao listar restaurantes: %s", e)
        return jsonify({"error": "Erro ao buscar restaurantes"}), 500
    finally:
        if conn:
            _close(conn)


# ─── GET /api/restaurants/cities ────────────────────────────────────────────
# Cidades que TÊM restaurante aprovado/ativo — alimenta o seletor de cidade do
# cliente (ele filtra os restaurantes pela cidade escolhida).

@public_restaurants_bp.get("/states")
def list_states():
    """UFs que têm loja vendendo, com quantas cidades cada uma.

    Primeiro degrau do seletor (Estado → Cidade). Sem ele, ao abrir a segunda
    praça a lista de cidades vira uma rolagem sem fim e o cliente de Lages tem
    que caçar Lages no meio de tudo.

    A UF é normalizada aqui (UPPER + TRIM) porque no cadastro ela é texto
    livre: hoje a base tem 'SP' e 'Sp' convivendo. Sem normalizar, o mesmo
    estado apareceria duas vezes no seletor.

    Loja SEM UF preenchida não some do app — ela simplesmente não entra neste
    seletor. Recusar cadastro incompleto aqui esconderia loja que funciona.
    """
    conn = None
    try:
        conn = _get_conn()
        with conn.cursor() as cur:
            cur.execute("""
                SELECT UPPER(TRIM(address_state)) AS uf,
                       COUNT(DISTINCT LOWER(TRIM(address_city))) AS cidades
                  FROM restaurant_profiles
                 WHERE COALESCE(approved, TRUE) = TRUE
                   AND COALESCE(active, TRUE) = TRUE
                   AND NULLIF(TRIM(address_state), '') IS NOT NULL
                   AND NULLIF(TRIM(address_city), '')  IS NOT NULL
                 GROUP BY 1
                 ORDER BY 1
            """)
            estados = [{"uf": r[0], "cidades": int(r[1])} for r in cur.fetchall()]
        return jsonify(estados), 200
    except Exception as e:
        logger.error(f"Erro em list_states: {e}")
        return jsonify([]), 200  # fail-soft: sem estados, o seletor cai direto em cidades
    finally:
        if conn:
            _close(conn)


@public_restaurants_bp.get("/cities")
def list_cities():
    """Cidades com loja vendendo. `?state=SC` restringe à UF (segundo degrau).

    Sem o parâmetro devolve tudo — mantém funcionando qualquer versão do app
    que ainda não conheça o seletor de estado.
    """
    uf = (request.args.get("state") or "").strip().upper()
    conn = None
    try:
        conn = _get_conn()
        with conn.cursor() as cur:
            sql = """
                SELECT DISTINCT NULLIF(TRIM(address_city), '') AS city
                  FROM restaurant_profiles
                 WHERE COALESCE(approved, TRUE) = TRUE
                   AND COALESCE(active, TRUE) = TRUE
                   AND NULLIF(TRIM(address_city), '') IS NOT NULL
            """
            params = []
            if uf:
                sql += " AND UPPER(TRIM(address_state)) = %s"
                params.append(uf)
            sql += " ORDER BY city"
            cur.execute(sql, params)
            cities = [r[0] for r in cur.fetchall()]
        return jsonify(cities), 200
    except Exception as e:
        logger.error(f"Erro em list_cities: {e}")
        return jsonify([]), 200  # fail-soft: sem cidades, o seletor só não abre
    finally:
        if conn:
            _close(conn)


# ─── GET /api/restaurants/<restaurant_id> ───────────────────────────────────

@public_restaurants_bp.get("/slug/<slug>")
def get_restaurant_by_slug(slug):
    """Resolve o apelido do link público (/loja/<slug>) para o id da loja.

    Existe porque ninguém cola um UUID na bio do Instagram. A rota
    /restaurantes/<uuid> do app do cliente já era pública e funcionava; o que
    faltava era um endereço que o parceiro consiga divulgar.

    Devolve só o necessário para a tela redirecionar. Os dados completos
    continuam vindo do endpoint por id — assim existe um caminho só para
    carregar loja, e não dois que podem divergir.

    404 quando o slug não existe, ou quando a loja não está aprovada e ativa:
    link de loja fora do ar não pode abrir uma página meio funcionando.
    """
    conn = None
    try:
        conn = _get_conn()
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(
                """
                SELECT rp.id, rp.restaurant_name, rp.slug
                  FROM restaurant_profiles rp
                  LEFT JOIN users u ON u.id = rp.user_id
                 WHERE lower(rp.slug) = lower(%s)
                   AND COALESCE(rp.approved, false)
                   AND COALESCE(rp.active, false)
                 LIMIT 1
                """,
                (slug,),
            )
            row = cur.fetchone()
        if not row:
            return jsonify({"status": "error", "error": "Loja não encontrada"}), 404
        return jsonify({"status": "success", "data": {
            "id": str(row["id"]),
            "restaurant_name": row["restaurant_name"],
            "slug": row["slug"],
        }}), 200
    except Exception:
        logger.exception("Erro em get_restaurant_by_slug")
        return jsonify({"status": "error", "error": "Erro interno"}), 500
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


def _situacao_entregadores(loja):
    """Se esta loja tem quem entregue agora. Alimenta o aviso e a trava.

    Devolve {cadastrados, online_agora, bloqueado, titulo, detalhe}.

    TRÊS CASOS QUE NÃO BLOQUEIAM, e cada um por um motivo diferente:

    1. LOJA DE ENTREGA PRÓPRIA. Ela não usa entregador da Inksa; travar aqui
       fecharia uma loja que entrega sozinha sem problema nenhum.
    2. NÃO DEU PRA APURAR (loja sem coordenada, tropeço de banco). Falha de
       leitura não é ausência de entregador — fechar a loja por causa disso
       custa venda de verdade e não protege ninguém.
    3. Tem alguém ONLINE agora. O caminho normal.

    A diferença entre `cadastrados = 0` e `online_agora = 0` é o que o cliente
    precisa saber: no primeiro caso a região não é atendida e voltar mais
    tarde não adianta; no segundo é só ninguém em serviço agora.
    """
    vazio = {"cadastrados": None, "online_agora": None, "bloqueado": False,
             "titulo": None, "detalhe": None}

    if (loja.get("delivery_type") or "platform") != "platform":
        return vazio

    try:
        from ..utils.carga import contar_capazes
        from ..utils.platform_settings import get_settings
        cadastrados, online_agora = contar_capazes(
            0, loja.get("latitude"), loja.get("longitude"), get_settings())
    except Exception:
        logger.warning("Não deu pra apurar entregadores da loja %s", loja.get("id"),
                       exc_info=True)
        return vazio

    if cadastrados is None or online_agora is None:
        return vazio

    if online_agora > 0:
        return {"cadastrados": cadastrados, "online_agora": online_agora,
                "bloqueado": False, "titulo": None, "detalhe": None}

    # ⚠️ RETIRADA NO LOCAL DESARMA O BLOQUEIO. Sem isto a trava que eu criei
    # para não vender sem entregador passaria a impedir também o pedido que
    # FUNCIONA sem entregador — o cliente veria "não dá para pedir" numa loja
    # onde ele podia simplesmente ir buscar. A loja continua sem entrega, mas
    # não está mais fechada para vender.
    if loja.get("accepts_pickup"):
        return {
            "cadastrados": cadastrados,
            "online_agora": 0,
            "bloqueado": False,
            "titulo": "Só retirada no local agora",
            "detalhe": (
                "Nenhum entregador está em serviço no momento, então a entrega "
                "está indisponível. Mas você pode pedir e retirar no balcão, "
                "sem taxa de entrega."
            ),
        }

    return {
        "cadastrados": cadastrados,
        "online_agora": 0,
        "bloqueado": True,
        "titulo": "Sem entregadores ativos na sua região",
        "detalhe": (
            "Nenhum entregador está em serviço agora. Assim que alguém entrar, "
            "a loja volta a aceitar pedidos — tente daqui a pouco."
            if cadastrados > 0 else
            "Ainda não temos entregadores cadastrados para atender esta região."
        ),
    }


@public_restaurants_bp.get("/<uuid:restaurant_id>")
def get_restaurant(restaurant_id):
    """
    Retorna os dados públicos de um restaurante aprovado e ativo.

    404  se não encontrado, não aprovado ou inativo.
    """
    conn = None
    try:
        conn = _get_conn()
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(
                """
                SELECT
                    rp.id,
                    rp.restaurant_name,
                    rp.slug,
                    COALESCE(rp.trade_name, rp.business_name)     AS trade_name,
                    rp.logo_url,
                    NULL AS cover_url,
                    rp.description,
                    COALESCE(rp.cuisine_type, rp.category)        AS cuisine_type,
                    CONCAT_WS(', ',
                        NULLIF(TRIM(COALESCE(rp.address_street,       '')), ''),
                        NULLIF(TRIM(COALESCE(rp.address_number,       '')), ''),
                        NULLIF(TRIM(COALESCE(rp.address_neighborhood, '')), ''),
                        NULLIF(TRIM(COALESCE(rp.address_city,         '')), ''),
                        NULLIF(TRIM(COALESCE(rp.address_state,        '')), '')
                    )                                             AS address,
                    rp.is_open,
                    COALESCE((SELECT ROUND(AVG(r.rating)::numeric, 1) FROM restaurant_reviews r WHERE r.restaurant_id = rp.id), 0)                        AS rating,
                    COALESCE(rp.delivery_fee, 0)                  AS delivery_fee,
                    (jsonb_typeof(rp.delivery_fee_tiers) = 'array'
                     AND jsonb_array_length(rp.delivery_fee_tiers) > 0)                 AS frete_por_faixa,
                    COALESCE(rp.minimum_order, 0)                 AS minimum_order,
                    rp.delivery_time                              AS delivery_time,
                    rp.phone,
                    rp.category,
                    rp.delivery_type,
                    -- FALSE, não TRUE: dinheiro nasce desligado desde
                    -- 24/09/2026 (ver a migration dinheiro_so_na_entrega_propria).
                    -- Um padrão aqui discordando do padrão da coluna faria
                    -- a vitrine oferecer dinheiro numa loja que o banco diz
                    -- que não aceita.
                    COALESCE(rp.accepts_cash, FALSE) AS accepts_cash,
                    -- Sem isto o carrinho não teria como oferecer a retirada.
                    COALESCE(rp.accepts_pickup, false) AS accepts_pickup,
                    rp.latitude,
                    rp.longitude
                FROM restaurant_profiles rp
                LEFT JOIN users u ON u.id = rp.user_id
                WHERE rp.id = %s
                  AND COALESCE(rp.approved, TRUE) = TRUE
                  AND COALESCE(rp.active, TRUE) = TRUE
                  AND COALESCE(u.is_active, TRUE) = TRUE
                """,
                (str(restaurant_id),),
            )
            row = cur.fetchone()
            if not row:
                return jsonify({"error": "Restaurante não encontrado"}), 404

            data = _serialize(dict(row))
            # Cupons desta loja: o cliente vê o código na própria página, sem
            # precisar ter visto a divulgação do parceiro em outro lugar.
            cupons = _buscar_cupons_ativos(cur, [str(restaurant_id)]).get(str(restaurant_id), [])
            data["coupons"] = cupons
            data["has_coupon"] = bool(cupons)
            data["promo_label"] = (
                max(cupons, key=lambda c: _peso_cupom(c, data.get("delivery_fee")))["label"]
                if cupons else None
            )

        # TEM QUEM ENTREGUE? A pergunta é respondida AQUI, antes do cardápio.
        #
        # Aceitar pedido sem entregador é o pior desfecho possível: o cliente
        # já pagou, a loja já produziu, e alguém tem que desfazer os dois na
        # mão. Uma venda não feita custa menos que isso.
        #
        # Cabe nesta rota porque ela roda no ABRIR DA LOJA e já traz lat/lng —
        # a conta usa a posição da LOJA, não a do cliente, então dá pra avisar
        # antes de a pessoa informar endereço e antes de montar carrinho.
        data["entregadores"] = _situacao_entregadores(data)

        return jsonify({"status": "success", "data": data}), 200

    except Exception as e:
        logger.exception("Erro ao buscar restaurante %s: %s", restaurant_id, e)
        return jsonify({"error": "Erro ao buscar restaurante"}), 500
    finally:
        if conn:
            _close(conn)


# ─── GET /api/restaurants/<restaurant_id>/menu ──────────────────────────────

# Janela do ranking. "Mais pedidos" precisa de prazo, senão o campeão de um ano
# atrás congela o topo do cardápio para sempre e a loja não consegue mudar o
# que vende — nem quando tira o item de linha.
_JANELA_MAIS_PEDIDOS_DIAS = 90


def _vendas_por_item(cur, restaurant_id, dias=_JANELA_MAIS_PEDIDOS_DIAS):
    """Unidades vendidas por item DESTA loja na janela. {menu_item_id: unidades}.

    Conta por `menu_item_id`, nunca pelo nome: casar por nome quebra no dia em
    que o parceiro renomeia "X-Salada" para "X Salada" — o histórico do item
    zeraria e ele despencaria do ranking sem ninguém entender por quê.

    Pedido cancelado/estornado não é venda. Linha de frete não tem
    menu_item_id, então cai fora sozinha no WHERE.

    NUNCA DERRUBA O CARDÁPIO. Qualquer tropeço aqui devolve {} e a tela
    desenha o cardápio normal, só sem o ranking — mas loga com stack, porque
    ranking silenciosamente vazio é indistinguível de loja sem vendas.
    """
    try:
        cur.execute(
            """
            WITH linhas AS (
                SELECT jsonb_array_elements(
                         CASE jsonb_typeof(o.items)
                           WHEN 'array'  THEN o.items
                           WHEN 'string' THEN (o.items #>> '{}')::jsonb
                           WHEN 'object' THEN COALESCE(o.items->'items', '[]'::jsonb)
                           ELSE '[]'::jsonb
                         END) AS item
                  FROM orders o
                 WHERE o.restaurant_id = %s
                   AND o.items IS NOT NULL
                   AND o.created_at >= now() - make_interval(days => %s)
                   AND COALESCE(o.status, '') NOT IN (
                       'cancelled', 'canceled', 'cancelado', 'rejected',
                       'rejeitado', 'payment_failed', 'refunded', 'estornado')
            )
            SELECT item->>'menu_item_id' AS mid,
                   SUM(CASE WHEN item->>'quantity' ~ '^[0-9]+(\\.[0-9]+)?$'
                            THEN (item->>'quantity')::numeric
                            ELSE 1 END) AS unidades
              FROM linhas
             WHERE item->>'menu_item_id' IS NOT NULL
             GROUP BY 1
            """,
            (str(restaurant_id), int(dias)),
        )
        return {r[0]: int(r[1] or 0) for r in cur.fetchall()}
    except Exception:
        logger.warning("Ranking de mais pedidos falhou na loja %s — cardápio segue sem ele",
                       restaurant_id, exc_info=True)
        return {}


@public_restaurants_bp.get("/<uuid:restaurant_id>/menu")
def get_restaurant_menu(restaurant_id):
    """
    Retorna o cardápio de um restaurante agrupado por categoria.

    Resposta
    --------
    {
      "status": "success",
      "categories": [
        {
          "name": "Hambúrgueres",
          "items": [
            { "id": "...", "name": "...", "description": "...",
              "price": 29.90, "image_url": "...", "available": true }
          ]
        }
      ]
    }
    """
    conn = None
    try:
        conn = _get_conn()
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:

            # Validate restaurant exists and is accessible (aprovado/ativo)
            cur.execute(
                """
                SELECT rp.id
                FROM restaurant_profiles rp
                LEFT JOIN users u ON u.id = rp.user_id
                WHERE rp.id = %s
                  AND COALESCE(rp.approved, TRUE) = TRUE
                  AND COALESCE(rp.active, TRUE) = TRUE
                  AND COALESCE(u.is_active, TRUE) = TRUE
                """,
                (str(restaurant_id),),
            )
            if not cur.fetchone():
                return jsonify({"error": "Restaurante não encontrado"}), 404

            cur.execute(
                """
                SELECT
                    id,
                    name,
                    description,
                    price,
                    promo_price,
                    COALESCE(category, 'Outros') AS category,
                    is_available                 AS available,
                    image_url,
                    -- O carrinho precisa saber ANTES de pagar se tem item
                    -- para maiores: é o que dispara a declaração de idade
                    -- no checkout (ver utils/idade.py).
                    COALESCE(age_restricted, false) AS age_restricted
                FROM menu_items
                WHERE restaurant_id = %s
                ORDER BY category, is_available DESC, name
                """,
                (str(restaurant_id),),
            )
            # ITEM ESGOTADO APARECE, CINZA — não some mais.
            #
            # Antes havia `AND is_available = TRUE` aqui: o item simplesmente
            # desaparecia do cardápio. Some do cliente, mas some também a
            # informação de que a loja TEM aquilo — um cardápio de 40 itens com
            # 12 esgotados parecia um cardápio de 28, e a loja menor do que é.
            #
            # Agora vêm todos, com o campo `available`, e a tela desenha o
            # esgotado apagado e sem botão. A ordenação põe os disponíveis
            # primeiro DENTRO de cada categoria — quem está comprando não
            # deveria rolar por cima do que não pode comprar.
            #
            # ⚠️ ISTO NÃO É SÓ VISUAL. Com o item visível, três lugares que
            # dependiam de ele não existir passam a importar:
            #   1. o carrinho pode receber esgotado (a tela bloqueia o toque);
            #   2. o "pedir de novo" precisa filtrar (usePedirDeNovo);
            #   3. o servidor precisa RECUSAR no fechamento do pedido — é a
            #      única barreira que não depende de o app estar certo.
            # Os três foram tratados junto com esta mudança.
            # PROMOÇÃO — `price` sai daqui já valendo "o que você paga".
            #
            # Isso é de propósito e é o contrário do que parece natural. Se
            # `price` continuasse sendo o cheio e a promoção viesse só num
            # campo novo, todo lugar do app que já lê `price` (carrinho,
            # total, "pedir de novo") cobraria o valor antigo — e o servidor,
            # que valida com preco_vigente(), recusaria o pedido por
            # divergência. O cliente veria "Preço dos itens inválido" sem ter
            # feito nada. Ver utils/precos.py.
            items = []
            for r in cur.fetchall():
                bruto = dict(r)
                vigente = preco_vigente(bruto)
                promo = em_promocao(bruto)
                item = _serialize(bruto)
                item['price'] = vigente
                # Só existe quando a promoção vale de verdade: assim a tela
                # não precisa decidir se desenha o riscado, ela só pergunta
                # se o campo veio.
                item['original_price'] = float(bruto['price']) if promo else None
                item['discount_percent'] = percentual_desconto(bruto) if promo else 0
                item.pop('promo_price', None)
                items.append(item)

            # MAIS PEDIDOS — DENTRO do `with`, e depois do fetchall acima.
            #
            # Duas restrições que se apertam: rodar ANTES do loop descartaria as
            # linhas do cardápio, que ainda não foram lidas; rodar FORA do bloco
            # usa um cursor já fechado. A primeira versão caiu na segunda — e
            # como o helper devolve {} em qualquer falha, a resposta continuava
            # 200 com o ranking eternamente vazio. Só apareceu porque eu fui
            # conferir o número em produção; a tela não teria como acusar.
            vendas = _vendas_por_item(cur, restaurant_id)
            for item in items:
                item['vendas'] = int(vendas.get(str(item.get('id')), 0))

        # Group by category in Python — preserves insertion order (Python 3.7+)
        grouped: dict[str, list] = {}
        for item in items:
            cat = item.pop("category") or "Outros"
            grouped.setdefault(cat, []).append(item)

        categories = [{"name": cat, "items": itms} for cat, itms in grouped.items()]
        # Quantos itens JÁ FORAM VENDIDOS na janela. A tela usa isto para decidir
        # se mostra a opção "Mais pedidos": com a loja sem histórico, o botão
        # existiria e não faria nada — controle morto é pior que ausente.
        return jsonify({
            "status": "success",
            "categories": categories,
            "ranking": {
                "itens_com_venda": sum(1 for v in vendas.values() if v > 0),
                "janela_dias": _JANELA_MAIS_PEDIDOS_DIAS,
            },
        }), 200

    except Exception as e:
        logger.exception("Erro ao buscar cardápio do restaurante %s: %s", restaurant_id, e)
        return jsonify({"error": "Erro ao buscar cardápio"}), 500
    finally:
        if conn:
            _close(conn)
