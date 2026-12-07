-- loja_sinaliza_pedido_parado.sql  (aplicado em 07/12/2026)
--
-- A LOJA É O MELHOR SENSOR QUE A OPERAÇÃO TEM, E ELA NÃO TINHA BOTÃO.
--
-- Pedido #1037: o entregador aceitou em 16 segundos e o app dele saiu do ar
-- logo depois. A Me Mimei percebeu em 8 MINUTOS, escreveu às 15:18 e ligou
-- duas vezes. Ninguém viu. O pedido ficou 1h44 parado e só andou quando o app
-- do entregador voltou, às 16:46. O relógio do admin acusaria aos 20 min;
-- nenhuma regra automática chegaria perto dos 8.
ALTER TABLE public.orders
  ADD COLUMN IF NOT EXISTS loja_parado_at timestamptz;

COMMENT ON COLUMN public.orders.loja_parado_at IS
  'Quando a loja apertou "meu pedido esta parado". Zerado sozinho assim que o '
  'pedido muda de status (ver trg_limpa_sinal_parado).';

-- O sinal se apaga SOZINHO quando o pedido anda.
--
-- Se a limpeza dependesse de alguém lembrar de zerar, ela ficaria de fora de
-- algum dos caminhos que mexem em status (orders.py, payment.py, o motor de
-- despacho) e a bandeira ficaria acesa num pedido que já andou. Alarme falso
-- envelhece até virar ruído, e ruído ninguém olha. No gatilho, vale para todo
-- caminho que existe hoje e para os que vierem.
CREATE OR REPLACE FUNCTION public.limpa_sinal_de_parado()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  IF NEW.status IS DISTINCT FROM OLD.status THEN
    NEW.loja_parado_at := NULL;
  END IF;
  RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_limpa_sinal_parado ON public.orders;
CREATE TRIGGER trg_limpa_sinal_parado
  BEFORE UPDATE OF status ON public.orders
  FOR EACH ROW
  EXECUTE FUNCTION public.limpa_sinal_de_parado();
