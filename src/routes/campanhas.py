# -*- coding: utf-8 -*-
# src/routes/campanhas.py
"""DE ONDE VEM O CLIENTE — o funil de uma campanha.

Nasceu pra medir uma publi paga no Instagram, mas não tem nada do
influenciador aqui: o código é texto livre e a campanha passa a existir no
instante em que alguém clica num link que a carrega. Sem cadastro, sem
aprovação, sem CRUD. Inventa o código, põe no link (`?de=guga`), conta.

Ser geral em vez de "a campanha do fulano" não é generalização gratuita: 40
cadastros é bom? Só comparando com o que entra sozinho numa semana normal. O
balde "sem campanha" é metade da resposta, e ele só existe se tudo for medido.

TRÊS DEGRAUS, e a confiança cresce a cada um:

  1. clique   — rota PÚBLICA, sem login. Número mole: qualquer um pode mandar
                POST e inflar. Serve pro funil ter topo, não como prova.
  2. cadastro — exige conta. Carimbado no PERFIL, uma vez só.
  3. pedido   — exige pagamento. É o número que decide se a publi se pagou.

Quem paga publi olha o degrau 3. Os outros dois existem pra dizer ONDE o funil
vaza: muita chegada e pouco cadastro é problema da nossa tela; muito cadastro
e pouco pedido é problema de oferta.
"""
import hashlib
import logging
import os
import re

from flask import Blueprint, jsonify, request

from ..utils.helpers import get_db_connection, get_user_id_from_token
from ..utils.decorators import admin_required
from src.extensions import limiter

logger = logging.getLogger(__name__)
campanhas_bp = Blueprint('campanhas', __name__)
campanhas_admin_bp = Blueprint('campanhas_admin', __name__)

# O que é um código aceitável. Estreito de propósito: esta lista alimenta uma
# rota pública, então sem isto a tela do admin viraria vitrine pra qualquer
# texto que um estranho resolvesse mandar. Minúsculas pra `guga`, `Guga` e
# `GUGA` serem a MESMA campanha — o link vai ser digitado errado, e três
# baldes pro mesmo influenciador é o mesmo que não medir.
_FORMATO = re.compile(r'^[a-z0-9][a-z0-9_-]{1,31}$')


def normalizar(bruto):
    """Devolve o código limpo, ou None se não serve."""
    c = (bruto or '').strip().lower()
    if not _FORMATO.match(c):
        return None
    return c


# ---------------------------------------------------------------------------
# QUEM CHEGOU: separar PESSOA de ACESSO.
#
# Até 05/11/2026 esta tabela só tinha código e horário, e por isso contava
# acesso. Olhando os 123 registros da campanha da scooter um a um apareceram
# rajadas impossíveis pra gente — 6 em 2 segundos, 9 em 39 segundos — e não
# havia como distinguir "uma pessoa contada seis vezes" de "seis robôs".
# As duas explicações levam a decisões OPOSTAS sobre voltar a gastar verba,
# então a diferença não é detalhe.
# ---------------------------------------------------------------------------

# Fragmentos de User-Agent que denunciam robô. Minúsculas; a comparação também.
#
# `facebookexternalhit` e `meta-externalagent` são os que mais importam aqui:
# são o próprio Facebook buscando a prévia do link toda vez que ele aparece
# num post, num story ou numa mensagem. Eles chegam pelo MESMO link do anúncio
# e por isso sempre estiveram misturados com as pessoas.
#
# ⚠️ `powershell` entrou em 05/11/2026 porque o MEU próprio teste de deploy
# passou como gente. O User-Agent dele é
# "Mozilla/5.0 (Windows NT; ...) WindowsPowerShell/5.1" — começa com Mozilla,
# que é o que todo navegador escreve, e a parte que denuncia vem no fim.
# 👉 A lição: não basta olhar o começo do User-Agent, e cliente de script
# costuma se esconder atrás de um prefixo de navegador.
_ROBOS = (
    'bot', 'crawler', 'spider', 'scraper', 'headless', 'preview',
    'facebookexternalhit', 'meta-externalagent', 'whatsapp',
    'telegram', 'slack', 'discord', 'twitter',
    'python-requests', 'curl/', 'wget', 'go-http-client', 'okhttp',
    'powershell', 'node-fetch', 'axios', 'postman', 'httpie', 'insomnia',
    'java/', 'libwww', 'httpclient', 'restsharp',
    'uptime', 'pingdom', 'monitor', 'lighthouse', 'pagespeed',
)


