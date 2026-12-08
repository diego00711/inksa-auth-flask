# -*- coding: utf-8 -*-
# src/routes/gamification_routes.py
import os
import uuid
import traceback
from functools import wraps
from datetime import datetime

from flask import Blueprint, request, jsonify, current_app
from flask_cors import CORS
import psycopg2.extras

from ..utils.storage import upload as storage_upload
from ..utils.helpers import get_user_id_from_token, supabase, supabase_admin

_CORS_ORIGINS = [
    "http://localhost:3000", "http://127.0.0.1:3000",
    "http://localhost:5173", "http://127.0.0.1:5173",
    r"https://.*\.vercel\.app",
    "https://admin.inksadelivery.com.br",
    "https://clientes.inksadelivery.com.br",
    "https://restaurantes.inksadelivery.com.br",
    "https://entregadores.inksadelivery.com.br",
]

gamification_bp = Blueprint("gamification", __name__, url_prefix="/gamification")
CORS(gamification_bp, origins=_CORS_ORIGINS, supports_credentials=True)

admin_gamification_bp = Blueprint("admin_gamification", __name__, url_prefix="/admin/gamification")
CORS(admin_gamification_bp, origins=_CORS_ORIGINS, supports_credentials=True)

# ---------- infraestrutura ----------
def _db():
    factory = current_app.config.get("DB_CONN_FACTORY")
    if not factory:
        raise RuntimeError("DB_CONN_FACTORY não configurado no app")
    return factory()

def _ok(data, code=200):
    return jsonify({"status": "success", "data": data}), code

def _err(message="internal_error", code=400, **extra):
    payload = {"status": "error", "message": message}
    payload.update(extra)
    return jsonify(payload), code

def _compute_level(cur, total_points: int):
    cur.execute("SELECT MAX(level_number) AS lvl FROM public.levels WHERE points_required <= %s", (total_points,))
    row = cur.fetchone()
    lvl = int((row["lvl"] or 1))
    cur.execute("SELECT points_required FROM public.levels WHERE level_number = %s", (lvl + 1,))
    nxt = cur.fetchone()
    to_next = (nxt["points_required"] - total_points) if nxt else 0
    return lvl, max(int(to_next), 0)

def internal_required(fn):
    @wraps(fn)
    def _wrap(*a, **kw):
        token = request.headers.get("X-Internal-Token")
        expected = current_app.config.get("GAMIFICATION_INTERNAL_TOKEN")
        if not expected:
            return _err("internal_token_not_configured", 500)
        if token != expected:
            return _err("unauthorized", 403)
        return fn(*a, **kw)
    return _wrap

# ---------- autorização por dono do recurso ----------
# Nas tabelas de gamificação, "user_id" é o id do PERFIL (client_profiles.id /
# restaurant_profiles.id / delivery_profiles.id), não o auth uid bruto do token.
_PROFILE_TABLE_BY_TYPE = {
    "client": "client_profiles",
    "restaurant": "restaurant_profiles",
    "delivery": "delivery_profiles",
}

def _own_profile_id(cur, auth_uid, user_type):
    table = _PROFILE_TABLE_BY_TYPE.get(user_type)
    if not table:
        return None
    cur.execute(f"SELECT id FROM public.{table} WHERE user_id = %s", (auth_uid,))
    row = cur.fetchone()
    return str(row["id"]) if row else None

def _require_self_or_admin(cur, path_user_id):
    """Exige token valido; libera se for admin ou se o perfil do token bater
    com o user_id do path. Retorna response de erro, ou None se autorizado."""
    auth_uid, user_type, err = get_user_id_from_token(request.headers.get("Authorization"))
    if err:
        return err
    if user_type == "admin":
        return None
    own_id = _own_profile_id(cur, auth_uid, user_type)
    if not own_id or own_id != str(path_user_id):
        return _err("unauthorized", 403)
    return None


def _resolve_scope_user_id(cur, path_user_id):
    """Retorna (effective_user_id, err_response) para endpoints "self".

    Admin: usa o id do path (pode consultar qualquer usuário).
    Usuário comum: usa SEMPRE o id do PRÓPRIO perfil resolvido do token — os
    apps mandam o auth uid do Supabase no path, que NÃO é o profile id usado nas
    tabelas de gamificação; comparar os dois dava 403 indevido (e o app deslogava
    ao entrar em "Minha pontuação"). Assim o usuário sempre vê os próprios dados,
    não importa qual id o app mande."""
    auth_uid, user_type, err = get_user_id_from_token(request.headers.get("Authorization"))
    if err:
        return None, err
    if user_type == "admin":
        return str(path_user_id), None
    own_id = _own_profile_id(cur, auth_uid, user_type)
    if not own_id:
        return None, _err("unauthorized", 403)
    return own_id, None

# ---------- core ----------
def _add_points_event(*, user_id, points: int, event_type: str, description=None, order_id=None):
    if not points:
        return True, {"message": "no-op"}
    conn = _db()
    try:
        with conn:
            with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                cur.execute("""
                    INSERT INTO public.xp_events (id, user_id, event_type, order_id, points)
                    VALUES (gen_random_uuid(), %s, %s, %s, %s)
                    ON CONFLICT (event_type, order_id) DO NOTHING
                    RETURNING id
                """, (user_id, event_type, order_id, points))
                if cur.fetchone() is None:
                    return True, {"message": "evento_ja_processado"}

                cur.execute("""
                    INSERT INTO public.user_points (user_id, total_points, last_updated)
                    VALUES (%s,%s,NOW())
                    ON CONFLICT (user_id) DO UPDATE
                      SET total_points = public.user_points.total_points + EXCLUDED.total_points,
                          last_updated = NOW()
                    RETURNING total_points
                """, (user_id, points))
                total = int(cur.fetchone()["total_points"])

                cur.execute("""
                    INSERT INTO public.points_history
                      (id, user_id, points_earned, points_type, description, order_id)
                    VALUES (gen_random_uuid(), %s,%s,%s,%s,%s)
                """, (user_id, points, event_type, description or event_type, order_id))

                lvl, to_next = _compute_level(cur, total)
                cur.execute("""
                    UPDATE public.user_points
                       SET current_level=%s, points_to_next_level=%s
                     WHERE user_id=%s
                """, (lvl, to_next, user_id))

                return True, {"user_id": str(user_id), "total_points": total,
                              "current_level": lvl, "points_to_next_level": to_next}
    except Exception as e:
        current_app.logger.exception("gamification._add_points_event failed")
        traceback.print_exc()
        return False, {"error": "db_error", "detail": str(e)}
    finally:
        try: conn.close()
        except Exception: pass

# ---------- rotas existentes ----------
@gamification_bp.post("/add-points-internal")
@internal_required
def add_points_internal_route():
    body = request.get_json(silent=True) or {}
    try:
        user_id = body["user_id"]
        points = int(body["points"])
        event_type = (body.get("event_type") or "pedido").strip()
        order_id = body.get("order_id")
        description = body.get("description")
    except Exception:
        return _err("invalid_body", 422)
    ok, payload = _add_points_event(user_id=user_id, points=points,
                                    event_type=event_type, description=description, order_id=order_id)
    return _ok(payload) if ok else _err(**payload)

@gamification_bp.get("/<user_id>/points-level")
def get_user_points_and_level(user_id):
    conn = _db()
    try:
        with conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            user_id, auth_err = _resolve_scope_user_id(cur, user_id)
            if auth_err:
                return auth_err
            cur.execute("""
                SELECT up.user_id, up.total_points, up.current_level, up.points_to_next_level, l.level_name
                  FROM public.user_points up
             LEFT JOIN public.levels l ON l.level_number = up.current_level
                 WHERE up.user_id = %s
            """, (user_id,))
            row = cur.fetchone()
            if not row:
                return _ok({"user_id": user_id, "total_points": 0, "current_level": 1,
                            "points_to_next_level": 300, "level_name": "Bronze"})
            d = dict(row); d["user_id"] = str(d["user_id"])
            return _ok(d)
    except Exception as e:
        current_app.logger.exception("gamification.points-level failed")
        return _err("db_error", 500, detail=str(e))
    finally:
        try: conn.close()
        except Exception: pass

