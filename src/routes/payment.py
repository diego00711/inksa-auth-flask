# src/routes/payment.py - VERSÃO COM LOGS DETALHADOS PARA DIAGNÓSTICO

from flask import Blueprint, request, jsonify, current_app
import mercadopago
from supabase import create_client, Client
import os
import re
import logging
import hmac
import hashlib
import gevent
import sentry_sdk
from mercadopago.config import RequestOptions

# Configuração do logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

# Helpers de cálculo (admin-configuráveis via platform_settings)
from ..utils.platform_settings import calculate_courier_payout, calculate_platform_commission
from ..utils.precos import preco_vigente
from ..utils.helpers import get_user_id_from_token, supabase_admin
from .orders import generate_verification_code
from ..utils.coupons import (evaluate_coupon, consume_coupon, contar_usos_do_cliente,
                             reserva_do_cliente, precos_para_o_cupom)
from ..utils import asaas
from ..utils.gateway import payment_provider
# Import na MESMA edição do uso. Este arquivo cria pedido em DUAS funções
# (online e cartão) e a baixa tem que estar nas duas — ver utils/estoque.py.
from ..utils.estoque import baixar as baixar_estoque
from src.extensions import limiter

# Criação do Blueprint
mp_payment_bp = Blueprint('mp_payment_bp', __name__)

# Cliente Supabase: reusa o supabase_admin compartilhado (helpers), NAO cria um
# proprio. Antes, este arquivo montava seu proprio cliente lendo
# SUPABASE_SERVICE_ROLE_KEY *antes* de SUPABASE_SERVICE_KEY. No Render essas duas
# envs divergem: SUPABASE_SERVICE_KEY tem a service_role correta (o resto do
# backend usa e funciona), mas SUPABASE_SERVICE_ROLE_KEY tem uma chave que NAO
# bypassa RLS. Resultado: o INSERT do pedido batia em "violates row-level
# security policy for table orders" (500) so aqui, no fluxo de pagamento,
# enquanto todo o resto funcionava. Usar o mesmo cliente elimina a divergencia.
supabase_client = supabase_admin
if supabase_client is None:
    logging.error("ERRO: supabase_admin não inicializado (ver SUPABASE_SERVICE_KEY em helpers).")

_SUPABASE_SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_KEY")


def _peso_do_pedido_servidor(itens):
    """Peso total do pedido, do catálogo. 0 quando não dá pra saber.

    Existe separado porque o peso tem DOIS usos e só um estava coberto: ele
    entra no frete (adicional de carga) e precisa ser GRAVADO no pedido, senão
    o filtro de veículo do despacho — que faz COALESCE(peso_total_kg, 0) — lê
    zero e oferta 120 kg pra quem está de bicicleta.
    """
    if not itens:
        return 0.0
    conn = None
    try:
        import psycopg2.extras
        from ..utils.carga import peso_do_pedido
        from ..utils.helpers import get_db_connection
        conn = get_db_connection()
        if not conn:
            return 0.0
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            return float(peso_do_pedido(cur, itens) or 0)
    except Exception:
        logging.warning("Peso do pedido não lido no fechamento", exc_info=True)
        return 0.0
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


def _restrito_por_idade(itens):
    """O pedido tem item que exige maioridade? Lido do CATÁLOGO.

    Mesmo motivo do peso logo acima: se o servidor acreditasse no payload,
    bastaria um POST com a marca falsa pra sumir com o aviso ao cliente e com
    a instrução de conferir documento na tela do entregador. Ver utils/idade.py.

    False quando não dá pra apurar — marcar pedido comum como restrito faria
    o entregador pedir documento pra quem comprou pizza.
    """
    if not itens:
        return False
    conn = None
    try:
        import psycopg2.extras
        from ..utils.idade import pedido_restrito
        from ..utils.helpers import get_db_connection
        conn = get_db_connection()
        if not conn:
            return False
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            return bool(pedido_restrito(cur, itens))
    except Exception:
        logging.warning("Restrição de idade não apurada no fechamento", exc_info=True)
        return False
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


def _zerar_carrinho(client_profile_id):
    """Zera a foto do carrinho assim que o pedido é gravado.

    Antes isto dependia do app mandar o próximo heartbeat (a cada 2 min) com
    o carrinho já vazio. Só que o comportamento normal depois de pedir é
    LARGAR O CELULAR — app em segundo plano, Android congela o timer, o
    heartbeat não sai. O carrinho ficava com os itens e a data velha, e a
    pessoa entrava na lista de "carrinho abandonado" logo depois de ter
    comprado.

    Com o lembrete automático isso deixaria de ser um caso raro e viraria
    sistemático: comprou, largou o celular, e 20 min depois recebe "você
    esqueceu seu carrinho". Zerar aqui é autoritativo — não depende de o app
    avisar nada.

    Nunca levanta: falhar aqui não pode derrubar um pedido que já foi pago.
    """
    if not client_profile_id:
        return
    try:
        supabase_client.table('client_profiles').update({
            'cart_items_count': 0,
            'cart_value': 0,
            'cart_updated_at': None,
        }).eq('id', str(client_profile_id)).execute()
    except Exception:
        logging.warning("Não deu pra zerar o carrinho de %s", client_profile_id,
                        exc_info=True)


def _recusa_sem_veiculo(dados_pedido):
    """(mensagem, peso) quando NINGUÉM comporta a carga. (None, peso) se ok.

    A trava mora aqui porque existem DOIS caminhos que gravam pedido — o
    online/dinheiro e o cartão transparente — e proteger só um deixa uma porta
    aberta com o agravante de parecer resolvida. Foi o que aconteceu com o
    frete e com o cupom nesta mesma semana.

    Só o caso ESTRUTURAL recusa: ninguém cadastrado com veículo suficiente no
    raio da loja. "Tem capaz mas está offline" NÃO recusa — enquanto a loja
    prepara, a pessoa pode entrar, e barrar aí seria perder venda boa.

    Fail-open em qualquer erro: derrubar venda legítima por causa de uma
    consulta que piscou é pior que o problema que isto evita.
    """
    try:
        peso = _peso_do_pedido_servidor(dados_pedido.get('itens') or [])
        if peso <= 0:
            return (None, peso)

        from ..utils.carga import contar_capazes, veiculo_minimo
        from ..utils.platform_settings import get_settings as _gs

        r = supabase_client.table('restaurant_profiles').select(
            'latitude, longitude, delivery_type').eq(
            'id', str(dados_pedido.get('restaurant_id'))).limit(1).execute()
        if not r.data:
            return (None, peso)
        loja = r.data[0]

        # Loja de entrega própria leva com o veículo dela.
        if (loja.get('delivery_type') or 'platform') == 'own':
            return (None, peso)

        capaz, _online = contar_capazes(
            peso, loja.get('latitude'), loja.get('longitude'), _gs())
        # None = não deu pra checar. Não bloqueia.
        if capaz != 0:
            return (None, peso)

        vm = veiculo_minimo(peso)
        rotulo = vm[1] if vm else 'um veículo maior'
        logging.warning("⛔ Pedido recusado: %.0f kg exige %s e ninguém cadastrado comporta.",
                        peso, rotulo)
        return (
            f"Este pedido pesa {peso:.0f} kg e precisa de {rotulo}. Ainda não temos "
            "esse veículo na sua região — tire alguns itens ou divida em dois pedidos.",
            peso,
        )
    except Exception:
        logging.warning("Checagem de entregador capaz falhou — pedido segue", exc_info=True)
        return (None, 0.0)

def _frete_do_servidor(dados_pedido):
    """Refaz a conta do frete no servidor. None quando não dá pra saber.

    POR QUE ISTO EXISTE. O `delivery_fee` chegava do app e era gravado como
    veio — nos TRÊS lugares que usam frete: o total cobrado, o repasse do
    entregador e a margem da plataforma. Bastava um POST com
    `delivery_fee: 0` (e criar conta de cliente é livre) pra fechar pedido com
    frete zero. Quem pagava era o ENTREGADOR, que recebe o frete menos a taxa
    de administração — e ele só descobriria depois de ter rodado.

    O preço dos ITENS já era revalidado do cardápio. O frete era a única peça
    que o app mandava e o servidor acreditava.

    Usa `utils/frete.calcular_frete`, a MESMA função da cotação do carrinho —
    duas contas separadas divergiriam, e a divergência apareceria como frete
    errado cobrado ou pago.

    Devolve (frete, distancia_km) — a distância é o PERCURSO, e quem chama
    grava ela no pedido. Antes o pedido guardava a distância que o APP mandou,
    sem ninguém conferir; é ela que a trava de alcance por veículo consulta
    depois, e trava que consulta número do cliente não é trava.

    Qualquer dos dois vem None quando não há como recalcular: loja de entrega
    própria com taxa própria, coordenada faltando, erro de leitura. Fail-open
    aqui é deliberado — derrubar o checkout de um cliente legítimo por causa de
    um cadastro incompleto é pior que cobrar o frete errado num pedido, que é
    reparável.

    ⚠️ MEDE PERCURSO, NÃO LINHA RETA. Até 31/08/2026 esta função usava
    haversine cru enquanto o carrinho cotava com `distancia_de_rua` (linha reta
    × fator de rua, hoje 1,3). O servidor calculava ~30%% a menos em TODA
    entrega, então a comparação "o servidor cobraria mais?" praticamente nunca
    disparava: dava pra fechar pedido com frete até 30%% abaixo do certo sem a
    trava reclamar. A proteção contra frete ZERO continuava valendo — foi por
    isso que passou despercebido.
    """
    rid = dados_pedido.get('restaurant_id')
    cli_lat = dados_pedido.get('client_latitude')
    cli_lng = dados_pedido.get('client_longitude')
    if not rid or cli_lat is None or cli_lng is None:
        return (None, None)
    try:
        from ..utils.area_entrega import distancia_de_rua as _percurso
        from ..utils.frete import calcular_frete
        from ..utils.platform_settings import get_settings

        r = supabase_client.table('restaurant_profiles').select(
            'latitude, longitude, delivery_type, delivery_fee'
        ).eq('id', str(rid)).limit(1).execute()
        if not r.data:
            return (None, None)
        loja = r.data[0]

        # Entrega própria: a taxa é da LOJA, não da plataforma. O valor dela é
        # autoritativo do mesmo jeito — só não passa pela fórmula.
        if (loja.get('delivery_type') or 'platform') == 'own':
            taxa = loja.get('delivery_fee')
            return (round(float(taxa), 2) if taxa not in (None, '') else None, None)

        _cfg = get_settings()
        d = _percurso(loja.get('latitude'), loja.get('longitude'),
                      cli_lat, cli_lng, _cfg)
        if d is None:
            return (None, None)  # loja sem coordenada: a calculadora já trata

        peso = _peso_do_pedido_servidor(dados_pedido.get('itens') or [])
        valor, _metodo = calcular_frete(d, peso, _cfg)
        return (valor, d)
    except Exception:
        logging.warning("Frete do servidor não calculado — mantendo o valor do app",
                        exc_info=True)
        return (None, None)

def _checar_area_entrega(restaurant_id, cli_lat, cli_lng):
    """Recusa pedido fora da área da loja. Devolve (fora, mensagem).

    Fail-open em erro de leitura ou coordenada ausente: a função existe pra
    barrar a distância ABSURDA, não pra derrubar checkout por cadastro
    incompleto. Quem trata restaurante sem coordenadas é a calculadora, que já
    cobra taxa base e sinaliza.
    """
    if not restaurant_id or cli_lat is None or cli_lng is None:
        return False, None
    try:
        from ..utils.area_entrega import verificar_area

        r = supabase_client.table('restaurant_profiles').select(
            'latitude, longitude, delivery_type, own_delivery_radius_km, restaurant_name'
        ).eq('id', str(restaurant_id)).limit(1).execute()
        if not r.data:
            return False, None
        loja = r.data[0]
        ok, area = verificar_area(
            loja.get('latitude'), loja.get('longitude'), cli_lat, cli_lng,
            delivery_type=loja.get('delivery_type') or 'platform',
            own_delivery_radius_km=loja.get('own_delivery_radius_km'),
            nome_loja=loja.get('restaurant_name'),
        )
        if not ok:
            logging.warning("Pedido recusado por área: %s km (raio %s km) — loja %s",
                            area["distancia_km"], area["raio_km"], restaurant_id)
            return True, area["message"]
        return False, None
    except Exception:
        logging.warning("Checagem de área falhou — deixando passar", exc_info=True)
        return False, None

# Piso de cobrança do Asaas. É regra DELES, não nossa — vale pra PIX, débito e
# crédito igualmente. Fica em env var caso mudem: ASAAS_VALOR_MINIMO.
ASAAS_VALOR_MINIMO = float(os.environ.get("ASAAS_VALOR_MINIMO", "5.00"))


def _force_service_role():
    """Re-fixa a service_role no PostgREST do cliente admin antes de escrever.

    O cliente supabase-py é compartilhado entre requisições; se outra rota fez
    sign_in de usuário (ex.: /auth/login), a sessão pode 'vazar' e o PostgREST
    passa a mandar o JWT do usuário em vez da service_role. Aí o INSERT do pedido
    bate na RLS: orders.client_id é o id do PERFIL, mas a policy de usuário exige
    auth.uid() = client_id (o auth.uid() é o user_id), então só a service_role
    consegue (policy orders_service_role_all). Isto garante esse bypass.
    """
    try:
        if _SUPABASE_SERVICE_KEY and supabase_client is not None:
            supabase_client.postgrest.auth(_SUPABASE_SERVICE_KEY)
    except Exception as e:
        logging.warning(f"Não foi possível re-fixar a service_role no PostgREST: {e}")


@mp_payment_bp.before_request
def _pin_service_role():
    """Antes de QUALQUER rota de pagamento (checkout, cartão e os webhooks
    MP/Asaas), garante a service_role no PostgREST. Todas escrevem em 'orders'
    e não podem cair na RLS (42501) por sessão poluída — em especial os webhooks,
    que confirmam o pagamento e precisam marcar o pedido como pago."""
    _force_service_role()


def verify_mp_signature(req, secret):
    """Verifica a assinatura da notificação de webhook do Mercado Pago.
    Retorna True apenas se a assinatura for válida. Retorna False em qualquer falha.
    """
    signature_header = req.headers.get('X-Signature')
    if not signature_header:
        logging.warning("⚠️ Webhook recebido SEM X-Signature — rejeitando")
        return False

    try:
        parts = {p.split('=')[0]: p.split('=')[1] for p in signature_header.split(',')}
        ts = parts.get('ts')
        signature_hash = parts.get('v1')

        if not ts or not signature_hash:
            logging.warning("⚠️ Cabeçalho X-Signature com formato inválido — rejeitando")
            return False

        notification_id = req.args.get('id')
        if not notification_id:
            json_data = req.get_json(silent=True)
            if json_data and 'data' in json_data and 'id' in json_data['data']:
                notification_id = json_data['data']['id']
            else:
                notification_id = 'id_not_found'

        manifest_string = f"id:{notification_id};ts:{ts};"

        local_signature = hmac.new(
            secret.encode(),
            msg=manifest_string.encode(),
            digestmod=hashlib.sha256
        ).hexdigest()

        is_valid = hmac.compare_digest(local_signature, signature_hash)

        if is_valid:
            logging.info("✅ Assinatura do webhook VÁLIDA!")
        else:
            logging.warning("⚠️ Assinatura do webhook INVÁLIDA — rejeitando")

        return is_valid

    except Exception as e:
        logging.error(f"❌ Erro ao validar assinatura: {e} — rejeitando por segurança")
        return False


