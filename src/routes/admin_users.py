import os
import logging
import traceback
from datetime import datetime, timedelta
from functools import wraps

import requests
import psycopg2.extras
from flask import Blueprint, request, jsonify
from flask_cors import CORS

from ..utils.helpers import get_db_connection, get_user_id_from_token, supabase, supabase_admin
from ..utils.audit import log_admin_action_auto
from src.extensions import limiter

# Create blueprint for admin users API endpoints
admin_users_bp = Blueprint("admin_users_bp", __name__)
legacy_admin_users_bp = Blueprint("legacy_admin_users_bp", __name__)

# Aplica o CORS diretamente a este blueprint, incluindo ambientes locais e produção.
CORS_ORIGINS = [
    "https://inksa-admin-v0-q4yqjmgnt-inksas-projects.vercel.app",
    "https://admin.inksadelivery.com.br",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
]

CORS(admin_users_bp, origins=CORS_ORIGINS, supports_credentials=True)
CORS(legacy_admin_users_bp, origins=CORS_ORIGINS, supports_credentials=True)

DISPLAY_NAME_SQL = """
        TRIM(COALESCE(
            CASE
                WHEN u.user_type = 'client' THEN cp.first_name || ' ' || cp.last_name
                WHEN u.user_type = 'restaurant' THEN rp.restaurant_name
                WHEN u.user_type = 'delivery' THEN dp.first_name || ' ' || dp.last_name
                ELSE u.email
            END,
            ''
        ))
    """

# Decorador para verificar se o usuário é um administrador
def admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        auth_header = request.headers.get("Authorization")
        user_id, user_type, error_response = get_user_id_from_token(auth_header)

        if error_response:
            return error_response

        if user_type != "admin":
            return (
                jsonify(
                    {
                        "status": "error",
                        "message": "Acesso não autorizado. Rota exclusiva para administradores.",
                    }
                ),
                403,
            )

        return f(*args, **kwargs)

    return decorated_function


def _founding_months(cur) -> int:
    """Meses de duração do selo Fundador (platform_settings, default 6).

    Lido do banco pra você poder mudar a campanha sem deploy — ex.: uma leva
    de 3 meses no fim do ano. Valor inválido cai no padrão em vez de quebrar
    a marcação do parceiro.
    """
    try:
        cur.execute(
            "SELECT value FROM platform_settings WHERE key = 'founding_partner_months'")
        row = cur.fetchone()
        meses = int(str(row[0]).strip()) if row and row[0] is not None else 6
        return meses if 1 <= meses <= 60 else 6
    except Exception:
        return 6


def get_user_status(user_data):
    """
    Determine user status based on profile data and user_type.
    """
    if user_data.get("full_name") and user_data.get("full_name").strip():
        return "active"
    else:
        return "inactive"


