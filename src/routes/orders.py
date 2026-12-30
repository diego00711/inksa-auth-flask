# src/routes/orders.py
import uuid
import json
import random
import secrets
import string
from datetime import datetime
from flask import Blueprint, request, jsonify, current_app
import psycopg2
import psycopg2.extras
import logging
import sentry_sdk
from ..utils.helpers import get_db_connection, get_user_id_from_token, supabase, supabase_admin
from src.extensions import limiter
from ..utils.pedido_itens import eh_linha_de_frete
# Import na MESMA edição do uso. Sobe arquivo com a chave de serviço
# explícita, sem depender da sessão do cliente — ver utils/storage.py.
from ..utils.storage import upload as storage_upload
# Import na MESMA edição do uso. Baixa na criação (1 dos 3 caminhos que criam
# pedido) e devolução nos 2 cancelamentos — ver utils/estoque.py.
from ..utils.estoque import baixar as baixar_estoque, devolver as devolver_estoque

try:
    from .gamification_routes import (
        award_completion_points as _award_completion_points,
        award_first_order_bonus as _award_first_order_bonus,
        award_points_for_action as _award_points_for_action,
    )
except Exception:
    _award_completion_points = None
    _award_first_order_bonus = None
    _award_points_for_action = None

try:
    from ..services.notification_service import send_push_notification as _send_push
except Exception:
    _send_push = None

try:
    from ..utils.referrals import qualificar_por_entrega as _qualificar_indicacao
except Exception:
    _qualificar_indicacao = None


def _get_fcm_token(cur, table: str, user_id: str):
    """Busca fcm_token de um perfil. Retorna None silenciosamente se falhar."""
    try:
        cur.execute(f"SELECT fcm_token FROM {table} WHERE id = %s", (user_id,))
        row = cur.fetchone()
        return row['fcm_token'] if row else None
    except Exception:
        return None


def _notify(token, title, body, data=None, urgente=False, fixa=False, tag=None,
            destino=None):
    """Dispara push notification de forma defensiva — nunca propaga exceções.

    ⚠️ ENVIO SÍNCRONO, E ISSO É DELIBERADO.

    Em 29/08/2026 eu troquei isto por uma thread daemon, pra que a rota
    /complete respondesse sem esperar o FCM (o entregador via o modal girar
    ~2s depois de o pedido já constar entregue nos outros apps).

    REVERTIDO NO MESMO DIA: logo após o deploy, os pushes de "pedido aceito" e
    "pedido retirado" pararam de chegar. Não consegui provar a causa — a
    configuração do worker fica no painel do Render e eu não a enxergo —, mas
    o fato é que funcionava antes e parou depois.

    A troca estava errada de qualquer jeito: dois segundos de espera incomodam;
    aviso que não chega faz o cliente achar que o pedido sumiu. Se um dia isso
    voltar a incomodar, o caminho certo é fila de verdade (worker separado),
    não thread solta dentro do processo web.

    `urgente=True` manda pelo canal de alta importância do Android (som,
    vibração e heads-up mesmo com o app fechado ou com outro app por cima).

    Só DOIS eventos são urgentes: "novo pedido" pro parceiro e "entrega
    disponível" pro entregador. São os únicos em que alguém está parado
    esperando o aviso pra agir. Se tudo virar urgente, nada é — e a primeira
    coisa que a pessoa faz é desligar a notificação do app inteiro.

    ⚠️ `destino` ('entregador' | 'parceiro' | 'cliente') NÃO é rótulo: ele
    escolhe o canal do Android, e canal que não existe no app de destino faz a
    notificação ser DESCARTADA em silêncio. Só o app do entregador tem o canal
    de som alto. Omitir cai no canal seguro. Ver _canal_urgente() em
    services/notification_service.py.
    """
    if not _send_push or not token:
        return
    try:
        _send_push(token, title, body, data or {}, urgente=urgente,
                   fixa=fixa, tag=tag, destino=destino)
    except Exception as e:
        logging.getLogger(__name__).warning(f"FCM notificacao silenciada: {e}")


def _pagar_indicacao(client_id, order_id):
    """Paga quem indicou este cliente, se este for o 1º pedido entregue dele.

    O PUSH NÃO É ENFEITE AQUI. Programa de indicação morre por falta de
    fechamento: a pessoa indica, não vê nada acontecer, e nunca mais indica.
    O aviso de que o prêmio caiu é o que faz ela indicar a segunda vez.

    Tudo dentro de try: prêmio de indicação jamais pode derrubar a conclusão de
    uma entrega que já aconteceu no mundo real.
    """
    if not _qualificar_indicacao:
        return
    try:
        r = _qualificar_indicacao(client_id, order_id)
        if not r or not r.get("cupom"):
            return
        valor = f"R$ {r['valor']:.2f}".replace(".", ",")
        corpo = (f"Sua indicação virou {valor} em cupom ({r['cupom']}). "
                 "Ele também está salvo no app, em Indique e ganhe.")
        _conn = get_db_connection()
        if not _conn:
            return
        try:
            with _conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as _cur:
                token = _get_fcm_token(_cur, 'client_profiles', r["referrer_id"])
            _notify(token, "Seu convidado fez o primeiro pedido! 🎉", corpo,
                    {"url": "/indique"})
        finally:
            try: _conn.close()
            except Exception: pass
    except Exception as _e:
        logging.getLogger(__name__).warning(
            f"Indicação: falha ao premiar pedido {order_id}: {_e}")

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(funcName)s:%(lineno)d - %(message)s'
)
logger = logging.getLogger(__name__)

orders_bp = Blueprint('orders', __name__)


def _contar_unidades(items):
    """Total de unidades do pedido, tolerando os 3 formatos de `orders.items`.

    O campo aparece como lista, como string JSON e como objeto aninhado
    ({"items": [...]}) dependendo de por onde o pedido entrou. Qualquer parse
    que assuma um formato só devolve 0 nos outros dois — por isso a tolerância
    fica aqui, num lugar só.
    """
    if not items:
        return 0
    if isinstance(items, str):
        try:
            items = json.loads(items)
        except (json.JSONDecodeError, TypeError):
            return 0
    if isinstance(items, dict):
        items = items.get('items') or []
    if not isinstance(items, list):
        return 0
    total = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        # A TAXA DE ENTREGA não é volume: ela é uma linha sintética que o
        # checkout acrescenta pra fechar a conta. Contar ela inflava o número
        # que o entregador usa pra julgar se a carga cabe — 3 sacos apareciam
        # como 4 itens. O teste exige nome de taxa E ausência de menu_item_id,
        # senão um produto de verdade chamado "frete" (material de construção)
        # sumiria da contagem.
        if eh_linha_de_frete(it):
            continue
        try:
            total += int(it.get('quantity') or it.get('qty') or 1)
        except (TypeError, ValueError):
            total += 1
    return total

DEFAULT_DELIVERY_FEE = 5.0

# Status internos aceitos
VALID_STATUSES_INTERNAL = {
    'awaiting_payment', 'pending', 'accepted', 'preparing', 'ready',
    'accepted_by_delivery', 'delivering', 'delivered', 'cancelled', 'archived'
}

# Mapa de exibição
STATUS_DISPLAY_MAP = {
    'awaiting_payment': 'Aguardando Pagamento',
    'pending': 'Pendente',
    'accepted': 'Aceito',
    'preparing': 'Preparando',
    'ready': 'Pronto',
    'accepted_by_delivery': 'Aguardando Retirada',
    'delivering': 'Saiu para Entrega',
    'delivered': 'Entregue',
    'delivery_failed': 'Entrega não realizada',
    'cancelled': 'Cancelado',
    'archived': 'Arquivado'
}

# Motivos de falha de entrega aceitos (códigos)
DELIVERY_INCIDENT_REASONS = {
    'customer_not_found',   # cliente não localizado / não atende
    'wrong_address',        # endereço errado ou incompleto
    'customer_refused',     # cliente recusou o pedido
    'customer_absent',      # ninguém para receber
    'courier_issue',        # problema com o entregador (acidente, moto, etc.)
    'courier_damaged',      # o entregador derrubou / danificou o pedido
    'wrong_order',          # pedido errado/incompleto
    'payment_issue',        # problema no pagamento (dinheiro)
}

# Desfechos (o que fazer com o pedido). O entregador NÃO escolhe mais — quem
# decide é o bot (danificado/restaurante fechado → descartar) e, quando cabe
# devolução, o RESTAURANTE (quer de volta? sim→devolver, não→descartar). Enquanto
# o restaurante não responde, fica 'awaiting_restaurant' (o bot cai pra dispose
# após ~10min pra não travar o entregador).
DELIVERY_INCIDENT_OUTCOMES = {
    'return_to_restaurant',  # devolver ao restaurante (restaurante quis de volta)
    'dispose',               # descartar (danificado / restaurante não quis / timeout)
    'awaiting_restaurant',   # aguardando o restaurante decidir se quer a devolução
    'keep',                  # entregador liberado / fica com o pedido
}

# Minutos que o restaurante tem pra responder "quer a devolução?" antes de o bot
# cair pro descarte (libera o entregador — comida fria dificilmente serve mesmo).
INCIDENT_RESTAURANT_WAIT_MIN = 10

# Regra de dinheiro por motivo (padrão dos grandes deliverys), baseada na culpa.
# pay_restaurant/pay_courier = continuam recebendo; refund_client = cliente reembolsado.
DELIVERY_INCIDENT_POLICY = {
    # Culpa do cliente: ele NÃO é reembolsado; restaurante e entregador recebem.
    'customer_not_found': {'fault': 'customer',   'pay_restaurant': True,  'pay_courier': True,  'refund_client': False},
    'customer_absent':    {'fault': 'customer',   'pay_restaurant': True,  'pay_courier': True,  'refund_client': False},
    'wrong_address':      {'fault': 'customer',   'pay_restaurant': True,  'pay_courier': True,  'refund_client': False},
    'customer_refused':   {'fault': 'customer',   'pay_restaurant': True,  'pay_courier': True,  'refund_client': False},
    # Culpa do restaurante: cliente reembolsado; restaurante NÃO recebe; entregador recebe.
    'wrong_order':        {'fault': 'restaurant', 'pay_restaurant': False, 'pay_courier': True,  'refund_client': True},
    # Culpa do entregador: cliente reembolsado; entregador NÃO recebe; restaurante recebe.
    # (Se cabe DESCONTAR o entregador pelo prejuízo, quem decide é o admin, caso a
    #  caso, no painel de Ocorrências — não é automático aqui.)
    'courier_issue':      {'fault': 'courier',    'pay_restaurant': True,  'pay_courier': False, 'refund_client': True},
    'courier_damaged':    {'fault': 'courier',    'pay_restaurant': True,  'pay_courier': False, 'refund_client': True},
    # Pagamento (dinheiro): nada foi cobrado pela plataforma.
    'payment_issue':      {'fault': 'none',       'pay_restaurant': False, 'pay_courier': False, 'refund_client': False},
}

# Tentativas erradas de código que UM PEDIDO aguenta antes de travar.
#
# É ISTO que segura o código de 4 dígitos em pé — não o tamanho dele.
MAX_TENTATIVAS_CODIGO = 5


def generate_verification_code(length=4):
    """Código NUMÉRICO de 4 dígitos que autoriza retirada e entrega."""

    # secrets, NÃO random: o `random` do Python é Mersenne Twister, previsível
    # depois de observar saídas suficientes. E estes códigos não são enfeite — o
    # de entrega é o que libera "entregue" (com repasse ao entregador) e o de
    # retirada é o que tira o pedido do balcão. Quem prevê a sequência fecha
    # entrega sem entregar.
    #
    # POR QUE 4 DÍGITOS VOLTARAM A SER SEGUROS (13/09/2026)
    #
    # Isto já foi 4, virou 6, e voltou pra 4 — por um motivo que mudou no meio.
    #
    # Com 6 dígitos e o limite de 10 tentativas/MINUTO das rotas /pickup e
    # /complete, um pedido que vive uma hora aguenta 600 tentativas:
    #
    #     4 dígitos  =    10.000 -> 600 tentativas = 6%    de chance
    #     6 dígitos  = 1.000.000 -> 600 tentativas = 0,06% de chance
    #
    # Por isso 6 era obrigatório: o freio era de TEMPO, e tempo o atacante tem.
    #
    # Agora o freio é por PEDIDO (orders.code_attempts, teto de 5). O espaço de
    # busca deixa de ser o que decide:
    #
    #     4 dígitos + 5 tentativas por pedido = 0,05% -- melhor que os 0,06%
    #     que os 6 dígitos davam.
    #
    # E 4 dígitos é o que a pessoa consegue falar no telefone, digitar de luva e
    # ditar na porta do cliente sem errar. Decisão do Diego, e a conta fecha.
    #
    # ⚠️ O QUE PROTEGE É O TETO POR PEDIDO. Se alguém tirar o code_attempts,
    # isto aqui vira vidraça — e pior que antes, porque o código encolheu.
    return ''.join(secrets.choice(string.digits) for _ in range(length))

def is_valid_status_transition(current_status, new_status):
    valid_transitions = {
        'awaiting_payment': ['pending', 'cancelled'],
        'pending': ['accepted', 'cancelled'],
        'accepted': ['preparing', 'cancelled'],
        'preparing': ['ready', 'cancelled'],
        # 'ready' -> 'delivering' direto é pra ENTREGA PRÓPRIA (o restaurante
        # despacha com a própria moto, sem entregador Inksa no meio).
        'ready': ['accepted_by_delivery', 'delivering', 'cancelled'],
        'accepted_by_delivery': ['delivering', 'cancelled'],
        'delivering': ['delivered'],
        'delivered': ['archived'],
        'cancelled': ['archived'],
        'archived': []
    }
    return new_status in valid_transitions.get(current_status, [])

@orders_bp.before_request
def handle_options():
    if request.method == "OPTIONS":
        response = jsonify()
        response.headers.add("Access-Control-Allow-Origin", request.headers.get("Origin", "*"))
        response.headers.add("Access-Control-Allow-Headers", "Content-Type,Authorization")
        response.headers.add("Access-Control-Allow-Methods", "GET,PUT,POST,DELETE,OPTIONS")
        response.headers.add("Access-Control-Allow-Credentials", "true")
        return response

@orders_bp.route('/', methods=['GET', 'POST'])
@limiter.limit("30 per minute")
def handle_orders():
    conn = None
    try:
        user_auth_id, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
        if error:
            return error

        conn = get_db_connection()
        if not conn:
            return jsonify({"error": "Erro de conexão com o banco de dados"}), 500

        if request.method == 'GET':
            # Whitelist de ordenação (o valor entra interpolado no ORDER BY —
            # sem isto, sort_by/sort_order abririam SQL injection).
            ALLOWED_SORT = {'created_at', 'updated_at', 'total_amount'}
            sort_by = request.args.get('sort_by', 'created_at')
            if sort_by not in ALLOWED_SORT:
                sort_by = 'created_at'
            sort_order = 'asc' if str(request.args.get('sort_order', 'desc')).lower() == 'asc' else 'desc'
            status_filter = request.args.get('status')
            start_date = (request.args.get('start_date') or '').strip()
            end_date = (request.args.get('end_date') or '').strip()

            query = """
                SELECT o.*,
                       rp.restaurant_name,
                       rp.logo_url as restaurant_logo,
                       cp.first_name as client_first_name,
                       cp.last_name as client_last_name,
                       -- COMO FALAR COM O CLIENTE. O entregador e o admin já
                       -- recebiam este campo; só o painel do parceiro não, e
                       -- em 21/12/2026 isso custou caro: o Burguer recanto
                       -- recebeu 3 pedidos falsos para um endereço que não
                       -- existia no bairro informado, mandou o motoboy e não
                       -- tinha para quem ligar. "Não tem contato de cliente",
                       -- nas palavras do parceiro, enquanto o moto rodava.
                       cp.phone as client_phone,
                       -- QUEM VEM BUSCAR. A coluna orders.deliveryman_name
                       -- existe mas nasce NULA (ninguém escreve nela), então o
                       -- parceiro não fazia ideia de quem ia aparecer no
                       -- balcão. Vem do JOIN, que está sempre certo, em vez de
                       -- um campo copiado que alguém precisa lembrar de
                       -- preencher.
                       dp.first_name    AS courier_first_name,
                       dp.last_name     AS courier_last_name,
                       dp.avatar_url    AS courier_avatar,
                       dp.vehicle_type  AS courier_vehicle,
                       dp.vehicle_plate AS courier_plate,
                       dp.rating        AS courier_rating
                FROM orders o
                LEFT JOIN restaurant_profiles rp ON o.restaurant_id = rp.id
                LEFT JOIN client_profiles cp ON o.client_id = cp.id
                LEFT JOIN delivery_profiles dp ON o.delivery_id = dp.id
                WHERE 1=1
            """
            params = []

            if user_type == 'restaurant':
                with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                    cur.execute("SELECT id FROM restaurant_profiles WHERE user_id = %s", (user_auth_id,))
                    profile = cur.fetchone()
                    if not profile:
                        return jsonify({"error": "Perfil do restaurante não encontrado"}), 404
                    query += " AND o.restaurant_id = %s"
                    params.append(profile['id'])
                    # Restaurante NÃO vê pedidos aguardando pagamento
                    query += " AND o.status != 'awaiting_payment'"
                    logger.info("🔒 Filtrando pedidos não pagos para restaurante")
                    # NÃO filtra arquivados aqui: o painel do restaurante esconde
                    # os arquivados das colunas do kanban no front, mas os KPIs
                    # (Pedidos Hoje/Faturamento) precisam contar a venda do dia
                    # mesmo depois de arquivar. Só o cliente esconde os deletados.

            elif user_type == 'client':
                query += " AND o.client_id = (SELECT id FROM client_profiles WHERE user_id = %s)"
                params.append(user_auth_id)
                # Cliente não vê pedidos que ele "excluiu" (arquivou).
                query += " AND o.archived_at IS NULL"

            else:
                # ⚠️ FAIL-CLOSED. A consulta começa em `WHERE 1=1` e só ganha
                # filtro dentro dos dois ramos acima. Qualquer outro tipo de
                # usuário autenticado caía aqui SEM FILTRO NENHUM e levava a
                # plataforma inteira: todo pedido, de toda loja, com
                # `pickup_code`, `delivery_code`, endereço e telefone do
                # cliente — porque o SELECT é `o.*`.
                #
                # Achado em 20/09/2026, ao inverter a conferência da retirada:
                # de nada adianta tirar o código das rotas do entregador se
                # esta aqui devolve o de todo mundo. Nenhum app chama esta rota
                # como entregador ou admin (conferido nos quatro), então fechar
                # não tira função de ninguém.
                #
                # Fechado por LISTA DO QUE PODE, não do que não pode: um tipo
                # de usuário novo amanhã nasce sem acesso, em vez de nascer com
                # acesso a tudo.
                logger.warning("GET /api/orders negado para user_type=%s", user_type)
                return jsonify({"error": "Acesso não autorizado"}), 403

            if status_filter:
                query += " AND o.status = %s"
                params.append(status_filter)

            # Filtro de período (De/Até) do painel — compara pela DATA LOCAL do
            # pedido (created_at é UTC; converte pro fuso de SP pra o dia bater
            # com o que o restaurante vê). Antes esses params eram IGNORADOS, por
            # isso o filtro de data "não fazia nada".
            if start_date:
                query += " AND (o.created_at AT TIME ZONE 'America/Sao_Paulo')::date >= %s"
                params.append(start_date)
            if end_date:
                query += " AND (o.created_at AT TIME ZONE 'America/Sao_Paulo')::date <= %s"
                params.append(end_date)

            query += f" ORDER BY o.{sort_by} {sort_order}"

            with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                cur.execute(query, tuple(params))
                orders = [dict(row) for row in cur.fetchall()]
            return jsonify(orders), 200

        elif request.method == 'POST':
            if user_type != 'client':
                return jsonify({"error": "Apenas clientes podem criar pedidos"}), 403

            data = request.get_json()
            with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                cur.execute("SELECT id FROM client_profiles WHERE user_id = %s", (user_auth_id,))
                client_profile = cur.fetchone()
                if not client_profile:
                    return jsonify({"error": "Perfil do cliente não encontrado"}), 404

                # 🔒 Trava: restaurante fechado não recebe pedido (a tela do
                # cliente só mostra o selo; ele pode ter fechado depois que o
                # carrinho foi montado). Fail-open se não achar a linha.
                cur.execute("""SELECT is_open, latitude, longitude, delivery_type,
                                      COALESCE(accepts_pickup, false) AS accepts_pickup
                                 FROM restaurant_profiles WHERE id = %s""",
                            (data.get('restaurant_id'),))
                _rest = cur.fetchone()
                if _rest is not None and _rest.get('is_open') is False:
                    return jsonify({
                        "error": "O restaurante fechou e não está aceitando pedidos no momento.",
                        "error_code": "RESTAURANT_CLOSED",
                    }), 409

                # 🔒 Trava: sem quem entregue, não nasce pedido. Terceiro dos
                # três caminhos de criação (os outros dois estão em payment.py);
                # regra que entra só em dois vira buraco pelo terceiro.
                #
                # Loja de entrega própria não entra: ela não usa entregador da
                # Inksa. Fail-open se não der pra apurar, igual à trava acima.
                #
                # contar_capazes abre a PRÓPRIA conexão, então `cur`
                # continua válido para o peso_do_pedido logo abaixo.
                # RETIRADA NO LOCAL: quem decide é o servidor, conferindo se a
                # loja ligou a opção. Cliente que mandasse a flag sozinho fecharia
                # sem frete e com metade da comissão. Na dúvida, é entrega.
                _quer_retirada_o = bool(data.get('is_pickup') or data.get('retirada')
                                        or data.get('pickup'))
                _retirada_o = bool(_quer_retirada_o and _rest is not None
                                   and _rest.get('accepts_pickup'))
                if _quer_retirada_o and not _retirada_o:
                    return jsonify({
                        "error": "Esta loja não está aceitando retirada no local agora. "
                                 "Volte ao carrinho e escolha entrega.",
                        "error_code": "PICKUP_NOT_ACCEPTED",
                    }), 409

                if (not _retirada_o) and _rest is not None and (_rest.get('delivery_type') or 'platform') == 'platform':
                    from ..utils.carga import contar_capazes
                    from ..utils.platform_settings import get_settings
                    _cad, _online = contar_capazes(
                        0, _rest.get('latitude'), _rest.get('longitude'), get_settings())
                    if _online is not None and _online <= 0:
                        return jsonify({
                            "error": "Sem entregadores ativos na sua região. Nenhum entregador "
                                     "está em serviço agora, então não dá para fechar o pedido "
                                     "— tente daqui a pouco.",
                            "error_code": "NO_COURIER",
                        }), 409

                # 🔒 Trava: pedido tem que ter contato e destino achável.
                # Nasceu em payment.py em 21/12/2026 (fraude dos pedidos em
                # dinheiro para "Rua das Flores, 100, Centro") e cobriu só os
                # DOIS caminhos de lá. Este é o terceiro, e ficou aberto um dia
                # inteiro — exatamente o buraco que o comentário acima avisa.
                # A regra mora em utils/ para as três não poderem divergir.
                from ..utils.pedido_valido import falta_contato_ou_destino
                _sem, _msg_sem = falta_contato_ou_destino(
                    client_profile['id'],
                    {'delivery_address': data.get('delivery_address') or ''},
                    _retirada_o)
                if _sem:
                    logger.info(f"⛔ Pedido barrado por contato/destino: {_msg_sem}")
                    return jsonify({"error": _msg_sem, "erro": _msg_sem,
                                    "error_code": "MISSING_CONTACT_OR_DESTINATION"}), 409

                total_items = sum(item.get('price', 0) * item.get('quantity', 1) for item in data['items'])
                # Retirada não tem frete: quem se desloca é o cliente.
                delivery_fee = 0 if _retirada_o else data.get('delivery_fee', DEFAULT_DELIVERY_FEE)

                # Peso do pedido, lido do CATÁLOGO e não do que o app mandou —
                # mesma razão de validar preço no servidor. Fica congelado no
                # pedido: se o parceiro corrigir o peso do produto amanhã, o
                # pedido de hoje mantém o que valia quando foi feito.
                from ..utils.carga import peso_do_pedido
                peso_total = peso_do_pedido(cur, data['items'])

                order_data = {
                    'id': str(uuid.uuid4()),
                    'client_id': client_profile['id'],
                    'restaurant_id': data['restaurant_id'],
                    'items': json.dumps(data['items']),
                    # Na retirada não existe endereço de entrega — anotar o do
                    # cliente aqui faria a tela do parceiro anunciar uma entrega
                    # que ninguém vai fazer.
                    'delivery_address': ('' if _retirada_o
                                         else json.dumps(data['delivery_address'])),
                    'total_amount_items': total_items,
                    'delivery_fee': delivery_fee,
                    'total_amount': total_items + delivery_fee,
                    'status': 'awaiting_payment',
                    # Congelado no pedido, não derivado da loja: se ela desligar
                    # a retirada amanhã, este pedido continua sendo de retirada.
                    'is_pickup': _retirada_o,
                    'pickup_code': generate_verification_code(),
                    'delivery_code': generate_verification_code(),
                    'peso_total_kg': peso_total
                }

                logger.info(f"🆕 Criando pedido {order_data['id']} com status: awaiting_payment "
                            f"({peso_total} kg)")

                insert_query = """
                    INSERT INTO orders
                        (id, client_id, restaurant_id, items, delivery_address,
                         total_amount_items, delivery_fee, total_amount, status,
                         pickup_code, delivery_code, peso_total_kg, delivery_id)
                    VALUES
                        (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NULL)
                    RETURNING *
                """
                cur.execute(insert_query, list(order_data.values()))
                new_order = dict(cur.fetchone())
                conn.commit()

                # BAIXA DE ESTOQUE — caminho 1 de 3 (dinheiro/na entrega).
                # Depois do commit de propósito: se a escrituração falhar, o
                # pedido já está gravado e vale. Ver utils/estoque.py, regra 4.
                baixar_estoque(order_data['items'], new_order.get('id'))

                # nunca devolve os códigos no payload padrão
                new_order.pop('pickup_code', None)
                new_order.pop('delivery_code', None)

                # NÃO AVISA A LOJA AQUI — DE PROPÓSITO (03/12/2026).
                #
                # Aqui existia um `_notify` "Novo pedido recebido!". Ele
                # acordava o parceiro sobre um pedido que o painel dele NÃO
                # MOSTRA: esta rota grava `status='awaiting_payment'` e o GET
                # deste mesmo arquivo filtra "Restaurante NÃO vê pedidos
                # aguardando pagamento". O parceiro recebia o som e não tinha
                # onde procurar.
                #
                # Quem avisa de verdade é `_avisar_loja_pedido_pago`, em
                # payment.py, nos dois caminhos que existem de fato:
                #   dinheiro      -> o pedido nasce 'pending' e avisa na hora;
                #   cartão/PIX    -> avisa quando o pagamento é aprovado.
                # Avisar antes da aprovação faria a cozinha começar um pedido
                # que pode nunca ser pago.
                #
                # ⚠️ E esta rota é CÓDIGO MORTO: nenhum dos quatro apps chama
                # POST /api/orders. `createOrder` está escrito em
                # inksa-clientes e inksa-restaurantes e não é invocado em
                # lugar nenhum — o pedido do app passa todo por payment.py.
                # Não removi a rota porque isso exige conferir APK antigo
                # ainda instalado; o que saiu foi só a notificação que mentia.

                logger.info(f"✅ Pedido {new_order['id']} criado com sucesso! Aguardando pagamento...")
                return jsonify(new_order), 201

    except Exception as e:
        logger.error(f"Erro em handle_orders: {e}", exc_info=True)
        if conn:
            conn.rollback()
        return jsonify({"error": "Erro interno no servidor"}), 500
    finally:
        if conn:
            conn.close()