# ---------- NOVO: endpoints que o front espera ----------
@gamification_bp.get("/overview")
def gamification_overview():
    """
    Compat com front: /api/gamification/overview?scope=restaurant|delivery&period=30d&from=YYYY-MM-DD&to=YYYY-MM-DD
    MVP: calcula totais da tabela user_points; filtros de período são ignorados neste primeiro passo.
    """
    scope = request.args.get("scope")  # restaurant|delivery|client
    conn = _db()
    try:
        with conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            # participantes por tipo (aproximação por join)
            where, params = [], []
            join = """
              LEFT JOIN public.delivery_profiles   dp ON dp.id = up.user_id
              LEFT JOIN public.client_profiles     cp ON cp.id = up.user_id
              LEFT JOIN public.restaurant_profiles rp ON rp.id = up.user_id
            """
            if scope == "restaurant":
                where.append("rp.id IS NOT NULL")
            elif scope == "delivery":
                where.append("dp.id IS NOT NULL")
            elif scope == "client":
                where.append("cp.id IS NOT NULL")
            where_sql = "WHERE " + " AND ".join(where) if where else ""

            cur.execute(f"SELECT COUNT(*)::int AS c FROM public.user_points up {join} {where_sql}", params)
            participants = int(cur.fetchone()["c"])

            cur.execute(f"SELECT COALESCE(SUM(total_points),0) AS xp FROM public.user_points up {join} {where_sql}", params)
            total_xp = int(cur.fetchone()["xp"])

            cur.execute(f"""
                SELECT COALESCE(AVG(current_level),0) AS avg_level
                  FROM public.user_points up {join} {where_sql}
            """, params)
            avg_lvl = float(cur.fetchone()["avg_level"])

            return _ok({
                "participantsActive": participants,
                "xpTotalAcumulado": total_xp,
                "nivelMedio": round(avg_lvl, 2),
                "desafiosAtivos": 0,  # placeholder (não temos tabela de desafios ainda)
            })
    except Exception as e:
        current_app.logger.exception("gamification.overview failed")
        return _err("db_error", 500, detail=str(e))
    finally:
        try: conn.close()
        except Exception: pass

@gamification_bp.get("/leaderboard")
def gamification_leaderboard():
    """
    Compat com front: /api/gamification/leaderboard?scope=restaurant|delivery|client&period=30d&limit=10
    Retorna top por total_points.
    """
    scope = request.args.get("scope")
    limit = min(max(int(request.args.get("limit", 10)), 1), 100)

    conn = _db()
    try:
        with conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            join = """
              LEFT JOIN public.delivery_profiles   dp ON dp.id = up.user_id
              LEFT JOIN public.client_profiles     cp ON cp.id = up.user_id
              LEFT JOIN public.restaurant_profiles rp ON rp.id = up.user_id
              LEFT JOIN public.levels l ON l.level_number = up.current_level
            """
            where = []
            if scope == "restaurant":
                where.append("rp.id IS NOT NULL")
            elif scope == "delivery":
                where.append("dp.id IS NOT NULL")
            elif scope == "client":
                where.append("cp.id IS NOT NULL")
            where_sql = "WHERE " + " AND ".join(where) if where else ""

            cur.execute(f"""
                SELECT up.user_id, up.total_points, COALESCE(l.level_name,'Bronze') AS level_name,
                       COALESCE(rp.restaurant_name,
                                dp.first_name || ' ' || dp.last_name,
                                cp.first_name || ' ' || cp.last_name,
                                'Anônimo') AS name,
                       dp.total_deliveries,
                       COALESCE(rp.rating, dp.rating) AS rating
                  FROM public.user_points up
                  {join}
                  {where_sql}
              ORDER BY up.total_points DESC
                 LIMIT %s
            """, (limit,))
            rows = [dict(r) for r in cur.fetchall()]
            for r in rows:
                r["user_id"] = str(r["user_id"])
            return _ok({"items": rows, "limit": limit})
    except Exception as e:
        current_app.logger.exception("gamification.leaderboard failed")
        return _err("db_error", 500, detail=str(e))
    finally:
        try: conn.close()
        except Exception: pass

# ---------- ranking antigo (mantido) ----------
@gamification_bp.get("/rankings")
def get_global_rankings():
    page  = max(int(request.args.get("page", 1)), 1)
    limit = min(max(int(request.args.get("limit", 50)), 1), 200)
    ftype = request.args.get("type")  # client|delivery|restaurant
    city  = request.args.get("city")
    offset = (page - 1) * limit

    conn = _db()
    try:
        with conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            sql = """
              SELECT up.user_id, up.total_points, l.level_name,
                     COALESCE(dp.first_name || ' ' || dp.last_name,
                              cp.first_name || ' ' || cp.last_name,
                              rp.restaurant_name, 'Anônimo') AS profile_name,
                     CASE WHEN dp.id IS NOT NULL THEN 'delivery'
                          WHEN cp.id IS NOT NULL THEN 'client'
                          WHEN rp.id IS NOT NULL THEN 'restaurant'
                          ELSE 'unknown' END AS profile_type
              FROM public.user_points up
              LEFT JOIN public.levels l ON up.current_level = l.level_number
              LEFT JOIN public.delivery_profiles   dp ON dp.id = up.user_id
              LEFT JOIN public.client_profiles     cp ON cp.id = up.user_id
              LEFT JOIN public.restaurant_profiles rp ON rp.id = up.user_id
            """
            where, params = [], []
            if ftype in ("client","delivery","restaurant"):
                where.append({"client":"cp.id IS NOT NULL","delivery":"dp.id IS NOT NULL","restaurant":"rp.id IS NOT NULL"}[ftype])
            if city:
                where.append("(dp.city = %s OR cp.city = %s OR rp.city = %s)")
                params += [city, city, city]
            if where:
                sql += " WHERE " + " AND ".join(where)
            sql += " ORDER BY up.total_points DESC LIMIT %s OFFSET %s"
            params += [limit, offset]
            cur.execute(sql, tuple(params))
            rows = [dict(r) for r in cur.fetchall()]
            return _ok({"items": rows, "page": page, "limit": limit})
    except Exception as e:
        current_app.logger.exception("gamification.rankings failed")
        return _err("db_error", 500, detail=str(e))
    finally:
        try: conn.close()
        except Exception: pass

# retrocompat para import antigo
def add_points_for_event(user_id, profile_type=None, points=0, event_type="pedido",
                         conn=None, order_id=None, description=None):
    ok, _ = _add_points_event(
        user_id=user_id,
        points=int(points or 0),
        event_type=event_type,
        description=description,
        order_id=order_id,
    )
    return ok


# ---------- Admin Gamification ----------

def _admin_required():
    auth = request.headers.get("Authorization")
    uid, utype, err = get_user_id_from_token(auth)
    if err:
        return None, err
    if utype != "admin":
        return None, (_err("unauthorized", 403))
    return uid, None


@admin_gamification_bp.get("")
@admin_gamification_bp.get("/")
def admin_gamification_root():
    """GET /api/admin/gamification — métricas gerais de avaliações e gamificação."""
    _, err = _admin_required()
    if err:
        return err
    partner_type = request.args.get("partner_type")
    start_date = request.args.get("start_date")
    end_date = request.args.get("end_date")
    conn = _db()
    try:
        with conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            date_params = []
            date_where = []
            if start_date:
                date_where.append("created_at >= %s")
                date_params.append(start_date)
            if end_date:
                date_where.append("created_at <= %s")
                date_params.append(end_date)
            date_sql = ("WHERE " + " AND ".join(date_where)) if date_where else ""

            def count_reviews(table):
                cur.execute(f"SELECT COUNT(*)::int FROM {table} {date_sql}", date_params)
                return int(cur.fetchone()[0])

            def avg_rating(table):
                cur.execute(f"SELECT COALESCE(AVG(rating), 0) FROM {table} {date_sql}", date_params)
                return float(cur.fetchone()[0])

            rr_count = count_reviews("restaurant_reviews")
            dr_count = count_reviews("delivery_reviews")
            try:
                cr_count = count_reviews("client_reviews")
            except Exception:
                cr_count = 0
                conn.rollback()
            try:
                mr_count = count_reviews("menu_item_reviews")
            except Exception:
                mr_count = 0
                conn.rollback()
            total_reviews = rr_count + dr_count + cr_count + mr_count

            rr_avg = avg_rating("restaurant_reviews")
            dr_avg = avg_rating("delivery_reviews")
            try:
                cr_avg = avg_rating("client_reviews")
            except Exception:
                cr_avg = 0.0
                conn.rollback()

            # partner_type filtra os cards de resumo (media e contagem) pro
            # escopo selecionado; sem filtro, mantem o combinado restaurant+delivery
            # (comportamento historico, menu_item_reviews nunca entrou na media).
            if partner_type == "restaurant":
                total_reviews = rr_count
                total_count_nz = rr_count
                global_avg = rr_avg
            elif partner_type == "delivery":
                total_reviews = dr_count
                total_count_nz = dr_count
                global_avg = dr_avg
            elif partner_type == "client":
                total_reviews = cr_count
                total_count_nz = cr_count
                global_avg = cr_avg
            else:
                review_counts_nz = [(rr_avg, rr_count), (dr_avg, dr_count)]
                total_weighted = sum(a * c for a, c in review_counts_nz)
                total_count_nz = rr_count + dr_count
                global_avg = (total_weighted / total_count_nz) if total_count_nz else 0.0

            cur.execute("SELECT COUNT(*)::int FROM orders WHERE status = 'delivered' " + (
                "AND created_at >= %s AND created_at <= %s" if (start_date and end_date) else
                ("AND created_at >= %s" if start_date else ("AND created_at <= %s" if end_date else ""))
            ), [p for p in [start_date, end_date] if p])
            total_delivered = int(cur.fetchone()[0]) or 1
            response_rate = round((total_count_nz / total_delivered) * 100, 1)

            cur.execute("SELECT COUNT(*)::int AS c FROM public.user_points")
            participants = int(cur.fetchone()["c"])
            cur.execute("SELECT COALESCE(SUM(total_points), 0)::bigint AS xp FROM public.user_points")
            total_xp = int(cur.fetchone()["xp"])
            cur.execute("SELECT COALESCE(AVG(current_level), 0) AS avg_level FROM public.user_points")
            avg_lvl = round(float(cur.fetchone()["avg_level"]), 2)

            return _ok({
                "total_reviews": total_reviews,
                "average_rating": round(global_avg, 2),
                "response_rate": response_rate,
                "total_participants": participants,
                "total_xp": total_xp,
                "average_level": avg_lvl,
                "active_challenges": 0,
            })
    except Exception as e:
        current_app.logger.exception("admin_gamification.root failed")
        return _err("db_error", 500, detail=str(e))
    finally:
        try:
            conn.close()
        except Exception:
            pass


