# Managed by Ansible (/opt/infrastructure)
# Custom Notification Callback Plugin: Sends a structured HTML change & version-diff report
# (Docker container updates old->new, APT package updates old->new, general Ansible task changes,
# reclaimed prune disk space, reboot-required state, and task errors) to Telegram (@sysalert_01_bot).

from __future__ import annotations

import html
import json
import os
import re
import time
import urllib.error
import urllib.request
from collections import OrderedDict

from ansible import context
from ansible.plugins.callback import CallbackBase

DOCUMENTATION = r"""
callback: telegram_report
type: notification
short_description: Sends detailed container, package, and task change summaries to Telegram
description:
  - Aggregates container version changes, APT package changes, and general Ansible task changes.
  - Sends a formatted HTML summary to Telegram at the end of playbook execution.
"""

DEFAULT_CHAT_ID = "8455819303"
MAX_TG_LEN = 3950
MAX_PKG_LINES = 15
MAX_TASK_LINES = 20

INTERNAL_HELPER_TASKS = {
    "Capture container versions before Docker Compose updates",
    "Refresh container metrics and capture versions after Docker Compose updates",
    "Capture installed APT package versions before updates",
    "Capture installed APT package versions and reboot state after updates",
    "Read existing rclone config if present",
}

SUMMARIZED_ELSEWHERE_TASKS = {
    "Upgrade system packages (manual only via --tags system_upgrade)",
    "Restart Docker Compose Stacks",
    "Start Semaphore safely",
}


def _parse_dpkg_snapshot(raw: str) -> tuple[dict[str, str], bool]:
    pkgs: dict[str, str] = {}
    reboot_req = False
    in_reboot = False
    for line in (raw or "").splitlines():
        if line.strip() == "---REBOOT_REQUIRED---":
            in_reboot = True
            continue
        if in_reboot:
            if line.strip().lower() == "yes":
                reboot_req = True
            continue
        if "\t" in line:
            pkg, ver = line.split("\t", 1)
            pkgs[pkg.strip()] = ver.strip()
    return pkgs, reboot_req


def _safe_item_label(res: dict) -> str:
    if res.get("_ansible_no_log"):
        return ""
    label = res.get("_ansible_item_label")
    item = label if label is not None else res.get("item")
    if item is None:
        return ""
    if isinstance(item, dict):
        for key in ("name", "dest", "path", "src", "service"):
            if key in item and isinstance(item[key], str):
                val = item[key]
                return os.path.basename(val.rstrip("/")) or val
        return ""
    if isinstance(item, str):
        return os.path.basename(item.rstrip("/")) or item
    return ""


def _extract_prune_reclaimed(stdout: str) -> str:
    reclaimed = []
    for m in re.finditer(r"(?m)^(?:Total reclaimed space:|Total:)\s+(\S+)", stdout or ""):
        val = m.group(1).strip()
        if not re.match(r"^0(?:\.0+)?B$", val):
            reclaimed.append(val)
    return " + ".join(reclaimed)


