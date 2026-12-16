"""Read model catalogs and account usage through the local agent CLIs."""

import json
import os
import re
import select
import shlex
import signal
import subprocess
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import agy_session


def messages(stdout, deadline, label, subject):
    pending = b''
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([stdout], [], [], remaining)[0]:
            raise RuntimeError(f'读取 {label} {subject}超时，请重试')
        chunk = os.read(stdout.fileno(), 65536)
        if not chunk:
            raise RuntimeError(f'{label} 提前退出，未能读取{subject}')
        pending += chunk
        while b'\n' in pending:
            line, _, pending = pending.partition(b'\n')
            # Interactive zsh startup files may write informational text before Codex starts.
            if line.startswith(b'{'):
                yield json.loads(line)


@contextmanager
def catalog_process(command, cwd, label, subject='模型目录', *, timeout=10):
    # The launch command comes from local configuration. Keep its CLI version and login environment.
    with subprocess.Popen(
        ['zsh', '-ic', command],
        cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        start_new_session=True,
    ) as proc:
        responses = messages(proc.stdout, time.monotonic() + timeout, label, subject)

        def send(message):
            proc.stdin.write(json.dumps(message).encode() + b'\n')
            proc.stdin.flush()

        def result(request_id):
            for message in responses:
                if message.get('id') == request_id:
                    if 'error' in message:
                        raise RuntimeError(f'{label} {subject}请求失败（{message["error"]["code"]}）')
                    return message['result']

        try:
            yield send, result, responses
        except (BrokenPipeError, KeyError, json.JSONDecodeError) as exc:
            raise RuntimeError(f'未能读取 {label} {subject}，请重试') from exc
        finally:
            try:
                proc.stdin.close()
            except BrokenPipeError:
                pass  # Codex already closed its side of the transport.
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)


CLIENT = {'name': 'agent-chat', 'version': '1'}


@contextmanager
def codex_server(command, cwd, subject='模型目录'):
    with catalog_process(command + ' app-server --listen stdio://', cwd, 'Codex', subject) as (send, result, _):
        send({'method': 'initialize', 'id': 0, 'params': {'clientInfo': CLIENT}})
        result(0)
        send({'method': 'initialized'})
        yield send, result


def codex_models(command, cwd):
    with codex_server(command, cwd) as (send, result):
        params = {'includeHidden': False}
        models = []
        request_id = 1
        while True:
            send({'method': 'model/list', 'id': request_id, 'params': params})
            page = result(request_id)
            models.extend(page['data'])
            if not page.get('nextCursor'):
                return models
            params['cursor'] = page['nextCursor']
            request_id += 1


def masked_email(email):
    local, _, domain = (email or '').partition('@')
    return f'{local[:2]}***@{domain}' if local and domain else None


def codex_limits(command, cwd):
    """Internal read-only RPC result. Never send this unfiltered to a client or log."""
    with codex_server(command, cwd, '额度') as (send, result):
        send({'method': 'account/read', 'id': 1, 'params': {'refreshToken': False}})
        login = result(1)
        account = login.get('account') or {}
        if account.get('type') != 'chatgpt':
            return None, None, None
        send({'method': 'account/rateLimits/read', 'id': 2})
        return masked_email(account.get('email')), login.get('userId'), result(2)


def usage_windows(limits):
    windows = []
    for key in ('primary', 'secondary'):
        row = limits.get(key) or {}
        if type(row.get('usedPercent')) in (int, float) and type(row.get('windowDurationMins')) is int:
            windows.append({'minutes': row['windowDurationMins'], 'used': row['usedPercent'], 'reset_at': row.get('resetsAt')})
    return windows


def codex_usage(command, cwd):
    label, _, data = codex_limits(command, cwd)
    if data is None:
        return {'windows': [], 'reset_count': None}
    windows = usage_windows(data.get('rateLimits') or {})
    credits = data.get('rateLimitResetCredits') or {}
    count = credits.get('availableCount')
    return {'windows': windows, 'reset_count': count if type(count) is int and count >= 0 else None,
            'account_label': label}


def claude_query(command, cwd, mode, subject):
    script = Path(__file__).with_name('claude_catalog.mjs')
    if not (script.parent / 'node_modules' / '@anthropic-ai' / 'claude-agent-sdk').is_dir():
        raise RuntimeError('尚未安装 Claude Agent SDK，请在 AgentsChat 目录安装依赖')
    launch = f'exec node {shlex.quote(str(script))} "$(command -v claude)" {shlex.quote(command)} {mode}'
    with catalog_process(launch, cwd, 'Claude', subject) as (_, _, responses):
        for response in responses:
            if 'error' in response:
                raise RuntimeError(response['error'])
            if mode in response:
                return response[mode]


def claude_models(command, cwd):
    return claude_query(command, cwd, 'models', '模型目录')


