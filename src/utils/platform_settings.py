"""
Leitura de configurações da plataforma (tabela platform_settings) com cache em memória.

A tabela tem schema chave/valor (TEXT). Esta camada interpreta os tipos
para o restante do backend e mantém um cache simples por TTL para evitar
ir ao Postgres a cada cálculo de frete/repasse.

Uso:
    from src.utils.platform_settings import get_settings, get_decimal, invalidate_cache
    s = get_settings()
    fixed_fee = s["fixed_delivery_fee"]  # Decimal
"""
import logging
import os
import threading
import time
from decimal import Decimal, InvalidOperation

from .helpers import get_db_connection

logger = logging.getLogger(__name__)

_CACHE_TTL_SECONDS = int(os.environ.get("PLATFORM_SETTINGS_TTL", "60"))
_cache: dict | None = None
_cache_expires_at: float = 0.0
_lock = threading.Lock()


# Valores tipados que o restante do código consome.
# Defaults batem com os valores semeados na migration.
_DEFAULTS: dict[str, Decimal] = {
    "fixed_delivery_fee":         Decimal("3.00"),
    "per_km_delivery_fee":        Decimal("1.50"),
    "free_delivery_threshold_km": Decimal("2.00"),
    # FATOR DE RUA — converte a distância em LINHA RETA na distância que a moto
    # realmente roda.
    #
    # O frete é calculado com Haversine, que é a distância que um pássaro voa.
    # Ninguém entrega em linha reta: contorna quarteirão, respeita mão única,
    # atravessa em ponte. Sem correção, TODO frete sai barato — sempre, e mais
    # ainda nas entregas curtas, que são a maioria numa cidade do porte de Lages.
    #
    # Medido na rua pelo Diego em 29/08/2026: Yo!Frango -> Rua Dr. Jorge Bleyer
    # deu 1,00 km em linha reta e MAIS DE 1,5 km de percurso real. Erro de 50%.
    # E como o primeiro km é grátis, aquele 1,00 km caía exatamente na faixa que
    # zera o adicional: o pedido saiu com o frete base cravado.
    #
    # 1.4 é o número que a logística urbana usa pra malha de cidade. É
    # aproximação, não verdade: quem acerta é roteamento de verdade (o que o
    # Uber faz). Fica editável justamente pra calibrar com medições reais em vez
    # de discutir o valor no código.
    "road_distance_factor":       Decimal("1.40"),
    # Capacidade de carga por veículo (kg). Estavam SÓ em utils/carga.py, o que
    # deixava os campos do admin inertes: get_settings() não devolvia a chave e
    # carga.capacidades() caía no padrão dela. Ninguém notou porque o padrão do
    # código e o valor do banco eram iguais.
    "capacidade_kg_bike":         Decimal("8"),
    "capacidade_kg_moto":         Decimal("20"),
    "capacidade_kg_carro":        Decimal("80"),
    "capacidade_kg_utilitario":   Decimal("300"),
    # Distância máxima da ENTREGA por veículo (km). 0 = sem limite.
    "entrega_max_km_bike":        Decimal("5"),
    "entrega_max_km_moto":        Decimal("0"),
    "entrega_max_km_carro":       Decimal("0"),
    "entrega_max_km_utilitario":  Decimal("0"),
    "commission_rate":            Decimal("0.10"),  # 0..1, não 10
    # RETIRADA NO LOCAL: fator sobre a comissão cheia (0.5 = metade). Decisão do
    # Diego em 06/09/2026. Na retirada a loja faz mais (atende o balcão) e a
    # Inksa entrega só a vitrine e o pagamento — cobrar igual à entrega dá
    # argumento pro parceiro. 1 = cobra igual; 0 = não cobra nada.
    "pickup_commission_factor":   Decimal("0.5"),
    "delivery_base_fee":          Decimal("5.00"),  # legado (modelo antigo de repasse)
    "delivery_per_km_fee":        Decimal("1.00"),  # legado (modelo antigo de repasse)
    # Taxa de administração retida pela plataforma sobre o frete (0..1).
    # O entregador recebe o frete integral MENOS esta taxa. Editável no admin
    # (campo "Taxa de administração sobre o frete", key financial_delivery_commission).
    "financial_delivery_commission": Decimal("0.15"),
    # TAXA DE COLETA — paga ao entregador pela ida ATE A LOJA.
    #
    # O frete e calculado da LOJA ate o cliente. A perna de antes, de onde o
    # entregador esta ate a loja, nunca foi paga por ninguem. Medido em
    # 09/12/2026 (uma entrega da Me Mimei): o sistema contou
    # 5,5 km e o odometro dele deu 9 km. Quase 3,5 km por conta propria.
    #
    # Bancada pela PLATAFORMA: o frete cobrado do cliente NAO muda. Por isso
    # `margem_frete` passa a ser negativa em toda entrega — e esse e o valor
    # certo: e o subsidio aparecendo num campo que da pra auditar, em vez de
    # sumir como some o desconto do Clube.
    #
    # Editavel no admin (Configuracoes > Taxas). 0 desliga.
    "courier_pickup_fee":         Decimal("2.50"),
    # COLETA POR DISTANCIA (21/12/2026). A taxa fixa acima resolveu meia
    # questao: ela paga a segunda perna, mas paga igual pra quem esta na porta
    # da loja e pra quem atravessa a cidade. O entregador faz essa conta antes
    # de aceitar, e recusa.
    #
    # Medido na corrida da Me Mimei de 18/12: frete 11,41 + coleta 2,50 =
    # 13,91 de repasse. Quem ja estava na loja rodava 6,4 km e ganhava R$ 2,17
    # por km; quem estava 6 km antes rodava 14,8 km pelo MESMO dinheiro e
    # ganhava R$ 0,94. No limite do raio da moto, 15 km, dava R$ 0,51. O
    # Fernando, que tambem roda pro iFood, apontou exatamente isso.
    #
    # Agora: coleta = base + por_km * km_ate_a_loja, limitada pelo teto.
    # Com 1,00 + 1,00/km, quem esta a ~1 km recebe os mesmos 2,50 de antes;
    # mais perto recebe menos, mais longe recebe mais. E o mesmo efeito de
    # bolso coletivo que o iFood faz, sem precisar de tabela separada.
    #
    # ⚠️ `courier_pickup_fee` acima continua sendo usada, como PISO e como
    # valor de quando nao se sabe a distancia — na criacao do pedido ainda nao
    # existe entregador, entao nao existe km de coleta.
    "courier_pickup_base_fee":    Decimal("1.00"),
    "courier_pickup_per_km_fee":  Decimal("1.00"),
    "courier_pickup_fee_max":     Decimal("12.00"),
    # ESCALADA DA OFERTA. Quando ninguem aceita, o motor passa ao proximo
    # entregador com o MESMO valor — e o segundo recusa pela mesma razao que o
    # primeiro. A cada recusa o valor sobe um degrau, ate o teto.
    #
    # So custa dinheiro na corrida que ja estava morrendo: quem aceita de
    # primeira nao gera degrau nenhum. E se calibra sozinho, porque quem diz
    # qual e o preco certo e a rua, nao o chute de quem configurou.
    #
    # O numero de recusas sai de `orders.offer_passed_ids`, que o motor ja
    # mantem — nao ha contador paralelo pra dessincronizar.
    # Passo 0 desliga a escalada.
    "courier_offer_bonus_step":   Decimal("2.00"),
    "courier_offer_bonus_max":    Decimal("6.00"),
    # Raio de atendimento em km (chave já existente e editável no admin em
    # "Raio máximo de entrega"). O cliente só vê restaurantes dentro deste raio
    # dele, e o entregador só vê pedidos cujo restaurante está dentro deste raio
    # dele. É o que separa as cidades sem misturar tudo (cada um vê o que é da
    # sua região).
    "platform_max_delivery_radius": Decimal("15"),
    # Indique e ganhe. Estes números mudaram três vezes numa tarde só — deixar
    # no código significa um deploy por ajuste de campanha. Editáveis no admin.
    # referral_enabled: 0 desliga o programa sem apagar nada do que já foi dado.
    "referral_enabled":        Decimal("1"),
    "referral_reward_brl":     Decimal("5"),    # prêmio por indicação qualificada
    "referral_min_order_brl":  Decimal("50"),   # subtotal mínimo pra usar o cupom
    "referral_validity_days":  Decimal("30"),
    "referral_monthly_cap":    Decimal("10"),   # indicações premiadas por mês
    # Mínimo do FRETE GRÁTIS do convidado. 0 = sem mínimo (padrão).
    # É separado do mínimo do cupom de quem indica de propósito: exigir valor
    # logo no pedido de estreia derruba a conversão onde ela é mais frágil. Mas
    # sem mínimo nenhum, um pedido de R$15 com frete grátis dá prejuízo — então
    # a régua fica aqui, pra ser decidida com número na mão e não no código.
    "referral_welcome_min_brl": Decimal("0"),
    # Raio POR TIPO DE VEÍCULO (km). Bike alcança menos que moto/carro. Se um
    # deles ficar 0/vazio, cai no platform_max_delivery_radius acima. 'outro'
    # sempre usa o raio global. Editável no admin.
    "delivery_radius_bike_km":  Decimal("2"),
    "delivery_radius_moto_km":  Decimal("8"),
    "delivery_radius_carro_km": Decimal("10"),
    # Utilitário alcança mais: é quem faz a entrega grande, que compensa rodar.
    "delivery_radius_utilitario_km": Decimal("15"),
    # Motor de atribuição de pedidos. dispatch_assign_enabled: 0 = broadcast
    # (todos no raio veem, padrão atual), 1 = atribuição (oferta ao mais
    # próximo com timeout). offer_seconds: tempo da oferta. decline_cooldown_min:
    # minutos sem receber ofertas após RECUSAR.
    # PAUSA GERAL DA PLATAFORMA. 1 = nenhum pedido novo entra; 0 = normal.
    #
    # ⚠️ Existia como interruptor no admin desde sempre, prometendo "bloqueia
    # acesso de clientes e parceiros", e NÃO FAZIA NADA: a chave nunca esteve
    # nesta lista nem na cópia do _normalize, que é a armadilha das "duas
    # listas" descrita logo acima. Ligar e achar que a plataforma parou é pior
    # que não ter o botão.
    #
    # Hoje ele faz uma coisa só, e é a que importa: recusa a CRIAÇÃO de pedido
    # nos dois caminhos do payment.py. Não desloga ninguém, não esconde a
    # vitrine e não derruba o painel do parceiro — pedido em andamento segue
    # até o fim.
    "platform_maintenance_mode":    Decimal("0"),
    "dispatch_assign_enabled":      Decimal("1"),
    "dispatch_offer_seconds":       Decimal("30"),
    "dispatch_decline_cooldown_min": Decimal("15"),
    # PESOS da escolha do entregador (só ordenam quem JÁ passou nos filtros de
    # raio/cooldown/cadastro). Somam 100 por convenção, mas qualquer proporção
    # funciona — o que vale é o peso relativo. Editáveis no admin.
    #   distance = perto do restaurante (eficiência: cliente espera menos)
    #   idle     = há quanto tempo está sem entregar (justiça: quem está parado)
    #   rating   = nota das avaliações (qualidade do serviço)
    #   balance  = poucas entregas hoje (espalha a renda entre os entregadores)
    # Deixar distance=100 e o resto 0 reproduz o comportamento antigo
    # ("sempre o mais próximo").
    "dispatch_weight_distance":     Decimal("50"),
    "dispatch_weight_idle":         Decimal("20"),
    "dispatch_weight_rating":       Decimal("15"),
    "dispatch_weight_balance":      Decimal("15"),
    # Referências de normalização:
    # idle_target_minutes: parado por este tempo já vale nota máxima em "idle".
    # daily_target: nº de entregas no dia em que o bônus de "balance" zera.
    "dispatch_idle_target_minutes": Decimal("60"),
    "dispatch_daily_target":        Decimal("10"),
    # Nota atribuída a quem ainda NÃO tem avaliação. Sem isso o novato entraria
    # com nota 0 e nunca receberia pedido pra ser avaliado.
    "dispatch_default_rating":      Decimal("4"),
    # FRETE POR CLASSE DE VEÍCULO. Cobra-se pelo que o PEDIDO exige (peso), não
    # pelo veículo de quem aceita — o frete é cotado no checkout, antes de
    # existir entregador. O 'fixo' soma à taxa base e paga o trabalho de
    # carregar; o 'km' SUBSTITUI o per_km e paga o custo de rodar (carro faz
    # ~10 km/L contra ~35 da moto). Bike e moto não têm adicional: são a
    # referência que fixed_delivery_fee/per_km_delivery_fee já cobrem.
    "frete_adicional_carro":       Decimal("8.00"),
    "frete_km_carro":              Decimal("2.50"),
    "frete_adicional_utilitario":  Decimal("25.00"),
    "frete_km_utilitario":         Decimal("3.50"),
    # Teto de desconto (%) que o PARCEIRO pode criar no cupom dele. Trava de
    # segurança: o desconto sai do repasse dele, então um "90" digitado por
    # engano viraria prejuízo. Não limita os cupons criados pela Inksa.
    "coupon_max_discount_pct":      Decimal("30"),
    # Logoff automático por inatividade (minutos) nos apps Parceiro e Entregador.
    # 0/vazio = desliga o recurso. Editável no admin.
    "idle_logout_minutes":          Decimal("60"),
    # PEDIDO PARADO NA LOJA — dois cutucões, contados do ACEITE.
    #
    # A loja aceita, começa a produzir e esquece de mexer no status. O pedido
    # #1044 (12/12/2026) ficou 28 min em "aceito" com o cliente esperando e
    # NENHUM entregador chamado — porque o motor só oferta a corrida quando o
    # status vira `ready`. O parceiro não sabe disso; pra ele o pedido está
    # andando.
    #
    # Os dois contam de `accepted_at`, que é exato e nunca é reescrito
    # (⚠️ `updated_at` não serve: o repasse mexe nele — ver
    # inksa-repasses-estado). 0 desliga cada um separadamente.
    #
    # 1º: ainda em "aceito" depois disto → "toque em Preparando".
    "pedido_parado_min":            Decimal("10"),
    # PEDIDO QUE A LOJA NUNCA ACEITOU — o degrau ANTES dos dois acima.
    #
    # Os de cima contam de `accepted_at` e por isso não enxergam o pedido que
    # ficou em `pending`: pra eles ele nem existe. Em 13/12/2026 o #1045 passou
    # 29 minutos parado assim, em silêncio absoluto — nem a loja, nem o admin,
    # nem o cliente foram avisados — e o cliente cancelou sozinho.
    #
    # Este conta de `created_at`, e o aviso vai pro ADMIN por e-mail, não pra
    # loja: a loja que deixa pedido morrer é justamente a que não ouve push
    # (celular com o painel pelo site — ver fcm_platform). 0 desliga.
    "pedido_sem_aceite_min":        Decimal("8"),
    # OFERTA ANTECIPADA — chamar o entregador ANTES da comida ficar pronta.
    #
    # Até 12/12/2026 a corrida só era ofertada no "Pronto", então a perna de
    # ida à loja acontecia TODA depois da comida pronta: ela esfriava no balcão
    # enquanto o motor procurava alguém e ele cavalgava até lá.
    #
    # Agora o pedido entra na fila de oferta `oferta_antecipada_min` minutos
    # depois de virar "preparando", pra ele viajar enquanto a comida frita.
    #
    # ⚠️ O preço disto é o entregador ESPERANDO no balcão, de graça, e sem
    # poder pegar outra corrida (entrega em sequência está fechada). Por isso
    # NÃO é zero: a folga existe pra ele chegar perto da hora, não antes dela.
    # Subir este número = menos espera pro entregador e mais espera pro cliente.
    # 0 DESLIGA e volta ao comportamento antigo (oferta só no "pronto").
    "oferta_antecipada_min":        Decimal("15"),
    # 2º: ainda não chegou em "pronto" depois disto → é este que destrava o
    # entregador, por isso o prazo é mais largo e a mensagem é outra.
    "pedido_sem_pronto_min":        Decimal("35"),
    # Minutos SEM SINAL DE VIDA até o entregador ser marcado offline.
    #
    # ⚠️ NÃO confundir com idle_logout_minutes. Aquele DESLOGA a sessão; este só
    # tira da fila de corridas. São mecanismos separados, e mexer num não afeta
    # o outro — em 12/09/2026 o Diego subiu o logoff pra 500 min e continuou
    # sendo marcado offline, porque quem desligava era ESTE.
    #
    # O app manda sinal de 2 em 2 minutos, mas só enquanto está acordado: com o
    # celular bloqueado o Android congela os temporizadores do JS e o sinal
    # para. Meia hora de celular no bolso entre corridas já bastava.
    #
    # O número é um equilíbrio: curto demais tira da rua quem ESTÁ trabalhando;
    # longo demais deixa "fantasma" online (já houve entregador marcado online
    # por 25 horas, que foi o motivo de o desligamento existir).
    # 0 = nunca desliga por inatividade.
    "courier_offline_minutes":      Decimal("60"),
    # Lembrete automático de carrinho abandonado. Minutos parado antes de
    # avisar; 0 DESLIGA a automação (o botão manual do admin continua valendo).
    # 20 e não 5: aos 5 minutos a pessoa costuma estar AINDA no checkout —
    # escolhendo pagamento, digitando endereço — e "esqueceu algo?" no meio do
    # pagamento é pior que não mandar nada.
    "cart_reminder_minutes":        Decimal("20"),
}