@admin_gamification_bp.get("/reviews")
def admin_gamification_reviews():
    """GET /api/admin/gamification/reviews — avaliações recentes (restaurant + delivery union)."""
    _, err = _admin_required()
    if err:
        return err
    try:
        limit = min(max(int(request.args.get("limit", 20)), 1), 100)
    except (ValueError, TypeError):
        limit = 20
    partner_type = request.args.get("partner_type")
    start_date = request.args.get("start_date")
    end_date = request.args.get("end_date")

    date_where = []
    date_params = []
    if start_date:
        date_where.append("created_at >= %s")
        date_params.append(start_date)
    if end_date:
        date_where.append("created_at <= %s")
        date_params.append(end_date)
    date_sql = ("AND " + " AND ".join(date_where)) if date_where else ""

    conn = _db()
    try:
        with conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            queries = []
            params = []
            if not partner_type or partner_type == "restaurant":
                queries.append(
                    f"SELECT id::text, 'restaurant' AS type, rating, comment, created_at, client_id::text AS reviewer_id FROM restaurant_reviews WHERE 1=1 {date_sql}"
                )
                params += date_params
            if not partner_type or partner_type == "delivery":
                queries.append(
                    f"SELECT id::text, 'delivery' AS type, rating, comment, created_at, client_id::text AS reviewer_id FROM delivery_reviews WHERE 1=1 {date_sql}"
                )
                params += date_params
            if partner_type == "client":
                # client_reviews: cliente e quem esta sendo avaliado (restaurante/entregador avalia o cliente).
                queries.append(
                    f"SELECT id::text, 'client' AS type, rating, comment, created_at, client_id::text AS reviewer_id FROM client_reviews WHERE 1=1 {date_sql}"
                )
                params += date_params

            if not queries:
                return _ok({"items": []})

            union_sql = " UNION ALL ".join(queries)
            cur.execute(
                f"SELECT * FROM ({union_sql}) AS combined ORDER BY created_at DESC LIMIT %s",
                params + [limit],
            )
            rows = [dict(r) for r in cur.fetchall()]
            for r in rows:
                if r.get("created_at") and hasattr(r["created_at"], "isoformat"):
                    r["created_at"] = r["created_at"].isoformat()
            return _ok({"items": rows})
    except Exception as e:
        current_app.logger.exception("admin_gamification.reviews failed")
        return _err("db_error", 500, detail=str(e))
    finally:
        try:
            conn.close()
        except Exception:
            pass


@admin_gamification_bp.get("/rating-distribution")
def admin_gamification_rating_distribution():
    """GET /api/admin/gamification/rating-distribution — distribuição de notas de 1 a 5."""
    _, err = _admin_required()
    if err:
        return err
    partner_type = request.args.get("partner_type")
    start_date = request.args.get("start_date")
    end_date = request.args.get("end_date")

    date_where = []
    params = []
    if start_date:
        date_where.append("created_at >= %s")
        params.append(start_date)
    if end_date:
        date_where.append("created_at <= %s")
        params.append(end_date)
    date_sql = ("AND " + " AND ".join(date_where)) if date_where else ""

    TABLE_BY_SCOPE = {
        "delivery": "delivery_reviews",
        "client": "client_reviews",
        "restaurant": "restaurant_reviews",
    }
    table = TABLE_BY_SCOPE.get(partner_type, "restaurant_reviews")

    conn = _db()
    try:
        with conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(
                f"""
                SELECT rating, COUNT(*)::int AS count
                FROM {table}
                WHERE rating BETWEEN 1 AND 5 {date_sql}
                GROUP BY rating
                ORDER BY rating
                """,
                params,
            )
            rows = {r["rating"]: r["count"] for r in cur.fetchall()}
            distribution = [{"rating": i, "count": rows.get(i, 0)} for i in range(1, 6)]
            return _ok({"distribution": distribution})
    except Exception as e:
        current_app.logger.exception("admin_gamification.rating-distribution failed")
        return _err("db_error", 500, detail=str(e))
    finally:
        try:
            conn.close()
        except Exception:
            pass


@admin_gamification_bp.get("/overview")
def admin_gamification_overview():
    _, err = _admin_required()
    if err:
        return err
    scope = request.args.get("scope")
    conn = _db()
    try:
        with conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            join = """
              LEFT JOIN public.delivery_profiles   dp ON dp.id = up.user_id
              LEFT JOIN public.client_profiles     cp ON cp.id = up.user_id
              LEFT JOIN public.restaurant_profiles rp ON rp.id = up.user_id
            """
            where = []
            if scope == "restaurant":
                where.append("rp.id IS NOT NULL")
            elif scope == "delivery":
                where.append("dp.id IS NOT NULL")
            elif scope == "client":
                where.append("cp.id IS NOT NULL")
            where_sql = "WHERE " + " AND ".join(where) if where else ""

            cur.execute(f"SELECT COUNT(*)::int AS c FROM public.user_points up {join} {where_sql}")
            participants = int(cur.fetchone()["c"])

            cur.execute(f"SELECT COALESCE(SUM(total_points),0) AS xp FROM public.user_points up {join} {where_sql}")
            total_xp = int(cur.fetchone()["xp"])

            cur.execute(f"SELECT COALESCE(AVG(current_level),0) AS avg_level FROM public.user_points up {join} {where_sql}")
            avg_lvl = float(cur.fetchone()["avg_level"])

            cur.execute("SELECT COUNT(*)::int AS c FROM public.xp_events WHERE created_at >= NOW() - INTERVAL '30 days'")
            events_30d = int(cur.fetchone()["c"])

            return _ok({
                "participantsActive": participants,
                "xpTotalAcumulado": total_xp,
                "nivelMedio": round(avg_lvl, 2),
                "eventosUltimos30Dias": events_30d,
            })
    except Exception as e:
        current_app.logger.exception("admin_gamification.overview failed")
        return _err("db_error", 500, detail=str(e))
    finally:
        try:
            conn.close()
        except Exception:
            pass


@admin_gamification_bp.get("/leaderboard")
def admin_gamification_leaderboard():
    _, err = _admin_required()
    if err:
        return err
    scope = request.args.get("scope")
    limit = min(max(int(request.args.get("limit", 10)), 1), 100)
    conn = _db()
    try:
        with conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            join = """
              LEFT JOIN public.delivery_profiles   dp ON dp.id = up.user_id
              LEFT JOIN public.client_profiles     cp ON cp.id = up.user_id
              LEFT JOIN public.restaurant_profiles rp ON rp.id = up.user_id
              LEFT JOIN public.levels l ON l.level_number = up.current_level
            """
            where = []
            if scope == "restaurant":
                where.append("rp.id IS NOT NULL")
            elif scope == "delivery":
                where.append("dp.id IS NOT NULL")
            elif scope == "client":
                where.append("cp.id IS NOT NULL")
            where_sql = "WHERE " + " AND ".join(where) if where else ""
            cur.execute(f"""
                SELECT up.user_id, up.total_points, up.current_level,
                       COALESCE(l.level_name,'Bronze') AS level_name,
                       COALESCE(rp.restaurant_name,
                                dp.first_name || ' ' || dp.last_name,
                                cp.first_name || ' ' || cp.last_name,
                                'Anônimo') AS name,
                       CASE WHEN rp.id IS NOT NULL THEN 'restaurant'
                            WHEN dp.id IS NOT NULL THEN 'delivery'
                            WHEN cp.id IS NOT NULL THEN 'client'
                            ELSE 'unknown' END AS profile_type
                  FROM public.user_points up {join} {where_sql}
              ORDER BY up.total_points DESC
                 LIMIT %s
            """, (limit,))
            rows = [dict(r) for r in cur.fetchall()]
            for r in rows:
                r["user_id"] = str(r["user_id"])
            return _ok({"items": rows, "limit": limit})
    except Exception as e:
        current_app.logger.exception("admin_gamification.leaderboard failed")
        return _err("db_error", 500, detail=str(e))
    finally:
        try:
            conn.close()
        except Exception:
            pass