def _get_authenticated_client_profile_id():
    """Valida o token e resolve o client_profiles.id de quem esta autenticado.
    Retorna (client_profile_id, None) em caso de sucesso, ou (None, response_de_erro).
    Nunca confia em client_id vindo do corpo da requisicao -- previne que qualquer
    pessoa com a URL crie pedidos/cobrancas em nome de outro cliente.
    """
    user_id, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
    if error:
        return None, error
    if user_type != 'client':
        return None, (jsonify({"erro": "Apenas clientes podem criar pedidos."}), 403)

    profile_result = supabase_client.table('client_profiles').select('id').eq('user_id', user_id).execute()
    if not profile_result.data:
        return None, (jsonify({"erro": "Perfil de cliente não encontrado."}), 404)
    return profile_result.data[0]['id'], None


def _restaurant_is_closed(restaurant_id) -> bool:
    """True se o restaurante existe e está FECHADO (bloquear o pedido).

    A tela do cliente só mostra o selo aberto/fechado na listagem — ela não
    impede o checkout, e o restaurante pode ter fechado (manual, por horário
    ou por falta de heartbeat) DEPOIS que o carrinho foi montado. Esta é a
    trava autoritativa no servidor.

    Fail-open: se não der pra checar (erro transitório) devolve False e deixa o
    pedido passar — melhor o restaurante recusar um pedido do que quebrar o
    checkout de todo mundo por um hiccup de banco."""
    if not restaurant_id:
        return False
    try:
        r = (supabase_client.table('restaurant_profiles')
             .select('is_open').eq('id', str(restaurant_id)).single().execute())
        return (r.data or {}).get('is_open') is False
    except Exception as e:
        logging.warning(f"⚠️ Não foi possível checar is_open do restaurante {restaurant_id}: {e}")
        return False


def _sem_entregador(restaurant_id):
    """True quando a loja é da plataforma e NÃO há ninguém para entregar.

    A tela da loja já avisa antes do carrinho, mas aviso de tela não é trava:
    o último entregador pode sair enquanto a pessoa escolhe, e link direto pro
    cardápio pula a home. Esta é a barreira autoritativa, do mesmo jeito que
    _restaurant_is_closed é para a loja fechada.

    "Ninguém para entregar" é ONLINE AGORA, sem janela de tolerância. A defesa
    contra o Android congelar o app em segundo plano já existe uma camada
    abaixo: o scheduler só desliga quem passa 30 min sem heartbeat, e nunca
    desliga quem está com entrega na mão. Empilhar outra janela aqui deixava a
    loja aceitando pedido horas depois de o último entregador sair — foi o que
    aconteceu em produção. Ver a nota em utils/carga.py.

    LOJA DE ENTREGA PRÓPRIA NÃO ENTRA AQUI: ela não usa entregador da Inksa.

    Fail-open, igual às travas vizinhas: não deu pra checar, deixa passar.
    Falha de leitura não é ausência de entregador, e derrubar o checkout de
    todo mundo por um hiccup de banco é pior que um pedido que a loja recusa.
    """
    if not restaurant_id:
        return False
    conn = None
    try:
        import psycopg2.extras
        from ..utils.helpers import get_db_connection
        from ..utils.carga import contar_capazes
        from ..utils.platform_settings import get_settings

        conn = get_db_connection()
        if not conn:
            return False
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("""SELECT latitude, longitude, delivery_type
                             FROM public.restaurant_profiles WHERE id = %s::uuid""",
                        (str(restaurant_id),))
            loja = cur.fetchone()
        if not loja:
            return False
        if (loja['delivery_type'] or 'platform') != 'platform':
            return False

        _cad, online_agora = contar_capazes(
            0, loja['latitude'], loja['longitude'], get_settings())
        if online_agora is None:
            return False
        return online_agora <= 0
    except Exception as e:
        logging.warning(f"⚠️ Não foi possível checar entregadores da loja {restaurant_id}: {e}")
        return False
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


_MSG_SEM_ENTREGADOR = (
    "Sem entregadores ativos na sua região. Nenhum entregador está em serviço "
    "agora, então não dá para fechar o pedido — tente daqui a pouco."
)


def _eh_retirada(dados, restaurant_id):
    """True quando o pedido é RETIRADA NO LOCAL e a loja de fato aceita.

    A palavra final é do SERVIDOR, nunca do app. A flag que chega do carrinho é
    um pedido, não uma ordem: quem mandasse `is_pickup: true` num pedido comum
    fecharia sem frete e pagando metade da comissão. Só vale se a loja tiver
    ligado `accepts_pickup`.

    ⚠️ FAIL-CLOSED, ao contrário de _sem_entregador e _restaurant_is_closed, que
    são fail-open de propósito. Aqui a assimetria é outra:

      • Errar para ENTREGA num pedido que era retirada: cobra um frete indevido.
        O cliente reclama na hora, a gente devolve, e ninguém fica esperando.
      • Errar para RETIRADA num pedido que era entrega: nasce sem entregador e
        sem frete, a loja prepara, e o pedido fica no balcão esperando alguém
        que nunca vai buscar. Ninguém reclama porque ninguém sabe.

    O segundo é bem pior. Na dúvida, é entrega.
    """
    quer = bool(dados.get('is_pickup') or dados.get('retirada') or dados.get('pickup'))
    if not quer or not restaurant_id:
        return False
    conn = None
    try:
        import psycopg2.extras
        from ..utils.helpers import get_db_connection
        conn = get_db_connection()
        if not conn:
            return False
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("""SELECT COALESCE(accepts_pickup, false) AS aceita
                             FROM public.restaurant_profiles WHERE id = %s::uuid""",
                        (str(restaurant_id),))
            loja = cur.fetchone()
        return bool(loja and loja['aceita'])
    except Exception as e:
        logging.warning(f"⚠️ Não foi possível confirmar retirada da loja {restaurant_id}: {e}")
        return False
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


_MSG_RETIRADA_NAO_ACEITA = (
    "Esta loja não está aceitando retirada no local agora. "
    "Volte ao carrinho e escolha entrega."
)


def _excede_limite_de_itens(restaurant_id, itens):
    """(True, mensagem) quando o pedido passa do limite de unidades da loja.

    Pensado pra mercado/supermercado: uma compra grande não cabe numa moto, e
    quem conhece o próprio catálogo é a loja. `max_order_items` NULL = sem
    limite, que é o caso de todo mundo hoje.

    Fail-open igual à trava de loja fechada: se não der pra checar, deixa
    passar — melhor a loja recusar um pedido do que derrubar o checkout de
    todo mundo por um hiccup de banco.
    """
    if not restaurant_id:
        return False, None
    try:
        unidades = sum(int(i.get('quantity') or 0) for i in (itens or []))
        if unidades <= 0:
            return False, None
        r = (supabase_client.table('restaurant_profiles')
             .select('max_order_items, restaurant_name')
             .eq('id', str(restaurant_id)).single().execute())
        limite = (r.data or {}).get('max_order_items')
        if limite and unidades > int(limite):
            nome = (r.data or {}).get('restaurant_name') or 'Esta loja'
            return True, (
                f"{nome} entrega até {int(limite)} itens por pedido "
                f"(o seu tem {unidades}). Divida em dois pedidos, por favor."
            )
        return False, None
    except Exception as e:
        logging.warning(f"⚠️ Não deu pra checar o limite de itens de {restaurant_id}: {e}")
        return False, None


def _falta_contato_ou_destino(client_profile_id, dados, eh_retirada):
    """(True, mensagem) quando o pedido não tem como ser achado nem confirmado.

    Nasceu em 21/12/2026. Alguém de fora abriu 9 contas com e-mail descartável
    e fechou 3 pedidos em dinheiro de R$ 47,90 no Burguer recanto, todos para
    "Rua das Flores, 100, Centro". O motoboy saiu, rodou e voltou sem entregar:
    a rua existe em Lages, mas fica na ÁREA INDUSTRIAL, não no Centro — e a
    loja não tinha nenhum telefone para ligar e confirmar. Quem pagou a comida
    e a viagem foi o parceiro.

    Duas exigências, e as duas valem para TODO pedido:

    1. CONTATO. 37 dos 71 clientes não tinham telefone nenhum no cadastro.
       Pedido em dinheiro sem telefone é entrega às cegas: se o endereço
       falhar, não há para quem ligar. Exigimos 10 ou 11 dígitos (fixo ou
       celular com DDD) e recusamos número de um dígito só repetido, que é o
       formato preferido de quem está inventando ("99999999999").

    2. DESTINO. Endereço escrito não basta — foi exatamente o que falhou aqui.
       Só passa com COORDENADA, que é o que o entregador de fato segue. Zero
       não conta como coordenada: zero não é nulo, e já deixou loja invisível
       por 13 dias neste mesmo banco. Também recusamos coordenada fora do
       Brasil, que denuncia dado forjado ou unidade trocada.

       Na RETIRADA não se exige destino: quem se desloca é o cliente. Mas o
       contato continua valendo, porque a loja precisa avisar que ficou pronto.

    Fail-OPEN de propósito: se a consulta ao perfil falhar, deixa passar e
    registra. Esta função protege contra pedido mal-formado, não contra o
    banco estar fora do ar — barrar venda legítima por instabilidade nossa
    custa mais caro que o problema que ela resolve.
    """
    import re

    # 1) CONTATO
    try:
        _r = (supabase_client.table('client_profiles')
                 .select('phone')
                 .eq('id', str(client_profile_id))
                 .limit(1).execute())
        _tel_cru = (_r.data[0].get('phone') if _r.data else None) or ''
    except Exception as e:
        logging.warning("⚠️ Não deu pra conferir o contato de %s: %s",
                        client_profile_id, e)
        return False, None

    _dig = re.sub(r'\D', '', str(_tel_cru))
    if len(_dig) not in (10, 11) or len(set(_dig)) == 1:
        return True, ("Para fechar o pedido, cadastre um telefone com DDD no seu "
                      "perfil. A loja precisa dele para confirmar a entrega.")

    # 2) DESTINO — só para quem recebe em casa.
    if eh_retirada:
        return False, None

    if not str(dados.get('delivery_address') or '').strip():
        return True, ("Escolha um endereço de entrega antes de finalizar o pedido.")

    try:
        _lat = float(dados.get('client_latitude'))
        _lng = float(dados.get('client_longitude'))
    except (TypeError, ValueError):
        return True, ("Não conseguimos localizar seu endereço no mapa. Abra o "
                      "endereço e confirme o ponto antes de finalizar.")

    # Zero não é coordenada, é campo vazio que passou por número.
    if _lat == 0 or _lng == 0:
        return True, ("Não conseguimos localizar seu endereço no mapa. Abra o "
                      "endereço e confirme o ponto antes de finalizar.")

    # Caixa generosa do Brasil: pega o país inteiro e recusa o resto do mundo.
    if not (-34.0 <= _lat <= 6.0 and -74.5 <= _lng <= -33.0):
        logging.warning("⛔ Coordenada fora do Brasil no pedido: %s, %s", _lat, _lng)
        return True, ("O endereço escolhido não parece válido. Selecione o "
                      "endereço pelo mapa e tente de novo.")

    return False, None


def _abaixo_do_minimo(restaurant_id, subtotal_itens):
    """(True, mensagem) quando o pedido não alcança o pedido mínimo da loja.

    A loja digita esse valor no painel dela ("Pedido Mínimo (R$)"). Até
    03/12/2026 o número era GRAVADO, DEVOLVIDO pela API e IGNORADO por todo
    mundo: três parceiros (Jean Tadei R$35, Burguer Recanto R$30, Ka Lanches
    R$22) tinham um mínimo configurado e a plataforma aceitava qualquer valor.
    Ninguém reclamou porque nenhum pedido chegou a cair abaixo — a conferência
    no banco deu 0 em 5 pedidos. Ou seja: a promessa nunca tinha sido testada,
    e ia quebrar no primeiro carrinho pequeno.

    O mínimo vale sobre os ITENS, sem o frete: é o que entra pra loja. E vale
    também na retirada — quem digitou o número estava falando do esforço da
    cozinha, não do deslocamento.

    Fail-open igual às outras travas deste arquivo: se não der pra checar,
    deixa passar. Melhor a loja recusar um pedido do que derrubar o checkout
    de todo mundo por um hiccup de banco.

    ⚠️ O subtotal aqui é o que o app mandou. Quem confere preço contra o
    cardápio é `_validar_itens_e_total`, depois — um cliente que inflasse este
    número pra furar o mínimo seria barrado lá, por divergência de preço. Esta
    trava é sobre respeitar a regra da loja, não sobre dinheiro.
    """
    if not restaurant_id:
        return False, None
    try:
        sub = float(subtotal_itens or 0)
        if sub <= 0:
            return False, None
        r = (supabase_client.table('restaurant_profiles')
             .select('minimum_order, restaurant_name')
             .eq('id', str(restaurant_id)).single().execute())
        minimo = float((r.data or {}).get('minimum_order') or 0)
        if minimo > 0 and sub < minimo:
            nome = (r.data or {}).get('restaurant_name') or 'Esta loja'
            # Vírgula SÓ nos números. Um .replace('.', ',') na frase inteira
            # comeria o ponto final e o ponto do nome da loja ("Cia. do Açaí").
            _rs = lambda v: f"{v:.2f}".replace('.', ',')
            return True, (
                f"{nome} atende pedidos a partir de R$ {_rs(minimo)} em produtos "
                f"(sem o frete). Faltam R$ {_rs(minimo - sub)} no seu carrinho."
            )
        return False, None
    except Exception as e:
        logging.warning(f"⚠️ Não deu pra checar o pedido mínimo de {restaurant_id}: {e}")
        return False, None


def _plataforma_em_manutencao() -> bool:
    """True quando o admin ligou a pausa geral (platform_maintenance_mode).

    Recusa só a CRIAÇÃO de pedido. Pedido já criado segue o fluxo normal até a
    entrega — pausar o meio do caminho deixaria cliente pago sem comida.

    Fail-open: erro na leitura = plataforma aberta. Uma falha de banco não pode
    virar apagão comercial.
    """
    try:
        from ..utils.platform_settings import get_settings
        return float(get_settings().get('platform_maintenance_mode') or 0) >= 1
    except Exception as e:
        logging.warning(f"⚠️ Não deu pra ler o modo de manutenção: {e}")
        return False


_MSG_MANUTENCAO = (
    "O Inksa está em manutenção e não está aceitando pedidos novos agora. "
    "Seu carrinho fica guardado — tente de novo em alguns minutos."
)


_RESTAURANT_CLOSED_RESPONSE = (
    # "erro" (padrão do payment.py) + "error" (o que o processResponse do app
    # cliente lê) — assim a mensagem amigável aparece de fato no toast.
    {"erro": "O restaurante fechou e não está aceitando pedidos no momento.",
     "error": "O restaurante fechou e não está aceitando pedidos no momento.",
     "error_code": "RESTAURANT_CLOSED"},
    409,
)


