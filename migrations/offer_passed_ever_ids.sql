-- 30/12/2026 — A TRAVA DO BÔNUS DE ESCALADA
--
-- Aplicada em produção pelo MCP do Supabase na mesma data
-- (migration `add_offer_passed_ever_ids_to_orders`); este arquivo existe para
-- o repositório guardar o rastro.
--
-- O PROBLEMA: ignorar a oferta pagava.
--
-- O motor zera `offer_passed_ids` quando esgota os elegíveis — tem de zerar,
-- senão o pedido morre sem ninguém. Mas `offer_pass_count`, que alimenta o
-- bônus, NÃO zera. Resultado: o mesmo entregador voltava a receber a oferta,
-- agora mais cara, por ter deixado vencer. Com um único entregador na praça
-- bastava não apertar nada por 60s para a corrida valer R$ 1,50 a mais, até o
-- teto de R$ 6,00 — esperar rendia ~R$ 90/h contra ~R$ 30/h rodando.
--
-- Não havia nem o atrito do castigo: o cooldown de 5 min só é aplicado por
-- `POST /orders/<id>/decline`, e esse botão não existe no app. O caminho de
-- graça era o único caminho.
--
-- A CORREÇÃO: lista que não zera, usada só para negar o bônus a quem o causou.
-- Ela NÃO filtra quem recebe oferta — continuar ofertando a ele é o que mantém
-- a corrida viva na noite de um entregador só, e é para isso que a escalada
-- existe. Quem não deixou vencer continua recebendo o valor cheio.
--
-- ⚠️ Guarda a `delivery_profiles.user_id`, NÃO o `delivery_profiles.id`: são
-- valores diferentes nos 35 perfis. Comparar o id errado faz a trava nunca
-- disparar e ainda assim parecer instalada.
ALTER TABLE orders
  ADD COLUMN IF NOT EXISTS offer_passed_ever_ids uuid[] NOT NULL DEFAULT '{}'::uuid[];

COMMENT ON COLUMN orders.offer_passed_ever_ids IS
  'Entregadores que deixaram a oferta deste pedido vencer (nunca zera). Usada só para negar o bonus de escalada a quem o causou; nao filtra quem recebe oferta.';
