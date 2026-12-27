# Infrastructure as Code (IaC) Monorepo

Zentrales Ansible-Monorepo zur deklarativen, idempotenten Verwaltung der gesamten Server-Infrastruktur (**`nas-01`** im Heimnetz und **`dmz-01`** als exponierter Edge-VPS bei Netcup).

---

## 🏛️ Architektur & Topologie

```text
Internet (IPv4/IPv6, INWX DNS + DNSSEC)
   │  TCP 80 (301→HTTPS) & TCP 443 (L4 TLS/SNI-Whitelist)
   ▼
[ dmz-01 — Netcup VPS, Debian 13, 2 vCPU / 2 GB RAM ]
   • nftables Default-Drop + CrowdSec Security Engine & Firewall Bouncer
   • TCP BBR + fq + 32 MiB Socket-Buffer + 1 GiB Swap
   • HAProxy 3.0 Zero-Knowledge L4 SNI-Passthrough (send-proxy-v2, keine TLS-Keys auf VPS)
   • Prometheus Exporter (node_exporter, HAProxy, CrowdSec) strikt auf 10.99.0.1
   │
   ║  WireGuard Point-to-Point Tunnel (wg-dmz: 10.99.0.1/30 ↔ 10.99.0.2/30, MTU 1400)
   ║  ausgehend von nas-01 initiiert (kein Port-Forwarding auf der FritzBox)
   ▼
[ nas-01 — Debian 13, i5-12400F, 16 GB RAM, GTX 1070 Ti, 512 GB NVMe + 3 TB WD Red ]
   • Fail-Closed Firewall (table inet dmz_guard in prerouting): erlaubt nur TCP 443 (Caddy) & TCP 3100 (Write-Only Loki Push)
   • Caddy (caddy:latest) terminiert TLS nativ (Let's Encrypt über dmz-01 + Tailscale-Zertifikate)
   • AdGuard Home (IPv4 + ULA-IPv6 Split-DNS: *.rnet.at → 192.168.178.46 im Heimnetz)
   • Docker Stack im isolierten proxy_net (172.30.0.0/16)
```

* **Strikte Repo-Trennung:** System- & Server-Konfiguration liegt ausschließlich hier (`/opt/infrastructure`); User-Space-Konfigurationen (Hyprland, Zsh, Neovim, Desktop) liegen im separaten Dotfiles-Repository (`~/.dotfiles`).
* **Zero-Leak Secret Management:** Keine Klartext-Secrets und keine Vault-Dateien im öffentlichen Repo. Alle AES-256-verschlüsselten Ansible-Vault-Secrets (`SYSALERT_TG_BOT_TOKEN`, DB-Passwörter, OAuth-Credentials, `restic_password`) liegen im **privaten Git-Submodule `host_vars/`** (`git@github.com:reitererkvn/secrets.git` → `host_vars/<hostname>/secrets.yml`). Ansible lädt diese je Host automatisch (ohne Vault-Zwang für Hosts ohne eigene Secrets wie `dmz-01`). WireGuard-Private-Keys werden lokal auf den jeweiligen Hosts erzeugt (`/etc/wireguard/wg-dmz.key`, `0600`) und verlassen den Host nie.

---

## 📦 Playbooks & Rollen

Das Master-Playbook `site.yml` bündelt die beiden strikt getrennten Host-Playbooks `nas.yml` und `dmz.yml`:

### NAS-Infrastruktur (`nas.yml` → Host `nas-01`)
* **`nas_base`** (`tags: base, nas`): Debian-13-Basis, Docker CE + NVIDIA Container Toolkit im **CDI-Modus**, `fail2ban`, `rclone`, nativer HDD-Standby (`force_spindown_time = 240` in `/etc/hdparm.conf`), bedingter wöchentlicher Auto-Reboot (`conditional-reboot.timer`, Sonntag 05:00 Uhr nur bei `/var/run/reboot-required`), Zsh-Umgebung.
* **`nas_storage`** (`tags: storage, nas`): Btrfs-Subvolumes auf NVMe (`LABEL=NAS-SSD`, inkl. isolierter nicht-gesnapshotteter Subvolumes `@var_lib_docker`, `@var_lib_containerd` & `@var_cache`) & 3TB WD Red (`LABEL=HDD-01`), MergerFS-Pool (`/lib/immich`), Snapper-Konfigurationen (SSD `root`/`home`/`immich` 7 Tage, HDD `immich-hdd`/`paperless-hdd` 30 Tage ohne Timeline für ungestörten Standby).
* **`nas_backups`** (`tags: backups, nas`):
  * Zentrale nächtliche Wartungs-Pipeline (`nas-nightly.timer` um 02:00 Uhr → `nas-backup-pipeline.sh`, CLI-Modi: `all|local|sync-only|cloud|tiering`):
    1. Immich SSD→HDD Tiering (`immich-mover.sh`, 50 GB Limit) – ein einziger HDD-Wakeup pro Nacht.
    2. Konsistente Pre-Snapshot-DB-Dumps (`pg_dumpall | zstd` & `sqlite3 .backup`), SSD-Snapshots, 1:1 SSD→HDD Snapshot-Spiegelung und HDD-Archive-Snapshots (`nas_local_snapshot_sync.sh`).
    3. Restic-Cloud-Backup nach Google Drive (`nas_cloud_sync.sh`, Cache unter `/var/cache/restic`, Retention mit `--group-by host,tags`, Excludes für laufende DB-Rohdaten & Caches).
  * Event-basierter Cloud-Backup-Trigger (`homeserver-cloud-backup.path`) für eingehende Desktop-Snapshots (`homeserver_sync.done`).
  * Prometheus Textfile-Metriken (`/var/lib/node_exporter/textfile_collector/`) für **Backup-Status/Alter**, **standby-sichere HDD-01 Drehzahl/Status-Erfassung** (`hdd-state-metrics.timer` via `hdparm -C`) sowie **NVMe- & standby-sichere HDD S.M.A.R.T.-Gesundheitswerte** (`smart-metrics.timer` alle 15 Min., weckt die Platte nicht auf).
* **`nas_dmz_tunnel`** (`tags: dmz_tunnel, nas`): Ausgehender WireGuard-Tunnel (`wg-dmz`, `10.99.0.2/30`) zu `dmz-01` mit fail-closed `nftables`-Isolation (`table inet dmz_guard` via `PreUp`), die jeglichen Traffic von `dmz-01` außer `TCP 443` (Caddy) und `TCP 3100` (Write-Only Loki-Push-Proxy über Caddy) bereits vor Routing/Docker-NAT verwirft.
* **`nas_docker`** (`tags: docker, nas`): Provisioniert sämtliche Container, Netzwerke, Grafana-Dashboards & Telegram-Alert-Regeln unter `/opt/docker/`, den standby-sicheren Docker-Versions-/Health-Exporter (`container-metrics.timer`) sowie automatisches `docker image/builder prune` (> 7 Tage) bei Image-Pulls.

### DMZ-Edge-Infrastruktur (`dmz.yml` → Host `dmz-01`)
* **`dmz_edge`** (`tags: dmz, edge`): Provisioniert und härtet den Netcup Debian-13-VPS komplett von Grund auf: Admin-User `kevin` (`NOPASSWD` sudo, Key-only SSH, `PermitRootLogin no`, `AllowAgentForwarding no`), 1-GiB-Swapfile, TCP-BBR + 32-MiB-Buffer (`ip_forward = 0`), `unattended-upgrades` inkl. bedingtem Auto-Reboot um `04:30` (nur bei `/var/run/reboot-required`), `nftables` Default-Drop, **CrowdSec + `nftables` Firewall Bouncer**, Kernel-WireGuard (`10.99.0.1/30`), **HAProxy 3.0** L4-SNI-Whitelist (`send-proxy-v2`), WireGuard-interne Prometheus-Exporter (`node-exporter`, HAProxy, CrowdSec) und **Grafana Alloy** (Log-Shipping von Journal + CrowdSec Write-Only nach `nas-01`).

---

## 🚀 Verwaltete Services (`nas-01`)