@admin_users_bp.route("", methods=["GET"])
@admin_users_bp.route("/", methods=["GET"])
@admin_required
def list_users():
    """
    List users with pagination and filtering support.
    """
    page = max(1, int(request.args.get("page", 1)))
    page_size = min(100, max(1, int(request.args.get("page_size", 20))))
    query = request.args.get("query", "").strip()
    status_filter = request.args.get("status", "all").lower()
    role_filter = request.args.get("role", "").strip()
    sort_param = request.args.get("sort", "created_at:desc").strip()

    if ":" in sort_param:
        sort_field, sort_direction = sort_param.split(":", 1)
        sort_direction = sort_direction.upper()
        if sort_direction not in ["ASC", "DESC"]:
            sort_direction = "DESC"
    else:
        sort_field = sort_param
        sort_direction = "DESC"

    allowed_sort_fields = ["created_at", "email", "user_type", "full_name"]
    if sort_field not in allowed_sort_fields:
        sort_field = "created_at"

    conn = get_db_connection()
    if not conn:
        return (
            jsonify({"status": "error", "message": "Erro de conexão com o banco de dados"}),
            500,
        )

    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            base_query = f"""
                SELECT
                    u.id, u.email, u.user_type, u.created_at,
                    {DISPLAY_NAME_SQL} AS full_name,
                    COALESCE(cp.address_city, rp.address_city, dp.address_city) AS city,
                    COALESCE(cp.phone, rp.phone, dp.phone) AS phone,
                    COALESCE(rp.fundador, false) AS fundador,
                    COALESCE(dp.approved, false) AS courier_approved
                FROM users u
                LEFT JOIN client_profiles cp ON u.id = cp.user_id AND u.user_type = 'client'
                LEFT JOIN restaurant_profiles rp ON u.id = rp.user_id AND u.user_type = 'restaurant'
                LEFT JOIN delivery_profiles dp ON u.id = dp.user_id AND u.user_type = 'delivery'
            """

            where_clauses = []
            params = []

            if role_filter:
                where_clauses.append("u.user_type = %s")
                params.append(role_filter)

            if query:
                where_clauses.append(
                    """
                    (u.email ILIKE %s OR 
                     COALESCE(
                        cp.first_name || ' ' || cp.last_name, 
                        rp.restaurant_name, 
                        dp.first_name || ' ' || dp.last_name
                     ) ILIKE %s)
                """
                )
                query_param = f"%{query}%"
                params.extend([query_param, query_param])

            where_sql = ""
            if where_clauses:
                where_sql = " WHERE " + " AND ".join(where_clauses)

            count_query = (
                "SELECT COUNT(DISTINCT u.id) as total FROM users u "
                "LEFT JOIN client_profiles cp ON u.id = cp.user_id AND u.user_type = 'client' "
                "LEFT JOIN restaurant_profiles rp ON u.id = rp.user_id AND u.user_type = 'restaurant' "
                "LEFT JOIN delivery_profiles dp ON u.id = dp.user_id AND u.user_type = 'delivery' "
                f"{where_sql}"
            )
            cur.execute(count_query, tuple(params))
            total_count = cur.fetchone()["total"]

            final_query = (
                f"{base_query} {where_sql} ORDER BY {sort_field} {sort_direction} LIMIT %s OFFSET %s"
            )
            offset = (page - 1) * page_size
            cur.execute(final_query, tuple(params + [page_size, offset]))
            users = [dict(row) for row in cur.fetchall()]

            filtered_users = []
            for user in users:
                user["status"] = get_user_status(user)
                if status_filter == "all" or user["status"] == status_filter:
                    filtered_users.append(user)

            if status_filter != "all":
                total_count = len(filtered_users)

            response = {
                "items": filtered_users,
                "total": total_count,
                "page": page,
                "page_size": page_size,
            }

            return jsonify(response), 200

    except Exception as e:
        traceback.print_exc()
        return (
            jsonify(
                {
                    "status": "error",
                    "message": "Erro interno ao buscar usuários.",
                    "detail": str(e),
                }
            ),
            500,
        )
    finally:
        if conn:
            conn.close()


@admin_users_bp.route("/<uuid:user_id>", methods=["GET"])
@admin_users_bp.route("/<uuid:user_id>/", methods=["GET"])
@admin_required
def get_user_detail(user_id):
    """
    Get detailed information about a specific user.
    """
    conn = get_db_connection()
    if not conn:
        return (
            jsonify({"status": "error", "message": "Erro de conexão com o banco de dados"}),
            500,
        )

    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            query = """
                SELECT
                    u.id, u.email, u.user_type, u.created_at,
                    TRIM(COALESCE(
                        CASE
                            WHEN u.user_type = 'client' THEN cp.first_name || ' ' || cp.last_name
                            WHEN u.user_type = 'restaurant' THEN rp.restaurant_name
                            WHEN u.user_type = 'delivery' THEN dp.first_name || ' ' || dp.last_name
                            ELSE u.email
                        END,
                        ''
                    )) AS full_name,
                    COALESCE(cp.address_city, rp.address_city, dp.address_city) AS city,
                    COALESCE(cp.phone, rp.phone, dp.phone) AS phone,
                    cp.first_name, cp.last_name, cp.cpf,
                    cp.address_street, cp.address_number, cp.address_neighborhood,
                    cp.address_city as client_city, cp.address_state, cp.address_zipcode,
                    rp.restaurant_name, rp.business_name, rp.cnpj,
                    rp.address_street as rest_address_street, rp.address_number as rest_address_number,
                    rp.address_neighborhood as rest_address_neighborhood, rp.address_city as rest_address_city,
                    rp.address_state as rest_address_state, rp.address_zipcode as rest_address_zipcode,
                    dp.first_name as delivery_first_name, dp.last_name as delivery_last_name,
                    dp.cpf as delivery_cpf, dp.birth_date, dp.vehicle_type
                FROM users u
                LEFT JOIN client_profiles cp ON u.id = cp.user_id AND u.user_type = 'client'
                LEFT JOIN restaurant_profiles rp ON u.id = rp.user_id AND u.user_type = 'restaurant'
                LEFT JOIN delivery_profiles dp ON u.id = dp.user_id AND u.user_type = 'delivery'
                WHERE u.id = %s
            """
            cur.execute(query, (str(user_id),))
            user = cur.fetchone()

            if not user:
                return jsonify({"status": "error", "message": "Usuário não encontrado"}), 404

            user_dict = dict(user)
            user_dict["status"] = get_user_status(user_dict)

            return jsonify({"status": "success", "data": user_dict}), 200

    except Exception as e:
        traceback.print_exc()
        return (
            jsonify(
                {
                    "status": "error",
                    "message": "Erro interno ao buscar usuário.",
                    "detail": str(e),
                }
            ),
            500,
        )
    finally:
        if conn:
            conn.close()