# Configurações que são TEXTO, não número — datas, por enquanto. Ficam no mesmo
# cache das numéricas: sem isto, cada leitura de "a campanha ainda está no
# prazo?" iria ao Postgres, e essa pergunta é feita em toda entrega concluída.
_TEXT_DEFAULTS: dict[str, str] = {
    # Vazio = sem limite daquele lado. Campanha sem data de fim é campanha que
    # ninguém lembra de desligar — mas forçar uma data também é errado, porque
    # nem toda campanha tem prazo. Então: opcional dos dois lados, e explícito.
    "referral_starts_at": "",
    "referral_ends_at": "",

    # Canal de push do ENTREGADOR. Vazio = `inksa_urgente` (o antigo).
    #
    # Degraus: `inksa_urgente_v3` e criado pelo JAVASCRIPT, entao existe em TODO
    # aparelho e pode ser ligado a qualquer momento (e o que esta ligado desde
    # 28/09). O `inksa_urgente_v2` nasce no NATIVO (MainActivity.java, APK de
    # 16/09 em diante) junto com res/raw/inksa_alerta.mp3 -- esse so DEPOIS que
    # o APK novo estiver em todo mundo.
    #
    # ⚠️ CORRIGIDO EM 28/09: este comentario dizia que push pra canal inexistente
    # "cai no canal padrao, que e SILENCIOSO". ESTA ERRADO, e o erro subestima o
    # risco. Nao ha `default_notification_channel_id` no AndroidManifest, entao
    # nao existe canal padrao pra cair. Do Android 8 em diante o sistema
    # DESCARTA a notificacao inteira -- o entregador nao fica sem som, fica sem
    # OFERTA, e nada aparece em log nenhum.
    #
    # ⚠️ Virar isto cedo demais nao se descobre por erro: descobre por corrida
    # perdida. O semaforo esta no admin, em Prontidao -> "App do entregador".
    "push_canal_entregador": "",

    # QUEM O PRÉ-ALERTA ACORDA quando um cliente monta carrinho e não há
    # nenhum entregador online. Três valores:
    #
    #   trabalhando : online agora ou sinal nas últimas 3 h
    #   ativos      : sinal nos últimos 7 dias
    #   todos       : todo aprovado com aparelho registrado  (PADRÃO)
    #
    # Nasceu como `ativos` (7 dias), e o raciocínio estava escrito: aqui não
    # existe pedido, só um carrinho que pode não virar nada, e *entregador que
    # silencia a notificação do app NÃO religa*.
    #
    # 🔴 O NÚMERO DERRUBOU O RACIOCÍNIO. Em 06/12/2026, com um carrinho real na
    # tela, a lista de 7 dias tinha DUAS pessoas — e nenhuma das duas abriu o
    # app. Audiência de dois não é audiência: a trava conservadora garantia o
    # fracasso em vez de evitar o incômodo. Decisão do Diego: abrir pra todos.
    #
    # ⚠️ `todos` também IGNORA o filtro de coordenada, de propósito. Quem não
    # tem lat/lng é justamente quem não abre o app há tempo — exatamente quem
    # este aviso quer alcançar. Capacidade e raio continuam valendo pro
    # DESPACHO; isto aqui é um recado, não uma atribuição de corrida.
    #
    # A trava de 20 minutos entre pré-alertas continua de pé e é ela que
    # impede virar metralhadora.
    "prealerta_audiencia": "todos",

    # REFORCO DA OFERTA DE ENTREGA. Segundos, separados por virgula, contados a
    # partir do "pedido pronto".
    #
    # ⚠️ PRA DESLIGAR, ESCREVA `0` — NAO apague o campo. O merge logo abaixo faz
    # `valor or padrao`, entao campo vazio CAI NO PADRAO e o reforco continua
    # ligado. Apagar pra desligar e a armadilha obvia deste arquivo inteiro, e
    # ela ja mordeu antes (fator de rua, teto de cupom).
    #
    # Existe porque o aviso compete com o ronco do motor e com o capacete: um
    # toque perdido nao tem segunda chance. Repeticao resolve o que volume nao
    # resolve enquanto o som de alarme (APK 1.0.7) nao esta na rua.
    #
    # ⚠️ So dispara enquanto o pedido continuar 'ready' e SEM entregador. Quem
    # ja aceitou nunca recebe reforco, e quem aceitou entre um toque e outro
    # interrompe a serie.
    #
    # ⚠️ Mexer aqui e barato, mas nao e de graca: notificacao repetida demais e
    # o caminho mais curto pro entregador desligar a notificacao do app — e ai
    # perdemos o canal inteiro, nao so o reforco.
    # ⚠️ 20 e 40 nao sao numeros redondos por acaso: `dispatch_offer_seconds`
    # e 60, e o dono da oferta agora recebe um push em t=0 (o motor avisa quem
    # escolheu). Assim o aviso cai uma vez em cada terco da janela dele, em vez
    # de deixar os ultimos 30 s no silencio.
    "push_reforco_oferta_segundos": "20,40",
    # Quando avisar o entregador de que ENTROU pedido (no aceite da loja), pra
    # ele ter o tempo do preparo pra abrir o app e esperar a oferta.
    #   sempre     — todo pedido aceito que não seja de entrega própria
    #   sem_online — só quando não há nenhum entregador online (mais discreto)
    #   off        — nada no aceite; o aviso sai só quando o pedido fica pronto
    #
    # Nasce em `sempre` porque hoje é ~1 pedido por dia: um push por pedido não
    # incomoda ninguém. ⚠️ Em volume isso vira push constante, e entregador que
    # desliga a notificação do app não religa — quando o movimento crescer,
    # `sem_online` é o degrau seguinte, e ele muda sem deploy.
    "push_aviso_no_aceite": "sempre",

    # PARCEIRO EMBAIXADOR: até quando a campanha vale, pra quem for marcado sem
    # data própria. UMA data pra campanha inteira — é o que diferencia o
    # Embaixador do Fundador (que tem janela de 6 meses por parceiro). Esticar a
    # campanha é mudar este campo, não passar loja por loja.
    #
    # Vazio NÃO libera ninguém: a rota do admin recusa marcar sem data válida.
    # Falha fechada de propósito — isenção sem prazo é a plataforma trabalhando
    # de graça sem ninguém perceber.
    "embaixador_padrao_ate": "2026-12-31",
}