@mp_payment_bp.route('/pagamentos/criar_preferencia', methods=['POST'])
@limiter.limit("20 per minute")
def criar_preferencia_mercado_pago():
    logging.info("🎯 === INICIANDO CRIAÇÃO DE PREFERÊNCIA DE PAGAMENTO ===")
    try:
        client_profile_id, auth_error = _get_authenticated_client_profile_id()
        if auth_error:
            return auth_error

        sdk = current_app.mp_sdk
        if sdk is None:
            logging.error("❌ SDK do Mercado Pago não inicializado!")
            return jsonify({"erro": "Serviço de pagamento indisponível. Credenciais do Mercado Pago ausentes."}), 503

        # 🔒 PAUSA GERAL DA PLATAFORMA (interruptor do admin). Vem ANTES de
        # tudo: se o Inksa está parado, não faz sentido checar loja, frete ou
        # entregador. 503 = indisponível agora, tente de novo — o app trata
        # como aviso, não como erro do cliente.
        if _plataforma_em_manutencao():
            logging.warning("⛔ Pedido recusado: plataforma em manutenção.")
            return jsonify({"erro": _MSG_MANUTENCAO, "error": _MSG_MANUTENCAO,
                            "error_code": "PLATFORM_MAINTENANCE"}), 503

        dados_pedido = request.json
        logging.info(f"📦 Dados recebidos: {dados_pedido}")

        if not dados_pedido:
            logging.error("❌ Dados do pedido não fornecidos")
            return jsonify({"erro": "Dados do pedido não fornecidos."}), 400

        payment_method = dados_pedido.get('payment_method', 'online')
        change_for = float(dados_pedido.get('change_for') or 0)
        logging.info(f"💳 Método de pagamento: {payment_method} | Troco para: {change_for}")

        # ✅ VALIDAÇÃO DO EMAIL — apenas para pagamentos online (não em dinheiro)
        cliente_email = dados_pedido.get('cliente_email', '')
        if payment_method != 'cash':
            if not cliente_email:
                logging.error("❌ Email do cliente não fornecido!")
                return jsonify({"erro": "Email do cliente é obrigatório."}), 400
            email_lower = cliente_email.lower()
            palavras_proibidas = ['test', 'teste', 'exemplo', 'example', 'demo', 'testuser']
            if any(palavra in email_lower for palavra in palavras_proibidas):
                logging.error(f"❌ Email inválido (contém palavra de teste): {cliente_email}")
                return jsonify({
                    "erro": "Email inválido. Por favor, use um email real para realizar o pagamento.",
                    "detalhes": f"O email '{cliente_email}' parece ser um email de teste. Use seu email real."
                }), 400
            logging.info(f"✅ Email validado: {cliente_email}")
        
        # 🔒 Trava: não aceita pedido se o restaurante estiver fechado.
        if _restaurant_is_closed(dados_pedido.get('restaurant_id')):
            logging.info(f"⛔ Pedido barrado: restaurante {dados_pedido.get('restaurant_id')} está fechado.")
            _body, _code = _RESTAURANT_CLOSED_RESPONSE
            return jsonify(_body), _code

        # RETIRADA NO LOCAL. Decidido no servidor, não no carrinho (ver _eh_retirada).
        _quer_retirada = bool(dados_pedido.get('is_pickup')
                              or dados_pedido.get('retirada')
                              or dados_pedido.get('pickup'))
        _retirada = _eh_retirada(dados_pedido, dados_pedido.get('restaurant_id'))
        if _quer_retirada and not _retirada:
            # O carrinho mandou retirada e a loja não aceita: recusar é a única
            # saída honesta. Seguir como entrega cobraria um frete que a pessoa
            # não viu, para um endereço que ela não informou.
            logging.info(f"⛔ Retirada pedida mas a loja {dados_pedido.get('restaurant_id')} não aceita.")
            return jsonify({"erro": _MSG_RETIRADA_NAO_ACEITA, "codigo": "retirada_nao_aceita"}), 409

        # 🔒 Trava: não aceita pedido se não houver quem entregue.
        # Retirada não passa por aqui: quem busca é o cliente, e é justamente
        # isso que deixa a loja vender quando não há nenhum entregador online.
        if not _retirada and _sem_entregador(dados_pedido.get('restaurant_id')):
            logging.info(f"⛔ Pedido barrado: sem entregador para a loja {dados_pedido.get('restaurant_id')}.")
            return jsonify({"erro": _MSG_SEM_ENTREGADOR, "codigo": "sem_entregador"}), 409

        # 🔒 Trava: pedido grande demais pro que a loja consegue entregar.
        _excede, _msg = _excede_limite_de_itens(
            dados_pedido.get('restaurant_id'), dados_pedido.get('itens', []))
        if _excede:
            logging.info(f"⛔ Pedido barrado por limite de itens: {_msg}")
            return jsonify({"erro": _msg, "error": _msg,
                            "error_code": "MAX_ITEMS_EXCEEDED"}), 409

        # 🔒 Trava: carrinho abaixo do pedido mínimo da loja.
        _curto, _msg_min = _abaixo_do_minimo(
            dados_pedido.get('restaurant_id'), dados_pedido.get('total_amount_items'))
        if _curto:
            logging.info(f"⛔ Pedido barrado por pedido mínimo: {_msg_min}")
            return jsonify({"erro": _msg_min, "error": _msg_min,
                            "error_code": "BELOW_MINIMUM_ORDER"}), 409

        # 🔒 Trava: pedido tem que ter contato e destino achável (21/12/2026).
        _sem, _msg_sem = _falta_contato_ou_destino(
            client_profile_id, dados_pedido, _retirada)
        if _sem:
            logging.info(f"⛔ Pedido barrado por contato/destino: {_msg_sem}")
            return jsonify({"erro": _msg_sem, "error": _msg_sem,
                            "error_code": "MISSING_CONTACT_OR_DESTINATION"}), 409

        # 🆕 PASSO 1: CRIAR O PEDIDO NO BANCO PRIMEIRO!
        import uuid
        from datetime import datetime

        pedido_id = dados_pedido.get('pedido_id')
        
        # Se não tem ID, cria um novo
        if not pedido_id:
            pedido_id = str(uuid.uuid4())
            logging.info(f"🆔 Gerando novo ID de pedido: {pedido_id}")
        else:
            logging.info(f"🆔 Usando ID de pedido existente: {pedido_id}")
        
        # Repasse do entregador (LÍQUIDO) e margem de frete JÁ na criação. Antes,
        # o valor_repassado_entregador só era calculado no webhook (online) ou no
        # fechamento — então pedido em dinheiro/pendente ficava com o campo NULL e
        # o app do entregador mostrava o FRETE CHEIO (sem o desconto da plataforma)
        # na tela de pedido disponível. Calculando aqui, "Você recebe" já sai certo.
        # 🔒 FRETE — o servidor refaz a conta e usa a DELE.
        #
        # Recomputa antes de qualquer coisa que use frete: o split do
        # entregador logo abaixo, o desconto de cupom/clube (que incidem sobre
        # o frete) e o total gravado. Divergência acima de alguns centavos vira
        # log — o cliente NÃO é punido por uma diferença que não é culpa dele
        # (ele pode ter demorado no carrinho e o preço mudou), mas repetição
        # vira sinal.
        if _retirada:
            # Zera o frete ANTES da conferência. Se deixasse passar, o servidor
            # calcularia um frete de entrega, compararia com o zero que o
            # carrinho mandou, veria diferença e recusaria o pedido por "frete
            # divergente" — travando exatamente o caminho que veio destravar.
            dados_pedido['delivery_fee'] = 0
            dados_pedido['delivery_distance_km'] = 0
            _fee_srv, _dist_srv = None, 0
        else:
            _fee_srv, _dist_srv = _frete_do_servidor(dados_pedido)
        if _fee_srv is not None:
            _fee_app = float(dados_pedido.get('delivery_fee', 0) or 0)
            _dif = round(_fee_srv - _fee_app, 2)

            if _dif > 0.05:
                # SERVIDOR COBRARIA MAIS DO QUE O CLIENTE VIU. Nunca fechar
                # assim. A regra anterior ("usa o do servidor e loga") produziu
                # exatamente o pior caso num teste real: a tela mostrou R$12,50,
                # o pedido foi gravado com R$37,50, e a pessoa só descobriria
                # na porta. No Brasil o preço anunciado obriga — e mesmo que
                # não obrigasse, cobrar a mais por um erro NOSSO é o jeito mais
                # rápido de perder o cliente.
                #
                # Recusar devolve a decisão pra quem tem que decidir: o
                # carrinho recalcula, ela vê o valor certo e escolhe.
                logging.warning(
                    "⛔ Frete do app MENOR que o do servidor — app R$%.2f x servidor R$%.2f "
                    "(cliente %s, loja %s). Pedido recusado.",
                    _fee_app, _fee_srv, client_profile_id, dados_pedido.get('restaurant_id'))
                try:
                    sentry_sdk.capture_message(
                        f"Frete divergente (recusado): app R${_fee_app:.2f} x servidor R${_fee_srv:.2f}",
                        level="warning")
                except Exception:
                    pass
                return jsonify({
                    "erro": "O valor da entrega mudou. Volte ao carrinho para conferir "
                            "antes de finalizar.",
                    "error_code": "FRETE_DIVERGENTE",
                    "delivery_fee_correto": _fee_srv,
                }), 409

            if _dif < -0.05:
                # Servidor cobra MENOS: aplica direto. O cliente só ganha, e
                # ninguém precisa refazer nada.
                logging.info("Frete do servidor menor que o do app (R$%.2f -> R$%.2f).",
                             _fee_app, _fee_srv)
            dados_pedido['delivery_fee'] = _fee_srv

        _fee_create = float(dados_pedido.get('delivery_fee', 0) or 0)
        if _retirada:
            # Sem entregador não há repasse. Explícito para não depender de a
            # função de repasse devolver zero quando recebe zero.
            _fee_create = 0.0
            _payout_create = 0.0
        else:
            try:
                _payout_create = float(calculate_courier_payout(
                    (_dist_srv if _dist_srv is not None
                     else dados_pedido.get('delivery_distance_km')),
                    delivery_fee=_fee_create))
            except Exception as _e_payout:
                logging.warning(f"⚠️ calculate_courier_payout na criação falhou ({_e_payout}); usando frete cheio.")
                _payout_create = _fee_create

        # 🔒 SEM VEÍCULO PRA ESTA CARGA — barreira autoritativa.
        # O carrinho já avisa, mas aviso no app é CONSELHO: ele pode estar com
        # JS antigo em memória (aconteceu em 17/08 — pedido de 200 kg passou
        # com a trava publicada) e a API aceita chamada direta.
        _msg_veic, _ = _recusa_sem_veiculo(dados_pedido)
        if _msg_veic:
            return jsonify({"erro": _msg_veic, "error_code": "SEM_ENTREGADOR"}), 409

        # 🔒 ÁREA DE ENTREGA — barreira autoritativa.
        #
        # A calculadora de frete é CONSELHO: quem grava o pedido é quem precisa
        # recusar. Sem esta checagem, dois pedidos de São Paulo pra Nova Iguaçu
        # (331,74 km, frete R$ 501,10) foram criados em 13 e 15/08/2026, com o
        # raio da plataforma em 50 km — um deles gerou cobrança PIX de R$553,10
        # por uma entrega que ninguém tinha como fazer.
        _fora, _msg_area = _checar_area_entrega(
            dados_pedido.get('restaurant_id'),
            dados_pedido.get('client_latitude'),
            dados_pedido.get('client_longitude'),
        )
        if _fora:
            return jsonify({"erro": _msg_area, "error_code": "FORA_DA_AREA"}), 409

        # Preparar dados do pedido para o banco
        order_data = {
            'id': pedido_id,
            'client_id': client_profile_id,
            'restaurant_id': dados_pedido.get('restaurant_id'),
            'delivery_id': None,
            'status': 'pending' if payment_method == 'cash' else 'awaiting_payment',
            # Nome da opcao junto do id: a comanda le o PEDIDO, nao o cardapio.
            'items': itens_com_nome_das_opcoes(dados_pedido.get('itens', [])),
            'total_amount_items': dados_pedido.get('total_amount_items', 0),
            'delivery_fee': dados_pedido.get('delivery_fee', 0),
            # Sem isto o despacho faz COALESCE(peso_total_kg, 0) e oferece um
            # pedido de 120 kg pra quem está de bicicleta. Só o POST /orders
            # gravava esse campo; o fluxo de pagamento (que é por onde os
            # pedidos do app realmente passam) deixava NULL.
            'peso_total_kg': _peso_do_pedido_servidor(dados_pedido.get('itens') or []),
            # Congela a restrição de idade junto com o peso: os dois vêm do
            # catálogo e os dois precisam sobreviver a mudanças no cardápio.
            'age_restricted': _restrito_por_idade(dados_pedido.get('itens') or []),
            'total_amount': dados_pedido.get('total_amount', 0),
            # RETIRADA fica congelada no pedido, não derivada da loja: se ela
            # desligar a retirada amanhã, o pedido de ontem continua sendo de
            # retirada pro financeiro, pro histórico e pro relatório.
            'is_pickup': _retirada,
            # Na retirada o endereço de entrega não existe — quem se desloca é o
            # cliente. Guardar o endereço dele aqui faria a tela do parceiro
            # anunciar uma entrega que ninguém vai fazer.
            'delivery_address': ('' if _retirada
                                 else dados_pedido.get('delivery_address', '')),
            'notes': dados_pedido.get('notes', ''),
            'client_latitude': dados_pedido.get('client_latitude'),
            'client_longitude': dados_pedido.get('client_longitude'),
            # DE ONDE veio a coordenada. O app do entregador usa isto pra
            # decidir entre navegar por ponto ou por texto: 'gps' e o aparelho
            # do cliente (metros), 'endereco' e geocodificacao (nivel de rua).
            # Aceita so os dois valores conhecidos — qualquer outra coisa vira
            # NULL, que significa "nao sei" e mantem a regra antiga.
            'client_coord_origem': (dados_pedido.get('client_coord_origem')
                                    if dados_pedido.get('client_coord_origem') in ('gps', 'endereco')
                                    else None),
            # Distância do SERVIDOR quando ela existe. É ela que a trava de
            # alcance por veículo consulta depois — se ficasse a do app, a
            # trava estaria perguntando ao próprio interessado.
            'delivery_distance_km': (_dist_srv if _dist_srv is not None
                                     else dados_pedido.get('delivery_distance_km')),
            'payment_method': payment_method,
            'change_for': change_for,
            'valor_repassado_entregador': round(_payout_create, 2),
            'margem_frete': round(_fee_create - _payout_create, 2),
            # Sem estes, o pedido online nascia SEM codigos: o entregador nao
            # tinha o que retirar e o cliente nao tinha o que conferir na
            # entrega. So o caminho de pedido em dinheiro (orders.py) gerava.
            'pickup_code': generate_verification_code(),
            'delivery_code': generate_verification_code(),
            'created_at': datetime.utcnow().isoformat(),
            'updated_at': datetime.utcnow().isoformat()
        }
        if payment_method == 'cash':
            order_data['status_pagamento'] = 'pending_cash'
        
        # Garante service_role no PostgREST antes de mexer em 'orders' — evita o
        # 42501 (RLS) caso a sessão do cliente supabase tenha sido poluída por
        # um login de usuário em outra rota deste mesmo worker.
        _force_service_role()

        logging.info(f"💾 PASSO 1: Criando pedido {pedido_id} no banco...")
        logging.info(f"🔑 Cliente Supabase configurado: {bool(supabase_client)}")
        
        try:
            # 🔐 Usar o cliente Supabase com service_role (bypassa RLS)
            if not supabase_client:
                raise Exception("Cliente Supabase não inicializado! Verifique as variáveis de ambiente.")
            
            logging.info(f"📤 Enviando dados para o Supabase: {order_data}")
            result = supabase_client.table('orders').insert(order_data).execute()
            _zerar_carrinho(client_profile_id)
            
            logging.info(f"📥 Resposta do Supabase: {result}")
            
            if not result.data:
                raise Exception("Nenhum dado retornado após insert - possível erro de RLS")
                
            logging.info(f"✅ Pedido {pedido_id} criado com sucesso no banco!")
            logging.info(f"📊 Dados do pedido inserido: {result.data}")

            # BAIXA DE ESTOQUE — caminho 2 de 3 (online / Mercado Pago).
            # Ver utils/estoque.py: só mexe em item com stock não nulo, então
            # restaurante não sente nada. Não levanta exceção por desenho.
            baixar_estoque(order_data.get('items'), pedido_id)

        except Exception as e:
            error_message = str(e)
            logging.error(f"❌ Erro ao criar pedido no banco: {error_message}")
            logging.error(f"❌ Tipo do erro: {type(e)}")
            
            # Mensagem mais específica para erro de RLS
            if '42501' in error_message or 'row-level security' in error_message.lower():
                logging.error("🔒 ERRO DE RLS! A SUPABASE_SERVICE_ROLE_KEY pode não estar configurada corretamente!")
                logging.error("🔧 Verifique se você está usando a SERVICE ROLE KEY (não a anon key)!")
                return jsonify({
                    "erro": "Erro de permissão ao criar pedido.",
                    "detalhes": "Configure a SUPABASE_SERVICE_ROLE_KEY nas variáveis de ambiente."
                }), 500
                
            return jsonify({"erro": "Erro ao criar pedido no banco de dados."}), 500
        
        # --- VUL-08: Revalidação de cupom no backend (lógica única em utils/coupons) ---
        # Aqui só para pagamento ONLINE. No dinheiro, _validar_itens_e_total (mais
        # abaixo) cuida do cupom com a MESMA lógica — evita aplicar/consumir 2x.
        coupon_code = dados_pedido.get('coupon_code', '').strip()
        backend_discount = 0.0
        applied_coupon_id = None
        desconto_parceiro = 0.0  # parte do desconto que sai do repasse da loja
        cupom_exclusivo = False  # cupom que NÃO empilha com o Clube (relâmpago)
        if coupon_code and payment_method != 'cash':
            try:
                order_subtotal = float(dados_pedido.get('total_amount_items', 0))
                delivery_fee_c = float(dados_pedido.get('delivery_fee', 0) or 0)
                _rid = dados_pedido.get('restaurant_id')
                # Cupom da loja só vale nela; cupom da plataforma vale em qualquer.
                coupon = _buscar_cupom(coupon_code, _rid)
                evalr = evaluate_coupon(
                    coupon, order_subtotal, delivery_fee_c, restaurant_id=_rid,
                    usos_deste_cliente=contar_usos_do_cliente(
                        (coupon or {}).get('id'), client_profile_id),
                    client_id=client_profile_id,
                    # Relâmpago: sem reserva viva, o cupom não vale. Só tem
                    # efeito em cupom com `reserva_minutos`; nos demais é None e
                    # o evaluate nem olha.
                    reserva_expira_em=reserva_do_cliente(
                        (coupon or {}).get('id'), client_profile_id),
                    # Oferta presa a um item: sem o preço DO BANCO daquele item
                    # no carrinho, o evaluate recusa. Cupom comum nem consulta.
                    itens_do_carrinho=precos_para_o_cupom(
                        coupon, dados_pedido.get('itens') or []),
                )
                if evalr['valid'] and evalr['discount_amount'] > 0:
                    backend_discount = evalr['discount_amount']
                    desconto_parceiro = float(evalr.get('restaurant_discount') or 0)
                    applied_coupon_id = coupon.get('id')
                    cupom_exclusivo = bool(evalr.get('exclusivo'))
                    logging.info(
                        f"✅ Cupom '{coupon_code}' válido — desconto R${backend_discount:.2f} "
                        f"(pago por: {evalr.get('paid_by')})")
                else:
                    logging.warning(f"⚠️ Cupom '{coupon_code}' não aplicado: {evalr['message']}")
            except Exception as _coupon_err:
                logging.warning(f"⚠️ Falha ao validar cupom no backend: {_coupon_err} — desconto ignorado")

        # --- Clube Inksa: benefícios do nível do cliente (frete grátis / % desconto) ---
        # Só no pagamento online (cartão/PIX). A plataforma absorve, como um cupom.
        # No dinheiro não aplica (o entregador recolhe em espécie).
        club_discount = 0.0
        club_level_name = None
        # ⚠️ CUPOM EXCLUSIVO NÃO EMPILHA COM O CLUBE.
        #
        # Logo abaixo o total soma os dois (`backend_discount + club_discount`),
        # e as DUAS pontas saem da plataforma. Num lanche de R$ 9,99 de campanha
        # de captação, os 10% de Diamante fariam a Inksa pagar duas vezes pelo
        # mesmo pedido. A oferta relâmpago já é o desconto — ela é o teto.
        if cupom_exclusivo and payment_method != 'cash':
            logging.info("🔒 Cupom exclusivo aplicado — benefício do Clube não empilha")
        if not cupom_exclusivo and payment_method != 'cash':
            try:
                from ..utils.club import client_checkout_benefits
                _cb = client_checkout_benefits(client_profile_id)
                _sub = float(dados_pedido.get('total_amount_items', 0) or 0)
                _fee = float(dados_pedido.get('delivery_fee', 0) or 0)
                if _cb.get('free_delivery'):
                    club_discount += _fee
                _pct = float(_cb.get('subtotal_discount_pct') or 0)
                if _pct > 0:
                    # TETO em reais: a % cresce com o ticket, a comissão não.
                    # Sem ele, 5% num pedido de R$300 custa R$15 — mais que o
                    # dobro da receita daquele pedido. 0 = sem teto.
                    _desc_pct = round(_sub * _pct / 100.0, 2)
                    _teto = float(_cb.get('max_discount_brl') or 0)
                    if _teto > 0:
                        _desc_pct = min(_desc_pct, _teto)
                    club_discount += _desc_pct
                club_discount = round(club_discount, 2)
                club_level_name = _cb.get('level_name')
                if club_discount > 0:
                    logging.info(f"🏅 Clube {club_level_name}: desconto R${club_discount:.2f}")
            except Exception as _club_err:
                logging.warning(f"⚠️ Falha ao aplicar benefício do clube: {_club_err}")

        # Corrigir total_amount com desconto (cupom + clube)
        total_discount = round(backend_discount + club_discount, 2)
        if total_discount > 0:
            raw_total = float(dados_pedido.get('total_amount_items', 0)) + float(dados_pedido.get('delivery_fee', 0))
            corrected_total = max(0.0, raw_total - total_discount)
            order_data['total_amount'] = round(corrected_total, 2)
            # desconto_parceiro fica gravado no pedido: é dele que os cálculos de
            # repasse descontam (cupom da loja sai do bolso dela, não da comissão).
            supabase_client.table('orders').update({
                'total_amount': order_data['total_amount'],
                'desconto_parceiro': round(desconto_parceiro, 2),
            }).eq('id', pedido_id).execute()
            if applied_coupon_id:
                # client_profile_id + pedido: é o que registra QUEM usou, e sem
                # isso o limite por cliente não teria como valer no próximo.
                consume_coupon(applied_coupon_id, client_profile_id, pedido_id)
            logging.info(f"✅ total_amount corrigido para R${corrected_total:.2f} (cupom R${backend_discount:.2f} + clube R${club_discount:.2f})")
        # --- Fim VUL-08 / Clube ---

        # ✅ Pedido em dinheiro: não passa pelo MP, mas o valor ainda precisa
        # ser validado contra o cardápio real -- diferente do pagamento
        # online (onde o MP so cobra o que estiver em items_mp, ja
        # validado), aqui o total gravado é exatamente o que o entregador
        # vai cobrar em espécie do cliente, entao nao pode confiar cru no
        # que o app enviou.
        if payment_method == 'cash':
            try:
                (total_seguro, subtotal_validado, _desconto_cash, _coupon_id_cash,
                 _desc_parc_cash, _exclusivo_cash) = _validar_itens_e_total(
                    dados_pedido.get('itens', []),
                    dados_pedido.get('delivery_fee', 0),
                    coupon_code,
                    dados_pedido.get('total_amount_items', 0),
                    restaurant_id=dados_pedido.get('restaurant_id'),
                    client_id=client_profile_id,
                )
            except ValueError as ve:
                logging.error(f"❌ Pedido em dinheiro {pedido_id} rejeitado: {ve}")
                supabase_client.table('orders').delete().eq('id', pedido_id).execute()
                return jsonify({"erro": str(ve)}), 400
            except Exception as e:
                # Qualquer erro INESPERADO aqui era fatal do jeito errado: o
                # pedido já tinha sido inserido, então o cliente levava um 500
                # com um pedido criado e com os valores que o APP mandou — sem a
                # revalidação do servidor. Agora limpa o pedido, avisa o Sentry e
                # devolve um erro que o app sabe mostrar.
                logging.error(f"❌ Falha ao validar pedido em dinheiro {pedido_id}: {e}", exc_info=True)
                sentry_sdk.capture_exception(e)
                try:
                    supabase_client.table('orders').delete().eq('id', pedido_id).execute()
                except Exception:
                    logging.error(f"❌ Não deu pra remover o pedido órfão {pedido_id}")
                return jsonify({"erro": "Não foi possível confirmar o valor do pedido. Tente novamente."}), 400

            if total_seguro <= 0:
                logging.error(f"❌ Pedido em dinheiro {pedido_id} com total inválido: {total_seguro}")
                supabase_client.table('orders').delete().eq('id', pedido_id).execute()
                return jsonify({"erro": "Valor do pedido inválido."}), 400

            supabase_client.table('orders').update({
                'total_amount_items': subtotal_validado,
                'total_amount': total_seguro,
                # Cupom da própria loja sai do repasse dela (não da comissão).
                'desconto_parceiro': _desc_parc_cash,
            }).eq('id', pedido_id).execute()

            if _coupon_id_cash:
                consume_coupon(_coupon_id_cash, client_profile_id, pedido_id)

            logging.info(f"💵 Pedido em dinheiro {pedido_id} — itens validados, total real R${total_seguro:.2f}.")

            # AVISA A LOJA AQUI — pedido em dinheiro NÃO TEM WEBHOOK.
            #
            # Ele nasce já com status 'pending' (ver o insert lá em cima), ou
            # seja, chega pronto pro restaurante sem passar por aprovação de
            # pagamento nenhuma. O aviso que eu criei hoje ficou pendurado nos
            # dois webhooks — e nenhum dos dois roda neste caminho.
            #
            # Resultado no teste do Diego em 13/09/2026 (pedido #1007): a loja
            # não tocou. É a MESMA armadilha dos dois caminhos de pedido que
            # foi consertada de manhã, repetida à tarde por eu ter olhado só
            # onde o dinheiro entra e não onde o PEDIDO nasce.
            _avisar_loja_pedido_pago(pedido_id, dados_pedido.get('restaurant_id'))

            return jsonify({
                'mensagem': 'Pedido em dinheiro criado com sucesso!',
                'pedido_id': pedido_id,
                'payment_method': 'cash',
            }), 200

        # ✅ PASSO 2: Processar itens para o Mercado Pago
        items_mp = []
        items_from_request = dados_pedido.get('itens', [])

        logging.info(f"📋 Processando e validando preços de {len(items_from_request)} itens...")

        for idx, item in enumerate(items_from_request):
            try:
                quantidade = int(item.get('quantity', 1))
                titulo = str(item.get('title', f'Item {idx + 1}'))
                menu_item_id = item.get('menu_item_id')

                # Itens SEM menu_item_id (ex: Taxa de Entrega) — confiar no valor enviado
                if not menu_item_id:
                    preco = float(item.get('unit_price', 0))
                    if preco > 0 and quantidade > 0:
                        items_mp.append({'title': titulo, 'quantity': quantidade, 'unit_price': preco})
                    continue

                # Itens COM menu_item_id — validar preço contra o banco
                db_result = supabase_client.table('menu_items').select('price, promo_price, name, is_available').eq('id', menu_item_id).execute()
                if not db_result.data:
                    logging.error(f"❌ Item {menu_item_id} não encontrado no banco — pedido rejeitado")
                    supabase_client.table('orders').delete().eq('id', pedido_id).execute()
                    return jsonify({"erro": f"Item de cardápio inválido: {titulo}"}), 400

                # Promoção do item entra AQUI, pelo mesmo resolvedor que o
                # outro caminho usa. Ler 'price' cru neste ponto faria o
                # servidor cobrar o preço cheio de um item anunciado com
                # desconto — e como ele COMPARA com o que o app mandou, o
                # pedido seria recusado com "Preço dos itens inválido" sem o
                # cliente ter feito nada errado.
                # ITEM ESGOTADO NÃO FECHA PEDIDO.
                #
                # Desde que o cardápio passou a MOSTRAR o esgotado (cinza, sem
                # botão), esta virou a única barreira que não depende de o app
                # estar certo: carrinho montado antes de a loja marcar como
                # esgotado, tela em cache, ou app com defeito. Sem isto, a
                # cozinha recebe um pedido que não tem como preparar e quem
                # descobre é o cliente, esperando.
                if db_result.data[0].get('is_available') is False:
                    logging.warning("Item esgotado no fechamento: %s (%s)", titulo, menu_item_id)
                    supabase_client.table('orders').delete().eq('id', pedido_id).execute()
                    return jsonify({
                        "erro": f"'{titulo}' acabou de ficar indisponível nesta loja. "
                                "Volte ao carrinho e remova o item pra continuar.",
                        "item": titulo,
                    }), 409

                preco_real = preco_vigente(db_result.data[0])
                # Opções (corte, molho, adicional) somam ao preço do item, com
                # valor lido do banco. Sem isto aqui, o pedido ONLINE cobraria
                # o item pelado e a loja entregaria o adicional de graça — a
                # regra tem que existir NOS DOIS caminhos de pagamento, que é
                # a lição que este arquivo já ensinou antes.
                #
                # Try PRÓPRIO de propósito: o `except (ValueError, TypeError)`
                # lá embaixo faz `continue`, ou seja, DESCARTA o item e segue.
                # Se um erro de opção caísse nele, o item sumiria da cobrança e
                # continuaria no pedido — cliente paga menos, loja entrega
                # igual, e ninguém percebe até o fechamento do mês.
                try:
                    extra_opcoes, desc_opcoes = preco_extra_das_opcoes(
                        menu_item_id, item.get('opcoes'))
                except ValueError as erro_opcao:
                    logging.error(f"❌ Opção inválida em '{titulo}': {erro_opcao}")
                    supabase_client.table('orders').delete().eq('id', pedido_id).execute()
                    return jsonify({
                        "erro": "Uma das opções escolhidas não está mais disponível. "
                                "Recarregue o cardápio e monte o item de novo.",
                        "item": titulo,
                    }), 400
                preco_real = round(preco_real + extra_opcoes, 2)
                if desc_opcoes:
                    titulo = f"{titulo} ({desc_opcoes})"
                preco_frontend = float(item.get('unit_price', 0))

                if abs(preco_real - preco_frontend) > 0.01:
                    logging.error(f"❌ Preço inválido para '{titulo}': frontend={preco_frontend}, banco={preco_real}")
                    supabase_client.table('orders').delete().eq('id', pedido_id).execute()
                    return jsonify({
                        "erro": "Preço dos itens inválido. Recarregue a página e tente novamente.",
                        "item": titulo
                    }), 400

                if preco_real > 0 and quantidade > 0:
                    items_mp.append({'title': titulo, 'quantity': quantidade, 'unit_price': preco_real})
                    logging.info(f"✅ Item '{titulo}' validado: R${preco_real:.2f} × {quantidade}")

            except (ValueError, TypeError) as e:
                logging.error(f"❌ Erro ao processar item {idx + 1}: {e}")
                continue

        # Aplicar desconto de cupom nos itens do MP (adiciona item negativo)
        if backend_discount > 0:
            items_mp.append({'title': f'Desconto Cupom {coupon_code}', 'quantity': 1, 'unit_price': -backend_discount})
            logging.info(f"✅ Desconto de cupom R${backend_discount:.2f} adicionado aos itens MP")

        # Aplicar benefício do Clube nos itens do MP (item negativo separado)
        if club_discount > 0:
            items_mp.append({'title': f'Clube {club_level_name or "Inksa"}', 'quantity': 1, 'unit_price': -club_discount})
            logging.info(f"✅ Benefício do clube R${club_discount:.2f} adicionado aos itens MP")

        if not items_mp or all(i['unit_price'] <= 0 for i in items_mp if i.get('title') != f'Desconto Cupom {coupon_code}'):
            logging.error("❌ Nenhum item válido para processar!")
            supabase_client.table('orders').delete().eq('id', pedido_id).execute()
            return jsonify({"erro": "A lista de itens está vazia ou todos os itens têm valor zero."}), 400

        logging.info(f"✅ Total de itens válidos: {len(items_mp)}")

        # ✅ PASSO 3-ASAAS: provider alternativo (PAYMENT_PROVIDER=asaas)
        # Mesma validação de itens/cupom/clube acima; muda só quem cobra.
        # A invoiceUrl do Asaas é uma página hospedada com PIX + cartão —
        # equivalente direto do init_point do MP (o app só redireciona).
        if payment_provider() == 'asaas':
            if not asaas.is_configured():
                supabase_client.table('orders').delete().eq('id', pedido_id).execute()
                return jsonify({"erro": "Serviço de pagamento indisponível (Asaas não configurado)."}), 503

            # Valor autoritativo = soma dos itens validados (inclui descontos negativos)
            valor_online = round(sum(float(i['unit_price']) * int(i['quantity']) for i in items_mp), 2)
            if valor_online <= 0:
                supabase_client.table('orders').delete().eq('id', pedido_id).execute()
                return jsonify({"erro": "Valor do pedido inválido."}), 400

            # O Asaas recusa cobrança abaixo de R$ 5,00 — PIX, débito e crédito
            # igualmente. Sem esta checagem o cliente recebia "O provedor de
            # pagamento recusou a cobrança", que não diz nada e não dá saída.
            # Pior: o create_checkout_payment ainda tenta CREDIT_CARD quando o
            # PIX é recusado, então parecia falha dos três meios de pagamento.
            if valor_online < ASAAS_VALOR_MINIMO:
                supabase_client.table('orders').delete().eq('id', pedido_id).execute()
                logging.warning(
                    f"⚠️ Pedido {pedido_id} abaixo do mínimo do Asaas: R${valor_online:.2f}")
                return jsonify({"erro": (
                    f"Pagamento online exige pedido de pelo menos "
                    f"R$ {ASAAS_VALOR_MINIMO:.2f}. Adicione mais itens ou "
                    f"escolha pagar em dinheiro na entrega."
                )}), 400

            # Dados do cliente (nome + CPF obrigatório no Asaas)
            prof = supabase_client.table('client_profiles').select('first_name,last_name,cpf').eq('id', client_profile_id).execute()
            pdata = prof.data[0] if prof.data else {}
            nome_cliente = f"{pdata.get('first_name') or ''} {pdata.get('last_name') or ''}".strip() or 'Cliente Inksa'

            # CPF é EXIGÊNCIA REGULATÓRIA do PIX, não escolha do Asaas — mas o
            # cadastro do cliente não pede. Resultado: a maioria dos clientes
            # não conseguia pagar online e recebia a mensagem crua do Asaas,
            # que não diz o que fazer. Agora o app pode mandar o CPF no
            # checkout; se vier, guarda no perfil pra não perguntar de novo.
            cpf_cliente = re.sub(r'\D', '', str(dados_pedido.get('cpf') or '')) or (pdata.get('cpf') or '')
            if not cpf_cliente:
                supabase_client.table('orders').delete().eq('id', pedido_id).execute()
                return jsonify({
                    "erro": "Para pagar online precisamos do seu CPF. "
                            "Você pode informá-lo agora ou pagar em dinheiro na entrega.",
                    "codigo": "cpf_obrigatorio",
                }), 400
            if cpf_cliente and cpf_cliente != (pdata.get('cpf') or ''):
                try:
                    supabase_client.table('client_profiles').update(
                        {'cpf': cpf_cliente}).eq('id', client_profile_id).execute()
                except Exception:
                    logging.warning("Não deu pra salvar o CPF no perfil — segue o pagamento")

            ok_c, customer_or_msg = asaas.get_or_create_customer(
                nome_cliente, cpf_cliente, email=cliente_email,
                external_reference=client_profile_id,
            )
            if not ok_c:
                supabase_client.table('orders').delete().eq('id', pedido_id).execute()
                return jsonify({"erro": customer_or_msg}), 400

            # O método escolhido no app comanda a fatura: pix → só QR PIX;
            # crédito/débito/outros → só cartão. Nunca UNDEFINED (mostraria boleto).
            billing_type = 'PIX' if payment_method == 'pix' else 'CREDIT_CARD'
            # Depois de pagar, a página do Asaas redireciona de volta pro app
            success_url = (dados_pedido.get('urls_retorno') or {}).get('sucesso') \
                or f"{os.environ.get('FRONTEND_URL', 'https://clientes.inksadelivery.com.br')}/pagamento/sucesso"

            ok_p, pay_or_msg = asaas.create_checkout_payment(
                customer_or_msg, valor_online, pedido_id,
                billing_type=billing_type, success_url=success_url,
            )
            if not ok_p:
                logging.error(f"❌ Asaas recusou a criação da cobrança: {pay_or_msg}")
                supabase_client.table('orders').delete().eq('id', pedido_id).execute()
                return jsonify({"erro": "O provedor de pagamento recusou a cobrança.", "detalhes": pay_or_msg}), 400

            supabase_client.table('orders').update({
                'payment_provider': 'asaas',
                'id_transacao_mp': str(pay_or_msg['payment_id']),
            }).eq('id', pedido_id).execute()

            logging.info(f"✅ Cobrança Asaas criada: {pay_or_msg['payment_id']} — pedido {pedido_id}")
            return jsonify({
                "mensagem": "Cobrança criada com sucesso!",
                "checkout_link": pay_or_msg['invoice_url'],
                "preference_id": pay_or_msg['payment_id'],
                "pedido_id": pedido_id,
                "provider": "asaas",
                # Quando é PIX, vai o QR/copia-e-cola pro app mostrar inline; se
                # None (cartão ou PIX indisponível), o app usa o checkout_link.
                "pix": pay_or_msg.get('pix'),
            }), 200

        # ✅ PASSO 3: Criar preferência no Mercado Pago
        urls_retorno = dados_pedido.get('urls_retorno', {})
        FRONTEND_URL = os.environ.get("FRONTEND_URL", "http://localhost:3000")
        notification_url_mp_base = os.environ.get("MERCADO_PAGO_WEBHOOK_URL")
        
        if not notification_url_mp_base:
            logging.error("❌ URL de notificação do Mercado Pago não configurada!")
            # Deletar pedido que foi criado
            supabase_client.table('orders').delete().eq('id', pedido_id).execute()
            return jsonify({"erro": "URL de notificação do Mercado Pago não configurada."}), 500
        
        # ✅ Configuração da preferência com email VALIDADO
        preference_data = {
            "items": items_mp,
            "payer": {
                "email": cliente_email  # ✅ Email que passou pela validação!
            },
            "payment_methods": {
                "excluded_payment_methods": [],      # ✅ Não exclui nenhum método específico
                "excluded_payment_types": [],        # ✅ Permite todos: PIX, cartão, boleto, etc
                "installments": 12,                  # ✅ Até 12x no cartão
                "default_installments": 1            # ✅ Padrão: à vista
            },
            "back_urls": {
                "success": urls_retorno.get('sucesso', f"{FRONTEND_URL}/pagamento/sucesso"),
                "failure": urls_retorno.get('falha', f"{FRONTEND_URL}/pagamento/falha"),
                "pending": urls_retorno.get('pendente', f"{FRONTEND_URL}/pagamento/pendente")
            },
            "auto_return": "approved",
            "external_reference": pedido_id,  # ✅ ID do pedido que JÁ EXISTE no banco!
            "notification_url": f"{notification_url_mp_base}/api/pagamentos/webhook_mp",
            "statement_descriptor": "INKSA DELIVERY",  # ✅ Nome que aparece na fatura do cartão
            "binary_mode": False                       # ✅ Permite pagamentos pendentes (PIX, boleto)
        }
        
        logging.info(f"🚀 PASSO 2: Enviando preferência para Mercado Pago...")
        logging.info(f"📧 Email do cliente: {cliente_email}")
        logging.info(f"🆔 ID do pedido (external_reference): {pedido_id}")
        
        preference_response = sdk.preference().create(preference_data)
        
        if "response" not in preference_response or preference_response.get("status", 200) >= 400:
            erro_detalhes = preference_response.get("response", {}).get("message", "Erro desconhecido do MP.")
            logging.error(f"❌ Mercado Pago recusou a criação: {erro_detalhes}")
            logging.error(f"❌ Resposta completa do MP: {preference_response}")
            # Deletar pedido que foi criado
            supabase_client.table('orders').delete().eq('id', pedido_id).execute()
            return jsonify({
                "erro": "O Mercado Pago recusou a criação do pagamento.", 
                "detalhes": erro_detalhes
            }), 400
        
        preference = preference_response["response"]
        logging.info(f"✅ Preferência criada com sucesso! ID: {preference['id']}")
        logging.info(f"✅ Link de checkout: {preference['init_point']}")
        logging.info(f"✅ Pedido {pedido_id} criado NO BANCO e preferência MP vinculada!")
        
        return jsonify({
            "mensagem": "Preferência de pagamento criada com sucesso!",
            "checkout_link": preference["init_point"],
            "preference_id": preference["id"],
            "pedido_id": pedido_id  # ✅ Retorna o ID do pedido criado
        }), 200
        
    except Exception as e:
        logging.error(f"❌ ERRO CRÍTICO ao criar preferência de pagamento: {e}", exc_info=True)
        return jsonify({"erro": "Erro interno ao processar pagamento."}), 500


