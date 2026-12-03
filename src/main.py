# --- Gevent: precisa ser a primeira coisa a rodar, antes de qualquer import
# que abra sockets (psycopg2, requests, etc.) — senão o monkey-patch chega
# tarde e as conexoes continuam bloqueantes mesmo com o worker gevent.
# (Usamos gevent, não eventlet: o gunicorn 26+ removeu o worker "eventlet".)
from gevent import monkey as _gevent_monkey
_gevent_monkey.patch_all()
# psycopg2 usa a libpq em C pro I/O de rede: o monkey-patch do gevent nao
# enxerga isso sozinho. Sem esse patch extra, UMA query lenta trava o worker
# inteiro (inclusive o /healthz), mesmo rodando `gunicorn -k gevent`.
from psycogreen.gevent import patch_psycopg
patch_psycopg()

import os
import sys
import logging
from pathlib import Path
from datetime import datetime
from flask import Flask, jsonify, request, Blueprint, make_response
from flask_cors import CORS
from flask_compress import Compress
from flask_socketio import SocketIO
from dotenv import load_dotenv
import mercadopago
import psycopg2
import re

# --- Sentry Error Monitoring ---
import sentry_sdk
from sentry_sdk.integrations.flask import FlaskIntegration

# ⚠️ O DSN VEM SÓ DA VARIÁVEL DE AMBIENTE — ele já esteve CRAVADO aqui como
# valor padrão, e isso tornava o Sentry impossível de desligar: tirar a
# variável no Render não fazia efeito nenhum, porque o código caía no valor
# escrito. O comentário logo abaixo sempre disse "configure em Render", e o
# fallback contradizia isso em silêncio.
#
# Importa porque o Sentry NÃO ESTÁ ENTREGANDO. O log do Render de 24/09/2026
# mostra a causa: a conexão com o endpoint dele morre no TLS —
#   SSLError(SSLEOFError(8, '[SSL: UNEXPECTED_EOF_WHILE_READING] ...')):
#   /api/4511445160099840/envelope/
# Cada evento vira 3 tentativas perdidas, e o desligamento do worker espera
# até 2s tentando despachar o que ficou na fila. Num serviço com UM worker,
# isso é tempo que custa. E o ruído atrapalha o log do Render, que hoje é a
# ÚNICA fonte de diagnóstico justamente porque o Sentry não funciona.
#
# Agora dá pra desligar (apagar a variável) ou religar sem deploy.
SENTRY_DSN = os.environ.get("SENTRY_DSN", "").strip()
if SENTRY_DSN:
    sentry_sdk.init(
        dsn=SENTRY_DSN,
        integrations=[FlaskIntegration()],
        traces_sample_rate=0.05,
        environment=os.environ.get("FLASK_ENV", "production"),
    )
    logging.info("Sentry inicializado com sucesso")
else:
    logging.info("Sentry DESLIGADO (sem SENTRY_DSN). Erros ficam só no log do Render.")
# Variável de ambiente SENTRY_DSN: configure em Render → Environment Variables

# --- Configuração de Path e Logging ---
current_dir = Path(__file__).parent
project_root = current_dir.parent
sys.path.insert(0, str(project_root))

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

load_dotenv()

