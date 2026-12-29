
from flask import Blueprint, request, jsonify
from flask_cors import CORS
import logging
from ..utils.helpers import get_db_connection
from ..utils.platform_settings import get_settings
# A conta do percurso mora em utils/area_entrega: o fechamento do pedido
# precisa dela também, e rota não é lugar de regra compartilhada.
from ..utils.area_entrega import distancia_de_rua
from ..utils.frete import faixas_validas

# Configuração do logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

delivery_calculator_bp = Blueprint('delivery_calculator', __name__)
CORS(delivery_calculator_bp)  # Habilita CORS para este blueprint


@delivery_calculator_bp.before_request
def handle_preflight():
    """Handle CORS preflight requests"""
    if request.method == "OPTIONS":
        response = jsonify()
        response.headers.add("Access-Control-Allow-Origin", "*")
        response.headers.add("Access-Control-Allow-Headers", "Content-Type,Authorization")
        response.headers.add("Access-Control-Allow-Methods", "GET,PUT,POST,DELETE,OPTIONS")
        return response

def _peso_do_carrinho(itens):
    """Peso total do carrinho, lido do CATÁLOGO. Devolve float (kg).

    O peso vem do catálogo, nunca do que o app enviou: peso que o cliente
    manda é frete que o cliente escolhe.

    Falhou? Devolve 0 e loga com stack. Um erro aqui não pode impedir a pessoa
    de ver o frete — mas ELE NÃO PODE SER MUDO: peso 0 significa "cobra sem
    adicional de carga", e um pedido de 120 kg saindo com frete de bicicleta
    não tem sintoma nenhum na tela. Já aconteceu duas vezes; por isso o
    exc_info.
    """
    import psycopg2.extras
    from ..utils.carga import peso_do_pedido
    from ..utils.helpers import get_db_connection

    if not itens:
        return 0.0

    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            logger.warning("Sem banco pra ler o peso do carrinho — frete sem adicional")
            return 0.0
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            return float(peso_do_pedido(cur, itens) or 0)
    except Exception:
        logger.warning("Peso do carrinho não lido — frete sem adicional de carga",
                       exc_info=True)
        return 0.0
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


def _dados_do_restaurante(restaurant_id):
    """Dados da loja necessários pro frete. Devolve dict ou None.

    ISTO LIA PELO REST DO SUPABASE (supabase.table) E QUEBROU EM PRODUÇÃO.
    Em 04/09/2026 o caminho REST parou de responder — login (GoTrue) e SQL
    direto seguiram funcionando, só o PostgREST caiu pro backend. Resultado:
    /calculate_fee devolvia 500, e sem frete NÃO FECHA PEDIDO. O catálogo
    continuou no ar porque public_restaurants.py lê por SQL, o que deixou a
    falha invisível na home e visível só no carrinho.

    A lição não é "o REST estava fora do ar naquele dia": é que o caminho do
    dinheiro não pode depender de um serviço a mais quando o mesmo dado está a
    um SELECT de distância. Toda a criação de pedido (payment.py, orders.py)
    já lia por SQL; o frete era a única peça do checkout pendurada no REST.
    """
    import uuid as _uuid
    import psycopg2.extras

    # id inválido vira "não encontrado", não exceção: o ::uuid do Postgres
    # levantaria erro e devolveria 500 pra uma entrada que é só lixo.
    try:
        _uuid.UUID(str(restaurant_id))
    except (ValueError, AttributeError, TypeError):
        return None

    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            return None
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("""
                SELECT latitude, longitude, delivery_type, delivery_fee,
                       restaurant_name, own_delivery_radius_km, delivery_fee_tiers
                  FROM public.restaurant_profiles
                 WHERE id = %s::uuid
            """, (str(restaurant_id),))
            row = cur.fetchone()
            return dict(row) if row else None
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