@admin_gamification_bp.get("/users")
def admin_gamification_users():
    _, err = _admin_required()
    if err:
        return err
    page = max(int(request.args.get("page", 1)), 1)
    limit = min(max(int(request.args.get("limit", 50)), 1), 200)
    offset = (page - 1) * limit
    conn = _db()
    try:
        with conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("""
                SELECT up.user_id, up.total_points, up.current_level,
                       up.points_to_next_level, up.last_updated,
                       COALESCE(l.level_name,'Bronze') AS level_name,
                       COALESCE(rp.restaurant_name,
                                dp.first_name || ' ' || dp.last_name,
                                cp.first_name || ' ' || cp.last_name,
                                'Anônimo') AS name,
                       CASE WHEN rp.id IS NOT NULL THEN 'restaurant'
                            WHEN dp.id IS NOT NULL THEN 'delivery'
                            WHEN cp.id IS NOT NULL THEN 'client'
                            ELSE 'unknown' END AS profile_type
                  FROM public.user_points up
                  LEFT JOIN public.delivery_profiles   dp ON dp.id = up.user_id
                  LEFT JOIN public.client_profiles     cp ON cp.id = up.user_id
                  LEFT JOIN public.restaurant_profiles rp ON rp.id = up.user_id
                  LEFT JOIN public.levels l ON l.level_number = up.current_level
              ORDER BY up.total_points DESC
                 LIMIT %s OFFSET %s
            """, (limit, offset))
            rows = [dict(r) for r in cur.fetchall()]
            for r in rows:
                r["user_id"] = str(r["user_id"])
                if r.get("last_updated"):
                    r["last_updated"] = r["last_updated"].isoformat()
            cur.execute("SELECT COUNT(*)::int AS c FROM public.user_points")
            total = int(cur.fetchone()["c"])
            return _ok({"items": rows, "total": total, "page": page, "limit": limit})
    except Exception as e:
        current_app.logger.exception("admin_gamification.users failed")
        return _err("db_error", 500, detail=str(e))
    finally:
        try:
            conn.close()
        except Exception:
            pass


@admin_gamification_bp.post("/users/<user_id>/adjust-points")
def admin_gamification_adjust_points(user_id):
    _, err = _admin_required()
    if err:
        return err
    body = request.get_json(silent=True) or {}
    try:
        points = int(body["points"])
        event_type = (body.get("event_type") or "admin_adjustment").strip()
        description = body.get("description", "Ajuste manual pelo admin")
    except Exception:
        return _err("invalid_body", 422)
    ok, payload = _add_points_event(
        user_id=user_id,
        points=points,
        event_type=event_type,
        description=description,
    )
    return _ok(payload) if ok else _err(**payload)


# ---------- Regras de pontuação (configurável pelo admin) ----------

@admin_gamification_bp.get("/point-rules")
def admin_list_point_rules():
    """GET /api/admin/gamification/point-rules — lista todas as ações que geram pontos."""
    _, err = _admin_required()
    if err:
        return err
    conn = _db()
    try:
        with conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("""
                SELECT id, action_key, label, description, points, applies_to,
                       is_active, is_automatic, updated_at
                  FROM public.gamification_point_rules
              ORDER BY applies_to, points DESC
            """)
            rows = [dict(r) for r in cur.fetchall()]
            for r in rows:
                r["id"] = str(r["id"])
                if r.get("updated_at"):
                    r["updated_at"] = r["updated_at"].isoformat()
            return _ok({"items": rows})
    except Exception as e:
        current_app.logger.exception("admin_gamification.list_point_rules failed")
        return _err("db_error", 500, detail=str(e))
    finally:
        try: conn.close()
        except Exception: pass


@admin_gamification_bp.put("/point-rules/<action_key>")
def admin_update_point_rule(action_key):
    """PUT /api/admin/gamification/point-rules/<action_key> — Body: {points, is_active}."""
    _, err = _admin_required()
    if err:
        return err
    body = request.get_json(silent=True) or {}

    fields, params = [], []
    if "points" in body:
        try:
            points = int(body["points"])
        except (ValueError, TypeError):
            return _err("'points' deve ser um número inteiro", 422)
        if points < 0:
            return _err("'points' não pode ser negativo", 422)
        fields.append("points = %s")
        params.append(points)
    if "is_active" in body:
        fields.append("is_active = %s")
        params.append(bool(body["is_active"]))

    if not fields:
        return _err("Nada para atualizar", 422)

    fields.append("updated_at = NOW()")
    params.append(action_key)

    conn = _db()
    try:
        with conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(f"""
                UPDATE public.gamification_point_rules
                   SET {', '.join(fields)}
                 WHERE action_key = %s
             RETURNING id, action_key, label, description, points, applies_to, is_active, is_automatic
            """, tuple(params))
            row = cur.fetchone()
            if not row:
                return _err("Regra não encontrada", 404)
            data = dict(row)
            data["id"] = str(data["id"])
            return _ok(data)
    except Exception as e:
        current_app.logger.exception("admin_gamification.update_point_rule failed")
        return _err("db_error", 500, detail=str(e))
    finally:
        try: conn.close()
        except Exception: pass


# ---------- Novos endpoints exigidos pela especificação ----------

@gamification_bp.post("/award-points")
def award_points():
    """
    POST /api/gamification/award-points
    Body: {user_id, user_type, action, points}
    Insere pontos no banco, verifica badges, retorna {success, total_points, badges_unlocked}
    Ferramenta de concessão manual -- restrita a admin (nunca deve ser chamada
    sem checagem, senao qualquer requisicao credita pontos pra qualquer conta).
    """
    _, admin_err = _admin_required()
    if admin_err:
        return admin_err

    body = request.get_json(silent=True) or {}
    user_id = body.get("user_id")
    action = body.get("action", "manual")
    try:
        points = int(body.get("points", 0))
    except (ValueError, TypeError):
        return _err("'points' deve ser um número inteiro", 422)

    if not user_id:
        return _err("user_id é obrigatório", 422)
    if points <= 0:
        return _err("'points' deve ser maior que zero", 422)

    ok, payload = _add_points_event(
        user_id=user_id,
        points=points,
        event_type=action,
        description=f"Pontos concedidos: {action}",
    )
    if not ok:
        return _err(**payload)

    # Verifica badges desbloqueados (gracioso se tabela não existir)
    badges_unlocked = _check_and_award_badges(user_id, payload.get("total_points", 0))

    return _ok({
        "success": True,
        "total_points": payload.get("total_points", 0),
        "current_level": payload.get("current_level"),
        "badges_unlocked": badges_unlocked,
    })


@gamification_bp.get("/points-history/<user_id>")
def get_points_history(user_id):
    """
    GET /api/gamification/points-history/<user_id>
    Historico de eventos de pontos (points_history) -- o front sempre tentou
    ler isso do endpoint /user-points/<id>, que nunca retornou historico
    nenhum (so o total atual). Endpoint dedicado, mais correto.
    """
    limit = min(max(int(request.args.get("limit", 50)), 1), 200)
    conn = _db()
    try:
        with conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            user_id, auth_err = _resolve_scope_user_id(cur, user_id)
            if auth_err:
                return auth_err
            cur.execute("""
                SELECT id, points_earned, points_type, description, order_id, created_at
                  FROM public.points_history
                 WHERE user_id = %s
              ORDER BY created_at DESC
                 LIMIT %s
            """, (user_id, limit))
            rows = [dict(r) for r in cur.fetchall()]
            for r in rows:
                r["id"] = str(r["id"])
                if r.get("order_id"):
                    r["order_id"] = str(r["order_id"])
            return _ok({"items": rows})
    except Exception as e:
        current_app.logger.exception("gamification.points_history failed")
        return _err("db_error", 500, detail=str(e))
    finally:
        try:
            conn.close()
        except Exception:
            pass


@gamification_bp.get("/user-points/<user_id>")
def get_user_points(user_id):
    """
    GET /api/gamification/user-points/<user_id>
    Retorna {points, level, next_level, progress_pct}
    """
    conn = _db()
    try:
        with conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            user_id, auth_err = _resolve_scope_user_id(cur, user_id)
            if auth_err:
                return auth_err
            cur.execute("""
                SELECT up.total_points, up.current_level, up.points_to_next_level,
                       COALESCE(l.level_name, 'Bronze') AS level_name,
                       COALESCE(l.points_required, 0) AS level_points_required
                FROM public.user_points up
                LEFT JOIN public.levels l ON l.level_number = up.current_level
                WHERE up.user_id = %s
            """, (user_id,))
            row = cur.fetchone()
            if not row:
                return _ok({
                    "user_id": user_id,
                    "points": 0,
                    "level": 1,
                    "level_name": "Bronze",
                    "next_level": 2,
                    "points_to_next_level": 500,
                    "progress_pct": 0.0,
                })

            total = int(row["total_points"])
            level = int(row["current_level"])
            to_next = int(row["points_to_next_level"])
            level_start = int(row["level_points_required"])

            # Calcula porcentagem de progresso no nível atual
            level_span = (level_start + to_next - level_start) if to_next > 0 else 1
            points_in_level = total - level_start
            progress_pct = round((points_in_level / (points_in_level + to_next)) * 100, 1) if (points_in_level + to_next) > 0 else 100.0

            return _ok({
                "user_id": user_id,
                "points": total,
                "level": level,
                "level_name": row["level_name"],
                "next_level": level + 1,
                "points_to_next_level": to_next,
                "progress_pct": progress_pct,
            })
    except Exception as e:
        current_app.logger.exception("gamification.get_user_points failed")
        return _err("db_error", 500, detail=str(e))
    finally:
        try:
            conn.close()
        except Exception:
            pass