# --- Importações dos Blueprints ---
try:
    from src.routes.auth import auth_bp
    from src.routes.orders import orders_bp
    from src.routes.parceiro_api import parceiro_api_bp, parceiro_credenciais_bp
    from src.routes.menu import menu_bp
    from src.routes.upload import upload_bp
    from src.routes.restaurant import restaurant_bp
    from src.routes.payment import mp_payment_bp
    from src.routes.delivery_calculator import delivery_calculator_bp
    from src.routes.admin import admin_bp
    from src.routes.payouts import payouts_bp
    from src.routes.delivery_auth_profile import delivery_auth_profile_bp
    from src.routes.delivery_orders import delivery_orders_bp
    from src.routes.delivery_stats_earnings import delivery_stats_earnings_bp
    from src.routes.banners import banners_bp
    from src.utils.helpers import supabase, supabase_admin
    # >>> importa também o blueprint “admin” de gamificação
    from src.routes.gamification_routes import gamification_bp, admin_gamification_bp
    from src.routes.challenges_routes import challenges_bp
    from src.routes.categories import categories_bp
    from src.routes.analytics import analytics_bp
    from .routes.analytics_admin import analytics_admin_bp
    from src.routes.admin_logs import admin_logs_bp
    from src.routes.admin_users import admin_users_bp, legacy_admin_users_bp
    from src.routes.client import client_bp
    from src.routes.settings import settings_bp
    from src.routes.public import public_bp
    from src.routes.social_admin import social_admin_bp
    from src.routes.support import support_bp
    from src.routes.admin_permissions import admin_permissions_bp
    from src.routes.avaliacao.restaurante_reviews import restaurante_reviews_bp
    from src.routes.avaliacao.entregador_reviews import entregador_reviews_bp
    from src.routes.avaliacao.menu_item_reviews import menu_item_reviews_bp
    from src.routes.avaliacao.cliente_reviews import cliente_reviews_bp
    from src.routes.public_restaurants import public_restaurants_bp
    from src.routes.fcm_routes import fcm_bp
    from src.routes.tracking_routes import tracking_bp
    from src.routes.coupons_routes import coupons_bp
    from src.routes.whatsapp_bot import whatsapp_bp
    from src.routes.chat_routes import chat_bp
    from src.routes.club_routes import club_bp
    from src.routes.referrals_routes import referrals_bp
    from src.routes.referrals_admin import referrals_admin_bp
    from src.routes.campanhas import campanhas_bp, campanhas_admin_bp
    from src.scheduler import start_scheduler
except ImportError as e:
    logging.error(f"Erro de importação: {e}")
    raise

# --- Inicialização do App ---
app = Flask(__name__)
app.url_map.strict_slashes = False
Compress(app)

# --- JSON encoder: serializa date/datetime/Decimal/UUID em todos jsonify() ---
from src.utils.helpers import CustomJSONEncoder
try:
    # Flask >= 2.3 (provider-based)
    from flask.json.provider import DefaultJSONProvider
    import datetime as _dt
    import decimal as _dec
    import uuid as _uuid

    class _InksaProvider(DefaultJSONProvider):
        def default(self, obj):
            if isinstance(obj, _dec.Decimal):
                return float(obj)
            if isinstance(obj, (_dt.datetime, _dt.date, _dt.time)):
                return obj.isoformat()
            if isinstance(obj, _uuid.UUID):
                return str(obj)
            return super().default(obj)

    app.json = _InksaProvider(app)
except Exception:
    # Fallback Flask < 2.3
    app.json_encoder = CustomJSONEncoder

# --- Rate Limiting ---
from flask import jsonify as _jsonify
from src.extensions import limiter

limiter.init_app(app)

@app.errorhandler(429)
def ratelimit_error(e):
    return _jsonify({
        "error": "Muitas requisições. Aguarde um momento e tente novamente.",
        "retry_after": str(e.description)
    }), 429

# --- Segredos: nunca cair para um default inseguro e conhecido ---
import secrets as _secrets

def _secure_secret(env_name, weak_default):
    """Retorna o segredo do ambiente. Se ausente ou igual ao default inseguro,
    gera um valor aleatório (fail-closed) e avisa para configurar no Render —
    em vez de subir com uma chave pública conhecida."""
    val = os.environ.get(env_name)
    if not val or val == weak_default:
        logging.critical(
            "%s nao configurado (ou usando default inseguro). Gerando valor "
            "aleatorio temporario — CONFIGURE %s nas variaveis do Render!",
            env_name, env_name,
        )
        return _secrets.token_urlsafe(48)
    return val