@orders_bp.route('/<uuid:order_id>/status', methods=['PUT'])
def update_order_status(order_id):
    conn = None
    try:
        user_auth_id, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
        if error:
            return error
        if user_type != 'restaurant':
            return jsonify({"error": "Apenas restaurantes podem alterar o status"}), 403

        data = request.get_json()
        if not data or 'new_status' not in data:
            return jsonify({"error": "Campo 'new_status' é obrigatório"}), 400

        new_status_internal = data['new_status']
        if new_status_internal not in VALID_STATUSES_INTERNAL:
            return jsonify({"error": f"Status inválido: '{new_status_internal}'"}), 400

        conn = get_db_connection()
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("""
                SELECT o.status, o.status_pagamento, o.total_amount, o.id_transacao_mp, o.payment_provider,
                       rp.delivery_type
                FROM orders o
                JOIN restaurant_profiles rp ON o.restaurant_id = rp.id
                WHERE o.id = %s AND rp.user_id = %s
            """, (str(order_id), user_auth_id))
            order = cur.fetchone()
            if not order:
                return jsonify({"error": "Pedido não encontrado ou não pertence a este restaurante"}), 404

            # delivering/delivered com entregador Inksa passam pelos endpoints de
            # CÓDIGO (retirada/entrega). Na ENTREGA PRÓPRIA (delivery_type='own')
            # não há entregador Inksa, então "saiu para entrega" o restaurante
            # marca aqui mesmo.
            _is_own = (order.get('delivery_type') == 'own')
            if new_status_internal == 'delivering' and not _is_own:
                return jsonify({"error": "Use o endpoint de código para esta transição."}), 400
            # ENTREGUE nunca passa por aqui, nem na entrega própria. Antes o
            # restaurante fechava o pedido sozinho e não sobrava prova nenhuma:
            # o motoboy dele dizia "entreguei" e ninguém conseguia conferir.
            # Agora vai pelo /complete, com o código do cliente (ou com um
            # motivo registrado, quando não dá pra pegar o código).
            if new_status_internal == 'delivered':
                return jsonify({"error": "Use o endpoint de código para confirmar a entrega."}), 400

            current_status = order['status'].strip()

            if not is_valid_status_transition(current_status, new_status_internal):
                error_message = f"Transição de status de '{current_status}' para '{new_status_internal}' não permitida"
                return jsonify({"error": error_message}), 400

            # Arquivar NÃO apaga o status de entrega. Antes o arquivamento fazia
            # status='archived', e aí o pedido sumia de TODAS as queries que
            # filtram status='delivered' (financeiro, repasses, analytics) — a
            # receita "entregue e arquivada" simplesmente desaparecia. Agora
            # marca só archived_at; o painel esconde por esse campo, mas o
            # status (delivered/cancelled) e o financeiro permanecem intactos.
            if new_status_internal == 'archived':
                cur.execute(
                    "UPDATE orders SET archived_at = NOW(), updated_at = NOW() WHERE id = %s RETURNING *",
                    (str(order_id),))
                _arch = dict(cur.fetchone())
                conn.commit()
                _arch.pop('pickup_code', None)
                _arch.pop('delivery_code', None)
                return jsonify(_arch), 200

            # `preparing_at` e gravado UMA vez (COALESCE) e nunca reescrito:
            # e a marca que a oferta antecipada usa pra contar os 15 min. Nao
            # da pra usar `updated_at` -- outros processos o reescrevem, e nao
            # existe historico de status nesta base.
            cur.execute(
                """UPDATE orders
                      SET status = %s,
                          preparing_at = CASE WHEN %s = 'preparing'
                                              THEN COALESCE(preparing_at, NOW())
                                              ELSE preparing_at END,
                          updated_at = NOW()
                    WHERE id = %s
                RETURNING *""",
                (new_status_internal, new_status_internal, str(order_id))
            )
            updated_order = dict(cur.fetchone())
            conn.commit()

            # NÚMEROS DA CAMPANHA — este é um dos caminhos que fecham pedido
            # (entrega própria concluindo, e cancelamento pela loja/admin).
            #
            # A função RECONCILIA em vez de incrementar: ela pergunta quantos
            # números a pessoa deveria ter e acerta a diferença. Por isso serve
            # tanto pro pedido que foi entregue quanto pro que foi cancelado —
            # no segundo caso a base cai e ela CANCELA o excedente, sem caminho
            # separado de estorno.
            #
            # Inerte enquanto a campanha estiver desligada (que é o estado até
            # a autorização sair). Nunca levanta: número de sorteio não pode
            # derrubar pedido que já aconteceu.
            if new_status_internal in ('delivered', 'cancelled'):
                try:
                    from ..logic.rifa import sincronizar_do_pedido
                    with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as _rcur:
                        sincronizar_do_pedido(_rcur, order_id)
                    conn.commit()
                except Exception:
                    logger.warning("[RIFA] falhou no status %s do pedido %s",
                                   new_status_internal, order_id, exc_info=True)

            # DEVOLUÇÃO AO ESTOQUE — cancelamento 1 de 2 (loja ou admin).
            # Sem isto cada cancelamento comeria estoque pra sempre, e o item
            # sumiria da vitrine por uma venda que não aconteceu.
            if new_status_internal == 'cancelled':
                devolver_estoque(updated_order.get('items'), str(order_id))

            # Cancelamento de pedido já pago (online) precisa estornar o cliente
            # automaticamente -- sem isso o pedido fica "pago mas cancelado" e o
            # dinheiro só volta se alguém no admin perceber manualmente.
            if new_status_internal == 'cancelled' and order['status_pagamento'] == 'approved':
                refund_amount = float(order['total_amount'] or 0)
                if refund_amount > 0:
                    try:
                        from ..utils.gateway import refund_order_payment
                        if order['id_transacao_mp']:
                            ok_refund, refund_detail = refund_order_payment(dict(order), current_app.mp_sdk)
                            if ok_refund:
                                with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as _rcur:
                                    _rcur.execute(
                                        "UPDATE orders SET status_pagamento = 'refunded', updated_at = NOW() WHERE id = %s",
                                        (str(order_id),),
                                    )
                                conn.commit()
                                logger.info(f"Reembolso automático OK (cancelamento pelo restaurante): pedido {order_id} R${refund_amount}")
                            else:
                                logger.warning(f"Gateway recusou reembolso do pedido {order_id} (cancelamento restaurante): {refund_detail}")
                                sentry_sdk.capture_message(
                                    f"MP recusou reembolso automático do pedido {order_id} (cancelado pelo restaurante) — requer ação manual do admin.",
                                    level="warning",
                                )
                        else:
                            logger.warning(f"Sem SDK MP/id_transacao_mp para reembolsar pedido {order_id} (cancelamento restaurante)")
                            sentry_sdk.capture_message(
                                f"Pedido {order_id} cancelado pelo restaurante estava pago mas sem id_transacao_mp/SDK disponível — requer ação manual do admin.",
                                level="warning",
                            )
                    except Exception as _re:
                        logger.warning(f"Reembolso automático falhou (cancelamento restaurante, fica pendente p/ admin): {_re}")
                        sentry_sdk.capture_exception(_re)

            # FCM: notificacoes por mudanca de status
            try:
                with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as _ncur:
                    if new_status_internal == 'cancelled' and updated_order.get('delivery_id'):
                        # ⚠️ O ENTREGADOR JÁ ESTÁ NA RUA. AVISA ELE.
                        #
                        # A loja pode cancelar em 'accepted_by_delivery' — ou
                        # seja, com alguém já indo buscar. Até 14/09/2026 esse
                        # cancelamento avisava o restaurante e mais ninguém: o
                        # entregador seguia dirigindo e descobria no balcão.
                        # Gasolina, tempo e uma conversa ruim com a loja.
                        #
                        # URGENTE de propósito: é o único push do app do
                        # entregador que faz ele PARAR. Chegar tarde aqui custa
                        # a viagem inteira.
                        _ncur.execute(
                            "SELECT user_id FROM delivery_profiles WHERE id = %s",
                            (str(updated_order['delivery_id']),))
                        _dp = _ncur.fetchone()
                        if _dp:
                            _tk = _get_fcm_token(_ncur, 'delivery_profiles', str(_dp['user_id']))
                            _notify(_tk, "Pedido cancelado ❌",
                                    "A loja cancelou este pedido. Não precisa mais ir buscar.",
                                    {"order_id": str(order_id), "status": "cancelled",
                                     "type": "order_cancelled",
                                     "url": "/delivery/entregas"},
                                    urgente=True, destino='entregador')
                    elif new_status_internal == 'accepted':
                        # Notifica cliente
                        cli_token = _get_fcm_token(_ncur, 'client_profiles', str(updated_order['client_id']))
                        _notify(cli_token, "Pedido aceito! 🎉", "Seu pedido foi confirmado pelo restaurante",
                                {"order_id": str(order_id), "status": "accepted"})

                        # CHAMADA ANTECIPADA, SÓ QUANDO NÃO HÁ NINGUÉM ONLINE.
                        #
                        # O aviso de "entrega disponível" sai quando o pedido
                        # fica PRONTO. Se nesse instante não houver entregador
                        # online, a comida esfria no balcão enquanto alguém é
                        # procurado. Avisando no ACEITE, o entregador ganha o
                        # tempo do preparo pra chegar — que é o único momento
                        # em que esse tempo existe.
                        #
                        # No aceite, e não na criação, porque aqui o pedido é
                        # certo: a loja confirmou e vai preparar. Na criação
                        # ainda pode ser recusado, e aí teria acordado gente
                        # para uma corrida que não existiria.
                        #
                        # QUEM RECEBE depende de quem está de pé:
                        #   alguém online  -> a lista normal (quem deu sinal de
                        #                     vida em 3h), que é quem de fato
                        #                     pegaria a corrida;
                        #   ninguém online -> a lista de resgate, inclusive quem
                        #                     está fora há dias — é ele que
                        #                     precisa ser chamado.
                        #
                        # `push_aviso_no_aceite` decide se isto sai sempre, só
                        # quando não há ninguém online, ou nunca. Nasce em
                        # `sempre` porque hoje é ~1 pedido por dia. Em volume
                        # vira push constante, e entregador que desliga a
                        # notificação não religa — aí `sem_online` é o degrau
                        # seguinte, sem deploy.
                        try:
                            _ncur.execute("""
                                SELECT rp.latitude, rp.longitude,
                                       COALESCE(rp.delivery_type,'platform') AS tipo
                                  FROM restaurant_profiles rp WHERE rp.id = %s
                            """, (str(updated_order['restaurant_id']),))
                            _lj = _ncur.fetchone()
                            # ⚠️ Import PRÓPRIO, e não o `_gs` do ramo de baixo.
                            # `from X import Y as _gs` faz de `_gs` um nome LOCAL
                            # da função inteira, mas só o LIGA quando aquela linha
                            # roda — e ela está no `elif ready`, que nunca roda
                            # junto com este ramo. Usar o de lá daria
                            # UnboundLocalError em todo pedido aceito.
                            from ..utils.platform_settings import get_settings as _gs_aviso
                            _modo = str((_gs_aviso() or {}).get('push_aviso_no_aceite')
                                        or 'sempre').strip().lower()
                            if _lj and _lj['tipo'] != 'own' and _modo != 'off':
                                from ..utils.carga import (contar_capazes, peso_do_pedido,
                                                           tokens_de_resgate, tokens_para_avisar)
                                _st = _gs_aviso()
                                _pe = float(peso_do_pedido(_ncur, updated_order.get('items')) or 0)
                                _dk = updated_order.get('delivery_distance_km')
                                _cap, _onl = contar_capazes(
                                    _pe, _lj['latitude'], _lj['longitude'], _st, distancia_km=_dk)

                                # `_cap` zero é estrutural: ninguém cadastrado
                                # comporta esta carga aqui. Avisar não resolve.
                                _vale = bool(_cap) and (_modo == 'sempre' or _onl == 0)
                                if _vale:
                                    if _onl == 0:
                                        _tk = tokens_de_resgate(_pe, _lj['latitude'],
                                                                _lj['longitude'], _st,
                                                                distancia_km=_dk)
                                        _corpo = ("Uma loja esta preparando um pedido e nao ha "
                                                  "entregador online. Entre no app.")
                                    else:
                                        _tk = tokens_para_avisar(_pe, _lj['latitude'],
                                                                 _lj['longitude'], _st,
                                                                 distancia_km=_dk)
                                        _corpo = ("Uma loja esta preparando um pedido. Abra o app "
                                                  "pra concorrer a esta corrida.")
                                    logger.info("Chamada antecipada (%s, %d online): %d entregador(es), pedido %s",
                                                _modo, _onl or 0, len(_tk), order_id)
                                    for _t in _tk:
                                        _notify(_t, "Tem corrida chegando! 🛵", _corpo,
                                                {"order_id": str(order_id), "status": "accepted",
                                                 "type": "new_delivery"},
                                                # MESMA tag da oferta: quando a
                                                # oferta sair, ela SUBSTITUI este
                                                # aviso na barra em vez de somar.
                                                urgente=True, destino='entregador',
                                                tag=f"oferta_{order_id}")
                        except Exception:
                            logger.warning("Chamada antecipada falhou (pedido %s)", order_id, exc_info=True)
                    elif new_status_internal == 'ready':
                        # Avisa SÓ quem pode pegar este pedido.
                        #
                        # Era um broadcast cru: `SELECT fcm_token ... WHERE
                        # fcm_token IS NOT NULL LIMIT 50`. Acordava entregador
                        # offline, de outra cidade e de bicicleta pra um pedido
                        # de 200 kg — regras que o motor de despacho já aplica
                        # e que o push ignorava. Duas regras pra mesma pergunta
                        # é uma delas errada.
                        #
                        # Push é a ÚNICA coisa que alcança o entregador com o
                        # app em segundo plano. Gastar isso com quem não pode
                        # aceitar é o caminho mais curto pra ele desligar a
                        # notificação — e aí perdemos o canal inteiro.
                        try:
                            from ..utils.carga import tokens_para_avisar, peso_do_pedido
                            from ..utils.platform_settings import get_settings as _gs

                            _ncur.execute("""
                                SELECT o.items, o.delivery_distance_km,
                                       rp.latitude, rp.longitude,
                                       -- ⚠️ ESTE CAMPO FALTAVA, e o push ia pra
                                       -- loja de entrega própria também.
                                       COALESCE(rp.delivery_type,'platform') AS tipo_entrega
                                  FROM orders o
                                  JOIN restaurant_profiles rp ON rp.id = o.restaurant_id
                                 WHERE o.id = %s
                            """, (order_id,))
                            _o = _ncur.fetchone()

                            # ENTREGA PRÓPRIA NÃO ACORDA ENTREGADOR (07/10/2026).
                            #
                            # A loja leva com a equipe dela: nenhum entregador da
                            # Inksa pode aceitar esse pedido, e o motor de
                            # despacho já sabe disso (filtra `delivery_type <>
                            # 'own'` nas duas consultas dele). ESTE push era o
                            # único ponto sem o filtro, então tocava o alarme
                            # alto pra uma corrida que não existia.
                            #
                            # O Fernando recebeu um desses e a reação foi a que o
                            # comentário acima já previa: achou estranho, viu que
                            # estava online sem saber, e SE DESLIGOU. Push gasto
                            # com quem não pode aceitar não é só ruído — ele tira
                            # entregador da fila.
                            if _o and _o['tipo_entrega'] != 'own':
                                _settings_push = _gs()

                                # ATRIBUIÇÃO: ACORDAR UM, NÃO SETE.
                                #
                                # Com `dispatch_assign_enabled = 1` o pedido é
                                # oferecido a UM entregador por vez e a lista do
                                # app mostra o pedido SÓ pra ele. Avisar todos
                                # aqui fazia seis abrirem o app pra achar a lista
                                # vazia — e a escolha é por NOTA, não por
                                # velocidade, então o rápido também perdia. Isso
                                # ensina que correr não serve, que é a pior coisa
                                # que um aviso pode ensinar.
                                #
                                # Rodando o motor JÁ AQUI, a oferta nasce no
                                # mesmo instante do "Pronto" (antes ela esperava
                                # alguém abrir o app), e quem avisa o escolhido é
                                # o próprio tick, em _avisar_dono_da_oferta.
                                _ofertado = False
                                try:
                                    if int(_settings_push.get('dispatch_assign_enabled') or 0) == 1:
                                        _run_dispatch_tick(_ncur, _settings_push)
                                        conn.commit()
                                        _ncur.execute(
                                            "SELECT offer_courier_id FROM orders "
                                            " WHERE id = %s AND offer_expires_at > NOW()", (order_id,))
                                        _of = _ncur.fetchone()
                                        _ofertado = bool(_of and _of['offer_courier_id'])
                                        logger.info("Pronto #%s: motor %s", order_id,
                                                    "ofertou a 1 entregador" if _ofertado else "nao achou ninguem elegivel")
                                except Exception:
                                    conn.rollback()
                                    logger.warning("Motor de despacho falhou no 'Pronto'", exc_info=True)

                                # ⚠️ REDE DE SEGURANÇA, NÃO REDUNDÂNCIA.
                                #
                                # O motor exige `is_available = TRUE`; o push de
                                # broadcast usa `esta_trabalhando()`, que é
                                # DELIBERADAMENTE mais largo — existe pra alcançar
                                # quem está com o app fechado esperando corrida no
                                # WhatsApp. Se o motor não achou ninguém, é
                                # exatamente a hora em que o aviso largo é a única
                                # coisa que traz alguém de volta pra fila.
                                #
                                # Ou seja: o broadcast deixou de ser o padrão e
                                # virou o plano B. Quando o motor acha alguém, o
                                # aviso é cirúrgico; quando não acha, acorda todo
                                # mundo — porque aí ninguém está vendo nada mesmo.
                                if not _ofertado:
                                    try:
                                        _peso = float(peso_do_pedido(_ncur, _o['items']) or 0)
                                    except Exception:
                                        _peso = 0.0
                                    # A distancia entra junto: sem ela o push
                                    # acordaria a bicicleta pra uma entrega que a
                                    # lista dela ja nao mostra. Push que leva a uma
                                    # tela vazia e pior que push nenhum.
                                    _tokens = tokens_para_avisar(
                                        _peso, _o['latitude'], _o['longitude'], _settings_push,
                                        distancia_km=_o.get('delivery_distance_km'))

                                    # RESGATE: a lista acima só alcança quem deu
                                    # sinal de vida nas últimas 3h. Quando NINGUÉM
                                    # deu, ela volta vazia e o aviso terminava em
                                    # SILÊNCIO TOTAL — justo no caso em que mais
                                    # importa, porque o cliente pode pedir sem
                                    # entregador online (o carrinho avisa e deixa
                                    # passar) e a corrida fica parada.
                                    #
                                    # Só nesse caso, chama todo mundo que PODE
                                    # pegar, mesmo offline há dias. Não é o padrão
                                    # e não entra no reforço: acordar quem não está
                                    # trabalhando a cada pedido ensina o entregador
                                    # a desligar a notificação.
                                    _resgate = False
                                    if not _tokens:
                                        from ..utils.carga import tokens_de_resgate
                                        _tokens = tokens_de_resgate(
                                            _peso, _o['latitude'], _o['longitude'], _settings_push,
                                            distancia_km=_o.get('delivery_distance_km'))
                                        _resgate = True

                                    logger.info("Push 'entrega disponível' (plano B%s): %d entregador(es) (peso %.0f kg)",
                                                ", RESGATE" if _resgate else "", len(_tokens), _peso)
                                    for _tk in _tokens:
                                        _notify(_tk, "Entrega disponivel! 🛵",
                                                "Um pedido esta pronto para coleta",
                                                {"order_id": str(order_id), "status": "ready",
                                                 # idem: o worker do entregador
                                                 # espera 'new_delivery'.
                                                 "type": "new_delivery"},
                                                urgente=True, destino='entregador')

                                # UM TOQUE SO NAO BASTA DENTRO DE UM CAPACETE.
                                #
                                # O som do aviso e curto, grave e toca no fluxo
                                # de notificacao — perde pro ronco do motor. Ate
                                # o APK com som de alarme chegar na loja, a
                                # unica alavanca por software e repetir.
                                #
                                # Fica DEPOIS do envio e isolado: o reforco e
                                # complemento, nunca pode derrubar o aviso que
                                # ja saiu. E a serie morre sozinha assim que
                                # alguem aceitar.
                                try:
                                    from ..logic.reforco_de_oferta import agendar as _agendar_reforco
                                    _agendar_reforco(order_id)
                                except Exception:
                                    logger.warning("Reforco da oferta nao agendado", exc_info=True)
                        except Exception:
                            logger.warning("Push de entrega disponível falhou", exc_info=True)
            except Exception as _e:
                logger.warning(f"FCM update_order_status: {_e}")

            updated_order.pop('pickup_code', None)
            updated_order.pop('delivery_code', None)
            return jsonify(updated_order), 200

    except Exception as e:
        logger.error(f"Erro em update_order_status: {e}", exc_info=True)
        if conn:
            conn.rollback()
        return jsonify({"error": "Erro interno do servidor"}), 500
    finally:
        if conn:
            conn.close()

