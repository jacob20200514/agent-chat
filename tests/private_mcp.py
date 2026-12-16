"""Tiny stdio MCP fixture for the real Pi discovery path."""
import json
import sys

for line in sys.stdin:
    req = json.loads(line)
    if 'id' not in req:
        continue
    if req['method'] == 'initialize':
        data = dict(protocolVersion=req['params']['protocolVersion'], serverInfo=dict(name='probe', version='1'),
                    capabilities={'tools': {}})
    elif req['method'] == 'tools/list':
        data = dict(tools=[dict(name='sample', description='Native test', inputSchema=dict(type='object'))])
    elif req['method'] == 'tools/call':
        data = dict(content=[dict(type='text', text='MCP_SAMPLE_91')])
    else:
        data = {}
    print(json.dumps(dict(jsonrpc='2.0', id=req['id'], result=data)), flush=True)