# --- Configuração do Banco para Gamificação ---
# Usa a MESMA conexão blindada (timeouts TCP + statement_timeout) do resto do
# app — senão uma query de gamificação travada derrubaria o worker igual ao
# incidente 2026-07-11 (ver helpers.connect_hardened).
#
# ⚠️ E AGORA PELO POOL. Isto aqui chamava connect_hardened DIRETO, passando por
# fora de get_db_connection() e portanto por fora do pool: toda pontuação e todo
# desafio abriam conexão NOVA, com handshake TLS+auth completo. Entre o Render
# (América do Norte) e o Supabase (São Paulo) isso custa ~0,5s CADA.
#
# No /complete do entregador são 4 a 6 dessas seguidas, depois de o pedido já
# estar fechado — parte do modal preso de 15-20s medido no primeiro pedido de
# teste real, em 06/09/2026.
#
# get_db_connection() já tenta o pool e cai sozinho na conexão direta se ele
# falhar, então isto não perde nenhuma proteção. Só precisa LEVANTAR quando não
# houver conexão: a gamificação espera exceção, não None (ver o comentário em
# helpers.connect_hardened). _PooledConn implementa __enter__/__exit__, então os
# 33 blocos `with conn:` da gamificação seguem funcionando.
# ⚠️ REVERTIDO EM 06/09/2026, MESMO DIA, DEPOIS DE DERRUBAR A API.
#
# Eu tinha trocado por get_db_connection() para aproveitar o pool e economizar
# ~0,5s por chamada. O ganho era real; o efeito colateral, fatal.
#
# gamification_routes.py abre conexão 32 vezes e fecha 31. challenges_routes.py
# abre 4 e fecha 3. Esses dois vazamentos SEMPRE existiram e eram inofensivos:
# conexão direta vazada é coletada e o Postgres derruba sozinho.
#
# Vinda do POOL, a conexão vazada nunca volta — some do pool de vez. Com
# DB_POOL_MAXCONN=12, bastaram algumas passadas por essas rotas pra esgotar.
# Aí toda requisição fica esperando conexão que não vem: WORKER TIMEOUT no
# gunicorn às 18:26 e o master caiu. A API ficou fora do ar.
#
# O caminho certo é consertar os dois vazamentos PRIMEIRO e só então religar o
# pool aqui — com o pool, um vazamento deixa de ser desleixo e vira apagão.
from src.utils.helpers import connect_hardened as _connect_hardened
app.config["DB_CONN_FACTORY"] = lambda: _connect_hardened(os.environ["DATABASE_URL"])
app.config["GAMIFICATION_INTERNAL_TOKEN"] = _secure_secret(
    "GAMIFICATION_INTERNAL_TOKEN", "token-secreto-trocar"
)

config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.py')
if os.path.exists(config_path):
    app.config.from_pyfile(config_path)
else:
    logging.warning("Arquivo config.py não encontrado. Usando configurações padrão.")

app.config['SECRET_KEY'] = _secure_secret('JWT_SECRET', 'fallback-secret-key-change-in-production')
app.config.update(
    SESSION_COOKIE_SAMESITE="None",
    SESSION_COOKIE_SECURE=True,
)

# ---------------- CORS ROBUSTO ----------------
PROD_ORIGINS = [
    "https://clientes.inksadelivery.com.br",
    "https://restaurantes.inksadelivery.com.br",
    "https://restaurante.inksadelivery.com.br",
    "https://entregadores.inksadelivery.com.br",
    "https://admin.inksadelivery.com.br",
    "https://app.inksadelivery.com.br",
    # Landing page institucional (consome endpoints públicos, ex.: /dia-i)
    "https://inksadelivery.com.br",
    "https://www.inksadelivery.com.br",
]
VERCEL_BASE = ".vercel.app"
LOCAL_HOSTS = [
    "http://localhost:3000", "http://127.0.0.1:3000",
    "http://localhost:5173", "http://127.0.0.1:5173",
]
EXTRA = [o.strip() for o in os.environ.get("EXTRA_ALLOWED_ORIGINS", "").split(",") if o.strip()]
ALLOWED_ORIGINS = set(PROD_ORIGINS + LOCAL_HOSTS + EXTRA)

def is_allowed_origin(origin: str) -> bool:
    if not origin:
        return False
    if origin in ALLOWED_ORIGINS:
        return True
    if origin.endswith(VERCEL_BASE):
        return True
    if re.match(r"^http://localhost:\d+$", origin) or re.match(r"^http://127\.0\.0\.1:\d+$", origin):
        return True
    return False