@orders_bp.route('/<uuid:order_id>/pickup', methods=['POST'])
# Sem limite, os 4 caracteres do código viram força bruta: são 1.048.576
# combinações, e um script sem freio varre isso em horas. Com 10/min o
# custo do ataque sai de horas para anos, e ninguém legítimo erra o
# código 10 vezes num minuto.
@limiter.limit("10 per minute")
def pickup_order(order_id):
    logger.info(f"=== INÍCIO PICKUP_ORDER para {order_id} ===")
    conn = None
    try:
        user_auth_id, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
        if error:
            return error
        if user_type not in ['restaurant', 'delivery']:
            return jsonify({"error": "Acesso não autorizado para retirada"}), 403

        data = request.get_json()
        if not data or 'pickup_code' not in data:
            return jsonify({"error": "Código de retirada (pickup_code) é obrigatório"}), 400

        code = str(data['pickup_code']).strip().upper()

        conn = get_db_connection()
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("SELECT status, pickup_code, restaurant_id, delivery_id, code_attempts "
                        "FROM orders WHERE id = %s", (str(order_id),))
            order = cur.fetchone()
            if not order:
                return jsonify({"error": "Pedido não encontrado"}), 404

            # Confere posse do pedido alem do codigo -- o codigo de 4 chars
            # sozinho e forca-bruta-vel e nao deveria ser a unica barreira.
            if user_type == 'restaurant':
                cur.execute("SELECT id FROM restaurant_profiles WHERE user_id = %s", (user_auth_id,))
                prof = cur.fetchone()
                if not prof or str(prof['id']) != str(order['restaurant_id']):
                    return jsonify({"error": "Este pedido não pertence ao seu restaurante"}), 403
            else:
                cur.execute("SELECT id FROM delivery_profiles WHERE user_id = %s", (user_auth_id,))
                prof = cur.fetchone()
                if not prof or order['delivery_id'] is None or str(prof['id']) != str(order['delivery_id']):
                    return jsonify({"error": "Este pedido não está atribuído a você"}), 403

            if order['status'] not in ['ready', 'accepted_by_delivery']:
                return jsonify({
                    "error": f"Pedido não está pronto para retirada. Status atual: {STATUS_DISPLAY_MAP.get(order['status'])}"
                }), 400

            # TETO DE TENTATIVAS POR PEDIDO — é isto que segura os 4 dígitos.
            #
            # O @limiter das rotas trava por MINUTO, e tempo o atacante tem: um
            # pedido que vive uma hora aguentaria 600 palpites, o que contra
            # 10.000 combinações dá 6% de chance. Contando por PEDIDO, são 5 no
            # total e o espaço de busca deixa de decidir (0,05%).
            #
            # Conta a tentativa ANTES de responder, senão errar de graça é
            # exatamente o que o atacante quer.
            if int(order.get('code_attempts') or 0) >= MAX_TENTATIVAS_CODIGO:
                return jsonify({
                    "error": "Muitas tentativas com código errado neste pedido. "
                             "Fale com o suporte da Inksa para liberar."
                }), 429

            if order['pickup_code'] != code:
                cur.execute("UPDATE orders SET code_attempts = COALESCE(code_attempts,0) + 1 "
                            "WHERE id = %s", (str(order_id),))
                conn.commit()
                restam = MAX_TENTATIVAS_CODIGO - int(order.get('code_attempts') or 0) - 1
                return jsonify({
                    "error": "Código de retirada inválido."
                             + (f" Restam {restam} tentativa(s)." if restam > 0 else
                                " Foi a última tentativa: fale com o suporte.")
                }), 403

            cur.execute("UPDATE orders SET status = 'delivering', updated_at = NOW() WHERE id = %s", (str(order_id),))
            # Busca client_id para notificação antes do commit
            cur.execute("SELECT client_id FROM orders WHERE id = %s", (str(order_id),))
            _pickup_row = cur.fetchone()
            conn.commit()
            logger.info(f"✅ Pedido {order_id} confirmado como retirado. Status: delivering")

            # FCM: notifica cliente que pedido foi coletado
            try:
                if _pickup_row and _pickup_row['client_id']:
                    _nc_pickup = get_db_connection()
                    if _nc_pickup:
                        try:
                            with _nc_pickup.cursor(cursor_factory=psycopg2.extras.DictCursor) as _ncur_pickup:
                                cli_token = _get_fcm_token(_ncur_pickup, 'client_profiles', str(_pickup_row['client_id']))
                                _notify(cli_token, "Pedido a caminho! 🛵", "Seu pedido foi retirado e esta sendo entregue",
                                        {"order_id": str(order_id), "status": "delivering"})
                        finally:
                            _nc_pickup.close()
            except Exception as _e:
                logger.warning(f"FCM pickup_order: {_e}")

            return jsonify({"status": "success", "message": "Pedido retirado e em rota de entrega."}), 200

    except Exception as e:
        logger.error(f"Erro em pickup_order: {e}", exc_info=True)
        if conn:
            conn.rollback()
        return jsonify({"error": "Erro interno do servidor"}), 500
    finally:
        if conn:
            conn.close()

@orders_bp.route('/<uuid:order_id>/complete', methods=['POST'])
# Sem limite, os 4 caracteres do código viram força bruta: são 1.048.576
# combinações, e um script sem freio varre isso em horas. Com 10/min o
# custo do ataque sai de horas para anos, e ninguém legítimo erra o
# código 10 vezes num minuto.
@limiter.limit("10 per minute")
def complete_order(order_id):
    logger.info(f"=== INÍCIO COMPLETE_ORDER para {order_id} ===")
    conn = None
    try:
        user_auth_id, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
        if error:
            return error
        if user_type not in ['restaurant', 'delivery']:
            return jsonify({"error": "Acesso não autorizado para completar a entrega"}), 403

        data = request.get_json() or {}
        # Entrega própria: se o cliente não deu o código (não estava em casa,
        # deixou com o porteiro...), o parceiro fecha informando o MOTIVO. Fica
        # gravado como entrega sem prova, e o card mostra isso pra ele — que é
        # justamente quem quer saber se o motoboy dele entregou mesmo.
        motivo_sem_codigo = str(data.get('no_code_reason') or '').strip()
        if not data.get('delivery_code') and not motivo_sem_codigo:
            return jsonify({"error": "Código de entrega (delivery_code) é obrigatório"}), 400

        code = str(data.get('delivery_code') or '').strip().upper()

        conn = get_db_connection()
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            # Cada consulta desta rota é uma ida e volta América do Norte <->
            # São Paulo (~0,2s). Então tudo que a rota vai precisar da linha do
            # pedido sai NESTA consulta: client_id e valor_repassado_entregador
            # eram lidos mais abaixo, em dois SELECTs separados, e nenhuma das
            # duas colunas muda no meio do caminho.
            cur.execute(
                "SELECT o.status, o.delivery_code, o.restaurant_id, o.delivery_id, "
                "o.client_id, COALESCE(o.is_pickup, false) AS is_pickup, "
                "o.payment_method, o.total_amount, o.delivery_fee, o.comissao_plataforma, "
                "COALESCE(o.valor_repassado_entregador, 0) AS valor_repassado_entregador, "
                # Sem esta coluna a liquidação em dinheiro devolveria 0 e o
                # cupom da própria loja acabaria pago pela Inksa.
                "COALESCE(o.desconto_parceiro, 0) AS desconto_parceiro, "
                # Sem esta, o teto de tentativas lê None -> 0 -> NUNCA trava, e
                # o código de 4 dígitos fica exposto justamente na rota que
                # move dinheiro. Coluna que falta num SELECT não dá erro: o
                # .get() devolve None e a regra some calada.
                "COALESCE(o.code_attempts, 0) AS code_attempts, "
                "rp.delivery_type "
                "FROM orders o JOIN restaurant_profiles rp ON rp.id = o.restaurant_id "
                "WHERE o.id = %s",
                (str(order_id),))
            order = cur.fetchone()
            if not order:
                return jsonify({"error": "Pedido não encontrado"}), 404

            # Confere posse do pedido alem do codigo -- o codigo de 4 chars
            # sozinho e forca-bruta-vel e nao deveria ser a unica barreira.
            if user_type == 'restaurant':
                cur.execute("SELECT id FROM restaurant_profiles WHERE user_id = %s", (user_auth_id,))
                prof = cur.fetchone()
                if not prof or str(prof['id']) != str(order['restaurant_id']):
                    return jsonify({"error": "Este pedido não pertence ao seu restaurante"}), 403
            else:
                cur.execute("SELECT id FROM delivery_profiles WHERE user_id = %s", (user_auth_id,))
                prof = cur.fetchone()
                if not prof or order['delivery_id'] is None or str(prof['id']) != str(order['delivery_id']):
                    return jsonify({"error": "Este pedido não está atribuído a você"}), 403

            # RETIRADA NO LOCAL fecha por outro caminho. Ela nunca passa por
            # 'delivering' — não existe rota de entrega, o cliente vem ao balcão.
            # Sem este ramo, o pedido de retirada NÃO TERIA COMO SER FECHADO:
            # ficaria eternamente em "Pronto", sem virar receita.
            if order['is_pickup']:
                if user_type != 'restaurant':
                    return jsonify({
                        "error": "Pedido de retirada é fechado pela própria loja, "
                                 "quando o cliente busca no balcão."
                    }), 403
                if order['status'] != 'ready':
                    return jsonify({
                        "error": "O pedido ainda não está pronto para retirada. "
                                 f"Status atual: {STATUS_DISPLAY_MAP.get(order['status'])}"
                    }), 400
            elif order['status'] != 'delivering':
                return jsonify({
                    "error": f"O pedido não está em rota de entrega. Status atual: {STATUS_DISPLAY_MAP.get(order['status'])}"
                }), 400

            # "Fechar sem código" existe SÓ na entrega própria: ali quem entrega
            # é o motoboy da própria loja e não há outro caminho pra encerrar o
            # pedido. Com entregador Inksa o código continua obrigatório — se o
            # cliente não aparece, o caminho certo é a ocorrência, não marcar
            # entregue sem prova.
            # TETO DE TENTATIVAS POR PEDIDO — é isto que segura os 4 dígitos.
            #
            # O @limiter das rotas trava por MINUTO, e tempo o atacante tem: um
            # pedido que vive uma hora aguentaria 600 palpites, o que contra
            # 10.000 combinações dá 6% de chance. Contando por PEDIDO, são 5 no
            # total e o espaço de busca deixa de decidir (0,05%).
            #
            # Conta a tentativa ANTES de responder, senão errar de graça é
            # exatamente o que o atacante quer.
            if int(order.get('code_attempts') or 0) >= MAX_TENTATIVAS_CODIGO:
                return jsonify({
                    "error": "Muitas tentativas com código errado neste pedido. "
                             "Fale com o suporte da Inksa para liberar."
                }), 429

            if code:
                if order['delivery_code'] != code:
                    cur.execute("UPDATE orders SET code_attempts = COALESCE(code_attempts,0) + 1 "
                                "WHERE id = %s", (str(order_id),))
                    conn.commit()
                    restam = MAX_TENTATIVAS_CODIGO - int(order.get('code_attempts') or 0) - 1
                    return jsonify({
                        "error": "Código de entrega inválido."
                                 + (f" Restam {restam} tentativa(s)." if restam > 0 else
                                    " Foi a última tentativa: fale com o suporte.")
                    }), 403
                confirmado_por, nota_confirmacao = 'code', None
            else:
                # NA RETIRADA O CÓDIGO É SEMPRE OBRIGATÓRIO, mesmo em loja de
                # entrega própria. "Fechar sem código" existe porque na entrega
                # o cliente pode não estar em casa — na retirada ele está na
                # frente do balcão, então não há motivo para dispensar a prova.
                if order['is_pickup'] or not (
                        user_type == 'restaurant' and order.get('delivery_type') == 'own'):
                    return jsonify({"error": "Código de entrega (delivery_code) é obrigatório"}), 400
                confirmado_por, nota_confirmacao = 'partner_no_code', motivo_sem_codigo[:300]

            # completed_at = A HORA EM QUE A ENTREGA FECHOU, e nada mais.
            #
            # A coluna existia e ninguém escrevia nela. Sem ela, a tela do
            # parceiro caía no `updated_at` pra dizer quanto o pedido levou — e
            # `updated_at` muda toda vez que QUALQUER coisa toca a linha
            # (gerador de repasses, arquivamento, um job de madrugada). O
            # resultado: o pedido #1000 levou 9 minutos e a tela dizia
            # "levou 240min", crescendo a cada rotina de fundo. Parecia um
            # cronômetro que não parava; era um carimbo errado sendo
            # empurrado pra frente.
            #
            # Só grava se ainda estiver vazio (COALESCE): se um dia esta rota
            # for chamada duas vezes, a hora da PRIMEIRA conclusão é a certa.
            cur.execute(
                "UPDATE orders SET status = 'delivered', delivery_confirmed_by = %s, "
                "delivery_confirm_note = %s, completed_at = COALESCE(completed_at, NOW()), "
                "updated_at = NOW() WHERE id = %s",
                (confirmado_por, nota_confirmacao, str(order_id))
            )
            # client_id, delivery_id e restaurant_id JÁ vieram na consulta lá em
            # cima, e o UPDATE acima não toca em nenhuma das três. Reler a linha
            # só pra buscá-las era uma travessia de continente a troco de nada.
            completed_order = order

            # NÚMEROS DA CAMPANHA — o OUTRO caminho que entrega um pedido
            # (entrega pela plataforma, fechada com código). O mesmo
            # `sincronizar_do_pedido` do update_order_status: é de propósito
            # que os dois chamem a MESMA linha, porque regra que entra num
            # caminho só vira buraco nesta base. Inerte com a campanha
            # desligada, e nunca levanta.
            try:
                from ..logic.rifa import sincronizar_do_pedido
                sincronizar_do_pedido(cur, order_id)
            except Exception:
                logger.warning("[RIFA] falhou ao concluir o pedido %s", order_id, exc_info=True)

            # Clube Inksa (entregador): aplica o benefício do nível do entregador
            # ao repasse DESTE pedido (bônus por entrega + % a mais do frete). Só
            # agora, que a entrega tem dono. Seed é 0 -> inerte até o admin configurar.
            try:
                if completed_order and completed_order['delivery_id'] and order['payment_method'] != 'cash':
                    from ..utils.club import delivery_level_benefits
                    _cb = delivery_level_benefits(str(completed_order['delivery_id']))
                    _bonus = float(_cb.get('per_delivery_bonus') or 0)
                    _keep = float(_cb.get('freight_keep_extra_pct') or 0)
                    if _bonus > 0 or _keep > 0:
                        # As duas colunas vieram na consulta do topo e o UPDATE
                        # de status não mexe em nenhuma delas — mais uma ida ao
                        # banco que não precisava existir.
                        _fee = float(order['delivery_fee'] or 0)
                        _base = float(order['valor_repassado_entregador'] or 0)
                        _freight_part = min(_fee, round(_base + _fee * _keep / 100.0, 2))
                        _new_pay = round(_freight_part + _bonus, 2)
                        _new_margem = round(_fee - _freight_part, 2)
                        cur.execute(
                            "UPDATE orders SET valor_repassado_entregador = %s, margem_frete = %s WHERE id = %s",
                            (_new_pay, _new_margem, str(order_id)))
                        logger.info(f"🏅 Clube entregador no pedido {order_id}: repasse {_base}->{_new_pay}")
            except Exception as _club_e:
                logger.warning(f"Falha ao aplicar clube do entregador: {_club_e}")

            # Pedido em DINHEIRO: liquida agora, no fechamento da entrega. O
            # entregador recolheu em espécie ao entregar, então já registramos o
            # split financeiro do pedido E a dívida dele com a plataforma — sem
            # depender de ele clicar "confirmar recebimento" (que podia ser
            # pulado por outra tela ou por "não agora", deixando o financeiro
            # zerado e a dívida perdida). É idempotente: se a confirmação manual
            # rodar depois, não duplica.
            cash_breakdown = None
            try:
                if order['payment_method'] == 'cash' and completed_order:
                    _desc = order.get('desconto_parceiro') or 0
                    if completed_order['delivery_id']:
                        from ..utils.cash_settlement import settle_cash_order
                        cash_breakdown, _was_new = settle_cash_order(
                            cur, order_id,
                            completed_order['delivery_id'], completed_order['restaurant_id'],
                            order['total_amount'], order['delivery_fee'], order.get('comissao_plataforma'),
                            # Cupom da própria loja sai do repasse dela.
                            desconto_parceiro=_desc,
                            retirada=bool(order['is_pickup']))
                        logger.info(f"💵 Pedido dinheiro {order_id} liquidado no fechamento (novo={_was_new})")
                    else:
                        # ENTREGA PRÓPRIA: sem entregador Inksa, o dinheiro fica
                        # todo com a loja e ela é que passa a dever a comissão.
                        # Antes este ramo não existia: o pedido ficava sem
                        # comissão e sem repasse, some do financeiro dos dois
                        # lados.
                        from ..utils.cash_settlement import settle_cash_own_delivery
                        cash_breakdown, _was_new = settle_cash_own_delivery(
                            cur, order_id, completed_order['restaurant_id'],
                            order['total_amount'], order['delivery_fee'],
                            order.get('comissao_plataforma'), desconto_parceiro=_desc,
                            # RETIRADA cai aqui: sem delivery_id, este é o ramo.
                            retirada=bool(order['is_pickup']))
                        logger.info(
                            f"💵 Pedido dinheiro {order_id} (entrega própria) — comissão "
                            f"R${cash_breakdown['commission']} vira dívida da loja (novo={_was_new})")
            except Exception as _cash_e:
                logger.error(f"Falha ao liquidar pedido em dinheiro {order_id}: {_cash_e}", exc_info=True)

            conn.commit()
            logger.info(f"✅ Pedido {order_id} marcado como entregue!")

            # FCM: notifica cliente que pedido foi entregue
            try:
                if completed_order and completed_order['client_id']:
                    _nc2 = get_db_connection()
                    if _nc2:
                        try:
                            with _nc2.cursor(cursor_factory=psycopg2.extras.DictCursor) as _ncur_del:
                                cli_token = _get_fcm_token(_ncur_del, 'client_profiles', str(completed_order['client_id']))
                                _notify(cli_token, "Pedido entregue! ⭐", "Avalie sua experiencia com o restaurante",
                                        {"order_id": str(order_id), "status": "delivered"})
                        finally:
                            _nc2.close()
            except Exception as _e:
                logger.warning(f"FCM complete_order: {_e}")

            # Concede pontos de gamificação (gracioso: não quebra o fluxo se falhar)
            if _award_completion_points and completed_order:
                try:
                    if completed_order['client_id']:
                        _award_completion_points(
                            str(completed_order['client_id']), 'client', str(order_id)
                        )
                        if _award_first_order_bonus:
                            _award_first_order_bonus(str(completed_order['client_id']), str(order_id))
                        _pagar_indicacao(str(completed_order['client_id']), str(order_id))
                    if completed_order['delivery_id']:
                        _award_completion_points(
                            str(completed_order['delivery_id']), 'delivery', str(order_id)
                        )
                    if completed_order['restaurant_id']:
                        _award_completion_points(
                            str(completed_order['restaurant_id']), 'restaurant', str(order_id)
                        )
                except Exception as _gam_err:
                    logger.warning(f"Gamificação: falha ao conceder pontos para pedido {order_id}: {_gam_err}")

            _resp = {"status": "success", "message": "Pedido entregue com sucesso!"}
            if cash_breakdown:
                # Resumo do dinheiro pro app mostrar direto. Tudo com .get():
                # este bloco roda DEPOIS do commit, então uma chave faltando
                # derruba a resposta de um pedido que já foi fechado com
                # sucesso — foi exatamente o que aconteceu na entrega própria.
                _resp["cash"] = {
                    "voce_recebeu": cash_breakdown.get("total_amount", 0),
                    "sua_taxa": cash_breakdown.get("courier_freight", 0),
                    "deve_a_plataforma": cash_breakdown.get("cash_debt", 0),
                    "comissao": cash_breakdown.get("commission", 0),
                    "repasse_restaurante": cash_breakdown.get("restaurant_share", 0),
                }
                # Entrega própria: quem fechou foi a LOJA, e o que importa pra
                # ela é a comissão que ficou devendo (o resto do dinheiro é dela).
                if cash_breakdown.get("commission_debt"):
                    _resp["cash"]["comissao_a_pagar"] = cash_breakdown["commission_debt"]
                    _resp["cash"]["entrega_propria"] = True
            return jsonify(_resp), 200

    except Exception as e:
        logger.error(f"Erro em complete_order: {e}", exc_info=True)
        if conn:
            conn.rollback()
        return jsonify({"error": "Erro interno do servidor"}), 500
    finally:
        if conn:
            conn.close()