def _e_robo(user_agent):
    """True quando o User-Agent se identifica como robô.

    Conservador de propósito: só marca o que se declara. Robô que se disfarça
    de navegador continua passando — pra esse, o que pega é a deduplicação por
    origem, não esta lista.
    """
    ua = (user_agent or '').lower()
    if not ua:
        return True       # sem User-Agent nenhum não é navegador de ninguém
    return any(p in ua for p in _ROBOS)


def _origem(req):
    """Hash da origem de quem chamou — nunca o IP em si.

    Guardar o IP cru não acrescenta nada ao que precisamos (saber se dois
    acessos vieram da mesma origem) e acrescenta um dado pessoal à tabela.
    O hash resolve a deduplicação e não guarda o endereço.

    ⚠️ Atrás do proxy do Render, `remote_addr` é o do PROXY e seria igual pra
    todo mundo — a dedup juntaria a cidade inteira numa visita só. O endereço
    real é o primeiro item do X-Forwarded-For.
    """
    bruto = (req.headers.get('X-Forwarded-For') or '').split(',')[0].strip()
    if not bruto:
        bruto = req.remote_addr or ''
    if not bruto:
        return None
    sal = os.environ.get('CAMPANHA_IP_SALT') or 'inksa-campanha-v1'
    return hashlib.sha256(f'{sal}:{bruto}'.encode('utf-8')).hexdigest()[:16]


@campanhas_bp.post('/clique')
@limiter.limit("30 per minute")
def registrar_clique():
    """Alguém abriu um link de campanha. Sem login, sem corpo obrigatório.

    ⚠️ Responde 204 SEMPRE, inclusive quando o código não serve e quando o
    banco está fora. Isto é telemetria pendurada no carregamento do app do
    cliente: se um erro daqui pudesse aparecer pra quem chegou pela publi, a
    medição estaria atrapalhando exatamente a visita que ela existe pra contar.
    O preço é que falha some — por isso o log.
    """
    try:
        dados = request.get_json(silent=True) or {}
        codigo = normalizar(dados.get('codigo'))
        if not codigo:
            return '', 204

        user_agent = (request.headers.get('User-Agent') or '')[:400]
        robo = _e_robo(user_agent)
        ip_hash = _origem(request)

        conn = get_db_connection()
        if not conn:
            return '', 204
        try:
            with conn, conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO campanha_cliques (codigo, ip_hash, user_agent, robo)"
                    " VALUES (%s, %s, %s, %s)",
                    (codigo, ip_hash, user_agent or None, robo),
                )
        finally:
            conn.close()
    except Exception:
        logger.exception("campanha: falhei ao registrar clique (seguindo em silêncio)")
    return '', 204


@campanhas_bp.post('/atribuir')
def atribuir():
    """Carimba a campanha no perfil de quem acabou de entrar.

    ⚠️ `WHERE origem_campanha IS NULL`: carimba uma vez e nunca mais. Quem
    chegou pelo Guga e depois tocar num link de rádio continua sendo do Guga —
    quem trouxe, trouxe. Sem essa cláusula a última campanha rouba o crédito
    de todas as anteriores, que é o jeito mais fácil de medir errado.

    Os códigos de status importam: o app do cliente só APAGA o código guardado
    diante de uma resposta de negócio. 404 aqui é normal no primeiro acesso (o
    perfil ainda não existe — a conta entra antes do perfil aparecer), e o app
    tenta de novo na próxima abertura em vez de perder a atribuição.
    """
    auth_uid, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
    if error:
        return error
    if user_type != 'client':
        # Não é erro do usuário, é campanha que só faz sentido pra cliente.
        return jsonify({"ok": False, "motivo": "nao_e_cliente"}), 200

    codigo = normalizar((request.get_json(silent=True) or {}).get('codigo'))
    if not codigo:
        return jsonify({"ok": False, "motivo": "codigo_invalido"}), 200

    conn = get_db_connection()
    if not conn:
        return jsonify({"error": "DB indisponível"}), 503
    try:
        with conn, conn.cursor() as cur:
            cur.execute(
                """UPDATE client_profiles
                      SET origem_campanha = %s
                    WHERE user_id = %s
                      AND origem_campanha IS NULL
                RETURNING id""",
                (codigo, auth_uid),
            )
            carimbou = cur.fetchone() is not None
            if not carimbou:
                # Ou o perfil não existe ainda, ou já tinha origem. São coisas
                # muito diferentes pro app: a primeira é "pergunte de novo", a
                # segunda é "pronto, pode esquecer o código".
                cur.execute(
                    "SELECT 1 FROM client_profiles WHERE user_id = %s", (auth_uid,)
                )
                if cur.fetchone() is None:
                    return jsonify({"ok": False, "motivo": "perfil_ainda_nao_existe"}), 404
        return jsonify({"ok": True, "novo": carimbou}), 200
    except Exception:
        logger.exception("campanha: falhei ao atribuir origem")
        return jsonify({"error": "Erro interno"}), 500
    finally:
        conn.close()


