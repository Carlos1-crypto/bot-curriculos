#!/usr/bin/env bash
# Chamado pelo Hermes quando você manda uma vaga no WhatsApp. Roda o bot em segundo plano (o Hermes corta
# comandos longos) e o próprio bot te manda o PDF no WhatsApp quando terminar. Não usa Claude.
#   bash vaga_whatsapp.sh <link da vaga>
#   bash vaga_whatsapp.sh --texto    (lê o texto da vaga pela entrada padrão)
set -e
cd "$(dirname "$0")"
mkdir -p saida/entrada
if [ "${1:-}" = "--texto" ]; then
  alvo="saida/entrada/vaga-$(date +%Y%m%d-%H%M%S).txt"
  cat > "$alvo"
else
  alvo="${1:?Uso: bash vaga_whatsapp.sh <link> | --texto}"
fi
log="saida/entrada/ultimo-log.txt"
(
  export NOTIFICAR_WHATSAPP=1
  if bash curriculo.sh "$alvo" < /dev/null > "$log" 2>&1; then :
  else
    cod=$?
    [ "$cod" = 3 ] || "${HOME}/.local/bin/hermes" send -q -t whatsapp \
      "O bot de currículos falhou (código $cod). Últimas linhas:
$(tail -n 8 "$log")" || true
  fi
) > /dev/null 2>&1 &
disown
echo "Gerando o currículo em segundo plano. O PDF chega no WhatsApp em 1 a 3 minutos."
