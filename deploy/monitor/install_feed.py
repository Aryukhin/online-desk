"""Install the one-way sample feed using existing trusted SSH aliases."""
import argparse
from pathlib import Path
import shlex
import subprocess

ROOT = Path(__file__).resolve().parent
LIB = "/usr/local/lib/online-desk-monitor"
CONFIG = "/etc/online-desk-monitor"


def remote(host, script, data=None):
    return subprocess.run(["ssh", "-oBatchMode=yes", "-oConnectTimeout=8", "--", host,
                           "set -eu; " + script], input=data, check=True,
                          stdout=subprocess.PIPE, timeout=60).stdout


def install(host, name, dest):
    remote(host, f'cat > {dest}.new; chmod 644 {dest}.new; mv {dest}.new {dest}', (ROOT / name).read_bytes())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("source")
    parser.add_argument("bot")
    args = parser.parse_args()
    source, bot = args.source, args.bot
    info = subprocess.check_output(["ssh", "-G", "--", bot], text=True)
    options = dict(line.split(" ", 1) for line in info.splitlines() if line.startswith(("hostname ", "port ")))
    host_key = remote(bot, "cut -d' ' -f1,2 /etc/ssh/ssh_host_ed25519_key.pub")
    public = remote(source, f"""cd {CONFIG}; umask 077
        test -f feed_key || ssh-keygen -q -t ed25519 -C desk-monitor-feed -N '' -f feed_key
        ssh-keygen -y -f feed_key""")
    remote(bot, f"""install -d -m 755 {LIB}
        home=/var/lib/desk-monitor-feed
        if ! id desk-monitor-feed >/dev/null 2>&1; then
            useradd --system --user-group --home-dir "$home" --no-create-home --shell /bin/sh desk-monitor-feed
        fi
        test "$(getent passwd desk-monitor-feed | cut -d: -f6)" = "$home"
        install -d -m 755 -o root -g root "$home" "$home/.ssh"
        install -d -m 750 -o desk-monitor-feed -g desk-monitor-feed "$home/data"
        cd "$home/.ssh"
        cat > authorized_keys.new
        if test -e authorized_keys && ! cmp -s authorized_keys.new authorized_keys; then
            echo "Different key already installed" >&2; exit 1
        fi
        chmod 644 authorized_keys.new; mv authorized_keys.new authorized_keys""",
        f'restrict,command="/usr/bin/python3 -IB {LIB}/feed.py" '.encode() + public)
    for server in (bot, source):
        for name in ("feed.py", "monitor.py"):
            install(server, name, f"{LIB}/{name}")
    remote(source, f"""cd {CONFIG}; umask 077
        cat > feed_known_hosts
        printf '%s\\n' {shlex.quote('MONITOR_FEED_HOST=' + options['hostname'])} \
            MONITOR_FEED_PORT={int(options['port'])} > feed
        install -d -m 755 /etc/systemd/system/online-desk-monitor.service.d""",
        b"desk-monitor-feed " + host_key)
    install(source, "feed.conf", "/etc/systemd/system/online-desk-monitor.service.d/feed.conf")
    remote(source, "systemctl daemon-reload; systemctl start online-desk-monitor.service")
    remote(bot, "test -s /var/lib/desk-monitor-feed/data/status.json")
    print("Feed installed")


if __name__ == "__main__":
    main()