# O funil inteiro numa consulta.
#
# FULL JOIN porque os dois lados existem sozinhos: campanha que teve clique e
# nenhum cadastro (o link circulou e ninguém se interessou) e campanha com
# cadastro e zero clique (o link foi copiado sem o `?de=`, ou o clique caiu).
# Com INNER ou LEFT, um dos dois casos sumiria da tela — e são justamente os
# dois que contam uma história.
#
# A linha "sem campanha" vem à parte porque ela não é uma campanha: é a régua
# contra a qual todas as outras são lidas.
#
# TRÊS NÚMEROS NO TOPO DO FUNIL, E O QUE VALE É O DO MEIO:
#
#   cliques — tudo que bateu na rota. É o número antigo, mantido para o
#             histórico continuar comparável. Conta acesso, não pessoa.
#   visitas — acessos agrupados por origem em janela de 30 minutos, sem robô.
#             É a pessoa. Só existe para registros gravados DEPOIS de
#             05/11/2026; antes disso não havia ip_hash, e por isso dá 0 no
#             histórico em vez de um palpite.
#   robos   — o que se declarou robô no User-Agent. Fica à vista de propósito:
#             se esse número for grande, boa parte do que a gente chamou de
#             "clique pago" nunca foi gente.
_SQL_FUNIL = """
WITH bruto AS (
    SELECT codigo, ip_hash, robo, criado_em
      FROM campanha_cliques
     WHERE criado_em >= NOW() - (%s || ' days')::interval
),
marcado AS (
    SELECT codigo,
           CASE WHEN LAG(criado_em) OVER j IS NULL
                  OR criado_em - LAG(criado_em) OVER j > interval '30 minutes'
                THEN 1 ELSE 0 END AS nova
      FROM bruto
     WHERE ip_hash IS NOT NULL AND NOT robo
    WINDOW j AS (PARTITION BY codigo, ip_hash ORDER BY criado_em)
),
visitas AS (
    SELECT codigo, SUM(nova)::int AS visitas FROM marcado GROUP BY codigo
),
cliques AS (
    SELECT codigo,
           COUNT(*)::int                        AS cliques,
           COUNT(*) FILTER (WHERE robo)::int    AS robos,
           MAX(criado_em)                       AS ultimo_clique
      FROM bruto
     GROUP BY codigo
),
clientes AS (
    SELECT cp.origem_campanha AS codigo,
           COUNT(DISTINCT cp.id)::int AS cadastros,
           COUNT(o.id)::int           AS pedidos,
           COALESCE(SUM(o.total_amount), 0)::numeric AS receita,
           COUNT(DISTINCT o.client_id)::int AS compradores
      FROM client_profiles cp
      LEFT JOIN orders o
             ON o.client_id = cp.id
            AND o.status NOT IN ('cancelled', 'canceled', 'rejected')
     WHERE cp.origem_campanha IS NOT NULL
     GROUP BY cp.origem_campanha
)
SELECT COALESCE(cl.codigo, ct.codigo)        AS codigo,
       COALESCE(cl.cliques, 0)               AS cliques,
       COALESCE(v.visitas, 0)                AS visitas,
       COALESCE(cl.robos, 0)                 AS robos,
       COALESCE(ct.cadastros, 0)             AS cadastros,
       COALESCE(ct.compradores, 0)           AS compradores,
       COALESCE(ct.pedidos, 0)               AS pedidos,
       COALESCE(ct.receita, 0)               AS receita,
       cl.ultimo_clique
  FROM cliques cl
  FULL JOIN clientes ct ON ct.codigo = cl.codigo
  LEFT JOIN visitas v   ON v.codigo = cl.codigo
 ORDER BY COALESCE(ct.receita, 0) DESC,
          COALESCE(ct.cadastros, 0) DESC,
          COALESCE(cl.cliques, 0) DESC
"""