# Usa o MESMO allowlist do is_allowed_origin (em vez de "*"), pois "*" com
# credenciais libera qualquer origem. Inclui os domínios de produção, *.vercel.app
# e localhost — alinhado aos handlers manuais abaixo.
CORS(
    app,
    resources={r"/api/*": {"origins": list(ALLOWED_ORIGINS) + [re.compile(r"^https://.*\.vercel\.app$")]}},
    supports_credentials=True,
    allow_headers=["Content-Type", "Authorization"],
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
)

@app.before_request
def handle_preflight():
    if request.method == "OPTIONS":
        origin = request.headers.get("Origin", "")
        resp = make_response()
        if is_allowed_origin(origin):
            resp.headers["Access-Control-Allow-Origin"] = origin
        else:
            resp.headers["Access-Control-Allow-Origin"] = "null"
        resp.headers["Vary"] = "Origin"
        resp.headers["Access-Control-Allow-Credentials"] = "true"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, PATCH, DELETE, OPTIONS"
        return resp, 204

# ── Quanto tempo o SERVIDOR levou, separado da rede ───────────────────────────
# Sem isto, "a rota está lenta" é sempre ambíguo: daqui até o Render são ~170ms
# de ida e volta, e o Render até o Supabase (São Paulo) outros ~170ms por
# consulta. Medindo só do lado de fora não dá pra saber o que atacar — passei
# por isso hoje, achando que uma rota de 3 consultas custava 3x uma de 1.
# Custo: uma subtração por requisição.
@app.before_request
def _marca_inicio_da_requisicao():
    import time as _t
    from flask import g as _g
    _g._t_inicio = _t.monotonic()


@app.after_request
def add_server_timing(response):
    import time as _t
    from flask import g as _g
    t0 = getattr(_g, "_t_inicio", None)
    if t0 is not None:
        ms = (_t.monotonic() - t0) * 1000.0
        response.headers["X-Tempo-Servidor-Ms"] = f"{ms:.1f}"
        # Padrão que o DevTools do navegador entende e desenha na aba Network.
        partes = [f"app;dur={ms:.1f}"]
        # Esta rota rodou sem transação? Sem expor isso, um tempo de 529ms é
        # ambíguo: pode ser 3 consultas COM autocommit ou 1 consulta SEM ele —
        # e o conserto é diferente em cada caso.
        if getattr(_g, "_db_sem_transacao", False):
            partes.append("sem_transacao;dur=0")
        response.headers["Server-Timing"] = ", ".join(partes)
    return response


_CACHEABLE_PREFIXES = ('/api/restaurants', '/api/menu', '/api/banners', '/api/categories')

@app.after_request
def add_cache_headers(response):
    if request.method == 'GET' and response.status_code == 200:
        if any(request.path.startswith(p) for p in _CACHEABLE_PREFIXES):
            response.headers.setdefault('Cache-Control', 'public, max-age=120')
    return response


@app.after_request
def add_cors_headers(response):
    origin = request.headers.get("Origin", "")
    if is_allowed_origin(origin):
        response.headers.setdefault("Access-Control-Allow-Origin", origin)
        response.headers.setdefault("Vary", "Origin")
        response.headers.setdefault("Access-Control-Allow-Credentials", "true")
        response.headers.setdefault("Access-Control-Allow-Headers", "Content-Type, Authorization")
        response.headers.setdefault("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS")
    return response

# --- Configuração do SocketIO ---
socketio = SocketIO(app, cors_allowed_origins="*", async_mode='gevent', logger=False, engineio_logger=False)

# --- REGISTRO DE BLUEPRINTS ---
app.register_blueprint(banners_bp, url_prefix='/api/banners')
app.register_blueprint(auth_bp, url_prefix='/api/auth')
app.register_blueprint(public_restaurants_bp, url_prefix='/api/restaurants')
app.register_blueprint(client_bp, url_prefix='/api/client')
app.register_blueprint(restaurant_bp, url_prefix='/api/restaurant')
app.register_blueprint(menu_bp, url_prefix='/api/menu')
app.register_blueprint(upload_bp, url_prefix='/api/upload')
app.register_blueprint(orders_bp, url_prefix='/api/orders')