@mp_payment_bp.route('/pagamentos/config', methods=['GET'])
def payment_config():
    """Config pública do checkout: qual provider está ativo.
    O app cliente usa isso pra decidir se oferece cartão in-app (MP Bricks)
    ou manda tudo pelo checkout hospedado (Asaas invoiceUrl)."""
    return jsonify({"provider": payment_provider()}), 200


# ─── PAGAMENTO TRANSPARENTE COM CARTÃO (in-app, sem redirecionar) ────────────
def _buscar_cupom(coupon_code, restaurant_id):
    """Acha o cupom que vale nesta loja: o DELA ou o da plataforma.

    Duas consultas simples em vez de um `.or_()` no PostgREST: o filtro
    combinado dependia de sintaxe do cliente e, se estourasse, derrubava a
    criação do pedido inteira (o pedido já estava inserido → o cliente via 500
    com o pedido criado e sem o total recalculado pelo servidor).

    Nunca lança: qualquer falha vira "sem cupom", que no pior caso cobra o valor
    cheio — o oposto de perder o pedido.
    """
    if not coupon_code:
        return None
    code = str(coupon_code).strip().upper()
    if not code:
        return None
    try:
        # O cupom da própria loja tem prioridade sobre o da plataforma.
        if restaurant_id:
            r = (supabase_client.table('coupons').select('*')
                 .eq('code', code).eq('restaurant_id', str(restaurant_id)).execute())
            if r.data:
                return r.data[0]
        r = (supabase_client.table('coupons').select('*')
             .eq('code', code).is_('restaurant_id', 'null').execute())
        return r.data[0] if r.data else None
    except Exception as e:
        logging.warning(f"⚠️ Falha ao buscar cupom '{code}': {e} — seguindo sem desconto")
        return None


