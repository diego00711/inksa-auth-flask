"""Pré-alerta: chama entregador ANTES de o pedido existir.

Ideia do Diego (02/12/2026): quando um cliente está montando o carrinho e não
há nenhum entregador online, avisar os entregadores já — em vez de esperar a
loja aceitar o pedido. Dá a eles uns minutos de vantagem pra entrar no app.

JÁ EXISTIA METADE DISSO. O aviso de "não há entregador online, entre no app"
mora em routes/orders.py e dispara no ACEITE da loja. Este módulo é o degrau
anterior, e por isso é mais tímido: lá existe um pedido pago de verdade; aqui
existe só um carrinho, que pode nunca virar pedido.

TRÊS DECISÕES QUE NÃO SÃO ÓBVIAS

1. **A rota não envia nada.** A rota do frete (delivery_calculator) só deixa
   um sinal na memória; quem envia é o job do scheduler. Dois motivos: o
   `_notify` é SÍNCRONO de propósito (trocar por thread quebrou os pushes em
   29/08/2026) e o frete está no caminho crítico do checkout. Em 02/12 havia
   23 entregadores com token — enfiar 23 chamadas ao FCM dentro do carrinho
   deixaria o cliente esperando pra avisar gente que talvez nem vá trabalhar.
   O scheduler roda NO MESMO PROCESSO, então o sinal em memória basta e não
   precisa de tabela nenhuma.

2. **A audiência é mais estreita que a do resgate.** `tokens_de_resgate`
   acorda TODO apto, inclusive quem sumiu há meses — e está certo, pra um
   pedido pago. Aqui não há pedido, então acordar os 23 seria gastar o canal
   com uma corrida hipotética. Mira em quem deu sinal nos últimos dias.
   O custo de errar é alto e assimétrico: entregador que silencia a
   notificação do app NÃO religa.

3. **Trava de intervalo global.** O carrinho chama o frete a cada alteração
   (item, endereço, cupom). Sem trava, um cliente indeciso viraria uma
   metralhadora de push.

⚠️ O sinal e a trava vivem em MEMÓRIA do processo. Reinício do Render zera os
dois: o pior caso é um push a mais logo após um deploy. Não vale tabela.
"""

import logging
import threading
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

# De quanto em quanto tempo, no máximo, os entregadores podem ser acordados
# por carrinho. É o número que separa "aviso útil" de "perseguição".
MINUTOS_ENTRE_PREALERTAS = 20

# Sinal mais velho que isto é lixo: o cliente já fechou o app ou já pediu.
# Menor que o intervalo do job seria perder sinal; muito maior seria avisar
# sobre um carrinho que não existe mais.
MINUTOS_DE_VALIDADE_DO_SINAL = 6

# Quem não deu sinal neste prazo não está trabalhando — está fora. Pré-alerta
# para esse grupo é ruído, e ruído custa o canal. (Pedido PAGO é outra
# história: lá o resgate acorda todo mundo, e deve mesmo.)
DIAS_DE_ENTREGADOR_ATIVO = 7

_trava = threading.Lock()
_sinal = None          # dict com o último carrinho sem entregador
_ultimo_envio = None   # datetime UTC do último push disparado


def registrar_carrinho_sem_entregador(peso_kg, rest_lat, rest_lng, distancia_km):
    """Chamado PELA ROTA. Só anota — não consulta banco, não envia nada.

    Tem que ser barato: roda dentro do cálculo de frete, que o cliente espera.
    """
    global _sinal
    try:
        with _trava:
            _sinal = {
                "em": datetime.now(timezone.utc),
                "peso_kg": peso_kg,
                "lat": rest_lat,
                "lng": rest_lng,
                "distancia_km": distancia_km,
            }
    except Exception:
        # Carrinho jamais pode quebrar por causa de um aviso opcional.
        logger.warning("Nao deu pra registrar o sinal de pre-alerta", exc_info=True)


