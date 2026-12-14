-- fcm_platform.sql  (aplicado em 14/12/2026)
--
-- O BANCO NÃO SABIA QUEM ESTÁ NO APP, NO PC OU NO CELULAR PELO SITE.
--
-- `fcm_token` era UMA coluna, sobrescrita a cada login, sem plataforma e sem
-- data. Tokens de web e de APK têm o mesmo tamanho (142), então nem por
-- heurística dava pra separar.
--
-- Isso importa porque o aviso de pedido novo SÓ TOCA em dois dos três casos:
--   PC, navegador na tela ....... toca   (Burguer recanto, Yo!Frango)
--   celular, app da Play Store .. toca   (canal `inksa_urgente` do Android)
--   celular, site/atalho ........ NÃO TOCA: o Android mata o navegador em
--                                 segundo plano e o canal nem existe
--
-- Medido em 13/12/2026 sobre os pedidos desde 01/10: as lojas de PC perderam
-- 1 pedido em 14; as de celular, 3 em 8. As três que já deixaram pedido morrer
-- (Mister, Me Mimei, Ka lanches) são as de celular.
--
-- Sem esta coluna, a lista de "quem precisa baixar o app" existe só na cabeça
-- do Diego — e o que não dá pra listar não dá pra cobrar nem pra medir.

ALTER TABLE public.restaurant_profiles
  ADD COLUMN IF NOT EXISTS fcm_platform text,
  ADD COLUMN IF NOT EXISTS fcm_token_updated_at timestamptz;

ALTER TABLE public.delivery_profiles
  ADD COLUMN IF NOT EXISTS fcm_platform text,
  ADD COLUMN IF NOT EXISTS fcm_token_updated_at timestamptz;

ALTER TABLE public.client_profiles
  ADD COLUMN IF NOT EXISTS fcm_platform text,
  ADD COLUMN IF NOT EXISTS fcm_token_updated_at timestamptz;

-- Valores: 'android' | 'ios' | 'web-mobile' | 'web-desktop'.
--
-- NÃO É CHECK CONSTRAINT de propósito: a coluna é diagnóstico, e um valor
-- novo (um Capacitor que passe a dizer outra coisa) não pode fazer o registro
-- do token FALHAR. Token que não grava é push que não chega — o custo de um
-- rótulo estranho na lista do admin é incomparavelmente menor.
COMMENT ON COLUMN public.restaurant_profiles.fcm_platform IS
  'De onde veio o fcm_token: android | ios | web-mobile | web-desktop. '
  'web-mobile e o caso em que o aviso de pedido novo NAO toca.';
COMMENT ON COLUMN public.delivery_profiles.fcm_platform IS
  'De onde veio o fcm_token: android | ios | web-mobile | web-desktop.';
COMMENT ON COLUMN public.client_profiles.fcm_platform IS
  'De onde veio o fcm_token: android | ios | web-mobile | web-desktop.';

COMMENT ON COLUMN public.restaurant_profiles.fcm_token_updated_at IS
  'Quando o token foi gravado pela ultima vez. Token velho tende a estar '
  'morto no FCM, e sem data nao havia como saber.';