_SQL_ORGANICO = """
SELECT COUNT(DISTINCT cp.id)::int           AS cadastros,
       COUNT(o.id)::int                     AS pedidos,
       COALESCE(SUM(o.total_amount), 0)::numeric AS receita,
       COUNT(DISTINCT o.client_id)::int     AS compradores
  FROM client_profiles cp
  LEFT JOIN orders o
         ON o.client_id = cp.id
        AND o.status NOT IN ('cancelled', 'canceled', 'rejected')
 WHERE cp.origem_campanha IS NULL
"""


# ---------------------------------------------------------------------------
# O CONVITE DO PARCEIRO
# ---------------------------------------------------------------------------
# Quantos clientes novos o parceiro precisa trazer pra ganhar mais tempo de
# comissao reduzida, e quantos meses ele ganha. Decisao do Diego em 14/12/2026.
#
# Por que PRAZO e nao desconto: ate 31/12 a comissao ja e ZERO (Embaixador),
# entao nao sobra o que descontar. Prazo nao custa caixa hoje - custa receita
# futura, e a receita dos primeiros 108 dias foi R$ 8,50.
CLIENTES_POR_PREMIO = 10
MESES_POR_PREMIO = 3

# ⚠️ CLIENTE NOVO = pessoa que se cadastrou pelo codigo do parceiro E JA TEVE
# UM PEDIDO ENTREGUE. Os tres cortes do SQL abaixo existem cada um por um
# motivo medido:
#
#   1. nao vale cadastro      - de 64 cadastros nossos, 60 nunca pediram. Contar
#                               cadastro deixaria juntar 10 amigos num dia e
#                               levar 3 meses sem gerar venda nenhuma.
#   2. so pedido ENTREGUE     - senao da pra pedir e cancelar.
#   3. COUNT(DISTINCT c.id)   - o Rodrigo sozinho fez 11 pedidos; isso e UM
#                               cliente, nao onze.
_SQL_CONVITE = """
    SELECT rp.slug,
           rp.restaurant_name,
           rp.fundador,
           rp.fundador_ate,
           (SELECT COUNT(*)
              FROM client_profiles c
             WHERE c.origem_campanha = rp.slug)::int          AS cadastraram,
           (SELECT COUNT(DISTINCT c.id)
              FROM client_profiles c
             WHERE c.origem_campanha = rp.slug
               AND EXISTS (SELECT 1 FROM orders o
                            WHERE o.client_id = c.id
                              AND o.status = 'delivered'))::int AS clientes_novos
      FROM restaurant_profiles rp
     WHERE rp.user_id = %s
"""


