# src/scheduler.py
"""
Daily payout scheduler for Inksa Delivery.

Runs process_automatic_payouts() every day at 06:00 America/Sao_Paulo.

Concurrency safety (Render multi-dyno):
  Uses pg_try_advisory_lock so only one instance processes payouts
  even when multiple dynos fire the job simultaneously.
"""
import datetime as _dt
import logging
import os

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

logger = logging.getLogger(__name__)

# Arbitrary fixed key for the pg advisory lock (must be the same across all dynos)
_PAYOUT_LOCK_KEY = 7_777_777_777

_scheduler: BackgroundScheduler | None = None

# Quanto tempo sem heartbeat até considerarmos que NÃO TEM NINGUÉM na loja.
# Uma constante só, usada pelos DOIS jobs que dependem disso (_apply_opening_
# hours_job e _close_stale_restaurants_job) — se cada um tiver o seu número,
# eles divergem e a loja fica num estado que nenhum dos dois explica.
# O painel do parceiro pinga a cada 4 min enquanto estiver aberto.
#
# ⚠️ No app Android com a tela apagada o timer do webview estrangula e o ping
# PARA — e era isso que fechava a loja de quem estava ali, com o painel aberto,
# só sem tocar na tela. Com 45 min o tablet no balcão perdia a loja em menos de
# uma hora de movimento parado; o dono voltava e não entendia por quê.
#
# 150 min (2h30) são ~37 pings perdidos. Decidido em 12/12/2026, junto com o
# aviso que o painel passou a mostrar quando a loja abre — o parceiro agora SABE
# que precisa manter o painel de pé, o que é o que torna a folga larga aceitável.
#
# 🔑 Este número é servido pro app em /api/public/app-config
# (`store_stale_minutes`), pro texto na tela e a regra real não divergirem.
# Mudou aqui, muda na tela sozinho.
MINUTOS_SEM_SINAL_PARA_FECHAR = 150

# Quanto tempo um pedido pode ficar em 'awaiting_payment' antes do sistema ir
# atrás do desfecho dele no gateway.
MINUTOS_PARA_EXPIRAR_PAGAMENTO = 30

# ---------------------------------------------------------------------------
# Scheduled job
# ---------------------------------------------------------------------------

def _run_payouts_job() -> None:
    """Entry point executed by APScheduler at 06:00 BRT every day."""
    from .utils.helpers import get_db_connection
    from .logic.payout_processor import process_automatic_payouts

    logger.info("[SCHEDULER] Starting daily payout job")
    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            logger.error("[SCHEDULER] Cannot connect to DB — job aborted")
            return

        # Acquire session-level advisory lock to prevent concurrent runs
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", (_PAYOUT_LOCK_KEY,))
            acquired = cur.fetchone()[0]

        if not acquired:
            logger.info("[SCHEDULER] Lock held by another instance — skipping this run")
            return

        try:
            result = process_automatic_payouts(conn)
            logger.info(
                "[SCHEDULER] Payouts done: %d created, cycles=%s",
                result.get("total_payouts", 0),
                result.get("cycles_processed", []),
            )
        finally:
            # Always release the session-level lock before closing the connection
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_advisory_unlock(%s)", (_PAYOUT_LOCK_KEY,))
            except Exception:
                pass

    except Exception:
        logger.exception("[SCHEDULER] Unhandled error in payout job")
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Expire pending payments job
# ---------------------------------------------------------------------------


def _desativar_cupons_vencidos_job() -> None:
    """Desliga `is_active` de cupom cuja `valid_until` ja passou.

    O cliente NUNCA conseguiu usar um cupom vencido: `evaluate_coupon` barra
    com "Este cupom expirou", e /disponiveis nem lista. O estrago era outro,
    e so de informacao: `is_active` ficava `true` para sempre, entao o painel
    do parceiro e o do admin mostravam como ATIVO um cupom morto, e qualquer
    contagem de "cupons no ar" saia inflada. Em 23/12/2026 isso quase virou
    propaganda: o post do Instagram ia prometer "4 cupons" quando um deles era
    da Mister e tinha vencido em 30/10.

    Nao e faxina de banco: e fazer a tela dizer a verdade. Por isso mexe so em
    cupom com data VENCIDA -- cupom sem `valid_until` nao vence, e esgotado por
    `max_uses` continua ligado de proposito, porque o dono pode aumentar o teto
    e seguir usando o mesmo codigo.

    ⚠️ Quem estender a `valid_until` para o futuro tem o cupom RELIGADO pelas
    rotas de edicao (coupons_routes). Sem isso, este job seria uma armadilha:
    o dono mudaria a data, veria o cupom salvo e ele seguiria morto.
    """
    from .utils.helpers import get_db_connection

    conn = get_db_connection()
    if not conn:
        logger.warning("[SCHEDULER] Cupons vencidos: banco indisponivel")
        return
    try:
        with conn, conn.cursor() as cur:
            cur.execute("""
                UPDATE public.coupons
                   SET is_active = FALSE, updated_at = NOW()
                 WHERE is_active
                   AND valid_until IS NOT NULL
                   AND valid_until < NOW()
                RETURNING code
            """)
            desligados = [r[0] for r in cur.fetchall()]
        if desligados:
            logger.info("[SCHEDULER] Cupons vencidos desativados (%d): %s",
                        len(desligados), ", ".join(desligados[:20]))
    except Exception as e:
        logger.error("[SCHEDULER] Falha ao desativar cupons vencidos: %s", e, exc_info=True)
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _expire_pending_payments_job() -> None:
    """Resolve pedidos parados em 'awaiting_payment' há mais de 30 minutos.

    ⚠️ NÃO cancela às cegas: antes, PERGUNTA pro Asaas se a cobrança foi paga.

    Por que isso existe (02/12/2026, pedido #1030): o webhook era o ÚNICO
    caminho capaz de aprovar um pagamento. Webhook perdido — ou evento não
    assinado no painel do Asaas — deixava o pedido preso pra sempre, com o
    cliente possivelmente cobrado e a loja sem saber que vendeu. E este job
    cancelaria justamente esse pedido, apagando a venda e o dinheiro junto.
    O `get_payment()` do Asaas já existia no código, sem nenhum chamador.

    Agora, pedido a pedido:
      • pago no Asaas        -> aprova (a MESMA função que o webhook usa)
      • em análise de risco  -> não mexe, espera o Asaas decidir
      • resto / sem cobrança -> cancela por timeout, como antes

    O cancelamento em bloco saiu porque cada pedido agora tem desfecho próprio.

    ⚠️ FALA COM O BANCO PELA CONEXÃO DIRETA, como todos os outros jobs deste
    arquivo. Até 02/12/2026 este era o ÚNICO que montava o próprio cliente
    PostgREST a partir de variáveis de ambiente — caminho que mais ninguém
    exercita. Se a chave estiver sem permissão (ja aconteceu neste projeto, em
    10/07/2026), o SELECT volta VAZIO em silêncio e o job parece saudável
    enquanto não faz nada. Para código que decide dinheiro, caminho não
    comprovado é risco sem contrapartida: aqui não tem nada que o PostgREST
    fizesse melhor que o SQL.
    """
    from .utils.helpers import get_db_connection

    # Esta linha é o recibo de que o job RODOU. Até 02/12/2026 não dava pra
    # saber: 'payment_timeout' nunca apareceu uma vez no banco, e não havia
    # como distinguir "nunca teve pedido parado" de "o job nunca rodou".
    logger.info("[SCHEDULER] Expiração/reconciliação de pagamentos: iniciando")
    aprovados = cancelados = esperando = 0
    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            logger.error("[SCHEDULER] Sem conexao ao banco — reconciliacao abortada")
            return
        import psycopg2.extras
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            # ⚠️ NOW() do Postgres, não o relógio do Python: o corte é do mesmo
            # lado em que o dado mora, sem conversão de fuso nem serialização
            # de data no meio.
            cur.execute(
                """SELECT * FROM orders
                    WHERE status = 'awaiting_payment'
                      AND created_at < NOW() - make_interval(mins => %s)""",
                (MINUTOS_PARA_EXPIRAR_PAGAMENTO,),
            )
            parados = [dict(r) for r in cur.fetchall()]
        # Fecha a transação de LEITURA antes do laço. O laço conversa com o
        # Asaas por HTTP, e cada pergunta pode levar segundos: segurar uma
        # transação aberta durante isso é "idle in transaction" e prende
        # conexão do pool à toa. Os cancelamentos abrem a sua depois.
        conn.commit()
        if not parados:
            logger.info("[SCHEDULER] Nenhum pedido parado para resolver")
            return
        logger.info("[SCHEDULER] %d pedido(s) parado(s) para resolver", len(parados))

        from .utils import asaas
        from .routes.payment import (aprovar_pedido_asaas, ASAAS_STATUS_PAGOS,
                                     ASAAS_STATUS_INDEFINIDOS)

        for pedido in parados:
            pid = pedido.get("id")
            numero = pedido.get("numero")
            txid = pedido.get("id_transacao_mp")
            provider = (pedido.get("payment_provider") or "").lower()

            # Só o Asaas sabemos consultar. Pedido de outro provedor (ou sem
            # cobrança criada) segue a regra antiga: vence e cancela.
            status_asaas = None
            if provider == "asaas" and txid and asaas.is_configured():
                try:
                    ok, dados = asaas.get_payment(txid)
                    if ok:
                        status_asaas = (dados.get("status") or "").upper()
                    elif dados.get("_http_status") == 404:
                        # A cobrança NÃO EXISTE no Asaas. Isso é RESPOSTA, não
                        # falha: sem cobrança não houve pagamento, então o
                        # pedido pode vencer normalmente (cai no cancelamento
                        # lá embaixo). Visto de verdade no #1030 (02/12/2026):
                        # o pedido guardava `pay_0_0aumrwl7zxq6u0` e essa
                        # cobrança não estava na conta. Sem esta saída o
                        # pedido ficaria preso PRA SEMPRE, porque o ramo de
                        # baixo (dúvida) nunca cancela.
                        status_asaas = "NAO_EXISTE_NO_ASAAS"
                        logger.warning(
                            "[SCHEDULER] Pedido #%s: cobrança %s não existe no Asaas — vai vencer",
                            numero, txid)
                    else:
                        # Não deu pra perguntar. NÃO cancela por dúvida: um
                        # timeout de rede não pode apagar uma venda paga.
                        logger.warning(
                            "[SCHEDULER] Pedido #%s: Asaas não respondeu (%s) — deixando parado",
                            numero, dados)
                        esperando += 1
                        continue
                except Exception:
                    logger.exception(
                        "[SCHEDULER] Pedido #%s: erro ao consultar o Asaas — deixando parado", numero)
                    esperando += 1
                    continue

            if status_asaas in ASAAS_STATUS_PAGOS:
                # Pago e ninguém soube. É exatamente o caso que este job
                # existia pra destruir e agora resgata.
                try:
                    if aprovar_pedido_asaas(pedido, txid, origem="reconciliacao"):
                        aprovados += 1
                        logger.warning(
                            "[SCHEDULER] 🎉 Pedido #%s estava PAGO (%s) e preso em awaiting_payment "
                            "— aprovado pela reconciliação. Webhook não chegou.",
                            numero, status_asaas)
                except Exception:
                    logger.exception(
                        "[SCHEDULER] Pedido #%s: falha ao aprovar na reconciliação", numero)
                continue

            if status_asaas in ASAAS_STATUS_INDEFINIDOS:
                esperando += 1
                logger.info(
                    "[SCHEDULER] Pedido #%s em %s no Asaas — não cancela, aguarda decisão",
                    numero, status_asaas)
                continue

            # O `AND status = 'awaiting_payment'` é trava, não enfeite: entre a
            # leitura lá em cima e esta linha o cliente pode ter pago ou
            # cancelado. Se mudou, este UPDATE não pega nada — que é o certo.
            with conn.cursor() as _ccur:
                _ccur.execute(
                    """UPDATE orders
                          SET status = 'cancelled',
                              cancellation_reason = 'payment_timeout'
                        WHERE id = %s AND status = 'awaiting_payment'""",
                    (str(pid),),
                )
                _pegou = _ccur.rowcount
            conn.commit()
            if _pegou:
                cancelados += 1
                logger.info("[SCHEDULER] Pedido #%s cancelado por timeout (Asaas: %s)",
                            numero, status_asaas or "não consultado")
            else:
                logger.info("[SCHEDULER] Pedido #%s mudou de estado no meio — nao cancelado",
                            numero)

        logger.info(
            "[SCHEDULER] Pagamentos resolvidos: %d aprovado(s), %d cancelado(s), %d aguardando",
            aprovados, cancelados, esperando)
    except Exception:
        logger.exception("[SCHEDULER] Erro no job de expiração de pagamentos")
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


