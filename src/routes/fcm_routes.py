# src/routes/fcm_routes.py
# PATCH /api/profile/fcm-token — atualiza fcm_token na tabela correta

import logging
from flask import Blueprint, request, jsonify
import psycopg2
import psycopg2.extras
from ..utils.helpers import get_db_connection, get_user_id_from_token

logger = logging.getLogger(__name__)

fcm_bp = Blueprint('fcm', __name__)

_TABLE_MAP = {
    'client': 'client_profiles',
    'restaurant': 'restaurant_profiles',
    'delivery': 'delivery_profiles',
}

# De ONDE o token veio. Existe porque o aviso de pedido novo só toca em dois
# dos três casos, e até 14/12/2026 o banco não sabia distinguir:
#
#   'web-desktop' → toca (navegador fica na tela)
#   'android'/'ios' → toca (canal `inksa_urgente`, criado pelo app)
#   'web-mobile' → NÃO TOCA. O Android mata o navegador em segundo plano e o
#                   canal de alerta nem existe fora do APK. É ESTE o grupo
#                   que precisa baixar o app — e era o que ninguém conseguia
#                   listar.
#
# Valor desconhecido não derruba o registro: vira NULL e o token grava do
# mesmo jeito. Token que não grava é push que não chega; rótulo errado é só
# uma linha estranha no admin.
_PLATAFORMAS = {'android', 'ios', 'web-mobile', 'web-desktop'}


@fcm_bp.route('/fcm-token', methods=['PATCH'])
def update_fcm_token():
    """
    PATCH /api/profile/fcm-token
    Body: { "fcm_token": "...", "user_type": "client|restaurant|delivery" }
    Retorna: { "success": true }
    """
    conn = None
    try:
        user_id, user_type_auth, error = get_user_id_from_token(request.headers.get('Authorization'))
        if error:
            return error

        data = request.get_json(silent=True) or {}
        fcm_token = data.get('fcm_token', '').strip()
        user_type = data.get('user_type', user_type_auth or '').strip().lower()
        plataforma = (data.get('platform') or '').strip().lower() or None
        if plataforma not in _PLATAFORMAS:
            plataforma = None

        if not fcm_token:
            return jsonify({"error": "fcm_token e obrigatorio"}), 400

        table = _TABLE_MAP.get(user_type)
        if not table:
            return jsonify({"error": f"user_type invalido: '{user_type}'. Use client, restaurant ou delivery"}), 400

        conn = get_db_connection()
        if not conn:
            return jsonify({"error": "Erro de conexao com o banco de dados"}), 500

        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            # Tenta atualizar; se coluna nao existir, retorna graciosamente
            try:
                # Duas tentativas de propósito. A primeira grava plataforma e
                # data; se o banco ainda não tiver essas colunas (migração
                # fcm_platform.sql não aplicada), cai na segunda e grava só o
                # token. O token é o que faz o push chegar — ele nunca pode
                # deixar de ser gravado por causa de uma coluna de diagnóstico.
                try:
                    cur.execute(
                        f"UPDATE {table} SET fcm_token = %s, fcm_platform = %s, "
                        f"fcm_token_updated_at = NOW() WHERE user_id = %s",
                        (fcm_token, plataforma, user_id)
                    )
                except psycopg2.errors.UndefinedColumn:
                    conn.rollback()
                    logger.warning(
                        "fcm_platform ainda nao existe em %s - gravando so o token. "
                        "Aplique migrations/fcm_platform.sql", table)
                    cur.execute(
                        f"UPDATE {table} SET fcm_token = %s WHERE user_id = %s",
                        (fcm_token, user_id)
                    )
                if cur.rowcount == 0:
                    return jsonify({"error": "Perfil nao encontrado para o usuario autenticado"}), 404
                conn.commit()
            except psycopg2.errors.UndefinedColumn:
                conn.rollback()
                logger.warning(f"fcm_token column nao existe em {table}. Execute a migration add_fcm_token.sql")
                return jsonify({
                    "success": False,
                    "warning": "Coluna fcm_token ainda nao existe. Execute a migration add_fcm_token.sql"
                }), 200

        return jsonify({"success": True}), 200

    except Exception as e:
        logger.error(f"Erro em update_fcm_token: {e}", exc_info=True)
        if conn:
            conn.rollback()
        return jsonify({"error": "Erro interno do servidor"}), 500
    finally:
        if conn:
            conn.close()