@gamification_bp.get("/levels")
def list_levels():
    """
    GET /api/gamification/levels
    Lista os níveis disponíveis. Se a tabela não existir, retorna os níveis padrão.
    Níveis padrão: Bronze(0), Prata(500), Ouro(1500), Platina(3000)
    """
    DEFAULT_LEVELS = [
        {"level_number": 1, "level_name": "Bronze",  "points_required": 0},
        {"level_number": 2, "level_name": "Prata",   "points_required": 500},
        {"level_number": 3, "level_name": "Ouro",    "points_required": 1500},
        {"level_number": 4, "level_name": "Platina", "points_required": 3000},
    ]

    conn = _db()
    try:
        with conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("""
                SELECT EXISTS (
                    SELECT 1 FROM information_schema.tables
                    WHERE table_schema = 'public' AND table_name = 'levels'
                ) AS exists
            """)
            if not cur.fetchone()["exists"]:
                return _ok({"items": DEFAULT_LEVELS, "total": len(DEFAULT_LEVELS), "source": "default"})

            cur.execute("""
                SELECT level_number, level_name, points_required
                FROM public.levels
                ORDER BY level_number ASC
            """)
            rows = [dict(r) for r in cur.fetchall()]
            if not rows:
                return _ok({"items": DEFAULT_LEVELS, "total": len(DEFAULT_LEVELS), "source": "default"})

            return _ok({"items": rows, "total": len(rows), "source": "database"})
    except Exception as e:
        current_app.logger.exception("gamification.list_levels failed")
        return _ok({"items": DEFAULT_LEVELS, "total": len(DEFAULT_LEVELS), "source": "default"})
    finally:
        try:
            conn.close()
        except Exception:
            pass


@gamification_bp.get("/point-rules")
def public_point_rules():
    """
    GET /api/gamification/point-rules?applies_to=client|delivery|restaurant
    Regras de pontuação ATIVAS, pros apps mostrarem "como ganhar pontos".
    Os mesmos valores que o admin edita em /admin/gamification/point-rules
    (sem os campos internos de auto/manual).
    """
    applies_to = request.args.get("applies_to")
    conn = _db()
    try:
        with conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            if applies_to:
                cur.execute("""
                    SELECT action_key, label, description, points
                      FROM public.gamification_point_rules
                     WHERE is_active = TRUE AND applies_to = %s
                  ORDER BY points DESC
                """, (applies_to,))
            else:
                cur.execute("""
                    SELECT action_key, label, description, points, applies_to
                      FROM public.gamification_point_rules
                     WHERE is_active = TRUE
                  ORDER BY applies_to, points DESC
                """)
            rows = [dict(r) for r in cur.fetchall()]
            return _ok({"items": rows})
    except Exception as e:
        current_app.logger.exception("gamification.public_point_rules failed")
        return _err("db_error", 500, detail=str(e))
    finally:
        try: conn.close()
        except Exception: pass


@gamification_bp.get("/user-badges/<user_id>")
def get_user_badges(user_id):
    """
    GET /api/gamification/user-badges/<user_id>
    Retorna badges do usuário. Retorna lista vazia se tabela não existir.
    """
    conn = _db()
    try:
        with conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            user_id, auth_err = _resolve_scope_user_id(cur, user_id)
            if auth_err:
                return auth_err
            cur.execute("""
                SELECT EXISTS (
                    SELECT 1 FROM information_schema.tables
                    WHERE table_schema = 'public' AND table_name = 'user_badges'
                ) AS ub_exists,
                EXISTS (
                    SELECT 1 FROM information_schema.tables
                    WHERE table_schema = 'public' AND table_name = 'badges'
                ) AS b_exists
            """)
            exists = cur.fetchone()

            if not exists["ub_exists"]:
                return _ok({"items": [], "total": 0})

            if exists["b_exists"]:
                cur.execute("""
                    SELECT ub.id, ub.badge_id, b.name AS badge_name,
                           b.description, b.icon_url, ub.awarded_at
                    FROM public.user_badges ub
                    LEFT JOIN public.badges b ON b.id = ub.badge_id
                    WHERE ub.user_id = %s
                    ORDER BY ub.awarded_at DESC
                """, (user_id,))
            else:
                cur.execute("""
                    SELECT id, badge_id, awarded_at,
                           NULL AS badge_name, NULL AS description, NULL AS icon_url
                    FROM public.user_badges
                    WHERE user_id = %s
                    ORDER BY awarded_at DESC
                """, (user_id,))

            rows = [dict(r) for r in cur.fetchall()]
            for r in rows:
                r["id"] = str(r["id"])
                r["badge_id"] = str(r["badge_id"]) if r.get("badge_id") else None
                if r.get("awarded_at") and hasattr(r["awarded_at"], "isoformat"):
                    r["awarded_at"] = r["awarded_at"].isoformat()

            return _ok({"items": rows, "total": len(rows)})
    except Exception as e:
        current_app.logger.exception("gamification.get_user_badges failed")
        return _ok({"items": [], "total": 0})
    finally:
        try:
            conn.close()
        except Exception:
            pass


# ---------- Helper: verifica e concede badges ----------

def _check_and_award_badges(user_id: str, total_points: int) -> list:
    """
    Verifica se o usuário desbloqueou novos badges com base nos pontos atuais.
    Retorna lista de nomes de badges desbloqueados nesta operação.
    Falha graciosamente se as tabelas não existirem.
    """
    try:
        conn = _db()
        try:
            with conn:
                with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                    # Verifica se tabelas existem
                    cur.execute("""
                        SELECT
                            EXISTS(SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name='badges') AS b_exists,
                            EXISTS(SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name='user_badges') AS ub_exists
                    """)
                    ex = cur.fetchone()
                    if not ex["b_exists"] or not ex["ub_exists"]:
                        return []

                    # Busca badges que o usuário ainda não tem mas já atingiu
                    cur.execute("""
                        SELECT b.id, b.name
                        FROM public.badges b
                        WHERE b.points_required <= %s
                          AND NOT EXISTS (
                              SELECT 1 FROM public.user_badges ub
                              WHERE ub.badge_id = b.id AND ub.user_id = %s
                          )
                    """, (total_points, user_id))
                    new_badges = cur.fetchall()

                    if not new_badges:
                        return []

                    unlocked = []
                    for badge in new_badges:
                        cur.execute("""
                            INSERT INTO public.user_badges (id, user_id, badge_id, awarded_at)
                            VALUES (gen_random_uuid(), %s, %s, NOW())
                            ON CONFLICT DO NOTHING
                        """, (user_id, badge["id"]))
                        unlocked.append(badge["name"])

                    return unlocked
        finally:
            try:
                conn.close()
            except Exception:
                pass
    except Exception:
        current_app.logger.exception("gamification._check_and_award_badges failed silently")
        return []


# ---------- Helper público: concede pontos ao completar pedido ----------

def _get_point_rule(action_key: str):
    """Busca uma regra de pontuação configurável (gamification_point_rules)."""
    conn = _db()
    try:
        with conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("""
                SELECT action_key, label, points, is_active, is_automatic
                  FROM public.gamification_point_rules
                 WHERE action_key = %s
            """, (action_key,))
            row = cur.fetchone()
            return dict(row) if row else None
    finally:
        try: conn.close()
        except Exception: pass


def award_points_for_action(user_id: str, action_key: str, order_id: str = None, description: str = None):
    """
    Concede pontos usando o valor configurado em gamification_point_rules
    (editável pelo admin em /admin/gamificacao). No-op silencioso se a regra
    não existir ou estiver desativada -- não quebra o fluxo chamador.
    """
    rule = _get_point_rule(action_key)
    if not rule or not rule["is_active"] or not rule["points"]:
        return True, {"message": "regra_inativa_ou_ausente"}

    return _add_points_event(
        user_id=user_id,
        points=int(rule["points"]),
        event_type=action_key,
        description=description or rule["label"],
        order_id=order_id,
    )


