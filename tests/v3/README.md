# V3 compatibility checks

Target: official MoviePilot 3.2.4 / Python 3.14.7. Production namespace:
`app.plugins.<plugin_id>`.

Run the offline suites in separate processes because the workflow suites replace
SDK boundaries in `sys.modules`:

```sh
python -m pytest tests/v3/symediabatchbridge tests/v3/test_release_contract.py -q
python -m unittest discover -s tests/v3/doubanrankplusoptimized -p '*_regression.py' -v
```

For the two optional pinned-source checks, set `MP_V3_CONTRACT_SOURCE` to the MP
3.2.4 source root. Runtime checks below must use the actual official dependencies.

Copy the repository's two V3 plugins and the V2 ChatGPT plugin into a disposable
official V3 container. Keep network disabled and omit production mounts, ports
and credentials. In that container:

```sh
MP_V3_TEST_HOST=1 python -m pytest --rootdir=tests/v3 --confcutdir=tests/v3 tests/v3/test_native_plugins.py tests/v3/chatgptplusultra -q
```

`conftest.py` uses native configuration, an isolated SQLite database and the native
runtime factories. It does not start the MP server, scheduler or outbound clients.
The enabled-plugin test constructs a CD2 channel to localhost; no RPC is sent.
The tests replace external responses and authentication principals, while retaining
native event dispatch, SDK/base types, requests transport, route registration and
response validation. These checks do not prove real cloud upload or Symedia archive completion.