@orders_bp.route('/<uuid:order_id>/report-incident', methods=['POST'])
def report_delivery_incident(order_id):
    """Entregador reporta que não conseguiu concluir a entrega (ex.: cliente não localizado)."""
    logger.info(f"=== INÍCIO report_delivery_incident para {order_id} ===")
    conn = None
    try:
        user_auth_id, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
        if error:
            return error
        if user_type != 'delivery':
            return jsonify({"error": "Apenas o entregador pode reportar ocorrência de entrega"}), 403

        data = request.get_json() or {}
        reason = str(data.get('reason', '')).strip()
        if reason not in DELIVERY_INCIDENT_REASONS:
            return jsonify({"error": "Motivo da ocorrência inválido"}), 400
        notes = (data.get('notes') or '').strip() or None
        photo_url = (data.get('photo_url') or '').strip() or None
        contact_attempts = data.get('contact_attempts') or {}
        outcome = (data.get('outcome') or '').strip() or None
        if outcome and outcome not in DELIVERY_INCIDENT_OUTCOMES:
            return jsonify({"error": "Desfecho inválido"}), 400

        conn = get_db_connection()
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(
                "SELECT status, delivery_id, client_id, restaurant_id, total_amount, delivery_fee, "
                "status_pagamento, id_transacao_mp, payment_provider "
                "FROM orders WHERE id = %s",
                (str(order_id),),
            )
            order = cur.fetchone()
            if not order:
                return jsonify({"error": "Pedido não encontrado"}), 404

            cur.execute("SELECT id FROM delivery_profiles WHERE user_id = %s", (user_auth_id,))
            _prof = cur.fetchone()
            if not _prof or order['delivery_id'] is None or str(_prof['id']) != str(order['delivery_id']):
                return jsonify({"error": "Este pedido não está atribuído a você"}), 403

            # Só quem está com o pedido (em rota / aguardando retirada) pode reportar
            if order['status'] not in ('delivering', 'accepted_by_delivery', 'ready'):
                return jsonify({
                    "error": f"Não é possível reportar ocorrência no status: {STATUS_DISPLAY_MAP.get(order['status'], order['status'])}"
                }), 400

            # --- BOT decide o rumo (o entregador NÃO escolhe mais o desfecho) ---
            # Danificado por ele exige foto. Danificado OU restaurante fechado →
            # descartar direto. Senão → pergunta ao restaurante se quer a devolução
            # (fica 'awaiting_restaurant'; um job cai pra dispose após ~10min).
            if reason == 'courier_damaged' and not photo_url:
                return jsonify({"error": "Para 'derrubei/danifiquei o pedido', anexe uma foto-comprovante."}), 400

            restaurant_closed = False
            if order['restaurant_id']:
                cur.execute("SELECT is_open FROM restaurant_profiles WHERE id = %s", (str(order['restaurant_id']),))
                _r = cur.fetchone()
                restaurant_closed = bool(_r and _r['is_open'] is False)

            bot_outcome = 'dispose' if (reason == 'courier_damaged' or restaurant_closed) else 'awaiting_restaurant'
            return_code = generate_verification_code() if bot_outcome == 'awaiting_restaurant' else None

            cur.execute(
                # completed_at também aqui: entrega não realizada É um desfecho.
                # Sem o carimbo, a tela cai no updated_at e mente o tempo.
                "UPDATE orders SET status = 'delivery_failed', cancellation_reason = %s, "
                "completed_at = COALESCE(completed_at, NOW()), updated_at = NOW() WHERE id = %s",
                (f"delivery_incident:{reason}", str(order_id)),
            )
            cur.execute(
                """INSERT INTO delivery_incidents
                       (order_id, delivery_id, reason, notes, photo_url, contact_attempts,
                        outcome, auto_decided, return_code)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, TRUE, %s) RETURNING id""",
                (str(order_id),
                 str(order['delivery_id']) if order['delivery_id'] else None,
                 reason, notes, photo_url, psycopg2.extras.Json(contact_attempts),
                 bot_outcome, return_code),
            )
            incident_id = cur.fetchone()['id']

            # --- Regra de dinheiro por culpa (padrão dos grandes deliverys) ---
            policy = DELIVERY_INCIDENT_POLICY.get(
                reason, {'fault': 'none', 'pay_restaurant': False, 'pay_courier': False, 'refund_client': False}
            )
            is_online = (order['status_pagamento'] == 'approved')
            # Zera o repasse de quem não deve receber; quem recebe fica com o valor já calculado
            zero_parts = []
            if not policy['pay_restaurant']:
                zero_parts.append("valor_repassado_restaurante = 0")
            if not policy['pay_courier']:
                zero_parts.append("valor_repassado_entregador = 0")
            if zero_parts:
                cur.execute(
                    f"UPDATE orders SET {', '.join(zero_parts)}, updated_at = NOW() WHERE id = %s",
                    (str(order_id),),
                )
            # Reembolso só se houver culpa não-cliente E pagamento online aprovado
            refund_amount = 0
            refund_status = 'not_due'
            if policy['refund_client'] and is_online:
                refund_amount = float(order['total_amount'] or 0)
                refund_status = 'pending' if refund_amount > 0 else 'not_due'
            cur.execute(
                "UPDATE delivery_incidents SET fault = %s, refund_amount = %s, refund_status = %s WHERE id = %s",
                (policy['fault'], refund_amount, refund_status, str(incident_id)),
            )

            conn.commit()
            logger.info(
                f"Ocorrência {incident_id} registrada para pedido {order_id} "
                f"(motivo={reason}, culpa={policy['fault']}, reembolso={refund_amount} {refund_status})"
            )

            # Reembolso AUTOMÁTICO (padrão dos grandes): tenta agora; se o MP falhar,
            # fica 'pending' para o admin processar pelo botão (fallback seguro).
            if refund_status == 'pending':
                try:
                    from ..utils.gateway import refund_order_payment
                    if order['id_transacao_mp']:
                        ok_refund, refund_detail = refund_order_payment(dict(order), current_app.mp_sdk)
                        if ok_refund:
                            cur.execute(
                                "UPDATE delivery_incidents SET refund_status = 'done', "
                                "resolution = CASE WHEN resolution = 'pending' THEN 'refunded' ELSE resolution END, "
                                "resolved_at = NOW() WHERE id = %s",
                                (str(incident_id),),
                            )
                            cur.execute(
                                "UPDATE orders SET status_pagamento = 'refunded', updated_at = NOW() WHERE id = %s",
                                (str(order_id),),
                            )
                            conn.commit()
                            logger.info(f"Reembolso automático OK: pedido {order_id} R${refund_amount}")
                        else:
                            logger.warning(f"Gateway recusou reembolso automático do pedido {order_id}: {refund_detail}")
                            sentry_sdk.capture_message(
                                f"MP recusou reembolso automático do pedido {order_id} — fica pendente para o admin.",
                                level="warning",
                            )
                except Exception as _re:
                    logger.warning(f"Reembolso automático falhou (fica pendente p/ admin): {_re}")
                    sentry_sdk.capture_exception(_re)
                    try:
                        conn.rollback()
                    except Exception:
                        pass

            # FCM: avisa o cliente que houve um problema com a entrega
            try:
                if order['client_id']:
                    _nc = get_db_connection()
                    if _nc:
                        try:
                            with _nc.cursor(cursor_factory=psycopg2.extras.DictCursor) as _ncur:
                                cli_token = _get_fcm_token(_ncur, 'client_profiles', str(order['client_id']))
                                _notify(cli_token, "Problema com sua entrega",
                                        "Tivemos um problema ao entregar seu pedido. Nossa equipe vai te contatar.",
                                        {"order_id": str(order_id), "status": "delivery_failed"})
                        finally:
                            _nc.close()
            except Exception as _e:
                logger.warning(f"FCM report_incident: {_e}")

        instruction = {
            'dispose': 'Pode descartar o pedido. Ocorrência registrada — nossa equipe cuida do resto.',
            'awaiting_restaurant': 'Aguarde: o restaurante vai dizer se quer a devolução. Você será avisado aqui.',
        }.get(bot_outcome, '')
        return jsonify({
            "status": "success",
            "incident_id": str(incident_id),
            "order_status": "delivery_failed",
            "outcome": bot_outcome,          # 'dispose' | 'awaiting_restaurant'
            "return_code": return_code,      # null enquanto não há devolução confirmada
            "instruction": instruction,
        }), 200

    except Exception as e:
        logger.error(f"Erro em report_delivery_incident: {e}", exc_info=True)
        if conn:
            conn.rollback()
        return jsonify({"error": "Erro interno do servidor"}), 500
    finally:
        if conn:
            conn.close()


@orders_bp.route('/<uuid:order_id>/incident/restaurant-decision', methods=['POST'])
def incident_restaurant_decision(order_id):
    """Restaurante responde se QUER a devolução de um pedido com ocorrência.
    body {want_return: bool}. Sim → fica pra devolver (entregador leva com o
    código); Não → descartar. Só o restaurante dono do pedido (ou admin)."""
    user_auth_id, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
    if error:
        return error
    if user_type not in ('restaurant', 'admin'):
        return jsonify({"error": "Não autorizado"}), 403
    want_return = bool((request.get_json() or {}).get('want_return'))
    conn = get_db_connection()
    if not conn:
        return jsonify({"error": "Erro de conexão"}), 500
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(
                """SELECT di.id, di.outcome, o.restaurant_id
                     FROM delivery_incidents di JOIN orders o ON o.id = di.order_id
                    WHERE di.order_id = %s ORDER BY di.created_at DESC LIMIT 1""",
                (str(order_id),))
            inc = cur.fetchone()
            if not inc:
                return jsonify({"error": "Ocorrência não encontrada"}), 404
            if user_type == 'restaurant':
                cur.execute("SELECT id FROM restaurant_profiles WHERE user_id = %s", (user_auth_id,))
                p = cur.fetchone()
                if not p or str(p['id']) != str(inc['restaurant_id']):
                    return jsonify({"error": "Este pedido não é do seu restaurante"}), 403
            if inc['outcome'] != 'awaiting_restaurant':
                return jsonify({"error": "Esta ocorrência já foi decidida"}), 400
            if want_return:
                cur.execute("UPDATE delivery_incidents SET outcome = 'return_to_restaurant' WHERE id = %s", (str(inc['id']),))
                msg = "Devolução solicitada — o entregador leva o pedido e você confirma com o código."
            else:
                cur.execute("UPDATE delivery_incidents SET outcome = 'dispose', return_code = NULL WHERE id = %s", (str(inc['id']),))
                msg = "Ok — o entregador vai descartar o pedido."
            conn.commit()
        return jsonify({"status": "success", "message": msg}), 200
    except Exception:
        logger.exception("Erro em incident_restaurant_decision")
        try: conn.rollback()
        except Exception: pass
        return jsonify({"error": "Erro interno do servidor"}), 500
    finally:
        conn.close()


@orders_bp.route('/<uuid:order_id>/incident/confirm-return', methods=['POST'])
def incident_confirm_return(order_id):
    """Restaurante CONFIRMA que recebeu a devolução, validando o código que o
    entregador mostra. Ao confirmar, se a culpa NÃO for do entregador, credita a
    taxa de retorno (= frete cheio) ao entregador. Admin pode confirmar sem código."""
    user_auth_id, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
    if error:
        return error
    if user_type not in ('restaurant', 'admin'):
        return jsonify({"error": "Não autorizado"}), 403
    code = str((request.get_json() or {}).get('return_code') or '').strip().upper()
    conn = get_db_connection()
    if not conn:
        return jsonify({"error": "Erro de conexão"}), 500
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(
                """SELECT di.id, di.outcome, di.return_code, di.return_confirmed_at, di.fault,
                          di.delivery_id, o.restaurant_id, o.delivery_fee
                     FROM delivery_incidents di JOIN orders o ON o.id = di.order_id
                    WHERE di.order_id = %s ORDER BY di.created_at DESC LIMIT 1""",
                (str(order_id),))
            inc = cur.fetchone()
            if not inc:
                return jsonify({"error": "Ocorrência não encontrada"}), 404
            if user_type == 'restaurant':
                cur.execute("SELECT id FROM restaurant_profiles WHERE user_id = %s", (user_auth_id,))
                p = cur.fetchone()
                if not p or str(p['id']) != str(inc['restaurant_id']):
                    return jsonify({"error": "Este pedido não é do seu restaurante"}), 403
            if inc['outcome'] != 'return_to_restaurant':
                return jsonify({"error": "Não há devolução pendente para este pedido"}), 400
            if inc['return_confirmed_at']:
                return jsonify({"error": "Devolução já confirmada"}), 400
            # Restaurante precisa do código certo; admin pode confirmar sem código.
            if user_type == 'restaurant' and (not code or code != (inc['return_code'] or '').upper()):
                return jsonify({"error": "Código de devolução inválido"}), 403

            cur.execute(
                "UPDATE delivery_incidents SET return_confirmed_at = NOW(), "
                "resolution = CASE WHEN resolution = 'pending' THEN 'returned' ELSE resolution END, "
                "resolved_at = COALESCE(resolved_at, NOW()) WHERE id = %s",
                (str(inc['id']),))
            # Taxa de retorno = frete cheio, só quando NÃO é culpa do entregador.
            return_fee = 0.0
            if inc['fault'] != 'courier' and inc['delivery_id']:
                return_fee = round(float(inc['delivery_fee'] or 0), 2)
                if return_fee > 0:
                    cur.execute(
                        "UPDATE orders SET valor_repassado_entregador = COALESCE(valor_repassado_entregador,0) + %s, updated_at = NOW() WHERE id = %s",
                        (return_fee, str(order_id)))
            conn.commit()
        return jsonify({"status": "success", "message": "Devolução confirmada.", "return_fee": return_fee}), 200
    except Exception:
        logger.exception("Erro em incident_confirm_return")
        try: conn.rollback()
        except Exception: pass
        return jsonify({"error": "Erro interno do servidor"}), 500
    finally:
        conn.close()


@orders_bp.route('/incidents/restaurant', methods=['GET'])
def list_restaurant_incidents():
    """Ocorrências ATIVAS dos pedidos do restaurante logado: as que aguardam ele
    decidir a devolução, ou a devolução ainda não confirmada. NÃO devolve o
    return_code (o entregador é quem mostra; o restaurante digita)."""
    user_auth_id, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
    if error:
        return error
    if user_type != 'restaurant':
        return jsonify({"error": "Não autorizado"}), 403
    conn = get_db_connection()
    if not conn:
        return jsonify({"error": "Erro de conexão"}), 500
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("SELECT id FROM restaurant_profiles WHERE user_id = %s", (user_auth_id,))
            prof = cur.fetchone()
            if not prof:
                return jsonify({"status": "success", "data": []}), 200
            cur.execute(
                """SELECT di.id, di.order_id, di.reason, di.outcome, di.created_at
                     FROM delivery_incidents di JOIN orders o ON o.id = di.order_id
                    WHERE o.restaurant_id = %s
                      AND di.outcome IN ('awaiting_restaurant', 'return_to_restaurant')
                      AND di.return_confirmed_at IS NULL
                    ORDER BY di.created_at DESC LIMIT 50""",
                (str(prof['id']),))
            rows = cur.fetchall()
        data = [{
            "id": str(r["id"]),
            "order_id": str(r["order_id"]) if r["order_id"] else None,
            "order_ref": (str(r["order_id"])[:8].upper() if r["order_id"] else ""),
            "reason": r["reason"],
            "outcome": r["outcome"],
            "created_at": r["created_at"].isoformat() if r["created_at"] else None,
        } for r in rows]
        return jsonify({"status": "success", "data": data}), 200
    except Exception:
        logger.exception("Erro em list_restaurant_incidents")
        return jsonify({"error": "Erro interno do servidor"}), 500
    finally:
        conn.close()


@orders_bp.route('/<uuid:order_id>/incident-photo', methods=['POST'])
def upload_incident_photo(order_id):
    """Entregador envia uma foto-comprovante da ocorrência (ex.: foto do local)."""
    user_auth_id, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
    if error:
        return error
    if user_type != 'delivery':
        return jsonify({"error": "Apenas o entregador pode enviar a foto"}), 403
    if not supabase:
        return jsonify({"error": "Storage indisponível"}), 503
    if 'file' not in request.files:
        return jsonify({"error": "Nenhum arquivo enviado com o campo 'file'"}), 400
    file = request.files['file']
    if not file or file.filename == '':
        return jsonify({"error": "Arquivo inválido"}), 400
    try:
        import os as _os
        ext = _os.path.splitext(file.filename)[1] or '.jpg'
        unique = f"incident_{order_id}_{uuid.uuid4()}{ext}"
        # ⚠️ utils/storage: a chave de serviço vai em toda chamada. O cliente
        # Supabase carrega sessão que vira `authenticated` depois de um login
        # no mesmo worker, e este bucket NÃO tem política de INSERT.
        public_url = storage_upload("incident-photos", unique, file.read(),
                                    content_type=file.mimetype or "image/jpeg")
        return jsonify({"status": "success", "photo_url": public_url}), 200
    except Exception as e:
        logger.error(f"Erro ao enviar foto da ocorrência {order_id}: {e}", exc_info=True)
        return jsonify({"error": "Erro ao enviar a foto"}), 500

@orders_bp.route('/<uuid:order_id>/confirm-return', methods=['POST'])
def confirm_delivery_return(order_id):
    """Entregador confirma que devolveu o pedido ao restaurante (encerra a devolução)."""
    conn = None
    try:
        user_auth_id, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
        if error:
            return error
        if user_type != 'delivery':
            return jsonify({"error": "Apenas o entregador pode confirmar a devolução"}), 403

        conn = get_db_connection()
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("SELECT id, delivery_id FROM orders WHERE id = %s", (str(order_id),))
            _order = cur.fetchone()
            if not _order:
                return jsonify({"error": "Pedido não encontrado"}), 404
            cur.execute("SELECT id FROM delivery_profiles WHERE user_id = %s", (user_auth_id,))
            _prof = cur.fetchone()
            if not _prof or _order['delivery_id'] is None or str(_prof['id']) != str(_order['delivery_id']):
                return jsonify({"error": "Este pedido não está atribuído a você"}), 403

            cur.execute(
                """UPDATE delivery_incidents
                      SET resolution = 'returned', resolved_at = NOW(),
                          outcome = COALESCE(outcome, 'return_to_restaurant')
                    WHERE id = (SELECT id FROM delivery_incidents
                                 WHERE order_id = %s
                              ORDER BY created_at DESC LIMIT 1)
                  RETURNING id""",
                (str(order_id),),
            )
            row = cur.fetchone()
            conn.commit()
            if not row:
                return jsonify({"error": "Ocorrência não encontrada para este pedido"}), 404
        return jsonify({"status": "success", "message": "Devolução confirmada"}), 200

    except Exception as e:
        logger.error(f"Erro em confirm_delivery_return: {e}", exc_info=True)
        if conn:
            conn.rollback()
        return jsonify({"error": "Erro interno do servidor"}), 500
    finally:
        if conn:
            conn.close()

@orders_bp.route('/<uuid:order_id>', methods=['GET'])
@limiter.limit("60 per minute")
def get_order(order_id):
    """Detalhe de UM pedido, escopado a quem tem direito de ver.

    Esta rota nao existia: so havia DELETE neste caminho, entao a tela de
    acompanhamento do cliente (GET /api/orders/<id>) tomava 405 e mostrava
    "Pedido nao encontrado" em TODO pedido.

    O lat/lng/endereco do restaurante vem do JOIN (nao existem em orders) —
    e o que desenha o mapa. O pickup_code (segredo entre restaurante e
    entregador) e sempre removido. O delivery_code fica visivel SO pro cliente
    dono do pedido — e ele quem mostra esse codigo ao entregador na entrega, e
    a tela de acompanhamento exibe pra nao precisar sair pra outra tela.
    """
    conn = None
    try:
        user_auth_id, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
        if error:
            return error

        conn = get_db_connection()
        if not conn:
            return jsonify({"error": "Erro de conexão com o banco de dados"}), 500

        query = """
            SELECT o.*,
                   rp.restaurant_name,
                   rp.logo_url  AS restaurant_logo,
                   rp.phone     AS restaurant_phone,
                   rp.latitude  AS restaurant_latitude,
                   rp.longitude AS restaurant_longitude,
                   -- A tela de acompanhamento precisa disto pra não prometer
                   -- entregador onde não existe: na entrega própria quem leva
                   -- é a loja, e "aguardando um entregador retirar" é o
                   -- oposto do que acontece.
                   COALESCE(rp.delivery_type, 'platform') AS delivery_type,
                   NULLIF(TRIM(CONCAT_WS(', ',
                     NULLIF(CONCAT_WS(' ', rp.address_street, rp.address_number), ''),
                     rp.address_neighborhood,
                     rp.address_city)), '') AS restaurant_address,
                   cp.first_name AS client_first_name,
                   cp.last_name  AS client_last_name,
                   -- CHAVE PIX de destino do repasse. Vem do PERFIL, nao do
                   -- repasse: `payouts` nao guarda o destino. Logo, e a chave
                   -- ATUAL -- se o parceiro trocar depois, ela nao e a que
                   -- recebeu o PIX antigo. A tela diz isso em uma linha.
                   -- ⚠️ Filtradas por tipo de usuario logo apos o fetch: sem
                   -- isso o CLIENTE receberia a chave PIX da loja no JSON.
                   rp.pix_key      AS restaurant_pix_key,
                   rp.pix_key_type AS restaurant_pix_key_type,
                   dp.pix_key      AS courier_pix_key,
                   dp.pix_key_type AS courier_pix_key_type,
                   -- QUEM ENTREGOU. O endpoint de LISTA ja trazia isto; o de
                   -- detalhe nao, entao o extrato do parceiro nao tinha como
                   -- dizer quem levou o pedido dele.
                   -- Dados bancarios do entregador NAO entram aqui.
                   dp.first_name   AS courier_first_name,
                   dp.last_name    AS courier_last_name,
                   dp.vehicle_type AS courier_vehicle,
                   dp.vehicle_plate AS courier_plate,
                   -- A OCORRENCIA, se houve. Um pedido pode em tese ter mais de
                   -- uma; pega a mais recente.
                   inc.reason        AS incident_reason,
                   inc.notes         AS incident_notes,
                   inc.photo_url     AS incident_photo_url,
                   inc.resolution    AS incident_resolution,
                   inc.outcome       AS incident_outcome,
                   inc.fault         AS incident_fault,
                   inc.refund_amount AS incident_refund_amount,
                   inc.refund_status AS incident_refund_status,
                   inc.auto_decided  AS incident_auto_decided,
                   inc.created_at    AS incident_created_at,
                   inc.resolved_at   AS incident_resolved_at,
                   -- O REPASSE deste pedido, do ponto de vista de QUEM PERGUNTA.
                   --
                   -- ⚠️ O vinculo e payout_items, NAO orders (nao existe
                   -- orders.payout_id) e NAO payouts.order_ids_included (essa
                   -- coluna existe e esta vazia em 100% das linhas).
                   --
                   -- ⚠️ O MESMO pedido gera item pra loja E pro entregador (24
                   -- itens pra 20 pedidos). Sem o filtro de partner_type a loja
                   -- veria o repasse do motoboy. O tipo vem de quem chamou.
                   rep.net_amount        AS payout_net,
                   rep.gross_amount      AS payout_gross,
                   rep.fee               AS payout_fee,
                   rep.breakdown         AS payout_breakdown,
                   rep.status            AS payout_status,
                   rep.method            AS payout_method,
                   rep.payment_ref       AS payout_ref,
                   rep.paid_at           AS payout_paid_at,
                   rep.payout_created_at AS payout_created_at,
                   rep.cash_debt_deducted AS payout_cash_debt_deducted
              FROM orders o
              LEFT JOIN restaurant_profiles rp ON o.restaurant_id = rp.id
              LEFT JOIN client_profiles cp ON o.client_id = cp.id
              LEFT JOIN delivery_profiles dp ON o.delivery_id = dp.id
              LEFT JOIN LATERAL (
                    SELECT i.*
                      FROM delivery_incidents i
                     WHERE i.order_id = o.id
                     ORDER BY i.created_at DESC
                     LIMIT 1
              ) inc ON TRUE
              LEFT JOIN LATERAL (
                    SELECT pi.net_amount, pi.gross_amount, pi.fee, pi.breakdown,
                           pay.status, pay.method, pay.payment_ref,
                           -- completed_at esta NULO em todas as 22 linhas;
                           -- payment_date e a data real do PIX.
                           COALESCE(pay.payment_date, pay.completed_at) AS paid_at,
                           pay.created_at        AS payout_created_at,
                           pay.cash_debt_deducted
                      FROM payout_items pi
                      JOIN payouts pay ON pay.id = pi.payout_id
                     WHERE pi.order_id = o.id
                       AND pi.partner_type::text = %s
                     ORDER BY pi.created_at DESC
                     LIMIT 1
              ) rep ON TRUE
             WHERE o.id = %s
        """
        # Quem pergunta decide QUAL repasse aparece. 'client' nao tem repasse:
        # o valor casa com nada e a secao vem vazia, que e o certo.
        params = [
            {'restaurant': 'restaurant', 'delivery': 'delivery'}.get(user_type, 'admin'),
            str(order_id),
        ]

        # Escopo por dono — sem isto qualquer logado leria o pedido de qualquer
        # outro so trocando o id na URL.
        if user_type == 'client':
            query += " AND o.client_id = (SELECT id FROM client_profiles WHERE user_id = %s)"
            params.append(user_auth_id)
        elif user_type == 'restaurant':
            query += " AND o.restaurant_id = (SELECT id FROM restaurant_profiles WHERE user_id = %s)"
            params.append(user_auth_id)
        elif user_type == 'delivery':
            query += " AND o.delivery_id = (SELECT id FROM delivery_profiles WHERE user_id = %s)"
            params.append(user_auth_id)
        elif user_type != 'admin':
            return jsonify({"error": "Não autorizado"}), 403

        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(query, tuple(params))
            row = cur.fetchone()

        if not row:
            return jsonify({"error": "Pedido não encontrado"}), 404

        order = dict(row)
        order.pop('pickup_code', None)

        # DADOS BANCARIOS: cada um ve APENAS a propria chave.
        # A loja ve a dela (pra conferir pra onde foi o repasse), o entregador
        # ve a dele. Ninguem ve a do outro, e o cliente nao ve nenhuma.
        if user_type != 'restaurant':
            order.pop('restaurant_pix_key', None)
            order.pop('restaurant_pix_key_type', None)
        if user_type != 'delivery':
            order.pop('courier_pix_key', None)
            order.pop('courier_pix_key_type', None)

        # RATEIO INTERNO fora do app do CLIENTE.
        #
        # `SELECT o.*` devolve TODA coluna de orders, entao o navegador do
        # cliente vinha recebendo quanto a loja recebeu, quanto a plataforma
        # reteve, quanto o entregador ganhou e a margem do frete -- que desde a
        # taxa de coleta e NEGATIVA. Nenhuma tela mostrava, mas estava no JSON,
        # visivel pra quem abrisse o inspetor.
        #
        # Conferido antes de cortar: nenhum arquivo do app do cliente le estes
        # campos, entao remover nao quebra nada la.
        #
        # Loja, entregador e admin continuam recebendo: e o extrato deles.
        if user_type == 'client':
            for _interno in ('valor_repassado_restaurante', 'valor_repassado_entregador',
                             'comissao_plataforma', 'margem_frete', 'desconto_parceiro'):
                order.pop(_interno, None)
        # O delivery_code (4 letras) é o que o CLIENTE mostra ao entregador pra
        # confirmar a entrega — então o próprio cliente PRECISA vê-lo na tela de
        # acompanhamento. Continua escondido pros demais (o entregador pega do
        # cliente na hora).
        if user_type != 'client':
            order.pop('delivery_code', None)
        return jsonify({"status": "success", "data": order}), 200

    except Exception as e:
        logger.error(f"Erro em get_order: {e}", exc_info=True)
        return jsonify({"error": "Erro interno do servidor"}), 500
    finally:
        if conn:
            conn.close()