def _entrega_propria(restaurant_id) -> bool:
    """True quando a loja entrega com a própria moto (delivery_type='own').

    Muda quem fica com o frete: na entrega própria não existe entregador Inksa,
    então o frete inteiro é da LOJA. Antes nenhum cálculo financeiro olhava esse
    campo — o frete virava "repasse de entregador" de um entregador inexistente
    e o dinheiro ficava parado na plataforma.
    """
    if not restaurant_id:
        return False
    try:
        r = (supabase_client.table('restaurant_profiles')
             .select('delivery_type').eq('id', str(restaurant_id)).single().execute())
        return (r.data or {}).get('delivery_type') == 'own'
    except Exception as e:
        # Falhou a consulta: mantém o comportamento antigo (plataforma) em vez
        # de arriscar dar o frete pro lado errado.
        logging.warning(f"Não deu pra ler delivery_type de {restaurant_id}: {e}")
        return False


def _split_online(valor_itens, delivery_fee, distancia_km, comissao, desconto_parceiro,
                  entrega_propria):
    """(repasse_restaurante, repasse_entregador, margem_frete) do pedido online."""
    valor_itens = float(valor_itens or 0)
    delivery_fee = float(delivery_fee or 0)
    comissao = float(comissao or 0)
    desconto_parceiro = float(desconto_parceiro or 0)

    if entrega_propria:
        # O frete é da loja e entra no repasse dela. Nenhum entregador Inksa
        # participou → sem repasse de frete e sem margem pra plataforma.
        return (round(valor_itens - comissao - desconto_parceiro + delivery_fee, 2), 0.0, 0.0)

    entregador = float(calculate_courier_payout(distancia_km, delivery_fee=delivery_fee))
    return (round(valor_itens - comissao - desconto_parceiro, 2),
            round(entregador, 2),
            round(delivery_fee - entregador, 2))


def _validar_itens_e_total(items_from_request, delivery_fee, coupon_code, subtotal_items,
                           restaurant_id=None, client_id=None):
    """Revalida precos no banco e calcula o total no servidor (nao confia no front).
    Retorna (total_seguro, subtotal_validado, desconto, coupon_id,
             desconto_parceiro, cupom_exclusivo).
    O coupon_id (quando != None) deve ser 'consumido' pelo chamador apos criar o
    pedido. desconto_parceiro = parte do desconto que sai do repasse da loja.
    Lanca ValueError se invalido.
    """
    subtotal = 0.0
    for item in items_from_request:
        menu_item_id = item.get('menu_item_id')
        quantidade = int(item.get('quantity', 1))
        if quantidade <= 0:
            continue
        if not menu_item_id:
            # Itens sem id (ex.: taxa) sao ignorados no subtotal de produtos
            continue
        db = supabase_client.table('menu_items').select('price, promo_price, is_available').eq('id', menu_item_id).execute()
        if not db.data:
            raise ValueError("Item de cardápio inválido.")
        # Mesma recusa do fluxo online. Os DOIS caminhos criam pedido; regra
        # que entra só num deles vira buraco — é a lição deste arquivo.
        if db.data[0].get('is_available') is False:
            raise ValueError("Um item do seu carrinho ficou indisponível. "
                             "Volte ao carrinho e remova o item pra continuar.")

        # Mesmo resolvedor do fluxo online. Ver utils/precos.py — o motivo de
        # ser função e não duas linhas soltas está escrito lá.
        preco_real = preco_vigente(db.data[0])
        # Opções escolhidas (corte, molho, adicional) entram no preço AQUI,
        # com valor lido do banco. Ver preco_extra_das_opcoes.
        extra, _desc = preco_extra_das_opcoes(menu_item_id, item.get('opcoes'))
        subtotal += (preco_real + extra) * quantidade

    # Desconto de cupom — mesma lógica única do preview e do fluxo online
    desconto = 0.0
    coupon_id = None
    desconto_parceiro = 0.0
    exclusivo = False
    if coupon_code:
        # Cupom da loja só vale nela; cupom da plataforma vale em qualquer uma.
        coupon = _buscar_cupom(coupon_code, restaurant_id)
        evalr = evaluate_coupon(
            coupon, subtotal, delivery_fee, restaurant_id=restaurant_id,
            usos_deste_cliente=contar_usos_do_cliente((coupon or {}).get('id'), client_id),
            client_id=client_id,
            # ⚠️ MESMA regra do outro caminho de pedido (linha ~874). Este
            # arquivo grava pedido em DUAS funções, e regra que entra só numa
            # vira buraco — já aconteceu neste projeto.
            reserva_expira_em=reserva_do_cliente((coupon or {}).get('id'), client_id),
            # ⚠️ MESMA regra do outro caminho. Este arquivo grava pedido em DUAS
            # funções; sem isto aqui, a oferta de item valeria como cupom comum
            # no cartão e descontaria o pedido inteiro.
            itens_do_carrinho=precos_para_o_cupom(coupon, items_from_request or []),
        )
        if evalr['valid'] and evalr['discount_amount'] > 0:
            desconto = evalr['discount_amount']
            coupon_id = coupon.get('id')
            desconto_parceiro = float(evalr.get('restaurant_discount') or 0)
            # Cupom que não empilha com o Clube (hoje: oferta relâmpago).
            # Quem respeita é o chamador, que é quem aplica o benefício depois.
            exclusivo = bool(evalr.get('exclusivo'))

    total = max(0.0, round(subtotal + float(delivery_fee or 0) - desconto, 2))
    return (total, round(subtotal, 2), desconto, coupon_id,
            round(desconto_parceiro, 2), exclusivo)