| Service | Container | Endpunkt / Zugriff | Zweck & Besonderheiten |
| :--- | :--- | :--- | :--- |
| **Caddy** | `caddy` (`caddy:latest`) | `80/443`, Tailscale `:3000–3003, :9090` | Reverse Proxy (`proxy_protocol` für `10.99.0.1/32`, `protocols h1 h2`), natives Let's Encrypt & Tailscale TLS. |
| **Immich** | `immich_server`, `immich_machine_learning`, `immich_postgres`, `immich_redis` | `https://immich.rnet.at` | Foto-/Video-Backup (unbegrenzte Uploads über `dmz-01` & Gigabit-LAN via Split-DNS), CUDA-ML auf GTX 1070 Ti. |
| **Paperless-ngx** | `paperless_webserver`, `paperless_db`, `paperless_redis` | `https://docs.rnet.at` | Dokumentenmanagement & OCR (OAuth Google/MS, Media auf `/mnt/HDD-01/paperless`, Embeddings via Ollama). |
| **Ollama** | `ollama` (`ollama:0.2.8`) | `127.0.0.1:11434` / `proxy_net` | Lokale GPU-Embeddings (`mxbai-embed-large`) für Paperless auf GTX 1070 Ti. |
| **Vaultwarden** | `vaultwarden` | `https://vault.rnet.at` | Bitwarden-kompatibler Passwort-Manager (`SIGNUPS_ALLOWED=false`). |
| **Home Assistant** | `homeassistant`, `matter-server` | `https://ha.rnet.at`, Matter `:3003` | Smart Home (`network_mode: host`, Port `8122`, Google Assistant & Matter/Thread). |
| **AdGuard Home** | `adguard` | DNS `53/tcp+udp`, UI `:3002` (Tailscale) | Lokaler DNS-/Ad-Blocker & Split-DNS (`*.rnet.at → 192.168.178.46`, per IPv4 + ULA-IPv6 in FritzBox verteilt). |
| **Semaphore UI** | `semaphore`, `semaphore-db` | `:3000` (Tailscale) | Ansible Web-UI mit Telegram-Benachrichtigungen (`@sysalert_01_bot`). |
| **Monitoring** | `prometheus`, `grafana`, `loki`, `alloy-nas`, `node-exporter-nas`, `nvidia-gpu-exporter`, `cadvisor`, `blackbox-exporter` | Grafana `:3001`, Prometheus `:9090` (Tailscale) | Provisionierte Dashboards (`NAS-01` inkl. GPU, Container, Backups, HDD-RPM, S.M.A.R.T., Caddy-HTTP & Loki-Logs sowie `DMZ-01` inkl. HAProxy, CrowdSec, Blackbox-HTTPS/TLS & DMZ-Logs), 14-Tage-Log-Retention & Telegram-Alerting. |

---

## 🔔 Monitoring & Alarmierung (`@sysalert_01_bot`)

* **Grafana Dashboards** (provisioniert in `roles/nas_docker/files/grafana/dashboards/`):
  * `nas-overview.json`: Host-Ressourcen, CPU/NVMe-Temp, GTX 1070 Ti (Load, Temp, Watt, VRAM), **komplette interaktive Docker-Container-Übersichtstabelle** (alle Container mit Health/Status, echter App-Version, Uptime, CPU %, RAM, Net RX/TX, Restarts, OOM-Kills & Klick-Filter für Loki-Logs) + Top-10-Trends, Backup-Status & Alter, HDD-01 Drehzahl/Standby-Verlauf (`0 RPM` / `5400 RPM`), S.M.A.R.T.-Health/Wearout/Sektoren sowie Caddy HTTP-Requests & p95-Latenzen.
  * `dmz-overview.json`: DMZ-Status, aktive CrowdSec-Bans & Alerts, HAProxy HTTPS-Sessions & geblockte SNI-Scans, Public vs. WireGuard-Traffic, VPS-Ressourcen sowie Blackbox End-to-End HTTPS-Status, TLS-Zertifikat-Restlaufzeit & Antwortzeiten.
* **Grafana Telegram-Alarme** (provisioniert unter `/opt/docker/grafana/provisioning/alerting/`):
  * Backup fehlgeschlagen (`nas_backup_last_status < 1`)
  * Nächtliches NAS-Backup überfällig (`> 27 h` für `nas_local_sync` & `cloud_nas`)
  * `dmz-01` / WireGuard-Tunnel offline (`> 2 min`)
  * Speicherplatz kritisch (`> 90 %` auf SSD `/` oder HDD `/mnt/HDD-01`)
  * Öffentlicher Dienst über DMZ/HTTPS nicht erreichbar (`probe_success < 1` für `> 3 min`)
  * TLS-Zertifikat läuft in `< 14 Tagen` ab
  * Festplatten S.M.A.R.T.-Status fehlerhaft oder HDD-01 defekte/pending Sektoren (`> 0`)