@orders_bp.route('/valid-statuses', methods=['GET'])
def get_valid_statuses():
    logger.info("=== INÍCIO get_valid_statuses ===")
    try:
        user_auth_id, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
        if error:
            return error
        if user_type == 'restaurant':
            available_statuses = ['Aceito', 'Preparando', 'Pronto', 'Cancelado']
        elif user_type == 'client':
            available_statuses = ['Cancelado']
        else:
            available_statuses = []
        return jsonify({"status": "success", "valid_statuses": available_statuses}), 200
    except Exception as e:
        logger.error(f"Erro ao obter status válidos: {e}", exc_info=True)
        return jsonify({"error": "Erro interno do servidor"}), 500

@orders_bp.route('/<uuid:order_id>/status-history', methods=['GET'])
def get_order_status_history(order_id):
    logger.info("=== INÍCIO get_order_status_history ===")
    conn = None
    try:
        user_auth_id, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
        if error:
            return error

        conn = get_db_connection()
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            if user_type == 'restaurant':
                cur.execute("""
                    SELECT o.* FROM orders o
                    JOIN restaurant_profiles rp ON o.restaurant_id = rp.id
                    WHERE o.id = %s AND rp.user_id = %s
                """, (str(order_id), user_auth_id))
            elif user_type == 'client':
                cur.execute("""
                    SELECT o.* FROM orders o
                    JOIN client_profiles cp ON o.client_id = cp.id
                    WHERE o.id = %s AND cp.user_id = %s
                """, (str(order_id), user_auth_id))
            else:
                return jsonify({"error": "Acesso não autorizado"}), 403

            order = cur.fetchone()
            if not order:
                return jsonify({"error": "Pedido não encontrado ou acesso negado"}), 404

            history = [{
                "status": STATUS_DISPLAY_MAP.get(order['status'], order['status']),
                "timestamp": order['updated_at'].isoformat(),
                "changed_by": "system"
            }]
            return jsonify({"status": "success", "order_id": str(order_id), "history": history}), 200

    except Exception as e:
        logger.error(f"Erro ao obter histórico do pedido: {e}", exc_info=True)
        return jsonify({"error": "Erro interno do servidor"}), 500
    finally:
        if conn:
            conn.close()

@orders_bp.route('/pending-client-review', methods=['GET'])
def get_pending_client_reviews():
    logger.info("=== INÍCIO get_pending_client_reviews ===")
    conn = None
    try:
        user_id, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
        if error:
            return error
        if user_type != 'client':
            return jsonify({'error': 'Acesso negado. Apenas para clientes.'}), 403

        conn = get_db_connection()
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("SELECT id FROM client_profiles WHERE user_id = %s", (user_id,))
            client_profile = cur.fetchone()
            if not client_profile:
                return jsonify({'error': 'Perfil de cliente não encontrado.'}), 404
            client_id = client_profile['id']

            sql_query = """
                SELECT o.id, o.restaurant_id, rp.restaurant_name, o.delivery_id as deliveryman_id,
                       (dp.first_name || ' ' || dp.last_name) as deliveryman_name,
                       o.updated_at as completed_at
                FROM orders o
                JOIN restaurant_profiles rp ON o.restaurant_id = rp.id
                LEFT JOIN delivery_profiles dp ON o.delivery_id = dp.id
                WHERE o.client_id = %s AND o.status = 'delivered'
                  AND (
                        NOT EXISTS (
                          SELECT 1 FROM restaurant_reviews rr
                          WHERE rr.order_id = o.id AND rr.client_id = %s
                        )
                        OR (
                          o.delivery_id IS NOT NULL AND NOT EXISTS (
                            SELECT 1 FROM delivery_reviews dr
                            WHERE dr.order_id = o.id AND dr.client_id = %s
                          )
                        )
                      )
                ORDER BY o.updated_at DESC;
            """
            cur.execute(sql_query, (client_id, client_id, client_id))
            orders_to_review = [dict(row) for row in cur.fetchall()]
            return jsonify(orders_to_review), 200

    except Exception as e:
        logger.error(f"Erro em get_pending_client_reviews: {e}", exc_info=True)
        return jsonify({'error': 'Erro interno do servidor.'}), 500
    finally:
        if conn:
            conn.close()

@orders_bp.route('/pending-delivery-review', methods=['GET', 'OPTIONS'])
def get_pending_delivery_review():
    logger.info("=== INÍCIO get_pending_delivery_review ===")
    conn = None
    try:
        user_id, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
        if error:
            return error
        if user_type != 'delivery':
            return jsonify({'error': 'Acesso negado. Apenas para entregadores.'}), 403

        conn = get_db_connection()
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("SELECT id FROM delivery_profiles WHERE user_id = %s", (user_id,))
            delivery_profile = cur.fetchone()
            if not delivery_profile:
                return jsonify({'error': 'Perfil de entregador não encontrado.'}), 404
            delivery_id = delivery_profile['id']

            # Pendente = pedido entregue por este entregador em que ELE ainda não
            # avaliou o CLIENTE. A avaliação entregador->cliente mora em
            # client_reviews (reviewer_type='delivery') — NÃO em delivery_reviews
            # (que é cliente->entregador). Checar delivery_reviews fazia o pedido
            # sumir da lista assim que o CLIENTE avaliava o entregador.
            sql_query = """
                SELECT o.id, o.restaurant_id, rp.restaurant_name, o.client_id,
                       (cp.first_name || ' ' || cp.last_name) as client_name,
                       o.updated_at as delivered_at, o.total_amount
                FROM orders o
                JOIN restaurant_profiles rp ON o.restaurant_id = rp.id
                JOIN client_profiles cp ON o.client_id = cp.id
                WHERE o.delivery_id = %s AND o.status = 'delivered'
                  AND (
                        NOT EXISTS (
                          SELECT 1 FROM client_reviews cr
                          WHERE cr.order_id = o.id AND cr.reviewer_type = 'delivery'
                        )
                        -- O entregador avalia o CLIENTE e o PARCEIRO. Antes só
                        -- olhávamos o cliente: assim que ele avaliava o cliente,
                        -- o pedido sumia da lista e não dava mais pra avaliar o
                        -- parceiro.
                        OR NOT EXISTS (
                          SELECT 1 FROM restaurant_reviews rr
                          WHERE rr.order_id = o.id AND rr.reviewer_type = 'delivery'
                        )
                      )
                ORDER BY o.updated_at DESC;
            """
            cur.execute(sql_query, (delivery_id,))
            orders_to_review = [dict(row) for row in cur.fetchall()]
            return jsonify(orders_to_review), 200

    except Exception as e:
        logger.error(f"Erro em get_pending_delivery_review: {e}", exc_info=True)
        return jsonify({'error': 'Erro interno do servidor.'}), 500
    finally:
        if conn:
            conn.close()

@orders_bp.route('/pending-restaurant-review', methods=['GET', 'OPTIONS'])
def get_pending_restaurant_review():
    """Pedidos entregues em que o RESTAURANTE ainda não avaliou o cliente.

    O app do restaurante chamava /pending-client-review (exclusivo de cliente,
    dava 403), então nunca aparecia nada pra avaliar. Aqui o restaurante vê seus
    pedidos entregues e avalia cliente + entregador (o card mostra os dois forms).
    'Pendente' = ainda não existe review do restaurante sobre o cliente
    (client_reviews.reviewer_type='restaurant')."""
    logger.info("=== INÍCIO get_pending_restaurant_review ===")
    conn = None
    try:
        user_id, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
        if error:
            return error
        if user_type != 'restaurant':
            return jsonify({'error': 'Acesso negado. Apenas para restaurantes.'}), 403

        conn = get_db_connection()
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("SELECT id FROM restaurant_profiles WHERE user_id = %s", (user_id,))
            rp = cur.fetchone()
            if not rp:
                return jsonify({'error': 'Perfil de restaurante não encontrado.'}), 404
            restaurant_id = rp['id']

            sql_query = """
                SELECT o.id, o.client_id,
                       (cp.first_name || ' ' || cp.last_name) as client_name,
                       o.delivery_id as deliveryman_id,
                       (dp.first_name || ' ' || dp.last_name) as deliveryman_name,
                       o.updated_at as completed_at, o.total_amount
                FROM orders o
                JOIN client_profiles cp ON o.client_id = cp.id
                LEFT JOIN delivery_profiles dp ON o.delivery_id = dp.id
                WHERE o.restaurant_id = %s AND o.status = 'delivered'
                  AND (
                        NOT EXISTS (
                          SELECT 1 FROM client_reviews cr
                          WHERE cr.order_id = o.id AND cr.reviewer_type = 'restaurant'
                        )
                        -- O parceiro avalia o CLIENTE e o ENTREGADOR. Antes só
                        -- olhávamos o cliente: avaliado o cliente, o pedido
                        -- sumia da lista e o entregador ficava sem avaliação.
                        OR (
                          o.delivery_id IS NOT NULL AND NOT EXISTS (
                            SELECT 1 FROM delivery_reviews dr
                            WHERE dr.order_id = o.id AND dr.reviewer_type = 'restaurant'
                          )
                        )
                      )
                ORDER BY o.updated_at DESC;
            """
            cur.execute(sql_query, (restaurant_id,))
            orders_to_review = [dict(row) for row in cur.fetchall()]
            return jsonify(orders_to_review), 200

    except Exception as e:
        logger.error(f"Erro em get_pending_restaurant_review: {e}", exc_info=True)
        return jsonify({'error': 'Erro interno do servidor.'}), 500
    finally:
        if conn:
            conn.close()

def _avisar_dono_da_oferta(cur, order_id, courier_user_id, segundos):
    """Toca no celular de quem ACABOU de receber a oferta.

    ⚠️ ISTO FALTAVA, E ERA O MAIOR BURACO DO DESPACHO (achado em 17/09/2026).

    O motor atribuía a oferta em silêncio. O único push que existia saía no
    handler de `ready`, ANTES de haver oferta, e ia pra todos os aptos: seis
    celulares tocavam pra uma vaga que o sétimo ganhava por nota. Pior, do
    SEGUNDO entregador em diante ninguém era avisado de nada — quem recebia a
    oferta repassada só descobria se abrisse o app por acaso, e os 60 s
    queimavam sozinhos com o cliente esperando.

    Avisando aqui, no exato ponto em que a oferta nasce, TODA oferta passa a ser
    audível — a primeira e as repassadas — e o aviso vai só pra quem consegue
    aceitar. A pergunta "quem eu acordo?" passa a ter a mesma resposta que
    "quem pode pegar?", o que antes eram duas respostas diferentes.

    ⚠️ Nunca propaga exceção. Push é o aviso; a oferta em si já está gravada.
    Deixar o FCM derrubar o tick seria trocar um aviso perdido por um pedido
    que não anda.

    ⚠️ `offer_courier_id` guarda o delivery_profiles.USER_ID, não o `id` do
    perfil. Buscar pela coluna errada devolve None sem erro nenhum.
    """
    try:
        cur.execute(
            "SELECT fcm_token FROM delivery_profiles WHERE user_id = %s",
            (courier_user_id,))
        row = cur.fetchone()
        token = row['fcm_token'] if row else None
        if not token:
            return
        # ⚠️ MIGALHA ANTES DO PUSH — e ela tem que ser ANTES (26/09/2026).
        #
        # `_notify` é síncrono e vai à rede. Numa rodada que TRAVA, nada que
        # venha depois chega ao log, e o cronômetro do tick também não fecha:
        # ambos só escrevem no fim. Esta linha é a única coisa que sobrevive a
        # um congelamento — se ela for a última do log antes do WORKER TIMEOUT,
        # o culpado é o FCM, e aí não é mais palpite.
        #
        # Não é barulhenta: só sai quando uma oferta NASCE, não a cada tick.
        logger.info("[DESPACHO] enviando push da oferta (pedido %s)", order_id)
        _notify(token, "Corrida pra você! 🛵",
                f"Você tem {int(segundos)}s para aceitar. Toque para ver.",
                {"order_id": str(order_id), "status": "ready",
                 # o worker do entregador espera exatamente esta chave
                 "type": "new_delivery"},
                # MESMA `tag` dos reforços (ver reforco_de_oferta.py): o aviso
                # inicial e os 12 toques da série são UMA notificação que se
                # atualiza, não 13 empilhadas.
                urgente=True, destino='entregador',
                tag=f"oferta_{order_id}")
    except Exception:
        logger.warning("Aviso da oferta falhou (pedido %s)", order_id, exc_info=True)


def _run_dispatch_tick(cur, settings):
    """Motor de atribuição. Para cada pedido
    SEM entregador e SEM oferta ativa: se a oferta anterior expirou, marca quem
    'passou'; então oferta ao entregador ELEGÍVEL mais próximo (aprovado,
    disponível, cadastro completo, fora de cooldown, dentro do raio do veículo
    DELE), com timeout. Só roda quando dispatch_assign_enabled = 1.

    Concorrência: FOR UPDATE SKIP LOCKED — polls simultâneos não brigam pelo
    mesmo pedido. O chamador faz commit depois."""
    try:
        offer_seconds = int(settings.get("dispatch_offer_seconds") or 30)
    except (TypeError, ValueError):
        offer_seconds = 30

    def _f(key, default=0.0):
        try:
            v = float(settings.get(key) or 0)
        except (TypeError, ValueError):
            v = 0.0
        return v
    r_global = _f("platform_max_delivery_radius", 15) or 15.0
    r_bike  = _f("delivery_radius_bike_km")  or r_global
    r_moto  = _f("delivery_radius_moto_km")  or r_global
    r_carro = _f("delivery_radius_carro_km") or r_global
    r_util  = _f("delivery_radius_utilitario_km") or r_global

    # Capacidade de carga por veículo (kg). O motor PRECISA respeitar isso:
    # se ele ofertar 60 kg a quem está de bicicleta, o filtro de carga em
    # get_available_orders esconde o pedido do próprio destinatário — a oferta
    # queima o prazo inteiro sem ninguém sequer ver, e o pedido fica em limbo.
    from ..utils.carga import capacidades as _capacidades, alcance_km as _alcance_km
    _caps = _capacidades(settings)
    c_bike, c_moto, c_carro = _caps['bike'], _caps['moto'], _caps['carro']
    c_util = _caps['utilitario']

    # ALCANCE por veículo (loja → cliente). Tem que estar AQUI e no gate de
    # get_available_orders, pelo mesmo motivo que a capacidade: se o motor
    # ofertar uma entrega de 12 km a quem está de bicicleta, o gate da lista
    # esconde o pedido do próprio destinatário e a oferta queima o prazo
    # inteiro sem ninguém ver. Meia-trava é pior que trava nenhuma, porque
    # produz pedido em limbo em vez de erro visível.
    # 0 = sem limite (é o padrão de moto, carro e utilitário).
    _alc = _alcance_km(settings)
    a_bike, a_moto = _alc['bike'], _alc['moto']
    a_carro, a_util = _alc['carro'], _alc['utilitario']

    # Pesos da nota composta (admin). Se todos vierem 0, cai em "só distância"
    # — assim uma configuração zerada por engano não trava o dispatch.
    w_dist   = _f("dispatch_weight_distance")
    w_idle   = _f("dispatch_weight_idle")
    w_rating = _f("dispatch_weight_rating")
    w_balance = _f("dispatch_weight_balance")
    if (w_dist + w_idle + w_rating + w_balance) <= 0:
        w_dist, w_idle, w_rating, w_balance = 1.0, 0.0, 0.0, 0.0
    # Divisores da normalização — nunca zero (evita divisão por zero no SQL).
    idle_target  = _f("dispatch_idle_target_minutes") or 60.0
    daily_target = _f("dispatch_daily_target") or 10.0
    default_rating = _f("dispatch_default_rating") or 4.0

    # OFERTA ANTECIPADA: a condicao de "pode ofertar" mora em utils/oferta.py,
    # porque ela existe em QUATRO consultas. Mudar so aqui faria o entregador
    # receber push de uma corrida que nao aparece na lista nem na contagem dele.
    from ..utils.oferta import sql_status_ofertavel
    _ofer_sql, _ofer_par = sql_status_ofertavel("o", _f("oferta_antecipada_min"))
    cur.execute(
        f"""
        SELECT o.id, o.offer_courier_id, o.offer_expires_at, o.offer_passed_ids,
               COALESCE(o.peso_total_kg, 0) AS peso_total_kg,
               COALESCE(o.delivery_distance_km, 0) AS dist_entrega_km,
               rp.latitude AS r_lat, rp.longitude AS r_lng
          FROM orders o
          JOIN restaurant_profiles rp ON rp.id = o.restaurant_id
         WHERE o.delivery_id IS NULL
           AND {_ofer_sql}
           -- ENTREGA PRÓPRIA não entra no despacho: a loja entrega com gente
           -- dela. Sem isto o motor ofertava o pedido a entregador Inksa, que
           -- ia até o balcão buscar algo que não é dele. NULL = 'platform'.
           AND COALESCE(rp.delivery_type, 'platform') <> 'own'
           -- RETIRADA NO LOCAL, pelo mesmo motivo: quem busca é o cliente. O
           -- motor de despacho é o SEGUNDO lugar que oferece pedido a
           -- entregador (o outro é /orders/available); regra que entra só num
           -- dos dois vira buraco pelo outro.
           AND COALESCE(o.is_pickup, false) = false
           AND rp.latitude IS NOT NULL AND rp.longitude IS NOT NULL
           AND (o.offer_courier_id IS NULL OR o.offer_expires_at <= NOW())
         ORDER BY o.created_at ASC
         LIMIT 20
         FOR UPDATE OF o SKIP LOCKED
        """,
        _ofer_par,
    )
    pending = cur.fetchall()
    for od in pending:
        passed = list(od['offer_passed_ids'] or [])
        # oferta expirou sem aceitar -> quem tinha a oferta "passou"
        _passou_agora = False
        if od['offer_courier_id'] and od['offer_courier_id'] not in passed:
            passed.append(od['offer_courier_id'])
            _passou_agora = True
        # Quem acabou de deixar vencer. Vai para a lista PERMANENTE abaixo, que
        # nao zera — e por isso consegue lembrar, na hora do aceite, que o bonus
        # de escalada foi causado por ele mesmo.
        _quem_passou = od['offer_courier_id'] if _passou_agora else None

        # ESCOLHA DO ENTREGADOR — nota composta.
        # Os filtros do WHERE são DUROS (raio, cooldown, cadastro): quem não
        # passa neles não recebe oferta, ponto. A nota só ORDENA os elegíveis —
        # é isso que impede mandar alguém de 9 km só porque estava ocioso.
        # Cada fator é normalizado 0..1 (1 = melhor) e multiplicado pelo seu
        # peso, todos configuráveis no admin:
        #   proximidade  → cliente espera menos
        #   tempo parado → quem está há mais tempo sem entregar sobe
        #   nota         → qualidade do serviço (novato entra com a nota padrão)
        #   equilíbrio   → quem fez menos entregas hoje sobe (espalha a renda)
        cur.execute(
            """
            WITH elegiveis AS (
              SELECT dp.user_id,
                     earth_distance(
                       ll_to_earth(%s, %s),
                       ll_to_earth(COALESCE(dp.current_lat, dp.latitude), COALESCE(dp.current_lng, dp.longitude))
                     ) AS dist,
                     -- Raio por veículo. Lista os apelidos que o banco aceita:
                     -- 'motorcycle'/'car' são legado do CHECK e, sem eles, o
                     -- entregador caía no ELSE e rodava com o raio global sem
                     -- ninguém perceber.
                     (CASE
                        WHEN dp.vehicle_type IN ('bike','bicicleta')   THEN %s
                        WHEN dp.vehicle_type IN ('moto','motorcycle')  THEN %s
                        WHEN dp.vehicle_type IN ('carro','car')        THEN %s
                        WHEN dp.vehicle_type = 'utilitario'            THEN %s
                        ELSE %s END) * 1000.0 AS raio_m,
                     COALESCE((SELECT AVG(dr.rating)::numeric
                                 FROM delivery_reviews dr
                                WHERE dr.delivery_id = dp.id), %s) AS nota,
                     (SELECT COUNT(*)
                        FROM orders o2
                       WHERE o2.delivery_id = dp.id
                         AND o2.status = 'delivered'
                         AND (o2.updated_at AT TIME ZONE 'America/Sao_Paulo')::date
                             = (NOW() AT TIME ZONE 'America/Sao_Paulo')::date) AS entregas_hoje,
                     COALESCE((SELECT EXTRACT(EPOCH FROM (NOW() - MAX(o3.updated_at))) / 60.0
                                 FROM orders o3
                                WHERE o3.delivery_id = dp.id
                                  AND o3.status = 'delivered'), 100000) AS min_parado
                FROM delivery_profiles dp
               WHERE dp.approved = TRUE
                 AND COALESCE(dp.is_available, FALSE) = TRUE
                 AND (dp.dispatch_cooldown_until IS NULL OR dp.dispatch_cooldown_until < NOW())
                 AND COALESCE(dp.current_lat, dp.latitude) IS NOT NULL
                 AND COALESCE(dp.current_lng, dp.longitude) IS NOT NULL
                 AND NULLIF(TRIM(dp.first_name), '') IS NOT NULL
                 AND NULLIF(TRIM(dp.cpf), '') IS NOT NULL
                 AND NULLIF(TRIM(dp.vehicle_type), '') IS NOT NULL
                 AND (dp.vehicle_type NOT IN ('moto','carro')
                      OR (NULLIF(TRIM(dp.vehicle_plate),'') IS NOT NULL AND NULLIF(TRIM(dp.cnh),'') IS NOT NULL))
                 -- CARGA: o veículo tem que aguentar o peso do pedido.
                 -- Veículo fora da lista cai no ELSE 0 e só passa em pedido
                 -- sem peso — fail-closed, como no gate de get_available_orders.
                 -- ⚠️ Faltava 'utilitario' aqui: ele caía no ELSE 0, e
                 -- 0 >= 120 é falso — o único veículo capaz de levar a carga
                 -- era o único excluído do motor. O pedido ficava sem oferta,
                 -- em silêncio. Achado no primeiro teste real de 120 kg.
                 AND (CASE
                        WHEN dp.vehicle_type IN ('bike','bicicleta')   THEN %s
                        WHEN dp.vehicle_type IN ('moto','motorcycle')  THEN %s
                        WHEN dp.vehicle_type IN ('carro','car')        THEN %s
                        WHEN dp.vehicle_type = 'utilitario'            THEN %s
                        ELSE 0 END) >= %s
                 -- ALCANCE: o veículo tem que ir até onde a entrega vai.
                 -- Pergunta diferente da de cima (o que ele CARREGA) e do raio
                 -- (que mede entregador→loja): esta mede loja→cliente.
                 -- Teto 0 = sem limite. Distância 0/NULL passa (fail-open,
                 -- igual ao peso) — dado faltando não pode parar a operação.
                 AND (%s <= 0
                      OR (CASE
                            WHEN dp.vehicle_type IN ('bike','bicicleta')   THEN %s
                            WHEN dp.vehicle_type IN ('moto','motorcycle')  THEN %s
                            WHEN dp.vehicle_type IN ('carro','car')        THEN %s
                            WHEN dp.vehicle_type = 'utilitario'            THEN %s
                            ELSE 0 END) <= 0
                      OR (CASE
                            WHEN dp.vehicle_type IN ('bike','bicicleta')   THEN %s
                            WHEN dp.vehicle_type IN ('moto','motorcycle')  THEN %s
                            WHEN dp.vehicle_type IN ('carro','car')        THEN %s
                            WHEN dp.vehicle_type = 'utilitario'            THEN %s
                            ELSE 0 END) >= %s)
                 AND NOT (dp.user_id = ANY(%s::uuid[]))
                 -- Quem já está com uma entrega na rua sai dos candidatos.
                 -- Sem isso o motor oferecia pedido pra quem estava no meio de
                 -- outro: ou ele ignorava (e o pedido perdia 30s de oferta à
                 -- toa) ou aceitava, e o app não dava conta de mostrar as duas.
                 AND NOT EXISTS (
                       SELECT 1 FROM orders oa
                        WHERE oa.delivery_id = dp.id
                          AND oa.status IN ('accepted_by_delivery', 'delivering')
                     )
            )
            SELECT user_id, dist,
                   ( %s * (1 - LEAST(dist / NULLIF(raio_m, 0), 1))
                   + %s * LEAST(min_parado / %s, 1)
                   + %s * ((LEAST(GREATEST(nota, 1), 5) - 1) / 4.0)
                   + %s * (1 - LEAST(entregas_hoje::numeric / %s, 1))
                   ) AS nota_final
              FROM elegiveis
             WHERE dist <= raio_m
             ORDER BY nota_final DESC, dist ASC
             LIMIT 1
            """,
            (od['r_lat'], od['r_lng'],
             r_bike, r_moto, r_carro, r_util, r_global,
             default_rating,
             # capacidade por veículo + peso do pedido (filtro de carga)
             c_bike, c_moto, c_carro, c_util, od['peso_total_kg'],
             # alcance: distância da entrega, tetos (duas vezes: o teste de
             # "sem limite" e a comparação) e a distância de novo
             od['dist_entrega_km'],
             a_bike, a_moto, a_carro, a_util,
             a_bike, a_moto, a_carro, a_util, od['dist_entrega_km'],
             passed,
             w_dist, w_idle, idle_target, w_rating, w_balance, daily_target),
        )
        cand = cur.fetchone()
        if cand:
            cur.execute(
                """UPDATE orders
                      SET offer_courier_id = %s,
                          offer_expires_at = NOW() + make_interval(secs => %s),
                          offer_passed_ids = %s::uuid[],
                          -- Lista PERMANENTE de quem deixou vencer. Nao zera nunca:
                          -- e ela que nega o bonus a quem o causou.
                          offer_passed_ever_ids = CASE
                              WHEN %s::uuid IS NULL THEN offer_passed_ever_ids
                              WHEN %s::uuid = ANY(offer_passed_ever_ids)
                                   THEN offer_passed_ever_ids
                              ELSE array_append(offer_passed_ever_ids, %s::uuid)
                          END,
                          -- ⚠️ NAO zera junto com a lista acima: e exatamente
                          -- esse o ponto. Ver a migracao
                          -- add_offer_pass_count_to_orders.
                          offer_pass_count = offer_pass_count + %s
                    WHERE id = %s""",
                (cand['user_id'], offer_seconds, passed,
                 _quem_passou, _quem_passou, _quem_passou,
                 1 if _passou_agora else 0, od['id']),
            )
            # A oferta só serve se o dono souber que a tem. Ver a explicação
            # inteira em _avisar_dono_da_oferta.
            _avisar_dono_da_oferta(cur, od['id'], cand['user_id'], offer_seconds)
        else:
            # Ninguém elegível agora. Limpa a oferta; se a lista de "passou"
            # esgotou os disponíveis, zera pra tentar de novo (decliners seguem
            # protegidos pelo cooldown, então não voltam antes da hora).
            cur.execute(
                """UPDATE orders
                      SET offer_courier_id = NULL, offer_expires_at = NULL,
                          offer_passed_ids = '{}'::uuid[],
                          -- Lista PERMANENTE de quem deixou vencer. Nao zera nunca:
                          -- e ela que nega o bonus a quem o causou.
                          offer_passed_ever_ids = CASE
                              WHEN %s::uuid IS NULL THEN offer_passed_ever_ids
                              WHEN %s::uuid = ANY(offer_passed_ever_ids)
                                   THEN offer_passed_ever_ids
                              ELSE array_append(offer_passed_ever_ids, %s::uuid)
                          END,
                          -- A recusa que ACABOU de acontecer conta aqui tambem.
                          -- Este e o caminho da noite vazia: a oferta vence e
                          -- nao ha segundo candidato. Sem esta linha, o unico
                          -- entregador da praca poderia recusar a noite toda
                          -- sem o pedido valer um centavo a mais.
                          offer_pass_count = offer_pass_count + %s
                    WHERE id = %s""",
                (_quem_passou, _quem_passou, _quem_passou,
                 1 if _passou_agora else 0, od['id']),
            )