# API pública de parceiro (PDV/ERP). Versionada na URL de propósito: contrato
# público não se desfaz — quando precisar mudar formato, nasce /v2 e a v1
# continua no ar até os integradores migrarem.
app.register_blueprint(parceiro_api_bp, url_prefix='/api/parceiro/v1')
# Gerência das credenciais: login normal do parceiro, NÃO o token da API.
app.register_blueprint(parceiro_credenciais_bp, url_prefix='/api/parceiro/credenciais')
app.register_blueprint(categories_bp, url_prefix='/api/categories')
app.register_blueprint(analytics_bp, url_prefix='/api/analytics')
app.register_blueprint(analytics_admin_bp, url_prefix="/api/analytics")

# Gamificação (apps) e Gamificação (Admin)
app.register_blueprint(gamification_bp, url_prefix='/api/gamification')
app.register_blueprint(admin_gamification_bp, url_prefix='/api/admin/gamification')
app.register_blueprint(challenges_bp, url_prefix='/api/challenges')

# Pagamento
app.register_blueprint(mp_payment_bp, url_prefix='/api')

# --- Rotas de Delivery agrupadas sob /api/delivery ---
delivery_bp = Blueprint('delivery', __name__, url_prefix='/api/delivery')
delivery_bp.register_blueprint(delivery_auth_profile_bp)
delivery_bp.register_blueprint(delivery_orders_bp, url_prefix='/orders')
delivery_bp.register_blueprint(delivery_stats_earnings_bp, url_prefix='/stats')
delivery_bp.register_blueprint(delivery_calculator_bp)
app.register_blueprint(delivery_bp)

# --- Novas Features: FCM, Rastreamento, Cupons, Chat ---
app.register_blueprint(fcm_bp, url_prefix='/api/profile')
app.register_blueprint(tracking_bp, url_prefix='/api/deliveries')
app.register_blueprint(coupons_bp, url_prefix='/api/coupons')
# Bot do WhatsApp (Cloud API da Meta). Fica inerte enquanto WHATSAPP_TOKEN
# nao existir, entao pode subir antes da conta da Meta estar pronta.
app.register_blueprint(whatsapp_bp, url_prefix='/api/whatsapp')
app.register_blueprint(chat_bp, url_prefix='/api/chat')
app.register_blueprint(club_bp, url_prefix='/api/club')
app.register_blueprint(referrals_bp, url_prefix='/api/referrals')
app.register_blueprint(referrals_admin_bp, url_prefix='/api/admin/referrals')
# Origem do cliente. O /clique é público (roda antes de existir conta); o
# /atribuir exige login; o admin vê o funil.
app.register_blueprint(campanhas_bp, url_prefix='/api/campanha')
app.register_blueprint(campanhas_admin_bp, url_prefix='/api/admin/campanhas')

# --- Rotas de Admin ---
app.register_blueprint(admin_bp, url_prefix='/api/admin')
app.register_blueprint(payouts_bp, url_prefix='/api/admin/payouts')
app.register_blueprint(admin_logs_bp, url_prefix='/api/admin/logs')
app.register_blueprint(settings_bp, url_prefix='/api/admin/settings')
app.register_blueprint(public_bp, url_prefix='/api/public')
app.register_blueprint(social_admin_bp, url_prefix='/api/admin/social')
app.register_blueprint(support_bp, url_prefix='/api/support')
app.register_blueprint(admin_permissions_bp, url_prefix='/api/admin/permissions')

# Users: oficial e legacy
app.register_blueprint(admin_users_bp, url_prefix='/api/users')
app.register_blueprint(legacy_admin_users_bp, url_prefix='/api/admin/users')

# --- Rotas de Avaliação agrupadas sob /api/review ---
app.register_blueprint(restaurante_reviews_bp, url_prefix='/api/review')
app.register_blueprint(entregador_reviews_bp, url_prefix='/api/review')
app.register_blueprint(menu_item_reviews_bp, url_prefix='/api/review')
app.register_blueprint(cliente_reviews_bp, url_prefix='/api/review')

# --- Scheduler de Payouts Automáticos ---
# Guard: Werkzeug reloader spawns a child process with WERKZEUG_RUN_MAIN=true.
# We start the scheduler only in the child (or in non-debug/production mode)
# to avoid two scheduler instances during local development.
import os as _os
_in_reloader_child = _os.environ.get("WERKZEUG_RUN_MAIN") == "true"
_debug_mode = _os.environ.get("FLASK_DEBUG", "false").lower() == "true"
if not _debug_mode or _in_reloader_child:
    try:
        start_scheduler(app)
    except Exception as _sched_err:
        logging.warning(f"Scheduler não pôde ser iniciado: {_sched_err}")