@campanhas_bp.get('/parceiro/meu')
def convite_do_parceiro():
    """O que o painel do parceiro mostra: o codigo dele e o que ja rendeu.

    Nao concede nada: e so o placar. A extensao do `fundador_ate` continua
    sendo feita a mao pelo admin, de proposito - enquanto o numero de casos e
    pequeno, um job que mexe sozinho na data de cobranca de parceiro e mais
    risco do que ajuda.
    """
    auth_uid, user_type, error = get_user_id_from_token(request.headers.get('Authorization'))
    if error:
        return error
    if user_type != 'restaurant':
        return jsonify({"status": "error", "message": "Rota do parceiro."}), 403

    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "DB indisponível"}), 503
    try:
        import psycopg2.extras
        with conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(_SQL_CONVITE, (auth_uid,))
            row = cur.fetchone()
            # ⚠️ A TAXA DO PREMIO VEM DAQUI, NAO CRAVADA NA TELA.
            # O premio e sempre "mais tempo de FUNDADOR" — nunca mais tempo da
            # condicao atual. Em 14/12/2026 a tela dizia "3 meses a mais nesta
            # condicao" e, lida por um Embaixador (que nao repassa NADA),
            # prometia 3 meses de comissao zero. Promessa de graca, custo real.
            cur.execute(
                "SELECT key, value FROM platform_settings WHERE key = ANY(%s)",
                (["commission_rate", "founding_partner_factor"],),
            )
            cfg = {k: v for k, v in cur.fetchall()}
        if not row:
            return jsonify({"status": "error", "message": "Perfil não encontrado."}), 404

        d = dict(row)
        slug = d.get('slug')
        # Sem apelido nao ha link, e link quebrado e pior que bloco nenhum.
        # Acontece so em loja recem-criada, ate o perfil salvar.
        if not slug:
            return jsonify({"status": "success", "data": {"disponivel": False}}), 200

        novos = int(d.get('clientes_novos') or 0)
        premios = novos // CLIENTES_POR_PREMIO

        # Comissao cheia x a do Fundador (metade, por padrao). Se a leitura
        # falhar manda None: a tela entao fala em "desconto de Parceiro
        # Fundador" sem citar numero, em vez de inventar um.
        try:
            cheia = float(cfg.get("commission_rate") or 15)
            fator = float(cfg.get("founding_partner_factor") or 0.5)
            taxa_fundador = round(cheia * fator, 2)
        except (TypeError, ValueError):
            cheia, taxa_fundador = None, None

        return jsonify({"status": "success", "data": {
            "disponivel": True,
            "codigo": slug,
            # O link carrega o codigo E abre a loja dele: uma coisa so pra
            # divulgar, senao ele teria que escolher entre medir e mostrar o
            # proprio cardapio - e escolheria o cardapio, com razao.
            "link": f"https://clientes.inksadelivery.com.br/{slug}?de={slug}",
            "clientes_novos": novos,
            "cadastraram": int(d.get('cadastraram') or 0),
            "faltam": CLIENTES_POR_PREMIO - (novos % CLIENTES_POR_PREMIO),
            "meses_garantidos": premios * MESES_POR_PREMIO,
            "por_premio": CLIENTES_POR_PREMIO,
            "meses_premio": MESES_POR_PREMIO,
            # A tela usa estes dois pra dizer "7,5% em vez de 15%" sem cravar
            # numero nenhum no JSX.
            "taxa_fundador_pct": taxa_fundador,
            "taxa_cheia_pct": cheia,
            "fundador": bool(d.get('fundador')),
            "fundador_ate": (d['fundador_ate'].isoformat()
                             if d.get('fundador_ate') else None),
        }}), 200
    except Exception:
        logger.exception("campanha: falhei ao montar o convite do parceiro")
        return jsonify({"status": "error", "message": "Erro interno"}), 500
    finally:
        conn.close()


@campanhas_admin_bp.get('')
@campanhas_admin_bp.get('/')
@admin_required
def funil():
    """Funil por campanha + a régua orgânica.

    `dias` filtra só os CLIQUES, não os cadastros e pedidos. É de propósito: a
    publi acontece num dia e os pedidos dela caem ao longo de semanas. Cortar a
    receita pela mesma janela do clique faria toda campanha parecer pior quanto
    mais recente fosse a consulta.
    """
    try:
        dias = max(1, min(int(request.args.get('dias', 90)), 730))
    except (TypeError, ValueError):
        dias = 90

    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "DB indisponível"}), 503
    try:
        import psycopg2.extras
        with conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(_SQL_FUNIL, (str(dias),))
            campanhas = []
            for r in cur.fetchall():
                d = dict(r)
                d['receita'] = float(d['receita'] or 0)
                d['ultimo_clique'] = (d['ultimo_clique'].isoformat()
                                      if d.get('ultimo_clique') else None)
                campanhas.append(d)
            cur.execute(_SQL_ORGANICO)
            org = dict(cur.fetchone())
            org['receita'] = float(org['receita'] or 0)
        return jsonify({
            "status": "success",
            "data": {"dias": dias, "campanhas": campanhas, "organico": org},
        }), 200
    except Exception:
        logger.exception("campanha: falhei ao montar o funil")
        return jsonify({"status": "error", "message": "Erro interno"}), 500
    finally:
        conn.close()