def _prealerta_entregador_job() -> None:
    """Chama entregador quando há carrinho em andamento e ninguém online.

    O trabalho todo mora em utils/acordar_entregador.py, inclusive o porquê de
    a rota do frete só anotar e este job é que enviar. Aqui fica só o laço.

    Calado quando não há nada: este job roda 720 vezes por dia e quase sempre
    volta na primeira linha. Logar cada passagem afogaria o log do Render.
    """
    try:
        from .utils.acordar_entregador import despachar_prealerta
        r = despachar_prealerta()
        if r.get("enviados"):
            logger.info("[SCHEDULER] Pre-alerta: %s", r)
    except Exception:
        logger.exception("[SCHEDULER] Erro no pre-alerta de entregador")


def _carrinho_abandonado_job() -> None:
    """Lembrete de carrinho parado. Ver src/logic/carrinho_abandonado.py.

    A cada 10 min e nao a cada 1: o corte (20 min por padrao) ja define QUANDO
    a pessoa entra na fila; rodar mais vezes so consultaria o banco a toa. Com
    10 min o atraso maximo entre "virou candidato" e "recebeu" e de 10 min, o
    que num lembrete de 20 min e irrelevante.
    """
    try:
        from .logic.carrinho_abandonado import executar
        r = executar()
        if r.get("enviados"):
            logger.info("[CARRINHO] %s", r)
    except Exception:
        logger.exception("[CARRINHO] job falhou")


def _monitor_job() -> None:
    """Verificacao horaria de saude. Ver src/logic/monitor.py.

    Envolvido em try/except proprio: o monitor NUNCA pode derrubar o
    agendador. Um monitor que mata os outros jobs seria pior que nao ter
    monitor — o job de repasse e o de expirar pagamento valem mais que ele.
    """
    try:
        from .logic.monitor import executar_monitor
        r = executar_monitor()
        logger.info("[MONITOR] %d alerta(s), %d enviado(s)",
                    r.get("alertas", 0), r.get("enviados", 0))
    except Exception:
        logger.exception("[MONITOR] job falhou")


# ---------------------------------------------------------------------------
# Abertura automatica por horario de funcionamento
# ---------------------------------------------------------------------------

_WEEKDAY_KEYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def _is_within_hours(opening_hours, now) -> bool:
    """True se `now` (datetime local) cai dentro do horario configurado para o dia.

    Formato esperado de opening_hours:
      { "mon": {"enabled": true, "open": "18:00", "close": "23:00",
                "open2": "11:00", "close2": "13:30"}, ... }
    Suporta intervalos que cruzam a meia-noite (close < open).

    TURNO PARTIDO (open2/close2), 09/10/2026: so havia UMA janela por dia, e
    almoco + jantar e o padrao da maioria dos restaurantes daqui. O Burguer
    Recanto anuncia 11:00-13:30 e 18:00-23:00 no proprio Instagram, mas no
    cadastro so cabia uma — entao a loja com o maior cardapio da plataforma
    ficava invisivel no almoco inteiro. Os dois campos novos sao OPCIONAIS:
    cadastro sem eles se comporta exatamente como antes.
    """
    if not isinstance(opening_hours, dict):
        return False
    day = _WEEKDAY_KEYS[now.weekday()]
    today = opening_hours.get(day)
    # Verifica tambem o dia anterior para intervalos que cruzam a meia-noite
    prev = opening_hours.get(_WEEKDAY_KEYS[(now.weekday() - 1) % 7])
    cur_min = now.hour * 60 + now.minute

    def _parse(hhmm):
        try:
            h, m = str(hhmm).split(":")
            return int(h) * 60 + int(m)
        except Exception:
            return None

    def _janela(o, c, so_madrugada):
        """`so_madrugada` = estamos olhando a configuracao de ONTEM.

        Nesse caso so vale a sobra depois da meia-noite. Janela que abre e
        fecha no mesmo dia (c > o) ja terminou ontem e NAO pode casar hoje —
        senao o horario de ontem reaparece hoje no mesmo horario de relogio.
        Era por isso que uma loja com sabado desabilitado aparecia aberta no
        sabado a noite: a janela de sexta casava pelo caminho do dia anterior.
        """
        if o is None or c is None:
            return False
        if c > o:
            return False if so_madrugada else (o <= cur_min < c)
        # cruza a meia-noite
        return cur_min < c if so_madrugada else cur_min >= o

    def _check(slot, so_madrugada=False):
        if not isinstance(slot, dict) or not slot.get("enabled"):
            return False
        if _janela(_parse(slot.get("open")), _parse(slot.get("close")),
                   so_madrugada):
            return True
        # Segunda janela do dia (almoco). Ausente na maioria dos cadastros, e
        # quando ausente nao muda nada.
        return _janela(_parse(slot.get("open2")), _parse(slot.get("close2")),
                       so_madrugada)
    return _check(today) or _check(prev, so_madrugada=True)


# Teto de avisos de "sua loja não abriu": UM por loja por dia.
#
# Diferente do aviso de virada que isto substituiu, "está no horário e não
# abriu" é um ESTADO, e o job passa por ele a cada 5 minutos — num expediente
# de 12 h seriam ~150 pushes pro mesmo parceiro. Daí o teto.
#
# ⚠️ Vive em MEMÓRIA do processo: reinício do Render zera e o parceiro pode
# levar um segundo aviso no mesmo dia. É o pior caso, e é barato. Tabela só
# pra isso não se paga — e platform_settings tem a armadilha das duas listas.
# 🔑 05/12/2026 — o teto saiu da memória e virou o UNIQUE de
# `partner_push_log`. Dois motivos:
#
# 1. O dicionário zerava a cada deploy. Três deploys no mesmo dia = três
#    pushes iguais pro mesmo parceiro, e o comentário acima tratava isso como
#    "pior caso barato". Não é: push repetido é como se desinstala um app.
# 2. Não havia registro NENHUM de aviso ao parceiro em lugar nenhum. O
#    `push_campaign_log` só guarda rifa/cart/coupon (e a FK dele aponta pra
#    client_profiles, então não cabe restaurante). Quando a Me Mimei passou a
#    sexta inteira fechada dentro do horário dela, não deu pra responder a
#    pergunta mais simples: "o aviso chegou a sair?".
MINUTOS_PRE_AVISO_DE_ABERTURA = 20