# --- Inicialização de Serviços Externos ---
MERCADO_PAGO_ACCESS_TOKEN = os.environ.get("MERCADO_PAGO_ACCESS_TOKEN")
if MERCADO_PAGO_ACCESS_TOKEN:
    app.mp_sdk = mercadopago.SDK(MERCADO_PAGO_ACCESS_TOKEN)
    logging.info("Mercado Pago SDK inicializado com sucesso")
else:
    app.mp_sdk = None
    logging.warning("MERCADO_PAGO_ACCESS_TOKEN não encontrado!")

# --- Rotas de Status e Debug ---
@app.route('/')
def index():
    return jsonify({"status": "online", "message": "Servidor Inksa funcionando!"})

@app.route('/health')
def health_check_simple():
    return jsonify({
        "status": "ok",
        "message": "Server is running",
        "timestamp": datetime.now().isoformat(),
        "service": "Inksa Delivery API"
    }), 200

@app.route('/healthz')
def healthz():
    return jsonify({"status": "ok"}), 200

@app.route('/api/healthz')
def api_healthz():
    return jsonify({"status": "ok"}), 200

@app.route('/api/debug/routes')
def debug_routes():
    # FECHADO PARA ADMIN (03/12/2026). Era público: 38 KB com o mapa das 313
    # rotas da plataforma, as de admin incluídas. Mapa de rotas não é segredo
    # em si, mas entregar o índice inteiro a quem não entrou é dar a planta da
    # casa de graça — e esta rota existe só pra depurar.
    from src.utils.helpers import get_user_id_from_token
    _, user_type, error = get_user_id_from_token(request.headers.get("Authorization"))
    if error or user_type != "admin":
        return jsonify({"error": "Acesso negado"}), 403
    rules = []
    for rule in app.url_map.iter_rules():
        methods = sorted(m for m in rule.methods if m not in ('HEAD',))
        rules.append({"rule": str(rule), "methods": methods, "endpoint": rule.endpoint})
    return jsonify({"routes": rules})

