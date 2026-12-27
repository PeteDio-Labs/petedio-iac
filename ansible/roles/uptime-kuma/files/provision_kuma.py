#!/usr/bin/env python3
"""Reconcile an Uptime Kuma instance against a declared monitor set.

Uptime Kuma v1 has no REST API for creating monitors — the admin surface is
Socket.IO — so this speaks that protocol through uptime-kuma-api rather than
driving the web UI.

Idempotent by monitor NAME: a monitor that is absent gets created, one whose
declared fields have drifted gets edited back, and one that already matches is
left alone. Re-running is therefore safe and is how config changes are applied.

Reads a JSON config on argv[1], writes a JSON result to stdout. Every
credential arrives in that file, never on the command line, so nothing lands in
the process table.
"""
import json
import sys
import time

from uptime_kuma_api import (
    MaintenanceStrategy, MonitorType, NotificationType, UptimeKumaApi, UptimeKumaException,
)

TYPES = {
    "http": MonitorType.HTTP, "port": MonitorType.PORT, "dns": MonitorType.DNS,
    # A push monitor waits for the checked host to call in, and goes DOWN when no
    # call arrives within its interval (PET-529, the nightly backup check).
    "push": MonitorType.PUSH,
    # A keyword monitor is an HTTP check that also needs a string in the body. It
    # watches the house's public IPv4 through api.ipify.org (PET-588).
    "keyword": MonitorType.KEYWORD,
}

# Declared-field -> Kuma socket-field. Kuma is inconsistent about case and this
# table is the single place that knows it.
FIELD_MAP = {
    "url": "url",
    "hostname": "hostname",
    "port": "port",
    "ignore_tls": "ignoreTls",
    "accepted_statuscodes": "accepted_statuscodes",
    "dns_resolve_server": "dns_resolve_server",
    "dns_resolve_type": "dns_resolve_type",
    "description": "description",
    "push_token": "pushToken",
    "keyword": "keyword",
    # Kuma notifies at 7, 14 and 21 days before a certificate expires (PET-710).
    "expiry_notification": "expiryNotification",
}


def notif_ids(monitor):
    """Ids attached to a monitor, whatever shape this Kuma reports them in.

    ⚠ notificationIDList is a LIST of ids here ([1]), and a dict keyed by id in other
    versions and in uptime-kuma-api's own docs. Assuming either one crashes on the
    other, and assuming the dict shape is what made a first attempt report all 19
    monitors unattached when they were already bound.
    """
    raw = monitor.get("notificationIDList") or []
    if isinstance(raw, dict):
        return {int(k) for k, v in raw.items() if v}
    return {int(i) for i in raw}


def build_kwargs(spec, cfg):
    """Turn one declared monitor into add_monitor/edit_monitor kwargs."""
    kw = {
        "type": TYPES[spec["type"]],
        "name": spec["name"],
        # A monitor may override the timing. A daily push monitor needs an interval
        # longer than a day, and no retries, so a pushed DOWN alerts at once.
        "interval": spec.get("interval", cfg["interval"]),
        "maxretries": spec.get("max_retries", cfg["max_retries"]),
        "retryInterval": spec.get("retry_interval", cfg["retry_interval"]),
    }
    for declared, kuma in FIELD_MAP.items():
        if declared in spec:
            kw[kuma] = spec[declared]
    # Only 2xx counts as UP unless a monitor says otherwise. This is what makes
    # a sealed Vault (503) record as DOWN rather than as a probe error.
    kw.setdefault("accepted_statuscodes", ["200-299"])
    if kw["type"] not in (MonitorType.HTTP, MonitorType.KEYWORD):
        kw.pop("accepted_statuscodes", None)
    return kw


def drifted(existing, wanted):
    """Fields where the live monitor disagrees with the declaration."""
    out = {}
    for key, want in wanted.items():
        if key in ("type", "name"):
            continue
        have = existing.get(key)
        if isinstance(want, MonitorType):
            want = want.value
        if key == "accepted_statuscodes":
            if sorted(have or []) != sorted(want or []):
                out[key] = (have, want)
        elif str(have or "") != str(want or ""):
            out[key] = (have, want)
    return out


def maintenance_kwargs(spec):
    """Turn one declared maintenance window into add_maintenance/edit_maintenance kwargs."""
    return {
        "title": spec["title"],
        "description": spec.get("description", ""),
        "strategy": MaintenanceStrategy.CRON,
        "active": True,
        "cron": spec["cron"],
        "durationMinutes": int(spec["duration_minutes"]),
        "timezoneOption": spec["timezone"],
    }