def _reserva_aviso(restaurant_id, agora, tipo, motivo=None, janela="") -> str:
    """Reserva o direito de mandar UM aviso. Devolve o id do registro, ou None.

    O teto é o índice único (restaurant_id, tipo, dia, janela): quem consegue
    inserir, manda. É atômico, sobrevive a reinício e fica medível depois.

    `janela` entra na chave porque loja de turno partido abre duas vezes no
    mesmo dia — a Burguer recanto abre 11:00 e 18:29. Teto só por dia mataria
    justamente o pré-aviso do jantar.

    Reserva ANTES de enviar, de propósito: se o envio falhar, o aviso não é
    reinsistido a cada rodada — que é o que o teto existe pra impedir.

    Fail-closed: sem banco, não dispara. Melhor um aviso a menos do que uma
    enxurrada sem livro-razão.
    """
    from .utils.helpers import get_db_connection
    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            logger.error("[AVISO] Sem conexao — aviso de %s nao reservado", restaurant_id)
            return None
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO partner_push_log
                       (restaurant_id, tipo, motivo, janela, dia)
                   VALUES (%s, %s, %s, %s, %s)
                   ON CONFLICT (restaurant_id, tipo, dia, janela) DO NOTHING
                   RETURNING id""",
                (str(restaurant_id), tipo, motivo, janela, agora.date()),
            )
            linha = cur.fetchone()
        conn.commit()
        return str(linha[0]) if linha else None
    except Exception:
        logger.exception("[AVISO] Falha ao reservar aviso de %s", restaurant_id)
        return None
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


def _marca_entregue(log_id) -> None:
    """Confirma no livro-razão que o FCM aceitou o push."""
    if not log_id:
        return
    from .utils.helpers import get_db_connection
    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            return
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE partner_push_log SET entregue = true WHERE id = %s",
                (log_id,),
            )
        conn.commit()
    except Exception:
        logger.exception("[AVISO] Falha ao marcar entrega de %s", log_id)
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


def _proxima_abertura_hoje(opening_hours, now):
    """(minutos até a próxima abertura de hoje, "HH:MM"), ou (None, None).

    Olha as DUAS janelas do dia (`open` e `open2`). Só enxerga para frente:
    passado não interessa, e dia desabilitado nunca abre.
    """
    if not isinstance(opening_hours, dict):
        return (None, None)
    slot = opening_hours.get(_WEEKDAY_KEYS[now.weekday()])
    if not isinstance(slot, dict) or not slot.get("enabled"):
        return (None, None)
    agora_min = now.hour * 60 + now.minute
    melhor = None
    for chave in ("open", "open2"):
        hhmm = slot.get(chave)
        if not hhmm:
            continue
        try:
            h, m = str(hhmm).split(":")
            abre = int(h) * 60 + int(m)
        except Exception:
            continue
        falta = abre - agora_min
        if falta > 0 and (melhor is None or falta < melhor[0]):
            melhor = (falta, str(hhmm))
    return melhor if melhor else (None, None)


def _janela_atual(opening_hours, now) -> str:
    """"HH:MM" da abertura do turno em que estamos AGORA, ou "" se fora dele.

    Serve de chave do teto diário de avisos: identifica o turno, não o dia.
    Só olha janelas que começam e terminam no mesmo dia — para uma que cruza
    a meia-noite devolve o `open` dela, que é o que identifica o turno.
    """
    if not isinstance(opening_hours, dict):
        return ""
    slot = opening_hours.get(_WEEKDAY_KEYS[now.weekday()])
    if not isinstance(slot, dict) or not slot.get("enabled"):
        return ""
    agora_min = now.hour * 60 + now.minute
    for chave_o, chave_c in (("open", "close"), ("open2", "close2")):
        o, c = slot.get(chave_o), slot.get(chave_c)
        if not o or not c:
            continue
        try:
            oh, om = str(o).split(":")
            ch, cm = str(c).split(":")
            abre, fecha = int(oh) * 60 + int(om), int(ch) * 60 + int(cm)
        except Exception:
            continue
        dentro = (abre <= agora_min < fecha) if fecha > abre else (agora_min >= abre)
        if dentro:
            return str(o)
    return ""


def _apply_opening_hours_job() -> None:
    """A cada poucos minutos, abre/fecha restaurantes com hours_auto ligado.

    ⚠️ O horário SOZINHO não ABRE mais a loja. Abrir exige o painel do parceiro
    dando sinal de vida (heartbeat recente). O heartbeat **só pesa pra abrir**:
    loja já aberta dentro do horário NÃO é fechada por falta de sinal.

    A assimetria é o ponto. Fechar quem está aberto custa venda de quem ESTÁ
    trabalhando — na primeira hora desta mudança, em 02/12, a versão simétrica
    derrubou a Me Mimei às 21:28, aberta e atendendo até as 23h, só porque o
    painel passou 52 min sem pingar (o celular estrangula o timer do webview
    com a tela apagada). Já NÃO abrir quem nunca apareceu não custa nada.

    Por que mudou (02/12/2026): a Mister fast-food estava com hours_auto e
    apareceu ABERTA na vitrine por horário enquanto o painel dela não dava
    sinal havia 32 horas. O cliente pediu, pagou R$45 no cartão, esperou 33
    minutos, ninguém aceitou e ele cancelou. Loja aberta no site e ninguém
    atrás do balcão é pior que loja fechada: a fechada não cobra do cliente.

    Reparar que o job irmão (_close_stale_restaurants_job) JÁ fechava loja sem
    sinal — mas pulava de propósito as de hours_auto, "porque o job de horário
    cuida". O job de horário não cuidava: ele só olhava o relógio. Era um ponto
    cego entre os dois, e ninguém era dono dele.

    Fechar continua sendo só pelo relógio: fora do horário, fecha sempre — e
    essa é a ÚNICA coisa que fecha uma loja de hours_auto.
    """
    from datetime import datetime
    try:
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo(os.environ.get("SCHEDULER_TIMEZONE", "America/Sao_Paulo")))
    except Exception:
        now = datetime.now()

    from .utils.helpers import get_db_connection
    conn = None
    pre_avisos = []
    try:
        conn = get_db_connection()
        if not conn:
            logger.error("[HOURS] Sem conexao ao banco — job abortado")
            return
        import psycopg2.extras
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(
                """SELECT rp.id, rp.restaurant_name, rp.is_open, rp.opening_hours,
                          NULLIF(TRIM(rp.fcm_token),'') AS fcm_token,
                          (rp.last_heartbeat IS NOT NULL
                           AND rp.last_heartbeat > NOW() - make_interval(mins => %s)) AS presente,
                          (rp.latitude IS NOT NULL AND rp.longitude IS NOT NULL
                           AND EXISTS (SELECT 1 FROM menu_items mi
                                        WHERE mi.restaurant_id = rp.id
                                          AND COALESCE(mi.is_available, TRUE))) AS ficaria_visivel
                     FROM restaurant_profiles rp
                    WHERE rp.hours_auto = true""",
                (MINUTOS_SEM_SINAL_PARA_FECHAR,),
            )
            rows = cur.fetchall()
            changed = 0
            barradas = 0
            for r in rows:
                no_horario = _is_within_hours(r["opening_hours"], now)
                presente = bool(r["presente"])
                ja_aberta = bool(r["is_open"])

                # ⚠️ O HEARTBEAT SÓ PESA PRA ABRIR. Loja já aberta dentro do
                # horário NÃO é fechada por falta de sinal.
                #
                # A primeira versão disto (02/12, mesma noite) fechava nos dois
                # sentidos, e em menos de uma hora derrubou a Me Mimei às 21:28
                # — aberta, atendendo até as 23h, painel 52 min sem pingar. O
                # celular do parceiro estrangula o timer do webview quando a
                # tela apaga, então "sem sinal" não quer dizer "sem ninguém".
                #
                # Fechar quem está aberto custa venda de quem ESTÁ trabalhando.
                # Não abrir quem nunca apareceu não custa nada — e resolve o
                # caso que motivou tudo: a Mister só estava aberta porque o
                # relógio a abriu. Travando a abertura, ela fecha no fim do
                # expediente e não reabre mais sozinha.
                if not no_horario:
                    should_open = False       # fora do horário: relógio fecha, sempre
                elif ja_aberta:
                    should_open = True        # já aberta no horário: não se mexe
                else:
                    should_open = presente    # ABRIR exige painel vivo

                # ── PRÉ-AVISO DE ABERTURA (05/12/2026) ──────────────────────
                # O aviso que já existia (_avisar_lojas_fora_do_ar_job) só fala
                # com quem está DENTRO do horário — ou seja, só depois que a
                # loja já está invisível, com a cozinha no fogo. Para um
                # problema de ABERTURA o momento útil é antes.
                #
                # O caso que pagou por isto: sexta 05/12, Burguer recanto abre
                # 18:29 no automático, painel 825 min sem sinal. Ela não abriu,
                # e o único cliente que o Inksa tinha pedia dela entre 19h e
                # 20h30 — tinha feito 4 pedidos em dois dias.
                #
                # ⚠️ Só avisa quem o aviso RESOLVE: loja que ficaria visível se
                # o painel abrisse. Mandar "abre o painel" pra quem está sem
                # cardápio ou sem coordenada é promessa que não se cumpre, e
                # ensina o parceiro a ignorar o próximo aviso.
                if (not no_horario and not ja_aberta and not presente
                        and r["ficaria_visivel"] and r["fcm_token"]):
                    falta, hhmm = _proxima_abertura_hoje(r["opening_hours"], now)
                    if falta is not None and falta <= MINUTOS_PRE_AVISO_DE_ABERTURA:
                        pre_avisos.append(
                            (r["id"], r["fcm_token"], r["restaurant_name"], hhmm))

                if no_horario and not ja_aberta and not presente:
                    barradas += 1
                    # O AVISO ao parceiro nao mora mais aqui: virou job proprio
                    # (_avisar_lojas_fora_do_ar_job), porque ele vale pra TODA
                    # parceira que nao aparece, e nao so pras de hours_auto.
                    logger.warning(
                        "[HOURS] %s esta no horario mas o painel nao da sinal "
                        "ha mais de %d min — NAO foi aberta",
                        r["restaurant_name"], MINUTOS_SEM_SINAL_PARA_FECHAR)

                if bool(r["is_open"]) != should_open:
                    cur.execute(
                        "UPDATE restaurant_profiles SET is_open = %s WHERE id = %s",
                        (should_open, r["id"]),
                    )
                    changed += 1
            if changed:
                conn.commit()
                logger.info("[HOURS] %d restaurante(s) atualizados por horario", changed)
            if barradas:
                logger.info("[HOURS] %d restaurante(s) no horario porem sem painel aberto", barradas)
    except Exception:
        logger.exception("[HOURS] Erro no job de abertura automatica")
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        pre_avisos = []
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass

    # Envia FORA do bloco do banco: push é rede, e segurar a conexão do pool
    # enquanto se fala com o FCM é o tipo de coisa que derruba o motor.
    if not pre_avisos:
        return
    from .services.notification_service import send_push_notification
    for _rid, _token, _nome, _hhmm in pre_avisos:
        log_id = _reserva_aviso(_rid, now, "store_preopen",
                                motivo="pre_abertura", janela=_hhmm)
        if not log_id:
            continue                      # já avisado nesta janela hoje
        try:
            ok = send_push_notification(
                _token,
                f"Sua loja abre às {_hhmm} ⏰",
                "O painel Inksa está fechado. Abra agora para a loja entrar no "
                "ar na hora — no automático ela só aparece com o painel aberto.",
                {"type": "store_preopen", "abre": _hhmm},
                urgente=True,
                destino="parceiro",
                tag="store_preopen",
            )
            if ok:
                _marca_entregue(log_id)
            logger.info("[PRE-ABERTURA] %s avisada (abre %s) enviado=%s",
                        _nome, _hhmm, ok)
        except Exception:
            logger.exception("[PRE-ABERTURA] Falha ao avisar %s", _nome)


def _avisar_lojas_fora_do_ar_job() -> None:
    """Avisa o parceiro cuja loja NÃO está aparecendo pro cliente.

    Pedido do Diego (02/12/2026): "manda para todas as lojas que temos como
    parceiras e que não aparecem no app, que tenham notificação ligada".

    ⚠️ A MENSAGEM MUDA CONFORME O MOTIVO, e isso não é capricho. Das 16
    parceiras que não apareciam em 02/12, só 9 estavam apenas FECHADAS. Para
    as outras, "abra o app que sua loja aparece" seria MENTIRA: quem está sem
    cardápio ou sem coordenada pode abrir o app o dia inteiro que continua
    invisível. Aviso que não se cumpre ensina o parceiro a ignorar o próximo.

    Os três motivos saem da MESMA regra da vitrine pública (aprovada, ativa,
    aberta, com coordenada e com item disponível). Se um dia divergirem, este
    job passa a avisar sobre um problema que o cliente não vê.

    ⚠️ SÓ DENTRO DO HORÁRIO DECLARADO. Fora dele a loja não aparecer é o
    certo, e push de madrugada é como se desinstala um app. Quem está com
    horário vazio ou desabilitado nunca entra aqui — aparece só no log, pra
    virar telefonema.

    Teto de 1 por loja POR TURNO, no UNIQUE de `partner_push_log`. Sem ele
    seriam dezenas. Até 05/12/2026 o teto era um dicionário em memória, que
    zerava a cada deploy e não deixava rastro de nada.
    """
    from datetime import datetime
    try:
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo(os.environ.get("SCHEDULER_TIMEZONE", "America/Sao_Paulo")))
    except Exception:
        now = datetime.now()

    from .utils.helpers import get_db_connection
    import psycopg2.extras

    TEXTOS = {
        "fechada": ("Sua loja não está aparecendo 🔴",
                    "Está dentro do seu horário, mas o painel Inksa está fechado — "
                    "então sua loja não aparece para os clientes. Abra o app para "
                    "começar a receber pedidos."),
        "sem_cardapio": ("Sua loja não está aparecendo 🔴",
                         "Seu cadastro está no ar, mas sem nenhum item disponível no "
                         "cardápio a loja não aparece na busca. Cadastre os itens pelo "
                         "painel para começar a vender."),
        "sem_coordenada": ("Sua loja não está aparecendo 🔴",
                           "Falta confirmar o endereço da sua loja no painel. Sem ele o "
                           "Inksa não calcula o frete e a loja fica invisível para os "
                           "clientes. Leva um minuto em Meu Perfil."),
    }

    conn = None
    alvos, sem_horario, sem_token = [], [], []
    try:
        conn = get_db_connection()
        if not conn:
            logger.error("[FORA DO AR] Sem conexao ao banco — job abortado")
            return
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("""
                SELECT rp.id, rp.restaurant_name, rp.opening_hours,
                       NULLIF(TRIM(rp.fcm_token),'') AS token,
                       CASE
                         WHEN rp.latitude IS NULL OR rp.longitude IS NULL
                              THEN 'sem_coordenada'
                         WHEN NOT EXISTS (SELECT 1 FROM menu_items mi
                                           WHERE mi.restaurant_id = rp.id
                                             AND COALESCE(mi.is_available, TRUE))
                              THEN 'sem_cardapio'
                         WHEN NOT COALESCE(rp.is_open, false)
                              THEN 'fechada'
                       END AS motivo
                  FROM restaurant_profiles rp
                 WHERE COALESCE(rp.approved,false) AND COALESCE(rp.active,false)
            """)
            for r in cur.fetchall():
                if not r["motivo"]:
                    continue                      # está aparecendo: nada a dizer
                # O teto diário não é mais checado aqui: quem decide é o
                # INSERT em partner_push_log, logo antes do envio. Checar
                # antes e marcar depois abria janela pra dois workers mandarem
                # o mesmo aviso.
                if not _is_within_hours(r["opening_hours"], now):
                    sem_horario.append(r["restaurant_name"])
                    continue
                if not r["token"]:
                    sem_token.append(r["restaurant_name"])
                    continue
                # A janela do turno ATUAL entra na chave do teto: loja de turno
                # partido (a Burguer recanto abre 11:00 e 18:29) tem direito a
                # um aviso no almoço e outro no jantar. Teto só por dia gastava
                # a cota no almoço e calava justamente no jantar.
                alvos.append((r["id"], r["token"], r["restaurant_name"],
                              r["motivo"], _janela_atual(r["opening_hours"], now)))
    except Exception:
        logger.exception("[FORA DO AR] Erro ao levantar lojas invisiveis")
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass

    if sem_token:
        logger.info("[FORA DO AR] Sem token de push (so telefonema): %s",
                    ", ".join(sem_token))
    if not alvos:
        return

    from .services.notification_service import send_push_notification
    enviados = 0
    for _rid, _token, _nome, _motivo, _janela in alvos:
        titulo, corpo = TEXTOS[_motivo]
        # Reserva ANTES de enviar. Se falhar o envio, não se reinsiste a cada
        # rodada — que é o que o teto existe pra impedir.
        log_id = _reserva_aviso(_rid, now, "store_offline",
                                motivo=_motivo, janela=_janela)
        if not log_id:
            continue
        try:
            ok = send_push_notification(
                _token, titulo, corpo, {"type": "store_offline", "motivo": _motivo},
                urgente=True,
                # 'parceiro': canal que o app de destino nao criou faz o
                # Android descartar a notificacao em silencio.
                destino='parceiro',
                tag="store_offline",
            )
            if ok:
                _marca_entregue(log_id)
            enviados += 1
            logger.info("[FORA DO AR] avisada %s (%s) enviado=%s", _nome, _motivo, ok)
        except Exception:
            logger.exception("[FORA DO AR] Falha ao avisar %s", _nome)
    logger.info("[FORA DO AR] %d parceiro(s) avisados", enviados)


# Os dois cutucões de pedido parado. Push é lido de relance, no meio da
# correria: o título diz QUAL pedido, o corpo diz O QUE FAZER numa frase.
TEXTOS_PEDIDO_PARADO = {
    "preparando": (
        "Pedido #{numero} ainda como Aceito",
        "Já são {min} min. Toque em Preparando — assim o cliente vê que a "
        "comida dele começou.",
    ),
    # ⚠️ A frase mais importante das duas: o parceiro NÃO sabe que o status
    # "Pronto" é o que chama o entregador. Pra ele o pedido está andando.
    "pronto_plataforma": (
        "Pedido #{numero}: falta marcar Pronto",
        "O entregador só é chamado quando você marca Pronto. Enquanto não "
        "marcar, ninguém sai para buscar.",
    ),
    "pronto_propria": (
        "Pedido #{numero}: falta marcar Pronto",
        "Já são {min} min desde o aceite. Marque Pronto quando o pedido sair "
        "para entrega.",
    ),
}


def _pedido_parado_job() -> None:
    """Cutuca a loja que aceitou o pedido e nao mexeu mais no status.

    O CASO REAL (12/12/2026, pedido #1044): a loja aceitou as 21:34, comecou a
    produzir e nunca mexeu no status. 28 minutos depois o pedido seguia em
    `accepted`, o cliente esperando sem nenhuma novidade na tela, e NENHUM
    entregador tinha sido chamado -- porque o motor so oferta a corrida quando
    o status vira `ready` (logic/reforco_de_oferta.py). Ninguem estava errado:
    o parceiro nao tem como saber que o botao "Pronto" e o que destrava o
    entregador.

    Dois avisos, com prazos e mensagens diferentes:

      1. `pedido_parado_min` (10) -- ainda em "aceito": lembra de marcar
         Preparando. E cosmetico pro cliente, mas e o sintoma de que a loja
         nao esta olhando o painel.
      2. `pedido_sem_pronto_min` (35) -- ainda nao chegou em "pronto": este e
         o que importa, porque e o que trava a corrida. Texto diferente pra
         loja de entrega propria, onde nao existe entregador da Inksa.

    🔑 Os dois contam de `accepted_at`, nao de `updated_at`. `updated_at` e
    reescrito por outros processos (o repasse, entre eles) e ja mentiu sobre
    data de pedido antes; `accepted_at` e gravado uma vez e nunca mais.

    ⚠️ So olha pedido aceito nas ultimas 12 h. Sem esse corte, a primeira
    rodada depois do deploy mandaria push de todo pedido velho que ficou
    travado em `accepted` desde sempre -- varios por loja, de uma vez. Push
    repetido e como se desinstala um app.

    O teto e o mesmo UNIQUE de `partner_push_log` usado pelo aviso de loja fora
    do ar, com a `janela` = "<numero>:<estagio>". Assim cada pedido tem direito
    a um aviso de cada tipo, em vez de um por loja por dia -- que calaria o
    segundo pedido parado do mesmo dia.
    """
    import psycopg2.extras
    from .utils.helpers import get_db_connection
    from .utils.platform_settings import get_settings

    try:
        s = get_settings()
        min_parado = int(s.get("pedido_parado_min") or 0)
        min_sem_pronto = int(s.get("pedido_sem_pronto_min") or 0)
    except Exception:
        logger.exception("[PEDIDO PARADO] Nao consegui ler os prazos")
        return

    if min_parado <= 0 and min_sem_pronto <= 0:
        return                                   # desligado nos dois

    try:
        from zoneinfo import ZoneInfo
        agora = _dt.datetime.now(
            ZoneInfo(os.environ.get("SCHEDULER_TIMEZONE", "America/Sao_Paulo")))
    except Exception:
        agora = _dt.datetime.now()
    alvos = []
    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            logger.error("[PEDIDO PARADO] Sem conexao — rodada abortada")
            return
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("""
                SELECT o.numero, o.status,
                       floor(EXTRACT(EPOCH FROM (NOW() - o.accepted_at))/60)::int AS min_aceito,
                       rp.id AS rid,
                       rp.restaurant_name,
                       NULLIF(TRIM(rp.fcm_token),'') AS token,
                       COALESCE(rp.delivery_type,'platform') AS delivery_type
                  FROM orders o
                  JOIN restaurant_profiles rp ON o.restaurant_id = rp.id
                 WHERE o.status IN ('accepted','preparing')
                   AND o.accepted_at IS NOT NULL
                   AND o.archived_at IS NULL
                   AND o.accepted_at > NOW() - INTERVAL '12 hours'
            """)
            for r in cur.fetchall():
                mins = int(r["min_aceito"] or 0)
                # O de "pronto" vem primeiro: e o mais grave, e um pedido que
                # ja passou dos dois prazos precisa ouvir ESTE, nao o outro.
                if min_sem_pronto > 0 and mins >= min_sem_pronto:
                    estagio = "pronto"
                    chave = ("pronto_propria" if r["delivery_type"] == "own"
                             else "pronto_plataforma")
                elif (min_parado > 0 and mins >= min_parado
                      and r["status"] == "accepted"):
                    estagio = "preparando"
                    chave = "preparando"
                else:
                    continue
                if not r["token"]:
                    continue                     # sem app instalado: nada a fazer aqui
                alvos.append((r["rid"], r["token"], r["restaurant_name"],
                              r["numero"], mins, estagio, chave))
    except Exception:
        logger.exception("[PEDIDO PARADO] Erro ao levantar pedidos parados")
        return
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass

    if not alvos:
        return

    from .services.notification_service import send_push_notification
    enviados = 0
    for _rid, _token, _nome, _numero, _mins, _estagio, _chave in alvos:
        titulo, corpo = TEXTOS_PEDIDO_PARADO[_chave]
        titulo = titulo.format(numero=_numero, min=_mins)
        corpo = corpo.format(numero=_numero, min=_mins)
        # Reserva ANTES de enviar — mesmo motivo do aviso de loja fora do ar:
        # envio que falha nao pode ser reinsistido a cada 2 minutos.
        log_id = _reserva_aviso(_rid, agora, "pedido_parado",
                                motivo=_estagio,
                                janela="%s:%s" % (_numero, _estagio))
        if not log_id:
            continue                             # ja avisado neste pedido/estagio
        try:
            ok = send_push_notification(
                _token, titulo, corpo,
                {"type": "pedido_parado", "numero": str(_numero), "estagio": _estagio},
                urgente=True,
                # ⚠️ canal do app de destino: 'parceiro'. Canal que o app nao
                # criou faz o Android descartar em silencio.
                destino='parceiro',
                # Etiqueta POR PEDIDO: o segundo aviso do mesmo pedido
                # substitui o primeiro na gaveta, em vez de empilhar dois.
                tag="pedido_parado_%s" % _numero,
            )
            if ok:
                _marca_entregue(log_id)
            enviados += 1
            logger.info("[PEDIDO PARADO] #%s (%s) %s min — %s enviado=%s",
                        _numero, _nome, _mins, _estagio, ok)
        except Exception:
            logger.exception("[PEDIDO PARADO] Falha ao avisar %s do #%s", _nome, _numero)
    if enviados:
        logger.info("[PEDIDO PARADO] %d aviso(s) enviados", enviados)


def _pedido_sem_aceite_job() -> None:
    """Avisa O ADMIN do pedido que a loja NUNCA aceitou.

    O CASO REAL (13/12/2026, pedido #1045): o cliente pediu 21:24 na Ka lanches,
    pagou R$ 34,92 no cartao, ninguem aceitou. Ele esperou 29 minutos e cancelou
    sozinho. Em nenhum momento desses 29 minutos alguem foi avisado -- nem a
    loja, nem o admin, nem ele.

    O `_pedido_parado_job` logo acima nao pega este caso: o WHERE dele exige
    `accepted_at IS NOT NULL`. Pedido em `pending` nao existe pra ele. Ironia
    que vale registrar: aquele job nasceu em 12/12 do pedido #1044, do MESMO
    cliente, na noite anterior. Consertamos "aceitou e parou" e ele caiu em
    "nem aceitou" -- o degrau logo acima.

    ⚠️ POR QUE O AVISO VAI PRO ADMIN, E NAO PRA LOJA
    Push pra loja aqui seria repetir o aviso que JA FALHOU: o de pedido novo
    saiu quando o pedido entrou e nao tocou. E nao tocou porque a loja que
    deixa pedido morrer e, justamente, a que atende pelo navegador do CELULAR
    -- o Android mata o navegador em segundo plano e o canal de alerta so
    existe dentro do APK (ver fcm_platform e services/notification_service.py).
    Medido nos pedidos desde 01/10/2026: lojas com painel no PC perderam 1
    pedido em 14; lojas no celular, 3 em 8.

    O canal que COMPROVADAMENTE funciona com essas lojas e um humano no
    WhatsApp: em 11/12 o Diego cutucou a Ka lanches e ela aceitou 13 min depois
    do pedido. Entao o alarme existe pra por o humano em movimento, com o
    telefone da loja ja dentro do e-mail.

    O teto e o mesmo UNIQUE de `partner_push_log`, com `janela` = numero do
    pedido: um aviso por pedido, nunca uma enxurrada por loja.
    """
    import psycopg2.extras
    from .utils.helpers import get_db_connection
    from .utils.platform_settings import get_settings
    from .utils import email_service

    try:
        minutos = int(get_settings().get("pedido_sem_aceite_min") or 0)
    except Exception:
        logger.exception("[SEM ACEITE] Nao consegui ler o prazo")
        return
    if minutos <= 0:
        return                                   # desligado no admin

    destino = os.environ.get("MONITOR_EMAIL") or os.environ.get("ADMIN_EMAIL")

    try:
        from zoneinfo import ZoneInfo
        agora = _dt.datetime.now(
            ZoneInfo(os.environ.get("SCHEDULER_TIMEZONE", "America/Sao_Paulo")))
    except Exception:
        agora = _dt.datetime.now()

    alvos = []
    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            logger.error("[SEM ACEITE] Sem conexao — rodada abortada")
            return
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            # ⚠️ O corte de 12h existe pelo mesmo motivo do job de cima: sem
            # ele, a primeira rodada depois do deploy avisaria de todo pedido
            # velho que ficou preso em `pending` desde sempre.
            cur.execute("""
                SELECT o.numero, o.total_amount,
                       floor(EXTRACT(EPOCH FROM (NOW() - o.created_at))/60)::int AS min_parado,
                       rp.id AS rid, rp.restaurant_name, rp.phone,
                       rp.fcm_platform,
                       floor(EXTRACT(EPOCH FROM (NOW() - rp.last_heartbeat))/60)::int AS min_sem_painel
                  FROM orders o
                  JOIN restaurant_profiles rp ON o.restaurant_id = rp.id
                 WHERE o.status = 'pending'
                   AND o.accepted_at IS NULL
                   AND o.archived_at IS NULL
                   AND o.created_at > NOW() - INTERVAL '12 hours'
                   AND o.created_at < NOW() - make_interval(mins => %s)
              ORDER BY o.created_at
            """, (minutos,))
            alvos = [dict(r) for r in cur.fetchall()]
    except Exception:
        logger.exception("[SEM ACEITE] Erro ao buscar pedidos")
        return
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass

    if not alvos:
        return

    # Reserva ANTES de montar o e-mail: se o envio falhar, o aviso nao e
    # reinsistido a cada 2 minutos -- que e o que o teto existe pra impedir.
    novos = []
    for a in alvos:
        if _reserva_aviso(a["rid"], agora, "pedido_sem_aceite",
                          motivo="sem_aceite", janela=str(a["numero"])):
            novos.append(a)

    if not novos:
        return

    for a in novos:
        logger.warning("[SEM ACEITE] Pedido #%s na %s ha %s min SEM ACEITE",
                       a["numero"], a["restaurant_name"], a["min_parado"])

    if not destino:
        logger.error("[SEM ACEITE] %d pedido(s) sem aceite e SEM DESTINO — "
                     "configure MONITOR_EMAIL", len(novos))
        return

    # Como o parceiro recebe (ou nao recebe) o aviso de pedido novo. E o que
    # decide se adianta esperar ou se e pra pegar o telefone agora.
    PAINEL = {
        "android": "app instalado (o aviso toca)",
        "ios": "app instalado (o aviso toca)",
        "web-desktop": "painel no PC (o aviso toca)",
        "web-mobile": "celular pelo site — O AVISO NAO TOCA",
    }

    linhas = []
    for a in novos:
        painel = PAINEL.get(a.get("fcm_platform"), "aviso: sem registro")
        sem_painel = a.get("min_sem_painel")
        sinal = ("painel sem sinal ha %s min" % sem_painel) if sem_painel is not None \
                else "painel nunca deu sinal"
        linhas.append(
            '<li style="margin-bottom:14px">'
            '<b>Pedido #%s</b> — %s<br>'
            '<span style="color:#555">parado ha <b>%s min</b> · %s · %s<br>'
            'telefone da loja: <b>%s</b> · %s</span></li>'
            % (a["numero"], a.get("restaurant_name") or "loja sem nome",
               a["min_parado"],
               ("R$ %.2f" % float(a["total_amount"] or 0)).replace(".", ","),
               sinal, a.get("phone") or "nao cadastrado", painel)
        )

    assunto = "[Inksa] Pedido #%s sem aceite ha %s min" % (
        novos[0]["numero"], novos[0]["min_parado"])
    if len(novos) > 1:
        assunto += " (+%d)" % (len(novos) - 1)

    html = email_service.render_simple(
        "Pedido esperando a loja",
        "<p>%d pedido(s) pago(s) e ninguem aceitou:</p><ul>%s</ul>"
        "<p>O cliente esta na tela de acompanhamento vendo o primeiro passo "
        "parado. Ele pode cancelar sozinho pelo app, e o estorno e automatico "
        "— mas ai a venda ja foi embora.</p>"
        "<p style='color:#777;font-size:13px'>Cada pedido avisa UMA vez. "
        "O prazo (%s min) esta em pedido_sem_aceite_min, no admin.</p>"
        % (len(novos), "".join(linhas), minutos),
    )
    try:
        ok = email_service.send_email(destino, assunto, html)
        logger.info("[SEM ACEITE] e-mail de %d pedido(s): %s", len(novos),
                    "enviado" if ok else "FALHOU")
    except Exception:
        logger.exception("[SEM ACEITE] falha ao enviar e-mail")


def _rifa_cadastros_job() -> None:
    """Dá o número de boas-vindas a quem se cadastrou depois da campanha ligar.

    Existe para NÃO precisar de um gancho em três telas de cadastro diferentes
    (cliente, parceiro, entregador) — regra que entra em duas das três vira
    buraco, e esta base já teve esse problema mais de uma vez.

    Inerte com a campanha desligada: a primeira coisa que `distribuir_cadastros`
    faz é perguntar se existe campanha no ar. Barato mesmo ligada — é uma
    consulta por tipo, e só insere o que falta.
    """
    from .utils.helpers import get_db_connection
    import psycopg2.extras
    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            return
        from .logic.rifa import distribuir_cadastros
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            n = distribuir_cadastros(cur)
        conn.commit()
        if n:
            logger.info("[SCHEDULER] Rifa: %d numeros de cadastro distribuidos", n)
    except Exception:
        logger.warning("[SCHEDULER] Rifa: distribuicao de cadastros falhou", exc_info=True)
    finally:
        if conn:
            try: conn.close()
            except Exception: pass


def _close_stale_restaurants_job() -> None:
    """Fecha restaurantes 'abertos' cujo painel parou de dar sinal de vida.

    Cobre o caso do restaurante que perde o token (sessão expira) ou fecha o
    app sem clicar em 'Fechar': sem heartbeat recente, volta para Fechado
    para o cliente nao fazer pedido em restaurante ausente.

    Restaurantes com hours_auto ligado continuam fora daqui porque o job de
    horario cuida deles — e desde 02/12/2026 ele cuida DE VERDADE: passou a
    exigir o mesmo heartbeat antes de abrir. Antes disso esta frase era falsa
    e a loja de hours_auto nao era conferida por ninguem.

    Os dois jobs usam MINUTOS_SEM_SINAL_PARA_FECHAR, a mesma constante, pra
    nao divergirem.
    """
    from .utils.helpers import get_db_connection
    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            logger.error("[STALE] Sem conexao ao banco — job abortado")
            return
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE restaurant_profiles
                   SET is_open = false
                   WHERE is_open = true
                     AND COALESCE(hours_auto, false) = false
                     AND (last_heartbeat IS NULL
                          OR last_heartbeat < NOW() - make_interval(mins => %s))""",
                (MINUTOS_SEM_SINAL_PARA_FECHAR,),
            )
            closed = cur.rowcount
            conn.commit()
        if closed:
            logger.info("[STALE] %d restaurante(s) fechados por inatividade", closed)
    except Exception:
        logger.exception("[STALE] Erro no job de fechamento por inatividade")
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


def _offline_stale_couriers_job() -> None:
    """Desliga entregadores 'online' que pararam de dar sinal de vida.

    `is_available` era pegajosa: só voltava a false pelo botão de sair ou pelo
    timer de inatividade do app — que morre junto com o app. Resultado prático
    medido em 2026-08-10: entregador marcado online havia 25 horas. O painel
    contava gente que não estava trabalhando, e o motor de despacho gastava
    oferta de pedido com quem não ia responder.

    TOLERÂNCIA FOLGADA de propósito: desligar cedo demais tira da rua quem ESTÁ
    trabalhando e só ficou sem rede um instante. O custo de deixar um fantasma
    mais um tempo é bem menor que o de derrubar um entregador real.

    A tolerância é `courier_offline_minutes` no admin (padrão 60, 0 = nunca
    desliga). ATENÇÃO ao ler o número: como este job roda de 10 em 10 minutos,
    a espera real vai de N a N+10 min — configurar 30 desliga entre 30 e 40.

    Entregador com entrega em curso NUNCA é desligado, mesmo sem heartbeat —
    ele está com o pedido na mão; sumir com ele do sistema seria pior.
    """
    from .utils.helpers import get_db_connection
    from .utils.platform_settings import get_settings

    try:
        minutos = int(float(get_settings().get("courier_offline_minutes") or 0))
    except (TypeError, ValueError):
        minutos = 60
    if minutos <= 0:
        return  # desligado no admin: ninguém cai por inatividade
    # Piso de segurança: o app dá sinal de 2 em 2 minutos. Tolerância menor que
    # isso derrubaria entregador ativo no intervalo entre dois sinais.
    minutos = max(minutos, 5)

    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            logger.error("[COURIER] Sem conexao ao banco — job abortado")
            return
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE delivery_profiles dp
                      SET is_available = false
                    WHERE dp.is_available IS TRUE
                      AND (dp.last_heartbeat IS NULL
                           OR dp.last_heartbeat < NOW() - make_interval(mins => %s))
                      AND NOT EXISTS (
                            SELECT 1 FROM orders o
                             WHERE o.delivery_id = dp.id
                               AND o.status IN ('accepted_by_delivery', 'delivering')
                          )""",
                (minutos,),
            )
            desligados = cur.rowcount
            conn.commit()
        if desligados:
            logger.info(
                "[COURIER] %d entregador(es) desligados por inatividade (>%d min)",
                desligados, minutos,
            )
    except Exception:
        logger.exception("[COURIER] Erro no job de desligamento por inatividade")
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


def _expire_awaiting_restaurant_incidents_job() -> None:
    """Ocorrências 'awaiting_restaurant' (esperando o restaurante dizer se quer a
    devolução) que passaram do prazo caem pro DESCARTE — libera o entregador,
    comida fria dificilmente serve. Fica registrado como decisão do bot."""
    from datetime import datetime, timedelta, timezone
    from .utils.helpers import get_db_connection
    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            logger.error("[INCIDENTS] Sem conexao ao banco — job de timeout abortado")
            return
        # Prazo importado lazily pra nao criar import circular no topo.
        try:
            from .routes.orders import INCIDENT_RESTAURANT_WAIT_MIN as _wait
        except Exception:
            _wait = 10
        threshold = datetime.now(timezone.utc) - timedelta(minutes=_wait)
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE delivery_incidents
                      SET outcome = 'dispose', return_code = NULL
                    WHERE outcome = 'awaiting_restaurant'
                      AND created_at < %s""",
                (threshold,),
            )
            n = cur.rowcount
            conn.commit()
        if n:
            logger.info("[INCIDENTS] %d ocorrencia(s) sem resposta do restaurante -> descarte", n)
    except Exception:
        logger.exception("[INCIDENTS] Erro no job de timeout de ocorrencia")
        if conn:
            try: conn.rollback()
            except Exception: pass
    finally:
        if conn:
            try: conn.close()
            except Exception: pass


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def start_scheduler(app=None) -> None:
    """Initialises and starts the APScheduler BackgroundScheduler.

    Safe to call multiple times — subsequent calls are no-ops.

    Args:
        app: Flask app instance (unused, kept for future app-context needs).
    """
    global _scheduler

    if _scheduler is not None and _scheduler.running:
        logger.debug("[SCHEDULER] Already running, skipping start")
        return

    # Honour opt-out env var (useful for worker-only dynos or tests)
    if os.environ.get("DISABLE_SCHEDULER", "").lower() in ("1", "true", "yes"):
        logger.info("[SCHEDULER] Disabled via DISABLE_SCHEDULER env var")
        return

    tz = os.environ.get("SCHEDULER_TIMEZONE", "America/Sao_Paulo")
    hour = int(os.environ.get("PAYOUT_SCHEDULE_HOUR", "6"))
    minute = int(os.environ.get("PAYOUT_SCHEDULE_MINUTE", "0"))

    _scheduler = BackgroundScheduler(timezone=tz, daemon=True)
    _scheduler.add_job(
        func=_run_payouts_job,
        trigger=CronTrigger(hour=hour, minute=minute, timezone=tz),
        id="daily_payouts",
        name="Daily automatic payout processing",
        replace_existing=True,
        misfire_grace_time=3600,  # tolerate up to 1-hour misfire (e.g. cold start)
    )
    _scheduler.add_job(
        func=_expire_pending_payments_job,
        trigger="interval",
        minutes=30,
        id="expire_pending_payments",
        name="Cancel stale awaiting_payment orders",
        replace_existing=True,
        misfire_grace_time=300,
    )
    logger.info("[SCHEDULER] Job de expiração de pagamentos: a cada 30 minutos")
    # Keep-alive interno REMOVIDO (25/07/2026): o Render agora e pago (Starter,
    # sempre ligado), entao nao precisa mais se auto-pingar pra evitar cold start.
    # O self-ping ainda dava gevent.Timeout de DNS (dois tracebacks vermelhos no
    # log). O Supabase segue protegido pelo GitHub Action
    # (.github/workflows/keep-alive.yml, a cada 6h, que bate no /api/health).
    _scheduler.add_job(
        func=_desativar_cupons_vencidos_job,
        trigger="interval",
        minutes=60,
        id="cupons_vencidos",
        name="Desativa cupons cuja validade passou",
        replace_existing=True,
        misfire_grace_time=600,
        # 60 min, nao 5: ninguem consegue USAR um cupom vencido de qualquer
        # jeito (evaluate_coupon barra). O que se conserta aqui e a tela dizer
        # "ativo" sobre cupom morto, e isso aguenta uma hora de atraso.
        #
        # Mas roda logo depois de subir, senao a tela passaria a primeira hora
        # de cada deploy ainda mentindo. Repetir e inofensivo: este job so
        # escreve um booleano em quem ja venceu, nao avisa ninguem e nao tem
        # teto diario pra gastar -- rodar duas vezes da no mesmo que uma.
        # ⚠️ COM FUSO, de proposito. `datetime.now()` pelado devolve a hora do
        # SERVIDOR, que no Render e UTC, e o APScheduler le esse naive como
        # hora de America/Sao_Paulo -- o disparo "daqui a 40s" caia 3 HORAS
        # na frente. Visto em 23/12/2026: o job subiu e nao rodou.
        next_run_time=_dt.datetime.now(_scheduler.timezone) + _dt.timedelta(seconds=40),
    )
    logger.info("[SCHEDULER] Desativacao de cupons vencidos: a cada 60 minutos")
    _scheduler.add_job(
        func=_apply_opening_hours_job,
        trigger="interval",
        minutes=5,
        id="opening_hours",
        name="Abre/fecha restaurantes por horario de funcionamento",
        replace_existing=True,
        misfire_grace_time=120,
    )
    logger.info("[SCHEDULER] Abertura automatica por horario: a cada 5 minutos")
    # 30 min, nao 5: e um empurrao, nao um alarme. O teto de 1 por loja por
    # dia ja limita o volume; rodar de 5 em 5 so consultaria o banco a toa.
    _scheduler.add_job(
        func=_avisar_lojas_fora_do_ar_job,
        trigger="interval",
        minutes=30,
        id="avisar_lojas_fora_do_ar",
        name="Avisa parceiro cuja loja nao aparece pro cliente",
        replace_existing=True,
        misfire_grace_time=300,
        # Roda logo depois de subir, e nao so daqui a 30 min: o valor do aviso
        # e chegar ENQUANTO a loja ainda esta no horario dela. Esperar meia
        # hora faz o Divino (fecha 22h) perder a noite inteira.
        #
        # ⚠️ O teto de 1 por loja por dia vive em MEMORIA. Entao cada DEPLOY
        # re-arma este disparo: dois deploys no mesmo dia podem mandar dois
        # avisos pro mesmo parceiro. E o preco de nao criar tabela so pra
        # isso. Se um dia o ritmo de deploy subir, o teto tem que ir pro banco.
        # Mesmo conserto de fuso do job de cupons, ver la em cima. Aqui doia
        # mais: este aviso existe pra chegar ENQUANTO a loja esta no horario
        # dela, e saia 3 horas depois do que o comentario acima promete.
        next_run_time=_dt.datetime.now(_scheduler.timezone) + _dt.timedelta(seconds=45),
    )
    logger.info("[SCHEDULER] Aviso de loja invisivel: a cada 30 minutos")
    _scheduler.add_job(
        func=_close_stale_restaurants_job,
        trigger="interval",
        minutes=10,
        id="close_stale_restaurants",
        name="Fecha restaurantes abertos sem heartbeat recente",
        replace_existing=True,
        misfire_grace_time=120,
    )
    logger.info("[SCHEDULER] Fechamento por inatividade: a cada 10 minutos")
    _scheduler.add_job(
        func=_rifa_cadastros_job,
        trigger="interval",
        minutes=15,
        id="rifa_cadastros",
        name="Numero de boas-vindas da campanha para cadastros novos",
        replace_existing=True,
        misfire_grace_time=300,
    )
    logger.info("[SCHEDULER] Rifa (numero de cadastro): a cada 15 minutos")
    _scheduler.add_job(
        func=_offline_stale_couriers_job,
        trigger="interval",
        minutes=10,
        id="offline_stale_couriers",
        name="Desliga entregadores online sem heartbeat recente",
        replace_existing=True,
        misfire_grace_time=120,
    )
    logger.info("[SCHEDULER] Entregador offline por inatividade: a cada 10 minutos")
    _scheduler.add_job(
        func=_expire_awaiting_restaurant_incidents_job,
        trigger="interval",
        minutes=3,
        id="expire_awaiting_restaurant_incidents",
        name="Descarta ocorrencias sem resposta do restaurante",
        replace_existing=True,
        misfire_grace_time=120,
    )
    logger.info("[SCHEDULER] Timeout de ocorrencia (restaurante mudo): a cada 3 minutos")
    _scheduler.add_job(
        func=_monitor_job,
        trigger="interval",
        hours=1,
        id="monitor_saude",
        name="Monitor de saude (avisa por e-mail quando algo quebra)",
        replace_existing=True,
        # 10 min de tolerancia: se o Render reiniciou na hora exata do ciclo,
        # roda assim que voltar em vez de pular a hora inteira.
        misfire_grace_time=600,
    )
    logger.info("[SCHEDULER] Monitor de saude: a cada 1 hora")
    _scheduler.add_job(
        func=_carrinho_abandonado_job,
        trigger="interval",
        minutes=10,
        id="carrinho_abandonado",
        name="Lembrete de carrinho abandonado",
        replace_existing=True,
        misfire_grace_time=300,
    )
    logger.info("[SCHEDULER] Lembrete de carrinho: a cada 10 minutos")
    # 2 min, e não 10: o valor do pré-alerta é a VANTAGEM que ele dá ao
    # entregador. Checar de 10 em 10 jogaria fora metade dessa vantagem.
    # Barato: na imensa maioria das rodadas não há sinal e a função volta
    # na primeira linha, sem tocar no banco.
    _scheduler.add_job(
        func=_prealerta_entregador_job,
        trigger="interval",
        minutes=2,
        id="prealerta_entregador",
        name="Chama entregador quando ha carrinho e ninguem online",
        replace_existing=True,
        misfire_grace_time=60,
    )
    logger.info("[SCHEDULER] Pre-alerta de entregador: a cada 2 minutos")
    _scheduler.add_job(
        func=_pedido_parado_job,
        trigger="interval",
        minutes=2,
        id="pedido_parado",
        name="Cutuca a loja que aceitou o pedido e nao mexeu mais no status",
        replace_existing=True,
        # 2 min da resolucao boa sem custo: o job sai na primeira linha quando
        # nao ha nada, e o teto de envio e o UNIQUE de partner_push_log, nao
        # a frequencia daqui.
        max_instances=1,
        coalesce=True,
        misfire_grace_time=60,
    )
    logger.info("[SCHEDULER] Pedido parado na loja: a cada 2 minutos")
    _scheduler.add_job(
        func=_pedido_sem_aceite_job,
        trigger="interval",
        minutes=2,
        id="pedido_sem_aceite",
        name="Avisa o admin do pedido que a loja nunca aceitou",
        replace_existing=True,
        # Mesma cadencia do job irmao: o teto do envio e o UNIQUE de
        # partner_push_log (um aviso por PEDIDO), nunca a frequencia daqui.
        max_instances=1,
        coalesce=True,
        misfire_grace_time=60,
    )
    logger.info("[SCHEDULER] Pedido sem aceite: a cada 2 minutos")
    _dispatch_secs = int(os.environ.get("DISPATCH_TICK_SECONDS", "10"))
    _scheduler.add_job(
        func=_dispatch_tick_job,
        trigger="interval",
        seconds=_dispatch_secs,
        id="dispatch_tick",
        name="Motor de despacho (oferta e repasse)",
        replace_existing=True,
        # ⚠️ Os três de baixo importam MAIS aqui que nos jobs lentos:
        #   max_instances=1  -> dois ticks juntos brigariam pelo mesmo pedido.
        #                       O SKIP LOCKED do SQL já protege, mas não há
        #                       motivo pra duas rodadas ao mesmo tempo.
        #   coalesce=True    -> depois de um boot demorado, não disparar as N
        #                       execuções perdidas de uma vez.
        #   misfire 30s      -> atraso maior que isso, deixa pro próximo.
        max_instances=1,
        coalesce=True,
        misfire_grace_time=30,
    )
    _DISPATCH_SAUDE["intervalo_s"] = _dispatch_secs
    logger.info("[SCHEDULER] Motor de despacho: a cada %d segundos", _dispatch_secs)
    _scheduler.start()

    logger.info(
        "[SCHEDULER] Started — daily payouts at %02d:%02d %s",
        hour, minute, tz,
    )