@orders_bp.route('/available', methods=['GET'])
def get_available_orders():
    """Retorna pedidos disponíveis para o entregador:
       - status 'ready' e delivery_id IS NULL
       - status 'accepted_by_delivery' e delivery_id IS NULL
    """
    logger.info("=== INÍCIO get_available_orders ===")
    conn = None
    try:
        user_id, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
        if error:
            logger.error(f"Erro de autenticação: {error}")
            return error

        if user_type != 'delivery':
            logger.warning(f"Acesso negado para user_type: {user_type}")
            return jsonify({'error': 'Acesso negado. Apenas para entregadores.'}), 403

        conn = get_db_connection()
        if not conn:
            logger.error("Falha ao conectar ao banco de dados")
            return jsonify({'error': 'Erro de conexão com banco de dados'}), 500

        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            # Localização do entregador: usa o GPS ao vivo (current_lat/lng) e,
            # se não tiver, o endereço cadastrado (latitude/longitude).
            cur.execute(
                "SELECT first_name, phone, cpf, vehicle_type, vehicle_plate, cnh, "
                "COALESCE(approved, FALSE) AS approved, "
                "latitude AS addr_lat, longitude AS addr_lng, "
                "COALESCE(current_lat, latitude) AS lat, "
                "COALESCE(current_lng, longitude) AS lng, "
                "COALESCE(is_available, FALSE) AS is_available "
                "FROM delivery_profiles WHERE user_id = %s", (user_id,))
            _dp = cur.fetchone()

            # Entregador OFFLINE não recebe pedido nenhum. Sem isto, o app
            # continuava listando (e alarmando) pedidos com o entregador ON/OFF
            # em OFF — ele via/aceitava entrega estando indisponível.
            if not _dp or not _dp['is_available']:
                logger.info("Entregador OFFLINE (is_available=false) — retornando lista vazia")
                return jsonify([]), 200

            # Entregador PENDENTE de aprovação do admin não recebe pedido (igual
            # restaurante não-aprovado some do cliente). O app mostra o aviso.
            if not _dp['approved']:
                logger.info("Entregador não aprovado pelo admin — retornando lista vazia")
                return jsonify([]), 200

            # GATE de cadastro completo NO BACKEND (autoritativo). O app já esconde
            # o botão de ficar online, mas o backend não validava nada — então um
            # entregador incompleto (ou com is_available antigo) ainda recebia
            # pedidos. Pior: SEM COORDENADAS o filtro de raio caía no fail-open e
            # ele via pedidos de QUALQUER cidade. Aqui é a trava de verdade.
            _missing = []
            if not (_dp['first_name'] or '').strip():   _missing.append('nome')
            if not (_dp['phone'] or '').strip():        _missing.append('telefone')
            if not (_dp['cpf'] or '').strip():          _missing.append('cpf')
            if not (_dp['vehicle_type'] or '').strip(): _missing.append('veículo')
            # Sem endereço geocodificado não há como filtrar por raio → bloqueia.
            if _dp['addr_lat'] is None or _dp['addr_lng'] is None:
                _missing.append('endereço')
            # Veículo motorizado exige placa E CNH (carteira de motorista).
            if _dp['vehicle_type'] in ('moto', 'carro'):
                if not (_dp['vehicle_plate'] or '').strip():
                    _missing.append('placa')
                if not (_dp['cnh'] or '').strip():
                    _missing.append('CNH')
            if _missing:
                logger.info("Entregador com cadastro incompleto (%s) — lista vazia", ", ".join(_missing))
                return jsonify([]), 200

            drv_lat = _dp['lat'] if _dp else None
            drv_lng = _dp['lng'] if _dp else None

            from ..utils.platform_settings import get_settings
            _settings = get_settings()
            # Motor de ATRIBUIÇÃO (flag dispatch_assign_enabled). Ligado: roda o
            # tick (oferta ao mais próximo) e o entregador vê SÓ o pedido ofertado
            # a ele. Desligado (padrão): broadcast por raio, como antes.
            try:
                assign_on = int(_settings.get('dispatch_assign_enabled') or 0) == 1
            except (TypeError, ValueError):
                assign_on = False
            if assign_on:
                try:
                    _run_dispatch_tick(cur, _settings)
                    conn.commit()
                except Exception:
                    conn.rollback()
                    logger.exception("dispatch tick falhou — seguindo sem ofertar")

            # Filtro por RAIO (modo broadcast): entregador só vê pedidos cujo
            # RESTAURANTE está no raio dele. Fail-open sem coords. No modo
            # atribuição não é usado (a oferta já respeitou o raio).
            radius_clause = ""
            # params JA NASCE com o parametro da oferta antecipada, porque o
            # %s dela vem ANTES de raio/carga/alcance/oferta no SQL. Lista
            # vazia quando o recurso esta desligado.
            from ..utils.oferta import sql_status_ofertavel as _sql_ofertavel
            _ofer_sql, params = _sql_ofertavel(
                "o", _settings.get("oferta_antecipada_min"))
            if (not assign_on) and drv_lat is not None and drv_lng is not None:
                # Raio POR TIPO DE VEÍCULO: bike alcança menos que moto/carro.
                # Se o específico estiver 0/vazio (ou for 'outro'), usa o global.
                # Normaliza antes de olhar o mapa: o banco aceita 'motorcycle'
                # e 'car' (legado), e sem normalizar eles cairiam no raio global
                # silenciosamente — parecendo funcionar, com o raio errado.
                from ..utils.carga import normalizar_veiculo as _nv
                _radius_key = {
                    'bike':       'delivery_radius_bike_km',
                    'moto':       'delivery_radius_moto_km',
                    'carro':      'delivery_radius_carro_km',
                    'utilitario': 'delivery_radius_utilitario_km',
                }.get(_nv(_dp['vehicle_type']))
                radius_km = 0.0
                if _radius_key:
                    try:
                        radius_km = float(_settings.get(_radius_key) or 0)
                    except (TypeError, ValueError):
                        radius_km = 0.0
                if radius_km <= 0:
                    radius_km = float(_settings["platform_max_delivery_radius"])
                # FAIL-CLOSED (isolamento geográfico): o restaurante PRECISA ter
                # coordenadas e estar dentro do raio. Antes, restaurante sem
                # coords caía no fail-open e aparecia pra TODO entregador
                # (inclusive de outra cidade). Sem coords o pedido não é
                # despachável, então não aparece pra ninguém — é o correto.
                radius_clause = (
                    " AND rp.latitude IS NOT NULL AND rp.longitude IS NOT NULL "
                    "AND earth_distance(ll_to_earth(rp.latitude, rp.longitude), "
                    "ll_to_earth(%s, %s)) <= %s"
                )
                params += [float(drv_lat), float(drv_lng), radius_km * 1000.0]

            # A coluna da coleta precisa da posição do entregador, e os
            # parâmetros do SELECT vêm ANTES dos do WHERE — por isso o prepend
            # logo abaixo, e não um append como todo o resto daqui.
            #
            # Sem posição a coluna vira NULL literal, sem parâmetro nenhum:
            # entregador sem lat/lng é caso real (o app nem sempre manda) e a
            # oferta tem que continuar aparecendo, só que com o valor fixo.
            if drv_lat is not None and drv_lng is not None:
                _col_coleta = ("earth_distance(ll_to_earth(rp.latitude, rp.longitude), "
                               "ll_to_earth(%s, %s)) / 1000.0")
                params = [float(drv_lat), float(drv_lng)] + list(params)
            else:
                _col_coleta = "NULL"

            from ..utils.platform_settings import (
                calculate_courier_payout as _ccp_lista,
                get_settings as _gs_disp)
            # ⚠️ KeyError/TypeError e NADA ALEM DISSO. Um `except Exception`
            # aqui engoliria ate NameError e deixaria o fator preso em 1,4 para
            # sempre, ignorando o que o admin configurou — em silencio, que e
            # exatamente como os campos inertes deste sistema costumam nascer.
            try:
                _fator_rua = float(_gs_disp()["road_distance_factor"])
            except (KeyError, TypeError, ValueError):
                _fator_rua = 1.4

            # CARGA: o pedido só aparece pra quem tem veículo que aguenta.
            #
            # Sem isto, 60 kg de ração eram oferecidos igualmente ao entregador
            # de bicicleta — ele aceitava, ia até a loja e não levava, com o
            # cliente já cobrado. Vale nos dois modos (broadcast e atribuição).
            #
            # Pedido sem peso informado (NULL ou 0) passa: é o caso normal de
            # comida, e travar isso pararia a operação inteira por um dado que
            # o parceiro de restaurante não tem motivo pra preencher.
            from ..utils.carga import capacidades, normalizar_veiculo, alcance_km
            _chave_veic = normalizar_veiculo(_dp['vehicle_type'])
            if not _chave_veic:
                # Veículo irreconhecível: não dá pra afirmar que ele comporta
                # nada. Fail-closed, igual ao gate de coordenadas.
                logger.info("Veículo não reconhecido (%r) — lista vazia", _dp['vehicle_type'])
                return jsonify([]), 200
            _capacidade = capacidades(_settings)[_chave_veic]
            carga_clause = " AND COALESCE(o.peso_total_kg, 0) <= %s"
            params.append(float(_capacidade))

            # ALCANCE: o pedido só aparece pra quem entrega ATÉ AQUELA DISTÂNCIA.
            #
            # É outra pergunta que a de cima. A capacidade diz o que o veículo
            # CARREGA; esta diz até onde ele VAI. E é diferente do raio logo
            # acima, que mede entregador→loja (coleta) — aqui é loja→cliente.
            # Sem esta trava, nada impedia uma bicicleta parada na porta do
            # restaurante de aceitar uma entrega de 12 km: passava no peso,
            # passava no raio de coleta, e só encarecia o frete.
            #
            # Mesmo fail-open do peso: distância NULL ou 0 passa. Distância
            # faltando é buraco de dado, e recusar tudo por campo vazio pararia
            # a operação em vez de proteger alguém.
            _teto_km = alcance_km(_settings)[_chave_veic]
            alcance_clause = ""
            if _teto_km > 0:
                alcance_clause = (
                    " AND (COALESCE(o.delivery_distance_km, 0) <= 0"
                    "      OR o.delivery_distance_km <= %s)"
                )
                params.append(float(_teto_km))

            # No modo atribuição, o entregador vê SÓ o pedido ofertado a ele e
            # ainda dentro do prazo (o resto do WHERE segue igual).
            offer_clause = ""
            if assign_on:
                offer_clause = " AND o.offer_courier_id = %s AND o.offer_expires_at > NOW()"
                params.append(user_id)

            sql_query = f"""
                SELECT
                    o.id,
                    o.restaurant_id,
                    COALESCE(rp.restaurant_name, 'Restaurante') AS restaurant_name,
                    CONCAT_WS(', ',
                        rp.address_street,
                        rp.address_number,
                        rp.address_neighborhood,
                        rp.address_city,
                        rp.address_state
                    ) AS restaurant_address,
                    o.delivery_address,
                    COALESCE(o.total_amount, 0) AS total_amount,
                    COALESCE(o.total_amount_items, 0) AS total_amount_items,
                    COALESCE(o.delivery_fee, 0) AS delivery_fee,
                    COALESCE(o.valor_repassado_entregador, 0) AS valor_repassado_entregador,
                    -- QUANTO ELE VAI RODAR ATE A LOJA, e quantos ja recusaram.
                    -- Os dois entram no valor que a oferta mostra: sem isso a
                    -- escalada existiria no pagamento e seria INVISIVEL na
                    -- tela, e o entregador recusaria pelo mesmo numero de
                    -- antes. Ver _estimar_ganho_da_oferta logo abaixo.
                    {_col_coleta} AS km_coleta_reta,
                    COALESCE(o.offer_pass_count, 0) AS recusas,
                    -- Quem ja deixou a oferta DESTE pedido vencer. Sem %s de
                    -- proposito (ver comentario no bloco do ganho estimado).
                    COALESCE(o.offer_passed_ever_ids, ARRAY[]::uuid[]) AS passou_ever,
                    o.items,
                    o.status,
                    o.created_at,
                    o.offer_expires_at,
                    -- Marca de item para maiores: a tela do entregador mostra a
                    -- instrução de conferir documento. Ver utils/idade.py.
                    COALESCE(o.age_restricted, false) AS age_restricted
                FROM orders o
                LEFT JOIN restaurant_profiles rp ON o.restaurant_id = rp.id
                WHERE
                    {_ofer_sql}
                    AND o.delivery_id IS NULL
                    -- Pedido de loja com ENTREGA PRÓPRIA nunca aparece pro
                    -- entregador Inksa. Mesma trava do motor de despacho.
                    AND COALESCE(rp.delivery_type, 'platform') <> 'own'
                    -- RETIRADA NO LOCAL também não: quem busca é o cliente. Sem
                    -- isto o entregador veria um pedido com frete zero e sem
                    -- endereço, aceitaria, iria até a loja e não teria o que
                    -- fazer — e o cliente chegaria para buscar um pedido que já
                    -- teria saído.
                    AND COALESCE(o.is_pickup, false) = false
                    {radius_clause}{carga_clause}{alcance_clause}{offer_clause}
                ORDER BY o.created_at ASC;
            """
            cur.execute(sql_query, params)
            rows = cur.fetchall()

            available_orders = []
            for row in rows:
                order_dict = dict(row)

                if isinstance(order_dict.get('delivery_address'), str):
                    try:
                        order_dict['delivery_address'] = json.loads(order_dict['delivery_address'])
                    except (json.JSONDecodeError, TypeError):
                        pass

                if order_dict.get('created_at'):
                    order_dict['created_at'] = order_dict['created_at'].isoformat()
                if order_dict.get('offer_expires_at'):
                    order_dict['offer_expires_at'] = order_dict['offer_expires_at'].isoformat()
                if order_dict.get('id'):
                    order_dict['id'] = str(order_dict['id'])
                if order_dict.get('restaurant_id'):
                    order_dict['restaurant_id'] = str(order_dict['restaurant_id'])
                if order_dict.get('total_amount') is not None:
                    order_dict['total_amount'] = float(order_dict['total_amount'])
                if order_dict.get('total_amount_items') is not None:
                    order_dict['total_amount_items'] = float(order_dict['total_amount_items'])
                if order_dict.get('delivery_fee') is not None:
                    order_dict['delivery_fee'] = float(order_dict['delivery_fee'])
                if order_dict.get('valor_repassado_entregador') is not None:
                    order_dict['valor_repassado_entregador'] = float(order_dict['valor_repassado_entregador'])

                # ⚠️ O VALOR DA OFERTA É POR ENTREGADOR, não do pedido.
                #
                # `valor_repassado_entregador` foi gravado na criação, quando
                # ninguém sabia quem ia pegar: ele embute a coleta FIXA e
                # nenhuma escalada. Mostrar esse número aqui faria a escalada
                # existir no pagamento e ser invisível na tela — o entregador
                # recusaria pelo mesmo valor de antes e a corrida morreria do
                # mesmo jeito, agora com a plataforma pagando mais por nada.
                #
                # Então o que vai pra tela é recalculado para ESTE entregador,
                # com a distância dele até a loja e quantos já recusaram. É o
                # mesmo cálculo que roda no aceite, com a mesma função: se os
                # dois discordassem, a tela viraria promessa falsa.
                try:
                    _km_c = order_dict.pop('km_coleta_reta', None)
                    _rec = int(order_dict.pop('recusas', 0) or 0)

                    # 🔒 A TRAVA: quem deixou esta oferta vencer nao leva o
                    # bonus que a propria espera criou.
                    #
                    # Sem isto, ignorar a oferta pagava: o motor zera
                    # `offer_passed_ids` quando esgota os elegiveis (senao o
                    # pedido morreria), entao o mesmo entregador volta a receber
                    # a oferta — e como `offer_pass_count` NAO zera, voltava
                    # mais cara. Com um unico entregador na praca, bastava nao
                    # apertar nada por 60s para a corrida valer R$ 1,50 a mais,
                    # ate o teto. Esperar rendia R$ 90/h; rodar rende ~R$ 30/h.
                    #
                    # Ele CONTINUA recebendo a oferta — so nao recebe o bonus.
                    # Barra-lo seria matar a corrida nas noites de um entregador
                    # so, que e exatamente o que a escalada existe para evitar.
                    #
                    # Comparacao por str: a coluna e uuid[] e psycopg2 pode
                    # devolver UUID ou str conforme o adaptador registrado.
                    _ever = order_dict.pop('passou_ever', None) or []
                    if str(user_id) in [str(x) for x in _ever]:
                        _rec = 0
                    _km_rua = None
                    if _km_c is not None and float(_km_c) >= 0:
                        _km_rua = round(float(_km_c) * _fator_rua, 2)
                    _ganho = float(_ccp_lista(
                        order_dict.get('delivery_distance_km'),
                        delivery_fee=float(order_dict.get('delivery_fee') or 0),
                        pickup_km=_km_rua,
                        recusas=_rec))
                    order_dict['ganho_estimado'] = round(_ganho, 2)
                    order_dict['km_ate_a_loja'] = _km_rua
                    order_dict['oferta_reforcada'] = _rec > 0
                except Exception as _e_ganho:
                    # Nunca derruba a lista por causa do valor: sem a estimativa
                    # o app cai no campo antigo, que continua sendo enviado.
                    logger.warning("Falha ao estimar o ganho da oferta: %s", _e_ganho)
                    order_dict.pop('km_coleta_reta', None)
                    order_dict.pop('recusas', None)
                    # ⚠️ TEM que sair aqui tambem. Estas chaves sao internas do
                    # calculo e nao podem chegar ao jsonify — e `passou_ever` e
                    # uuid[], que psycopg2 entrega como objetos UUID: sobrando
                    # no dict, o jsonify estoura com "Object of type UUID is
                    # not JSON serializable" e derruba a LISTA INTEIRA de
                    # pedidos do entregador. Um try que existe para "nunca
                    # derrubar a lista" nao pode ser o que a derruba.
                    order_dict.pop('passou_ever', None)

                # PORTE do pedido: quantas unidades o entregador vai carregar.
                # Hoje ele aceita às cegas e só descobre o tamanho na porta da
                # loja — numa compra de mercado isso é viagem perdida. O cálculo
                # é aqui porque `items` vem em 3 formatos diferentes (lista,
                # string JSON e {items:[...]}), e o app não deve lidar com isso.
                order_dict['items_count'] = _contar_unidades(order_dict.get('items'))

                available_orders.append(order_dict)

            logger.info(f"✅ Processados {len(available_orders)} pedidos disponíveis com sucesso")
            return jsonify(available_orders), 200

    except Exception as e:
        logger.error(f"❌ Erro crítico em get_available_orders: {e}", exc_info=True)
        return jsonify({'error': 'Erro interno do servidor ao buscar entregas disponíveis.'}), 500
    finally:
        if conn:
            conn.close()
            logger.info("Conexão com banco fechada em get_available_orders")