def claude_usage(command, cwd):
    result = claude_query(command, cwd, 'usage', '额度')
    result['account_label'] = masked_email(result.pop('email', None))
    return result


def usage(agent, command, cwd):
    reader = {'codex': codex_usage, 'claude': claude_usage, 'agy': agy_usage}[agent]
    return reader(command, cwd)


def agy_query(command, cwd, name, model=None, effort=None):
    """Only the CLI's read-only reports, never send commands to the conversation."""
    if name == 'models':
        args = ['models']  # TSV only (agy 1.5.29)
    elif name == 'usage':
        args = ['usage', '--json']
    else:
        args = ['-p', '/' + name, '--output-format', 'json', '--sandbox', '--mode', 'plan',
                '--settings', agy_session.TEXT_ONLY, *agy_session.selection_args(model, effort)]
    # The model ID is argv, not shell source. Pass EOF via a pipe: with /dev/null agy 1.5.29
    # tries to start browser OAuth instead of returning a sign-in error.
    try:
        result = subprocess.run(['zsh', '-ic', 'exec "$@"', 'agy-query', *shlex.split(command), *args],
                                cwd=cwd, input=b'', capture_output=True, start_new_session=True, timeout=18,
                                env={**os.environ, 'AGY_CLI_DISABLE_AUTO_UPDATE': 'true'})
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError('Antigravity 查询超时，请重试。') from exc
    except OSError as exc:
        raise RuntimeError('Antigravity 查询无法启动。') from exc
    output = result.stdout.decode(errors='replace')
    if result.returncode:
        diagnostic = (output + result.stderr.decode(errors='replace')).lower()
        if any(s in diagnostic for s in ('sign in', 'not signed in', 'authentication required', 'authentication failed', 'agy login')):
            raise RuntimeError(agy_session.LOGIN)
        if 'invalid model selection' in diagnostic:
            raise RuntimeError('Antigravity 不支持这个模型或档位，请重新选择。')
        if result.returncode == 127:
            raise RuntimeError('找不到 agy，请在这台 Mac 安装 Antigravity CLI。')
        if name == 'models' and 'timed out waiting for available models' in diagnostic:
            print(time.strftime('%Y-%m-%d %H:%M:%S') + ' agy models returned=0 error=cli_timeout', flush=True)
            raise RuntimeError('Antigravity 加载模型列表超时。请检查 Mac 到 Google 的网络后重试，无需重新登录。')
        if name == 'usage' and 'api key' in diagnostic:
            raise RuntimeError('API Key 模式没有订阅额度，请在 Google AI Studio 查看。')
        raise RuntimeError(f'Antigravity 查询 {name} 失败（exit={result.returncode}）。')
    if name == 'models':
        return output
    try:
        report = json.loads(output)
        if report['status'] != 'SUCCESS' or report['command']['name'] != name:
            raise ValueError
        data = report['command']['data']
        if not isinstance(data, dict):
            raise ValueError
        return data
    except (KeyError, TypeError, ValueError) as exc:
        raise RuntimeError(f'Antigravity 返回的 {name} 数据无法识别。') from exc


# agy models returns one row per variant. --model family-high conflicts with --effort low.
AGY_LEVELS = ('none', 'low', 'medium', 'high', 'xhigh', 'max')


def agy_family(ident):
    family, sep, level = ident.rpartition('-')
    return family if sep and level in AGY_LEVELS else ident


def parse_agy_models(output):
    choices, labels = {}, {}
    for line in output.splitlines():
        ident, sep, raw_label = line.partition('\t')
        raw_label = raw_label.strip()
        if not sep or not raw_label or not re.fullmatch(r'[\w.-]+', ident):
            continue
        family = agy_family(ident)
        label = raw_label
        if family != ident:
            label = re.sub(r' \(' + ident[len(family) + 1:] + r'\)$', '', label, flags=re.I)
        choices[family] = label
        labels[raw_label.lower()] = family
        labels[label.lower()] = family
    return choices, labels


def agy_label_map(output):
    return parse_agy_models(output)[1]


def agy_models(command, cwd):
    choices, _ = parse_agy_models(agy_query(command, cwd, 'models'))
    if not choices:
        raise RuntimeError('Antigravity 没有返回可用模型。')
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} agy models returned={len(choices)}", flush=True)
    return [{'id': key, 'label': value} for key, value in choices.items()]


def agy_selection(command, cwd, model=None, effort=None):
    data = agy_query(command, cwd, 'model', model, effort)
    ident, level = data.get('id'), data.get('effort') or None
    if not isinstance(ident, str) or not re.fullmatch(r'[\w.-]+', ident) or (level and level not in AGY_LEVELS):
        raise RuntimeError('Antigravity 返回的模型信息无法识别。')
    selected = agy_family(ident)
    if (model and model != selected) or (effort and effort != level):
        raise RuntimeError('Antigravity 未确认所选的模型或档位，请重新选择。')
    return {'model': selected, 'effort': level}