def award_completion_points(user_id: str, user_type: str, order_id: str = None) -> bool:
    """
    Concede pontos ao completar um pedido (valores configuráveis via admin):
      - cliente: event_type='order_delivered_client'
      - entregador: event_type='order_delivered_delivery'
      - restaurante: event_type='order_delivered_restaurant'
    Retorna True se sucesso, False caso contrário.
    Chamado de orders.py no endpoint /complete.
    """
    if user_type not in ("client", "delivery", "restaurant"):
        return False

    ok, payload = award_points_for_action(
        user_id=user_id,
        action_key=f"order_delivered_{user_type}",
        order_id=order_id,
        description=f"Pedido entregue — {user_type}",
    )

    # ---- Desafios (08/12/2026) -------------------------------------------
    # A rota POST /api/challenges/progress existia desde sempre e NUNCA teve
    # chamador: as telas de Desafios mostravam a barra parada em 0%. Este e'
    # o gancho que faltava, e ele mora aqui de proposito — `orders.py` chama
    # award_completion_points uma unica vez por papel (cliente, entregador,
    # loja), entao pendurar aqui cobre os tres sem abrir um segundo caminho
    # de pedido para alguem esquecer depois.
    #
    # 🔑 O CADEADO CONTRA CONTAR DUAS VEZES E' O `payload`, nao a funcao de
    # desafios. `_add_points_event` so' devolve "total_points" quando CONSEGUIU
    # inserir em xp_events, que tem unique (event_type, order_id). Se o
    # /complete rodar de novo no mesmo pedido, vem "evento_ja_processado" e o
    # progresso nao anda. Se a regra de pontos estiver desligada no admin, vem
    # "regra_inativa_ou_ausente" — e ai o desafio tambem nao anda, porque sem o
    # xp_event nao existe quem garanta a unicidade. Isso e' deliberado:
    # preferir nao pontuar a pontuar duas vezes.
    if ok and isinstance(payload, dict) and "total_points" in payload:
        try:
            from .challenges_routes import advance_challenges
            advance_challenges(
                user_id=str(user_id),
                user_type=user_type,
                goal_type="orders_count",
                increment=1,
            )
        except Exception:
            current_app.logger.exception(
                "gamification: falha ao avancar desafios (silencioso)")

    return ok


def award_first_order_bonus(client_id: str, order_id: str) -> bool:
    """
    Concede o bônus de 'primeiro pedido' (action_key=first_order_client) se este
    for o primeiro pedido entregue do cliente. Chamado junto com
    award_completion_points no /complete de orders.py.
    """
    conn = _db()
    try:
        with conn, conn.cursor() as cur:
            cur.execute("""
                SELECT COUNT(*) FROM public.orders
                 WHERE client_id = %s AND status = 'delivered'
            """, (client_id,))
            count = cur.fetchone()[0]
    finally:
        try: conn.close()
        except Exception: pass

    if count != 1:
        return True

    ok, _ = award_points_for_action(
        user_id=client_id,
        action_key="first_order_client",
        order_id=order_id,
        description="Bônus de primeiro pedido",
    )
    return ok


# ============================================================
# REWARDS CRUD
# Tabelas necessárias (criar via migração Supabase):
#
# CREATE TABLE IF NOT EXISTS public.rewards (
#     id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
#     name TEXT NOT NULL,
#     description TEXT,
#     points_required INT NOT NULL,
#     reward_type TEXT NOT NULL DEFAULT 'gift',
#     benefit_value DECIMAL(10,2),
#     target_audience TEXT[] DEFAULT '{}',
#     stock INT,
#     valid_until DATE,
#     icon TEXT DEFAULT '🎁',
#     is_active BOOLEAN DEFAULT TRUE,
#     created_at TIMESTAMPTZ DEFAULT NOW(),
#     updated_at TIMESTAMPTZ DEFAULT NOW()
# );
#
# CREATE TABLE IF NOT EXISTS public.reward_redemptions (
#     id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
#     reward_id UUID REFERENCES public.rewards(id) ON DELETE SET NULL,
#     user_id UUID NOT NULL,
#     user_type TEXT NOT NULL,
#     user_name TEXT,
#     points_used INT NOT NULL,
#     status TEXT DEFAULT 'pending',
#     created_at TIMESTAMPTZ DEFAULT NOW(),
#     delivered_at TIMESTAMPTZ
# );
# ============================================================

def _table_exists(cur, table_name: str) -> bool:
    cur.execute(
        "SELECT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name=%s) AS e",
        (table_name,)
    )
    return bool(cur.fetchone()["e"])


@gamification_bp.get("/rewards/summary")
def rewards_summary():
    """GET /api/gamification/rewards/summary — cards de resumo para o admin."""
    _, err_resp = _admin_required()
    if err_resp:
        return err_resp
    conn = _db()
    try:
        with conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            if not _table_exists(cur, "rewards"):
                return _ok({"active_rewards": 0, "redemptions_this_month": 0, "top_reward": None})

            cur.execute("SELECT COUNT(*)::int AS c FROM public.rewards WHERE is_active = TRUE")
            active_rewards = int(cur.fetchone()["c"])
            redemptions_this_month = 0
            top_reward = None

            if _table_exists(cur, "reward_redemptions"):
                cur.execute("""
                    SELECT COUNT(*)::int AS c FROM public.reward_redemptions
                    WHERE created_at >= date_trunc('month', NOW())
                """)
                redemptions_this_month = int(cur.fetchone()["c"])
                cur.execute("""
                    SELECT r.name, COUNT(rr.id)::int AS cnt
                    FROM public.reward_redemptions rr
                    JOIN public.rewards r ON r.id = rr.reward_id
                    GROUP BY r.name ORDER BY cnt DESC LIMIT 1
                """)
                row = cur.fetchone()
                if row:
                    top_reward = {"name": row["name"], "count": row["cnt"]}

            return _ok({"active_rewards": active_rewards,
                        "redemptions_this_month": redemptions_this_month,
                        "top_reward": top_reward})
    except Exception as e:
        current_app.logger.exception("gamification.rewards_summary failed")
        return _err("db_error", 500, detail=str(e))
    finally:
        try: conn.close()
        except Exception: pass


@gamification_bp.get("/rewards")
def list_rewards():
    """GET /api/gamification/rewards — listar recompensas."""
    conn = _db()
    try:
        with conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            if not _table_exists(cur, "rewards"):
                return _ok({"items": [], "total": 0})

            audience = request.args.get("audience")
            status   = request.args.get("status")
            conditions, params = [], []
            if audience:
                conditions.append("%s = ANY(target_audience)")
                params.append(audience)
            if status == "active":
                conditions.append("is_active = TRUE")
            elif status == "inactive":
                conditions.append("is_active = FALSE")
            where_sql = ("WHERE " + " AND ".join(conditions)) if conditions else ""

            cur.execute(f"""
                SELECT id, name, description, points_required, reward_type, benefit_value,
                       target_audience, stock, valid_until, icon, image_url, is_active,
                       created_at, updated_at
                FROM public.rewards {where_sql} ORDER BY created_at DESC
            """, params)

            rows = []
            for r in cur.fetchall():
                d = dict(r)
                d["id"] = str(d["id"])
                for ts in ("created_at", "updated_at"):
                    if d.get(ts) and hasattr(d[ts], "isoformat"):
                        d[ts] = d[ts].isoformat()
                if d.get("valid_until"):
                    d["valid_until"] = str(d["valid_until"])
                rows.append(d)
            return _ok({"items": rows, "total": len(rows)})
    except Exception as e:
        current_app.logger.exception("gamification.list_rewards failed")
        return _err("db_error", 500, detail=str(e))
    finally:
        try: conn.close()
        except Exception: pass


@gamification_bp.post("/rewards")
def create_reward():
    """POST /api/gamification/rewards — criar recompensa (admin)."""
    _, err_resp = _admin_required()
    if err_resp:
        return err_resp
    body = request.get_json(silent=True) or {}
    name = (body.get("name") or "").strip()
    if not name:
        return _err("name é obrigatório", 422)
    try:
        points_required = int(body["points_required"])
        if points_required <= 0:
            raise ValueError()
    except (KeyError, ValueError, TypeError):
        return _err("points_required deve ser inteiro positivo", 422)

    target_audience = body.get("target_audience", ["client"])
    if not isinstance(target_audience, list):
        target_audience = [target_audience]

    conn = _db()
    try:
        with conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("""
                INSERT INTO public.rewards
                    (name, description, points_required, reward_type, benefit_value,
                     target_audience, stock, valid_until, icon, image_url, is_active)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                RETURNING id, created_at
            """, (
                name,
                body.get("description", ""),
                points_required,
                body.get("reward_type", "gift"),
                body.get("benefit_value") or None,
                target_audience,
                body.get("stock") or None,
                body.get("valid_until") or None,
                body.get("icon", "🎁"),
                # A foto da recompensa: o admin faz upload em /rewards/upload-image
                # e manda a URL aqui. Sem esta coluna no INSERT a imagem era
                # descartada silenciosamente e a recompensa saía só com o emoji.
                body.get("image_url") or None,
                bool(body.get("is_active", True)),
            ))
            row = cur.fetchone()
            return _ok({"id": str(row["id"]),
                        "created_at": row["created_at"].isoformat(),
                        "message": "Recompensa criada com sucesso"}), 201
    except Exception as e:
        current_app.logger.exception("gamification.create_reward failed")
        return _err("db_error", 500, detail=str(e))
    finally:
        try: conn.close()
        except Exception: pass


