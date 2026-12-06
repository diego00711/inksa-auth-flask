"""Chamar os entregadores — e deixar rastro de que chamou.

Em 06/12/2026 o Diego perguntou *"teve um carrinho montado agora, será que foi
push para o entregador?"* e a resposta honesta foi **não dá pra saber**. O
pré-alerta guarda o sinal em memória e escreve uma linha no log do Render; a
oferta real chama o FCM direto. Nada disso deixa rastro no banco.

Este módulo existe pra duas coisas:

1. **O botão do admin**: mandar um aviso escrito à mão pros entregadores, com a
   audiência escolhida na hora.
2. **O rastro**: toda saída grava em `courier_push_log`, inclusive a do
   pré-alerta. Pergunta de operação sem resposta vira adivinhação.

## ⚠️ O CANAL É A PARTE QUE MATA EM SILÊNCIO

`send_campaign()` **não serve para entregador**. Ela força
`canal=CANAL_CAMPANHA` = `inksa_ofertas_som`, que é canal do app do CLIENTE — e
o Android **descarta sem avisar** notificação cujo canal o app de destino não
criou. O app do Entregador cria `inksa_urgente` (JS), `inksa_urgente_v3` (JS) e
`inksa_urgente_v2` (nativo, 1.0.7+). Foi exatamente esse o apagão de 29/09/2026,
que calou o "Novo pedido recebido!" do Parceiro por um dia.

Por isso aqui vai `send_push_notification(..., urgente=True,
destino='entregador')`, que passa pelo `_canal_urgente('entregador')` e respeita
a chave `push_canal_entregador`. Mudar isso sem ler aquele comentário é repetir
o apagão.

## AS TRÊS AUDIÊNCIAS

São as mesmas três ideias que já existem em `carga.py` e `acordar_entregador.py`,
traduzidas para "quem dá sinal", porque um aviso escrito à mão não tem peso nem
coordenada de restaurante pra filtrar:

    trabalhando : online agora ou sinal nas últimas 3 h  (quem está na rua)
    ativos      : sinal nos últimos 7 dias               (quem ainda aparece)
    todos       : todo aprovado com aparelho registrado  (chamar de volta)

⚠️ **Coordenada NÃO entra no filtro, de propósito.** Ela decide despacho, não
recado: entregador sem lat/lng consegue ler "entre no app" igual aos outros — e
é justamente quem mais precisa do recado.
"""

import logging

logger = logging.getLogger(__name__)

# chave -> (rótulo, pedaço de SQL). O SQL fica aqui e não na rota pra que o
# número do preview e o envio NUNCA saiam de listas diferentes — foi assim que
# o cartão de pedidos cancelados passou meses mentindo.
AUDIENCIAS = {
    "trabalhando": (
        "Trabalhando agora",
        "(dp.is_available IS TRUE OR dp.last_heartbeat > now() - interval '3 hours')",
    ),
    "ativos": (
        "Deram sinal nos últimos 7 dias",
        "dp.last_heartbeat > now() - interval '7 days'",
    ),
    "todos": (
        "Todos com o app instalado",
        "TRUE",
    ),
}
AUDIENCIA_PADRAO = "ativos"

# Limites do texto. Notificação do Android corta sozinha bem antes disso; o
# teto existe pra não guardar romance no banco nem estourar o payload do FCM.
MAX_TITULO = 65
MAX_CORPO = 240


def _sql_alvos(onde):
    return f"""
        SELECT dp.id,
               dp.fcm_token,
               NULLIF(TRIM(CONCAT_WS(' ', dp.first_name, dp.last_name)), '') AS nome,
               dp.vehicle_type AS veiculo,
               dp.is_available AS online,
               dp.last_heartbeat,
               floor(EXTRACT(EPOCH FROM (now() - dp.last_heartbeat)) / 3600)::int AS horas_sem_sinal
          FROM delivery_profiles dp
         WHERE dp.approved IS TRUE
           AND NULLIF(TRIM(dp.fcm_token), '') IS NOT NULL
           AND {onde}
      ORDER BY dp.is_available DESC, dp.last_heartbeat DESC NULLS LAST
    """


def listar_alvos(conn, audiencia):
    """Quem receberia. Não envia nada — é o preview do botão.

    Devolve (chave_normalizada, rótulo, [linhas]).
    """
    chave = (audiencia or AUDIENCIA_PADRAO).strip().lower()
    if chave not in AUDIENCIAS:
        chave = AUDIENCIA_PADRAO
    rotulo, onde = AUDIENCIAS[chave]

    with conn.cursor() as cur:
        cur.execute(_sql_alvos(onde))
        colunas = [c[0] for c in cur.description]
        linhas = [dict(zip(colunas, r)) for r in cur.fetchall()]
    return chave, rotulo, linhas


def _gravar(conn, courier_id, origem, audiencia, titulo, corpo,
            entregue, erro, enviado_por):
    """Uma linha por aparelho. Falha aqui nunca derruba o envio."""
    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO courier_push_log
                    (courier_id, origem, audiencia, titulo, corpo,
                     entregue, erro, enviado_por)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """, (str(courier_id), origem, audiencia, titulo, corpo,
                  bool(entregue), (erro or None), (str(enviado_por) if enviado_por else None)))
    except Exception:
        logger.warning("Nao deu pra gravar courier_push_log", exc_info=True)


def enviar(conn, alvos, titulo, corpo, origem, audiencia=None,
           enviado_por=None, dados=None, tag="aviso_inksa"):
    """Manda o mesmo aviso pra cada alvo e grava uma linha por aparelho.

    `alvos` = lista de dicts com ao menos `id` e `fcm_token`.

    ⚠️ `tag` fixa de propósito: dois avisos seguidos se SUBSTITUEM na tela em
    vez de empilhar. Chamada pra trabalhar que vira pilha de 5 notificações é
    o caminho mais curto pro entregador silenciar o app — e quem silencia não
    religa.

    Devolve {enviados, falhas, erros:[...]}.
    """
    from ..services.notification_service import send_push_notification

    resultado = {"enviados": 0, "falhas": 0, "erros": []}
    for a in alvos:
        token = (a.get("fcm_token") or "").strip()
        if not token:
            continue
        detalhe = {}
        ok = False
        try:
            ok = send_push_notification(
                token, titulo, corpo,
                {"type": origem, **(dados or {})},
                urgente=True,
                # Ver o aviso no topo: canal errado some em silêncio.
                destino="entregador",
                tag=tag,
                detalhe=detalhe,
            )
        except Exception as e:                      # pragma: no cover
            detalhe["erro"] = f"{type(e).__name__}: {e}"

        if ok:
            resultado["enviados"] += 1
        else:
            resultado["falhas"] += 1
            motivo = detalhe.get("erro") or "o FCM recusou sem dizer o motivo"
            resultado["erros"].append(f"{a.get('nome') or 'entregador'}: {motivo}")

        _gravar(conn, a["id"], origem, audiencia, titulo, corpo,
                ok, detalhe.get("erro"), enviado_por)

    try:
        conn.commit()
    except Exception:
        logger.warning("Nao deu pra fechar a transacao do courier_push_log", exc_info=True)

    logger.info("[PUSH ENTREGADOR] origem=%s audiencia=%s: %d enviados, %d falhas",
                origem, audiencia, resultado["enviados"], resultado["falhas"])
    return resultado