# ⚠️ AS CHAVES QUE O BANCO É CONSULTADO POR. Precisa ser a UNIÃO dos dois
# dicionários, e essa linha já esteve errada: por meses o SELECT pedia só
# `_DEFAULTS.keys()`, então NENHUM dos settings de texto chegava aqui. O merge
# lá embaixo fazia `raw.get(k)` → None e todos caíam no padrão cravado —
# `push_canal_entregador`, `push_reforco_oferta_segundos` e a janela do indique
# e ganhe. O campo aparecia no admin, aceitava o valor, salvava no banco e não
# mudava NADA; o efeito era idêntico ao de um campo inerte.
#
# Doeu de verdade porque o plano do canal de push depende disto: a virada pro
# `inksa_urgente_v2` depois do APK novo é feita EXATAMENTE por este campo, e
# teria sido um "mudei e não mudou nada" no dia em que entregador sem som é o
# problema que se está tentando resolver.
#
# Deriva das duas fontes pra não poder divergir de novo — chave nova em
# qualquer um dos dicionários já entra no SELECT sozinha.
_CHAVES_LIDAS = list(_DEFAULTS.keys()) + list(_TEXT_DEFAULTS.keys())


def _to_decimal(raw, default: Decimal) -> Decimal:
    if raw is None or raw == "":
        return default
    try:
        return Decimal(str(raw))
    except (InvalidOperation, TypeError):
        return default


