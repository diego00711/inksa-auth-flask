"""Trava de contato e destino: pedido que ninguém consegue achar nem confirmar.

Nasceu em payment.py em 21/12/2026 e foi movida para cá em 22/12/2026, quando
se descobriu que ela cobria DOIS dos TRÊS caminhos de criação de pedido — o
`POST /api/orders/` em routes/orders.py ficou de fora. A lição já estava
escrita dentro do próprio orders.py, ao lado de outra trava:

    "Terceiro dos três caminhos de criação (os outros dois estão em
     payment.py); regra que entra só em dois vira buraco pelo terceiro."

Morar em utils/ é o que impede a terceira cópia de nascer divergente: os três
chamadores importam ESTA função, não uma parecida.
"""

import logging
import re

from .helpers import supabase_admin

# Caixa que contém o Brasil inteiro, com folga. Coordenada fora disso é dado
# forjado ou unidade trocada (grau x radiano, lat/lng invertidos).
_BR_LAT = (-34.0, 6.0)
_BR_LNG = (-74.5, -33.0)

_MSG_SEM_TELEFONE = ("Para fechar o pedido, cadastre um telefone com DDD no seu "
                     "perfil. A loja precisa dele para confirmar a entrega.")
_MSG_SEM_ENDERECO = "Escolha um endereço de entrega antes de finalizar o pedido."
_MSG_SEM_PONTO = ("Não conseguimos localizar seu endereço no mapa. Abra o "
                  "endereço e confirme o ponto antes de finalizar.")
_MSG_FORA = ("O endereço escolhido não parece válido. Selecione o "
             "endereço pelo mapa e tente de novo.")


def _coordenada_valida(lat, lng):
    """(True, None) quando o par serve para o entregador seguir."""
    try:
        lat = float(lat)
        lng = float(lng)
    except (TypeError, ValueError):
        return False, None
    # Zero não é coordenada, é campo vazio que passou por número. Zero não é
    # nulo — a lição que deixou loja invisível por 13 dias neste mesmo banco.
    if lat == 0 or lng == 0:
        return False, None
    if not (_BR_LAT[0] <= lat <= _BR_LAT[1] and _BR_LNG[0] <= lng <= _BR_LNG[1]):
        return False, 'fora'
    return True, None


def falta_contato_ou_destino(client_profile_id, dados, eh_retirada):
    """(True, mensagem) quando o pedido não tem como ser achado nem confirmado.

    Em 21/12/2026 alguém de fora abriu 9 contas com e-mail descartável e fechou
    3 pedidos em dinheiro de R$ 47,90 no Burguer recanto, todos para "Rua das
    Flores, 100, Centro". O motoboy saiu, rodou e voltou sem entregar: a rua
    existe em Lages, mas fica na ÁREA INDUSTRIAL, não no Centro — e a loja não
    tinha nenhum telefone para ligar e confirmar. Quem pagou a comida e a
    viagem foi o parceiro.

    Duas exigências, e as duas valem para TODO pedido:

    1. CONTATO. 37 dos 71 clientes não tinham telefone nenhum no cadastro.
       Pedido em dinheiro sem telefone é entrega às cegas: se o endereço
       falhar, não há para quem ligar. Exigimos 10 ou 11 dígitos (fixo ou
       celular com DDD) e recusamos número de um dígito só repetido, que é o
       formato preferido de quem está inventando ("99999999999").

    2. DESTINO. Endereço escrito não basta — foi exatamente o que falhou aqui.
       Só passa com COORDENADA, que é o que o entregador de fato segue.

       A coordenada é lida do payload e, se ele não trouxer, do PERFIL do
       cliente. Os dois caminhos de payment.py mandam no payload; o
       `POST /api/orders/` não manda coordenada de cliente nenhuma, e sem o
       fallback a trava barraria todo pedido legítimo por lá.

       Na RETIRADA não se exige destino: quem se desloca é o cliente. Mas o
       contato continua valendo, porque a loja precisa avisar que ficou pronto.

    Fail-OPEN de propósito: se a consulta ao perfil falhar, deixa passar e
    registra. Esta função protege contra pedido mal-formado, não contra o banco
    estar fora do ar — barrar venda legítima por instabilidade nossa custa mais
    caro que o problema que ela resolve.
    """
    try:
        _r = (supabase_admin.table('client_profiles')
                 .select('phone, latitude, longitude')
                 .eq('id', str(client_profile_id))
                 .limit(1).execute())
        _perfil = (_r.data[0] if _r.data else {}) or {}
    except Exception as e:
        logging.warning("⚠️ Não deu pra conferir o contato de %s: %s",
                        client_profile_id, e)
        return False, None

    # 1) CONTATO
    _dig = re.sub(r'\D', '', str(_perfil.get('phone') or ''))
    if len(_dig) not in (10, 11) or len(set(_dig)) == 1:
        return True, _MSG_SEM_TELEFONE

    # 2) DESTINO — só para quem recebe em casa.
    if eh_retirada:
        return False, None

    dados = dados or {}
    if not str(dados.get('delivery_address') or '').strip():
        return True, _MSG_SEM_ENDERECO

    _ok, _motivo = _coordenada_valida(dados.get('client_latitude'),
                                      dados.get('client_longitude'))
    if not _ok and _motivo != 'fora':
        # Payload sem coordenada: tenta a do cadastro antes de barrar.
        _ok, _motivo = _coordenada_valida(_perfil.get('latitude'),
                                          _perfil.get('longitude'))
    if _motivo == 'fora':
        logging.warning("⛔ Coordenada fora do Brasil no pedido de %s",
                        client_profile_id)
        return True, _MSG_FORA
    if not _ok:
        return True, _MSG_SEM_PONTO

    return False, None