def reconcile_maintenances(api, specs, result):
    """Create or correct each declared window, then set its monitor list.

    Idempotent by title, like the monitors. A declared monitor name that matches no
    monitor fails the run: the window would otherwise skip that guest, and the guest
    would page every night with nothing pointing at why.
    """
    if not specs:
        return
    monitor_ids = {m["name"]: m["id"] for m in api.get_monitors()}
    by_title = {m["title"]: m for m in api.get_maintenances()}
    for spec in specs:
        title = spec["title"]
        missing = [n for n in spec["monitors"] if n not in monitor_ids]
        if missing or not spec["monitors"]:
            result["failed"].append({
                "name": f"maintenance:{title}",
                "error": (f"no monitor named {', '.join(missing)}" if missing
                          else "declares no monitors"),
            })
            continue
        kw = maintenance_kwargs(spec)
        try:
            if title not in by_title:
                mid = api.add_maintenance(**kw)["maintenanceID"]
                result["maintenances_created"].append(title)
            else:
                mid = by_title[title]["id"]
                live = by_title[title]
                delta = [k for k, want in kw.items()
                         if str(getattr(live.get(k), "value", live.get(k)))
                         != str(getattr(want, "value", want))]
                if delta:
                    api.edit_maintenance(mid, **kw)
                    result["maintenances_updated"].append({"name": title, "changed": delta})
            wanted = {monitor_ids[n] for n in spec["monitors"]}
            have = {m["id"] for m in api.get_monitor_maintenance(mid)}
            if have != wanted:
                api.add_monitor_maintenance(mid, [{"id": i} for i in sorted(wanted)])
                result["maintenances_updated"].append({"name": title, "changed": ["monitors"]})
            # Say what was examined, so an empty window cannot pass as a quiet one.
            result["maintenance_monitors"][title] = len(wanted)
        except (UptimeKumaException, Exception) as exc:  # noqa: BLE001
            result["failed"].append({"name": f"maintenance:{title}", "error": str(exc)})


def retire_monitors(api, declared_specs, retired, by_name, result):
    """Delete each monitor named in `retired` (PET-590).

    The reconcile loop only adds and edits, so a monitor for a decommissioned host stays and
    goes permanently red. A name that is also declared is refused: that is a config mistake,
    not a retirement. A name Kuma does not have is skipped, which makes a rerun a no-op.
    """
    declared = {spec["name"] for spec in declared_specs}
    for name in retired:
        if name in declared:
            result["failed"].append({"name": name, "error": "listed as retired and declared"})
            continue
        if name not in by_name:
            continue
        try:
            api.delete_monitor(by_name[name]["id"])
            result["retired"].append(name)
        except (UptimeKumaException, Exception) as exc:  # noqa: BLE001
            # A delete can time out after Kuma has done it, with an empty error (PET-1373).
            # Read the list again: only a monitor that is still there is a failure.
            if delete_happened(api, by_name[name]["id"]):
                result["retired"].append(name)
            else:
                result["failed"].append({"name": name, "error": str(exc) or type(exc).__name__})


def delete_happened(api, monitor_id):
    """True only when Kuma answers a fresh read of `monitor_id` with a refusal.

    A timeout or a lost connection proves nothing, and neither does a lost login.
    """
    try:
        api.get_monitor(monitor_id)
    except UptimeKumaException as exc:
        return "logged in" not in str(exc).lower()
    except Exception:  # noqa: BLE001
        return False
    return False


def rename_monitors(api, specs, by_name, cfg, result):
    """Rename each monitor whose spec carries `renamed_from`, keeping its heartbeat history.

    Monitors are keyed by name, so a plain rename would create a new monitor, and retiring the
    old name would delete the history the PET-300 study reads. When the declared name is absent
    and the old one exists, edit the old monitor in place and re-key `by_name`, so the monitor
    loop, retirement and maintenance windows see the new name. When both names exist, report a
    failure and change nothing. When only the new name exists, the rename already happened.
    """
    for spec in specs:
        old, new = spec.get("renamed_from"), spec["name"]
        if not old:
            continue
        if new in by_name and old in by_name:
            result["failed"].append({"name": new, "error": f"both {old} and {new} exist; rename refused"})
            continue
        if new in by_name or old not in by_name:
            continue
        try:
            api.edit_monitor(by_name[old]["id"], **build_kwargs(spec, cfg))
            by_name[new] = by_name.pop(old)
            by_name[new]["name"] = new
            result["renamed"].append({"from": old, "to": new})
        except (UptimeKumaException, Exception) as exc:  # noqa: BLE001
            result["failed"].append({"name": new, "error": str(exc)})


