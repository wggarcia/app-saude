#!/usr/bin/env bash
# Simulação nacional de COVID-19 e Mpox, renovada a cada 20 dias (demonstração).
#
# Instalar no VPS (crontab -e), rodando TODO DIA — o comando só age no 20º dia:
#     30 3 * * * /bin/bash /opt/soluscrt/scripts/simular_casos_brasil.sh
#
# Parar: apague a linha do crontab e rode
#     bash /opt/soluscrt/scripts/simular_casos_brasil.sh --limpar
set -uo pipefail

APP_DIR="/opt/soluscrt"
LOG_DIR="/var/log/soluscrt"
mkdir -p "$LOG_DIR"
cd "$APP_DIR" || exit 1

# shellcheck disable=SC1091
set -a; . "${APP_DIR}/.env"; set +a
# Papel dono do banco: o papel restrito da aplicação não enxerga os registros sem tenant.
export APP_DATABASE_URL=

if [ $# -eq 0 ]; then
    set -- --aplicar --a-cada 20
fi
{
    echo "===== $(date '+%Y-%m-%d %H:%M:%S') ====="
    "${APP_DIR}/venv/bin/python" manage.py simular_casos_brasil "$@"
} 2>&1 | tee -a "${LOG_DIR}/simular_casos_brasil.log"