@orders_bp.route('/<uuid:order_id>/decline', methods=['POST'])
def decline_order_by_delivery(order_id):
    """Entregador RECUSA a oferta (motor de atribuição): entra em cooldown (fica
    N min sem receber ofertas) e o pedido passa pro próximo mais próximo."""
    conn = None
    try:
        user_id, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
        if error:
            return error
        if user_type != 'delivery':
            return jsonify({'error': 'Apenas entregadores podem recusar ofertas'}), 403

        from ..utils.platform_settings import get_settings as _gs_dec
        try:
            cooldown_min = int(_gs_dec().get('dispatch_decline_cooldown_min') or 15)
        except (TypeError, ValueError):
            cooldown_min = 15

        conn = get_db_connection()
        if not conn:
            return jsonify({'error': 'Erro de conexão com banco de dados'}), 500
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            # Penalidade: cooldown no entregador (não recebe ofertas por N min).
            cur.execute(
                "UPDATE delivery_profiles SET dispatch_cooldown_until = NOW() + make_interval(mins => %s) "
                "WHERE user_id = %s",
                (cooldown_min, user_id),
            )
            # Tira a oferta deste pedido (só se era dele) e marca que ele passou —
            # o próximo tick oferta ao próximo mais próximo.
            cur.execute(
                """UPDATE orders
                      SET offer_courier_id = NULL, offer_expires_at = NULL,
                          offer_passed_ids = array_append(offer_passed_ids, %s::uuid),
                          -- Mesma regra do vencimento: quem recusa nao leva o
                          -- bonus que a propria recusa criou.
                          offer_passed_ever_ids = CASE
                              WHEN %s::uuid = ANY(offer_passed_ever_ids)
                                   THEN offer_passed_ever_ids
                              ELSE array_append(offer_passed_ever_ids, %s::uuid)
                          END,
                          offer_pass_count = offer_pass_count + 1
                    WHERE id = %s AND offer_courier_id = %s::uuid""",
                (user_id, user_id, user_id, str(order_id), user_id),
            )
            conn.commit()
        return jsonify({
            'status': 'success',
            'message': f'Oferta recusada. Você ficará {cooldown_min} min sem novas ofertas.',
        }), 200
    except Exception:
        if conn:
            conn.rollback()
        logger.exception("decline_order_by_delivery falhou")
        return jsonify({'error': 'Erro ao recusar a oferta'}), 500
    finally:
        if conn:
            conn.close()


@orders_bp.route('/<uuid:order_id>/accept', methods=['POST'])
def accept_order_by_delivery(order_id):
    """Entregador aceita pedido disponível (ready ou accepted_by_delivery)"""
    logger.info(f"=== INÍCIO accept_order_by_delivery para {order_id} ===")
    conn = None
    try:
        user_id, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
        if error:
            logger.error(f"Erro de autenticação: {error}")
            return error

        if user_type != 'delivery':
            logger.warning(f"Acesso negado para user_type: {user_type}")
            return jsonify({'error': 'Apenas entregadores podem aceitar pedidos'}), 403

        conn = get_db_connection()
        if not conn:
            logger.error("Falha ao conectar ao banco de dados")
            return jsonify({'error': 'Erro de conexão com banco de dados'}), 500

        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(
                "SELECT id, COALESCE(approved, FALSE) AS approved "
                "  FROM delivery_profiles WHERE user_id = %s", (user_id,))
            delivery_profile = cur.fetchone()
            if not delivery_profile:
                logger.error(f"Perfil de entregador não encontrado para user_id={user_id}")
                return jsonify({'error': 'Perfil de entregador não encontrado'}), 404

            # TRAVA FINAL DA APROVAÇÃO — mesma razão da trava de entrega própria
            # logo abaixo, e com a mesma cicatriz: a listagem e o push já barram
            # quem não foi aprovado (get_available_orders e carga.tokens_para_avisar),
            # mas um app com LISTA VELHA EM CACHE ainda conseguia aceitar.
            #
            # O caso real não é o entregador novo — é o que foi aprovado,
            # trabalhou, teve a aprovação revogada pelo admin e continua com a
            # tela carregada. Sem isto, ele pega comida e dinheiro de cliente
            # depois de a plataforma ter decidido que ele não deveria.
            #
            # Regra que existe num lugar e falta no outro vira buraco pelo outro.
            if not delivery_profile['approved']:
                logger.warning("Entregador %s nao aprovado tentou aceitar %s", user_id, order_id)
                return jsonify({
                    'error': 'Seu cadastro ainda não foi aprovado. '
                             'Assim que for, as entregas aparecem aqui.'
                }), 403

            delivery_profile_id = delivery_profile['id']

            # UMA ENTREGA POR VEZ. Nada impedia aceitar um segundo pedido, mas o
            # app do entregador só sabe mostrar UMA entrega ativa: o segundo
            # ficava sem rota e sem botão de confirmar, invisível na prática.
            # Entrega em sequência (2 pedidos numa viagem) é um recurso à parte,
            # que precisa de fila de paradas no app e de regra de pagamento pro
            # segundo — enquanto não existe, a trava fica aqui.
            cur.execute(
                """SELECT id FROM orders
                    WHERE delivery_id = %s
                      AND status IN ('accepted_by_delivery', 'delivering')
                    LIMIT 1""",
                (delivery_profile_id,),
            )
            if cur.fetchone():
                logger.info(f"Entregador {delivery_profile_id} já tem entrega ativa — recusando {order_id}")
                return jsonify({
                    'error': 'Você já tem uma entrega em andamento. '
                             'Conclua ela antes de aceitar outra.'
                }), 409

            cur.execute("""
                SELECT o.id, o.status, o.delivery_id,
                       COALESCE(rp.delivery_type, 'platform') AS delivery_type
                FROM orders o
                LEFT JOIN restaurant_profiles rp ON rp.id = o.restaurant_id
                WHERE o.id = %s
            """, (str(order_id),))
            order = cur.fetchone()
            if not order:
                logger.error(f"Pedido {order_id} não encontrado")
                return jsonify({'error': 'Pedido não encontrado'}), 404

            # Trava final da entrega própria. O despacho e a listagem já
            # excluem esses pedidos, mas um app com lista velha em cache ainda
            # conseguiria aceitar — e aí o pedido ficaria preso a um entregador
            # Inksa que a loja não vai usar.
            if order['delivery_type'] == 'own':
                logger.warning(f"Pedido {order_id} é de loja com entrega própria — recusando aceite")
                return jsonify({
                    'error': 'Este pedido é de uma loja que faz a própria entrega.'
                }), 409

            if order['status'] not in ['ready', 'accepted_by_delivery']:
                logger.warning(f"Pedido {order_id} não está disponível. Status: {order['status']}")
                return jsonify({'error': f'Pedido não está disponível. Status: {order["status"]}'}), 400

            if order['delivery_id'] is not None:
                logger.warning(f"Pedido {order_id} já aceito por outro entregador")
                return jsonify({'error': 'Pedido já foi aceito por outro entregador'}), 409

            # UPDATE atomico: a condicao "delivery_id IS NULL" no proprio WHERE
            # e quem garante a exclusividade, nao a checagem acima (que so evita
            # uma query desnecessaria) -- se dois entregadores chegarem aqui ao
            # mesmo tempo, so um UPDATE afeta uma linha; o outro recebe 0 linhas
            # e 409, em vez de os dois sobrescreverem o delivery_id silenciosamente.
            # No MODO ATRIBUIÇÃO, só aceita quem tem a oferta ativa (fim do
            # "primeiro no botão leva"). Em broadcast, condição extra vazia.
            from ..utils.platform_settings import get_settings as _gs_accept
            try:
                _assign_accept = int(_gs_accept().get('dispatch_assign_enabled') or 0) == 1
            except (TypeError, ValueError):
                _assign_accept = False
            _offer_cond = ""
            _offer_params = []
            if _assign_accept:
                _offer_cond = " AND offer_courier_id = %s::uuid AND offer_expires_at > NOW()"
                _offer_params = [user_id]
            cur.execute(f"""
                UPDATE orders
                SET delivery_id = %s,
                    -- ⚠️ OFERTA ANTECIPADA: aceitar um pedido que ainda esta
                    -- em "preparando" NAO pode mexer no status. A maquina de
                    -- estados so vai de 'preparing' pra 'ready', e de
                    -- 'accepted_by_delivery' so da pra ir a 'delivering' -- se
                    -- o aceite empurrasse o status aqui, A LOJA NUNCA MAIS
                    -- conseguiria marcar Pronto. Quem guarda a atribuicao e
                    -- `delivery_id`, nao `status`; os dois sao independentes
                    -- de proposito.
                    status = CASE WHEN status = 'preparing' THEN status
                                  ELSE 'accepted_by_delivery' END,
                    offer_courier_id = NULL,
                    offer_expires_at = NULL,
                    updated_at = NOW()
                WHERE id = %s
                  AND delivery_id IS NULL
                  AND status IN ('ready', 'accepted_by_delivery', 'preparing')
                  {_offer_cond}
                RETURNING *
            """, (delivery_profile_id, str(order_id), *_offer_params))

            updated_row = cur.fetchone()
            if not updated_row:
                conn.rollback()
                logger.warning(f"Pedido {order_id} perdeu a corrida de aceite (já atribuído a outro entregador)")
                return jsonify({'error': 'Pedido já foi aceito por outro entregador'}), 409

            updated_order = dict(updated_row)

            # ⚠️ É AQUI QUE A COLETA GANHA UM NÚMERO DE VERDADE.
            #
            # O repasse é calculado na CRIAÇÃO do pedido, quando ainda não
            # existe entregador — logo, não existe "de onde ele saiu". Até
            # 21/12/2026 a coleta era um valor fixo justamente por isso, e
            # pagava igual a quem estava na porta da loja e a quem atravessava
            # a cidade. O entregador faz essa conta antes de aceitar: na
            # corrida da Me Mimei de 18/12, quem estava na loja ganhava R$ 2,17
            # por km rodado e quem estava 6 km antes ganhava R$ 0,94 pelo mesmo
            # dinheiro. Por isso entrava gente online e a corrida morria.
            #
            # No aceite a informação finalmente existe: sabemos quem aceitou e
            # de onde. Então o valor é refeito aqui, DENTRO DA MESMA TRANSAÇÃO
            # do aceite — se o recálculo falhar, o aceite inteiro volta atrás,
            # em vez de o entregador sair para a rua achando que vai receber um
            # valor que ninguém gravou.
            #
            # Mesma fórmula do motor de despacho (earth_distance sobre
            # current_lat, com queda para latitude), senão o número que decide
            # o pagamento discordaria do número que escolheu o entregador.
            try:
                from ..utils.platform_settings import (
                    calculate_courier_payout as _ccp,
                    get_settings as _gs_coleta)
                cur.execute("""
                    SELECT earth_distance(
                               ll_to_earth(rp.latitude, rp.longitude),
                               ll_to_earth(COALESCE(dp.current_lat, dp.latitude),
                                           COALESCE(dp.current_lng, dp.longitude))
                           ) / 1000.0 AS km_reta
                      FROM orders o
                      JOIN restaurant_profiles rp ON rp.id = o.restaurant_id
                      JOIN delivery_profiles   dp ON dp.id = %s
                     WHERE o.id = %s
                       AND rp.latitude  IS NOT NULL AND rp.longitude IS NOT NULL
                       AND COALESCE(dp.current_lat, dp.latitude)  IS NOT NULL
                       AND COALESCE(dp.current_lng, dp.longitude) IS NOT NULL
                """, (delivery_profile_id, str(order_id)))
                _row_km = cur.fetchone()
                _km_reta = float(_row_km['km_reta']) if _row_km and _row_km['km_reta'] is not None else None

                # Sem posição não há coleta variável: cai no valor fixo, que é
                # o comportamento de antes. Entregador sem lat/lng é caso REAL
                # e frequente aqui — o app às vezes não manda — e isso não pode
                # travar um aceite nem inventar distância.
                _km_coleta = None
                if _km_reta is not None and _km_reta >= 0:
                    try:
                        _fator = float(_gs_coleta()["road_distance_factor"])
                    except (KeyError, TypeError, ValueError):
                        _fator = 1.4
                    _km_coleta = round(_km_reta * _fator, 2)

                # 🔒 Mesma trava da lista, no lugar onde o dinheiro e
                # gravado. As duas TEM que concordar: se a tela promete um
                # valor e o aceite paga outro, vira promessa falsa.
                #
                # ⚠️ `delivery_profile_id` e `delivery_profiles.id`, e a lista
                # guarda `delivery_profiles.user_id` — sao valores DIFERENTES
                # nos 35 perfis (conferido no banco em 30/12/2026). Comparar os
                # dois direto faria a trava nunca disparar e parecer instalada.
                cur.execute(
                    """SELECT EXISTS (
                             SELECT 1
                               FROM delivery_profiles dp, orders o
                              WHERE dp.id = %s AND o.id = %s
                                AND dp.user_id = ANY(
                                    COALESCE(o.offer_passed_ever_ids,
                                             '{}'::uuid[]))
                           ) AS ja_passou""",
                    (delivery_profile_id, str(order_id)))
                _r_jp = cur.fetchone()
                _ja_passou = bool(_r_jp and _r_jp['ja_passou'])

                _recusas = 0 if _ja_passou else int(
                    updated_order.get('offer_pass_count') or 0)
                _fee_ok = float(updated_order.get('delivery_fee') or 0)
                _novo = float(_ccp(updated_order.get('delivery_distance_km'),
                                   delivery_fee=_fee_ok,
                                   pickup_km=_km_coleta,
                                   recusas=_recusas))
                cur.execute(
                    "UPDATE orders SET valor_repassado_entregador = %s,"
                    "                  margem_frete = %s"
                    " WHERE id = %s",
                    (round(_novo, 2), round(_fee_ok - _novo, 2), str(order_id)))
                updated_order['valor_repassado_entregador'] = round(_novo, 2)
                updated_order['margem_frete'] = round(_fee_ok - _novo, 2)
                logger.info(
                    "💰 Repasse de %s refeito no aceite: coleta a %s km, %s recusa(s) -> R$ %.2f",
                    order_id, _km_coleta if _km_coleta is not None else "?", _recusas, _novo)
            except Exception as _e_coleta:
                # NÃO engole: o aceite inteiro volta atrás. Gravar a atribuição
                # e perder o valor deixaria o entregador na rua por um número
                # que ninguém sabe qual é — e isso se descobre no dia do
                # repasse, tarde demais.
                conn.rollback()
                logger.error("⚠️ Falha ao refazer o repasse de %s no aceite: %s",
                             order_id, _e_coleta, exc_info=True)
                return jsonify({'error': 'Não foi possível confirmar o valor da corrida. Tente de novo.'}), 500

            conn.commit()

            # Normaliza tipos para JSON
            for k in ('id', 'restaurant_id', 'delivery_id', 'client_id'):
                if updated_order.get(k):
                    updated_order[k] = str(updated_order[k])
            for t in ('created_at', 'updated_at'):
                if updated_order.get(t):
                    updated_order[t] = updated_order[t].isoformat()

            updated_order.pop('pickup_code', None)
            updated_order.pop('delivery_code', None)

            if _award_points_for_action:
                try:
                    _award_points_for_action(
                        user_id=str(delivery_profile_id),
                        action_key="order_accepted_delivery",
                        order_id=str(order_id),
                        description="Pedido aceito",
                    )
                except Exception as _gam_err:
                    logger.warning(f"Gamificação: falha ao conceder pontos de aceite para {order_id}: {_gam_err}")

            logger.info(f"✅ Pedido {order_id} aceito pelo entregador {delivery_profile_id}")
            return jsonify({
                'status': 'success',
                'message': 'Pedido aceito! Vá ao restaurante para retirar.',
                'order': updated_order
            }), 200

    except Exception as e:
        logger.error(f"❌ Erro crítico em accept_order_by_delivery: {e}", exc_info=True)
        if conn:
            conn.rollback()
        return jsonify({'error': 'Erro interno do servidor ao aceitar pedido'}), 500
    finally:
        if conn:
            conn.close()
            logger.info("Conexão com banco fechada em accept_order_by_delivery")

@orders_bp.route('/<uuid:order_id>/parado', methods=['POST'])
def restaurante_sinaliza_parado(order_id):
    """A loja avisa que o pedido dela está parado esperando alguém buscar.

    POR QUE ISTO EXISTE, em uma frase: em 07/12/2026 a Me Mimei soube do
    problema em 8 MINUTOS e não tinha onde clicar.

    O pedido #1037 ficou 1h44 parado porque o app do entregador que já tinha
    aceitado saiu do ar. A dona percebeu quase na hora, escreveu no WhatsApp às
    15:18 e ligou duas vezes. Ninguém viu. O relógio do admin só acusaria aos
    20 min, e nenhuma regra automática chegaria perto dos 8.

    Quem está com a comida na mão vendo ela esfriar é o melhor sensor que a
    operação tem. Faltava o fio ligando esse sensor à tela de quem resolve.

    Guarda a PRIMEIRA vez: apertar de novo não reinicia o relógio, senão o
    admin perde justamente a informação que importa, que é há quanto tempo a
    loja está esperando. Quem apaga é o gatilho do banco, quando o pedido anda.
    """
    conn = None
    try:
        user_auth_id, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
        if error:
            return error
        if user_type != 'restaurant':
            return jsonify({"error": "Apenas restaurantes podem sinalizar"}), 403

        conn = get_db_connection()
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("""
                UPDATE orders o
                   SET loja_parado_at = COALESCE(o.loja_parado_at, NOW())
                  FROM restaurant_profiles rp
                 WHERE o.id = %s
                   AND o.restaurant_id = rp.id
                   AND rp.user_id = %s
                   AND o.archived_at IS NULL
                   AND o.status NOT IN ('delivered', 'delivery_failed',
                                        'cancelled', 'archived')
             RETURNING o.numero, o.status, o.loja_parado_at
            """, (str(order_id), user_auth_id))
            linha = cur.fetchone()

            if not linha:
                # Um 404 seco aqui faria a loja achar que o botão quebrou. Os
                # dois motivos possíveis são bem diferentes e ela precisa saber
                # qual é: ou o pedido não é dela, ou ele já terminou.
                return jsonify({"error": "Pedido não encontrado, já finalizado, "
                                         "ou não é deste restaurante."}), 404
            conn.commit()

        logger.info("[LOJA PARADO] pedido #%s em %s sinalizado pela loja",
                    linha['numero'], linha['status'])

        return jsonify({"success": True, "data": {
            "numero": linha['numero'],
            "status": linha['status'],
            "avisado_em": linha['loja_parado_at'].isoformat() if linha['loja_parado_at'] else None,
        }}), 200
    except Exception as e:
        logger.error("Erro em restaurante_sinaliza_parado: %s", e, exc_info=True)
        if conn:
            try: conn.rollback()
            except Exception: pass
        return jsonify({"error": "Erro interno do servidor"}), 500
    finally:
        if conn:
            try: conn.close()
            except Exception: pass


@orders_bp.route('/<uuid:order_id>/restaurant-accept', methods=['PATCH'])
def restaurant_accept_order(order_id):
    """Restaurante aceita pedido informando tempo estimado de preparo."""
    conn = None
    try:
        user_auth_id, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
        if error:
            return error
        if user_type != 'restaurant':
            return jsonify({"error": "Apenas restaurantes podem aceitar pedidos"}), 403

        data = request.get_json(silent=True) or {}
        estimated_prep_time = data.get('estimated_time')  # minutos (int)
        if estimated_prep_time is not None:
            try:
                # LIMITE AQUI TAMBÉM, não só na tela. O app do parceiro passou a
                # aceitar tempo livre (mercado separando compra grande leva mais
                # que os 60 min dos botões), e limite que mora só no front é
                # limite que some no dia em que alguém chamar a rota por fora.
                # Teto de 4h: acima disso não é preparo, é outro combinado — e
                # um zero a mais digitado viraria "600 min" na tela do cliente.
                estimated_prep_time = max(5, min(int(estimated_prep_time), 240))
            except (ValueError, TypeError):
                estimated_prep_time = None

        conn = get_db_connection()
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("""
                SELECT o.id, o.status, o.client_id
                FROM orders o
                JOIN restaurant_profiles rp ON o.restaurant_id = rp.id
                WHERE o.id = %s AND rp.user_id = %s
            """, (str(order_id), user_auth_id))
            order = cur.fetchone()
            if not order:
                return jsonify({"error": "Pedido não encontrado ou não pertence a este restaurante"}), 404

            if order['status'] != 'pending':
                return jsonify({"error": f"Pedido não está pendente (status atual: {order['status']})"}), 400

            # UPDATE atomico: o "AND status = 'pending'" no WHERE e quem garante
            # que dois cliques/requisicoes concorrentes nao processem o aceite
            # duas vezes -- a checagem acima so evita o UPDATE desnecessario.
            cur.execute("""
                UPDATE orders
                SET status = 'accepted',
                    accepted_at = NOW(),
                    estimated_prep_time = %s,
                    updated_at = NOW()
                WHERE id = %s AND status = 'pending'
                RETURNING *
            """, (estimated_prep_time, str(order_id)))
            updated_row = cur.fetchone()
            if not updated_row:
                conn.rollback()
                return jsonify({"error": "Pedido não está mais pendente"}), 409
            updated = dict(updated_row)
            conn.commit()

            updated.pop('pickup_code', None)
            updated.pop('delivery_code', None)

            try:
                with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as _ncur:
                    cli_token = _get_fcm_token(_ncur, 'client_profiles', str(updated.get('client_id', '')))
                    prep_msg = f" Tempo estimado: {estimated_prep_time} min." if estimated_prep_time else ""
                    _notify(cli_token, "Pedido aceito! 🎉",
                            f"O restaurante confirmou seu pedido.{prep_msg}",
                            {"order_id": str(order_id), "status": "accepted"})
            except Exception as _e:
                logger.warning(f"FCM restaurant_accept_order: {_e}")

            if _award_points_for_action and updated.get('restaurant_id'):
                try:
                    _award_points_for_action(
                        user_id=str(updated['restaurant_id']),
                        action_key="order_accepted_restaurant",
                        order_id=str(order_id),
                        description="Pedido aceito",
                    )
                except Exception as _gam_err:
                    logger.warning(f"Gamificação: falha ao conceder pontos de aceite (restaurante) para {order_id}: {_gam_err}")

            return jsonify(updated), 200
    except Exception as e:
        logger.error(f"Erro em restaurant_accept_order: {e}", exc_info=True)
        if conn:
            conn.rollback()
        return jsonify({"error": "Erro interno do servidor"}), 500
    finally:
        if conn:
            conn.close()


