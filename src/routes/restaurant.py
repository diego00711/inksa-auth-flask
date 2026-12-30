# src/routes/restaurant.py - VERSÃO CORRIGIDA COM CARDÁPIO

from flask import request, jsonify
from ..utils.helpers import get_db_connection, get_user_id_from_token, supabase_admin
import os
import logging
import traceback
from flask import Blueprint
import psycopg2
import psycopg2.extras
from ..utils.helpers import supabase
# Import na MESMA edição do uso. Sobe arquivo com a chave de serviço
# explícita, sem depender da sessão do cliente — ver utils/storage.py.
from ..utils.storage import upload as storage_upload
from functools import wraps
import uuid
from datetime import datetime, date, time

restaurant_bp = Blueprint('restaurant_bp', __name__)


# Caixa que contém o Brasil inteiro, com folga. Serve pra um teste só:
# "esta coordenada pode ser de uma loja nossa?".
_BR_LAT = (-34.0, 6.0)
_BR_LNG = (-74.5, -33.5)


def coord_valida(lat, lng):
    """True só para uma coordenada utilizável.

    ⚠️ ISTO EXISTE POR CAUSA DO 0,0. A Oishii de Fraiburgo ficou gravada com
    latitude 0 e longitude 0 — um ponto no Golfo da Guiné — e ficou INVISÍVEL
    pra todo mundo, inclusive dentro de Fraiburgo, porque o raio da plataforma
    é de 15 km e ela estava a 11 mil.

    O que deixou isso passar foi testar `is not None` em vez de testar se o
    valor serve: zero não é nulo, então o 0,0 passava no portão de abrir, na
    listagem (`latitude IS NOT NULL`) e no cálculo de frete, sem erro em lugar
    nenhum. Nada apareceu quebrado — a loja simplesmente nunca apareceu.
    """
    try:
        lat, lng = float(lat), float(lng)
    except (TypeError, ValueError):
        return False
    if lat == 0 and lng == 0:
        return False
    return _BR_LAT[0] <= lat <= _BR_LAT[1] and _BR_LNG[0] <= lng <= _BR_LNG[1]


def _nominatim(params):
    try:
        import requests as _rq
        resp = _rq.get(
            "https://nominatim.openstreetmap.org/search",
            params=dict(params, format="json", limit=1, countrycodes="br"),
            headers={"User-Agent": "InksaDelivery/1.0 (suporte@inksadelivery.com.br)"},
            timeout=5,
        )
        arr = resp.json()
        if isinstance(arr, list) and arr:
            lat, lng = float(arr[0]["lat"]), float(arr[0]["lon"])
            if coord_valida(lat, lng):
                return lat, lng
    except Exception:
        logging.warning("Nominatim falhou", exc_info=True)
    return None, None


def _geocode_address(street, number, neighborhood, city, state, cep=None):
    """Geocodifica o endereço, descendo de precisão até achar alguma coisa.

    ⚠️ A VERSÃO ANTERIOR MANDAVA UMA CONSULTA SÓ, COM O NÚMERO DA CASA, e
    desistia. Fora das capitais o OpenStreetMap quase nunca tem número, então
    ela falhava justamente nas cidades pequenas — que é o estado inteiro fora
    de Florianópolis. Medido em 02/11/2026 com o endereço da Oishii:

        "Rua João Marques Vieira, 463, Centro, Fraiburgo, SC, Brasil" -> []
        "Rua João Marques Vieira, Fraiburgo, SC, Brasil"  -> -27,0214 / -50,9293

    A mesma rua, achada na hora, só tirando o número. Por isso aqui é uma
    ESCADA: cada degrau perde precisão e ganha chance de acertar. Entre a
    coordenada da rua e nenhuma coordenada, a da rua é melhor — o frete sai do
    endereço de qualquer jeito ([[inksa-endereco-e-navegacao]]), e sem
    coordenada a loja não existe pra ninguém.

    Devolve (lat, lng, precisao) — a precisão vale pro log e pro admin saber
    quais lojas merecem conferência no mapa.
    """
    degraus = []
    if street and number:
        degraus.append(("numero", {"q": ", ".join(
            [p for p in [f"{street}, {number}", neighborhood, city, state, "Brasil"] if p])}))
    if street:
        degraus.append(("rua+bairro", {"q": ", ".join(
            [p for p in [street, neighborhood, city, state, "Brasil"] if p])}))
        degraus.append(("rua", {"q": ", ".join(
            [p for p in [street, city, state, "Brasil"] if p])}))
    if cep:
        so_digitos = "".join(ch for ch in str(cep) if ch.isdigit())
        if len(so_digitos) == 8:
            degraus.append(("cep", {"postalcode": so_digitos, "country": "Brasil"}))
    if neighborhood and city:
        degraus.append(("bairro", {"q": ", ".join(
            [p for p in [neighborhood, city, state, "Brasil"] if p])}))
    if city:
        degraus.append(("cidade", {"q": ", ".join(
            [p for p in [city, state, "Brasil"] if p])}))

    for precisao, params in degraus:
        lat, lng = _nominatim(params)
        if lat is not None:
            logging.info("Geocode resolvido no nível '%s' para %s/%s",
                         precisao, city, state)
            return lat, lng, precisao
    logging.warning("Geocode NÃO resolveu: %s, %s, %s/%s", street, neighborhood, city, state)
    return None, None, None