def _normalize(rows: list[tuple[str, str]]) -> dict[str, Decimal]:
    """Converte rows (key, value) text→Decimal aplicando regras por campo."""
    raw = {k: v for k, v in rows}
    out: dict[str, Decimal] = dict(_DEFAULTS)

    # Campos em R$ ou km (números diretos)
    for k in ("fixed_delivery_fee", "per_km_delivery_fee", "free_delivery_threshold_km",
              "delivery_base_fee", "delivery_per_km_fee", "platform_max_delivery_radius",
              "delivery_radius_bike_km", "delivery_radius_moto_km", "delivery_radius_carro_km",
              "delivery_radius_utilitario_km",
              "platform_maintenance_mode",
              "dispatch_assign_enabled", "dispatch_offer_seconds", "dispatch_decline_cooldown_min",
              "dispatch_weight_distance", "dispatch_weight_idle", "dispatch_weight_rating",
              "dispatch_weight_balance", "dispatch_idle_target_minutes", "dispatch_daily_target",
              "dispatch_default_rating",
              "frete_adicional_carro", "frete_km_carro",
              "frete_adicional_utilitario", "frete_km_utilitario",
              # ⚠️ ESTES DOIS FALTAVAM AQUI, e é um tipo de bug que não dá erro:
              # a chave existe em _DEFAULTS (então é LIDA do banco), mas se não
              # for copiada nesta lista o valor do banco é descartado e vale o
              # default cravado. O campo aparece no admin, aceita o valor, salva
              # no banco — e não muda NADA.
              #   road_distance_factor: o Diego pôs 1,3 e o servidor seguiu
              #   cobrando com 1,4 em toda entrega.
              #   coupon_max_discount_pct: o teto de desconto do parceiro estava
              #   preso em 30%, qualquer número que o admin mostrasse.
              "road_distance_factor", "coupon_max_discount_pct",
              # courier_pickup_fee TAMBEM precisa estar aqui, pelo mesmo motivo
              # descrito acima — senao o admin salva e nada muda.
              "courier_pickup_fee",
              # Coleta por distancia e escalada da oferta (21/12/2026): mesmo
              # motivo, senao o admin salva e o servidor segue no default.
              "courier_pickup_base_fee", "courier_pickup_per_km_fee",
              "courier_pickup_fee_max",
              "courier_offer_bonus_step", "courier_offer_bonus_max",
              # Capacidade e alcance por veículo, pelo mesmo motivo.
              "capacidade_kg_bike", "capacidade_kg_moto",
              "capacidade_kg_carro", "capacidade_kg_utilitario",
              "entrega_max_km_bike", "entrega_max_km_moto",
              "entrega_max_km_carro", "entrega_max_km_utilitario",
              # ⚠️ pickup_commission_factor PRECISA estar aqui, não só em
              # _DEFAULTS — é exatamente a armadilha descrita acima.
              "pickup_commission_factor",
              "idle_logout_minutes", "courier_offline_minutes", "cart_reminder_minutes",
              # ⚠️ Os dois de pedido parado TAMBEM precisam estar aqui, pelo
              # mesmo motivo do pickup_commission_factor acima.
              "pedido_parado_min", "pedido_sem_pronto_min", "oferta_antecipada_min",
              "pedido_sem_aceite_min",
              "referral_enabled", "referral_reward_brl", "referral_min_order_brl",
              "referral_validity_days", "referral_monthly_cap",
              "referral_welcome_min_brl"):
        out[k] = _to_decimal(raw.get(k), _DEFAULTS[k])

    # commission_rate é guardado como percentual humano (10 = 10%);
    # converte para fração 0..1 que o resto do código usa.
    raw_comm = raw.get("commission_rate")
    if raw_comm is not None and raw_comm != "":
        try:
            v = Decimal(str(raw_comm))
            # Heurística: valor > 1 significa que está em "percent humano" (ex: 10 = 10%).
            out["commission_rate"] = (v / Decimal("100")) if v > Decimal("1") else v
        except (InvalidOperation, TypeError):
            pass

    # financial_delivery_commission = taxa de administração sobre o frete.
    # Guardada SEMPRE como percentual humano (15 = 15%); converte p/ fração 0..1
    # e limita ao intervalo válido. Campo rotulado "(%)" no admin, sem heurística
    # ambígua (0,5 = 0,5%, não 50%).
    # Texto passa direto, só aparado. Vazio/ausente cai no default.
    for k, padrao in _TEXT_DEFAULTS.items():
        v = raw.get(k)
        out[k] = (str(v).strip() if v is not None else "") or padrao

    raw_adm = raw.get("financial_delivery_commission")
    if raw_adm is not None and raw_adm != "":
        try:
            v = Decimal(str(raw_adm)) / Decimal("100")
            if v < 0:
                v = Decimal("0")
            elif v > 1:
                v = Decimal("1")
            out["financial_delivery_commission"] = v
        except (InvalidOperation, TypeError):
            pass

    return out