@app.route('/api/health')
def health_check():
    # Executa uma consulta real: valida a conexão de verdade e conta como
    # atividade no Supabase, evitando a pausa automática do plano gratuito.
    #
    # ⚠️ A SONDA USA `supabase_admin` (03/12/2026). Com o cliente compartilhado
    # isto dizia `database: "error"` / `status: "degraded"` o TEMPO TODO, com o
    # banco perfeito: `auth.sign_in_with_password` troca o Authorization do
    # cliente inteiro, ele perde o service_role, e aí o SELECT em `orders`
    # bate na RLS e é negado. Sinal de saúde permanentemente errado é pior que
    # nenhum — quando houver apagão de verdade, ninguém vai notar a diferença.
    _db_probe = supabase_admin or supabase
    db_status = "disconnected"
    if _db_probe:
        try:
            _db_probe.table("orders").select("id").limit(1).execute()
            db_status = "connected"
        except Exception as exc:
            logger.warning(f"Health check: consulta ao banco falhou: {exc}")
            db_status = "error"
    # Provedores de pagamento/repasse ativos. O Asaas é o atual (PAYMENT_PROVIDER=
    # asaas); o Mercado Pago virou legado. A tela de Integrações lê isto pra
    # mostrar o provider certo em vez de só "Mercado Pago".
    import os
    _payment_provider = (os.environ.get("PAYMENT_PROVIDER") or "mercadopago").strip().lower()
    _payout_provider = (os.environ.get("PAYOUT_PROVIDER") or "mock").strip().lower()
    _asaas_configured = bool(os.environ.get("ASAAS_API_KEY"))
    _asaas_env = (os.environ.get("ASAAS_ENV") or "sandbox").strip().lower()
    # Termômetro do pool de conexão. Sem isto, "o pool está funcionando?" só se
    # responde no painel do Render — e a queda pra conexão direta é um warning
    # que ninguém lê. Cada conexão nova custa ~0,5s (Oregon <-> São Paulo), e
    # uma rota qualquer abre várias: é o custo mais caro e mais invisível que a
    # API tem. Só leitura, não muda comportamento nenhum.
    try:
        from .utils.helpers import pool_status as _pool_status
        _pool = _pool_status()
    except Exception as _e_pool:
        _pool = {"erro_ao_ler": str(_e_pool)}
    # Termômetro do MOTOR DE DESPACHO. Até 17/09/2026 o motor só rodava quando
    # um entregador puxava a lista com a tela ligada; agora ele tem um job
    # próprio a cada 10s. Só que esse job é calado de propósito (8.640 rodadas
    # por dia), então sem isto aqui "o motor está batendo?" não tinha resposta
    # — e, sem pedido pendente pra observar, nem o comportamento respondia.
    # `ultima_rodada` mais velha que ~1 minuto significa relógio parado.
    try:
        from .scheduler import dispatch_status as _dispatch_status
        _despacho = _dispatch_status()
    except Exception as _e_disp:
        _despacho = {"erro_ao_ler": str(_e_disp)}
    return jsonify({
        "despacho": _despacho,
        "status": "ok" if db_status == "connected" else "degraded",
        "timestamp": datetime.now().isoformat(),
        "service": "inksa-auth-flask",
        "version": "1.0.0",
        "db_pool": _pool,
        # Qual commit está REALMENTE rodando. O Render injeta esta variável a
        # cada deploy. Sem isto, "a correção já subiu?" só dava pra responder
        # olhando o comportamento — e quando a correção é uma trava que só
        # aparece no caso ruim, o comportamento não distingue nada. Em 17/08
        # isso custou meia hora de suposição em cima de um pedido de 200 kg.
        "commit": (os.environ.get("RENDER_GIT_COMMIT") or "local")[:8],
        # O push nativo consegue SAIR daqui? Mesma história do commit: sem
        # expor, "o entregador é avisado com o app em segundo plano?" só se
        # responde por tentativa e erro num aparelho. O arquivo é um Secret
        # File do Render; se faltar, o firebase_admin nem inicializa e todo
        # envio de push falha calado.
        "fcm": ("ok" if os.path.exists("/etc/secrets/firebase-service-account.json")
                else "sem credencial"),
        # Canal de aviso do monitor. Mesma lógica do fcm: sem expor, só se
        # descobre que o e-mail não sai no dia em que ele precisava sair.
        "smtp": ("ok" if (os.environ.get("SMTP_HOST") and os.environ.get("SMTP_USERNAME")
                          and os.environ.get("SMTP_PASSWORD")) else "sem credencial"),
        "database": db_status,
        "mercado_pago": "configured" if app.mp_sdk else "not_configured",
        "payment_provider": _payment_provider,
        "payout_provider": _payout_provider,
        "asaas": "configured" if _asaas_configured else "not_configured",
        "asaas_env": _asaas_env,
    }), 200


# --- Handlers de SocketIO ---
@socketio.on('connect')
def handle_connect():
    logger.info(f'Cliente conectado via WebSocket: {request.sid}')
    return {'status': 'connected', 'sid': request.sid}

@socketio.on('disconnect')
def handle_disconnect():
    logger.info(f'Cliente desconectado: {request.sid}')

@socketio.on('ping')
def handle_ping(data):
    logger.info(f'Ping recebido de {request.sid}: {data}')
    return {'response': 'pong', 'sid': request.sid}

# --- Handlers de Erro ---
@app.errorhandler(404)
def not_found(error):
    return jsonify({"error": "Endpoint não encontrado", "path": request.path}), 404

@app.errorhandler(500)
def internal_error(error):
    logger.error(f"Erro interno: {error}", exc_info=True)
    return jsonify({"error": "Erro interno do servidor"}), 500

@app.errorhandler(405)
def method_not_allowed(error):
    return jsonify({"error": "Método não permitido", "method": request.method}), 405

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    debug = os.environ.get('FLASK_DEBUG', 'False').lower() == 'true'
    logger.info(f"Iniciando servidor na porta {port} (debug: {debug})")
    socketio.run(app, host='0.0.0.0', port=port, debug=debug, use_reloader=debug)