@gamification_bp.put("/rewards/<reward_id>")
def update_reward(reward_id):
    """PUT /api/gamification/rewards/<id> — editar recompensa (admin)."""
    _, err_resp = _admin_required()
    if err_resp:
        return err_resp
    body = request.get_json(silent=True) or {}
    conn = _db()
    try:
        with conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("SELECT id FROM public.rewards WHERE id = %s", (reward_id,))
            if not cur.fetchone():
                return _err("Recompensa não encontrada", 404)

            fields, params = [], []
            for col in ("name", "description", "reward_type", "icon"):
                if col in body:
                    fields.append(f"{col} = %s"); params.append(body[col])
            # image_url fora do laço: string vazia vira NULL (remover a foto).
            if "image_url" in body:
                fields.append("image_url = %s"); params.append(body["image_url"] or None)
            if "points_required" in body:
                fields.append("points_required = %s"); params.append(int(body["points_required"]))
            if "benefit_value" in body:
                fields.append("benefit_value = %s"); params.append(body["benefit_value"] or None)
            if "target_audience" in body:
                ta = body["target_audience"]
                fields.append("target_audience = %s"); params.append(ta if isinstance(ta, list) else [ta])
            if "stock" in body:
                fields.append("stock = %s"); params.append(body["stock"] or None)
            if "valid_until" in body:
                fields.append("valid_until = %s"); params.append(body["valid_until"] or None)
            if "is_active" in body:
                fields.append("is_active = %s"); params.append(bool(body["is_active"]))
            if not fields:
                return _err("Nenhum campo para atualizar", 422)
            fields.append("updated_at = NOW()")
            params.append(reward_id)
            cur.execute(f"UPDATE public.rewards SET {', '.join(fields)} WHERE id = %s", params)
            return _ok({"message": "Recompensa atualizada com sucesso"})
    except Exception as e:
        current_app.logger.exception("gamification.update_reward failed")
        return _err("db_error", 500, detail=str(e))
    finally:
        try: conn.close()
        except Exception: pass


@gamification_bp.delete("/rewards/<reward_id>")
def delete_reward(reward_id):
    """DELETE /api/gamification/rewards/<id> — excluir recompensa (admin)."""
    _, err_resp = _admin_required()
    if err_resp:
        return err_resp
    conn = _db()
    try:
        with conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("DELETE FROM public.rewards WHERE id = %s RETURNING id", (reward_id,))
            if not cur.fetchone():
                return _err("Recompensa não encontrada", 404)
            return _ok({"message": "Recompensa excluída com sucesso"})
    except Exception as e:
        current_app.logger.exception("gamification.delete_reward failed")
        return _err("db_error", 500, detail=str(e))
    finally:
        try: conn.close()
        except Exception: pass


@gamification_bp.get("/rewards/redemptions")
def list_reward_redemptions():
    """GET /api/gamification/rewards/redemptions — histórico de resgates (admin)."""
    _, err_resp = _admin_required()
    if err_resp:
        return err_resp
    page  = max(int(request.args.get("page", 1)), 1)
    limit = min(max(int(request.args.get("limit", 50)), 1), 200)
    offset = (page - 1) * limit
    status = request.args.get("status")
    conn = _db()
    try:
        with conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            if not _table_exists(cur, "reward_redemptions"):
                return _ok({"items": [], "total": 0, "page": page, "limit": limit})

            conditions, params = [], []
            if status in ("pending", "delivered"):
                conditions.append("rr.status = %s"); params.append(status)
            where_sql = ("WHERE " + " AND ".join(conditions)) if conditions else ""

            cur.execute(f"""
                SELECT rr.id, rr.user_id, rr.user_type, rr.user_name,
                       rr.points_used, rr.status, rr.created_at, rr.delivered_at,
                       r.name AS reward_name, r.reward_type, r.icon
                FROM public.reward_redemptions rr
                LEFT JOIN public.rewards r ON r.id = rr.reward_id
                {where_sql}
                ORDER BY rr.created_at DESC LIMIT %s OFFSET %s
            """, params + [limit, offset])

            rows = []
            for r in cur.fetchall():
                d = dict(r)
                d["id"] = str(d["id"])
                d["user_id"] = str(d["user_id"])
                for ts in ("created_at", "delivered_at"):
                    if d.get(ts) and hasattr(d[ts], "isoformat"):
                        d[ts] = d[ts].isoformat()
                rows.append(d)

            cur.execute(f"SELECT COUNT(*)::int AS c FROM public.reward_redemptions rr {where_sql}", params)
            total = int(cur.fetchone()["c"])
            return _ok({"items": rows, "total": total, "page": page, "limit": limit})
    except Exception as e:
        current_app.logger.exception("gamification.list_reward_redemptions failed")
        return _err("db_error", 500, detail=str(e))
    finally:
        try: conn.close()
        except Exception: pass


@gamification_bp.post("/rewards/<reward_id>/redeem")
def redeem_reward(reward_id):
    """POST /api/gamification/rewards/<id>/redeem — resgatar recompensa.
    user_id/user_type sempre resolvidos a partir do token -- nunca confiar
    no que vem no body, senao qualquer requisicao resgata recompensa em
    nome (e com os pontos) de outra pessoa."""
    body = request.get_json(silent=True) or {}
    user_name = body.get("user_name", "")

    auth_uid, user_type, auth_err = get_user_id_from_token(request.headers.get("Authorization"))
    if auth_err:
        return auth_err
    if user_type not in _PROFILE_TABLE_BY_TYPE:
        return _err("Apenas clientes, restaurantes e entregadores podem resgatar recompensas.", 403)

    conn = _db()
    try:
        with conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            user_id = _own_profile_id(cur, auth_uid, user_type)
            if not user_id:
                return _err("Perfil não encontrado.", 404)

            # 1. Verifica se recompensa existe, está ativa e dentro da validade
            cur.execute("""
                SELECT id, name, points_required, stock, is_active
                FROM public.rewards
                WHERE id = %s
                  AND is_active = TRUE
                  AND (valid_until IS NULL OR valid_until >= CURRENT_DATE)
            """, (reward_id,))
            reward = cur.fetchone()
            if not reward:
                return _err("Recompensa não encontrada ou não disponível", 404)

            points_required = int(reward["points_required"])

            # 2. Verifica pontos do usuário
            cur.execute("SELECT total_points FROM public.user_points WHERE user_id = %s", (user_id,))
            up = cur.fetchone()
            user_pts = int(up["total_points"]) if up else 0

            if user_pts < points_required:
                return _err(
                    f"Pontos insuficientes. Você tem {user_pts} ponto(s), precisa de {points_required}.",
                    400
                )

            # 3. Verifica e debita estoque (atomicamente)
            if reward["stock"] is not None:
                cur.execute("""
                    UPDATE public.rewards SET stock = stock - 1, updated_at = NOW()
                    WHERE id = %s AND stock > 0 RETURNING stock
                """, (reward_id,))
                if not cur.fetchone():
                    return _err("Estoque esgotado", 400)

            # 4. Debita pontos atomicamente
            cur.execute("""
                UPDATE public.user_points
                SET total_points = total_points - %s, last_updated = NOW()
                WHERE user_id = %s AND total_points >= %s
                RETURNING total_points
            """, (points_required, user_id, points_required))
            row = cur.fetchone()
            if not row:
                return _err("Pontos insuficientes (race condition)", 400)
            new_balance = int(row["total_points"])

            # Recalcula nível/progresso após o débito. Sem isto, o saldo caía mas
            # current_level e points_to_next_level continuavam com o valor de
            # antes do resgate — a tela mostrava a barra de progresso parada,
            # dando a impressão de que nada tinha sido descontado.
            lvl, to_next = _compute_level(cur, new_balance)
            cur.execute("""
                UPDATE public.user_points
                   SET current_level = %s, points_to_next_level = %s
                 WHERE user_id = %s
            """, (lvl, to_next, user_id))

            # 5. Registra no histórico de pontos
            cur.execute("""
                INSERT INTO public.points_history
                    (id, user_id, points_earned, points_type, description)
                VALUES (gen_random_uuid(), %s, %s, 'reward_redeem', %s)
            """, (user_id, -points_required, f"Resgate: {reward['name']}"))

            # 6. Cria registro de resgate
            cur.execute("""
                INSERT INTO public.reward_redemptions
                    (user_id, reward_id, user_type, user_name, points_used, status)
                VALUES (%s, %s, %s, %s, %s, 'pending')
                RETURNING id
            """, (user_id, reward_id, user_type, user_name, points_required))
            redemption_id = str(cur.fetchone()["id"])

            return _ok({
                "message": "Resgate solicitado! Em breve você receberá mais informações.",
                "redemption_id": redemption_id,
                "points_used": points_required,
                "new_balance": new_balance,
            })
    except Exception as e:
        current_app.logger.exception("gamification.redeem_reward failed")
        return _err("db_error", 500, detail=str(e))
    finally:
        try: conn.close()
        except Exception: pass