@admin_users_bp.route("/summary", methods=["GET"])
@admin_users_bp.route("/summary/", methods=["GET"])
@admin_users_bp.route("/api/users/summary", methods=["GET"])
@admin_required
def get_users_summary():
    """Aggregate metrics so the admin dashboard can display real data."""
    conn = get_db_connection()
    if not conn:
        return (
            jsonify({"status": "error", "message": "Erro de conexão com o banco de dados"}),
            500,
        )

    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(
                f"""
                SELECT
                    u.user_type,
                    COUNT(*) AS total,
                    COUNT(*) FILTER (
                        WHERE CASE
                            WHEN u.user_type = 'admin' THEN TRUE
                            ELSE {DISPLAY_NAME_SQL} <> ''
                        END
                    ) AS active,
                    COUNT(*) FILTER (
                        WHERE CASE
                            WHEN u.user_type = 'admin' THEN FALSE
                            ELSE {DISPLAY_NAME_SQL} = ''
                        END
                    ) AS inactive,
                    COUNT(*) FILTER (WHERE u.created_at >= NOW() - INTERVAL '7 days') AS last_7_days,
                    COUNT(*) FILTER (WHERE u.created_at >= NOW() - INTERVAL '30 days') AS last_30_days
                FROM users u
                LEFT JOIN client_profiles cp ON u.id = cp.user_id AND u.user_type = 'client'
                LEFT JOIN restaurant_profiles rp ON u.id = rp.user_id AND u.user_type = 'restaurant'
                LEFT JOIN delivery_profiles dp ON u.id = dp.user_id AND u.user_type = 'delivery'
                GROUP BY u.user_type
                ORDER BY u.user_type
                """
            )
            rows = cur.fetchall()

            summary = []
            total_users = 0
            active_users = 0
            inactive_users = 0
            new_last_7_days = 0
            new_last_30_days = 0

            for row in rows:
                user_type = row["user_type"]
                total = int(row["total"])
                active = int(row["active"]) if row["active"] is not None else 0
                inactive = int(row["inactive"]) if row["inactive"] is not None else 0
                last_7 = int(row["last_7_days"]) if row["last_7_days"] is not None else 0
                last_30 = int(row["last_30_days"]) if row["last_30_days"] is not None else 0

                summary.append(
                    {
                        "user_type": user_type,
                        "total": total,
                        "active": active,
                        "inactive": inactive,
                        "last_7_days": last_7,
                        "last_30_days": last_30,
                    }
                )

                total_users += total
                active_users += active
                inactive_users += inactive
                new_last_7_days += last_7
                new_last_30_days += last_30

            recent_limit_param = request.args.get("recent_limit", 10)
            try:
                recent_limit = int(recent_limit_param)
            except (TypeError, ValueError):
                recent_limit = 10
            recent_limit = max(1, min(recent_limit, 50))

            cur.execute(
                f"""
                SELECT
                    u.id,
                    u.email,
                    u.user_type,
                    u.created_at,
                    {DISPLAY_NAME_SQL} AS display_name
                FROM users u
                LEFT JOIN client_profiles cp ON u.id = cp.user_id AND u.user_type = 'client'
                LEFT JOIN restaurant_profiles rp ON u.id = rp.user_id AND u.user_type = 'restaurant'
                LEFT JOIN delivery_profiles dp ON u.id = dp.user_id AND u.user_type = 'delivery'
                ORDER BY u.created_at DESC
                LIMIT %s
                """,
                (recent_limit,),
            )

            recent = [
                {
                    "id": str(row["id"]),
                    "email": row["email"],
                    "user_type": row["user_type"],
                    "created_at": row["created_at"].isoformat()
                    if isinstance(row["created_at"], datetime)
                    else row["created_at"],
                    "display_name": row["display_name"],
                }
                for row in cur.fetchall()
            ]

        payload = {
            "summary": summary,
            "totals": {
                "total_users": total_users,
                "active_users": active_users,
                "inactive_users": inactive_users,
                "new_last_7_days": new_last_7_days,
                "new_last_30_days": new_last_30_days,
            },
            "recent_signups": recent,
        }

        return jsonify({"status": "success", "data": payload}), 200

    except Exception as e:
        traceback.print_exc()
        return (
            jsonify(
                {
                    "status": "error",
                    "message": "Erro interno ao gerar métricas de usuários.",
                    "detail": str(e),
                }
            ),
            500,
        )
    finally:
        if conn:
            conn.close()


