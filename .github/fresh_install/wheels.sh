#!/bin/bash
# wheels.sh OUT: the test wheels. good and again have the same version number.
set -euo pipefail; O=$1; mkdir -p "$O"/{rc,good,again,crash,needs,dpdk}; python -m pip -q install build
one() { # name version [command that changes the source]
  local d; d=$(mktemp -d); git archive HEAD | tar x -C "$d"; ( cd "$d"; sed -i "s/^version = .*/version = \"$2\"/" pyproject.toml; eval "${3:-:}"; python -m build --wheel -o "$O/$1" >"$d.log" 2>&1 || { tail -20 "$d.log"; exit 1; } ) ; }
one rc 0.5.430rc1 & one good 0.5.430 & one again 0.5.430 'echo "SECOND_BUILD = True" >> utils/server_errors.py' &
one crash 0.5.431 "sed -i \"s/^def main(argv=None):/def main(argv=None):\\n    raise OSError('the trial says no')/\" run_tgen_server.py; grep -n 'trial says no' run_tgen_server.py" &
one needs 0.5.432 'echo "cowsay==6.1" >> requirements.txt' &
one dpdk 0.5.433 'echo "/* another build */" | tee -a resources/dpdk/tx_worker/tx_worker.c >> resources/dpdk/rx_worker/rx_worker.c' &
wait; ls -l "$O"/*/*.whl; [ "$(ls "$O"/*/*.whl | wc -l)" = 6 ]
unzip -l "$O"/good/*.whl | grep resources/tarball; unzip -p "$O"/needs/*.whl '*/METADATA' | grep -i cowsay