@gamification_bp.get("/rewards/my-redemptions")
def my_redemptions():
    """GET /api/gamification/rewards/my-redemptions — resgates do usuário logado.

    Alimenta a seção "Meus resgates" na tela do Clube dos 3 apps: o que foi
    resgatado, quantos pontos custou e em que pé está (pendente/entregue/
    recusado). Sem isso o usuário resgatava e não tinha onde acompanhar.
    O user_id vem SEMPRE do token — nunca da URL/body.
    """
    auth_uid, user_type, auth_err = get_user_id_from_token(request.headers.get("Authorization"))
    if auth_err:
        return auth_err
    if user_type not in _PROFILE_TABLE_BY_TYPE:
        return _err("Tipo de usuário sem resgates.", 403)

    limit = min(max(int(request.args.get("limit", 20)), 1), 100)
    conn = _db()
    try:
        with conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            if not _table_exists(cur, "reward_redemptions"):
                return _ok({"items": [], "total": 0})

            user_id = _own_profile_id(cur, auth_uid, user_type)
            if not user_id:
                return _err("Perfil não encontrado.", 404)

            # LEFT JOIN: recompensa excluída (ON DELETE SET NULL) não pode sumir
            # com o histórico do resgate — cai no nome guardado/"Recompensa".
            cur.execute("""
                SELECT rr.id, rr.points_used, rr.status, rr.created_at, rr.delivered_at,
                       COALESCE(r.name, 'Recompensa') AS reward_name,
                       r.description AS reward_description,
                       r.icon, r.image_url
                  FROM public.reward_redemptions rr
                  LEFT JOIN public.rewards r ON r.id = rr.reward_id
                 WHERE rr.user_id = %s
                 ORDER BY rr.created_at DESC
                 LIMIT %s
            """, (user_id, limit))

            items = []
            for r in cur.fetchall():
                d = dict(r)
                d["id"] = str(d["id"])
                d["points_used"] = int(d["points_used"] or 0)
                for ts in ("created_at", "delivered_at"):
                    if d.get(ts) and hasattr(d[ts], "isoformat"):
                        d[ts] = d[ts].isoformat()
                items.append(d)

            return _ok({"items": items, "total": len(items)})
    except Exception as e:
        current_app.logger.exception("gamification.my_redemptions failed")
        return _err("db_error", 500, detail=str(e))
    finally:
        try: conn.close()
        except Exception: pass


@gamification_bp.patch("/rewards/redemptions/<redemption_id>/deliver")
def mark_redemption_delivered(redemption_id):
    """PATCH /api/gamification/rewards/redemptions/<id>/deliver — marcar como entregue (admin).
    Só vale para resgates pendentes (não reabre um já recusado/entregue)."""
    _, err_resp = _admin_required()
    if err_resp:
        return err_resp
    conn = _db()
    try:
        with conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("""
                UPDATE public.reward_redemptions
                SET status = 'delivered', delivered_at = NOW()
                WHERE id = %s AND status = 'pending' RETURNING id
            """, (redemption_id,))
            if not cur.fetchone():
                # Não existe OU não está mais pendente
                cur.execute("SELECT status FROM public.reward_redemptions WHERE id = %s", (redemption_id,))
                row = cur.fetchone()
                if not row:
                    return _err("Resgate não encontrado", 404)
                return _err(f"Só é possível entregar resgates pendentes (status atual: {row['status']}).", 409)
            return _ok({"message": "Marcado como entregue"})
    except Exception as e:
        current_app.logger.exception("gamification.mark_redemption_delivered failed")
        return _err("db_error", 500, detail=str(e))
    finally:
        try: conn.close()
        except Exception: pass


@gamification_bp.patch("/rewards/redemptions/<redemption_id>/reject")
def reject_redemption(redemption_id):
    """PATCH /api/gamification/rewards/redemptions/<id>/reject — recusa um resgate
    PENDENTE, DEVOLVE os pontos ao usuário e restaura o estoque (admin).
    Body opcional: {"reason": str}. Tudo numa transação."""
    _, err_resp = _admin_required()
    if err_resp:
        return err_resp
    body = request.get_json(silent=True) or {}
    reason = (body.get("reason") or "").strip()
    conn = _db()
    try:
        with conn, conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            # 1. Trava o resgate e valida o estado (não pode recusar 2x)
            cur.execute("""
                SELECT rr.id, rr.user_id, rr.reward_id, rr.points_used, rr.status,
                       r.name AS reward_name
                  FROM public.reward_redemptions rr
             LEFT JOIN public.rewards r ON r.id = rr.reward_id
                 WHERE rr.id = %s
                 FOR UPDATE OF rr
            """, (redemption_id,))
            red = cur.fetchone()
            if not red:
                return _err("Resgate não encontrado", 404)
            if red["status"] != "pending":
                return _err(f"Só é possível recusar resgates pendentes (status atual: {red['status']}).", 409)

            points = int(red["points_used"] or 0)
            user_id = red["user_id"]

            # 2. Devolve os pontos e recalcula o nível
            cur.execute("""
                UPDATE public.user_points
                   SET total_points = total_points + %s, last_updated = NOW()
                 WHERE user_id = %s
                RETURNING total_points
            """, (points, user_id))
            up = cur.fetchone()
            if up:
                lvl, to_next = _compute_level(cur, int(up["total_points"]))
                cur.execute("""
                    UPDATE public.user_points SET current_level=%s, points_to_next_level=%s
                     WHERE user_id=%s
                """, (lvl, to_next, user_id))

            # 3. Restaura o estoque (se a recompensa controla estoque)
            if red["reward_id"]:
                cur.execute("""
                    UPDATE public.rewards
                       SET stock = stock + 1, updated_at = NOW()
                     WHERE id = %s AND stock IS NOT NULL
                """, (red["reward_id"],))

            # 4. Registra o estorno no histórico de pontos
            desc = f"Estorno do resgate: {red['reward_name'] or 'recompensa'}"
            if reason:
                desc += f" ({reason})"
            cur.execute("""
                INSERT INTO public.points_history
                    (id, user_id, points_earned, points_type, description)
                VALUES (gen_random_uuid(), %s, %s, 'reward_refund', %s)
            """, (user_id, points, desc))

            # 5. Marca como recusado
            cur.execute("UPDATE public.reward_redemptions SET status = 'rejected' WHERE id = %s", (redemption_id,))

            return _ok({"message": "Resgate recusado e pontos devolvidos.", "points_refunded": points})
    except Exception as e:
        current_app.logger.exception("gamification.reject_redemption failed")
        return _err("db_error", 500, detail=str(e))
    finally:
        try: conn.close()
        except Exception: pass


_REWARD_IMG_BUCKET = "rewards-images"
_REWARD_IMG_ALLOWED = {"jpg", "jpeg", "png", "webp"}
_REWARD_IMG_MAX_BYTES = 2 * 1024 * 1024  # 2 MB


@gamification_bp.post("/rewards/upload-image")
def upload_reward_image():
    """POST /api/gamification/rewards/upload-image — upload de imagem de recompensa (admin)."""
    _, err_resp = _admin_required()
    if err_resp:
        return err_resp

    if "image" not in request.files:
        return _err("Nenhum arquivo enviado (campo 'image')", 400)

    file = request.files["image"]
    if not file or file.filename == "":
        return _err("Arquivo vazio", 400)

    ext = file.filename.rsplit(".", 1)[-1].lower() if "." in file.filename else ""
    if ext not in _REWARD_IMG_ALLOWED:
        return _err(f"Tipo não permitido. Use: {', '.join(_REWARD_IMG_ALLOWED)}", 400)

    file.seek(0, os.SEEK_END)
    size = file.tell()
    file.seek(0)
    if size > _REWARD_IMG_MAX_BYTES:
        return _err("Arquivo muito grande. Máximo: 2 MB", 400)

    unique_name = f"reward_{uuid.uuid4().hex}_{int(datetime.now().timestamp())}.{ext}"
    content_type = "image/jpeg" if ext == "jpg" else f"image/{ext}"

    try:
        file_content = file.read()
        # utils/storage: chave de serviço explícita. Este bucket também não
        # tem política de INSERT — ver o cabeçalho de utils/storage.py.
        _url_direta = storage_upload(_REWARD_IMG_BUCKET, unique_name,
                                     file_content, content_type=content_type)

        # Os três `hasattr` que existiam aqui adivinhavam o formato que
        # `get_public_url` devolve em cada versão da biblioteca (objeto com
        # .data, com .publicURL, ou string), com um quarto caminho montando a
        # URL na mão. Nada disso é necessário: utils/storage devolve a URL
        # pronta, e ela é montada exatamente como o fallback fazia.
        return _ok({"url": _url_direta, "filename": unique_name})
    except Exception as e:
        current_app.logger.exception("gamification.upload_reward_image failed")
        return _err("Erro ao fazer upload da imagem", 500, detail=str(e))