def _tudo_no_padrao() -> dict:
    """Os defaults dos DOIS dicionários — o que vale quando o banco não responde.

    `dict(_DEFAULTS)` sozinho devolvia um dict SEM as chaves de texto, e a
    diferença entre "a chave vale o padrão" e "a chave não existe" aparece só no
    pior momento: com o banco fora, `get_settings()["push_canal_entregador"]`
    levantava KeyError em vez de cair no comportamento de sempre.
    """
    return {**_DEFAULTS, **_TEXT_DEFAULTS}


def _load_from_db() -> dict[str, Decimal]:
    conn = get_db_connection()
    if not conn:
        logger.warning("platform_settings: DB indisponível, usando defaults")
        return _tudo_no_padrao()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT key, value FROM platform_settings WHERE key = ANY(%s)",
                (_CHAVES_LIDAS,),
            )
            rows = cur.fetchall()
        return _normalize(rows)
    except Exception:
        logger.exception("platform_settings: falha ao ler do DB, usando defaults")
        return _tudo_no_padrao()
    finally:
        try:
            conn.close()
        except Exception:
            pass


def get_settings() -> dict[str, Decimal]:
    """Retorna dict tipado com todos os settings de plataforma (cache TTL)."""
    global _cache, _cache_expires_at
    now = time.time()
    if _cache is not None and now < _cache_expires_at:
        return _cache
    with _lock:
        # double-check inside lock
        if _cache is not None and now < _cache_expires_at:
            return _cache
        _cache = _load_from_db()
        _cache_expires_at = now + _CACHE_TTL_SECONDS
        return _cache


def get_decimal(key: str) -> Decimal:
    """Atalho para um campo específico (com fallback no default)."""
    return get_settings().get(key, _DEFAULTS.get(key, Decimal("0")))


def invalidate_cache() -> None:
    """Força a próxima leitura a buscar no DB. Chamar após PUT /settings."""
    global _cache, _cache_expires_at
    with _lock:
        _cache = None
        _cache_expires_at = 0.0