def _apto_ativo(apto):
    """Deu sinal de vida nos últimos DIAS_DE_ENTREGADOR_ATIVO dias?"""
    if apto.get("online"):
        return True
    hb = apto.get("last_heartbeat")
    if not hb:
        return False
    if hb.tzinfo is None:
        hb = hb.replace(tzinfo=timezone.utc)
    return hb >= datetime.now(timezone.utc) - timedelta(days=DIAS_DE_ENTREGADOR_ATIVO)


def despachar_prealerta():
    """Chamado PELO SCHEDULER. Envia o push se houver sinal fresco.

    Devolve dict com o que aconteceu — nunca levanta.
    """
    global _sinal, _ultimo_envio
    agora = datetime.now(timezone.utc)

    with _trava:
        sinal = _sinal
        if not sinal:
            return {"pulou": "sem sinal"}
        if sinal["em"] < agora - timedelta(minutes=MINUTOS_DE_VALIDADE_DO_SINAL):
            _sinal = None
            return {"pulou": "sinal velho"}
        if _ultimo_envio and _ultimo_envio > agora - timedelta(minutes=MINUTOS_ENTRE_PREALERTAS):
            return {"pulou": "dentro da trava de intervalo"}
        # Consome o sinal JÁ, com a trava na mão. Se o envio falhar depois,
        # perde-se um aviso — melhor que dois jobs disparando o mesmo.
        _sinal = None

    try:
        from .carga import _aptos, contar_capazes
        from .platform_settings import get_settings
        st = get_settings()

        # Reconfere AGORA: entre o carrinho e este job alguém pode ter
        # entrado. Avisar "ninguém online" com gente online é mentira.
        _cap, _onl = contar_capazes(sinal["peso_kg"], sinal["lat"], sinal["lng"],
                                    st, distancia_km=sinal["distancia_km"])
        if _cap is None:
            return {"pulou": "nao deu pra apurar entregadores"}
        if not _cap:
            # Zero capazes é ESTRUTURAL: ninguém cadastrado comporta esta
            # carga aqui. Avisar não resolve — mesma regra do aviso no aceite.
            return {"pulou": "nenhum entregador capaz (estrutural)"}
        if _onl:
            return {"pulou": f"{_onl} ja online"}

        aptos = _aptos(sinal["peso_kg"], sinal["lat"], sinal["lng"], st,
                       distancia_km=sinal["distancia_km"])
        tokens = [a["fcm_token"] for a in aptos if a["fcm_token"] and _apto_ativo(a)]
        if not tokens:
            logger.info("[PREALERTA] Carrinho sem entregador, mas ninguem ativo "
                        "nos ultimos %d dias — nada enviado", DIAS_DE_ENTREGADOR_ATIVO)
            return {"candidatos": len(aptos), "enviados": 0,
                    "pulou": "ninguem ativo pra avisar"}

        from ..services.notification_service import send_push_notification
        enviados = 0
        for t in tokens:
            try:
                send_push_notification(
                    t,
                    "Tem cliente montando pedido 🛵",
                    "Um cliente está fechando um pedido agora e não há nenhum "
                    "entregador online. Entre no app pra não perder a corrida.",
                    {"type": "prealerta"},
                    urgente=True,
                    # 'entregador': canal que o app de destino não criou faz o
                    # Android descartar em silêncio.
                    destino="entregador",
                    # Etiqueta própria: este aviso se substitui, e NÃO se
                    # mistura com a oferta de um pedido real (oferta_<id>).
                    tag="prealerta_carrinho",
                )
                enviados += 1
            except Exception:
                logger.warning("[PREALERTA] falha ao avisar um entregador", exc_info=True)

        with _trava:
            _ultimo_envio = datetime.now(timezone.utc)
        logger.info("[PREALERTA] Carrinho sem entregador online: %d de %d apto(s) avisado(s)",
                    enviados, len(aptos))
        return {"candidatos": len(aptos), "enviados": enviados}
    except Exception:
        logger.exception("[PREALERTA] ciclo falhou")
        return {"erro": "excecao no ciclo"}