def make_serializable(data):
    """Converte dados para JSON serializável"""
    if isinstance(data, dict): 
        return {k: make_serializable(v) for k, v in data.items()}
    if isinstance(data, list): 
        return [make_serializable(item) for item in data]
    if isinstance(data, (datetime, date, time)): 
        return data.isoformat()
    return data

def handle_db_errors(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        conn = None
        try:
            conn = get_db_connection()
            if not conn:
                return jsonify({"status": "error", "error": "Database connection failed"}), 500
            return f(conn, *args, **kwargs)
        except psycopg2.Error as e:
            traceback.print_exc()
            return jsonify({"status": "error", "error": "Database operation failed"}), 500
        except Exception as e:
            traceback.print_exc()
            return jsonify({"status": "error", "error": str(e)}), 500
        finally:
            if conn:
                conn.close()
    return wrapper

@restaurant_bp.route('/', methods=['GET'])
@handle_db_errors
def get_all_restaurants_public(conn):
    user_lat = request.args.get('user_lat', type=float)
    user_lon = request.args.get('user_lon', type=float)
    
    with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
        if user_lat and user_lon:
            cur.execute("""
                SELECT id, restaurant_name, logo_url, category, rating, delivery_time, 
                delivery_fee, minimum_order, is_open, delivery_type,
                ROUND((earth_distance(ll_to_earth(latitude, longitude), ll_to_earth(%s, %s)) / 1000)::numeric, 2) AS distance_km
                FROM restaurant_profiles
                WHERE latitude IS NOT NULL AND longitude IS NOT NULL
                ORDER BY distance_km
            """, (user_lat, user_lon))
        else:
            cur.execute("""
                SELECT id, restaurant_name, logo_url, category, rating, delivery_time,
                delivery_fee, minimum_order, is_open, delivery_type
                FROM restaurant_profiles
            """)
        restaurants = [dict(row) for row in cur.fetchall()]
        return jsonify({"status": "success", "data": restaurants})

# ✅ ROTA DE DETALHES CORRIGIDA - AGORA INCLUI O CARDÁPIO
@restaurant_bp.route('/<uuid:restaurant_id>', methods=['GET'])
@handle_db_errors
def get_restaurant_details(conn, restaurant_id):
    with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
        # 1. Buscar dados básicos do restaurante
        cur.execute("SELECT * FROM restaurant_profiles WHERE id = %s", (str(restaurant_id),))
        restaurant = cur.fetchone()
        
        if not restaurant:
            return jsonify({"status": "error", "error": "Restaurant not found"}), 404
        
        # 2. Buscar itens do cardápio
        cur.execute("""
            SELECT id, name, description, price, category, is_available, image_url, created_at
            FROM menu_items 
            WHERE restaurant_id = %s 
            ORDER BY category, name
        """, (str(restaurant_id),))
        
        menu_items = [make_serializable(dict(row)) for row in cur.fetchall()]
        
        # 3. Combinar dados do restaurante com o cardápio
        restaurant_data = make_serializable(dict(restaurant))
        restaurant_data['menu_items'] = menu_items
        
        return jsonify({
            "status": "success",
            "data": restaurant_data
        })

@restaurant_bp.route('/profile', methods=['GET', 'PUT'])
def handle_profile():
    user_id, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
    if error:
        return error
    if user_type != 'restaurant':
        return jsonify({"status": "error", "error": "Unauthorized"}), 403

    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            return jsonify({"status": "error", "error": "Database connection failed"}), 500

        if request.method == 'GET':
            with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                cur.execute("SELECT * FROM restaurant_profiles WHERE user_id = %s", (user_id,))
                profile = cur.fetchone()
                if not profile:
                    # Auto-cria o perfil na primeira requisição autenticada
                    try:
                        name_meta, phone_meta = '', ''
                        if supabase:
                            auth_header = request.headers.get('Authorization')
                            token = auth_header.split()[-1] if auth_header else None
                            if token:
                                try:
                                    ur = supabase.auth.get_user(token)
                                    if ur and ur.user:
                                        m = ur.user.user_metadata or {}
                                        name_meta = m.get('name', '')
                                        phone_meta = m.get('phone', '')
                                except Exception:
                                    pass
                        cur.execute(
                            """INSERT INTO restaurant_profiles (id, user_id, restaurant_name, phone, is_open)
                               VALUES (%s, %s, %s, %s, FALSE) RETURNING *""",
                            (user_id, user_id, name_meta or 'Meu Restaurante', phone_meta or None)
                        )
                        profile = cur.fetchone()
                        conn.commit()
                    except Exception as create_err:
                        traceback.print_exc()
                        return jsonify({"status": "error", "error": "Profile not found"}), 404
                if not profile:
                    return jsonify({"status": "error", "error": "Profile not found"}), 404
                return jsonify({"status": "success", "data": dict(profile)})

        elif request.method == 'PUT':
            data = request.get_json()
            if not data:
                return jsonify({"status": "error", "error": "No data provided"}), 400

            allowed_fields = [
                'restaurant_name', 'business_name', 'cnpj', 'phone', 'logo_url', 'address_street',
                'address_number', 'address_complement', 'address_neighborhood', 'address_city',
                'address_state', 'address_zipcode', 'latitude', 'longitude', 'category',
                'segment',
                'delivery_time', 'cuisine_type', 'description', 'is_open', 'delivery_fee',
                'minimum_order', 'payout_frequency', 'bank_name', 'bank_agency',
                'bank_account_number', 'bank_account_type', 'pix_key', 'pix_key_type',
                'mp_account_id', 'delivery_type', 'own_delivery_radius_km',
                'max_order_items',
                # 'accepts_cash' VOLTOU EM 30/09/2026, mas SÓ PARA ENTREGA
                # PRÓPRIA — a trava agora é a regra logo abaixo, não a ausência
                # do campo nesta lista.
                #
                # Histórico, que é o que explica a regra: saiu daqui em
                # 06/09/2026 porque o parceiro ligava "aceito dinheiro"
                # entendendo que o entregador traria o dinheiro dele. Na entrega
                # PELA PLATAFORMA o entregador FICA com o dinheiro e passa a
                # dever à Inksa; a loja recebe pelo repasse, não no balcão. Essa
                # distância entre o que ele entende e o que acontece gera briga
                # sobre dinheiro, que é a pior que existe.
                #
                # Na entrega PRÓPRIA esse mal-entendido não existe: não há
                # entregador no meio, a loja recebe no balcão e passa a dever a
                # comissão. Aí a escolha é dela mesma (decisão do Diego, 30/09).
                'accepts_cash',
                # Retirada no local. Entra aqui NO MESMO COMMIT em que o app
                # ganha o botão — é literalmente a armadilha descrita acima, e
                # ela já mordeu o accepts_cash.
                'accepts_pickup',
                'opening_hours', 'hours_auto',
                # Faixas de frete da entrega própria. Normalizadas logo abaixo:
                # o que chega do navegador não vai cru pro banco.
                'delivery_fee_tiers'
            ]
            updates = {k: v for k, v in data.items() if k in allowed_fields}

            # Raio da entrega própria: campo em branco = sem limite próprio
            # (vale o raio da plataforma). String vazia iria pro banco como ''
            # e quebraria o NUMERIC.
            # Faixas de frete: lista vazia ou sem nada aproveitável vira NULL,
            # que faz o cálculo voltar para a taxa fixa.
            if 'delivery_fee_tiers' in updates:
                from ..utils.frete import faixas_validas as _fv
                _faixas = _fv(updates['delivery_fee_tiers']) or None
                # ⚠️ Json(), NÃO a lista crua — a coluna é jsonb.
                #
                # 29/12/2026: a Moretti Burger não conseguia salvar NADA no
                # perfil, nem a chave PIX. Toda tentativa voltava
                # "can't adapt type 'dict'" na cara dela, porque o 500 devolve
                # str(e). Ela era a única loja da plataforma com faixas
                # cadastradas, então o defeito nasceu junto com a funcionalidade
                # e atingia uma loja só — invisível para todas as outras.
                #
                # psycopg2 não sabe adaptar `dict`: uma lista de dicts vira
                # tentativa de ARRAY e estoura antes de chegar no banco. O
                # `opening_hours` logo abaixo já tinha esse cuidado; este campo
                # nasceu sem. Qualquer jsonb novo PRECISA passar por Json().
                #
                # `None` fica None de propósito: Json(None) gravaria o jsonb
                # 'null', que não é NULL — e o cálculo de frete testa
                # `jsonb_typeof(...) = 'array'`, logo veria lixo onde deveria
                # ver ausência e cair na taxa fixa.
                updates['delivery_fee_tiers'] = (
                    psycopg2.extras.Json(_faixas) if _faixas else None)

            if 'own_delivery_radius_km' in updates:
                _r = updates['own_delivery_radius_km']
                try:
                    updates['own_delivery_radius_km'] = (
                        float(_r) if _r not in (None, '', 0, '0') and float(_r) > 0 else None)
                except (TypeError, ValueError):
                    updates['own_delivery_radius_km'] = None

            # Limite de itens: em branco/zero = sem limite. Sem isso, '' iria
            # pro banco e quebraria o INTEGER.
            if 'max_order_items' in updates:
                _m = updates['max_order_items']
                try:
                    updates['max_order_items'] = (
                        int(_m) if _m not in (None, '', 0, '0') and int(_m) > 0 else None)
                except (TypeError, ValueError):
                    updates['max_order_items'] = None
            # DINHEIRO SÓ NA ENTREGA PRÓPRIA — e a regra olha o tipo EFETIVO.
            #
            # Não basta conferir o que está no banco: a loja pode mandar
            # `accepts_cash` e `delivery_type` na MESMA requisição. Sem olhar o
            # valor que vai valer depois da edição, ela ligaria dinheiro e
            # trocaria pra plataforma num movimento, e o entregador viraria
            # carregador de troco sem ninguém ter decidido isso.
            #
            # E o caminho inverso também precisa: quem tem dinheiro ligado e
            # MUDA pra entrega pela plataforma perde o dinheiro junto. Deixar a
            # flag ligada ali seria o mesmo buraco, chegando pela outra porta.
            if 'accepts_cash' in updates or 'delivery_type' in updates:
                _tipo_atual = None
                with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as _tc:
                    _tc.execute(
                        "SELECT delivery_type FROM restaurant_profiles WHERE user_id = %s",
                        (user_id,))
                    _row = _tc.fetchone()
                    if _row:
                        _tipo_atual = _row['delivery_type']
                _tipo_efetivo = updates.get('delivery_type', _tipo_atual) or 'platform'

                if _tipo_efetivo != 'own':
                    if updates.get('accepts_cash'):
                        # Recusa EXPLÍCITA, não silenciosa: campo que salva e não
                        # muda nada é a armadilha que já custou tempo aqui.
                        return jsonify({
                            "status": "error",
                            "error": ("Pagamento em dinheiro só pode ser aceito por loja com "
                                      "entrega própria. Na entrega pela Inksa quem recebe o "
                                      "dinheiro é o entregador, e o seu valor vem pelo repasse.")
                        }), 400
                    # Saindo da entrega própria: dinheiro desce junto.
                    updates['accepts_cash'] = False

            if not updates:
                return jsonify({"status": "error", "error": "No valid fields to update"}), 400

            # Tipo da chave PIX: normaliza pro conjunto aceito pelo Asaas (a coluna
            # tem CHECK). Valor inválido/vazio vira NULL (auto-pay cai na inferência).
            if 'pix_key_type' in updates:
                _kt = (updates['pix_key_type'] or '').strip().upper()
                updates['pix_key_type'] = _kt if _kt in ('CPF', 'CNPJ', 'EMAIL', 'PHONE', 'EVP') else None

            # opening_hours é jsonb: adapta o dict para evitar erro de tipo
            if 'opening_hours' in updates and updates['opening_hours'] is not None:
                updates['opening_hours'] = psycopg2.extras.Json(updates['opening_hours'])

            # Avisos dos Correios sobre o endereço. Nasce vazio aqui em cima
            # porque a resposta lá embaixo sempre lê esta lista — o bloco que a
            # preenche é condicional, esta linha não pode ser.
            _avisos_endereco = []

            # ⚠️ NUNCA DEIXAR 0,0 (ou qualquer lixo) ENTRAR. Era por aqui que a
            # coordenada quebrada passava: o front mandava 0,0 quando o geocode
            # dele falhava, e como `0` não é `None` o valor seguia até o banco.
            # Tirar da atualização é melhor que gravar: sem a coluna, o que já
            # estava gravado continua valendo, e o portão de abrir barra.
            if 'latitude' in updates or 'longitude' in updates:
                if not coord_valida(updates.get('latitude'), updates.get('longitude')):
                    updates.pop('latitude', None)
                    updates.pop('longitude', None)

            # Geocode server-side: se o endereço está sendo salvo sem coordenadas,
            # resolve lat/lng aqui (fallback para quando o front não conseguiu).
            if ('address_street' in updates or 'address_city' in updates) and \
               not coord_valida(updates.get('latitude'), updates.get('longitude')):
                with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as _c:
                    _c.execute(
                        "SELECT address_street, address_number, address_neighborhood, address_city, address_state, address_zipcode, latitude, longitude FROM restaurant_profiles WHERE user_id = %s",
                        (user_id,),
                    )
                    _cur_prof = _c.fetchone() or {}
                _street = updates.get('address_street', _cur_prof.get('address_street'))
                _number = updates.get('address_number', _cur_prof.get('address_number'))
                _neigh = updates.get('address_neighborhood', _cur_prof.get('address_neighborhood'))
                _city = updates.get('address_city', _cur_prof.get('address_city'))
                _state = updates.get('address_state', _cur_prof.get('address_state'))
                _cep_geo = updates.get('address_zipcode', _cur_prof.get('address_zipcode'))
                if _street or _city:
                    _lat, _lng, _prec = _geocode_address(
                        _street, _number, _neigh, _city, _state, _cep_geo)
                    if _lat is not None:
                        updates['latitude'] = _lat
                        updates['longitude'] = _lng
                        if _prec in ("bairro", "cidade"):
                            _avisos_endereco.append(
                                "Não achamos o número exato no mapa: a localização ficou no "
                                "centro do %s. Confira no mapa antes de abrir, senão o frete "
                                "sai errado." % ("bairro" if _prec == "bairro" else "município"))

                # CONFERE O ENDEREÇO CONTRA OS CORREIOS.
                #
                # Não bloqueia — avisa. A Me Mimei salvou "nº 126, Guarujá, CEP
                # 88521-000" em 27/08/2026 e o CEP cobre os números 493 a 1564:
                # o número fica no outro trecho da rua. Ninguém tinha como
                # perceber, e o erro só apareceu em 13/09 com o entregador
                # rodando à toa e a cliente esperando.
                #
                # A base dos Correios tem buraco (loteamento novo, rua sem faixa
                # cadastrada), então travar o cadastro trocaria um problema raro
                # por um comum. O aviso sobe na resposta e quem decide é gente.
                _cep = updates.get('address_zipcode', _cur_prof.get('address_zipcode'))
                if _cep:
                    try:
                        from ..utils.cep_correios import confere_endereco
                        # extend, não `=`: o aviso de precisão do geocode acima
                        # é da mesma natureza e não pode ser sobrescrito aqui.
                        _avisos_endereco.extend(confere_endereco(_cep, _number, _neigh) or [])
                    except Exception:
                        logging.warning("Conferência de CEP falhou", exc_info=True)

            # Ao ABRIR o restaurante, registra heartbeat (o job de limpeza fecha
            # restaurantes abertos sem heartbeat recente — sessão abandonada/token expirado)
            if updates.get('is_open') is True or updates.get('is_open') == 'true':
                updates['last_heartbeat'] = datetime.now()
                # GATE server-side: não deixa ABRIR sem coordenadas. Sem elas o
                # frete quebra e o pedido pode vazar pra entregadores de qualquer
                # cidade (o app já bloqueia; isto é a defesa no backend).
                # ⚠️ coord_valida, não `is not None`: 0,0 não é nulo e passava
                # direto por aqui. A Oishii abriu com 0,0 e nunca apareceu.
                _has_new_coords = coord_valida(updates.get('latitude'),
                                               updates.get('longitude'))
                if not _has_new_coords:
                    with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as _cc:
                        _cc.execute(
                            "SELECT latitude, longitude FROM restaurant_profiles WHERE user_id = %s",
                            (user_id,))
                        _row = _cc.fetchone()
                    if not _row or not coord_valida(_row['latitude'], _row['longitude']):
                        return jsonify({
                            "status": "error",
                            "error": "Complete o endereço (com localização no mapa) antes de abrir."
                        }), 400

            set_clause = ", ".join([f"{k} = %s" for k in updates.keys()])
            values = list(updates.values()) + [user_id]

            with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                # UPSERT: cria o perfil se ainda não existir, depois aplica as atualizações
                cur.execute(
                    """INSERT INTO restaurant_profiles (id, user_id, restaurant_name, is_open)
                       VALUES (%s, %s, %s, FALSE)
                       ON CONFLICT (user_id) DO NOTHING""",
                    (user_id, user_id, updates.get('restaurant_name', 'Meu Restaurante'))
                )
                cur.execute(
                    f"UPDATE restaurant_profiles SET {set_clause} WHERE user_id = %s RETURNING *",
                    values
                )
                updated = cur.fetchone()
                conn.commit()
                if not updated:
                    return jsonify({"status": "error", "error": "Profile not found"}), 404
                # O salvamento deu certo; os avisos dos Correios vão JUNTO, pra
                # a tela poder mostrar "salvo, mas confira isto". Sai do JSON
                # quando não há nada a dizer, pra não obrigar quem consome a
                # tratar uma lista vazia.
                _resp = {"status": "success", "data": dict(updated)}
                if _avisos_endereco:
                    _resp["avisos_endereco"] = _avisos_endereco
                return jsonify(_resp)
    
    except Exception as e:
        if conn: 
            conn.rollback()
        traceback.print_exc()
        return jsonify({"status": "error", "error": str(e)}), 500
    finally:
        if conn: 
            conn.close()

@restaurant_bp.route('/minha-taxa', methods=['GET'])
@handle_db_errors
def minha_taxa(conn):
    """A taxa que ESTE parceiro paga hoje — para a tela de precificação.

    Existe porque a calculadora não pode chutar 15%: quem é Parceiro Fundador
    paga metade, e quem sobe de nível no Clube paga menos ainda. Número errado
    numa tela que ensina a formar preço faz o parceiro vender no prejuízo
    achando que está certo — pior que não ter a tela.

    Devolve também a taxa de RETIRADA, que é outra (não empilha com o Fundador:
    vale o melhor dos dois — ver calculate_platform_commission).
    """
    user_id, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
    if error:
        return error
    if user_type != 'restaurant':
        return jsonify({"status": "error", "error": "Unauthorized"}), 403

    with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
        cur.execute("""SELECT id, COALESCE(fundador, false) AS fundador, fundador_ate,
                              COALESCE(accepts_pickup, false) AS accepts_pickup,
                              COALESCE(delivery_type, 'platform') AS delivery_type
                         FROM restaurant_profiles WHERE user_id = %s""", (user_id,))
        loja = cur.fetchone()
    if not loja:
        return jsonify({"status": "error", "error": "Perfil não encontrado"}), 404

    from ..utils.platform_settings import (
        commission_breakdown, calculate_platform_commission, get_settings,
        ROTULO_CATEGORIA)
    rid = str(loja['id'])
    # Deriva as duas taxas da MESMA função que cobra de verdade, em vez de
    # repetir a fórmula aqui. Fórmula duplicada é fórmula que um dia diverge —
    # e divergir numa tela de preço significa ensinar a conta errada.
    base = float(get_settings()['commission_rate'])
    quebra = commission_breakdown(rid)
    entrega = float(quebra['rate'])
    retirada = float(calculate_platform_commission(100, rid, retirada=True)) / 100.0

    # DE ONDE VEM ESSA TAXA. Só o número não basta numa tela que ensina a
    # formar preço: o parceiro precisa saber se ela está garantida ou se pode
    # mudar amanhã. Desde 11/09/2026 o nível é o maior entre este mês e o
    # anterior, então dá pra responder com honestidade — ver
    # club.restaurant_volume_efetivo_sql.
    nivel_nome = None
    garantido = False
    fat_mes = fat_efetivo = 0.0
    try:
        from ..utils.club import (fetch_levels, level_for_activity,
                                  monthly_activity, restaurant_volume_efetivo)
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            fat_mes = float(monthly_activity(cur, 'restaurant', rid) or 0)
            fat_efetivo = float(restaurant_volume_efetivo(cur, rid) or 0)
            nivel = level_for_activity(fetch_levels(cur, 'restaurant'), fat_efetivo)
            nivel_nome = nivel['name'] if nivel else None
            garantido = fat_efetivo > fat_mes
    except Exception:
        # current_app.logger porque este arquivo não tem logger próprio — e um
        # `logger` inexistente aqui viraria NameError DENTRO do except, ou seja,
        # trocaria uma falha silenciosa por um 500 na tela de preço.
        from flask import current_app
        current_app.logger.exception("minha_taxa: nível do clube indisponível (segue sem ele)")

    # O NOME DA CATEGORIA SAI DAQUI, NÃO DO FRONT. A categoria já vem decidida
    # pela mesma conta que cobra (commission_breakdown); só falta o rótulo. Se
    # cada tela montasse esse nome sozinha, bastaria uma delas não saber do
    # Embaixador pra o parceiro ler "Fundador" e pagar zero — ou o contrário.
    # Quando a categoria é o Clube, quem nomeia é o nível conquistado.
    categoria = quebra['categoria']
    rotulo = ROTULO_CATEGORIA.get(categoria) or nivel_nome or ROTULO_CATEGORIA['padrao']

    return jsonify({
        "status": "success",
        "data": {
            "taxa_base_pct":     round(base * 100, 2),
            "taxa_entrega_pct":  round(entrega * 100, 2),
            "taxa_retirada_pct": round(retirada * 100, 2),
            # Categoria vigente — é o que a faixa "hoje você é X, paga Y%" usa.
            "categoria":         categoria,
            "categoria_rotulo":  rotulo,
            "categoria_ate":     quebra['ate'].isoformat() if quebra['ate'] else None,
            "fundador":          bool(loja['fundador']),
            "fundador_ate":      loja['fundador_ate'].isoformat() if loja['fundador_ate'] else None,
            "aceita_retirada":   bool(loja['accepts_pickup']),
            "entrega_propria":   loja['delivery_type'] == 'own',
            # Clube — para a tela explicar a taxa em vez de só mostrá-la.
            "clube_nivel":       nivel_nome,
            "clube_garantido_mes_anterior": garantido,
            "faturamento_mes":   round(fat_mes, 2),
            "faturamento_nivel": round(fat_efetivo, 2),
        }
    }), 200


@restaurant_bp.route('/heartbeat', methods=['POST'])
@handle_db_errors
def restaurant_heartbeat(conn):
    """Sinal de vida do painel do restaurante.

    O app envia a cada poucos minutos enquanto estiver aberto. Um job no
    scheduler fecha (is_open=false) restaurantes sem heartbeat recente —
    cobre sessão abandonada, token expirado ou app fechado sem 'Fechar'.
    """
    user_id, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
    if error:
        return error
    if user_type != 'restaurant':
        return jsonify({"status": "error", "error": "Unauthorized"}), 403

    with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
        cur.execute(
            """UPDATE restaurant_profiles
               SET last_heartbeat = NOW()
               WHERE user_id = %s
               RETURNING is_open""",
            (user_id,),
        )
        row = cur.fetchone()
        conn.commit()
    if not row:
        return jsonify({"status": "error", "error": "Profile not found"}), 404
    return jsonify({"status": "success", "data": {"is_open": row["is_open"]}}), 200


@restaurant_bp.route('/upload-logo', methods=['POST'])
def upload_logo():
    conn = None
    try:
        user_id, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
        if error:
            return error
        if user_type != 'restaurant':
            return jsonify({"status": "error", "error": "Unauthorized"}), 403
        
        if 'logo' not in request.files:
            return jsonify({"status": "error", "error": "No file provided"}), 400

        file = request.files['logo']
        if not file.filename:
            return jsonify({"status": "error", "error": "Empty filename"}), 400

        allowed_extensions = ['.jpg', '.jpeg', '.png', '.gif']
        file_ext = os.path.splitext(file.filename)[1].lower()
        if file_ext not in allowed_extensions:
            return jsonify({"status": "error", "error": "Invalid file type. Only JPG, PNG and GIF allowed"}), 400

        unique_filename = f"{user_id}_{str(uuid.uuid4())}{file_ext}"
        
        # ⚠️ utils/storage: a chave de serviço vai em toda chamada. O cliente
        # Supabase carrega sessão que vira `authenticated` depois de um login
        # no mesmo worker, e este bucket NÃO tem política de INSERT.
        public_url = storage_upload("logos", unique_filename, file.read(),
                                    content_type=file.mimetype)
        
        conn = get_db_connection()
        if not conn:
            return jsonify({"status": "error", "error": "Database connection failed"}), 500
            
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE restaurant_profiles SET logo_url = %s WHERE user_id = %s RETURNING logo_url",
                (public_url, user_id)
            )
            updated_row = cur.fetchone()
            if not updated_row:
                return jsonify({"status": "error", "error": "Restaurant profile not found"}), 404
                
            conn.commit()
            return jsonify({
                "status": "success", 
                "data": {
                    "logo_url": public_url,
                    "message": "Logo uploaded successfully"
                }
            })
    
    except Exception as e:
        if conn:
            conn.rollback()
        traceback.print_exc()
        return jsonify({"status": "error", "error": str(e)}), 500
    finally:
        if conn:
            conn.close()