class CallbackModule(CallbackBase):
    CALLBACK_VERSION = 2.0
    CALLBACK_TYPE = "notification"
    CALLBACK_NAME = "telegram_report"
    CALLBACK_NEEDS_ENABLED = True

    def __init__(self, display=None, options=None):
        super().__init__(display=display, options=options)
        self.start_ts = time.time()
        self.playbook_name = "playbook"
        self.bot_token: str = (
            os.environ.get("SYSALERT_TG_BOT_TOKEN")
            or os.environ.get("SEMAPHORE_TELEGRAM_TOKEN")
            or ""
        )
        self.chat_id: str = os.environ.get("SYSALERT_TG_CHAT_ID", DEFAULT_CHAT_ID)

        self.host_data: dict[str, dict] = OrderedDict()

    def _host(self, hostname: str) -> dict:
        if hostname not in self.host_data:
            self.host_data[hostname] = {
                "containers_before": None,
                "containers_after": None,
                "pkgs_before": None,
                "pkgs_after": None,
                "reboot_required": False,
                "changed_tasks": OrderedDict(),
                "prune_reclaimed": "",
                "failures": [],
            }
        return self.host_data[hostname]

    def v2_playbook_on_start(self, playbook):
        self.start_ts = time.time()
        if getattr(playbook, "_file_name", None):
            self.playbook_name = os.path.basename(playbook._file_name)

    def v2_playbook_on_play_start(self, play):
        if self.bot_token:
            return
        try:
            vm = play.get_variable_manager()
            inv = vm._inventory
            if inv:
                for h_name in ("nas-01",):
                    h_obj = inv.get_host(h_name)
                    if h_obj is not None:
                        h_vars = vm.get_vars(play=play, host=h_obj)
                        tok = h_vars.get("SYSALERT_TG_BOT_TOKEN")
                        if tok and isinstance(tok, str) and "{{" not in tok:
                            self.bot_token = tok.strip()
                            break
        except Exception:
            pass

    def _record_special_or_changed(self, result, is_item: bool = False):
        host = result._host.get_name()
        h = self._host(host)
        task_obj = result._task
        raw_name = (task_obj.get_name() or "").strip()
        # Strip 'role_name : ' prefix for cleaner task display while retaining role separately
        if " : " in raw_name:
            role_part, short_task = raw_name.split(" : ", 1)
        else:
            role_part, short_task = "", raw_name

        res = result._result or {}

        if short_task == "Capture container versions before Docker Compose updates":
            try:
                h["containers_before"] = json.loads(res.get("stdout") or "{}")
            except Exception:
                pass
            return

        if short_task == "Refresh container metrics and capture versions after Docker Compose updates":
            try:
                h["containers_after"] = json.loads(res.get("stdout") or "{}")
            except Exception:
                pass
            return

        if short_task == "Capture installed APT package versions before updates":
            pkgs, _ = _parse_dpkg_snapshot(res.get("stdout") or "")
            if h["pkgs_before"] is None:
                h["pkgs_before"] = pkgs
            return

        if short_task == "Capture installed APT package versions and reboot state after updates":
            pkgs, reb = _parse_dpkg_snapshot(res.get("stdout") or "")
            h["pkgs_after"] = pkgs
            h["reboot_required"] = h["reboot_required"] or reb
            return

        if short_task in INTERNAL_HELPER_TASKS:
            return

        if not result.is_changed():
            return

        if short_task.startswith("Prune unused Docker images"):
            reclaimed = _extract_prune_reclaimed(res.get("stdout") or "")
            h["prune_reclaimed"] = reclaimed or "bereinigt"
            return

        # For loop tasks, v2_runner_item_on_ok handles individual changed items;
        # ignore the parent summary v2_runner_on_ok when 'results' list is present.
        if not is_item and isinstance(res.get("results"), list):
            return

        display_key = f"{role_part}: {short_task}" if role_part else short_task
        entry = h["changed_tasks"].setdefault(
            display_key, {"short": short_task, "role": role_part, "items": []}
        )
        item_lbl = _safe_item_label(res)
        if item_lbl and item_lbl not in entry["items"]:
            entry["items"].append(item_lbl)

    def v2_runner_item_on_ok(self, result):
        self._record_special_or_changed(result, is_item=True)

    def v2_runner_on_ok(self, result):
        self._record_special_or_changed(result, is_item=False)

    def v2_runner_on_failed(self, result, ignore_errors=False):
        if ignore_errors:
            return
        host = result._host.get_name()
        h = self._host(host)
        task_name = (result._task.get_name() or "Task").strip()
        res = result._result or {}
        if res.get("_ansible_no_log"):
            msg = "Ausgabe durch no_log geschützt"
        else:
            msg = str(res.get("msg") or res.get("stderr") or "Task fehlgeschlagen").strip()
            msg = re.sub(r"\s+", " ", msg)[:220]
        h["failures"].append((task_name, msg))

    def v2_runner_on_unreachable(self, result):
        host = result._host.get_name()
        h = self._host(host)
        res = result._result or {}
        msg = str(res.get("msg") or "Host nicht erreichbar").strip()
        msg = re.sub(r"\s+", " ", msg)[:220]
        h["failures"].append(("SSH / Host Unreachable", msg))

    def _format_container_section(self, h: dict) -> list[str]:
        before = h["containers_before"]
        after = h["containers_after"]
        if before is None or after is None:
            return []

        updates: list[str] = []
        all_names = sorted(set(before.keys()) | set(after.keys()))
        for name in all_names:
            b = before.get(name)
            a = after.get(name)
            esc_name = html.escape(name)
            if b is None and a is not None:
                updates.append(
                    f"• <code>{esc_name}</code>: neu (<code>{html.escape(a['version'])}</code>)"
                )
            elif a is None and b is not None:
                updates.append(f"• <code>{esc_name}</code>: entfernt")
            elif b is not None and a is not None:
                if b.get("digest") != a.get("digest"):
                    bv = html.escape(str(b.get("version") or b.get("short_digest", "?")))
                    av = html.escape(str(a.get("version") or a.get("short_digest", "?")))
                    if bv != av:
                        updates.append(
                            f"• <code>{esc_name}</code>: <code>{bv}</code> → <code>{av}</code>"
                        )
                    else:
                        bd = html.escape(str(b.get("short_digest", ""))[:7])
                        ad = html.escape(str(a.get("short_digest", ""))[:7])
                        updates.append(
                            f"• <code>{esc_name}</code>: <code>{av}</code> (Rebuild <code>{bd}</code> → <code>{ad}</code>)"
                        )
                elif b.get("container_id") != a.get("container_id"):
                    av = html.escape(str(a.get("version") or ""))
                    updates.append(
                        f"• <code>{esc_name}</code>: neu gestartet/erstellt (<code>{av}</code>)"
                    )

        lines = ["<b>🐳 Docker-Container:</b>"]
        if updates:
            lines.extend(updates)
        else:
            lines.append(f"• Alle {len(after)} Container aktuell (keine Updates)")
        return lines

    def _format_pkg_section(self, h: dict) -> list[str]:
        before = h["pkgs_before"]
        after = h["pkgs_after"]
        if before is None or after is None:
            return []

        changes: list[str] = []
        for pkg in sorted(set(before.keys()) | set(after.keys())):
            bv = before.get(pkg)
            av = after.get(pkg)
            ep = html.escape(pkg)
            if bv is None and av is not None:
                changes.append(f"• <code>{ep}</code>: neu (<code>{html.escape(av)}</code>)")
            elif av is None and bv is not None:
                changes.append(f"• <code>{ep}</code>: entfernt")
            elif bv != av:
                changes.append(
                    f"• <code>{ep}</code>: <code>{html.escape(bv)}</code> → <code>{html.escape(av)}</code>"
                )

        if not changes and not h["reboot_required"]:
            return []

        lines = [f"<b>📦 System-Pakete ({len(changes)}):</b>" if changes else "<b>📦 System-Status:</b>"]
        if changes:
            lines.extend(changes[:MAX_PKG_LINES])
            if len(changes) > MAX_PKG_LINES:
                lines.append(f"• <i>… und {len(changes) - MAX_PKG_LINES} weitere Pakete</i>")
        if h["reboot_required"]:
            lines.append("⚠️ <i>Reboot erforderlich (automatisches Wartungsfenster aktiv)</i>")
        return lines

    def _format_general_section(self, h: dict) -> list[str]:
        has_container_diff = h["containers_before"] is not None and h["containers_after"] is not None
        has_pkg_diff = h["pkgs_before"] is not None and h["pkgs_after"] is not None

        items_out: list[str] = []
        for key, info in h["changed_tasks"].items():
            short = info["short"]
            if short in SUMMARIZED_ELSEWHERE_TASKS:
                if short.startswith("Upgrade system") and has_pkg_diff:
                    continue
                if short in ("Restart Docker Compose Stacks", "Start Semaphore safely") and has_container_diff:
                    continue

            label = html.escape(key)
            sub_items = info["items"]
            if sub_items:
                shown = ", ".join(f"<code>{html.escape(i)}</code>" for i in sub_items[:5])
                if len(sub_items) > 5:
                    shown += f" (+{len(sub_items) - 5})"
                items_out.append(f"• {label} ({shown})")
            else:
                items_out.append(f"• {label}")

        if h["prune_reclaimed"]:
            items_out.append(
                f"• Docker Image/Cache-Prune (<code>{html.escape(h['prune_reclaimed'])}</code>)"
            )

        if not items_out:
            return []

        lines = ["<b>🔧 Konfigurations- &amp; Task-Änderungen:</b>"]
        lines.extend(items_out[:MAX_TASK_LINES])
        if len(items_out) > MAX_TASK_LINES:
            lines.append(f"• <i>… und {len(items_out) - MAX_TASK_LINES} weitere Tasks</i>")
        return lines

    def v2_playbook_on_stats(self, stats):
        if context.CLIARGS.get("check"):
            return
        if os.environ.get("TELEGRAM_REPORT_SKIP") == "1":
            return
        if not self.bot_token:
            self._display.v("[telegram_report] Kein Telegram Bot-Token verfügbar – überspringe Report.")
            return

        hosts = sorted(stats.processed.keys())
        if not hosts:
            return

        duration = max(1, int(round(time.time() - self.start_ts)))
        mins, secs = divmod(duration, 60)
        dur_str = f"{mins}m {secs}s" if mins else f"{secs}s"

        any_failure = any(
            (stats.failures.get(h, 0) > 0 or stats.dark.get(h, 0) > 0) for h in hosts
        )
        source = "Semaphore" if os.environ.get("SEMAPHORE_WEB_ROOT") else "CLI"
        header_icon = "❌" if any_failure else "✅"
        header_title = "Ansible Fehler-Report" if any_failure else "Ansible Update-Report"

        tags = list(context.CLIARGS.get("tags") or [])
        tags_clean = [t for t in tags if t != "all"]
        tag_info = f" | Tags: <code>{html.escape(','.join(tags_clean))}</code>" if tags_clean else ""

        msg_lines = [
            f"{header_icon} <b>{header_title}</b> (<code>{html.escape(self.playbook_name)}</code>)",
            f"⏱ Dauer: <code>{dur_str}</code> | Quelle: {source}{tag_info}",
        ]

        for host in hosts:
            s = stats.summarize(host)
            h = self._host(host)
            host_failed = s["failures"] > 0 or s["unreachable"] > 0
            host_icon = "🔴" if host_failed else "🖥"
            msg_lines.append("")
            msg_lines.append(
                f"{host_icon} <b>Host: <code>{html.escape(host)}</code></b> "
                f"(ok={s['ok']}, changed={s['changed']}, failed={s['failures'] + s['unreachable']})"
            )

            for task_name, err in h["failures"]:
                msg_lines.append(
                    f"🚨 <b>{html.escape(task_name)}:</b> <code>{html.escape(err)}</code>"
                )

            c_lines = self._format_container_section(h)
            p_lines = self._format_pkg_section(h)
            g_lines = self._format_general_section(h)

            if c_lines:
                msg_lines.extend(c_lines)
            if p_lines:
                msg_lines.extend(p_lines)
            if g_lines:
                msg_lines.extend(g_lines)

            if not host_failed and not p_lines and not g_lines:
                # Check if container section also had 0 actual updates
                no_c_updates = (not c_lines) or any("keine Updates" in ln for ln in c_lines)
                if no_c_updates and not c_lines:
                    msg_lines.append("✨ Keine Änderungen (100% Sollzustand)")

        text = "\n".join(msg_lines)
        if len(text) > MAX_TG_LEN:
            # Truncate cleanly on a line boundary so HTML tags are never cut in half
            kept: list[str] = []
            total = 0
            for ln in msg_lines:
                if total + len(ln) + 1 > MAX_TG_LEN - 60:
                    kept.append("<i>… (Report gekürzt)</i>")
                    break
                kept.append(ln)
                total += len(ln) + 1
            text = "\n".join(kept)

        self._send_telegram(text)

    def _send_telegram(self, text: str):
        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        payload = json.dumps(
            {
                "chat_id": self.chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                resp.read()
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")[:200]
            self._display.warning(f"[telegram_report] HTTP {e.code} beim Senden an Telegram: {body}")
        except Exception as e:
            self._display.warning(f"[telegram_report] Fehler beim Senden an Telegram: {e}")
