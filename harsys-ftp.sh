#!/bin/bash
# Příjem menu přímo z Harsysu: FTP server na ZBOXu + převod na menu.json + TV čte lokální data.
#
# Spuštění na ZBOXu (přes SSH z pokladny: ssh spravce@<IP ZBOXu>):
#   curl -fsSL https://raw.githubusercontent.com/Netopyrko/tv-menu/main/harsys-ftp.sh | sudo bash
#
# Varianty:
#   ... | sudo bash -s nove-heslo   -> vygeneruje nové heslo pro FTP (jinak zůstane stávající)
#   ... | sudo bash -s github       -> TV zase čte menu z GitHubu (FTP server zůstane, jen se nepoužije)
#
# Harsys pak v okně „Export denní nabídky do XML“ (Shift+F10) s volbou „Odeslat na vlastní
# FTP server“ pošle XML na tento počítač; do ~1 minuty je menu na TV. Funguje i bez internetu.
set -euo pipefail

REPO="https://raw.githubusercontent.com/Netopyrko/tv-menu/main"
FTP_UZIVATEL=harsys
FTP_KOREN=/srv/harsys-ftp            # FTP uživatel nevidí nic jiného než tuhle složku
FTP_SLOZKA="$FTP_KOREN/denni_nabidka" # stejný název jako v Harsysu („Uložit na server do složky“)
DATA=/var/lib/tv-menu
PREVOD=/usr/local/lib/tv-menu/harsys_prevod.py
HESLO_SOUBOR=/root/harsys-ftp-heslo
PORT_WEB=8080

if [ "$(id -u)" -ne 0 ]; then
  echo "Spusť jako root:  ... | sudo bash" >&2
  exit 1
fi
krok() { echo; echo "=== $* ==="; }

# --- Návrat na GitHub ---------------------------------------------------------------------
if [ "${1:-}" = "github" ]; then
  if [ -f /etc/tv-menu.conf.github ]; then
    cp /etc/tv-menu.conf.github /etc/tv-menu.conf
    systemctl disable --now tv-menu-harsys.path tv-menu-harsys.timer 2>/dev/null || true
    pkill -u kiosk chromium || true
    echo "TV zase čte menu z GitHubu:"; cat /etc/tv-menu.conf
  else
    echo "Původní nastavení (/etc/tv-menu.conf.github) nenalezeno – nic neměním." >&2
  fi
  exit 0
fi

krok "1/6 Instalace FTP serveru"
apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y vsftpd python3 curl

krok "2/6 FTP uživatel $FTP_UZIVATEL (jen nahrávání do $FTP_KOREN)"
if ! id "$FTP_UZIVATEL" >/dev/null 2>&1; then
  useradd --home-dir "$FTP_KOREN" --no-create-home --shell /usr/sbin/nologin "$FTP_UZIVATEL"
fi
install -d -o root -g root -m 755 "$FTP_KOREN"            # kořen musí patřit rootovi (chroot)
install -d -o "$FTP_UZIVATEL" -g "$FTP_UZIVATEL" -m 755 "$FTP_SLOZKA"
if [ ! -s "$HESLO_SOUBOR" ] || [ "${1:-}" = "nove-heslo" ]; then
  python3 -c 'import secrets; a="abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"; print("".join(secrets.choice(a) for _ in range(14)))' > "$HESLO_SOUBOR"
  chmod 600 "$HESLO_SOUBOR"
fi
echo "$FTP_UZIVATEL:$(cat "$HESLO_SOUBOR")" | chpasswd

echo "$FTP_UZIVATEL" > /etc/vsftpd.tv-menu-uzivatele
# Vlastní PAM bez kontroly shellu (uživatel nemá přihlašovací shell) a jen pro povolené uživatele
cat > /etc/pam.d/vsftpd-tv-menu <<'EOF'
auth     required pam_listfile.so item=user sense=allow file=/etc/vsftpd.tv-menu-uzivatele onerr=fail
@include common-auth
@include common-account
@include common-session
EOF

[ -f /etc/vsftpd.conf.puvodni ] || cp /etc/vsftpd.conf /etc/vsftpd.conf.puvodni
cat > /etc/vsftpd.conf <<'EOF'
# FTP pro příjem denní nabídky z Harsysu (TV menu). Přihlásit se smí jen uživatel harsys
# a vidí jen /srv/harsys-ftp. Bez šifrování – jen pro vnitřní síť provozovny.
listen=YES
listen_ipv6=NO
anonymous_enable=NO
local_enable=YES
write_enable=YES
local_umask=022
chroot_local_user=YES
allow_writeable_chroot=NO
userlist_enable=YES
userlist_deny=NO
userlist_file=/etc/vsftpd.tv-menu-uzivatele
pam_service_name=vsftpd-tv-menu
pasv_enable=YES
pasv_min_port=40000
pasv_max_port=40050
xferlog_enable=YES
use_localtime=YES
dirmessage_enable=NO
ssl_enable=NO
secure_chroot_dir=/var/run/vsftpd/empty
EOF
systemctl enable vsftpd
systemctl restart vsftpd

