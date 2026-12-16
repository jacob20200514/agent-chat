"""User-run setup only. Never accept a bot token as a CLI argument or config value."""
import os
from pathlib import Path
import subprocess
import sys

import private_actions
import server
import telegram_api
import telegram_bridge


def configure():
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise SystemExit('请在 Mac 自己的交互终端里运行。')
    os.umask(0o077)
    config = server.load(telegram_bridge.CONFIG, None)
    if not config or not config.get('allowed_user_id'):
        raise SystemExit('请先启用工作 Bot。')
    service = 'agentsbot-telegram'
    token = telegram_bridge.load_token(service)
    if not token:
        # SSH (including reattached tmux without SSH_CONNECTION) cannot show the GUI
        # unlock prompt. Let macOS read the password directly from the user's tty.
        login = str(Path.home() / 'Library/Keychains/login.keychain-db')
        print('先解锁登录钥匙串。如有提示，输入 Mac 登录密码（不是 Bot 令牌），输入不显示。', flush=True)
        if subprocess.run(['/usr/bin/security', 'unlock-keychain', login]).returncode:
            raise SystemExit('登录钥匙串解锁失败，未写入令牌。请在 Mac 本机终端重试。')
        # A locked keychain can hide an existing item. Never replace it on retry.
        token = telegram_bridge.load_token(service)
    original = telegram_bridge.load_token()
    if not original:
        raise SystemExit('无法读取工作 Bot 的钥匙串项，未写入新令牌。请在 Mac 本机终端核对。')
    if not token:
        print('现在输入第二个 Bot 的令牌。输入不显示，按回车后再输入一次。不会替换已有钥匙串项。', flush=True)
        result = subprocess.run(['/usr/bin/security', 'add-generic-password', '-s', service, '-a', 'bot', '-w'])
        if result.returncode:
            raise SystemExit('钥匙串写入失败，未启用私人 Bot。请在 Mac 本机终端核对登录钥匙串。')
        token = telegram_bridge.load_token(service)
    if not token or token.partition(':')[0] == original.partition(':')[0]:
        raise SystemExit('缺少有效的独立令牌，未启用。请在钥匙串访问中核对 agentsbot-telegram。')
    client = telegram_api.Client(token, telegram_api.parse_proxy(config.get('proxy')))
    try:
        me = client.call('getMe', lane='poll')
    except telegram_api.TelegramError as exc:
        raise SystemExit('无法核实 Bot 身份：' + exc.summary()) from None
    finally:
        client.close()
    if not me.get('is_bot') or me.get('id') != int(token.partition(':')[0]) or not me.get('has_topics_enabled'):
        raise SystemExit('请先用 BotFather 为第二个 Bot 打开 Threaded Mode，然后再运行本命令，不必重复录入。')
    root = Path.home() / '.agentsbot'
    root.mkdir(mode=0o700, exist_ok=True)
    if root.resolve() != root or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
        raise SystemExit('私人助手目录不是本人独占，未启用。')
    path = telegram_bridge.PERSONAL + telegram_bridge.CONFIG
    if not server.load(path, None) and not (root / 'brain').exists():
        private_actions.brain(Path.home()).initialize(transactional=True)
    with private_actions.brain(Path.home()).locked() as db:
        private_actions.brain(Path.home()).active(db)
    setup = dict(allowed_user_id=int(config['allowed_user_id']), bot_id=me['id'])
    if config.get('proxy'):
        setup['proxy'] = config['proxy']
    old = server.load(path, None)
    if old is not None and old != setup:
        raise SystemExit('本机已有不同的私人 Bot 配置，未改写。')
    if old is None:
        server.save(path, setup)
    print('第二个 Bot 已核验，凭据保存在登录钥匙串。未重启、未发消息。')


if __name__ == '__main__':
    configure()
