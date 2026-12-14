#!/usr/bin/env bash
# Atalho: prepara o ambiente na primeira vez e roda o bot.
#   bash curriculo.sh                    -> pergunta o link (ou cole o texto da vaga)
#   bash curriculo.sh <link ou arquivo>  -> uma vaga
#   bash curriculo.sh lote vagas.txt     -> várias vagas
#   bash curriculo.sh testar             -> testa as chaves do .env
set -e
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  echo ">> Primeira vez: instalando (uns segundos)..."
  python3 -m venv .venv
  .venv/bin/pip install -q -r requirements.txt
fi
exec .venv/bin/python bot.py "$@"