@mp_payment_bp.route('/pagamentos/processar_cartao', methods=['POST'])
@limiter.limit("20 per minute")
def processar_pagamento_cartao():
    """Processa pagamento com cartao via token do MP Bricks (sem redirecionar)."""
    logging.info("💳 === PROCESSANDO PAGAMENTO COM CARTÃO (transparente) ===")
    try:
        # Cartão in-app usa o MP Bricks; com outro provider o cartão é pago
        # no checkout hospedado (o app nem deveria chamar esta rota).
        if payment_provider() != 'mercadopago':
            return jsonify({"erro": "Pagamento com cartão dentro do app indisponível — use o pagamento online."}), 400

        if not supabase_client:
            return jsonify({"erro": "Serviço de banco indisponível."}), 500

        client_profile_id, auth_error = _get_authenticated_client_profile_id()
        if auth_error:
            return auth_error

        sdk = current_app.mp_sdk
        if sdk is None:
            return jsonify({"erro": "Serviço de pagamento indisponível."}), 503

        # 🔒 MESMA pausa geral do outro caminho de criação. PAUSA GERAL DA PLATAFORMA (interruptor do admin). Vem ANTES de
        # tudo: se o Inksa está parado, não faz sentido checar loja, frete ou
        # entregador. 503 = indisponível agora, tente de novo — o app trata
        # como aviso, não como erro do cliente.
        if _plataforma_em_manutencao():
            logging.warning("⛔ Pedido recusado: plataforma em manutenção.")
            return jsonify({"erro": _MSG_MANUTENCAO, "error": _MSG_MANUTENCAO,
                            "error_code": "PLATFORM_MAINTENANCE"}), 503

        d = request.json or {}
        token = d.get('token')
        payment_method_id = d.get('payment_method_id')
        installments = int(d.get('installments') or 1)
        issuer_id = d.get('issuer_id')
        cliente_email = (d.get('cliente_email') or d.get('payer_email') or '').strip()
        payer_identification = d.get('payer_identification')  # {type, number} opcional

        if not token or not payment_method_id:
            return jsonify({"erro": "Dados do cartão incompletos."}), 400
        if not cliente_email:
            return jsonify({"erro": "Email do cliente é obrigatório."}), 400

        items_req = d.get('itens', [])

        # Mesma trava de carga do outro caminho. Cartão é uma FUNÇÃO
        # DIFERENTE — cobrir só o fluxo online deixaria a porta aberta aqui.
        _msg_veic_card, _ = _recusa_sem_veiculo(d)
        if _msg_veic_card:
            return jsonify({"erro": _msg_veic_card, "error_code": "SEM_ENTREGADOR"}), 409

        # Mesma trava do fluxo online: o frete que vale é o do servidor. Esta é
        # OUTRA função (cartão transparente), então precisa da sua própria
        # chamada — deixar de fora daria um caminho por onde o frete zero ainda
        # passaria, e ninguém notaria porque o online estaria protegido.
        _fee_srv_card, _dist_srv_card = _frete_do_servidor(d)
        if _fee_srv_card is not None:
            _fee_app_card = float(d.get('delivery_fee', 0) or 0)
            _dif_card = _fee_srv_card - _fee_app_card
            if _dif_card > 0.05:
                # MESMA regra do fluxo online: se o servidor cobraria MAIS do
                # que a pessoa viu no carrinho, não fecha. Cobrar R$37,50 num
                # pedido que mostrava R$12,50 aconteceu em 17/08 e é a pior
                # falha possível — o cliente descobre pelo extrato.
                logging.warning(
                    "⛔ Frete divergente (cartão, recusado) — app R$%.2f, servidor R$%.2f.",
                    _fee_app_card, _fee_srv_card)
                return jsonify({
                    "erro": "O valor da entrega mudou. Volte ao carrinho para conferir "
                            "antes de finalizar.",
                    "error_code": "FRETE_DIVERGENTE",
                    "delivery_fee_correto": _fee_srv_card,
                }), 409
            if _dif_card < -0.05:
                logging.info("Frete do servidor menor que o do app, cartão (R$%.2f -> R$%.2f).",
                             _fee_app_card, _fee_srv_card)
            d['delivery_fee'] = _fee_srv_card

        try:
            (total_seguro, subtotal_validado, desconto, coupon_id_card,
             desc_parc_card, _exclusivo_card) = _validar_itens_e_total(
                items_req, d.get('delivery_fee', 0), (d.get('coupon_code') or '').strip(),
                d.get('total_amount_items', 0), restaurant_id=d.get('restaurant_id'),
                client_id=client_profile_id,
            )
        except ValueError as ve:
            return jsonify({"erro": str(ve)}), 400

        if total_seguro <= 0:
            return jsonify({"erro": "Valor do pedido inválido."}), 400

        # Clube Inksa: benefício do nível do cliente (frete grátis / % desconto)
        #
        # ⚠️ NÃO EMPILHA COM CUPOM EXCLUSIVO. Mesma regra do outro caminho de
        # pedido (linha ~905) — e é aqui que este projeto costuma criar buraco:
        # `payment.py` grava pedido em DUAS funções, e regra que entra só numa
        # deixa a outra pagando o dobro em silêncio.
        if _exclusivo_card:
            logging.info("🔒 Cupom exclusivo aplicado — benefício do Clube não empilha")
        try:
            if _exclusivo_card:
                _cb = {}
                _club_card = 0.0
            else:
                from ..utils.club import client_checkout_benefits
                _cb = client_checkout_benefits(client_profile_id)
                _club_card = 0.0
                if _cb.get('free_delivery'):
                    _club_card += float(d.get('delivery_fee', 0) or 0)
                _pct = float(_cb.get('subtotal_discount_pct') or 0)
                if _pct > 0:
                    _desc_pct = round(float(subtotal_validado or 0) * _pct / 100.0, 2)
                    _teto = float(_cb.get('max_discount_brl') or 0)
                    if _teto > 0:
                        _desc_pct = min(_desc_pct, _teto)
                    _club_card += _desc_pct
                _club_card = round(_club_card, 2)
                if _club_card > 0:
                    total_seguro = round(max(0.0, total_seguro - _club_card), 2)
                    logging.info(f"🏅 Clube {_cb.get('level_name')}: desconto R${_club_card:.2f} (cartão)")
        except Exception as _club_err:
            logging.warning(f"⚠️ Falha ao aplicar clube (cartão): {_club_err}")

        if total_seguro <= 0:
            return jsonify({"erro": "Valor do pedido inválido após benefícios."}), 400

        # 🔒 Trava: não aceita pedido se o restaurante estiver fechado.
        if _restaurant_is_closed(d.get('restaurant_id')):
            logging.info(f"⛔ Pedido (cartão) barrado: restaurante {d.get('restaurant_id')} está fechado.")
            _body, _code = _RESTAURANT_CLOSED_RESPONSE
            return jsonify(_body), _code

        # RETIRADA NO LOCAL. Este é o SEGUNDO caminho que grava pedido; regra que
        # entra só num dos dois vira buraco (ver a nota "dois caminhos de pedido").
        _quer_retirada_c = bool(d.get('is_pickup') or d.get('retirada') or d.get('pickup'))
        _retirada_c = _eh_retirada(d, d.get('restaurant_id'))
        if _quer_retirada_c and not _retirada_c:
            logging.info(f"⛔ Retirada (cartão) pedida mas a loja {d.get('restaurant_id')} não aceita.")
            return jsonify({"erro": _MSG_RETIRADA_NAO_ACEITA, "codigo": "retirada_nao_aceita"}), 409

        # 🔒 Trava: não aceita pedido se não houver quem entregue.
        # Retirada não passa: quem busca é o cliente.
        if not _retirada_c and _sem_entregador(d.get('restaurant_id')):
            logging.info(f"⛔ Pedido (cartão) barrado: sem entregador para a loja {d.get('restaurant_id')}.")
            return jsonify({"erro": _MSG_SEM_ENTREGADOR, "codigo": "sem_entregador"}), 409

        _excede, _msg = _excede_limite_de_itens(d.get('restaurant_id'), items_req)
        if _excede:
            logging.info(f"⛔ Pedido (cartão) barrado por limite de itens: {_msg}")
            return jsonify({"erro": _msg, "error": _msg,
                            "error_code": "MAX_ITEMS_EXCEEDED"}), 409

        # ⚠️ MESMA trava do outro caminho. Este arquivo grava pedido em DUAS
        # funções, e regra que entra só numa vira buraco — é a lição do arquivo.
        _curto, _msg_min = _abaixo_do_minimo(d.get('restaurant_id'), d.get('total_amount_items'))
        if _curto:
            logging.info(f"⛔ Pedido (cartão) barrado por pedido mínimo: {_msg_min}")
            return jsonify({"erro": _msg_min, "error": _msg_min,
                            "error_code": "BELOW_MINIMUM_ORDER"}), 409

        # ⚠️ MESMA trava do outro caminho, pelo mesmo motivo do comentário acima.
        _sem, _msg_sem = _falta_contato_ou_destino(client_profile_id, d, _retirada_c)
        if _sem:
            logging.info(f"⛔ Pedido (cartão) barrado por contato/destino: {_msg_sem}")
            return jsonify({"erro": _msg_sem, "error": _msg_sem,
                            "error_code": "MISSING_CONTACT_OR_DESTINATION"}), 409

        # 1) Cria o pedido (aguardando pagamento)
        import uuid
        from datetime import datetime
        # 🔒 Mesma barreira do outro caminho de criação (ver _checar_area_entrega).
        _fora, _msg_area = _checar_area_entrega(
            d.get('restaurant_id'), d.get('client_latitude'), d.get('client_longitude'),
        )
        if _fora:
            return jsonify({"erro": _msg_area, "error_code": "FORA_DA_AREA"}), 409

        pedido_id = d.get('pedido_id') or str(uuid.uuid4())
        order_data = {
            'id': pedido_id,
            'client_id': client_profile_id,
            'restaurant_id': d.get('restaurant_id'),
            'delivery_id': None,
            'status': 'awaiting_payment',
            'items': itens_com_nome_das_opcoes(items_req),
            'total_amount_items': subtotal_validado,
            'delivery_fee': (0 if _retirada_c else d.get('delivery_fee', 0)),
            'total_amount': total_seguro,
            # Mesma regra do outro caminho: retirada congela no pedido, e sem
            # endereço de entrega, que na retirada não existe.
            'is_pickup': _retirada_c,
            'delivery_address': ('' if _retirada_c else d.get('delivery_address', '')),
            'notes': d.get('notes', ''),
            'client_latitude': d.get('client_latitude'),
            'client_longitude': d.get('client_longitude'),
            # DE ONDE veio a coordenada. O app do entregador usa isto pra
            # decidir entre navegar por ponto ou por texto: 'gps' e o aparelho
            # do cliente (metros), 'endereco' e geocodificacao (nivel de rua).
            # Aceita so os dois valores conhecidos — qualquer outra coisa vira
            # NULL, que significa "nao sei" e mantem a regra antiga.
            'client_coord_origem': (d.get('client_coord_origem')
                                    if d.get('client_coord_origem') in ('gps', 'endereco')
                                    else None),
            # Distância do SERVIDOR quando ela existe. É ela que a trava de
            # alcance por veículo consulta depois — se ficasse a do app, a
            # trava estaria perguntando ao próprio interessado.
            'delivery_distance_km': (_dist_srv_card if _dist_srv_card is not None
                                     else d.get('delivery_distance_km')),
            'payment_method': payment_method_id,
            # Sem isto o despacho faz COALESCE(peso_total_kg, 0) e oferece um
            # pedido de 120 kg pra quem está de bicicleta. O fluxo online já
            # gravava; o cartão não — a mesma coluna faltando em UM dos dois
            # caminhos é o tipo de buraco que só aparece em produção.
            'peso_total_kg': _peso_do_pedido_servidor(items_req or []),
            # Idem no cartão. Ficar de fora daqui daria um caminho por onde
            # o pedido restrito passaria sem aviso — foi exatamente assim
            # que o frete zero sobreviveu num dos fluxos.
            'age_restricted': _restrito_por_idade(items_req or []),
            'pickup_code': generate_verification_code(),
            'delivery_code': generate_verification_code(),
            'created_at': datetime.utcnow().isoformat(),
            'updated_at': datetime.utcnow().isoformat(),
        }
        ins = supabase_client.table('orders').insert(order_data).execute()
        _zerar_carrinho(client_profile_id)
        if not ins.data:
            return jsonify({"erro": "Erro ao criar pedido."}), 500

        # BAIXA DE ESTOQUE — caminho 3 de 3 (cartão direto).
        # Este é o caminho que mais fácil se esquece: nasceu depois dos outros
        # dois e vive 800 linhas abaixo. Regra que entra em dois dos três vira
        # buraco silencioso — é a cicatriz de [[inksa-dois-caminhos-pedido]].
        baixar_estoque(order_data.get('items'), pedido_id)

        if coupon_id_card:
            consume_coupon(coupon_id_card, client_profile_id, ins.data[0].get('id'))

        # 2) Cria o pagamento no MP com o token do cartao
        base = os.environ.get("MERCADO_PAGO_WEBHOOK_URL")
        payment_payload = {
            "transaction_amount": float(total_seguro),
            "token": token,
            "description": "Pedido Inksa Delivery",
            "installments": installments,
            "payment_method_id": payment_method_id,
            "external_reference": pedido_id,
            "statement_descriptor": "INKSA DELIVERY",
            "payer": {"email": cliente_email},
        }
        if issuer_id:
            payment_payload["issuer_id"] = issuer_id
        if base:
            payment_payload["notification_url"] = f"{base}/api/pagamentos/webhook_mp"
        if payer_identification and payer_identification.get('number'):
            payment_payload["payer"]["identification"] = payer_identification

        # Chave de idempotencia estavel por pedido -- sem isso, o SDK gera uma
        # chave aleatoria a cada chamada (mesmo em retry), entao um duplo-clique
        # ou retry de rede pode gerar DUAS cobrancas reais pro mesmo pedido.
        idempotency_options = RequestOptions(custom_headers={"x-idempotency-key": pedido_id})
        result = sdk.payment().create(payment_payload, idempotency_options)
        resp = result.get("response", {}) if isinstance(result, dict) else {}
        status = resp.get("status")
        payment_id = resp.get("id")
        logging.info(f"💳 Pagamento MP criado: id={payment_id} status={status}")

        if status == 'approved':
            # Comissão e repasse vêm de platform_settings (editáveis no admin)
            comissao = float(calculate_platform_commission(
                subtotal_validado, d.get('restaurant_id'), retirada=_retirada_c))
            delivery_fee_charged = 0.0 if _retirada_c else float(d.get('delivery_fee', 0) or 0)
            # Na entrega própria o frete inteiro volta pra loja; margem de frete
            # (o que a plataforma retém) só existe com entregador Inksa e pode
            # ser negativa em entregas curtas — é o valor real.
            #
            # Retirada entra pelo mesmo ramo da entrega própria: não há
            # entregador Inksa, então não há repasse nem margem. Com frete zero
            # o resultado é o mesmo por qualquer caminho, mas dizer explícito
            # evita que uma mudança futura no split trate retirada como entrega.
            repasse_rest, courier_payout, margem_frete = _split_online(
                subtotal_validado, delivery_fee_charged,
                (_dist_srv_card if _dist_srv_card is not None
                 else d.get('delivery_distance_km')),
                comissao, desc_parc_card,
                (_retirada_c or _entrega_propria(d.get('restaurant_id'))))
            supabase_client.table('orders').update({
                'status': 'pending',  # ativa o pedido para o restaurante
                'status_pagamento': 'approved',
                'comissao_plataforma': comissao,
                # Cupom da própria loja sai do repasse DELA — a comissão da
                # plataforma fica intacta. Cupom da Inksa não entra aqui (é
                # absorvido pela comissão, desconto_parceiro = 0).
                'valor_repassado_restaurante': repasse_rest,
                'desconto_parceiro': desc_parc_card,
                'valor_repassado_entregador': courier_payout,
                'margem_frete': margem_frete,
                'id_transacao_mp': str(payment_id),
            }).eq('id', pedido_id).execute()

            # QUARTO caminho que ativa o pedido, e o quarto que precisa avisar.
            # Cartão aprovado NA HORA não espera webhook nenhum: vira 'pending'
            # aqui e a rota devolve. Sem esta linha a loja só descobriria na
            # próxima sondagem da tela — calada, como no #1006 e no #1007.
            #
            # São quatro, e é sempre a mesma pergunta: "onde o pedido fica
            # visível pro restaurante?". Hoje: dinheiro (nasce pending), cartão
            # aprovado na hora (aqui), webhook do MP e webhook do Asaas.
            _avisar_loja_pedido_pago(pedido_id, d.get('restaurant_id'))

            return jsonify({"status": "approved", "pedido_id": pedido_id, "payment_id": payment_id}), 200

        if status in ('in_process', 'pending'):
            supabase_client.table('orders').update({
                'status_pagamento': status, 'id_transacao_mp': str(payment_id),
            }).eq('id', pedido_id).execute()
            return jsonify({"status": status, "pedido_id": pedido_id, "payment_id": payment_id}), 200

        # rejeitado: cancela o pedido
        motivo = resp.get("status_detail", "rejected")
        supabase_client.table('orders').update({
            'status': 'cancelled', 'status_pagamento': 'rejected',
            'id_transacao_mp': str(payment_id) if payment_id else None,
            'cancellation_reason': f'payment_rejected:{motivo}',
        }).eq('id', pedido_id).execute()
        return jsonify({"status": "rejected", "detail": motivo, "pedido_id": pedido_id}), 402

    except Exception as e:
        logging.error(f"❌ Erro ao processar pagamento com cartão: {e}", exc_info=True)
        return jsonify({"erro": "Erro interno ao processar pagamento."}), 500


