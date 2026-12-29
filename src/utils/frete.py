# src/utils/frete.py
"""A conta do frete da plataforma, num lugar só.

Dois leitores, e é por isso que ela mora aqui:

  1. a COTAÇÃO, no carrinho (`delivery_calculator`) — o número que o cliente vê;
  2. a VALIDAÇÃO, no fechamento (`payment.py`) — o número que vale.

Precisam dar exatamente o mesmo resultado. Enquanto a conta existia só na
cotação, o fechamento aceitava o `delivery_fee` que o app mandasse: dava pra
fechar pedido com frete zero, e quem pagava a conta era o entregador, que
recebe o frete menos a taxa de administração. Ele só descobriria depois de ter
rodado.

Duas contas separadas divergem — é questão de tempo. Uma só não tem como.
"""
from .carga import frete_da_carga


def _num(v, default=0.0):
    try:
        return float(str(v).replace(',', '.'))
    except (TypeError, ValueError):
        return default


def faixas_validas(tiers):
    """Faixas de frete da entrega propria, normalizadas e em ordem de distancia.

    Formato: [{"ate_km": 3, "valor": 8}, ...]. Qualquer coisa que nao de pra usar
    vira [], e quem chama cai na taxa fixa em vez de quebrar.
    """
    if not isinstance(tiers, list):
        return []
    faixas = []
    for f in tiers:
        if not isinstance(f, dict):
            continue
        ate_km = _num(f.get('ate_km'), -1)
        valor = _num(f.get('valor'), -1)
        if ate_km <= 0 or valor < 0:
            continue
        faixas.append({'ate_km': ate_km, 'valor': valor})
    return sorted(faixas, key=lambda f: f['ate_km'])


def frete_por_faixa(tiers, distancia_km):
    """Frete da faixa que cobre essa distancia. Devolve (valor, metodo).

    (None, None) quando a loja nao tem faixas utilizaveis, quando a distancia
    nao da pra calcular, ou quando ela passa da ultima faixa. Quem chama decide
    o que fazer: a cotacao recusa o endereco, o fechamento mantem a taxa fixa.

    Mora aqui pelo mesmo motivo do calcular_frete: a cotacao do carrinho e a
    validacao do fechamento TEM que dar o mesmo numero. Se a loja cobra por
    faixa e so a cotacao souber disso, o cliente ve um preco e paga outro.
    """
    faixas = faixas_validas(tiers)
    if not faixas or distancia_km is None:
        return (None, None)
    faixa = next((f for f in faixas if distancia_km <= f['ate_km']), None)
    if faixa is None:
        return (None, None)
    return (round(faixa['valor'], 2), 'Faixa da loja: ate %g km' % faixa['ate_km'])


def calcular_frete(distancia_km, peso_kg=0, settings=None):
    """Frete da plataforma em R$, e o texto que explica a conta.

    Devolve (valor, metodo). O `metodo` é o que aparece pro cliente e no log —
    frete sem explicação vira reclamação.

    A classe do veículo vem do PESO do pedido, não de quem vai entregar: no
    momento da cotação não existe entregador. Ver carga.frete_da_carga.
    """
    settings = settings or {}
    base = _num(settings.get('fixed_delivery_fee'), 5.0)
    por_km = _num(settings.get('per_km_delivery_fee'), 1.5)
    livre = _num(settings.get('free_delivery_threshold_km'), 1.0)
    dist = max(0.0, _num(distancia_km, 0.0))

    fixo_carga, km_carga, _chave, rotulo = frete_da_carga(peso_kg, settings)
    km_efetivo = km_carga if km_carga is not None else por_km

    valor = base + fixo_carga
    if dist > livre:
        valor += (dist - livre) * km_efetivo
        metodo = f"Taxa base R$ {base:.2f} + R$ {km_efetivo:.2f}/km extra"
    else:
        metodo = f"Taxa base R$ {base:.2f} (dentro do limite gratuito)"

    if fixo_carga or km_carga is not None:
        metodo += f" + carga de {rotulo} (R$ {fixo_carga:.2f})"

    return round(valor, 2), metodo