* **Semaphore UI & Ansible Update-Report (`callback_plugins/telegram_report.py`):** Semaphore sendet den Task-Status inkl. Link (`SEMAPHORE_WEB_ROOT`), während das Ansible-Callback-Plugin `telegram_report` am Ende jedes Laufs einen strukturierten HTML-Änderungsbericht an Telegram schickt (aktualisierte Docker-Container `alt → neu`, aktualisierte `apt`-Pakete `alt → neu`, allgemeiner Konfigurations-/Task-Diff, freigegebener Docker-Prune-Speicher sowie ausstehender Reboot-Status).

---

## 🛠️ Betrieb, CLI & Semaphore

### Voraussetzungen (Bootstrap auf neuer Hardware)
1. **Ansible Collections (nur bei nacktem `ansible-core`; im vollen `ansible`-Paket & in Semaphore bereits offline enthalten):**
   ```bash
   ansible-galaxy collection install -r requirements.bootstrap.yml
   ```
2. **Frischer `dmz-01` Bootstrap (einmalig als `root`):**
   ```bash
   ansible-playbook dmz.yml -e ansible_user=root
   ```
   Anschließend den neuen WireGuard Public Key (`/etc/wireguard/wg-dmz.pub`) in `group_vars/all/dmz_tunnel.yml` eintragen.
3. **Secrets verwalten (privates Submodule `host_vars/` + Ansible Vault):**
   ```bash
   # Beim erstmaligen Klonen des Repos inkl. privatem Secrets-Submodule:
   git clone --recurse-submodules git@github.com:reitererkvn/infrastructure.git

   # Secrets für einen Host bearbeiten (und danach im Submodule + Hauptrepo committen):
   ansible-vault edit host_vars/nas-01/secrets.yml
   ```

### Häufige Kommandos (CLI & Semaphore-Tags)
```bash
# DMZ-01 Sollzustand prüfen (braucht kein Vault-Passwort)
ansible-playbook dmz.yml

# DMZ-01 inkl. vollständigem apt dist-upgrade
ansible-playbook dmz.yml --tags dmz,system_upgrade

# NAS-01 Sollzustand prüfen (ohne dist-upgrade & ohne Image-Pulls)
ansible-playbook nas.yml --ask-vault-pass

# NAS-01 inkl. apt dist-upgrade (in Semaphore: Tags "nas" + "system_upgrade")
ansible-playbook nas.yml --ask-vault-pass --tags nas,system_upgrade

# Nur Docker-Stacks aktualisieren & neue Images pullen (in Semaphore: Tags "docker" + "pull_images")
ansible-playbook nas.yml --ask-vault-pass --tags docker,pull_images
```

> **Hinweis zu Semaphore Task-Templates:**
> Da `apt dist-upgrade` in `nas_base` und `dmz_edge` durch das Tag `never` geschützt ist, müssen in Semaphore für System-Updates jeweils **beide** Tags gesetzt sein (`nas` + `system_upgrade` bzw. `dmz` + `system_upgrade`). Semaphore startet sich selbst nur bei explizitem Tag `infrastructure_only` neu, um laufende Tasks nicht abzubrechen.

---

## ⚠️ Wichtige technische Fallstricke

1. **Ollama Version-Pinning (`0.2.8`):** Bewusst für die Pascal GTX 1070 Ti (Compute 6.1, Debian-Treiber 550) gepinnt. Neuere Versionen (`0.40+`) verlangen CUDA 13 / Treiber `>= 570` und fallen auf CPU zurück.
2. **NVIDIA CDI Runtime (`nas-01`):** `mode = "cdi"` in `/etc/nvidia-container-runtime/config.toml` + `/etc/cdi/nvidia.yaml` verhindert, dass laufende Container nach einem `systemctl daemon-reload` den GPU-Zugriff verlieren.
3. **Nativer HDD-Standby (`WD30EFRX`):** Debian ignoriert `spindown_time` ohne APM-Flag (Debian Bug #758988); daher zwingend `force_spindown_time = 240` in `/etc/hdparm.conf` nutzen – keine manuellen `hdparm -y`-Skripte.
4. **Restic Retention (`--group-by host,tags`):** Zwingend erforderlich, da die Btrfs-Snapshot-Pfade täglich neue IDs haben.
5. **Semaphore UI Upgrades:** Nicht auf ältere Zwischenversionen downgraden (DB-Schema-Migrationen).
