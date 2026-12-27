#!/bin/bash
# What is on the server now. Fails when netgen does not answer.
echo "service: $(systemctl is-active netgen-server) $(systemctl is-enabled netgen-server)"
curl -sf --retry 5 --retry-connrefused --max-time 10 http://localhost:5050/api/health; echo
curl -s http://localhost:5050/api/dpdk/status | python3 -c "import json,sys; d=json.load(sys.stdin); print('dpdk', {k: d.get(k) for k in ('dpdk_installed','dpdk_version','tx_worker_exists','hugepages_available')}); print('cards', [(i['name'], i.get('kernel_driver'), i['usable']) for i in d['interfaces']])"
for t in dpdk rdma; do curl -s http://localhost:5050/api/admin/install_checks/$t | python3 -c "import json,sys; d=json.load(sys.stdin); print('$t can_start', d.get('can_start')); [print('   ', c['state'], c['name'], '|', c['text'], '|', c['fix']) for c in d.get('checks', [])]"; done
dpkg-query -W -f '${Package} ${Status}\n' lldpd iputils-arping 2>&1 | sed 's/^/   /'
curl -s -o /dev/null -w 'admin page %{http_code}\n' http://localhost:5050/admin
sudo ls -d /opt/netgen*
curl -sf http://localhost:5050/api/health >/dev/null
