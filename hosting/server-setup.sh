#!/bin/bash
# Налаштовує чистий сервер з Ubuntu: роздає готові відео по HTTPS і приймає їх лише з ПК власника.
# Готовий файл із вашим ключем створює: python3 hosting/publish.py setup
set -euxo pipefail
KEY='__PUBLIC_KEY__'
DIR=/srv/vrc-link

export DEBIAN_FRONTEND=noninteractive
for try in 1 2 3 4 5; do  # одразу після створення сервера мережа чи apt бувають ще зайняті
  apt-get -o DPkg::Lock::Timeout=300 update && apt-get -o DPkg::Lock::Timeout=300 install -y caddy rsync curl && break
  [ "$try" -lt 5 ] && sleep 20
done
command -v caddy && command -v rrsync

# Ключ із ПК дозволяє лише записувати відео в одну теку: ні команд, ні читання інших файлів.
id vrclink 2>/dev/null || useradd --create-home --shell /bin/sh vrclink
install -d -o vrclink -g vrclink -m 755 "$DIR"
install -d -o vrclink -g vrclink -m 700 ~vrclink/.ssh
echo "command=\"$(command -v rrsync) -wo $DIR\",restrict $KEY" > ~vrclink/.ssh/authorized_keys
chown vrclink: ~vrclink/.ssh/authorized_keys
chmod 600 ~vrclink/.ssh/authorized_keys

# Образи Oracle закривають усе, крім SSH, ще й усередині сервера.
if command -v iptables && iptables -S INPUT | grep -q REJECT; then
  for port in 80 443; do
    iptables -C INPUT -p tcp --dport $port -j ACCEPT 2>/dev/null || iptables -I INPUT 1 -p tcp --dport $port -j ACCEPT
  done
  if command -v netfilter-persistent; then netfilter-persistent save; fi
fi

# Безкоштовна адреса з IP сервера: 203-0-113-5.sslip.io. Сертифікат Caddy отримує сам.
if [ -z "${HOST:-}" ]; then
  IP=$(curl -4fsS --retry 5 https://checkip.amazonaws.com || curl -4fsS --retry 5 https://api.ipify.org)
  HOST="${IP//./-}.sslip.io"
fi
cat > /etc/caddy/Caddyfile <<CADDY
{
	servers {
		protocols h1 h2
	}
}
$HOST {
	@video path_regexp ^/v/[0-9a-f]{16}/([0-9]{3,4}/)?[A-Za-z0-9_]+\.(m3u8|ts|jpg)\$
	handle @video {
		uri strip_prefix /v
		root * $DIR
		@list path *.m3u8
		header @list Content-Type application/vnd.apple.mpegurl
		header @list Cache-Control no-cache
		@part path *.ts
		header @part Content-Type video/mp2t
		@fixed path *.ts *.jpg
		header @fixed Cache-Control max-age=86400
		header Access-Control-Allow-Origin *
		file_server
	}
	handle / {
		respond "VRC Link"
	}
	handle {
		respond 404
	}
	# Шматка може ще не бути, бо відео саме вивантажується. Плеєр не має запам'ятати це надовго.
	handle_errors {
		header Cache-Control no-store
		respond "{err.status_text}"
	}
}
CADDY
systemctl enable caddy
systemctl restart caddy
echo "Готово: https://$HOST"