@delivery_calculator_bp.route('/calculate_fee', methods=['POST', 'OPTIONS'])
def calculate_delivery_fee():
    """Calcula a taxa de entrega baseada no restaurante e localização do cliente"""
    try:
        logger.info("=== INÍCIO calculate_delivery_fee ===")
        
        if request.method == 'OPTIONS':
            return handle_preflight()
        
        data = request.get_json()
        logger.info(f"Dados recebidos: {data}")
        
        # Validação dos dados de entrada
        restaurant_id = data.get('restaurant_id')
        client_latitude = data.get('client_latitude') 
        client_longitude = data.get('client_longitude')
        # Itens do carrinho: só pra saber o PESO. O adicional de carga
        # (carro/utilitário) tem que entrar aqui, no checkout, porque é aqui
        # que o cliente vê o preço — depois de fechado, mudar frete é quebrar
        # combinado.
        itens_carrinho = data.get('items') or data.get('itens') or []
        
        if not restaurant_id:
            logger.warning("restaurant_id não fornecido")
            return jsonify({
                "status": "error",
                "error": "restaurant_id é obrigatório"
            }), 400
        
        if not client_latitude or not client_longitude:
            logger.warning("Coordenadas do cliente não fornecidas")
            return jsonify({
                "status": "error", 
                "error": "Coordenadas do cliente são obrigatórias"
            }), 400

        # Buscar dados do restaurante
        logger.info(f"Buscando restaurante: {restaurant_id}")
        
        restaurant_data = _dados_do_restaurante(restaurant_id)

        if not restaurant_data:
            logger.error(f"Restaurante não encontrado: {restaurant_id}")
            return jsonify({
                "status": "error",
                "error": "Restaurante não encontrado"
            }), 404

        logger.info(f"Dados do restaurante: {restaurant_data}")
        
        delivery_type = restaurant_data.get('delivery_type', 'platform')
        distance_km = 0.0
        delivery_fee = 0.0
        calculation_method = ""

        # Calcular taxa baseada no tipo de entrega
        if delivery_type == 'own':
            # Restaurante faz própria entrega. A taxa é fixa, a menos que a loja
            # tenha cadastrado faixas por distância (mais abaixo). Com taxa fixa o
            # raio é uma trava de dinheiro — sem ela, um pedido a 30 km continuaria
            # custando o mesmo pra ele.
            # A listagem já esconde a loja fora do raio, mas link direto pro
            # cardápio pula a listagem; aqui é a barreira que vale.
            raio = restaurant_data.get('own_delivery_radius_km')
            r_lat = restaurant_data.get('latitude')
            r_lon = restaurant_data.get('longitude')

            # A loja pode cobrar por faixa de distância em vez de um valor único.
            # A última faixa é também um teto de área: ela diz até onde a loja vai.
            # Com raio declarado também, vale o MENOR dos dois, pela mesma razão de
            # sempre — o teto mais apertado é o que a loja consegue cumprir.
            faixas = faixas_validas(restaurant_data.get('delivery_fee_tiers'))
            teto = faixas[-1]['ate_km'] if faixas else None
            if raio:
                teto = float(raio) if teto is None else min(teto, float(raio))

            if teto and r_lat and r_lon:
                # Entrega própria: o raio da loja também passa a valer sobre
                # o percurso, não sobre a linha reta. Senão a loja diz "atendo
                # até 3 km" e o entregador dela roda 4,2.
                distance_km = distancia_de_rua(
                    float(r_lat), float(r_lon),
                    float(client_latitude), float(client_longitude)
                )
                if distance_km > teto:
                    logger.info(
                        f"Fora do raio próprio: {distance_km:.2f} km > {teto:.2f} km")
                    return jsonify({
                        "status": "error",
                        "error": "fora_da_area",
                        "message": (
                            f"{restaurant_data.get('restaurant_name') or 'Esta loja'} entrega "
                            f"até {teto:.0f} km e seu endereço está a "
                            f"{distance_km:.1f} km."
                        ),
                    }), 200

            faixa = None
            if faixas and teto and r_lat and r_lon:
                # Mesmas condições do bloco acima, que é quem calculou distance_km.
                # Testar `distance_km` direto mandaria a distância 0,00 (cliente na
                # porta da loja) para a taxa fixa em vez da primeira faixa.
                faixa = next((f for f in faixas if distance_km <= f['ate_km']), None)

            if faixa:
                delivery_fee = faixa['valor']
                calculation_method = f"Faixa da loja: até {faixa['ate_km']:g} km"
                logger.info(
                    f"Entrega própria por faixa: {distance_km:.2f} km -> R$ {delivery_fee}")
            else:
                delivery_fee = float(restaurant_data.get('delivery_fee') or 0.0)
                calculation_method = "Taxa fixa do restaurante"
                logger.info(f"Entrega própria: R$ {delivery_fee}")
            
        elif delivery_type == 'platform':
            # Plataforma calcula baseado na distância (lê do platform_settings com cache)
            s = get_settings()
            fixed_fee = float(s["fixed_delivery_fee"])
            per_km_fee = float(s["per_km_delivery_fee"])
            free_threshold = float(s["free_delivery_threshold_km"])

            restaurant_latitude = restaurant_data.get('latitude')
            restaurant_longitude = restaurant_data.get('longitude')

            # LOJA SEM COORDENADA NÃO TEM FRETE — RECUSA, NÃO INVENTA.
            #
            # Aqui havia um fail-open: sem coordenada, cobrava a taxa base e
            # devolvia status "success". Parecia gentil ("não quebra o
            # carrinho") e era pior que quebrar:
            #
            #  • cotava o MESMO valor para qualquer distância — o cliente a
            #    300 km via R$ 7,00 igual ao vizinho da esquina;
            #  • pulava a trava de raio logo abaixo, que existe justamente
            #    por causa dos pedidos São Paulo → Nova Iguaçu de agosto;
            #  • devolvia entregadores_capazes = null, então a trava de
            #    "existe alguém que consegue levar" não avaliava nada;
            #  • e o pedido nasceria sem origem: o entregador retira ONDE?
            #
            # É o mesmo erro que o "R$ 5 padrão" do orderService cometia, e a
            # lição está escrita lá: nunca inventar um preço. Sem endereço da
            # loja, a resposta certa é dizer que não dá.
            #
            # Devolve HTTP 200 com código de erro, no mesmo formato do
            # 'fora_da_area', porque é recusa de negócio e não falha técnica.
            if not restaurant_latitude or not restaurant_longitude:
                logger.warning(
                    "Frete recusado: restaurante %s (%s) não tem coordenadas cadastradas",
                    restaurant_data.get('restaurant_name'), restaurant_id)
                return jsonify({
                    "error": "loja_sem_endereco",
                    "message": "Esta loja ainda não cadastrou o endereço, então não "
                               "dá para calcular a entrega. Já avisamos o restaurante.",
                    "restaurant_name": restaurant_data.get('restaurant_name'),
                }), 200
            else:
                # Calcular distância
                distance_km = distancia_de_rua(
                    float(restaurant_latitude), float(restaurant_longitude),
                    float(client_latitude), float(client_longitude),
                    settings=s,
                )
                logger.info(f"Distância calculada: {distance_km} km")

                # RAIO DA PLATAFORMA — a trava que faltava aqui.
                #
                # O ramo 'own' logo acima já recusava fora da área; o
                # 'platform' seguia direto pra conta taxa base + km × preço,
                # sem teto. Em 13 e 15/08/2026 isso produziu dois pedidos de
                # São Paulo pra Nova Iguaçu: 331,74 km, frete de R$ 501,10,
                # com o raio configurado em 50 km. Um gerou cobrança PIX de
                # R$ 553,10.
                from ..utils.area_entrega import verificar_area
                _ok, _area = verificar_area(
                    restaurant_latitude, restaurant_longitude,
                    client_latitude, client_longitude,
                    delivery_type='platform',
                    settings=s,
                    nome_loja=restaurant_data.get('restaurant_name'),
                )
                if not _ok:
                    logger.info("Fora do raio da plataforma: %.2f km > %.2f km",
                                _area["distancia_km"], _area["raio_km"])
                    return jsonify({
                        "status": "error",
                        "error": _area["error"],
                        "message": _area["message"],
                    }), 200

                # A conta mora em utils/frete.py porque o FECHAMENTO do pedido
                # refaz a mesma conta pra não confiar no que o app mandou. Duas
                # cópias divergiriam — e a divergência apareceria como frete
                # errado cobrado do cliente ou pago ao entregador.
                from ..utils.frete import calcular_frete
                peso_carrinho = _peso_do_carrinho(itens_carrinho)
                delivery_fee, calculation_method = calcular_frete(
                    distance_km, peso_carrinho, s)

            logger.info(f"Taxa calculada: R$ {delivery_fee}")
        
        else:
            logger.error(f"Tipo de entrega inválido: {delivery_type}")
            return jsonify({
                "status": "error",
                "error": "Tipo de entrega inválido"
            }), 400
        
        # Arredondar valores
        delivery_fee = round(delivery_fee, 2)
        distance_km = round(distance_km, 2)
        
        # Loja de entrega própria não depende de entregador da plataforma.
        _peso_resp = float(locals().get('peso_carrinho') or 0)
        if delivery_type == 'own':
            _cap_total, _cap_online = None, None
        else:
            from ..utils.carga import contar_capazes
            # `distance_km` aqui ja e o PERCURSO (haversine x fator de rua),
            # que e a mesma medida que a trava de alcance usa.
            _cap_total, _cap_online = contar_capazes(
                _peso_resp, restaurant_data.get('latitude'),
                restaurant_data.get('longitude'), s,
                distancia_km=distance_km)
            # Cliente montando carrinho e NINGUÉM online: deixa o sinal pro
            # scheduler chamar os entregadores antes do pedido existir.
            # Só ANOTA — não envia, não consulta banco. O envio aqui dentro
            # custaria o tempo do FCM no caminho crítico do checkout.
            # `_cap_total` zero é estrutural e não vale aviso.
            if _cap_total and not _cap_online:
                from ..utils.acordar_entregador import registrar_carrinho_sem_entregador
                registrar_carrinho_sem_entregador(
                    _peso_resp, restaurant_data.get('latitude'),
                    restaurant_data.get('longitude'), distance_km)

        result = {
            "status": "success",
            "data": {
                "delivery_fee": delivery_fee,
                "delivery_distance_km": distance_km,
                "delivery_type": delivery_type,
                "calculation_method": calculation_method,
                "restaurant_name": restaurant_data.get('restaurant_name', ''),
                "message": "Cálculo de frete realizado com sucesso",
                # Quem consegue levar este peso. Vai junto do frete porque o
                # carrinho já faz esta chamada e os dois dependem do MESMO
                # peso — separar em outra rota criaria a chance de divergirem.
                "peso_total_kg": _peso_resp,
                "entregadores_capazes": _cap_total,
                "entregadores_online": _cap_online
            }
        }
        
        logger.info(f"Resultado final: {result}")
        return jsonify(result), 200

    except ValueError as e:
        logger.error(f"Erro de validação: {e}")
        return jsonify({
            "status": "error",
            "error": "Dados inválidos fornecidos"
        }), 400
        
    except Exception as e:
        logger.error(f"Erro inesperado ao calcular frete: {e}", exc_info=True)
        return jsonify({
            "status": "error", 
            "error": "Erro interno ao calcular o frete"
        }), 500

@delivery_calculator_bp.route('/test', methods=['GET'])
def test_delivery_calculator():
    """Endpoint de teste para verificar se o serviço está funcionando"""
    s = get_settings()
    return jsonify({
        "status": "success",
        "message": "Serviço de cálculo de frete funcionando",
        "config": {
            "fixed_fee": float(s["fixed_delivery_fee"]),
            "free_threshold_km": float(s["free_delivery_threshold_km"]),
            "per_km_fee": float(s["per_km_delivery_fee"]),
        }
    }), 200