# ---------------------------------------------------------------------------
# Domain helpers
# ---------------------------------------------------------------------------

def courier_pickup_amount(pickup_km=None) -> Decimal:
    """Quanto vale a COLETA — a ida de onde o entregador esta ate a loja.

    `pickup_km` e a distancia DE RUA (haversine ja multiplicado pelo fator),
    nao a linha reta.

    **Sem `pickup_km` devolve a taxa fixa `courier_pickup_fee`.** Esse caso e
    a regra, nao a excecao: na criacao do pedido ainda nao existe entregador,
    entao nao existe de-onde. O valor so vira variavel quando alguem aceita e
    a gente sabe de onde ele saiu.

    ⚠️ A TAXA FIXA E O PISO. Com base 1,00 + 1,00/km, quem esta a 300 m
    receberia 1,30 — menos que os 2,50 de hoje. O iFood faz assim de proposito
    (paga menos perto pra pagar mais longe, e o bolso se financia), mas isso
    so funciona com corrida curta sobrando pra financiar a longa. Em 21/12/2026
    a praca inteira tem 23 entregadores cadastrados e QUATRO que ja entregaram
    alguma vez: nao ha bolso coletivo, e cortar o ganho de quem aparece e o
    jeito mais rapido de ficar sem ninguem. Entao, hoje, ninguem recebe menos
    do que ja recebia — so quem esta longe recebe mais.

    Para ligar o modelo do iFood por inteiro depois, basta baixar
    `courier_pickup_fee` no admin: o piso desce junto, sem deploy.
    """
    s = get_settings()
    fixa = s["courier_pickup_fee"]
    if pickup_km is None:
        return fixa
    try:
        km = Decimal(str(pickup_km))
    except (InvalidOperation, TypeError):
        return fixa
    if km < 0:
        return fixa

    valor = s["courier_pickup_base_fee"] + s["courier_pickup_per_km_fee"] * km
    # Piso: a taxa fixa de hoje. Teto: trava contra coordenada errada —
    # entregador com lat/lng furada ja apareceu a centenas de km daqui, e sem
    # teto isso viraria repasse de tres digitos.
    if valor < fixa:
        valor = fixa
    teto = s["courier_pickup_fee_max"]
    if teto > 0 and valor > teto:
        valor = teto
    return valor.quantize(Decimal("0.01"))


def courier_offer_bonus(recusas) -> Decimal:
    """Quanto a oferta subiu por ninguem ter aceitado ainda.

    `recusas` e quantos entregadores ja deixaram a oferta vencer — na pratica
    `len(orders.offer_passed_ids)`. Derivar dali, em vez de guardar um contador
    proprio, e de proposito: contador paralelo dessincroniza, e aqui o erro
    apareceria como dinheiro a mais ou a menos no bolso de alguem.

    Passo 0 desliga a escalada.
    """
    s = get_settings()
    passo = s["courier_offer_bonus_step"]
    if passo <= 0:
        return Decimal("0.00")
    try:
        n = int(recusas or 0)
    except (TypeError, ValueError):
        return Decimal("0.00")
    if n <= 0:
        return Decimal("0.00")
    valor = passo * n
    teto = s["courier_offer_bonus_max"]
    if teto > 0 and valor > teto:
        valor = teto
    return valor.quantize(Decimal("0.01"))


def calculate_courier_payout(delivery_distance_km, delivery_fee=None,
                             pickup_km=None, recusas=0) -> Decimal:
    """
    Calcula quanto o entregador recebe por uma entrega.

    Modelo atual (desde 10/12/2026):

        repasse = delivery_fee * (1 - taxa_administracao) + taxa_de_coleta

    A TAXA DE COLETA existe porque o entregador roda DUAS pernas e o frete só
    pagava uma. O frete é calculado da LOJA até o cliente; a ida de onde ele
    está até a loja nunca foi paga por ninguém. Medido em 09/12/2026 no pedido
    da Me Mimei: o sistema contou 5,5 km e o odômetro do entregador deu 9 km.

    ⚠️ A margem da plataforma sobre o frete (`margem_frete`) agora é NEGATIVA
    em toda entrega, e isso é o valor certo: quem banca a coleta é a
    PLATAFORMA, não o cliente — o frete cobrado não mudou. O número negativo é
    o subsídio aparecendo num campo auditável, em vez de sumir sem rastro como
    some o desconto do Clube.

    Antes de 10/12 o repasse era só `delivery_fee * (1 - taxa)`, e a margem era
    sempre positiva. Antes disso ainda, era `delivery_base_fee +
    delivery_per_km_fee * km`, que descasava do frete cobrado do cliente.

    `delivery_distance_km` é mantido na assinatura por compatibilidade com os
    chamadores, mas não é mais usado aqui (o frete cobrado, passado em
    `delivery_fee`, já embute a distância).
    """
    s = get_settings()
    try:
        fee = Decimal(str(delivery_fee)) if delivery_fee is not None else None
    except (InvalidOperation, TypeError):
        fee = None

    if fee is None or fee < 0:
        return Decimal("0.00")

    admin_rate = s["financial_delivery_commission"]  # fração 0..1
    payout = fee * (Decimal("1") - admin_rate)

    # Frete zero = RETIRADA no local: o cliente buscou, não houve entregador da
    # Inksa, logo não há coleta a pagar. (Os três chamadores do caminho online
    # já barram retirada e entrega própria antes de chegar aqui; esta guarda
    # cobre o caminho do DINHEIRO, que chama direto com retirada=True.)
    #
    # Cupom de frete grátis NÃO cai nesta guarda: ele desconta o total do
    # cliente mas não zera `delivery_fee` no pedido, porque quem banca é a
    # plataforma. A coleta continua paga ali — o entregador rodou igual.
    if fee > 0:
        payout += courier_pickup_amount(pickup_km)
        payout += courier_offer_bonus(recusas)

    if payout < 0:
        payout = Decimal("0")
    return payout.quantize(Decimal("0.01"))