@admin_users_bp.route("/signups-trend", methods=["GET"])
@admin_users_bp.route("/signups-trend/", methods=["GET"])
@admin_users_bp.route("/api/users/signups-trend", methods=["GET"])
@admin_required
def get_users_signups_trend():
    """Return the number of users created per day split by role."""
    try:
        days = int(request.args.get("days", 30))
    except (TypeError, ValueError):
        days = 30

    days = max(1, min(days, 90))
    start_date = datetime.utcnow().date() - timedelta(days=days - 1)
    end_date = datetime.utcnow().date()

    conn = get_db_connection()
    if not conn:
        return (
            jsonify({"status": "error", "message": "Erro de conexão com o banco de dados"}),
            500,
        )

    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(
                """
                SELECT
                    created_at::date AS day,
                    user_type,
                    COUNT(*) AS total
                FROM users
                WHERE created_at >= %s
                GROUP BY 1, 2
                ORDER BY day ASC
                """,
                (start_date,),
            )

            raw_rows = cur.fetchall()

        data_by_day = {}
        for row in raw_rows:
            day = row["day"]
            if day not in data_by_day:
                data_by_day[day] = {"total": 0, "by_type": {}}

            count = int(row["total"])
            data_by_day[day]["total"] += count
            data_by_day[day]["by_type"][row["user_type"]] = count

        series = []
        current = start_date
        while current <= end_date:
            day_data = data_by_day.get(current, {"total": 0, "by_type": {}})
            series.append(
                {
                    "date": current.isoformat(),
                    "total": day_data["total"],
                    "by_type": day_data["by_type"],
                }
            )
            current += timedelta(days=1)

        payload = {
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "days": days,
            "series": series,
        }

        return jsonify({"status": "success", "data": payload}), 200

    except Exception as e:
        traceback.print_exc()
        return (
            jsonify(
                {
                    "status": "error",
                    "message": "Erro interno ao montar série de cadastros.",
                    "detail": str(e),
                }
            ),
            500,
        )
    finally:
        if conn:
            conn.close()