# ✅ WEBHOOK COM LOGS DETALHADOS PARA DIAGNÓSTICO
def _avisar_loja_pedido_pago(pedido_id, restaurant_id):
    """Push de PEDIDO NOVO pra loja, no instante em que o pagamento aprova.

    ⚠️ ESTE AVISO NÃO EXISTIA, E O BURACO ERA EXATAMENTE AQUI.

    Em 13/09/2026 a Pamela pediu na Me Mimei Confeitaria (pedido #1006, PIX
    aprovado). A loja estava aberta, com token de push válido — e não tocou
    nada. Ficou 12 minutos parado até o Diego mandar WhatsApp. A resposta dela
    foi "Vou aceitar não tocou".

    POR QUE PASSOU DESPERCEBIDO TANTO TEMPO

    O push de pedido novo existe, e está certo — mas mora em `orders.py`, na
    rota que cria o pedido AGUARDANDO PAGAMENTO. Pedido pago online nasce por
    OUTRO caminho (aqui no payment.py) e só vira pedido de verdade quando o
    webhook aprova. Nesse caminho ninguém avisava ninguém: o webhook trocava o
    status pra 'pending' — o comentário dele até diz "ativa o pedido para o
    restaurante" — e a loja só descobria na próxima sondagem da tela, calada.

    É o mesmo buraco de sempre: regra que entra num caminho de pedido e não no
    outro. Ver a nota `inksa-dois-caminhos-pedido`.

    O `type: new_order` não é enfeite — o service worker do web usa ele pra
    decidir o `requireInteraction`, que é o que faz o aviso FICAR na tela em
    vez de sumir em segundos. E `urgente=True` manda no canal de alta
    importância do Android, que é o que faz barulho.

    Nunca levanta exceção: pedido pago não pode falhar porque o aviso falhou.
    """
    try:
        from ..services.notification_service import send_push_notification
        r = (supabase_client.table('restaurant_profiles')
             .select('fcm_token').eq('id', str(restaurant_id)).limit(1).execute())
        token = (r.data or [{}])[0].get('fcm_token')
        if not token:
            # Não é detalhe: loja sem token NUNCA vai ser avisada, e isso
            # precisa aparecer no log antes de virar pedido perdido.
            logging.warning("⚠️ Pedido %s aprovado e a loja %s não tem token de push",
                            pedido_id, restaurant_id)
            return
        send_push_notification(
            token,
            "Novo pedido recebido!",
            "Você tem um novo pedido para confirmar",
            {"order_id": str(pedido_id), "type": "new_order"},
            urgente=True,
            # ⚠️ 'parceiro', NUNCA o canal do entregador: o APK do Parceiro não
            # cria o inksa_urgente_v2, e o Android descarta em silêncio a
            # notificação cujo canal não existe. Era o que impedia a loja de
            # ouvir pedido novo com o app fechado (29-30/09/2026).
            destino='parceiro',
        )
        logging.info("🔔 Loja %s avisada do pedido %s", restaurant_id, pedido_id)
    except Exception as e:
        logging.warning("Falha ao avisar a loja do pedido %s: %s", pedido_id, e)


@mp_payment_bp.route('/pagamentos/webhook_mp', methods=['POST'])
def mercadopago_webhook():
    webhook_secret = os.environ.get("MERCADO_PAGO_WEBHOOK_SECRET")

    if not webhook_secret:
        logging.critical(
            "MERCADO_PAGO_WEBHOOK_SECRET não configurado — rejeitando webhook "
            "por segurança (fail-closed). Configure a variável no Render."
        )
        return jsonify({'error': 'Webhook não configurado corretamente'}), 503

    if not verify_mp_signature(request, webhook_secret):
        logging.warning("⚠️ Webhook rejeitado: assinatura inválida")
        return jsonify({'error': 'Assinatura inválida'}), 401

    logging.info("=" * 80)
    logging.info("✅ === WEBHOOK DO MERCADO PAGO RECEBIDO ===")
    logging.info("=" * 80)
    
    request_data = request.get_json(silent=True) or request.args.to_dict()
    topic = request_data.get('topic')
    resource_id = request_data.get('id')
    
    logging.info(f"📋 Topic: {topic}, Resource ID: {resource_id}")
    
    if request_data.get('type') == 'payment' and request_data.get('data', {}).get('id'):
        topic = 'payment'
        resource_id = request_data['data']['id']
    elif not topic and request.args.get('topic'):
        topic = request.args.get('topic')
        resource_id = request.args.get('id')

    if topic == 'payment':
        if supabase_client is None:
            logging.error("❌ Cliente Supabase não disponível")
            return jsonify({"status": "error", "message": "Serviço de banco de dados indisponível."}), 500
        
        try:
            sdk = current_app.mp_sdk
            if sdk is None:
                logging.error("❌ SDK Mercado Pago não disponível")
                return jsonify({"status": "error", "message": "Serviço de pagamento indisponível."}), 503
            
            logging.info(f"🔍 Buscando informações do pagamento {resource_id}...")
            payment_info = sdk.payment().get(resource_id)
            
            if not (payment_info and "response" in payment_info):
                logging.error(f"❌ Pagamento {resource_id} não encontrado")
                return jsonify({"status": "error", "message": "Detalhes do pagamento não encontrados"}), 404
            
            payment_data = payment_info["response"]
            status = payment_data.get("status")
            external_reference = payment_data.get("external_reference")
            
            logging.info("=" * 80)
            logging.info(f"💳 DADOS DO PAGAMENTO:")
            logging.info(f"   ID: {resource_id}")
            logging.info(f"   Status: {status}")
            logging.info(f"   External Reference (ID do Pedido): {external_reference}")
            logging.info(f"   Tipo: {type(external_reference)}")
            logging.info("=" * 80)
            
            if status == 'approved':
                # Verificação de idempotência: evitar processar o mesmo pagamento duas vezes
                try:
                    existing = supabase_client.table('orders').select('id').eq('id_transacao_mp', resource_id).execute()
                    if existing.data:
                        logging.info(f"⚠️ Pagamento {resource_id} já processado anteriormente — ignorando duplicata")
                        return jsonify({'status': 'already_processed'}), 200
                except Exception as _idem_err:
                    logging.warning(f"⚠️ Falha na verificação de idempotência: {_idem_err} — continuando")
                    sentry_sdk.capture_exception(_idem_err)

                logging.info(f"✅ Pagamento {resource_id} APROVADO! Iniciando atualização do pedido...")

                # 🔍 DIAGNÓSTICO: Buscar o pedido ANTES de atualizar (COM RETRY)
                logging.info(f"🔍 PASSO 1: Buscando pedido {external_reference} no Supabase...")
                response_supabase = supabase_client.table('orders').select('*').eq('id', external_reference).execute()
                
                # 🔄 RETRY: Se não encontrar, aguarda e tenta novamente (race condition)
                if not response_supabase.data:
                    logging.warning(f"⚠️ Pedido não encontrado na primeira tentativa. Aguardando 3 segundos...")
                    import time
                    gevent.sleep(3)
                    logging.info(f"🔄 RETRY: Buscando pedido {external_reference} novamente...")
                    response_supabase = supabase_client.table('orders').select('*').eq('id', external_reference).execute()
                
                logging.info(f"📊 Resposta do Supabase:")
                logging.info(f"   Data: {response_supabase.data}")
                logging.info(f"   Count: {response_supabase.count if hasattr(response_supabase, 'count') else 'N/A'}")
                
                if response_supabase.data:
                    pedido_do_bd = response_supabase.data[0] if isinstance(response_supabase.data, list) else response_supabase.data
                    
                    logging.info(f"✅ Pedido ENCONTRADO no banco!")
                    logging.info(f"   ID do pedido no banco: {pedido_do_bd.get('id')}")
                    logging.info(f"   Status atual no banco: {pedido_do_bd.get('status')}")
                    logging.info(f"   Status pagamento atual: {pedido_do_bd.get('status_pagamento')}")
                    
                    valor_total_itens = float(pedido_do_bd.get('total_amount_items', 0.0))

                    # Comissão e repasse vêm de platform_settings (editáveis no admin).
                    # A retirada sai do PEDIDO, não da loja: é o que foi combinado
                    # com o cliente na hora da compra e não muda depois.
                    _retirada_web = bool(pedido_do_bd.get('is_pickup'))
                    comissao_plataforma = float(calculate_platform_commission(
                        valor_total_itens, pedido_do_bd.get('restaurant_id'),
                        retirada=_retirada_web))
                    # Cupom da própria loja já foi gravado no pedido: sai do
                    # repasse dela, não da comissão da plataforma.
                    _desc_parc = float(pedido_do_bd.get('desconto_parceiro') or 0)

                    delivery_fee_charged = float(pedido_do_bd.get('delivery_fee', 0.0) or 0.0)
                    # Margem de frete = frete cobrado − repasse ao entregador.
                    # Pode ser negativa (subsídio). Persistida para congelar o
                    # valor histórico da época do pedido. Na entrega própria o
                    # frete é da loja: vai pro repasse dela, margem zero.
                    valor_para_restaurante, valor_para_entregador, margem_frete = _split_online(
                        valor_total_itens, delivery_fee_charged,
                        pedido_do_bd.get('delivery_distance_km'),
                        comissao_plataforma, _desc_parc,
                        # Retirada entra pelo mesmo ramo da entrega própria:
                        # não há entregador Inksa, logo não há repasse.
                        (_retirada_web
                         or _entrega_propria(pedido_do_bd.get('restaurant_id'))))

                    # ✅ DADOS QUE SERÃO ATUALIZADOS
                    update_data = {
                        'status': 'pending',  # ✅ ISSO ATIVA O PEDIDO PARA O RESTAURANTE!
                        'status_pagamento': status,
                        'comissao_plataforma': round(comissao_plataforma, 2),
                        'valor_repassado_restaurante': round(valor_para_restaurante, 2),
                        'valor_repassado_entregador': round(valor_para_entregador, 2),
                        'margem_frete': margem_frete,
                        'id_transacao_mp': resource_id
                    }
                    
                    logging.info("=" * 80)
                    logging.info(f"🔄 PASSO 2: Atualizando pedido com os seguintes dados:")
                    for key, value in update_data.items():
                        logging.info(f"   {key}: {value}")
                    logging.info("=" * 80)
                    
                    # 🎯 ATUALIZAÇÃO
                    update_response = supabase_client.table('orders').update(update_data).eq('id', external_reference).execute()
                    
                    logging.info(f"📊 Resposta da atualização:")
                    logging.info(f"   Data: {update_response.data}")
                    logging.info(f"   Count: {update_response.count if hasattr(update_response, 'count') else 'N/A'}")
                    
                    # 🔍 VERIFICAÇÃO: Buscar novamente para confirmar
                    logging.info(f"🔍 PASSO 3: Verificando se a atualização funcionou...")
                    verify_response = supabase_client.table('orders').select('status, status_pagamento, id_transacao_mp').eq('id', external_reference).execute()
                    
                    if verify_response.data:
                        dados_verificacao = verify_response.data[0] if isinstance(verify_response.data, list) else verify_response.data
                        logging.info("=" * 80)
                        logging.info(f"✅ VERIFICAÇÃO PÓS-UPDATE:")
                        logging.info(f"   Status no banco AGORA: {dados_verificacao.get('status')}")
                        logging.info(f"   Status pagamento AGORA: {dados_verificacao.get('status_pagamento')}")
                        logging.info(f"   ID transação MP: {dados_verificacao.get('id_transacao_mp')}")
                        logging.info("=" * 80)
                        
                        if dados_verificacao.get('status') == 'pending':
                            logging.info("🎉 SUCESSO TOTAL! Pedido atualizado corretamente!")
                            # Mesmo buraco do webhook do Asaas: o status virava
                            # 'pending' e ninguém avisava a loja.
                            _avisar_loja_pedido_pago(external_reference,
                                                     pedido_do_bd.get('restaurant_id'))
                        else:
                            logging.error(f"⚠️ PROBLEMA! Status esperado: 'pending', mas está: {dados_verificacao.get('status')}")
                    else:
                        logging.error("❌ ERRO: Não conseguiu verificar o pedido após update!")
                    
                else:
                    logging.error("=" * 80)
                    logging.error(f"❌ PROBLEMA CRÍTICO: Pedido {external_reference} NÃO ENCONTRADO no Supabase!")
                    logging.error(f"   Tipo do external_reference: {type(external_reference)}")
                    logging.error(f"   Valor do external_reference: '{external_reference}'")
                    logging.error("=" * 80)
                    
                    # 🔍 Tentar buscar pedidos similares
                    logging.info("🔍 Buscando pedidos recentes para diagnóstico...")
                    recent_orders = supabase_client.table('orders').select('id, status, status_pagamento').limit(5).execute()
                    if recent_orders.data:
                        logging.info("📋 Últimos 5 pedidos no banco:")
                        for order in recent_orders.data:
                            logging.info(f"   - ID: {order.get('id')} | Status: {order.get('status')} | Pagamento: {order.get('status_pagamento')}")
            
            elif status in ['pending', 'in_process']:
                logging.info(f"📝 Pagamento {resource_id} com status: {status} - mantendo pedido aguardando")
                
                # 🔄 Verificar se pedido existe (com retry para race condition)
                check_order = supabase_client.table('orders').select('id').eq('id', external_reference).execute()
                if not check_order.data:
                    logging.warning(f"⚠️ Pedido não encontrado. Aguardando 3 segundos...")
                    import time
                    gevent.sleep(3)
                    logging.info(f"🔄 RETRY: Verificando pedido {external_reference} novamente...")
                    check_order = supabase_client.table('orders').select('id').eq('id', external_reference).execute()
                
                if check_order.data:
                    supabase_client.table('orders').update({
                        'status_pagamento': status, 
                        'id_transacao_mp': resource_id
                    }).eq('id', external_reference).execute()
                    logging.info(f"✅ Status de pagamento do pedido {external_reference} atualizado para: {status}")
                else:
                    logging.error(f"❌ Pedido {external_reference} não encontrado mesmo após retry!")
                
            elif status == 'rejected':
                logging.warning(f"❌ Pagamento {resource_id} REJEITADO")
                
                # 🔄 Verificar se pedido existe (com retry para race condition)
                check_order = supabase_client.table('orders').select('id').eq('id', external_reference).execute()
                if not check_order.data:
                    logging.warning(f"⚠️ Pedido não encontrado. Aguardando 3 segundos...")
                    import time
                    gevent.sleep(3)
                    logging.info(f"🔄 RETRY: Verificando pedido {external_reference} novamente...")
                    check_order = supabase_client.table('orders').select('id').eq('id', external_reference).execute()
                
                if check_order.data:
                    supabase_client.table('orders').update({
                        'status': 'cancelled',
                        'status_pagamento': 'rejected',
                        'id_transacao_mp': resource_id,
                        'cancellation_reason': 'payment_rejected'
                    }).eq('id', external_reference).execute()
                    logging.info(f"✅ Pedido {external_reference} cancelado — pagamento rejeitado")
                else:
                    logging.error(f"❌ Pedido {external_reference} não encontrado mesmo após retry!")

        except Exception as e:
            logging.error("=" * 80)
            logging.error(f"❌ ERRO CRÍTICO ao processar webhook de pagamento: {e}", exc_info=True)
            logging.error("=" * 80)
            sentry_sdk.capture_exception(e)
            return jsonify({"status": "error", "message": "Erro ao processar webhook"}), 500
    
    logging.info("=" * 80)
    logging.info("✅ Webhook processado - retornando 200 OK")
    logging.info("=" * 80)
    return jsonify({"status": "ok"}), 200