def founding_commission_factor(restaurant_id) -> Decimal:
    """Fator multiplicador da comissão para a campanha "Parceiro Fundador".

    Retorna o fator promocional (ex.: 0.5 = metade) quando o restaurante está
    marcado como `fundador` E a janela dele ainda está aberta. Caso contrário
    retorna 1 (comissão cheia).

    ⚠️ A JANELA É POR PARCEIRO, NÃO GLOBAL. `fundador_ate` é carimbada no
    momento em que o admin marca o selo: data da marcação + N meses
    (`platform_settings.founding_partner_months`, hoje 6). Cada parceiro tem a
    sua data — Sabor Supremo até 11/02/2027, Yo!Frango até 21/02/2027, e assim
    por diante.

    O desenho ORIGINAL (julho/2026) era uma data fixa para todos
    (`founding_partner_until` = 31/01/2027) e mudou depois. Esta observação
    existe porque a versão velha desta docstring dizia "data fixa global" e
    fez a gente afirmar ao parceiro uma data errada — três meses depois, com
    o código já certo. Ao mudar a regra, corrija o texto que a descreve.

    A data global sobrevive só como RETAGUARDA para quem foi marcado antes de
    a coluna `fundador_ate` existir.

    Fail-safe: sem restaurante, sem data definida, campanha expirada ou qualquer
    erro → 1 (nunca dá desconto por engano).
    """
    if not restaurant_id:
        return Decimal("1")
    conn = get_db_connection()
    if not conn:
        return Decimal("1")
    try:
        with conn.cursor() as cur:
            # A janela é POR PARCEIRO (fundador_ate, carimbada na marcação).
            # A data global `founding_partner_until` fica só como retaguarda
            # pra quem foi marcado antes de a coluna existir.
            cur.execute(
                """SELECT COALESCE(fundador, false),
                          fundador_ate,
                          (fundador_ate IS NOT NULL
                           AND (now() AT TIME ZONE 'America/Sao_Paulo')::date <= fundador_ate)
                     FROM restaurant_profiles WHERE id = %s""",
                (str(restaurant_id),),
            )
            row = cur.fetchone()
            if not row or not row[0]:
                return Decimal("1")

            cur.execute(
                "SELECT key, value FROM platform_settings WHERE key = ANY(%s)",
                (["founding_partner_until", "founding_partner_factor"],),
            )
            cfg = {k: v for k, v in cur.fetchall()}

            if row[1] is not None:
                # Tem janela própria: ela manda, e ponto.
                if not row[2]:
                    return Decimal("1")  # janela do parceiro encerrada
            else:
                # Sem janela própria (marcado antes da migration): cai na data
                # global. Sem ela, sem promo — fail-safe.
                until = (cfg.get("founding_partner_until") or "").strip()
                if not until:
                    return Decimal("1")
                cur.execute(
                    "SELECT (now() AT TIME ZONE 'America/Sao_Paulo')::date <= %s::date",
                    (until,),
                )
                if not cur.fetchone()[0]:
                    return Decimal("1")  # campanha já encerrada

        factor = _to_decimal(cfg.get("founding_partner_factor"), Decimal("0.5"))
        if factor < 0:
            factor = Decimal("0")
        elif factor > 1:
            factor = Decimal("1")
        return factor
    except Exception:
        logger.exception("founding_commission_factor falhou — cobrando comissão cheia")
        return Decimal("1")
    finally:
        try:
            conn.close()
        except Exception:
            pass


# OS NOMES QUE O PARCEIRO VÊ, TODOS AQUI.
#
# O código trabalha com a chave ('embaixador', 'fundador', 'clube'); a tela
# mostra o rótulo. Separados de propósito: trocar o nome comercial é decisão de
# marca e acontece — "Especial" virou "Embaixador" quinze minutos depois de
# nascer. Com o rótulo isolado, a próxima troca é UMA linha, sem migration,
# sem mexer em dado gravado e sem risco de a cobrança e o aviso divergirem.
ROTULO_CATEGORIA = {
    'embaixador': 'Parceiro Embaixador',
    'fundador':   'Parceiro Fundador',
    'clube':      None,   # o nome vem do nível do Clube (Bronze, Prata, ...)
    'padrao':     'Parceiro',
}


def embaixador_ate(restaurant_id):
    """Até quando este parceiro é EMBAIXADOR (não paga nada). None se não é.

    Fonte única: `restaurant_profiles.embaixador_ate`. Sem booleano paralelo de
    propósito — ver o comentário da migration `restaurant_parceiro_especial`.

    ⚠️ SQL DIRETO, NÃO A API REST DO SUPABASE — e isso foi aprendido caro.
    A primeira versão lia por `supabase_admin.table(...)`. Em 22/09/2026 o
    admin mostrava "Embaixador ✓" e o painel do parceiro dizia "Fundador,
    7,5%": esta função devolvia None em produção. O dado estava no banco, a
    coluna existia no PostgREST, o `service_role` tinha SELECT nela e ainda
    tinha BYPASSRLS — tudo verificado um por um, e nada explicava.

    O que explicava era a assimetria: dos três candidatos de
    `commission_breakdown`, Fundador e Clube leem por psycopg2 e só o
    Embaixador ia por HTTP. Tirar a camada REST tirou o problema.

    Mantido em SQL por três motivos, e não só pelo bug: é o mesmo caminho do
    irmão `founding_commission_factor` (uma regra, um jeito de ler); usa a
    conexão do pool em vez de uma ida HTTP a São Paulo, numa função chamada em
    TODO cálculo de comissão; e o fuso fica no banco, onde dá pra acertar.

    Fail-safe: qualquer tropeço devolve None, ou seja, COBRA a comissão. Errar
    pro lado de não cobrar seria a plataforma trabalhando de graça sem ninguém
    perceber; errar pro lado de cobrar aparece na primeira conversa com o
    parceiro e é corrigível.
    """
    if not restaurant_id:
        return None
    conn = get_db_connection()
    if not conn:
        logger.warning("embaixador_ate: sem banco — cobrando comissão normal")
        return None
    try:
        with conn.cursor() as cur:
            # FUSO NO SQL, não em Python. `date.today()` no servidor é UTC, e
            # o Render roda em UTC: às 21h de São Paulo já é o dia seguinte lá.
            # O Embaixador venceria umas 3 horas antes da meia-noite do dia
            # prometido — o mesmo erro de fuso que já matou cupom antes do
            # prazo neste sistema.
            cur.execute(
                """SELECT embaixador_ate
                     FROM restaurant_profiles
                    WHERE id = %s
                      AND embaixador_ate IS NOT NULL
                      AND (now() AT TIME ZONE 'America/Sao_Paulo')::date
                          <= embaixador_ate""",
                (str(restaurant_id),),
            )
            row = cur.fetchone()
            return row[0] if row else None
    except Exception:
        # O id vai no log de propósito: sem ele a linha diz que algo falhou e
        # não diz PARA QUEM, e aí não dá pra saber se o parceiro que reclamou
        # é o mesmo que errou. Foi o que faltou em 22/09/2026.
        logger.exception("embaixador_ate falhou para %s — cobrando comissão normal",
                         restaurant_id)
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