# Termômetro do motor de despacho, pro /api/health.
#
# POR QUE ISTO EXISTE: o job de despacho é calado de propósito (roda 8.640
# vezes por dia; log em toda rodada enterraria o resto). Só que isso o torna
# INVISÍVEL — "o motor está batendo?" só se responderia no painel do Render, e
# nem sempre há um pedido pendente pra observar o efeito. Um contador em
# memória custa nada e transforma a pergunta num GET.
#
# Mesma lógica do `commit` e do `fcm` que já estão no health: sem expor, a
# resposta depende de esperar o caso ruim acontecer.
_DISPATCH_SAUDE: dict = {"ultima_rodada": None, "rodadas": 0, "ultimo_erro": None,
                         "intervalo_s": None,
                         # ── CRONÔMETRO (26/09/2026) ────────────────────────
                         # O apagão de 26/09 foi o motor travando: às 21:42 o
                         # agendador começou a pular rodadas e às 21:47 o
                         # gunicorn matou o worker. O log dizia QUE travou e
                         # nunca ONDE. Estes campos respondem o "onde".
                         "fase": None,          # em que etapa a rodada está
                         "fase_desde": None,    # desde quando (epoch)
                         "ms_ultima": None,     # duração da última rodada
                         "ms_pior": None,       # pior rodada desde o boot
                         "fase_pior": None,     # etapa que causou a pior
                         "lentas": 0}           # rodadas acima do limite