def main():
    cfg = json.load(open(sys.argv[1]))
    result = {
        "created": [], "updated": [], "unchanged": [],
        "failed": [], "warnings": [], "retired": [], "renamed": [],
        "notifications_created": [], "notifications_updated": [],
        "notifications_attached": [],
        "maintenances_created": [], "maintenances_updated": [],
        "maintenance_monitors": {},
    }
    api = UptimeKumaApi(cfg["url"], timeout=60)
    try:
        # --- first run: create the admin account ---------------------------
        if api.need_setup():
            api.setup(cfg["admin_user"], cfg["admin_password"])
            result["setup_performed"] = True
            time.sleep(2)
        else:
            result["setup_performed"] = False

        api.login(cfg["admin_user"], cfg["admin_password"])

        # --- retention -----------------------------------------------------
        # Beats older than this are pruned. The study needs >=30 days of raw
        # history to build a baseline, so this failing is worth reporting
        # rather than swallowing.
        try:
            api.set_settings(
                password=cfg["admin_password"],
                keepDataPeriodDays=cfg["retention_days"],
            )
            result["retention_days"] = cfg["retention_days"]
        except Exception as exc:  # noqa: BLE001
            result["warnings"].append(f"set_settings failed: {exc}")

        # --- notifications -------------------------------------------------
        # ⚠ A MONITOR WITH NO NOTIFICATION IS A LOG, NOT AN ALERT. Kuma recorded
        # 1724 consecutive DOWN heartbeats across a nine-hour Vault outage on
        # 2026-09-09 and reached nobody, because 19 monitors had zero channels
        # attached (PET-374). Detection was never the weak part.
        #
        # isDefault + applyExisting is the whole point: it attaches to every
        # monitor that exists now AND every one added later, so a new monitor
        # cannot be born silent. Per-monitor wiring is what rots.
        by_notif = {n["name"]: n for n in api.get_notifications()}
        for spec in cfg.get("notifications", []):
            name = spec["name"]
            ntype = spec["type"]
            if not hasattr(NotificationType, ntype.upper()):
                result["failed"].append(
                    {"name": name, "error": f"unknown notification type {ntype!r}"}
                )
                continue
            # Provider fields (discordWebhookUrl, ntfyserverurl, …) come through
            # verbatim. Kuma names them inconsistently and the declaration is the
            # place that knows which; this only strips its own control keys.
            fields = {k: v for k, v in spec.items() if k not in ("name", "type", "monitors")}
            # A channel with a "monitors" list is scoped: it attaches to those monitors only, so
            # it must not become the default or apply itself to the rest.
            everywhere = "monitors" not in spec
            missing = [k for k, v in fields.items() if v in (None, "")]
            if missing:
                # Fail rather than warn. A channel declared without its secret is
                # exactly the silent-success shape this whole item exists to end.
                result["failed"].append(
                    {"name": name, "error": f"declared but empty: {', '.join(missing)}"}
                )
                continue
            try:
                if name not in by_notif:
                    api.add_notification(
                        name=name,
                        type=getattr(NotificationType, ntype.upper()),
                        isDefault=everywhere,
                        applyExisting=everywhere,
                        **fields,
                    )
                    result["notifications_created"].append(name)
                else:
                    api.edit_notification(
                        by_notif[name]["id"],
                        name=name,
                        type=getattr(NotificationType, ntype.upper()),
                        isDefault=everywhere,
                        applyExisting=everywhere,
                        **fields,
                    )
                    result["notifications_updated"].append(name)
            except (UptimeKumaException, Exception) as exc:  # noqa: BLE001
                result["failed"].append({"name": name, "error": str(exc)})

        # --- monitors ------------------------------------------------------
        by_name = {m["name"]: m for m in api.get_monitors()}
        rename_monitors(api, cfg["monitors"], by_name, cfg, result)
        for spec in cfg["monitors"]:
            name = spec["name"]
            kw = build_kwargs(spec, cfg)
            try:
                if name not in by_name:
                    # ⚠ uptime-kuma-api 1.2.1's add_monitor takes no pushToken argument
                    # and gives a push monitor a random one. edit_monitor passes any
                    # field through, so create first, then set the declared token.
                    token = kw.pop("pushToken", None)
                    added = api.add_monitor(**kw)
                    if token:
                        api.edit_monitor(added["monitorID"], pushToken=token)
                    result["created"].append(name)
                else:
                    delta = drifted(by_name[name], kw)
                    if delta:
                        api.edit_monitor(by_name[name]["id"], **kw)
                        result["updated"].append({"name": name, "changed": list(delta)})
                    else:
                        result["unchanged"].append(name)
            except (UptimeKumaException, Exception) as exc:  # noqa: BLE001
                result["failed"].append({"name": name, "error": str(exc)})

        # --- retired monitors (PET-590) -------------------------------------
        retire_monitors(api, cfg["monitors"], cfg.get("retired_monitors", []), by_name, result)

        # --- maintenance windows (PET-635) ----------------------------------
        # After the monitors, so a window can name a monitor this run created.
        reconcile_maintenances(api, cfg.get("maintenances", []), result)

        # --- status page: current state as JSON ----------------------------
        slug = cfg["status_page_slug"]
        try:
            existing_slugs = [p["slug"] for p in api.get_status_pages()]
            if slug not in existing_slugs:
                api.add_status_page(slug, cfg["status_page_title"])
            # The library's cached list can still hold a monitor this run deleted (PET-1373).
            monitors = [m for m in api.get_monitors() if m["name"] not in result["retired"]]
            api.save_status_page(
                slug,
                title=cfg["status_page_title"],
                description="Machine-readable state for the fault-injection study.",
                publicGroupList=[{
                    "name": "All monitors",
                    "weight": 1,
                    "monitorList": [{"id": m["id"]} for m in monitors],
                }],
            )
            result["status_page"] = slug
            result["status_page_monitors"] = len(monitors)
        except Exception as exc:  # noqa: BLE001
            result["warnings"].append(f"status page failed: {exc}")

        # --- API key for /metrics -----------------------------------------
        # A dedicated key means Prometheus scraping never needs the admin
        # password, and the key can be revoked without a password change.
        try:
            names = [k["name"] for k in api.get_api_keys()]
            if cfg["api_key_name"] not in names:
                key = api.add_api_key(name=cfg["api_key_name"], expires=None, active=True)
                result["api_key"] = key.get("key")
                result["api_key_created"] = True
            else:
                result["api_key_created"] = False
                result["warnings"].append(
                    f"API key '{cfg['api_key_name']}' already exists; "
                    "its secret is only shown at creation."
                )
        except Exception as exc:  # noqa: BLE001
            result["warnings"].append(f"api key failed: {exc}")

        # ⚠ ATTACH EXPLICITLY. applyExisting=True on add_notification does NOT attach to
        # monitors that already exist — verified 2026-09-09, when it created the channel
        # and left all 19 monitors with notificationIDList empty. Setting it per monitor
        # is the only thing that actually binds them, so do that and let the check below
        # confirm it rather than trusting either mechanism.
        if cfg.get("notifications"):
            ids = {n["name"]: n["id"] for n in api.get_notifications()}
            monitors = api.get_monitors()
            names = {m["name"] for m in monitors}
            for spec in cfg["notifications"]:
                unknown = sorted(set(spec.get("monitors", [])) - names)
                if unknown:
                    result["failed"].append(
                        {"name": spec["name"], "error": f"scoped to unknown monitors: {', '.join(unknown)}"}
                    )
            for mon in monitors:
                wanted = {
                    ids[spec["name"]] for spec in cfg["notifications"]
                    if spec["name"] in ids and ("monitors" not in spec or mon["name"] in spec["monitors"])
                }
                current = notif_ids(mon)
                if wanted <= current:
                    continue
                try:
                    api.edit_monitor(mon["id"], notificationIDList=sorted(current | wanted))
                    result["notifications_attached"].append(mon["name"])
                except (UptimeKumaException, Exception) as exc:  # noqa: BLE001
                    result["failed"].append(
                        {"name": f"attach:{mon['name']}", "error": str(exc)}
                    )

        # ⚠ PROVE THE ATTACHMENT, DO NOT ASSUME applyExisting WORKED. The whole
        # point of PET-374 is that a monitor which notifies nobody looks exactly
        # like one that does. Count the silent ones and fail on them, so this
        # cannot regress quietly the way it arrived.
        finals = api.get_monitors()
        result["monitor_total"] = len(finals)
        if cfg.get("notifications"):
            silent = [m["name"] for m in finals if not notif_ids(m)]
            result["monitors_without_notification"] = silent
            if silent:
                result["failed"].append({
                    "name": "notification-attachment",
                    "error": (
                        f"{len(silent)} of {len(finals)} monitors have no notification "
                        f"attached: {', '.join(sorted(silent))}"
                    ),
                })
    finally:
        try:
            api.disconnect()
        except Exception:  # noqa: BLE001
            pass

    print(json.dumps(result, indent=2))
    return 1 if result["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