def commission_breakdown(restaurant_id=None) -> dict:
    """A taxa que vale pra este parceiro agora E DE ONDE ELA VEM.

    Devolve {'rate': Decimal 0..1, 'categoria': str, 'ate': date|None}.

    Existem TRÊS descontos e eles NÃO SE SOMAM — vale o melhor deles:

      • Parceiro Embaixador: ZERO até a data dele (campanha de captação).
      • Parceiro Fundador: fator sobre a taxa cheia (0.5 = metade), com prazo.
      • Clube Inksa: desconto em pontos percentuais conforme o faturamento do mês.

    Empilhar seria caro justamente onde dói: um fundador (7,5%) que chegasse ao
    topo do Clube (-3pp) pagaria 4,5% — a Inksa perderia quase 70% da receita do
    seu MELHOR parceiro, que é exatamente quem mais fatura. Com `min`, durante a
    campanha o fundador fica nos 7,5% (que já ganha de qualquer nível do Clube) e
    quando a campanha vencer ele cai pro nível que conquistou, sem degrau.

    ⚠️ A CATEGORIA SAI DAQUI, DA MESMA CONTA QUE COBRA — e é esse o ponto desta
    função existir. O parceiro passa a ver na tela "hoje sua categoria é X, seu
    repasse é Y%"; se a tela decidisse o X por conta própria, um dia diria
    "Fundador" enquanto a fatura viesse pelo Clube. Aviso que discorda da
    cobrança é pior que não ter aviso.

    ⚠️ EMPATE VAI PRO PRIMEIRO. `min` devolve o primeiro mínimo, e a ordem aqui
    é embaixador → fundador → clube. Importa no dia em que um Diamante (10%)
    virar fundador (7,5%): vence o fundador; quando a janela dele fechar, ele
    cai pro nível que conquistou, sem degrau e sem surpresa.

    Piso em zero: comissão negativa significaria a Inksa pagando pra vender.
    """
    base = get_settings()["commission_rate"]
    if not restaurant_id:
        return {"rate": base, "categoria": "padrao", "ate": None}

    fator = founding_commission_factor(restaurant_id)

    # Import local: club importa helpers, e helpers não importa este módulo —
    # mas o import tardio deixa isso imune a quem mexer nessa ordem depois.
    try:
        from .club import restaurant_commission_discount_pp
        pp = Decimal(str(restaurant_commission_discount_pp(restaurant_id)))
    except Exception:
        logger.exception("commission_breakdown: clube indisponível, usando taxa cheia")
        pp = Decimal("0")

    ate_emb = embaixador_ate(restaurant_id)

    # ⚠️ SÓ ENTRA NO PÁREO QUEM TEM BENEFÍCIO DE VERDADE. A tentação é listar os
    # três sempre e deixar o `min` resolver — mas sem nenhum benefício os três
    # valem a taxa cheia, empatam, e o `min` devolve o PRIMEIRO da lista. O
    # parceiro comum apareceria na tela como "Parceiro Embaixador" pagando 15%.
    # Um candidato que não desconta nada não é candidato: é a taxa cheia com
    # outro nome.
    candidatos = []
    if ate_emb:
        candidatos.append(("embaixador", Decimal("0")))
    if fator < 1:
        candidatos.append(("fundador", base * fator))
    if pp > 0:
        candidatos.append(("clube", base - (pp / Decimal("100"))))

    if not candidatos:
        return {"rate": base, "categoria": "padrao", "ate": None}

    categoria, rate = min(candidatos, key=lambda c: c[1])
    if rate < 0:
        rate = Decimal("0")
    return {"rate": rate, "categoria": categoria,
            "ate": ate_emb if categoria == "embaixador" else None}


def effective_commission_rate(restaurant_id=None) -> Decimal:
    """Taxa de comissão que vale pra este parceiro agora (fração 0..1).

    Fina de propósito: a conta inteira (e o motivo dela) vive em
    `commission_breakdown`. Duas implementações da mesma taxa é a forma mais
    rápida de a tela dizer um número e a fatura cobrar outro.
    """
    return commission_breakdown(restaurant_id)["rate"]


def calculate_platform_commission(subtotal, restaurant_id=None, retirada=False) -> Decimal:
    """Comissão da plataforma sobre o subtotal do pedido.

    Ponto único: quem chama é o checkout online, o checkout de cartão E a
    liquidação do dinheiro. Regra de comissão que não more aqui vira regra que
    vale num caminho e não vale no outro.

    `retirada=True` aplica o fator de retirada no local (padrão: metade). O
    desconto entra AQUI, e não em cada chamador, pelo mesmo motivo de sempre:
    regra de dinheiro espalhada é regra que um dia diverge entre os caminhos.
    """
    try:
        sub = Decimal(str(subtotal))
    except (InvalidOperation, TypeError):
        return Decimal("0.00")
    rate = effective_commission_rate(restaurant_id)
    if retirada:
        try:
            cfg = get_settings()
            fator = cfg["pickup_commission_factor"]
            base = cfg["commission_rate"]
        except Exception:
            logger.exception("pickup_commission_factor indisponível; usando metade")
            fator, base = Decimal("0.5"), rate
        # Piso em zero e teto na taxa cheia: fator fora da faixa é erro de
        # digitação no admin, não intenção de pagar pra vender.
        fator = max(Decimal("0"), min(Decimal("1"), fator))

        # ⚠️ NÃO EMPILHA COM OS OUTROS DESCONTOS — vale o MELHOR dos dois, que é
        # a mesma regra já usada entre Parceiro Fundador e Clube (ver
        # effective_commission_rate). Multiplicar por cima do que sobrou é o que
        # eu tinha feito, e o resultado apareceu no primeiro pedido real: o
        # #1005 pagou 3,75% (15% -> 7,5% de fundador -> 3,75% de retirada).
        # Como TODAS as lojas são fundadoras até fev/2027, isso significaria a
        # plataforma inteira a 3,75% na retirada.
        #
        # Com o min, o fundador fica nos 7,5% enquanto a campanha durar, e
        # quando ela vencer a retirada continua valendo 7,5% contra 15% da
        # entrega — o desconto não desaparece, só para de dobrar.
        rate = min(rate, base * fator)
    return (sub * rate).quantize(Decimal("0.01"))
