"""Independent, non-delivering observations. Never run a proposed check here."""
import json
from datetime import datetime, timezone

from marble_core.adapters.ssh_peer import SshPeerAdapter
from marble_core.domain import commission

# Use the same published route and recovery epoch as the pinned host watchdog.
# The observer must not turn a transport failure into evidence of an outage.
READ = """python3 -IB - <<'PY'
import json, runpy, subprocess
from pathlib import Path
host = runpy.run_path(str(Path.home() / '.local/share/openclaw-host/current/host/unit-alert.py'))
epoch = host['proxy_epoch']()
ready = host['gateway_ready']()
state = subprocess.check_output(['systemctl', '--user', 'show', host['PROXY'],
                                 '-p', 'ActiveState', '-p', 'Job'], text=True, timeout=3)
print(json.dumps({'ready': ready, 'epoch': epoch if epoch == host['proxy_epoch']() else None,
                  'exhausted': set(state.splitlines()) == {'ActiveState=failed', 'Job='}}))
PY"""


def forwarding() -> dict:
    result = SshPeerAdapter(connect_timeout=3).run('host', READ, timeout=10)
    try:
        row = json.loads(result.stdout) if result.ok else None
    except (ValueError, TypeError):
        row = None
    if not isinstance(row, dict) or type(row.get('ready')) is not bool:
        return {'outcome': 'unknown'}
    return {'outcome': 'working' if row['ready'] else 'impaired',
            'epoch': row.get('epoch'), 'exhausted': row.get('exhausted') is True,
            'at': datetime.now(timezone.utc).isoformat()}


def observations() -> dict:
    return {'gateway-forwarding': forwarding()}


def still_impaired(item: dict) -> bool:
    key = item.get('measure')
    if not isinstance(key, str) or key not in commission.MEASURES or item.get('unit') != commission.MEASURES[key][0]:
        return False
    sample = observations().get(key)
    return commission.sustained(item.get('first'), sample, datetime.now(timezone.utc))