# Status do Asaas que significam DINHEIRO ENTROU. RECEIVED é o PIX;
# CONFIRMED é o cartão aprovado (o valor cai no saldo depois, mas a venda já
# vale); RECEIVED_IN_CASH é baixa manual no painel.
ASAAS_STATUS_PAGOS = ('RECEIVED', 'CONFIRMED', 'RECEIVED_IN_CASH')

# Cartão em análise de risco: NÃO é recusa e NÃO é pagamento. Não dá pra
# aprovar nem pra cancelar — tem que esperar o Asaas decidir.
ASAAS_STATUS_INDEFINIDOS = ('AWAITING_RISK_ANALYSIS',)


def aprovar_pedido_asaas(pedido, payment_id, origem='webhook'):
    """Aplica a aprovação de um pedido pago no Asaas: divide o dinheiro, ativa
    o pedido para o restaurante e avisa a loja.

    PONTO ÚNICO, de propósito. Até 02/12/2026 esta conta morava SÓ dentro do
    webhook, e o pedido #1030 mostrou o buraco: se o webhook não chega, não
    existia nenhum outro caminho capaz de aprovar um pedido que o cliente
    pagou — e `get_payment()` do Asaas estava no código sem nenhum chamador.
    Agora o job de expiração (scheduler) também aprova, e as duas entradas
    usam exatamente esta função. Duplicar a divisão do dinheiro em dois
    lugares é o erro que este arquivo já cometeu antes (ver o comentário dos
    dois caminhos de gravação do pedido, mais acima).

    `pedido` é a linha inteira da tabela orders, já lida.
    Devolve True se aprovou agora, False se já estava aprovada.

    A trava de duplicidade é lê-e-confere, não é atômica: webhook e job
    caindo no mesmo instante podem os dois passar. Não dá dinheiro dobrado —
    o UPDATE grava valores calculados, não soma — mas a loja pode receber o
    aviso duas vezes. Não fiz trava no banco porque `status_pagamento` é NULL
    nos pedidos não pagos, e em Postgres `<> 'approved'` com NULL não casa:
    o filtro excluiria justamente os pedidos que precisam ser aprovados.
    """
    pedido_id = pedido.get('id')
    if pedido.get('status_pagamento') == 'approved':
        logging.info(f"⚠️ Pedido {pedido_id} já aprovado — ignorando ({origem})")
        return False

    valor_itens = float(pedido.get('total_amount_items') or 0)
    # Retirada vem congelada no pedido (ver o outro webhook logo acima).
    _retirada = bool(pedido.get('is_pickup'))
    comissao = float(calculate_platform_commission(
        valor_itens, pedido.get('restaurant_id'), retirada=_retirada))
    fee = float(pedido.get('delivery_fee') or 0)
    # Cupom da própria loja sai do repasse dela (gravado no pedido).
    _desc_parc = float(pedido.get('desconto_parceiro') or 0)
    # Entrega própria: o frete é da loja, não de entregador nenhum.
    repasse_rest, courier, margem = _split_online(
        valor_itens, fee, pedido.get('delivery_distance_km'), comissao, _desc_parc,
        # Retirada: sem entregador Inksa, mesmo ramo da entrega própria.
        (_retirada or _entrega_propria(pedido.get('restaurant_id'))))
    supabase_client.table('orders').update({
        'status': 'pending',  # ativa o pedido para o restaurante
        'status_pagamento': 'approved',
        'comissao_plataforma': round(comissao, 2),
        'valor_repassado_restaurante': repasse_rest,
        'valor_repassado_entregador': courier,
        'margem_frete': margem,
        'id_transacao_mp': str(payment_id),
        'payment_provider': 'asaas',
    }).eq('id', pedido_id).execute()
    logging.info(f"🎉 Pedido {pedido_id} APROVADO via Asaas ({origem})")
    # A loja PRECISA saber agora. Ver o porquê em _avisar_loja_pedido_pago.
    _avisar_loja_pedido_pago(pedido_id, pedido.get('restaurant_id'))
    return True


# ─── WEBHOOK DO ASAAS ────────────────────────────────────────────────────────
@mp_payment_bp.route('/pagamentos/webhook_asaas', methods=['POST'])
def asaas_webhook():
    """Notificações de cobrança do Asaas.

    Autenticação fail-closed pelo header 'asaas-access-token' (token definido
    por nós no cadastro do webhook, em ASAAS_WEBHOOK_TOKEN). Retorna 200 para
    eventos irrelevantes (senão o Asaas fica reenviando e pausa a fila).
    """
    if not asaas.verify_webhook_token(request):
        logging.warning("⚠️ Webhook Asaas rejeitado: token inválido/ausente")
        return jsonify({'error': 'Token inválido'}), 401

    data = request.get_json(silent=True) or {}
    event = data.get('event')
    payment = data.get('payment') or {}
    payment_id = payment.get('id')
    pedido_id = payment.get('externalReference')

    logging.info(f"📬 Webhook Asaas: event={event} payment={payment_id} pedido={pedido_id}")

    if not pedido_id or supabase_client is None:
        return jsonify({"status": "ignored"}), 200

    try:
        # PIX cai como RECEIVED; cartão confirmado cai como CONFIRMED
        if event in ('PAYMENT_CONFIRMED', 'PAYMENT_RECEIVED'):
            resp = supabase_client.table('orders').select('*').eq('id', pedido_id).execute()
            if not resp.data:
                gevent.sleep(3)  # race: webhook pode chegar antes do commit do pedido
                resp = supabase_client.table('orders').select('*').eq('id', pedido_id).execute()
            if not resp.data:
                logging.error(f"❌ Webhook Asaas: pedido {pedido_id} não encontrado")
                return jsonify({"status": "order_not_found"}), 200

            pedido = resp.data[0]
            # A conta do dinheiro mora em aprovar_pedido_asaas — o job de
            # expiração chama a MESMA função quando reconcilia.
            if not aprovar_pedido_asaas(pedido, payment_id, origem=event):
                return jsonify({"status": "already_processed"}), 200

        elif event == 'PAYMENT_REFUNDED':
            supabase_client.table('orders').update({
                'status_pagamento': 'refunded',
            }).eq('id', pedido_id).execute()
            logging.info(f"↩️ Pedido {pedido_id} marcado como reembolsado (Asaas)")

        elif event in ('PAYMENT_OVERDUE', 'PAYMENT_DELETED'):
            # Cobrança venceu/foi excluída sem pagamento: cancela só se o
            # pedido ainda estava aguardando pagamento.
            resp = supabase_client.table('orders').select('status').eq('id', pedido_id).execute()
            if resp.data and resp.data[0].get('status') == 'awaiting_payment':
                supabase_client.table('orders').update({
                    'status': 'cancelled',
                    'status_pagamento': 'expired',
                    'cancellation_reason': f'asaas_{event.lower()}',
                }).eq('id', pedido_id).execute()
                logging.info(f"🚫 Pedido {pedido_id} cancelado ({event})")

    except Exception as e:
        logging.error(f"❌ Erro no webhook Asaas: {e}", exc_info=True)
        sentry_sdk.capture_exception(e)
        # 500 faz o Asaas reenviar depois — comportamento desejado em erro nosso
        return jsonify({"status": "error"}), 500

    return jsonify({"status": "ok"}), 200


def preco_extra_das_opcoes(menu_item_id, opcoes):
    """Quanto as opções escolhidas somam ao preço do item, conferido no banco.

    O app manda só os IDs das opções. O NOME e o PREÇO vêm daqui — nunca do
    que o cliente enviou. Sem isto, bastaria mandar {"preco_extra": -20} pra
    comprar barato: opção paga seria a porta de fraude de preço mais fácil que
    este sistema já teve.

    Confere também que a opção PERTENCE ao item pedido. Sem essa checagem dava
    pra colar o adicional de R$ 0,50 de um prato no preço de outro.

    Devolve (extra_unitario, descricao). A descrição é o que fica gravado no
    pedido e sai na comanda — sem ela impressa, a cozinha faz errado e o app
    leva a culpa por um pedido que registrou certo.

    Lança ValueError se a opção não existe, não é do item ou está indisponível.
    """
    # QUANTIDADE POR OPÇÃO: "açaí com 3 de banana" é uma opção só, três vezes.
    # O teto de quantas UNIDADES cabem é do grupo (max_escolhas) e continua
    # sendo conferido no app; aqui a trava é outra e mais dura: quantidade tem
    # que ser inteiro positivo e pequena. Sem isso, um pedido com qtd negativa
    # baixaria o preço do item — e qtd gigante estouraria o total.
    quantidades = {}
    for o in (opcoes or []):
        oid = o.get('id') if isinstance(o, dict) else o
        if not oid:
            continue
        try:
            q = int((o or {}).get('qtd', 1)) if isinstance(o, dict) else 1
        except (TypeError, ValueError):
            q = 1
        q = max(1, min(q, 20))
        quantidades[str(oid)] = quantidades.get(str(oid), 0) + q

    ids = list(quantidades.keys())
    if not ids:
        return 0.0, ''

    # !inner força o vínculo com o grupo: a mesma consulta confere existência,
    # disponibilidade e dono do item.
    res = supabase_client.table('menu_item_options') \
        .select('id, nome, preco_extra, menu_item_option_groups!inner(item_id, nome)') \
        .in_('id', ids) \
        .eq('disponivel', True) \
        .eq('menu_item_option_groups.item_id', str(menu_item_id)) \
        .execute()
    achadas = res.data or []

    if len(achadas) != len(ids):
        raise ValueError("Opção do item inválida ou indisponível.")

    extra = 0.0
    partes = []
    for r in achadas:
        # Confere o dono também em Python. O filtro do PostgREST já garante,
        # mas esta é a linha que decide preço: uma trava barata a mais aqui
        # custa menos que um pedido cobrado errado.
        grupo = r.get('menu_item_option_groups') or {}
        if str(grupo.get('item_id')) != str(menu_item_id):
            raise ValueError("Opção não pertence a este item.")
        q = quantidades.get(str(r.get('id')), 1)
        extra += float(r.get('preco_extra') or 0) * q
        rotulo = f"{q}x {r.get('nome')}" if q > 1 else str(r.get('nome'))
        partes.append(f"{grupo.get('nome') or 'Opção'}: {rotulo}")

    return round(extra, 2), ' · '.join(partes)


def itens_com_nome_das_opcoes(itens):
    """Grava o NOME de cada opção junto do pedido, não só o id.

    O app manda `opcoes: [{id}]` de propósito — quem decide preço é o servidor.
    Só que o pedido era gravado exatamente assim, com ids crus, e aí a comanda
    e a tela do parceiro não tinham como mostrar "presunto": elas leem o
    pedido, não o cardápio.

    Pior que ilegível: EFÊMERO. No dia em que a loja renomeia "presunto" ou
    apaga a opção, o id do pedido antigo deixa de resolver e o histórico perde
    o que foi vendido. Pedido tem que se explicar sozinho anos depois.

    Best-effort: se a busca falhar, devolve os itens como vieram. Enfeitar o
    histórico não pode derrubar a criação do pedido.
    """
    try:
        ids = []
        for it in (itens or []):
            for o in (it.get('opcoes') or []):
                if isinstance(o, dict) and o.get('id'):
                    ids.append(str(o['id']))
        if not ids:
            return itens

        res = supabase_client.table('menu_item_options') \
            .select('id, nome, preco_extra, menu_item_option_groups(nome)') \
            .in_('id', list(dict.fromkeys(ids))).execute()
        por_id = {str(r['id']): r for r in (res.data or [])}

        enriquecidos = []
        for it in (itens or []):
            novo = dict(it)
            if novo.get('opcoes'):
                enriq = []
                for o in novo['opcoes']:
                    if not (isinstance(o, dict) and o.get('id')):
                        continue
                    ref = por_id.get(str(o['id'])) or {}
                    try:
                        qtd = max(1, min(int(o.get('qtd', 1)), 20))
                    except (TypeError, ValueError):
                        qtd = 1
                    enriq.append({
                        'id': str(o['id']),
                        'nome': ref.get('nome') or '',
                        'grupo': (ref.get('menu_item_option_groups') or {}).get('nome') or '',
                        'preco_extra': float(ref.get('preco_extra') or 0),
                        'qtd': qtd,
                    })
                novo['opcoes'] = enriq
            enriquecidos.append(novo)
        return enriquecidos
    except Exception:
        logging.warning("Não consegui gravar o nome das opções no pedido", exc_info=True)
        return itens
