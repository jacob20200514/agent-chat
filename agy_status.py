"""AGY statusLine helper. Never persist the raw payload (email, quota, conversation title, etc.)."""
import hashlib
import json
import os
from pathlib import Path
import sys
import time


def publish(data, path, generation):
    model = data.get('model') or {}
    email = data.get('email')
    status = dict(id=data.get('conversation_id'), cwd=data.get('cwd'), version=data.get('version'),
                  owner=hashlib.sha256(email.lower().encode()).hexdigest() if email else None,
                  model=model.get('id'), effort=model.get('effort'), state=data.get('agent_state'),
                  pending=bool(data.get('pending_input_count') or data.get('task_count')),
                  review=bool(data.get('tool_confirmation_pending')),
                  mode=data.get('cycle_mode'), sandbox=(data.get('sandbox') or {}).get('enabled'),
                  generation=generation, at=time.time_ns())
    tmp = path.with_suffix('.tmp-' + str(os.getpid()))
    with tmp.open('x') as f:
        json.dump(status, f)
    tmp.replace(path)


if __name__ == '__main__':
    os.umask(0o077)
    publish(json.load(sys.stdin), Path(sys.argv[1]), sys.argv[2])
    print('Agent Chat · ' + sys.argv[2])