@restaurant_bp.route('/payouts', methods=['GET'])
def get_my_payouts():
    """GET /api/restaurant/payouts — repasses do proprio restaurante autenticado.

    A pagina Financeiro do app do restaurante chamava /api/admin/payouts, que
    e admin-only e sempre retornava 403 -- saldo/proximo repasse/historico
    ficavam permanentemente vazios. Este endpoint devolve os mesmos dados,
    mas escopados ao restaurante do token (sem acesso a dados de terceiros).
    """
    conn = None
    try:
        user_id, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
        if error:
            return error
        if user_type != 'restaurant':
            return jsonify({"status": "error", "error": "Acesso negado."}), 403

        conn = get_db_connection()
        if not conn:
            return jsonify({"status": "error", "error": "Erro de conexão com banco de dados"}), 500

        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("SELECT id FROM restaurant_profiles WHERE user_id = %s", (user_id,))
            profile = cur.fetchone()
            if not profile:
                return jsonify({"status": "error", "error": "Perfil de restaurante não encontrado."}), 404
            restaurant_id = profile['id']

            limit = min(int(request.args.get('limit') or 20), 100)

            cur.execute("""
                SELECT id, period_start, period_end, total_gross, commission_fee,
                       total_net, status, payment_method, payment_ref, created_at, updated_at
                  FROM payouts
                 WHERE partner_type = 'restaurant' AND partner_id = %s
              ORDER BY created_at DESC
                 LIMIT %s
            """, (restaurant_id, limit))
            rows = [dict(r) for r in cur.fetchall()]
            for r in rows:
                for key in ('period_start', 'period_end', 'created_at', 'updated_at'):
                    if r.get(key) and hasattr(r[key], 'isoformat'):
                        r[key] = r[key].isoformat()

            pending_rows = [r for r in rows if r['status'] in ('pending', 'pending_transfer')]
            balance_payouts = sum(float(r['total_net'] or 0) for r in pending_rows)
            next_payout_date = min((r['period_end'] for r in pending_rows), default=None) if pending_rows else None

            # Pendente REAL: pedidos entregues que ainda NAO entraram em nenhum
            # repasse (restaurant_payout_id IS NULL). Usa o valor_repassado_restaurante
            # ja gravado no pedido (exato, sem recalcular comissao). Assim o "A
            # Receber" sobe na hora que o pedido e entregue, sem esperar o
            # scheduler das 6h fechar o repasse.
            cur.execute("""
                SELECT COALESCE(SUM(valor_repassado_restaurante), 0) AS total,
                       COUNT(*) AS cnt
                  FROM orders
                 WHERE restaurant_id = %s
                   AND status = 'delivered'
                   AND restaurant_payout_id IS NULL
                   AND valor_repassado_restaurante IS NOT NULL
            """, (restaurant_id,))
            prow = cur.fetchone()
            pending_orders_total = float(prow['total'] or 0)
            pending_orders_count = int(prow['cnt'] or 0)

            # Total a receber = repasses ja gerados e nao pagos + pedidos entregues
            # ainda nao fechados (conjuntos disjuntos: os do payout tem payout_id).
            a_receber = balance_payouts + pending_orders_total

            cur.execute("""
                SELECT COALESCE(SUM(total_net), 0) AS month_total
                  FROM payouts
                 WHERE partner_type = 'restaurant' AND partner_id = %s
                   AND status = 'paid'
                   AND date_trunc('month', updated_at AT TIME ZONE 'America/Sao_Paulo')
                       = date_trunc('month', now() AT TIME ZONE 'America/Sao_Paulo')
            """, (restaurant_id,))
            month_total = float(cur.fetchone()['month_total'] or 0)

            # Dívida de comissão: só existe em loja de ENTREGA PRÓPRIA que
            # aceita dinheiro. Nesses pedidos o motoboy dela recolhe tudo, então
            # a comissão da Inksa vira dívida — abatida do próximo repasse
            # online. Sem isso o parceiro veria "A Receber" cheio e levaria um
            # susto quando o PIX viesse menor.
            cur.execute(
                "SELECT COALESCE(commission_debt, 0) AS divida FROM restaurant_profiles WHERE id = %s",
                (restaurant_id,))
            commission_debt = float((cur.fetchone() or {}).get('divida') or 0)

            # PEDIDO A PEDIDO — de onde o "A Receber" saiu.
            #
            # A tela mostrava só o total. Extrato que o parceiro nao consegue
            # conferir vira desconfianca, e desconfianca com dinheiro nao volta
            # atras. Vai no MESMO endpoint que a pagina ja chama: lista separada
            # custaria outra ida ao banco (~177ms) so pra desenhar a mesma tela.
            #
            # ⚠️ O vinculo pedido→repasse e payout_items, filtrado por
            # partner_type='restaurant'. Sem esse filtro apareceria o repasse do
            # ENTREGADOR do mesmo pedido (sao 24 itens pra 20 pedidos).
            cur.execute("""
                SELECT o.id,
                       o.numero,
                       o.created_at,
                       o.completed_at,
                       o.total_amount,
                       o.delivery_fee,
                       o.valor_repassado_restaurante,
                       o.comissao_plataforma,
                       o.status,
                       o.payment_method,
                       rep.status     AS payout_status,
                       rep.paid_at    AS payout_paid_at,
                       rep.net_amount AS payout_net
                  FROM orders o
                  LEFT JOIN LATERAL (
                        SELECT pi.net_amount, pay.status,
                               COALESCE(pay.payment_date, pay.completed_at) AS paid_at
                          FROM payout_items pi
                          JOIN payouts pay ON pay.id = pi.payout_id
                         WHERE pi.order_id = o.id
                           AND pi.partner_type::text = 'restaurant'
                         ORDER BY pi.created_at DESC
                         LIMIT 1
                  ) rep ON TRUE
                 WHERE o.restaurant_id = %s
                   AND o.status = 'delivered'
                 ORDER BY o.created_at DESC
                 LIMIT %s
            """, (restaurant_id, limit))
            pedidos_rows = cur.fetchall()

            return jsonify({
                "status": "success",
                "balance": round(a_receber, 2),
                "a_receber": round(a_receber, 2),
                "commission_debt": round(commission_debt, 2),
                "a_receber_liquido": round(max(0.0, a_receber - commission_debt), 2),
                "pendente_pedidos": round(pending_orders_total, 2),
                "pendente_pedidos_count": pending_orders_count,
                "next_payout_date": next_payout_date,
                "month_total": round(month_total, 2),
                "payouts": [
                    {
                        "id": str(r['id']),
                        "date": r.get('updated_at') if r['status'] == 'paid' else r.get('period_end'),
                        "amount": float(r['total_net'] or 0),
                        "status": r['status'],
                        "reference": r.get('payment_ref'),
                    }
                    for r in rows
                ],
                "pedidos": [
                    {
                        "id": str(r['id']),
                        # Sem `numero` a tela cai no pedaco do uuid
                        # ("#4BFF3AC8") -- justamente o que ninguem consegue
                        # ditar no telefone. Ver utils/pedidoNumero.js.
                        "numero": r.get('numero'),
                        "created_at": r.get('created_at'),
                        "completed_at": r.get('completed_at'),
                        "total_amount": float(r['total_amount'] or 0),
                        "delivery_fee": float(r['delivery_fee'] or 0),
                        "liquido": float(r['valor_repassado_restaurante'] or 0),
                        "comissao": float(r['comissao_plataforma'] or 0),
                        "payment_method": r.get('payment_method'),
                        # None = entregue mas ainda nao entrou em repasse nenhum.
                        "payout_status": r.get('payout_status'),
                        "payout_paid_at": r.get('payout_paid_at'),
                        "payout_net": (float(r['payout_net']) if r.get('payout_net') is not None else None),
                    }
                    for r in pedidos_rows
                ],
            }), 200

    except Exception as e:
        traceback.print_exc()
        return jsonify({"status": "error", "error": str(e)}), 500
    finally:
        if conn:
            conn.close()


# ─────────────────────────────────────────────────────────────────────────────
# NÚMEROS DA CAMPANHA (sorteio) — mesma rota do app do Cliente, outro público.
# Com a campanha desligada devolve `ligada: false`, e a tela não aparece.
# ─────────────────────────────────────────────────────────────────────────────
@restaurant_bp.route('/rifa', methods=['GET'])
def restaurant_rifa():
    user_id, _tipo, erro = get_user_id_from_token(request.headers.get('Authorization'))
    if erro:
        return jsonify({"status": "error", "error": "Não autorizado"}), 401
    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "error": "Banco indisponível"}), 500
    try:
        from ..logic.rifa import meus_numeros_por_user, garantir_cadastro_por_user
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            # Mesmo tratamento do app do Cliente: o número de boas-vindas sai
            # aqui em vez de esperar os 15 min do scheduler. Commit só quando
            # houve concessão — ver garantir_cadastro_por_user.
            if garantir_cadastro_por_user(cur, 'parceiro', user_id) > 0:
                conn.commit()
            return jsonify({"status": "success",
                            "data": meus_numeros_por_user(cur, 'parceiro', user_id)}), 200
    finally:
        try: conn.close()
        except Exception: pass