@admin_users_bp.route("/<uuid:user_id>", methods=["PATCH"])
@admin_users_bp.route("/<uuid:user_id>/", methods=["PATCH"])
@admin_users_bp.route("/api/users/<uuid:user_id>", methods=["PATCH"])
@admin_required
@limiter.limit("30 per minute")
def update_user(user_id):
    """
    Partial update for user status/role.
    """
    data = request.get_json()
    if not data:
        return (
            jsonify({"status": "error", "message": "Nenhum dado enviado para atualização."}),
            400,
        )

    conn = get_db_connection()
    if not conn:
        return (
            jsonify({"status": "error", "message": "Erro de conexão com o banco de dados"}),
            500,
        )

    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("SELECT id, user_type, email FROM users WHERE id = %s", (str(user_id),))
            user = cur.fetchone()

            if not user:
                return jsonify({"status": "error", "message": "Usuário não encontrado"}), 404

            updates = []
            params = []
            update_details = []

            if "user_type" in data:
                new_user_type = data["user_type"]
                valid_types = ["client", "restaurant", "delivery", "admin"]

                if new_user_type not in valid_types:
                    return (
                        jsonify(
                            {
                                "status": "error",
                                "message": f"Tipo de usuário inválido. Deve ser um de: {', '.join(valid_types)}",
                            }
                        ),
                        400,
                    )

                updates.append("user_type = %s")
                params.append(new_user_type)
                update_details.append(f"user_type: {user['user_type']} -> {new_user_type}")

            if "status" in data:
                new_status = data["status"]
                if new_status not in ["active", "inactive"]:
                    return (
                        jsonify(
                            {"status": "error", "message": "Status inválido. Deve ser 'active' ou 'inactive'."}
                        ),
                        400,
                    )
                # Persiste em users.is_active (ativar/desativar acesso)
                updates.append("is_active = %s")
                params.append(new_status == "active")
                update_details.append(f"status: -> {new_status}")

            if updates:
                params.append(str(user_id))
                update_query = f"UPDATE users SET {', '.join(updates)} WHERE id = %s"
                cur.execute(update_query, tuple(params))

                if cur.rowcount == 0:
                    conn.rollback()
                    return jsonify({"status": "error", "message": "Falha ao atualizar usuário"}), 500

                conn.commit()

            # Espelha o status no PERFIL, pra o desativar ter efeito visível ao
            # cliente/fluxo — não só bloquear o login (o app do cliente filtra
            # por restaurant_profiles.active; sem isto, o card continuava
            # aparecendo mesmo com o acesso desativado).
            if "status" in data:
                _active = data["status"] == "active"
                if user["user_type"] == "restaurant":
                    cur.execute(
                        "UPDATE restaurant_profiles SET active = %s WHERE user_id = %s",
                        (_active, str(user_id)),
                    )
                    conn.commit()
                    update_details.append(f"restaurante {'reativado' if _active else 'oculto do app'}")
                elif user["user_type"] == "delivery":
                    # Desativar entregador: fica offline e não recebe pedidos.
                    if _active:
                        cur.execute("UPDATE delivery_profiles SET active = TRUE WHERE user_id = %s", (str(user_id),))
                    else:
                        cur.execute("UPDATE delivery_profiles SET active = FALSE, is_available = FALSE WHERE user_id = %s", (str(user_id),))
                    conn.commit()

            # Selo "Parceiro Fundador" (campanha) — vive em restaurant_profiles.
            # UPDATE por user_id; só afeta linha se o usuário for restaurante.
            if "fundador" in data:
                virou_fundador = bool(data["fundador"])
                if virou_fundador:
                    # A janela começa AGORA, para este parceiro. Antes era uma
                    # data fixa global: quem fosse marcado perto do fim ficava
                    # com sobra de prazo em vez dos meses cheios prometidos.
                    # Só carimba se ainda não tiver janela — remarcar alguém que
                    # já é fundador não estende o benefício de novo.
                    cur.execute("SELECT %s::int AS meses", (_founding_months(cur),))
                    _meses = cur.fetchone()[0]
                    cur.execute(
                        """UPDATE restaurant_profiles
                              SET fundador = TRUE,
                                  fundador_desde = COALESCE(fundador_desde, now()),
                                  fundador_ate   = COALESCE(
                                      fundador_ate,
                                      ((now() AT TIME ZONE 'America/Sao_Paulo')
                                       + (%s || ' months')::interval)::date)
                            WHERE user_id = %s
                        RETURNING fundador_ate""",
                        (_meses, str(user_id)),
                    )
                    _row = cur.fetchone()
                    update_details.append(
                        f"fundador: -> True (até {_row[0] if _row else '?'})")
                else:
                    # Tirar o selo limpa a janela: se for remarcado depois,
                    # começa uma contagem nova em vez de herdar a antiga.
                    cur.execute(
                        """UPDATE restaurant_profiles
                              SET fundador = FALSE, fundador_desde = NULL, fundador_ate = NULL
                            WHERE user_id = %s""",
                        (str(user_id),),
                    )
                    update_details.append("fundador: -> False")
                conn.commit()

            # Edição dos dados de perfil pelo admin (modal na tela de Usuários).
            # As COLUNAS vêm de um whitelist fixo por tipo — nunca do input — então
            # não há risco de injeção; os VALORES são sempre parametrizados.
            # O e-mail (login) NÃO é editável aqui: vive no Supabase Auth e mexer
            # nele dessincroniza o acesso. O admin usa "redefinir senha" pra isso.
            PROFILE_FIELD_MAP = {
                "client": {
                    "table": "client_profiles",
                    "fields": [
                        "first_name", "last_name", "phone", "cpf",
                        "address_street", "address_number", "address_neighborhood",
                        "address_city", "address_state", "address_zipcode",
                    ],
                },
                "restaurant": {
                    "table": "restaurant_profiles",
                    "fields": [
                        "restaurant_name", "business_name", "phone", "cnpj",
                        "address_street", "address_number", "address_neighborhood",
                        "address_city", "address_state", "address_zipcode",
                    ],
                },
                "delivery": {
                    "table": "delivery_profiles",
                    "fields": [
                        "first_name", "last_name", "phone", "cpf", "vehicle_type",
                    ],
                },
            }
            pmap = PROFILE_FIELD_MAP.get(user["user_type"])
            if pmap:
                p_updates = []
                p_params = []
                touched = []
                for field in pmap["fields"]:
                    if field in data:
                        val = data[field]
                        if isinstance(val, str):
                            val = val.strip() or None
                        p_updates.append(f"{field} = %s")
                        p_params.append(val)
                        touched.append(field)
                if p_updates:
                    p_params.append(str(user_id))
                    cur.execute(
                        f"UPDATE {pmap['table']} SET {', '.join(p_updates)} WHERE user_id = %s",
                        tuple(p_params),
                    )
                    conn.commit()
                    update_details.append(f"perfil({user['user_type']}): {', '.join(touched)}")

            if update_details:
                log_admin_action_auto(
                    "UpdateUser", f"Updated user {user['email']} (ID: {user_id}): {', '.join(update_details)}"
                )

            return jsonify({"status": "success", "message": "Usuário atualizado com sucesso."}), 200

    except Exception as e:
        if conn:
            conn.rollback()
        traceback.print_exc()
        return (
            jsonify(
                {
                    "status": "error",
                    "message": "Erro interno ao atualizar usuário.",
                    "detail": str(e),
                }
            ),
            500,
        )
    finally:
        if conn:
            conn.close()


