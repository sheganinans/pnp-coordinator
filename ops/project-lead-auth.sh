#!/usr/bin/env bash
# Only the gateway, not Project Lead, has the private broker bearer.
set -euo pipefail
umask 077
[[ $(id -un) == ace ]]
export PI_AUTO_QA=0
omp=/usr/local/lib/pnp-coordination/runtime/omp/bin/omp
case ${1:-} in
    broker)
        export OMP_PROFILE=pnp-live
        exec "$omp" auth-broker serve --bind=127.0.0.1:14625
        ;;
    gateway)
        export OMP_PROFILE=pnp-coord-gateway
        export OMP_AUTH_BROKER_URL=http://127.0.0.1:14625
        IFS= read -r OMP_AUTH_BROKER_TOKEN < "$HOME/.omp/profiles/pnp-live/auth-broker.token" ||
            [[ -n ${OMP_AUTH_BROKER_TOKEN:-} ]]
        export OMP_AUTH_BROKER_TOKEN
        exec "$omp" auth-gateway serve --bind=127.0.0.1:14626 --clients=/etc/pnp-coordination/gateway-clients.json
        ;;
    *) exit 2 ;;
esac