@orders_bp.route('/<uuid:order_id>/cancel-by-client', methods=['POST'])
def cancel_order_by_client(order_id):
    """Cliente cancela o proprio pedido enquanto o restaurante ainda nao aceitou.

    So permitido em 'awaiting_payment' (pagamento nao concluido) ou 'pending'
    (aguardando o restaurante aceitar). Depois que o restaurante aceita, o
    cliente precisa falar com o suporte -- o restaurante ja pode ter comprado
    insumos / comecado o preparo. Se o pedido ja estava pago online, dispara
    estorno automatico via Mercado Pago (mesmo padrao do cancelamento pelo
    restaurante e do incidente de entrega)."""
    conn = None
    try:
        user_auth_id, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
        if error:
            return error
        if user_type != 'client':
            return jsonify({"error": "Apenas o cliente pode cancelar o proprio pedido"}), 403

        conn = get_db_connection()
        if not conn:
            return jsonify({"error": "Erro de conexão com banco de dados"}), 500

        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(
                "SELECT id, status, client_id, restaurant_id, status_pagamento, "
                "total_amount, id_transacao_mp, payment_provider FROM orders WHERE id = %s",
                (str(order_id),),
            )
            order = cur.fetchone()
            if not order:
                return jsonify({"error": "Pedido não encontrado"}), 404

            # Confere posse do pedido
            cur.execute("SELECT id FROM client_profiles WHERE user_id = %s", (user_auth_id,))
            prof = cur.fetchone()
            if not prof or str(prof['id']) != str(order['client_id']):
                return jsonify({"error": "Este pedido não pertence a você"}), 403

            if order['status'] not in ('awaiting_payment', 'pending'):
                return jsonify({
                    "error": "Este pedido não pode mais ser cancelado por aqui. "
                             "Fale com o suporte.",
                    "status_atual": STATUS_DISPLAY_MAP.get(order['status'], order['status']),
                }), 400

            # UPDATE atomico: so cancela se ainda estiver num estado cancelavel
            cur.execute("""
                UPDATE orders
                   SET status = 'cancelled',
                       cancellation_reason = 'cancelled_by_client',
                       completed_at = COALESCE(completed_at, NOW()),
                       updated_at = NOW()
                 WHERE id = %s AND status IN ('awaiting_payment', 'pending')
                RETURNING id, items
            """, (str(order_id),))
            _cancelado = cur.fetchone()
            if not _cancelado:
                conn.rollback()
                return jsonify({"error": "Pedido não pode mais ser cancelado"}), 409
            conn.commit()

            # DEVOLUÇÃO AO ESTOQUE — cancelamento 2 de 2 (o próprio cliente).
            # Devolve DEPOIS do commit e só se o UPDATE atômico pegou: o
            # `RETURNING` é quem prova que este cancelamento é real e único.
            # Devolver antes, ou sem checar, daria estoque de volta por um
            # cancelamento que a condição do WHERE recusou.
            devolver_estoque(_cancelado.get('items'), str(order_id))

            # Estorno automatico se ja estava pago online
            if order['status_pagamento'] == 'approved':
                refund_amount = float(order['total_amount'] or 0)
                if refund_amount > 0:
                    try:
                        from ..utils.gateway import refund_order_payment
                        if order['id_transacao_mp']:
                            ok_refund, refund_detail = refund_order_payment(dict(order), current_app.mp_sdk)
                            if ok_refund:
                                with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as _rcur:
                                    _rcur.execute(
                                        "UPDATE orders SET status_pagamento = 'refunded', updated_at = NOW() WHERE id = %s",
                                        (str(order_id),),
                                    )
                                conn.commit()
                                logger.info(f"Reembolso automático OK (cancelamento pelo cliente): pedido {order_id} R${refund_amount}")
                            else:
                                logger.warning(f"Gateway recusou reembolso do pedido {order_id} (cancelamento cliente): {refund_detail}")
                                sentry_sdk.capture_message(
                                    f"MP recusou reembolso automático do pedido {order_id} (cancelado pelo cliente) — requer ação manual do admin.",
                                    level="warning",
                                )
                        else:
                            logger.warning(f"Sem SDK MP/id_transacao_mp para reembolsar pedido {order_id} (cancelamento cliente)")
                            sentry_sdk.capture_message(
                                f"Pedido {order_id} cancelado pelo cliente estava pago mas sem id_transacao_mp/SDK disponível — requer ação manual do admin.",
                                level="warning",
                            )
                    except Exception as _re:
                        logger.warning(f"Reembolso automático falhou (cancelamento cliente, fica pendente p/ admin): {_re}")
                        sentry_sdk.capture_exception(_re)

            # FCM: avisa o restaurante que o cliente cancelou
            try:
                if order['restaurant_id']:
                    _nc = get_db_connection()
                    if _nc:
                        try:
                            with _nc.cursor(cursor_factory=psycopg2.extras.DictCursor) as _ncur:
                                rest_token = _get_fcm_token(_ncur, 'restaurant_profiles', str(order['restaurant_id']))
                                _notify(rest_token, "Pedido cancelado",
                                        "O cliente cancelou o pedido antes da confirmação.",
                                        {"order_id": str(order_id), "status": "cancelled"})
                        finally:
                            _nc.close()
            except Exception as _e:
                logger.warning(f"FCM cancel_order_by_client: {_e}")

            return jsonify({"status": "success", "message": "Pedido cancelado com sucesso.",
                            "order_status": "cancelled"}), 200

    except Exception as e:
        logger.error(f"Erro em cancel_order_by_client: {e}", exc_info=True)
        if conn:
            conn.rollback()
        return jsonify({"error": "Erro interno do servidor"}), 500
    finally:
        if conn:
            conn.close()


# === MANTIDO: expor o pickup_code com permissão adequada
@orders_bp.route('/<uuid:order_id>/pickup-code', methods=['GET'])
def get_pickup_code_for_delivery_or_restaurant(order_id):
    conn = None
    try:
        user_auth_id, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
        if error:
            return error

        conn = get_db_connection()
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:

            if user_type == 'client':
                cur.execute("""
                    SELECT o.pickup_code
                    FROM orders o
                    JOIN client_profiles cp ON o.client_id = cp.id
                    WHERE o.id = %s AND cp.user_id = %s
                """, (str(order_id), user_auth_id))
                row = cur.fetchone()
                if not row:
                    return jsonify({"error": "Pedido não encontrado"}), 404
                return jsonify({"pickup_code": row['pickup_code']}), 200

            if user_type == 'restaurant':
                cur.execute("""
                    SELECT o.pickup_code
                    FROM orders o
                    JOIN restaurant_profiles rp ON o.restaurant_id = rp.id
                    WHERE o.id = %s AND rp.user_id = %s
                """, (str(order_id), user_auth_id))
                row = cur.fetchone()
                if not row:
                    return jsonify({"error": "Pedido não encontrado ou não pertence a este restaurante"}), 404
                return jsonify({"pickup_code": row['pickup_code']}), 200

            # ⚠️ O ENTREGADOR NÃO RECEBE MAIS O CÓDIGO (20/09/2026).
            #
            # O sentido da conferência foi invertido: antes o entregador MOSTRAVA
            # o código e o parceiro DIGITAVA; agora o parceiro mostra na tela
            # dele e quem digita é o entregador, no próprio app.
            #
            # A troca move o trabalho de quem está no aperto (o parceiro, na
            # chapa, com o pedido saindo) pra quem está esperando — e mantém a
            # prova de pé: o entregador precisa obter um número que ele não tem,
            # e só consegue de frente pro balcão.
            #
            # Por isso o código não pode chegar aqui de jeito nenhum. Se
            # chegasse, "confirmar retirada" viraria apertar um botão, e daria
            # pra marcar o pedido como retirado de casa.
            #
            # É também o motivo de NÃO existir trava de GPS: o próprio código
            # já é a prova de presença. Raio de 100 m dependeria da coordenada
            # da loja, e duas das sete lojas não têm coordenada nenhuma — nelas
            # a trava nunca abriria.
            if user_type == 'delivery':
                return jsonify({
                    "error": "O código da retirada fica com o parceiro. "
                             "Peça pra ele mostrar na tela do pedido."
                }), 403

            return jsonify({"error": "Acesso não autorizado"}), 403

    except Exception as e:
        logger.error(f"Erro em get_pickup_code_for_delivery_or_restaurant: {e}", exc_info=True)
        if conn:
            conn.rollback()
        return jsonify({"error": "Erro interno do servidor"}), 500
    finally:
        if conn:
            conn.close()

# === NOVO: rota de compatibilidade usada pelo app do cliente
# GET /api/orders/<order_id>/codes
@orders_bp.route('/<uuid:order_id>/codes', methods=['GET'])
def get_order_codes_compatible(order_id):
    conn = None
    try:
        user_auth_id, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
        if error:
            return error

        conn = get_db_connection()
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            if user_type == 'client':
                cur.execute("""
                    SELECT o.delivery_code, o.status
                    FROM orders o
                    JOIN client_profiles cp ON o.client_id = cp.id
                    WHERE o.id = %s AND cp.user_id = %s
                """, (str(order_id), user_auth_id))
                row = cur.fetchone()
                if not row:
                    return jsonify({"error": "Pedido não encontrado"}), 404
                return jsonify({
                    "order_id": str(order_id),
                    "status": row['status'],
                    "delivery_code": row['delivery_code']
                }), 200

            if user_type == 'restaurant':
                cur.execute("""
                    SELECT o.pickup_code, o.status
                    FROM orders o
                    JOIN restaurant_profiles rp ON o.restaurant_id = rp.id
                    WHERE o.id = %s AND rp.user_id = %s
                """, (str(order_id), user_auth_id))
                row = cur.fetchone()
                if not row:
                    return jsonify({"error": "Pedido não encontrado ou não pertence a este restaurante"}), 404
                return jsonify({
                    "order_id": str(order_id),
                    "status": row['status'],
                    "pickup_code": row['pickup_code']
                }), 200

            # Mesma regra da rota /pickup-code: o entregador recebe o STATUS,
            # nunca o código. Ver o comentário longo lá — em resumo, é ele quem
            # digita agora, e um número que ele já tem não prova nada.
            if user_type == 'delivery':
                cur.execute("SELECT id FROM delivery_profiles WHERE user_id = %s", (user_auth_id,))
                dprof = cur.fetchone()
                if not dprof:
                    return jsonify({"error": "Perfil de entregador não encontrado"}), 404

                cur.execute("""
                    SELECT status
                    FROM orders
                    WHERE id = %s AND delivery_id = %s
                """, (str(order_id), dprof['id']))
                row = cur.fetchone()
                if not row:
                    return jsonify({"error": "Pedido não encontrado ou não atribuído a este entregador"}), 404
                return jsonify({
                    "order_id": str(order_id),
                    "status": row['status'],
                }), 200

            return jsonify({"error": "Acesso não autorizado"}), 403

    except Exception as e:
        logger.error(f"Erro em get_order_codes_compatible: {e}", exc_info=True)
        if conn:
            conn.rollback()
        return jsonify({"error": "Erro interno do servidor"}), 500
    finally:
        if conn:
            conn.close()

# === NOVO: DELETE /api/orders/<order_id>  -> arquiva/exclui pedido
# Regra:
# - CLIENTE pode arquivar pedidos que são seus e estejam em
#   'awaiting_payment', 'cancelled', 'delivered', 'archived'
#   (pedidos em andamento não podem ser excluídos pelo cliente)
# - RESTAURANTE pode arquivar pedidos seus que estejam 'delivered' ou 'cancelled'
# - Entregador não exclui
@orders_bp.route('/<uuid:order_id>', methods=['DELETE'])
def archive_order(order_id):
    logger.info(f"=== INÍCIO archive_order para {order_id} ===")
    conn = None
    try:
        user_auth_id, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
        if error:
            return error

        conn = get_db_connection()
        if not conn:
            return jsonify({"error": "Erro de conexão com o banco de dados"}), 500

        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            if user_type == 'client':
                cur.execute("""
                    SELECT o.status
                    FROM orders o
                    JOIN client_profiles cp ON o.client_id = cp.id
                    WHERE o.id = %s AND cp.user_id = %s
                """, (str(order_id), user_auth_id))
                row = cur.fetchone()
                if not row:
                    return jsonify({"error": "Pedido não encontrado"}), 404

                allowed = {'awaiting_payment', 'cancelled', 'delivered', 'archived'}
                if row['status'] not in allowed:
                    return jsonify({"error": "Este pedido ainda está em andamento e não pode ser excluído."}), 400

                cur.execute("""
                    UPDATE orders
                    SET archived_at = NOW(), updated_at = NOW()
                    WHERE id = %s
                    RETURNING id, status, archived_at
                """, (str(order_id),))
                result = cur.fetchone()
                conn.commit()
                return jsonify({"status": "success", "order_id": str(result['id']), "new_status": result['status'], "archived": True}), 200

            elif user_type == 'restaurant':
                cur.execute("""
                    SELECT o.status
                    FROM orders o
                    JOIN restaurant_profiles rp ON o.restaurant_id = rp.id
                    WHERE o.id = %s AND rp.user_id = %s
                """, (str(order_id), user_auth_id))
                row = cur.fetchone()
                if not row:
                    return jsonify({"error": "Pedido não encontrado ou não pertence a este restaurante"}), 404

                if row['status'] not in {'delivered', 'cancelled', 'archived'}:
                    return jsonify({"error": "Somente pedidos finalizados podem ser arquivados pelo restaurante."}), 400

                cur.execute("""
                    UPDATE orders
                    SET archived_at = NOW(), updated_at = NOW()
                    WHERE id = %s
                    RETURNING id, status, archived_at
                """, (str(order_id),))
                result = cur.fetchone()
                conn.commit()
                return jsonify({"status": "success", "order_id": str(result['id']), "new_status": result['status'], "archived": True}), 200

            else:
                return jsonify({"error": "Acesso negado"}), 403

    except Exception as e:
        logger.error(f"Erro em archive_order: {e}", exc_info=True)
        if conn:
            conn.rollback()
        return jsonify({"error": "Erro interno do servidor"}), 500
    finally:
        if conn:
            conn.close()


# ---------------------------------------------------------------------------
# Linha do tempo do pedido
# ---------------------------------------------------------------------------

# Rótulo de cada status, na linguagem de quem lê — não a do banco. "delivering"
# não diz nada pro entregador; "Saiu para entrega" diz.
_ROTULO_EVENTO = {
    "awaiting_payment":     "Aguardando pagamento",
    "pending":              "Pedido feito",
    "accepted":             "Loja aceitou",
    "preparing":            "Em preparo",
    "ready":                "Pronto para retirada",
    "accepted_by_delivery": "Entregador aceitou",
    "delivering":           "Saiu para entrega",
    "delivered":            "Pedido entregue",
    "completed":            "Finalizado",
    "cancelled":            "Cancelado",
    "canceled":             "Cancelado",
    "delivery_failed":      "Entrega não concluída",
}


def _minutos(a, b):
    """Minutos inteiros entre dois instantes, ou None se faltar um deles."""
    if not a or not b:
        return None
    return max(0, int((b - a).total_seconds() // 60))


@orders_bp.route('/<order_id>/linha-do-tempo', methods=['GET'])
def order_linha_do_tempo(order_id):
    """A hora de cada passo do pedido, e quanto durou cada trecho.

    Pedido do Diego (24/08/2026), no formato do histórico de rota que os
    aplicativos grandes mostram: aceito às 18:16, retirado às 18:36, entregue
    às 18:48.

    Serve pra três coisas diferentes, e é por isso que vale mais que enfeite:

      • o entregador confere o que ele levou, e para de discutir de memória;
      • o parceiro vê quanto tempo o pedido ficou parado depois de PRONTO;
      • a Inksa descobre onde o tempo se perde, que é o único jeito de
        melhorar prazo sem chutar.

    Os eventos vêm de um gatilho no banco, não de chamada no código: se o
    status mudou, o evento existe. Ver a migração linha_do_tempo_do_pedido.
    """
    user_id, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
    if error:
        return error

    conn = get_db_connection()
    if not conn:
        return jsonify({"error": "Banco indisponível"}), 503
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            # Autorização por PARTICIPAÇÃO: cliente, parceiro ou entregador
            # daquele pedido — mais admin. Sem isto, qualquer pessoa logada
            # leria a rotina de entrega de qualquer outra.
            cur.execute("""
                SELECT o.id,
                       (SELECT user_id FROM client_profiles     WHERE id = o.client_id)     AS dono_cliente,
                       (SELECT user_id FROM restaurant_profiles WHERE id = o.restaurant_id) AS dono_loja,
                       (SELECT user_id FROM delivery_profiles   WHERE id = o.delivery_id)   AS dono_entregador
                  FROM orders o WHERE o.id = %s
            """, (str(order_id),))
            dono = cur.fetchone()
            if not dono:
                return jsonify({"error": "Pedido não encontrado"}), 404

            permitido = (user_type == 'admin') or str(user_id) in {
                str(dono['dono_cliente']), str(dono['dono_loja']), str(dono['dono_entregador'])
            }
            if not permitido:
                return jsonify({"error": "Acesso negado"}), 403

            cur.execute("""
                SELECT status, de_status, created_at
                  FROM order_status_events
                 WHERE order_id = %s
                 ORDER BY created_at, id
            """, (str(order_id),))
            linhas = cur.fetchall()

        eventos = []
        anterior = None
        for r in linhas:
            eventos.append({
                "status": r["status"],
                "rotulo": _ROTULO_EVENTO.get(r["status"], r["status"]),
                "hora": r["created_at"].isoformat() if r["created_at"] else None,
                # Quanto ficou no passo ANTERIOR. É esse número que mostra
                # onde o tempo se perde — a hora sozinha não mostra.
                "desde_o_anterior_min": _minutos(anterior, r["created_at"]),
            })
            anterior = r["created_at"]

        # Trechos que interessam, cada um respondendo uma pergunta de negócio.
        em = {}
        for r in linhas:
            em.setdefault(r["status"], r["created_at"])

        resumo = {
            # Quanto a loja levou pra preparar.
            "preparo_min": _minutos(em.get("accepted"), em.get("ready")),
            # Quanto o pedido ficou PRONTO esperando alguém retirar. Este é o
            # número da conversa sobre marcar "pronto" cedo demais — só que
            # ele ainda mistura duas coisas: esperar entregador aparecer e
            # entregador esperando na porta. Separar exige o evento "cheguei
            # na coleta", que ainda não existe.
            "esperando_retirada_min": _minutos(em.get("ready"), em.get("delivering")),
            # Quanto durou a rota até a porta do cliente.
            "rota_min": _minutos(em.get("delivering"), em.get("delivered")),
            # Do pedido feito até a entrega: o que o cliente sentiu.
            "total_min": _minutos(em.get("pending") or em.get("awaiting_payment"),
                                  em.get("delivered")),
        }

        return jsonify({"status": "success", "eventos": eventos, "resumo": resumo}), 200
    except Exception:
        logging.exception("Erro ao montar a linha do tempo do pedido")
        return jsonify({"error": "Erro ao montar a linha do tempo"}), 500
    finally:
        try: conn.close()
        except Exception: pass


@orders_bp.route('/<uuid:order_id>/atalho-de-volta', methods=['POST'])
@limiter.limit("20 per minute")
def atalho_de_volta(order_id):
    """Manda pro PRÓPRIO entregador um push que serve de botão "voltar ao Inksa".

    POR QUE ISTO EXISTE

    O entregador aperta "Dirigir", o Waze assume a tela — e não há volta. O Waze
    NÃO mostra botão de retorno pro app que o chamou (isso só existe pra quem
    tem acordo de SDK com eles), e no Android um app não pode trazer outro pra
    frente. O Diego procurou o caminho de volta em 13/09/2026 e não achou.

    O que sobra é o que o sistema operacional já sabe fazer: notificação. Ela
    fica na barra enquanto o Waze ocupa a tela, e tocar nela abre o app — o
    listener `pushNotificationActionPerformed` do app já leva pra tela da
    corrida. Ou seja: as duas pontas existiam, faltava disparar.

    ⚠️ NÃO é urgente de propósito. Isto é um atalho, não um alarme: som alto
    aqui competiria com a voz do Waze guiando a pessoa numa conversão.

    ⚠️ Sem plugin novo e SEM RELEASE NA LOJA. O app do entregador já tem
    @capacitor/push-notifications e já trata o toque. Fazer por notificação
    local exigiria plugin novo, build nativo e dias de espera na Play Store.

    Falhar aqui não pode atrapalhar: quem chama dispara e segue pro Waze sem
    esperar resposta.
    """
    conn = None
    try:
        user_auth_id, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
        if error:
            return error
        if user_type != 'delivery':
            return jsonify({"error": "Apenas o entregador da corrida"}), 403

        conn = get_db_connection()
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            # O pedido é MESMO dele? Sem isto, qualquer entregador logado
            # mandaria notificação usando o número de um pedido alheio.
            cur.execute("""
                SELECT o.numero, o.status, rp.restaurant_name
                  FROM orders o
                  JOIN delivery_profiles dp ON dp.id = o.delivery_id
                  LEFT JOIN restaurant_profiles rp ON rp.id = o.restaurant_id
                 WHERE o.id = %s AND dp.user_id = %s
            """, (str(order_id), user_auth_id))
            pedido = cur.fetchone()
            if not pedido:
                return jsonify({"error": "Esta corrida não é sua"}), 403

            token = _get_fcm_token(cur, 'delivery_profiles', user_auth_id)

        if not token:
            # Não é erro do chamador: ele fez a parte dele. Só não há como avisar.
            return jsonify({"enviado": False, "motivo": "sem token de push"}), 200

        # O texto diz o PASSO, não "volte ao app": quem está dirigindo precisa
        # saber o que fazer ao chegar, não que existe um app esperando.
        indo_buscar = pedido['status'] in ('ready', 'accepted_by_delivery')
        titulo = f"Pedido #{pedido['numero']} em andamento"
        # ⚠️ O texto de "indo buscar" mudou em 20/09/2026: o entregador não vê
        # mais o código — ele DIGITA o que o parceiro mostra no balcão.
        corpo = ("Chegou na loja? Toque para confirmar a retirada."
                 if indo_buscar else
                 "Chegou no cliente? Toque para confirmar a entrega.")

        # FIXA E COM ETIQUETA — é o que transforma o aviso em ATALHO.
        #
        # `fixa`: não some quando ele toca. Ele volta pro app, aperta Dirigir de
        # novo e o caminho de volta continua na barra. Sem isso, precisaria sair
        # e voltar do Waze só pra fazer a notificação reaparecer.
        #
        # `tag` por PEDIDO: apertar Dirigir três vezes na mesma corrida
        # substitui o aviso em vez de empilhar três iguais — e barra cheia de
        # aviso repetido é barra que a pessoa para de ler.
        #
        # ⚠️ Quem LIMPA é o app, ao concluir a entrega. O FCM não apaga
        # notificação; sem essa limpeza, a corrida terminada ficaria na barra
        # convidando a abrir um pedido que já acabou.
        _notify(token, titulo, corpo,
                {"order_id": str(order_id), "url": "/delivery/entregas",
                 "type": "volta_rapida"},
                urgente=False, fixa=True, tag=f"corrida:{order_id}")
        return jsonify({"enviado": True}), 200

    except Exception as e:
        logger.warning("atalho-de-volta falhou em %s: %s", order_id, e)
        return jsonify({"enviado": False}), 200
    finally:
        if conn:
            conn.close()