@admin_users_bp.route("/<uuid:user_id>/reset-password", methods=["POST"])
@admin_users_bp.route("/<uuid:user_id>/reset-password/", methods=["POST"])
@admin_required
@limiter.limit("10 per minute")
def admin_reset_user_password(user_id):
    """
    Envia um e-mail de redefinição de senha para o usuário.
    O admin NUNCA vê nem define a senha — o próprio usuário cria a nova pelo link.
    """
    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Erro de conexão"}), 500
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("SELECT email, user_type FROM users WHERE id = %s", (str(user_id),))
            row = cur.fetchone()
        if not row:
            return jsonify({"status": "error", "message": "Usuário não encontrado"}), 404
        email = row["email"]

        if not supabase:
            return jsonify({"status": "error", "message": "Serviço de autenticação indisponível"}), 503

        # O LINK TEM QUE LEVAR AO APP DA PESSOA. Isto era fixo no app do Cliente,
        # para TODO mundo — entregador e parceiro incluídos.
        #
        # O estrago não é só estético: a senha até troca (é o mesmo usuário no
        # GoTrue), mas a pessoa cai na tela de login do app ERRADO. Aí a trava de
        # login cruzado recusa com "esta conta é de entregador, não pode entrar
        # no app de cliente" — e quem acabou de trocar a senha lê isso como
        # "a senha nova não funciona". Foi o que aconteceu com o Fernando Weber
        # em 06/09/2026: o GoTrue registrou o login como SUCESSO às 13:15:41 e
        # mesmo assim a tela deu erro.
        #
        # O /forgot-password (auth.py) já acerta isso derivando do Origin; aqui
        # não há Origin do usuário, então derivamos do tipo dele.
        _APP_POR_TIPO = {
            "client": "https://clientes.inksadelivery.com.br",
            "restaurant": "https://restaurante.inksadelivery.com.br",
            "delivery": "https://entregadores.inksadelivery.com.br",
        }
        # Admin não tem tela própria de redefinição; cai na do Cliente, que
        # troca a senha do mesmo usuário no GoTrue e serve ao propósito.
        _base = _APP_POR_TIPO.get((row["user_type"] or "").strip().lower(),
                                  "https://clientes.inksadelivery.com.br")
        redirect_to = f"{_base}/reset-password"
        try:
            supabase.auth.reset_password_email(email, {"redirect_to": redirect_to})
        except TypeError:
            supabase.auth.reset_password_email(email)

        log_admin_action_auto("ResetUserPassword", f"Enviou reset de senha para {email} (ID: {user_id})")
        return jsonify({"status": "success", "message": f"E-mail de redefinição enviado para {email}."}), 200
    except Exception as e:
        traceback.print_exc()
        return jsonify({"status": "error", "message": "Erro ao enviar redefinição de senha.", "detail": str(e)}), 500
    finally:
        if conn:
            conn.close()