# Acima disto a rodada vira linha de WARNING no log. 3 s é escolha consciente:
# o tick roda a cada 10 s, então uma rodada de 3 s já comeu quase um terço da
# janela e é sinal de que algo vai mal muito antes de virar apagão. Ajustável
# por variável de ambiente sem deploy, caso apareça ruído.
_DISPATCH_LENTO_MS = int(os.environ.get("DISPATCH_TICK_WARN_MS", "3000"))


def dispatch_status() -> dict:
    """Cópia do termômetro do motor. Só leitura, pro /api/health."""
    return dict(_DISPATCH_SAUDE)


def _dispatch_tick_job() -> None:
    """Roda o motor de despacho por conta própria.

    ⚠️ ANTES DISTO, O MOTOR NÃO TINHA RELÓGIO (corrigido em 17/09/2026).

    `_run_dispatch_tick` só era chamado de dentro de `/orders/available` — a
    rota que o app do entregador puxa a cada 20 s, **e só com a tela ligada**
    (`visibilitychange` para a sondagem). Consequências que ninguém via:

      * Todos com o celular no bolso e a tela apagada = motor parado. O pedido
        ficava em `ready` sem oferta nenhuma, esperando alguém acender a tela.
      * O prazo da oferta (`dispatch_offer_seconds`) era só um MÍNIMO: o repasse
        real acontecia no primeiro poll depois do vencimento, de quem quer que
        fosse. Sem ninguém polando, não acontecia.

    Com este job o prazo passa a valer de verdade: vencido, o repasse sai em até
    um tick — e quem recebe é avisado, porque agora o tick manda push.

    ⚠️ NÃO logar quando não há nada a fazer. Roda 8.640 vezes por dia, e o log
    do Render é a única fonte de diagnóstico que sobrou (o Sentry não entrega).
    Um job falante aqui enterra todo o resto.

    ⚠️ `get_settings()` tem cache de 60 s, então checar a flag a cada 10 s custa
    uma ida ao banco por minuto, não seis por minuto.
    """
    import time as _time
    from datetime import datetime, timezone
    from .utils.platform_settings import get_settings
    from .utils.helpers import get_db_connection

    # Marca a batida ANTES de qualquer trabalho: o que este campo responde é
    # "o relógio está andando?", e ele tem que dizer a verdade mesmo quando a
    # rodada não faz nada (flag desligada, sem pedido pendente).
    _DISPATCH_SAUDE["ultima_rodada"] = datetime.now(timezone.utc).isoformat(timespec='seconds')
    _DISPATCH_SAUDE["rodadas"] += 1

    # ── CRONÔMETRO POR ETAPA (26/09/2026) ──────────────────────────────────
    # Em 26/09 este tick travou e levou a plataforma junto (um worker só). O
    # log provava QUE tinha travado — "skipped: maximum number of running
    # instances reached" — e não dizia ONDE. Sem isso, a investigação vira
    # palpite; com isso, a próxima vez se explica sozinha.
    #
    # `fase` fica no termômetro do /api/health de propósito: numa rodada que
    # NÃO termina, nada é logado (o log só sai no fim), e o único jeito de
    # saber onde ela parou é perguntar de fora enquanto ela ainda está presa.
    _t0 = _time.monotonic()
    _marcos: list = []

    def _fase(nome):
        agora = _time.monotonic()
        anterior = _DISPATCH_SAUDE.get("fase")
        desde = _DISPATCH_SAUDE.get("fase_desde")
        if anterior and desde:
            _marcos.append((anterior, int((agora - desde) * 1000)))
        _DISPATCH_SAUDE["fase"] = nome
        _DISPATCH_SAUDE["fase_desde"] = agora if nome else None

    def _fechar():
        _fase(None)
        total = int((_time.monotonic() - _t0) * 1000)
        _DISPATCH_SAUDE["ms_ultima"] = total
        if total > (_DISPATCH_SAUDE.get("ms_pior") or -1):
            _DISPATCH_SAUDE["ms_pior"] = total
            _DISPATCH_SAUDE["fase_pior"] = max(_marcos, key=lambda m: m[1])[0] if _marcos else None
        # ⚠️ Só fala quando passa do limite. Este job roda 8.640 vezes por dia
        # e o log do Render é a única fonte de diagnóstico que sobrou — um job
        # falante aqui enterra todo o resto (inclusive o WORKER TIMEOUT).
        if total >= _DISPATCH_LENTO_MS:
            _DISPATCH_SAUDE["lentas"] += 1
            logger.warning(
                "[DESPACHO] rodada LENTA: %d ms (limite %d) — etapas: %s",
                total, _DISPATCH_LENTO_MS,
                ", ".join(f"{n}={ms}ms" for n, ms in _marcos) or "nenhuma",
            )

    # ⚠️ O `finally` de fora é o que garante o cronômetro. Este corpo tem cinco
    # saídas (flag desligada, settings ruim, sem conexão, erro, caminho feliz);
    # fechar o relógio em cada uma seria esquecer em uma.
    try:
        try:
            _fase("settings")
            settings = get_settings()
            # Flag desligada = modo broadcast, em que o motor não tem papel. Sai
            # sem nem abrir conexão.
            if int(settings.get('dispatch_assign_enabled') or 0) != 1:
                _DISPATCH_SAUDE["ultimo_erro"] = None
                return
        except (TypeError, ValueError):
            return
        except Exception:
            logger.exception("[DESPACHO] settings indisponivel; tick pulado")
            _DISPATCH_SAUDE["ultimo_erro"] = "settings indisponivel"
            return

        conn = None
        try:
            _fase("conexao")
            conn = get_db_connection()
            if not conn:
                logger.error("[DESPACHO] sem conexao com o banco; tick pulado")
                return
            import psycopg2.extras
            # Import adiado de propósito: em tempo de módulo isto seria import
            # circular com as rotas.
            from .routes.orders import _run_dispatch_tick
            # Esta é a etapa que inclui o PUSH: `_run_dispatch_tick` chama
            # `_avisar_dono_da_oferta` dentro do laço, ou seja, faz chamada de
            # rede com a transação aberta. Era o suspeito de 26/09.
            _fase("despacho")
            with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                _run_dispatch_tick(cur, settings)
            _fase("commit")
            conn.commit()
            _DISPATCH_SAUDE["ultimo_erro"] = None
        except Exception as _e:
            if conn:
                try:
                    conn.rollback()
                except Exception:
                    pass
            logger.exception("[DESPACHO] tick automatico falhou")
            # Guardado pro health: erro que se repete a cada 10s vira enxurrada no
            # log e o motivo se perde no meio. Aqui ele fica parado, legivel.
            _DISPATCH_SAUDE["ultimo_erro"] = f"{type(_e).__name__}: {_e}"[:200]
        finally:
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass
    finally:
        _fechar()


def get_scheduler() -> BackgroundScheduler | None:
    """O scheduler em execucao, ou None se ele nao subiu.

    Existe pra quem precisa agendar trabalho AVULSO em tempo de requisicao — o
    reforco da oferta de entrega (logic/reforco_de_oferta.py) e o primeiro caso.
    Os jobs daqui de cima sao fixos e nascem no boot; esses nascem por pedido.

    ⚠️ Devolver None e um estado normal, nao um erro: `DISABLE_SCHEDULER` existe
    e vale pra teste. Quem chama TEM que tratar, e sem derrubar o que veio
    antes — trabalho agendado aqui e sempre complemento de algo que ja
    aconteceu, nunca o caminho principal.
    """
    return _scheduler


def stop_scheduler() -> None:
    """Gracefully stops the scheduler (useful in tests)."""
    global _scheduler
    if _scheduler and _scheduler.running:
        _scheduler.shutdown(wait=False)
        _scheduler = None
        logger.info("[SCHEDULER] Stopped")