krok "3/6 Převodník XML -> menu.json"
id tvmenu >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin tvmenu
install -d -o tvmenu -g tvmenu -m 755 "$DATA"
install -d -m 755 "$(dirname "$PREVOD")"
MISTNI="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || true)"
if [ -n "$MISTNI" ] && [ -f "$MISTNI/harsys_prevod.py" ]; then
  install -m 644 "$MISTNI/harsys_prevod.py" "$PREVOD"            # z flashky / složky projektu
else
  curl -fsS --max-time 60 -o "$PREVOD.novy" "$REPO/harsys_prevod.py?t=$(date +%s)"
  grep -q 'def pridej_vyprodane' "$PREVOD.novy" || { echo "Stažený převodník je vadný" >&2; exit 1; }
  install -m 644 "$PREVOD.novy" "$PREVOD"; rm -f "$PREVOD.novy"
fi
python3 -m py_compile "$PREVOD"

# Výchozí data: dosavadní menu z GitHubu, aby TV do prvního odeslání z Harsysu neztratila menu
if [ ! -s "$DATA/menu.json" ]; then
  if curl -fsS --max-time 60 -o "$DATA/menu.json.novy" "$REPO/menu.json" \
     && python3 -c 'import json,sys; json.load(open(sys.argv[1], encoding="utf-8"))' "$DATA/menu.json.novy"; then
    mv "$DATA/menu.json.novy" "$DATA/menu.json"
  else
    rm -f "$DATA/menu.json.novy"; echo '{"dny": []}' > "$DATA/menu.json"
  fi
  chown tvmenu:tvmenu "$DATA/menu.json"; chmod 644 "$DATA/menu.json"
fi

cat > /etc/systemd/system/tv-menu-harsys.service <<EOF
[Unit]
Description=TV menu - prevod exportu z Harsysu na menu.json

[Service]
Type=oneshot
User=tvmenu
ExecStart=/usr/bin/python3 $PREVOD
EOF
# Spustit hned, když Harsys něco nahraje…
cat > /etc/systemd/system/tv-menu-harsys.path <<EOF
[Unit]
Description=TV menu - hlidani slozky FTP

[Path]
PathChanged=$FTP_SLOZKA
PathChanged=$FTP_KOREN

[Install]
WantedBy=multi-user.target
EOF
# …a pro jistotu každých 30 s (zpracuje jen nový soubor)
cat > /etc/systemd/system/tv-menu-harsys.timer <<'EOF'
[Unit]
Description=TV menu - kontrola exportu z Harsysu kazdych 30 s

[Timer]
OnBootSec=30s
OnUnitActiveSec=30s
AccuracySec=1s

[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload
systemctl enable --now tv-menu-harsys.path tv-menu-harsys.timer

krok "4/6 Stránka čte lokální menu.json"
ln -sfn "$DATA/menu.json" /opt/tv-menu/menu.json
[ -f /etc/tv-menu.conf.github ] || cp /etc/tv-menu.conf /etc/tv-menu.conf.github
{
  echo "# Adresa stránky, kterou TV zobrazuje (menu z Harsysu přes FTP, viz harsys-ftp.sh)."
  echo "# Návrat na GitHub:  curl -fsSL $REPO/harsys-ftp.sh | sudo bash -s github"
  printf 'URL=%q\n' "http://127.0.0.1:$PORT_WEB/?data=menu.json&interval=30"
} > /etc/tv-menu.conf
pkill -u kiosk chromium || true

krok "5/6 Zkouška FTP (nahrát a smazat zkušební soubor)"
HESLO="$(cat "$HESLO_SOUBOR")" python3 - <<'EOF'
import io, os, ftplib
f = ftplib.FTP("127.0.0.1", timeout=20)
f.login("harsys", os.environ["HESLO"])
f.cwd("denni_nabidka")
f.storbinary("STOR zkouska.txt", io.BytesIO(b"test"))
f.delete("zkouska.txt")
f.quit()
print("FTP funguje (přihlášení, nahrání, smazání).")
EOF

krok "6/6 Hotovo – údaje pro Harsys"
IP="$(ip -4 -o addr show scope global | awk '{split($4, a, "/"); print a[1]; exit}')"
echo "  FTP server:  ${IP:-<IP adresa ZBOXu>}   (port 21, bez šifrování, pasivní režim)"
echo "  Uživatel:    $FTP_UZIVATEL"
echo "  Heslo:       $(cat "$HESLO_SOUBOR")      (znovu ukáže:  sudo cat $HESLO_SOUBOR)"
echo "  Složka:      denni_nabidka"
echo
echo "Pozor: IP adresu ZBOXu přiděluje router – nastav v routeru pevnou (rezervaci DHCP),"
echo "jinak se po restartu může změnit a Harsys by posílal jinam."
echo "Průběh převodu:  journalctl -u tv-menu-harsys -n 20"