@admin_users_bp.route("/<uuid:user_id>", methods=["DELETE"])
@admin_users_bp.route("/<uuid:user_id>/", methods=["DELETE"])
@admin_required
@limiter.limit("10 per minute")
def admin_delete_user(user_id):
    """
    Exclui permanentemente o usuário do Supabase Auth. Os perfis relacionados
    (client/restaurant/delivery) são removidos por cascade (FK ON DELETE CASCADE).
    Ação irreversível — o frontend deve pedir confirmação.
    """
    # Nao permite o admin excluir a si mesmo
    requester_id, _, err = get_user_id_from_token(request.headers.get("Authorization"))
    if not err and str(requester_id) == str(user_id):
        return jsonify({"status": "error", "message": "Você não pode excluir a própria conta."}), 400

    conn = get_db_connection()
    if not conn:
        return jsonify({"status": "error", "message": "Erro de conexão"}), 500
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("SELECT email, user_type FROM users WHERE id = %s", (str(user_id),))
            row = cur.fetchone()
        if not row:
            return jsonify({"status": "error", "message": "Usuário não encontrado"}), 404
        email = row["email"]

        # Remove do Supabase Auth via HTTP DIRETO, mandando a service_role key
        # EXPLICITAMENTE no header. NÃO usa supabase_admin.auth.admin.delete_user:
        # o cliente supabase-py reaproveita a sessão interna e acabava enviando o
        # token do último usuário logado (expirado/sem privilégio), então o GoTrue
        # respondia "not_admin" / "bad_jwt" e a exclusão falhava (incidente
        # 2026-07-14). Com a service_role no header, nunca há poluição de sessão.
        service_key = (
            os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
            or os.environ.get("SUPABASE_SERVICE_KEY")
        )
        base_url = (os.environ.get("SUPABASE_URL") or "").rstrip("/")
        if not service_key or not base_url:
            return jsonify({"status": "error", "message": "Serviço de autenticação indisponível"}), 503

        # Dispara cascade nas tabelas de perfil via FK (client/restaurant/delivery).
        try:
            resp = requests.delete(
                f"{base_url}/auth/v1/admin/users/{user_id}",
                headers={"apikey": service_key, "Authorization": f"Bearer {service_key}"},
                timeout=10,
            )
        except requests.RequestException as auth_err:
            traceback.print_exc()
            return jsonify({
                "status": "error",
                "message": "Erro ao contatar o serviço de autenticação.",
                "detail": str(auth_err),
            }), 502

        ja_sumira_do_auth = False
        if resp.status_code not in (200, 204):
            body = resp.text or ""
            low = body.lower()
            # JÁ TINHA SIDO APAGADO NO AUTH. Não é falha: é o trabalho já feito.
            #
            # Acontece sempre que alguém some com a conta por fora desta rota —
            # pelo painel do Supabase ou por SQL. Em 21/12/2026 isso prendeu o
            # admin: nove contas do ataque foram apagadas direto no auth.users,
            # as linhas de public.users ficaram para trás, e cada clique em
            # excluir batia aqui e voltava "Erro ao excluir usuário no serviço
            # de autenticação" — erro vermelho para dizer que não havia nada a
            # fazer. O Diego passou a noite tentando apagar o que já não existia.
            #
            # Seguir em frente é o certo: a linha órfã de public.users é
            # justamente o que ele queria tirar da tela, e ela é apagada logo
            # abaixo. Travar aqui deixa a sujeira na lista para sempre.
            if resp.status_code == 404 or "user not found" in low:
                ja_sumira_do_auth = True
                logging.info("🧹 %s já não existia no Auth; limpando a linha local.", email)
            # Pedidos/registros financeiros vinculados (ex.: cash_payment_records
            # com ON DELETE NO ACTION) bloqueiam de propósito. O GoTrue devolve
            # 500 "Database error deleting user" nesses casos.
            elif (
                "foreign key" in low
                or "constraint" in low
                or "database error deleting user" in low
            ):
                return jsonify({
                    "status": "error",
                    "message": (
                        f"Não é possível excluir {email}: existem pedidos ou registros "
                        "financeiros vinculados a esta conta. Desative o usuário em vez "
                        "de excluir para preservar o histórico."
                    ),
                }), 409
            else:
                return jsonify({
                    "status": "error",
                    "message": "Erro ao excluir usuário no serviço de autenticação.",
                    "detail": f"HTTP {resp.status_code}: {body[:300]}",
                }), 502

        # Limpa a linha de public.users, que é a que o painel lista.
        #
        # ⚠️ ESTA FALHA NÃO PODE SER ENGOLIDA. Antes o except devolvia rollback
        # calado, então uma linha que resistiu aqui saía do Auth, ficava na
        # lista e o admin dizia "excluído com sucesso" — o usuário some, reaparece
        # ao recarregar, e ninguém entende por quê. Dizer a verdade custa uma
        # mensagem e evita a caça ao fantasma.
        try:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM users WHERE id = %s", (str(user_id),))
            conn.commit()
        except Exception as limpeza_err:
            conn.rollback()
            logging.error("⚠️ Auth limpo, mas public.users resistiu em %s: %s",
                          user_id, limpeza_err)
            log_admin_action_auto(
                "DeleteUser",
                f"Excluiu {email} no Auth; linha local resistiu (ID: {user_id})")
            return jsonify({
                "status": "error",
                "message": (
                    f"{email} foi removido do login, mas a linha dele não saiu da "
                    "lista. Tente de novo; se insistir, é porque algum registro "
                    "ainda aponta para ele."
                ),
                "detail": str(limpeza_err),
            }), 500

        if ja_sumira_do_auth:
            log_admin_action_auto(
                "DeleteUser", f"Removeu linha órfã de {email} (ID: {user_id})")
            return jsonify({
                "status": "success",
                "message": f"{email} já não tinha login; a linha foi removida da lista.",
            }), 200

        log_admin_action_auto("DeleteUser", f"Excluiu usuário {email} (ID: {user_id})")
        return jsonify({"status": "success", "message": f"Usuário {email} excluído com sucesso."}), 200
    except Exception as e:
        if conn:
            conn.rollback()
        traceback.print_exc()
        return jsonify({"status": "error", "message": "Erro ao excluir usuário.", "detail": str(e)}), 500
    finally:
        if conn:
            conn.close()


# --- Rotas legacy (mantidas para compatibilidade) -----------------------------

@legacy_admin_users_bp.route("", methods=["GET"], strict_slashes=False)
def legacy_list_users():
    return list_users()


@legacy_admin_users_bp.route("/summary", methods=["GET"], strict_slashes=False)
def legacy_get_users_summary():
    return get_users_summary()


@legacy_admin_users_bp.route("/signups-trend", methods=["GET"], strict_slashes=False)
def legacy_get_users_signups_trend():
    return get_users_signups_trend()


@legacy_admin_users_bp.route("/<uuid:user_id>", methods=["GET", "PATCH"], strict_slashes=False)
def legacy_user_detail_or_update(user_id):
    if request.method == "PATCH":
        return update_user(user_id)
    return get_user_detail(user_id)
