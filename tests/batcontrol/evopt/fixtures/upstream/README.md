# Upstream optimizer test cases

Origin: https://github.com/evcc-io/optimizer, commit `8278ca31e93300fde0591ced10bc97397a8dc998`
(`test_cases/` directory), MIT license (copy in `LICENSE` next to this file).

The JSON files in this directory are copied unchanged from upstream `test_cases/`.
Each file has the keys `request`, `expected_response` and optionally `test_items` or `strict`;
only `request` is sent to the optimizer by the tests. `expected_response` is upstream's own
reference result and is not reproduced by batcontrol (the solver is a heuristic, not MILP).

`../upstream_responses/` holds the answers of a live upstream reference server
(`/optimize/charge-schedule`) for each `request`. `index.json` there lists per case the HTTP
status, the response `status`, slot count and battery count. `test_upstream_wire.py` checks
that batcontrol's answer to each request has the same form (status code, keys, key order,
array lengths, JSON types); the values are not compared.