def agy_efforts(command, cwd, model, effort):
    data = agy_query(command, cwd, 'effort', model, effort)
    levels = data.get('available') if data.get('adjustable') else []
    if type(data.get('adjustable')) is not bool or not isinstance(levels, list) or any(e not in AGY_LEVELS for e in levels):
        raise RuntimeError('Antigravity 返回的档位信息无法识别。')
    return {'current': {'effort': data.get('current')}, 'efforts': [{'id': e, 'label': e} for e in levels],
            'effort_note': '仅本会话生效，显示当前模型支持的档位。'}


def agy_usage(command, cwd):
    data = agy_query(command, cwd, 'usage')
    windows = []
    try:
        for group in data['groups']:
            label = group.get('name') or group.get('id') or 'Antigravity'
            for bucket in group['buckets']:
                span = bucket['window']
                span = {'5h': '5 小时', 'weekly': '7 天', 'daily': '1 天'}.get(span, span)
                fraction, amount = bucket.get('remaining_fraction'), bucket.get('remaining_amount')
                if bucket.get('disabled'):
                    balance = '未启用'
                elif fraction is not None:
                    if type(fraction) not in (int, float) or not 0 <= fraction <= 1:
                        raise ValueError
                    balance = '剩余 ' + f'{fraction * 100:.1f}'.removesuffix('.0') + '%'
                elif type(amount) is int and amount >= 0:
                    balance = f'剩余 {amount}'
                else:
                    balance = '剩余额度未提供'
                reset = bucket.get('reset_time')
                reset_at = datetime.fromisoformat(reset.replace('Z', '+00:00')).timestamp() if reset else None
                windows.append({'label': label + ' · ' + span, 'balance': balance, 'reset_at': reset_at})
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise RuntimeError('Antigravity 返回的额度数据无法识别。') from exc
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} agy usage windows={len(windows)}", flush=True)
    return {'windows': windows}


def agy_group_matches(group, model):
    if not isinstance(model, str) or not model.strip():
        return True
    family = agy_family(model).lower()
    desc = str(group.get('description') or '').lower()
    norm_desc = re.sub(r'[^a-z0-9]+', ' ', desc)
    norm_model = re.sub(r'[^a-z0-9]+', ' ', family).strip()
    if norm_model and norm_model in norm_desc:
        return True
    if 'orchestrator' in family and 'orchestrator' in norm_desc:
        return True
    name = str(group.get('name') or '').lower()
    ids = [str(b.get('id') or '').lower() for b in group.get('buckets') or [] if isinstance(b, dict)]
    if family.startswith('gemini') or 'orchestrator' in family:
        return 'gemini' in name or any(i.startswith('gemini') for i in ids)
    if family.startswith(('claude', 'gpt')):
        return 'claude' in name or 'gpt' in name or any(i.startswith('3p') for i in ids)
    return False


def agy_limits(command, cwd, model=None):
    """Normalized read-only quota windows for the AGY model group (same shape as Codex windows)."""
    data = agy_query(command, cwd, 'usage')
    groups = data.get('groups')
    if not isinstance(groups, list) or not groups:
        raise RuntimeError('Antigravity 返回的额度数据无法识别。')
    matched = [g for g in groups if isinstance(g, dict) and agy_group_matches(g, model)]
    if not matched:
        return []
    span_mins = {'5h': 300, 'daily': 1440, 'weekly': 10080}
    windows = []
    for group in matched:
        for bucket in group.get('buckets') or []:
            if not isinstance(bucket, dict) or bucket.get('disabled'):
                continue
            fraction = bucket.get('remaining_fraction')
            if type(fraction) not in (int, float) or not 0 <= fraction <= 1:
                continue
            minutes = span_mins.get(bucket.get('window'))
            if not minutes:
                continue
            reset = bucket.get('reset_time')
            reset_at = datetime.fromisoformat(reset.replace('Z', '+00:00')).timestamp() if reset else None
            used = 100.0 if fraction <= 0 else round((1.0 - fraction) * 100, 4)
            windows.append({'minutes': minutes, 'used': used, 'reset_at': reset_at})
    return windows


def codebuddy_models(command, cwd):
    launch = command + ' --acp --no-session-persistence --strict-mcp-config'
    with catalog_process(launch, cwd, 'CodeBuddy') as (send, result, _):
        send({'jsonrpc': '2.0', 'method': 'initialize', 'id': 1,
              'params': {'protocolVersion': 1, 'clientCapabilities': {}, 'clientInfo': CLIENT}})
        result(1)
        send({'jsonrpc': '2.0', 'method': 'session/new', 'id': 2,
              'params': {'cwd': str(cwd), 'mcpServers': []}})
        return result(2)['models']['availableModels']
