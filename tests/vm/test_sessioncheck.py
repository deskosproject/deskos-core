import base64
import contextlib
import copy
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.request

import sessioncheck as sc

PLAN = {
    "workstation": {"name": "ws"},
    "artifact": {
        "dconf": {"name": "distro", "defaults": [
            {"key": "/org/gnome/shell/enabled-extensions", "type": "as",
             "value": "['background-logo@fedorahosted.org', 'dash-to-dock@micxgx.gmail.com']"},
            {"key": "/org/gnome/shell/favorite-apps", "type": "as",
             "value": "['firefox.desktop', 'org.gnome.Calculator.desktop']"},
            {"key": "/org/gnome/desktop/background/picture-uri", "type": "s",
             "value": "'file:///usr/share/deskos/backgrounds/a.svg'"},
            {"key": "/org/gnome/desktop/session/idle-delay", "type": "u", "value": "uint32 600"},
            {"key": "/org/gnome/desktop/screensaver/lock-enabled", "type": "b", "value": "true"},
            {"key": "/org/gnome/software/download-updates", "type": "b", "value": "false"},
        ], "locks": [{"key": "/org/gnome/shell/favorite-apps", "setting": "shell.favorites"}]},
        "enabledExtensions": ["dash-to-dock@micxgx.gmail.com"],
        "binaries": [
            {"artifact": "deskos", "version": "0.12.0", "destination": "/usr/bin/deskos",
             "sha256": "aa" * 32, "archive": "none", "mode": "0755"},
        ],
        "gsettingsVendorDefaults": [
            {"schema": "org.gnome.desktop.background", "key": "picture-uri", "type": "s",
             "value": "'file:///usr/share/deskos/backgrounds/a.svg'", "setting": "appearance.wallpaper"},
            {"schema": "org.gnome.desktop.background", "key": "picture-uri-dark", "type": "s",
             "value": "'file:///usr/share/deskos/backgrounds/a-dark.svg'", "setting": "appearance.wallpaper"},
        ],
    },
}


def reported(plan):
    """What the guest reports when every default matches the plan, by index.

    Every declared default is read twice. For a dconf default the reads are the
    session's effective value (`dconf_<i>`) and the image's own database
    (`dconfdb_<i>`); for a GSettings vendor default they are the session's value
    (`vendor_<i>`) and the compiled schema default (`vendordb_<i>`). All of them are
    the plan's here.
    """
    out = {}
    for i, d in enumerate(sc.plan_defaults(plan)):
        if (d.get("key") or "").startswith("/org/gnome/login-screen/"):
            out[f"greeter_{i}"] = d["value"]
            continue
        out[f"dconf_{i}"] = out[f"dconfdb_{i}"] = d["value"]
    for i, d in enumerate(sc.plan_vendor_defaults(plan)):
        out[f"vendor_{i}"] = out[f"vendordb_{i}"] = d["value"]
    for i, _ in enumerate(plan.get("artifact", {}).get("enabledExtensions") or []):
        out[f"extension_{i}"] = "Yes/ACTIVE"
    for i, b in enumerate(sc.plan_binaries(plan)):
        out[f"binary_{i}"] = b["sha256"]
        out[f"binary_mode_{i}"] = b["mode"]
    for i, lock in enumerate(sc.plan_locks(plan)):
        value = sc.dconf_value(plan, lock["key"])
        out[f"lock_{i}"] = "locked"
        out[f"lock_before_{i}"] = value
        out[f"lock_after_{i}"] = value
    return out


GOOD = {
    "session_type": "wayland", "disable_user_extensions": "false",
    "favorite_apps": "['firefox.desktop', 'org.gnome.Calculator.desktop']",
    "picture_uri": "'file:///usr/share/deskos/backgrounds/a.svg'",
    "screen_locked": "true",
    "flatpak_apps": "org.mozilla.firefox",
    "favorite_entry_0": "firefox.desktop:present",
    "favorite_entry_1": "org.gnome.Calculator.desktop:present",
    "favorite_exec_0": "firefox.desktop:present",
    "favorite_exec_1": "org.gnome.Calculator.desktop:present",
    "firefox_present": "yes",
    "firefox_headless_exit": "0", "firefox_screenshot": "yes",
    "browser_fetch": "ok", "browser_content": "ok", "browser_screenshot": "yes",
    "browser_firefox_requests": "2",
    "default_routes": "0",
    "e2e_apps": "3",
    "e2e_app_names": "gnome-shell,org.gnome.Nautilus,org.gnome.Settings",
    "e2e_launch_entry": "/usr/share/applications/org.gnome.Calculator.desktop",
    "e2e_launch_ok": "yes", "e2e_launch_app": "gnome-calculator",
    "e2e_launch_frames": "Calculator", "e2e_launch_closed": "yes",
    "e2e_settings_ok": "yes", "e2e_settings_app": "org.gnome.Settings",
    "e2e_settings_panel": "About", "e2e_settings_marker": "GNOME Version",
    "e2e_close_ok": "yes", "e2e_close_app": "org.gnome.Nautilus",
    "deskos_report_exit": "0", "deskos_report_workstation": "ws",
    "deskos_check_exit": "0",
    "system_failed_units": "", "user_failed_units": "",
    **reported(PLAN),
}


def default_check(values, key, plan=PLAN):
    name = sc.DEFAULT_CHECK_PREFIX + key
    return next(c for c in sc.evaluate(values, plan) if c["check"] == name)


def vendor_check(values, schema, key, plan=PLAN):
    name = sc.VENDOR_CHECK_PREFIX + schema + " " + key
    return next(c for c in sc.evaluate(values, plan) if c["check"] == name)


class TmpfilesTest(unittest.TestCase):
    def test_escape(self):
        self.assertEqual(sc.tmpfiles_arg("a\\b%c\nd"), "a\\\\b%%c\\nd")

    def test_oversized_argument_is_refused_loudly(self):
        # systemd drops a tmpfiles argument over PATH_MAX-1 in silence; refusing
        # it here turns that silence into a local failure.
        with self.assertRaises(ValueError):
            sc.tmpfiles_arg("x" * (sc.TMPFILES_ARG_MAX + 1))
        self.assertEqual(len(sc.tmpfiles_arg("x" * sc.TMPFILES_ARG_MAX)), sc.TMPFILES_ARG_MAX)

    def test_the_cap_is_on_the_resolved_content_not_the_escaped_form(self):
        # systemd expands specifiers after unescaping, and the PATH_MAX-1 cap is
        # on the result, so escaping that only lengthens the text does not count
        # against it: 4095 B of "%" is 8190 B escaped and is still written.
        self.assertEqual(len(sc.tmpfiles_arg("%" * sc.TMPFILES_ARG_MAX)), 2 * sc.TMPFILES_ARG_MAX)
        with self.assertRaises(ValueError):
            sc.tmpfiles_arg("%" * (sc.TMPFILES_ARG_MAX + 1))

    def test_the_cap_counts_bytes_not_characters(self):
        # The cap is on the resolved content in bytes: "é" is two bytes in UTF-8,
        # so 2047 of them (4094 B) pass and 2048 (4096 B) do not.
        self.assertEqual(sc.tmpfiles_arg("é" * 2047), "é" * 2047)
        with self.assertRaises(ValueError):
            sc.tmpfiles_arg("é" * 2048)

    def test_session_credentials(self):
        c = sc.credentials("session")
        self.assertIn("u deskos-qa 1500", c["sysusers.extra"])
        lines = c["tmpfiles.extra"].splitlines()
        self.assertTrue(all("\n" not in l for l in lines))
        self.assertTrue(any(l.startswith("f+ /etc/gdm/custom.conf ") and "AutomaticLogin=deskos-qa" in l for l in lines))
        # GDM's config path is the distribution's: /etc/gdm3 on Debian and Ubuntu.
        self.assertTrue(any(l.startswith("f+ /etc/gdm3/custom.conf ") and "AutomaticLogin=deskos-qa" in l for l in lines))
        unit = c["systemd.extra-unit.deskos-qa-report.service"]
        self.assertIn("ConditionPathExists=!/etc/initrd-release", unit)
        # The harness reads the serial port. A report script that does not run -- a syntax
        # error, a file that is not there -- has to say so there, or the run waits out the
        # boot timeout and reports a marker that never arrived (#36).
        self.assertIn("StandardOutput=journal+console", unit)
        self.assertIn("StandardError=journal+console", unit)
        self.assertIn("Wants=deskos-qa-report.service", c["systemd.unit-dropin.graphical.target"])

    def test_the_lock_probe_reports_both_states(self):
        script = sc.e2e_lock()
        self.assertIn('call("Lock")', script)
        self.assertIn('call("GetActive")', script)
        # The session user cannot write the console; the trigger is its only
        # output to the root side.
        self.assertIn(sc.LOCK_TRIGGER_PATH, script)
        self.assertIn("e2e_lock_ok=yes", script)
        self.assertIn("e2e_lock_ok=no", script)

    def test_the_lock_signal_prints_the_marker_on_the_serial_port(self):
        script = sc.lock_signal()
        self.assertIn(sc.LOCK_TRIGGER_PATH, script)
        self.assertIn("echo DESKOS_QA_LOCKED > /dev/ttyS0", script)

    def test_session_credentials_set_the_lock_password_before_gdm(self):
        # The host types this password through the hypervisor; the test user
        # comes from sysusers, which sets none.
        c = sc.credentials("session")
        unit = c["systemd.extra-unit.deskos-qa-password.service"]
        self.assertIn("Before=gdm.service", unit)
        self.assertIn(f'usermod -p "$(openssl passwd -6 {sc.LOCK_PASSWORD})" deskos-qa', unit)
        self.assertIn("deskos-qa-password.service", c["systemd.unit-dropin.graphical.target"])
        self.assertIn(sc.LOCK_SIGNAL_PATH, c["tmpfiles.extra"])
        signal = c["systemd.extra-unit.deskos-qa-lock-signal.service"]
        self.assertIn(f"ExecStart=/bin/bash {sc.LOCK_SIGNAL_PATH}", signal)
        self.assertIn("deskos-qa-lock-signal.service", c["systemd.unit-dropin.graphical.target"])

    def test_a_directory_login_has_no_lock_password(self):
        # The lock probe is skipped for directory users, so their image carries
        # neither the probe nor a password it does not use.
        c = sc.credentials("session", gdm_user="labuser")
        self.assertNotIn("systemd.extra-unit.deskos-qa-password.service", c)
        self.assertNotIn(sc.LOCK_PROBE_PATH, c["tmpfiles.extra"])
        self.assertNotIn("deskos-qa-password.service", c["systemd.unit-dropin.graphical.target"])
        self.assertNotIn(sc.LOCK_SIGNAL_PATH, c["tmpfiles.extra"])
        self.assertNotIn("deskos-qa-lock-signal.service", c["systemd.unit-dropin.graphical.target"])

    def test_an_interactive_login_turns_the_user_list_into_a_prompt(self):
        # The greeter must ask for a name, not show the local test user, and
        # the database has to be compiled before GDM reads it.
        c = sc.credentials("session", gdm_user="qa", gdm_login=True)
        lines = c["tmpfiles.extra"]
        self.assertIn(sc.GDM_DCONF_PATH, lines)
        self.assertIn(sc.GDM_CONFIG_PATH, lines)
        self.assertIn(sc.GDM_READY_PATH, lines)
        self.assertNotIn("AutomaticLogin=", lines)
        self.assertIn("AutomaticLoginEnable=False", lines)
        self.assertIn("disable-user-list=true", lines)
        config = c["systemd.extra-unit.deskos-qa-gdm-config.service"]
        self.assertIn("Before=gdm.service", config)
        self.assertIn(f"ExecStart=/bin/bash {sc.GDM_CONFIG_PATH}", config)
        ready = c["systemd.extra-unit.deskos-qa-gdm-ready.service"]
        self.assertIn("After=gdm.service", ready)
        self.assertIn(f"ExecStart=/bin/bash {sc.GDM_READY_PATH}", ready)
        self.assertIn("deskos-qa-gdm-ready.service", c["systemd.unit-dropin.graphical.target"])

    def test_the_greeter_script_announces_the_ready_marker(self):
        self.assertIn(sc.GDM_READY_MARKER, sc.gdm_ready())
        self.assertIn("/dev/ttyS0", sc.gdm_ready())
        self.assertIn("disable-user-list=true", sc.gdm_dconf())
        self.assertIn("dconf update", sc.gdm_config())

    def test_an_autologin_keeps_the_automatic_login(self):
        c = sc.credentials("session", gdm_user="qa")
        self.assertIn("AutomaticLogin=qa", c["tmpfiles.extra"])
        self.assertNotIn(sc.GDM_DCONF_PATH, c["tmpfiles.extra"])

    def test_journal_credentials_add_no_lock_password(self):
        c = sc.credentials("journal")
        self.assertNotIn("systemd.extra-unit.deskos-qa-password.service", c)

    def test_journal_credentials_add_no_user(self):
        c = sc.credentials("journal")
        self.assertNotIn("sysusers.extra", c)
        self.assertIn("systemd.unit-dropin.multi-user.target", c)
        self.assertNotIn("custom.conf", c["tmpfiles.extra"])

    def test_session_credentials_install_the_plan_defaults(self):
        # The plan's keys travel as files of their own (the tmpfiles argument cap
        # is on one file's content), and a second profile names only the image's
        # own database so its value is read apart from the session's.
        keys = [d["key"] for d in sc.plan_defaults(PLAN)]
        vendor = [[d["schema"], d["key"]] for d in sc.plan_vendor_defaults(PLAN)]
        locks = [l["key"] for l in sc.plan_locks(PLAN)]
        c = sc.credentials("session", dconf_keys=keys, dconf_db="distro", vendor_keys=vendor, locks=locks)
        lines = c["tmpfiles.extra"].splitlines()
        keyfile = next(l for l in lines if l.startswith(f"f {sc.DCONF_KEYS_PATH} "))
        self.assertEqual(keyfile.split(" - ", 1)[1].replace("\\n", "\n"), "".join(k + "\n" for k in keys))
        vendorfile = next(l for l in lines if l.startswith(f"f {sc.VENDOR_KEYS_PATH} "))
        self.assertEqual(vendorfile.split(" - ", 1)[1].replace("\\n", "\n").replace("\\t", "\t"),
                         "".join(s + "\t" + k + "\n" for s, k in vendor))
        profile = next(l for l in lines if l.startswith(f"f {sc.DCONF_PROFILE_PATH} "))
        self.assertTrue(profile.endswith("system-db:distro\\n"))
        # The reads live in their own file, sourced by the script, and neither
        # carries a key literal.
        script = next(l for l in lines if l.startswith(f"f {sc.QA_SCRIPT_PATH} ")).replace("\\n", "\n")
        reads = next(l for l in lines if l.startswith(f"f {sc.QA_READS_PATH} ")).replace("\\n", "\n")
        for k in keys:
            self.assertNotIn(k, script)
            self.assertNotIn(k, reads)
        # A vendor key a named check does not read is in no script literal either.
        self.assertNotIn("picture-uri-dark", reads)
        self.assertIn(f". {sc.QA_READS_PATH}", script)
        self.assertIn(f"mapfile -t dconf_keys < {sc.DCONF_KEYS_PATH}", reads)
        self.assertIn(f"mapfile -t vendor_keys < {sc.VENDOR_KEYS_PATH}", reads)
        self.assertIn("GSETTINGS_BACKEND=memory gsettings get", reads)

    def test_journal_credentials_ignore_the_plan_defaults(self):
        c = sc.credentials("journal", dconf_keys=[d["key"] for d in sc.plan_defaults(PLAN)], dconf_db="distro",
                           vendor_keys=[[d["schema"], d["key"]] for d in sc.plan_vendor_defaults(PLAN)])
        self.assertNotIn(sc.DCONF_KEYS_PATH, c["tmpfiles.extra"])
        self.assertNotIn(sc.VENDOR_KEYS_PATH, c["tmpfiles.extra"])
        self.assertNotIn(sc.DCONF_PROFILE_PATH, c["tmpfiles.extra"])
        self.assertNotIn("dconf read", c["tmpfiles.extra"])

    def test_extension_reads_keeps_the_last_state_line(self):
        # `gnome-extensions info` can print more than one State line; the host
        # parser needs the last one, and must not turn it into a newline.
        with tempfile.TemporaryDirectory() as d:
            enabled = os.path.join(d, "enabled.keys")
            with open(enabled, "w") as f:
                f.write("a@b\n")
            exe = os.path.join(d, "gnome-extensions")
            with open(exe, "w") as f:
                f.write("#!/bin/sh\nprintf 'Enabled: Yes\\nState: ACTIVE\\nState: ERROR\\n'\n")
            os.chmod(exe, 0o755)
            env = dict(os.environ)
            env["PATH"] = d + os.pathsep + env.get("PATH", "")
            script = sc.extension_reads().replace(sc.ENABLED_EXTENSIONS_PATH, enabled)
            result = subprocess.run(
                ["bash", "-c", script], text=True, capture_output=True, check=True, env=env
            )
            self.assertEqual(result.stdout.strip(), "extension_0=Yes/ERROR")

    def test_session_credentials_install_the_enabled_extensions(self):
        # The extensions the plan enabled travel as a file of their own, and the guest
        # asks GNOME about each one.
        exts = ["a@b", "c@d"]
        c = sc.credentials("session", enabled_extensions=exts)
        lines = c["tmpfiles.extra"].splitlines()
        keyfile = next(l for l in lines if l.startswith(f"f {sc.ENABLED_EXTENSIONS_PATH} "))
        self.assertEqual(keyfile.split(" - ", 1)[1].replace("\\n", "\n"), "a@b\nc@d\n")
        reads = next(l for l in lines if l.startswith(f"f {sc.QA_READS_PATH} ")).replace("\\n", "\n")
        self.assertIn(f"mapfile -t enabled_extensions < {sc.ENABLED_EXTENSIONS_PATH}", reads)
        self.assertIn('gnome-extensions info "$u"', reads)

    def test_journal_credentials_ignore_the_enabled_extensions(self):
        c = sc.credentials("journal", enabled_extensions=["a@b"])
        self.assertNotIn(sc.ENABLED_EXTENSIONS_PATH, c["tmpfiles.extra"])

    def test_session_credentials_install_the_binary_destinations(self):
        # The destinations the plan installs travel as a file of their own; the guest
        # hashes what it finds, and the host compares with the plan's checksum.
        c = sc.credentials("session", binaries=["/usr/bin/deskos"])
        lines = c["tmpfiles.extra"].splitlines()
        keyfile = next(l for l in lines if l.startswith(f"f {sc.BINARY_PATHS_PATH} "))
        self.assertEqual(keyfile.split(" - ", 1)[1].replace("\\n", "\n"), "/usr/bin/deskos\n")
        reads = next(l for l in lines if l.startswith(f"f {sc.QA_READS_PATH} ")).replace("\\n", "\n")
        self.assertIn(f"mapfile -t plan_binaries < {sc.BINARY_PATHS_PATH}", reads)
        self.assertIn("sha256sum", reads)

    def test_journal_credentials_ignore_the_binaries(self):
        c = sc.credentials("journal", binaries=["/usr/bin/deskos"])
        self.assertNotIn(sc.BINARY_PATHS_PATH, c["tmpfiles.extra"])

    def test_a_session_without_defaults_reads_none(self):
        c = sc.credentials("session")
        self.assertNotIn(sc.DCONF_KEYS_PATH, c["tmpfiles.extra"])
        self.assertNotIn(sc.VENDOR_KEYS_PATH, c["tmpfiles.extra"])
        self.assertNotIn(sc.DCONF_PROFILE_PATH, c["tmpfiles.extra"])

    def test_session_credentials_carry_the_browser_url(self):
        c = sc.credentials("session", browser_url="http://10.0.2.2:8080/")
        browser = next(l for l in c["tmpfiles.extra"].splitlines()
                       if l.startswith(f"f {sc.QA_BROWSER_PATH} ")).replace("\\n", "\n")
        self.assertIn("url=http://10.0.2.2:8080/", browser)
        self.assertIn("curl -fsS", browser)
        self.assertIn("--screenshot", browser)
        # The probe is a file of its own and calls the browser probe: together
        # they do not fit one tmpfiles.d argument.
        self.assertIn(sc.QA_BROWSER_PATH, sc.session_probe())
        self.assertNotIn("--screenshot", sc.session_probe())

    def test_the_probe_files_fit_one_tmpfiles_argument(self):
        self.assertLess(len(sc.session_probe().encode()), sc.TMPFILES_ARG_MAX)
        self.assertLess(len(sc.session_browser_probe("http://10.0.2.2:8080/").encode()),
                        sc.TMPFILES_ARG_MAX)
        self.assertLess(len(sc.REPORT_SESSION.encode()), sc.TMPFILES_ARG_MAX)

    def _run_flatpak_wait(self, offline=False, active=2):
        lines = sc.session_probe().splitlines()
        start = next(i for i, l in enumerate(lines) if "OFFLINE" in l)
        end = next(i for i, l in enumerate(lines) if l.startswith('echo "flatpak_apps='))
        fragment = "\n".join(lines[start:end + 1])
        with tempfile.TemporaryDirectory() as d:
            calls = os.path.join(d, "calls")
            count = os.path.join(d, "count")
            with open(count, "w") as f:
                f.write("0")
            fake = {
                "systemctl": (
                    "#!/bin/bash\n"
                    f"n=$(cat {count}); n=$((n+1)); echo $n > {count}\n"
                    f"echo systemctl >> {calls}\n"
                    f"if [ $n -le {active} ]; then echo active; else echo inactive; fi\n"
                ),
                "sleep": (
                    "#!/bin/bash\n"
                    f"echo sleep >> {calls}\n"
                ),
                "flatpak": (
                    "#!/bin/bash\n"
                    f"echo flatpak >> {calls}\n"
                    'echo org.example.App\n'
                ),
            }
            for name, body in fake.items():
                p = os.path.join(d, name)
                with open(p, "w") as f:
                    f.write(body)
                os.chmod(p, 0o755)
            env = dict(os.environ)
            env["PATH"] = d + os.pathsep + env.get("PATH", "")
            if offline:
                env["OFFLINE"] = "1"
            else:
                env.pop("OFFLINE", None)
            result = subprocess.run(
                ["bash", "-c", fragment], text=True, capture_output=True, env=env
            )
            with open(calls) as f:
                log = f.read().splitlines()
        return result, log

    def test_the_flatpak_wait_polls_online_and_skips_offline(self):
        result, log = self._run_flatpak_wait(offline=False, active=2)
        self.assertEqual(result.stderr, "")
        self.assertIn("flatpak_apps=org.example.App", result.stdout)
        self.assertEqual(log.count("sleep"), 2)
        self.assertEqual(log.count("systemctl"), 3)
        self.assertEqual(log.count("flatpak"), 1)

    def test_the_flatpak_wait_reads_the_list_without_polling_offline(self):
        result, log = self._run_flatpak_wait(offline=True, active=2)
        self.assertEqual(result.stderr, "")
        self.assertIn("flatpak_apps=org.example.App", result.stdout)
        self.assertEqual(log.count("sleep"), 0)
        self.assertEqual(log.count("systemctl"), 0)
        self.assertEqual(log.count("flatpak"), 1)

    def test_the_browser_fixture_serves_the_marker(self):
        server, url = sc.browser_fixture()
        # 10.0.2.2 is the guest's name for the host under QEMU's user network;
        # on the host itself the same server answers on loopback.
        try:
            with urllib.request.urlopen(url.replace("10.0.2.2", "127.0.0.1"), timeout=5) as response:
                body = response.read().decode()
        finally:
            server.shutdown()
            server.server_close()
        self.assertIn(sc.BROWSER_MARKER, body)

    def test_smbios_round_trip(self):
        args = sc.smbios_args({"tmpfiles.extra": "x y\n"})
        self.assertEqual(args[0], "-smbios")
        name, b64 = args[1].split("io.systemd.credential.binary:", 1)[1].split("=", 1)
        self.assertEqual((name, base64.b64decode(b64).decode()), ("tmpfiles.extra", "x y\n"))
        self.assertNotIn(",", b64)


class ParseEvaluateTest(unittest.TestCase):
    def test_parse_serial(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "serial.log")
            with open(p, "w") as f:
                f.write("noise\nDESKOS-QA-BEGIN\na_b=1\nfavorite_apps=['x']\nDESKOS-QA-JOURNAL-BEGIN\nkernel line\nDESKOS-QA-END\n")
            values, journal = sc.parse_serial(p)
        self.assertEqual(values, {"a_b": "1", "favorite_apps": "['x']"})
        self.assertEqual(journal, "kernel line")

    def test_all_pass(self):
        self.assertTrue(all(c["pass"] for c in sc.evaluate(GOOD, PLAN)))

    def test_an_enabled_extension_that_does_not_load_fails(self):
        # Membership in enabled-extensions is the declared default; the session decides
        # whether the extension really loads, and a decision that loads nothing is a
        # defect, not a silent no-op (docs/adr/0017).
        bad = dict(GOOD, disable_user_extensions="true", extension_0="No/INITIALIZED")
        failed = {c["check"] for c in sc.evaluate(bad, PLAN) if not c["pass"]}
        self.assertEqual(failed, {"user extensions allowed", "extension loads (dash-to-dock@micxgx.gmail.com)"})

    def test_a_favorite_entry_whose_command_is_missing_fails(self):
        # The id can be installed and its Exec still name a binary this image
        # does not ship; the entry alone does not open anything.
        bad = dict(GOOD, favorite_exec_0="firefox.desktop:missing")
        failed = {c["check"] for c in sc.evaluate(bad, PLAN) if not c["pass"]}
        self.assertEqual(failed, {"favorite command firefox.desktop"})

    def test_a_flatpak_favorite_command_is_delegated(self):
        values = dict(GOOD, favorite_exec_0="firefox.desktop:flatpak")
        c = next(c for c in sc.evaluate(values, PLAN) if c["check"] == "favorite command firefox.desktop")
        self.assertTrue(c["pass"])
        self.assertTrue(c["skipped"])
        self.assertIn("the Flatpak application", c["unread"])

    def test_a_browser_that_does_not_reach_the_page_fails(self):
        bad = dict(GOOD, browser_content="missing")
        failed = {c["check"] for c in sc.evaluate(bad, PLAN) if not c["pass"]}
        self.assertEqual(failed, {"Firefox fetches the harness page"})

    def test_a_screenshot_without_a_browser_request_fails(self):
        # The page was served and a screenshot exists, but no browser asked for
        # it: the file proves nothing about the network.
        bad = dict(GOOD, browser_firefox_requests="0")
        failed = {c["check"] for c in sc.evaluate(bad, PLAN) if not c["pass"]}
        self.assertEqual(failed, {"Firefox fetches the harness page"})

    def test_an_image_without_firefox_skips_the_browser_checks(self):
        values = dict(GOOD, firefox_present="no")
        names = {c["check"] for c in sc.evaluate(values, PLAN)}
        self.assertNotIn("Firefox runs headless", names)
        self.assertNotIn("Firefox fetches the harness page", names)

    def test_a_guest_that_does_not_say_whether_firefox_is_installed_fails(self):
        values = {k: v for k, v in GOOD.items() if k != "firefox_present"}
        failed = {c["check"] for c in sc.evaluate(values, PLAN) if not c["pass"]}
        self.assertIn("the guest says whether Firefox is installed", failed)

    def test_an_image_without_the_binding_fails_accessibility(self):
        # A missing pyatspi is a read that did not happen, not a pass: the
        # interactions that follow are built on this interface.
        bad = dict(GOOD, e2e_apps="0", e2e_app_names="", e2e_error="import:No module named 'pyatspi'")
        failed = {c["check"] for c in sc.evaluate(bad, PLAN) if not c["pass"]}
        self.assertEqual(failed, {"the session exposes its applications through AT-SPI"})

    def test_a_registry_that_returns_nothing_fails_accessibility(self):
        bad = dict(GOOD, e2e_apps="0", e2e_app_names="")
        c = next(c for c in sc.evaluate(bad, PLAN)
                 if c["check"] == "the session exposes its applications through AT-SPI")
        self.assertFalse(c["pass"])
        self.assertIn("e2e_app_names=", c["detail"])

    def test_the_accessibility_check_reports_what_it_saw(self):
        c = next(c for c in sc.evaluate(GOOD, PLAN)
                 if c["check"] == "the session exposes its applications through AT-SPI")
        self.assertTrue(c["pass"])
        self.assertIn("e2e_apps=3", c["detail"])
        self.assertIn("org.gnome.Settings", c["detail"])

    def test_an_application_that_does_not_open_fails(self):
        # The entry launched and no window appeared in the tree: for anyone who
        # uses the tree, the application did not open.
        bad = dict(GOOD, e2e_launch_ok="no", e2e_launch_app="",
                   e2e_launch_frames="", e2e_launch_exit="0")
        failed = {c["check"] for c in sc.evaluate(bad, PLAN) if not c["pass"]}
        self.assertEqual(failed, {"an application opens from its desktop entry"})

    def test_a_missing_desktop_entry_fails_the_launch(self):
        bad = dict(GOOD, e2e_launch_entry="missing", e2e_launch_ok="no",
                   e2e_launch_reason="no-desktop-entry", e2e_launch_app="",
                   e2e_launch_frames="")
        c = next(c for c in sc.evaluate(bad, PLAN)
                 if c["check"] == "an application opens from its desktop entry")
        self.assertFalse(c["pass"])
        self.assertIn("no-desktop-entry", c["detail"])

    def test_a_settings_panel_that_is_not_reached_fails(self):
        bad = dict(GOOD, e2e_settings_ok="no", e2e_settings_reason="no-marker")
        failed = {c["check"] for c in sc.evaluate(bad, PLAN) if not c["pass"]}
        self.assertEqual(failed, {"Settings opens and exposes a panel"})

    def test_a_window_that_does_not_close_fails(self):
        bad = dict(GOOD, e2e_close_ok="no", e2e_close_reason="no-close-button")
        failed = {c["check"] for c in sc.evaluate(bad, PLAN) if not c["pass"]}
        self.assertEqual(failed, {"a file manager window closes through the tree"})

    def test_a_session_that_does_not_unlock_fails(self):
        bad = dict(GOOD, e2e_lock_ok="no", e2e_lock_locked="yes")
        failed = {c["check"] for c in sc.evaluate(bad, PLAN) if not c["pass"]}
        self.assertEqual(failed, {"the session locks and unlocks"})

    def test_a_lock_that_did_not_happen_fails(self):
        bad = dict(GOOD, e2e_lock_ok="no", e2e_lock_locked="no")
        failed = {c["check"] for c in sc.evaluate(bad, PLAN) if not c["pass"]}
        self.assertEqual(failed, {"the session locks and unlocks"})

    def test_a_session_without_the_lock_probe_does_not_claim_it(self):
        names = {c["check"] for c in sc.evaluate(GOOD, PLAN)}
        self.assertNotIn("the session locks and unlocks", names)
        values = dict(GOOD, e2e_lock_ok="yes", e2e_lock_locked="yes")
        c = next(c for c in sc.evaluate(values, PLAN)
                 if c["check"] == "the session locks and unlocks")
        self.assertTrue(c["pass"])
        self.assertIn("e2e_lock_locked=yes", c["detail"])

    def test_a_session_that_did_not_report_the_launch_fails(self):
        values = {k: v for k, v in GOOD.items() if not k.startswith("e2e_launch_")}
        failed = {c["check"] for c in sc.evaluate(values, PLAN) if not c["pass"]}
        self.assertEqual(failed, {"an application opens from its desktop entry"})

    def test_the_launch_check_reports_what_it_saw(self):
        c = next(c for c in sc.evaluate(GOOD, PLAN)
                 if c["check"] == "an application opens from its desktop entry")
        self.assertTrue(c["pass"])
        self.assertIn("e2e_launch_app=gnome-calculator", c["detail"])
        self.assertIn("e2e_launch_frames=Calculator", c["detail"])

    def test_a_login_screen_default_is_read_from_the_greeter(self):
        # The greeter's database is not the session's, so the claim is one read from
        # the profile GDM uses; the fixture reports it as the plan declares it.
        plan = copy.deepcopy(PLAN)
        plan["artifact"]["dconf"]["defaults"].append(
            {"key": "/org/gnome/login-screen/disable-user-list", "type": "b", "value": "true"})
        name = sc.GREETER_CHECK_PREFIX + "/org/gnome/login-screen/disable-user-list"
        c = next(c for c in sc.evaluate(dict(GOOD, **reported(plan)), plan) if c["check"] == name)
        self.assertTrue(c["pass"])
        self.assertEqual(c["coverage"]["greeter"], "verified")
        self.assertNotIn("plan default /org/gnome/login-screen/disable-user-list",
                         {x["check"] for x in sc.evaluate(dict(GOOD, **reported(plan)), plan)})

    def test_a_greeter_default_that_differs_fails(self):
        plan = copy.deepcopy(PLAN)
        plan["artifact"]["dconf"]["defaults"].append(
            {"key": "/org/gnome/login-screen/disable-user-list", "type": "b", "value": "true"})
        i = len(sc.plan_defaults(plan)) - 1
        values = dict(GOOD, **reported(plan))
        values[f"greeter_{i}"] = "false"
        c = next(c for c in sc.evaluate(values, plan)
                 if c["check"] == sc.GREETER_CHECK_PREFIX + "/org/gnome/login-screen/disable-user-list")
        self.assertFalse(c["pass"])
        self.assertEqual(c["coverage"]["greeter"], "different")

    def test_a_greeter_default_that_cannot_be_read_is_unverified(self):
        # A read the guest did not make is not a pass and not a mismatch: the
        # summary counts it as unverified and names the check.
        plan = copy.deepcopy(PLAN)
        plan["artifact"]["dconf"]["defaults"].append(
            {"key": "/org/gnome/login-screen/banner-message-text", "type": "s", "value": "'Lab'"})
        i = len(sc.plan_defaults(plan)) - 1
        values = dict(GOOD, **reported(plan))
        del values[f"greeter_{i}"]
        checks = sc.evaluate(values, plan)
        c = next(c for c in checks if c["check"] == sc.GREETER_CHECK_PREFIX + "/org/gnome/login-screen/banner-message-text")
        self.assertFalse(c["pass"])
        self.assertEqual(c["coverage"]["greeter"], "missing")
        summary = sc.greeter_coverage(checks)
        self.assertEqual(summary["declared"], 1)
        self.assertEqual(summary["verified"], 0)
        self.assertEqual(len(summary["unverified"]), 1)

    def test_an_offline_boot_asserts_the_session_and_the_missing_route(self):
        # The browser page and the Flatpak store need the network this boot
        # lacks; the login and the absent route are what it claims.
        values = dict(GOOD, browser_content="missing", flatpak_apps="")
        checks = sc.evaluate(values, PLAN, offline=True)
        names = {c["check"] for c in checks}
        self.assertNotIn("Firefox fetches the harness page", names)
        self.assertIn("the offline boot had no default route", names)
        self.assertTrue(all(c["pass"] for c in checks))

    def test_an_offline_boot_that_kept_a_route_fails(self):
        bad = dict(GOOD, default_routes="1")
        failed = {c["check"] for c in sc.evaluate(bad, PLAN, offline=True) if not c["pass"]}
        self.assertEqual(failed, {"the offline boot had no default route"})

    def test_deskos_report_must_name_the_installed_workstation(self):
        bad = dict(GOOD, deskos_report_workstation="other")
        failed = {c["check"] for c in sc.evaluate(bad, PLAN) if not c["pass"]}
        self.assertEqual(failed, {"deskos report names the installed workstation"})

    def test_deskos_check_that_cannot_run_fails(self):
        bad = dict(GOOD, deskos_check_exit="2")
        failed = {c["check"] for c in sc.evaluate(bad, PLAN) if not c["pass"]}
        self.assertEqual(failed, {"deskos check runs on the booted image"})

    def test_a_login_logo_whose_file_is_missing_fails(self):
        plan = copy.deepcopy(PLAN)
        plan["artifact"]["dconf"]["defaults"].append(
            {"key": "/org/gnome/login-screen/logo", "type": "s",
             "value": "'/usr/share/deskos/branding/logo.svg'"})
        good = dict(GOOD, login_logo="/usr/share/deskos/branding/logo.svg",
                    login_logo_greeter="/usr/share/deskos/branding/logo.svg",
                    login_logo_file="present", **reported(plan))
        self.assertTrue(all(c["pass"] for c in sc.evaluate(good, plan)))
        bad = dict(good, login_logo_file="missing")
        failed = {c["check"] for c in sc.evaluate(bad, plan) if not c["pass"]}
        self.assertEqual(failed, {"login logo file exists"})

    def test_a_login_logo_the_greeter_cannot_read_fails(self):
        # Issue #246: the key was installed in the session's database, so the
        # session read it and the login screen did not.
        plan = copy.deepcopy(PLAN)
        plan["artifact"]["dconf"]["defaults"].append(
            {"key": "/org/gnome/login-screen/logo", "type": "s",
             "value": "'/usr/share/deskos/branding/logo.svg'"})
        good = dict(GOOD, login_logo="/usr/share/deskos/branding/logo.svg",
                    login_logo_greeter="", login_logo_file="present", **reported(plan))
        checks = {c["check"]: c for c in sc.evaluate(good, plan)}
        self.assertFalse(checks["the greeter reads the login logo"]["pass"])

    def test_deskos_check_that_cannot_run_fails(self):
        bad = dict(GOOD, deskos_check_exit="2")
        failed = {c["check"] for c in sc.evaluate(bad, PLAN) if not c["pass"]}
        self.assertEqual(failed, {"deskos check runs on the booted image"})

    def test_a_login_logo_whose_file_is_missing_fails(self):
        plan = copy.deepcopy(PLAN)
        plan["artifact"]["dconf"]["defaults"].append(
            {"key": "/org/gnome/login-screen/logo", "type": "s",
             "value": "'/usr/share/deskos/branding/logo.svg'"})
        good = dict(GOOD, login_logo="/usr/share/deskos/branding/logo.svg",
                    login_logo_greeter="/usr/share/deskos/branding/logo.svg",
                    login_logo_file="present", **reported(plan))
        self.assertTrue(all(c["pass"] for c in sc.evaluate(good, plan)))
        bad = dict(good, login_logo_file="missing")
        failed = {c["check"] for c in sc.evaluate(bad, plan) if not c["pass"]}
        self.assertEqual(failed, {"login logo file exists"})

    def test_a_login_logo_the_greeter_cannot_read_fails(self):
        # Issue #246: the key was installed in the session's database, so the
        # session read it and the login screen did not.
        plan = copy.deepcopy(PLAN)
        plan["artifact"]["dconf"]["defaults"].append(
            {"key": "/org/gnome/login-screen/logo", "type": "s",
             "value": "'/usr/share/deskos/branding/logo.svg'"})
        good = dict(GOOD, login_logo="/usr/share/deskos/branding/logo.svg",
                    login_logo_greeter="", login_logo_file="present", **reported(plan))
        checks = {c["check"]: c for c in sc.evaluate(good, plan)}
        self.assertFalse(checks["the greeter reads the login logo"]["pass"])

    def test_an_extension_that_is_not_installed_fails(self):
        bad = dict(GOOD, extension_0="missing")
        failed = {c["check"] for c in sc.evaluate(bad, PLAN) if not c["pass"]}
        self.assertEqual(failed, {"extension loads (dash-to-dock@micxgx.gmail.com)"})

    def test_missing_results_fail(self):
        self.assertFalse(all(c["pass"] for c in sc.evaluate({"session_results": "missing"}, PLAN)))


class PlanBinariesTest(unittest.TestCase):
    def binary_check(self, values, destination="/usr/bin/deskos", plan=None):
        if plan is None:
            plan = PLAN
        name = sc.BINARY_CHECK_PREFIX + destination
        return next(c for c in sc.evaluate(values, plan) if c["check"] == name)

    def test_the_binaries_the_plan_installs_are_asserted(self):
        # A binary the plan installs is a declaration, so it gets an assertion: the
        # bytes on the machine must be the ones the plan pinned, which is the whole
        # claim of a checksum-verified download.
        c = self.binary_check(GOOD)
        self.assertTrue(c["pass"])
        self.assertIn("as the plan declares", c["detail"])
        summary = sc.binary_summary(sc.evaluate(GOOD, PLAN))
        self.assertEqual(summary["declared"], 1)
        self.assertEqual(summary["checksum_verified"], 1)
        self.assertEqual(summary["install_verified"], 0)
        self.assertEqual(summary["failed"], [])

    def test_a_binary_with_the_wrong_mode_fails(self):
        # The mode is declared too, so it is asserted: the right bytes with the wrong
        # mode is a file a user may not be able to run, which is not what the plan says
        # it installs. `stat` prints 755 where the plan writes 0755.
        for got in ("777", "644"):
            with self.subTest(mode=got):
                c = self.binary_check(dict(GOOD, binary_mode_0=got))
                self.assertFalse(c["pass"])
                self.assertIn("the plan declares 0755", c["detail"])
        # The declared mode's leading zero is not a difference.
        self.assertTrue(self.binary_check(dict(GOOD, binary_mode_0="755"))["pass"])

    def test_a_binary_whose_bytes_differ_fails(self):
        values = dict(GOOD, binary_0="bb" * 32)
        c = self.binary_check(values)
        self.assertFalse(c["pass"])
        self.assertIn("the plan pins", c["detail"])
        summary = sc.binary_summary(sc.evaluate(values, PLAN))
        self.assertEqual(summary["checksum_verified"], 0)
        self.assertEqual([u["check"] for u in summary["failed"]], [c["check"]])

    def test_a_binary_from_an_archive_is_verified_as_installed(self):
        # The plan pins the *archive's* checksum, not the file inside it, so the
        # installed bytes cannot be compared with it. Comparing them anyway reported a
        # difference that was not one, on the example workstation's own openshift-client
        # (a tar.gz): found by the VM check on a real boot, not here.
        plan = json.loads(json.dumps(PLAN))
        plan["artifact"]["binaries"][0]["archive"] = "tar.gz"
        c = self.binary_check(GOOD, plan=plan)
        self.assertTrue(c["pass"])
        self.assertIn("the plan pins the tar.gz archive's checksum", c["detail"])
        summary = sc.binary_summary(sc.evaluate(GOOD, plan))
        self.assertEqual((summary["checksum_verified"], summary["install_verified"]), (0, 1))
        # It is still asserted as installed: a file that is not there fails.
        missing = dict(GOOD, binary_0="missing")
        self.assertFalse(self.binary_check(missing, plan=plan)["pass"])

    def test_a_binary_whose_bytes_cannot_be_read_is_reported_not_failed(self):
        # The file is there and executable, so what the plan installs is on the machine;
        # its bytes are a fact this machine would not give up. That is a read that did
        # not happen, and calling it a difference would be a claim the run cannot make.
        values = dict(GOOD, binary_0="unreadable")
        c = self.binary_check(values)
        self.assertTrue(c["pass"])
        self.assertTrue(c["skipped"])
        # It passed on the axis it measured, so the label says PASS; the detail
        # names the read that did not happen (Codex, 2026-12-13).
        self.assertEqual(sc.check_status(c), "PASS")
        self.assertIn("unreadable here", c["detail"])
        summary = sc.binary_summary(sc.evaluate(values, PLAN))
        self.assertEqual(summary["unreadable"], 1)
        self.assertEqual(summary["checksum_verified"], 0)
        self.assertEqual(summary["failed"], [])
        # An archive is claimed as installed either way: the plan pins the archive's
        # checksum, so an unreadable member changes nothing about *that* claim -- and the
        # read still has to be counted, or the summary would report the check as fully
        # verified when a read never happened.
        plan = json.loads(json.dumps(PLAN))
        plan["artifact"]["binaries"][0]["archive"] = "tar.gz"
        summary = sc.binary_summary(sc.evaluate(values, plan))
        self.assertEqual((summary["install_verified"], summary["unreadable"]), (1, 1))
        self.assertIn("could not be read here", self.binary_check(values, plan=plan)["detail"])

    def test_a_mode_that_could_not_be_read_is_reported_not_failed(self):
        # The same distinction for the mode: `stat` failing is a read that did not
        # happen, not a mode that disagrees. Failing here would attribute a difference
        # nobody measured.
        values = dict(GOOD, binary_mode_0="unreadable")
        c = self.binary_check(values)
        self.assertTrue(c["pass"])
        self.assertTrue(c["skipped"])
        self.assertIn("its mode could not be read here", c["detail"])
        summary = sc.binary_summary(sc.evaluate(values, PLAN))
        # The bytes were compared and matched, so that claim stands.
        self.assertEqual((summary["checksum_verified"], summary["unreadable"]), (1, 1))
        # Both reads missing is still one binary with reads that did not happen.
        both = sc.binary_summary(sc.evaluate(dict(GOOD, binary_0="unreadable", binary_mode_0="unreadable"), PLAN))
        self.assertEqual((both["checksum_verified"], both["unreadable"]), (0, 1))

    def test_the_binaries_are_not_counted_as_defaults(self):
        # A binary has no image/session axis, so it must not appear in the defaults
        # coverage: mixing them would report a default that does not exist.
        cov = sc.default_coverage(sc.evaluate(GOOD, PLAN))
        self.assertEqual(cov["declared"], len(sc.plan_defaults(PLAN)) + len(sc.plan_vendor_defaults(PLAN)))

    def test_a_binary_that_is_not_there_fails(self):
        values = dict(GOOD, binary_0="missing")
        c = self.binary_check(values)
        self.assertFalse(c["pass"])
        self.assertIn("is not a regular file", c["detail"])

    def test_a_font_is_asserted_by_the_mode_the_plan_declares(self):
        # A font is placed with no execute bit, so requiring an executable turned every
        # font into a failure on a real boot (run 40969187647). The mode the plan
        # declares is the assertion, and it is the same one an executable gets.
        plan = json.loads(json.dumps(PLAN))
        plan["artifact"]["binaries"][0].update({
            "artifact": "gelasio", "destination": "/usr/local/share/fonts/Gelasio.ttf",
            "mode": "0644",
        })
        values = dict(GOOD, **reported(plan))
        c = self.binary_check(values, plan=plan, destination="/usr/local/share/fonts/Gelasio.ttf")
        self.assertTrue(c["pass"])
        self.assertIn("mode 0644, as the plan declares", c["detail"])
        # The same bytes with the execute bit are not what the plan installs.
        wrong = dict(values, binary_mode_0="755")
        c = self.binary_check(wrong, plan=plan, destination="/usr/local/share/fonts/Gelasio.ttf")
        self.assertFalse(c["pass"])
        self.assertIn("the plan declares 0644", c["detail"])

    def test_a_plan_without_binaries_asserts_none(self):
        checks = sc.evaluate(GOOD, {"artifact": {"dconf": None}})
        summary = sc.binary_summary(checks)
        self.assertEqual(summary["declared"], 0)
        self.assertTrue(all(c["pass"] for c in checks))


class PlanFontsTest(unittest.TestCase):
    def plan(self):
        plan = json.loads(json.dumps(PLAN))
        plan["artifact"]["dconf"]["defaults"] += [
            {"key": "/org/gnome/desktop/interface/font-name", "type": "s",
             "value": "'Noto Sans 11'", "setting": "appearance.fonts.interface"},
            {"key": "/org/gnome/Ptyxis/font-name", "type": "s",
             "value": "'DejaVu Sans Mono 11'", "setting": "appearance.fonts.terminal"},
        ]
        return plan

    def family_check(self, values, family, plan=None):
        plan = plan or self.plan()
        name = f"font family {family} is installed"
        return next(c for c in sc.evaluate(values, plan) if c["check"] == name)

    def test_a_family_a_profile_names_must_be_installed(self):
        # The plan names a family; fontconfig, which is what an application asks,
        # has to carry one by that name. Composition cannot know what a package
        # installs, so this read is what turns a typo into a failure.
        values = dict(GOOD, font_families="DejaVu Sans Mono|Noto Sans|Red Hat Text")
        c = self.family_check(values, "Noto Sans")
        self.assertTrue(c["pass"])
        self.assertIn("declared by appearance.fonts.interface", c["detail"])
        self.assertIn("3 families fontconfig carries", c["detail"])
        t = self.family_check(values, "DejaVu Sans Mono")
        self.assertTrue(t["pass"])
        self.assertIn("appearance.fonts.terminal", t["detail"])

    def test_a_family_the_image_does_not_carry_fails(self):
        # Noto Sanss is a typo, and it would fall back silently on the machine.
        values = dict(GOOD, font_families="DejaVu Sans Mono|Noto Sans Mono")
        c = self.family_check(values, "Noto Sans")
        self.assertFalse(c["pass"])
        self.assertIn("not among the 2 families", c["detail"])

    def test_the_family_list_is_case_insensitive(self):
        values = dict(GOOD, font_families="noto sans|dejavu sans mono")
        self.assertTrue(self.family_check(values, "Noto Sans")["pass"])

    def test_a_list_that_could_not_be_read_is_not_a_difference(self):
        # No read is not a family that differs: it is reported, and the run does
        # not get a pass from a read that never happened.
        c = self.family_check(GOOD, "Noto Sans")
        self.assertFalse(c["pass"])
        self.assertTrue(c["skipped"])
        self.assertIn("could not be read here", c["detail"])
        self.assertEqual(c["unread"], ["the family list"])

    def test_an_unread_claim_is_fail_not_skip(self):
        # The gate treats a read that did not happen as no pass; the label has to
        # say the same, or session.md shows SKIP next to a failed run (Codex,
        # 2026-12-13). What was missing is in `unread` and the detail, not in a
        # third verdict.
        c = self.family_check(GOOD, "Noto Sans")
        self.assertFalse(c["pass"])
        self.assertEqual(sc.check_status(c), "FAIL")
        self.assertEqual(c["unread"], ["the family list"])

    def test_a_size_with_decimals_does_not_hide_the_family(self):
        plan = self.plan()
        plan["artifact"]["dconf"]["defaults"][-1]["value"] = "'DejaVu Sans Mono 11.5'"
        self.assertEqual([f["family"] for f in sc.plan_font_families(plan)],
                         ["Noto Sans", "DejaVu Sans Mono"])
        # Only the font settings are read: the wallpaper is a string too.
        self.assertEqual(len(sc.plan_font_families(PLAN)), 0)


class SessionScriptSizeTest(unittest.TestCase):
    def test_the_script_fits_in_one_tmpfiles_argument(self):
        # systemd refuses a tmpfiles argument over 4095 bytes, and the guest script is
        # one. The network read pushed it over on a real run (job 123867637679), so
        # the comments are stripped before it travels and the size is asserted here
        # rather than discovered by a failed boot.
        script = sc.session_script(
            True, "firefox", ("a", "b"), ["/org/gnome/desktop/interface/font-name"], "distro",
            [("org.gnome.desktop.background", "picture-uri")], ["dash-to-dock@micxgx.gmail.com"],
            ["/usr/local/bin/x", "/usr/local/share/fonts/A.ttf"], ["/org/gnome/shell/favorite-apps"],
            None, ["Adwaita Sans", "Adwaita Mono"], ["corp"], reads=True)
        reads = sc.session_reads(
            ["/org/gnome/desktop/interface/font-name"], "distro",
            [("org.gnome.desktop.background", "picture-uri")], ["dash-to-dock@micxgx.gmail.com"])
        self.assertLess(len(script.encode("utf-8")), sc.TMPFILES_ARG_MAX)
        self.assertLess(len(reads.encode("utf-8")), sc.TMPFILES_ARG_MAX)
        self.assertLess(len(sc.session_probe().encode("utf-8")), sc.TMPFILES_ARG_MAX)
        self.assertTrue(script.startswith("#!/bin/bash"))
        self.assertIn(f". {sc.QA_READS_PATH}", script)
        self.assertNotIn("# Every connection NetworkManager accepted", script)


class PlanNetworkProfilesTest(unittest.TestCase):
    def plan(self):
        plan = json.loads(json.dumps(PLAN))
        plan["artifact"]["generatedFiles"] = [{
            "path": "/etc/NetworkManager/system-connections/corp.nmconnection",
            "mode": "0600", "content": "[connection]\nid=corp\n",
        }]
        return plan

    def profile_check(self, values, name="corp", plan=None):
        plan = plan or self.plan()
        check = f"network profile {name} is loaded by NetworkManager"
        return next(c for c in sc.evaluate(values, plan) if c["check"] == check)

    def test_a_declared_profile_must_be_loaded_by_networkmanager(self):
        # The file can be right and the daemon still refuse it, so the read is
        # nmcli's list, not the keyfile's content.
        values = dict(GOOD, nm_profiles="corp|Wired connection 1")
        c = self.profile_check(values)
        self.assertTrue(c["pass"])
        self.assertIn("2 connections NetworkManager lists", c["detail"])

    def test_a_profile_networkmanager_did_not_load_fails(self):
        values = dict(GOOD, nm_profiles="Wired connection 1")
        c = self.profile_check(values)
        self.assertFalse(c["pass"])
        self.assertIn("not among the 1 connections", c["detail"])

    def test_a_list_that_could_not_be_read_fails_the_gate(self):
        c = self.profile_check(GOOD)
        self.assertFalse(c["pass"])
        self.assertTrue(c["skipped"])
        self.assertEqual(c["unread"], ["the connection list"])

    def test_only_keyfiles_are_profiles(self):
        plan = self.plan()
        plan["artifact"]["generatedFiles"].append({
            "path": "/etc/dconf/db/distro.d/60-deskos", "mode": "0644", "content": ""})
        self.assertEqual(sc.plan_network_profiles(plan), ["corp"])


class PlanDefaultsTest(unittest.TestCase):
    def test_the_plan_is_the_list_of_defaults(self):
        # What is asserted comes from the plan, not from a constant in the checker.
        checks = [c for c in sc.evaluate(GOOD, PLAN)
                  if c["check"].startswith((sc.DEFAULT_CHECK_PREFIX, sc.VENDOR_CHECK_PREFIX))]
        self.assertEqual([c["check"] for c in checks],
                         [sc.DEFAULT_CHECK_PREFIX + d["key"] for d in sc.plan_defaults(PLAN)]
                         + [sc.VENDOR_CHECK_PREFIX + d["schema"] + " " + d["key"]
                            for d in sc.plan_vendor_defaults(PLAN)])
        self.assertTrue(all(c["pass"] for c in checks))

    def test_a_default_declared_later_is_asserted_without_touching_the_checker(self):
        plan = json.loads(json.dumps(PLAN))
        plan["artifact"]["dconf"]["defaults"].append(
            {"key": "/org/gnome/desktop/interface/clock-format", "type": "s", "value": "'24h'"})
        # The guest reported the plan without the new default, so it has no value.
        values = dict(GOOD)
        self.assertFalse(default_check(values, "/org/gnome/desktop/interface/clock-format", plan)["pass"])

    def test_a_value_that_matches_neither_the_session_nor_the_image_fails(self):
        values = dict(GOOD, dconf_3="uint32 900", dconfdb_3="uint32 900")
        self.assertFalse(default_check(values, "/org/gnome/desktop/session/idle-delay")["pass"])

    def test_a_default_the_guest_never_reported_fails(self):
        values = {k: v for k, v in GOOD.items() if k != "dconf_4"}
        c = default_check(values, "/org/gnome/desktop/screensaver/lock-enabled")
        self.assertFalse(c["pass"])
        self.assertIn("did not report it", c["detail"])

    def test_a_matching_session_value_does_not_excuse_a_missing_image_value(self):
        # The session showing the plan's value does not prove DeskOS installed it:
        # the value could come from anywhere. The image read is its own claim, so it
        # is asserted even when the session agrees (Codex, 2026-10-18).
        values = dict(GOOD, dconfdb_3=sc.UNSET)
        c = default_check(values, "/org/gnome/desktop/session/idle-delay")
        self.assertFalse(c["pass"])
        self.assertIn("not shown to carry the declared default", c["detail"])

    def test_an_array_whose_order_differs_passes_for_a_key_gnome_treats_as_a_set(self):
        # enabled-extensions is a set GNOME itself rewrites, so a reorder is the
        # same value and is reported rather than failed (UNORDERED_DEFAULTS).
        values = dict(GOOD, dconf_0="['dash-to-dock@micxgx.gmail.com', 'background-logo@fedorahosted.org']")
        c = default_check(values, "/org/gnome/shell/enabled-extensions")
        self.assertTrue(c["pass"])
        self.assertFalse(c["skipped"])
        self.assertIn("different order", c["detail"])

    def test_an_array_that_is_not_a_set_is_compared_in_order(self):
        # Every other array is compared in order, because the plan fixes that order.
        # The favorites carry their own order-sensitive check for exactly this
        # reason, and a multiset comparison would report a reordered list as the
        # plan's (Codex, 2026-10-18).
        values = dict(GOOD, dconf_1="['org.gnome.Calculator.desktop', 'firefox.desktop']")
        c = default_check(values, "/org/gnome/shell/favorite-apps")
        self.assertFalse(c["pass"])
        self.assertIn("want", c["detail"])

    def test_an_array_with_other_members_fails(self):
        wrong = "['background-logo@fedorahosted.org', 'other@example.com']"
        values = dict(GOOD, dconf_0=wrong, dconfdb_0=wrong)
        self.assertFalse(default_check(values, "/org/gnome/shell/enabled-extensions")["pass"])

    def test_an_empty_array_matches_its_typed_form(self):
        # dconf prints an empty array as `@as []` where the plan stores `[]`: the
        # comparison is by value, not by text.
        plan = json.loads(json.dumps(PLAN))
        plan["artifact"]["dconf"]["defaults"][1] = {"key": "/org/gnome/shell/favorite-apps", "type": "as", "value": "[]"}
        values = dict(GOOD, dconf_1="@as []", dconfdb_1="@as []")
        self.assertTrue(default_check(values, "/org/gnome/shell/favorite-apps", plan)["pass"])

    def test_an_empty_array_of_another_type_does_not_match(self):
        # `@ai []` is not the `[]` an `as` key stores: dropping any annotation would
        # compare two different values as equal.
        plan = json.loads(json.dumps(PLAN))
        plan["artifact"]["dconf"]["defaults"][1] = {"key": "/org/gnome/shell/favorite-apps", "type": "as", "value": "[]"}
        values = dict(GOOD, dconf_1="@ai []", dconfdb_1="@ai []")
        self.assertFalse(default_check(values, "/org/gnome/shell/favorite-apps", plan)["pass"])

    def test_a_session_value_that_differs_fails(self):
        # The run is a fresh account on a fresh install, so a session value that is
        # not the declared default means the default did not reach the user; it is
        # the defect this check exists for, not a covered-up SKIP (Codex, 2026-10-18).
        values = dict(GOOD, dconf_1="['other.desktop']")
        c = default_check(values, "/org/gnome/shell/favorite-apps")
        self.assertFalse(c["pass"])
        self.assertEqual(sc.check_status(c), "FAIL")
        self.assertIn("the session sees", c["detail"])

    def test_a_default_missing_from_the_image_database_fails(self):
        # The image does not carry the declared default, so this is not a session
        # override regardless of what the session sees.
        values = dict(GOOD, dconf_1="['other.desktop']", dconfdb_1=sc.UNSET)
        c = default_check(values, "/org/gnome/shell/favorite-apps")
        self.assertFalse(c["pass"])
        self.assertFalse(c["skipped"])

    def test_a_key_the_session_cannot_see_is_reported(self):
        # The image carries the default, but the session's own profile does not
        # reach the database that holds it: reported with the reason, not asserted.
        values = dict(GOOD, dconf_4=sc.UNSET)
        c = default_check(values, "/org/gnome/desktop/screensaver/lock-enabled")
        self.assertTrue(c["pass"])
        self.assertTrue(c["skipped"])
        self.assertIn("unverified", c["detail"])

    def test_an_unreadable_effective_value_is_reported(self):
        values = dict(GOOD, dconf_4=sc.ERROR)
        c = default_check(values, "/org/gnome/desktop/screensaver/lock-enabled")
        self.assertTrue(c["pass"])
        self.assertTrue(c["skipped"])
        self.assertIn("the read failed", c["detail"])

    def test_a_vendor_default_the_image_does_not_carry_fails(self):
        # A vendor default is the compiled schema override's own claim: a session
        # value that matches cannot excuse the override being absent.
        values = dict(GOOD, vendordb_0=sc.UNSET)
        c = vendor_check(values, "org.gnome.desktop.background", "picture-uri")
        self.assertFalse(c["pass"])
        self.assertIn("compiled schema default", c["detail"])

    def test_a_vendor_default_the_session_does_not_see_fails_when_it_differs(self):
        values = dict(GOOD, vendor_0="'file:///other.svg'")
        c = vendor_check(values, "org.gnome.desktop.background", "picture-uri")
        self.assertFalse(c["pass"])

    def test_a_session_difference_exception_names_the_delivery_path(self):
        # The wallpaper is declared as a dconf default and as a vendor default, so an
        # exception on one path must not excuse the other (Codex, 2026-10-18).
        sc.EXPLAINED_SESSION_DIFFERENCES["dconf:/org/gnome/desktop/background/picture-uri"] = \
            "the desktop rewrites it on first login"
        try:
            values = dict(GOOD, dconf_2="'file:///other.svg'", vendor_0="'file:///other.svg'")
            d = default_check(values, "/org/gnome/desktop/background/picture-uri")
            self.assertTrue(d["pass"])
            self.assertTrue(d["skipped"])
            self.assertIn("the desktop rewrites it on first login", d["detail"])
            self.assertFalse(vendor_check(values, "org.gnome.desktop.background", "picture-uri")["pass"])
        finally:
            sc.EXPLAINED_SESSION_DIFFERENCES.clear()

    def test_a_plan_without_defaults_asserts_none(self):
        checks = sc.evaluate(GOOD, {"artifact": {"dconf": None}})
        self.assertEqual(sc.default_coverage(checks)["declared"], 0)
        self.assertTrue(all(c["pass"] for c in checks))

    def test_coverage_separates_the_two_claims(self):
        # Every default is one check with two independent reads. A session the
        # profile cannot reach is unverified on that axis and still verified in the
        # image, which is the coverage the report publishes.
        values = dict(GOOD, dconf_4=sc.UNSET)
        cov = sc.default_coverage(sc.evaluate(values, PLAN))
        declared = len(sc.plan_defaults(PLAN)) + len(sc.plan_vendor_defaults(PLAN))
        self.assertEqual(cov["declared"], declared)
        self.assertEqual(cov["in_image"], declared)
        self.assertEqual(cov["in_session"], declared - 1)
        self.assertEqual([(u["axis"], u["state"]) for u in cov["unverified"]], [("session", "unread")])

    def test_coverage_counts_a_difference_as_an_unverified_read(self):
        values = dict(GOOD, dconf_3="uint32 900", dconfdb_3="uint32 900")
        cov = sc.default_coverage(sc.evaluate(values, PLAN))
        self.assertEqual([(u["axis"], u["state"]) for u in cov["unverified"]],
                         [("image", "different"), ("session", "different")])


MCELOG_FAILED = dict(
    GOOD, system_failed_units="mcelog.service",
    diag_cpu_vendor="AuthenticAMD", diag_cpu_family="25", diag_cpu_model_name="AMD EPYC 7763 64-Core Processor",
    diag_edac_mce_amd="absent", diag_dev_mcelog="present",
    diag_mcelog_service="LoadState=loaded;ActiveState=failed;SubState=failed;Result=exit-code;ConditionResult=yes;ExecMainStatus=1",
)
MCE_JOURNAL = ("[ 1.0] kernel: tail\n--- failed unit mcelog.service\n[ 8.6] mcelog: CPU is unsupported\n"
               "--- kernel mce/edac lines\r\n[ 0.2] kernel: mce: CPU0: Thermal monitoring enabled\r\n"
               "[ 0.3] kernel: EDAC MC: Ver: 3.0.0\r\n--- SELinux AVC denials\ntype=AVC x\n")


class PlatformDiagnosticsTest(unittest.TestCase):
    def test_unit_properties(self):
        self.assertEqual(sc.unit_properties("ActiveState=failed;ExecMainStatus=1;;junk"),
                         {"ActiveState": "failed", "ExecMainStatus": "1"})
        self.assertEqual(sc.unit_properties(None), {})

    def test_report_collects_diagnostics(self):
        for want in ("diag_cpu_vendor=", "diag_edac_mce_amd=absent", "diag_dev_mcelog=absent",
                     "systemctl show mcelog.service -p LoadState", "-p ConditionResult -p ExecMainStatus",
                     sc.MARK_MCE, f"head -n {sc.MCE_LINES}"):
            self.assertIn(want, sc.REPORT_SESSION)
        head, journal = sc.REPORT_SESSION.split(sc.MARK_JOURNAL)
        self.assertIn("diag_mcelog_service=", head)
        self.assertLess(journal.index(sc.MARK_MCE), journal.index(sc.MARK_AVC))

    def test_mcelog_failure_stays_a_failure(self):
        checks = sc.evaluate(MCELOG_FAILED, PLAN)
        self.assertEqual({c["check"] for c in checks if not c["pass"]}, {"no unexpected failed system units"})
        d = sc.platform_diagnostics(MCELOG_FAILED, MCE_JOURNAL)
        self.assertIs(d["mcelog_failed"], True)
        self.assertEqual((d["cpu_vendor"], d["cpu_family"], d["edac_mce_amd"], d["dev_mcelog"]),
                         ("AuthenticAMD", "25", "absent", "present"))
        self.assertEqual(d["mcelog_service"]["Result"], "exit-code")
        self.assertEqual(d["kernel_mce_edac_lines"],
                         ["[ 0.2] kernel: mce: CPU0: Thermal monitoring enabled", "[ 0.3] kernel: EDAC MC: Ver: 3.0.0"])
        md = "\n".join(sc.diagnostics_md(d))
        self.assertIn("- FAIL: mcelog.service (LoadState=loaded ActiveState=failed", md)
        self.assertIn("edac_mce_amd=absent /dev/mcelog=present", md)

    def test_skipped_mcelog_with_edac_loaded(self):
        v = dict(GOOD, diag_edac_mce_amd="live", diag_dev_mcelog="absent",
                 diag_mcelog_service="ActiveState=inactive;SubState=dead;ConditionResult=no;ExecMainStatus=0")
        d = sc.platform_diagnostics(v, "--- kernel mce/edac lines\n--- SELinux AVC denials\n")
        self.assertIs(d["mcelog_failed"], False)
        self.assertEqual((d["edac_mce_amd"], d["mcelog_service"]["ConditionResult"], d["mcelog_service"]["Result"]),
                         ("live", "no", "unknown"))
        self.assertEqual(d["kernel_mce_edac_lines"], [])
        self.assertIn("(none)", sc.diagnostics_md(d))

    def test_missing_diagnostics_are_unknown_and_not_green(self):
        d = sc.platform_diagnostics({"session_results": "missing"}, "")
        self.assertEqual(d["mcelog_failed"], "unknown")
        self.assertTrue(all(d[k] == "unknown" for k in ("cpu_vendor", "cpu_family", "cpu_model_name", "edac_mce_amd", "dev_mcelog")))
        self.assertTrue(all(v == "unknown" for v in d["mcelog_service"].values()))
        self.assertIsNone(d["kernel_mce_edac_lines"])
        self.assertIn("mcelog.service state unknown", "\n".join(sc.diagnostics_md(d)))
        no_units = {k: v for k, v in GOOD.items() if k != "system_failed_units"}
        failed = {c["check"] for c in sc.evaluate(no_units, PLAN) if not c["pass"]}
        self.assertEqual(failed, {"no unexpected failed system units"})

    def test_mce_lines_are_bounded(self):
        journal = sc.MARK_MCE + "\n" + "\n".join(f"mce {i}" for i in range(500)) + "\n" + sc.MARK_AVC
        self.assertEqual(len(sc.mce_lines(journal)), sc.MCE_LINES)


# The mcelog.service section and properties as recorded on kvm3 (CS10 guest, 2026-09-29).
KNOWN_UNIT_JOURNAL = (
    "[   12.389651] localhost.localdomain systemd[1]: Finished plymouth-quit-wait.service - Hold until boot process finishes up.\r\n"
    "--- failed unit mcelog.service\r\n"
    "[    6.914338] localhost systemd[1]: Started mcelog.service - Machine Check Exception Logging Daemon.\r\n"
    "[    6.927391] localhost mcelog[1066]: mcelog: ERROR: AMD Processor family 23: mcelog does not support this processor.  Please use the edac_mce_amd module instead.\r\n"
    "[    6.927391] localhost mcelog[1066]: CPU is unsupported\r\n"
    "[    6.981832] localhost systemd[1]: mcelog.service: Main process exited, code=exited, status=1/FAILURE\r\n"
    "[    6.981943] localhost systemd[1]: mcelog.service: Failed with result 'exit-code'.\r\n"
    "--- kernel mce/edac lines\r\n[    1.054920] localhost kernel: EDAC MC: Ver: 3.0.0\r\n--- SELinux AVC denials\r\n"
)
KNOWN_VALUES = dict(
    GOOD, system_failed_units="mcelog.service",
    diag_cpu_vendor="AuthenticAMD", diag_cpu_family="23", diag_cpu_model_name="AMD Ryzen 5 3600 6-Core Processor",
    diag_edac_mce_amd="absent", diag_dev_mcelog="present",
    diag_mcelog_service="LoadState=loaded;ActiveState=failed;SubState=failed;Result=exit-code;ConditionResult=yes;ExecMainStatus=1",
)
UNITS_CHECK = "no unexpected failed system units"


def units_check(values, journal):
    return next(c for c in sc.evaluate(values, PLAN, journal) if c["check"] == UNITS_CHECK)


class KnownMcelogTest(unittest.TestCase):
    def test_known_signature_is_non_blocking_and_visible(self):
        c = units_check(KNOWN_VALUES, KNOWN_UNIT_JOURNAL)
        self.assertTrue(c["pass"])
        self.assertIn("failed=mcelog.service", c["detail"])
        self.assertIn("known non-blocking: mcelog.service", c["detail"])
        self.assertTrue(all(x["pass"] for x in sc.evaluate(KNOWN_VALUES, PLAN, KNOWN_UNIT_JOURNAL)))
        d = sc.platform_diagnostics(KNOWN_VALUES, KNOWN_UNIT_JOURNAL)
        self.assertIs(d["mcelog_failed"], True)
        self.assertTrue(d["mcelog_known_amd_guest"])
        self.assertEqual(d["mcelog_signature_unmet"], [])
        self.assertEqual(d["mcelog_service"]["ActiveState"], "failed")
        md = "\n".join(sc.diagnostics_md(d))
        self.assertIn("- FAIL (known, non-blocking): mcelog.service, AMD guest without edac_mce_amd (LoadState=loaded ActiveState=failed", md)

    def test_present_no_initstate_also_matches(self):
        self.assertTrue(units_check(dict(KNOWN_VALUES, diag_edac_mce_amd="present-no-initstate"), KNOWN_UNIT_JOURNAL)["pass"])

    def test_any_mismatch_fails(self):
        variants = {
            "another failed unit": dict(KNOWN_VALUES, system_failed_units="mcelog.service,tuned.service"),
            "Intel CPU": dict(KNOWN_VALUES, diag_cpu_vendor="GenuineIntel"),
            "no /dev/mcelog": dict(KNOWN_VALUES, diag_dev_mcelog="absent"),
            "EDAC live": dict(KNOWN_VALUES, diag_edac_mce_amd="live"),
            "other result": dict(KNOWN_VALUES, diag_mcelog_service=KNOWN_VALUES["diag_mcelog_service"].replace("exit-code", "signal")),
            "other status": dict(KNOWN_VALUES, diag_mcelog_service=KNOWN_VALUES["diag_mcelog_service"].replace("ExecMainStatus=1", "ExecMainStatus=2")),
            "not loaded": dict(KNOWN_VALUES, diag_mcelog_service=KNOWN_VALUES["diag_mcelog_service"].replace("LoadState=loaded", "LoadState=masked")),
        }
        for name, v in variants.items():
            with self.subTest(name):
                self.assertFalse(units_check(v, KNOWN_UNIT_JOURNAL)["pass"])
                self.assertFalse(sc.platform_diagnostics(v, KNOWN_UNIT_JOURNAL)["mcelog_known_amd_guest"])

    def test_journal_signature_required(self):
        for phrase in ("does not support this processor", "edac_mce_amd"):
            with self.subTest(phrase):
                j = KNOWN_UNIT_JOURNAL.replace(phrase, "x")
                self.assertFalse(units_check(KNOWN_VALUES, j)["pass"])
        self.assertFalse(units_check(KNOWN_VALUES, "")["pass"])
        # The phrase in another unit's section or the kernel lines does not count.
        other = KNOWN_UNIT_JOURNAL.replace("--- failed unit mcelog.service", "--- failed unit other.service")
        self.assertFalse(units_check(KNOWN_VALUES, other)["pass"])
        md = "\n".join(sc.diagnostics_md(sc.platform_diagnostics(KNOWN_VALUES, "")))
        self.assertIn("- FAIL: mcelog.service", md)
        self.assertIn("not the known AMD guest signature: unit journal lacks", md)

    def test_missing_diagnostics_fail_closed(self):
        bare = dict(GOOD, system_failed_units="mcelog.service")
        c = units_check(bare, KNOWN_UNIT_JOURNAL)
        self.assertFalse(c["pass"])
        self.assertNotIn("known non-blocking", c["detail"])

    def test_no_failed_units_passes_normally(self):
        c = units_check(GOOD, "")
        self.assertTrue(c["pass"])
        self.assertEqual(c["detail"], "failed=")
        self.assertIs(sc.platform_diagnostics(GOOD, "")["mcelog_failed"], False)

    def test_unit_journal_section(self):
        self.assertIn("CPU is unsupported", sc.unit_journal(KNOWN_UNIT_JOURNAL, "mcelog.service"))
        self.assertNotIn("EDAC MC", sc.unit_journal(KNOWN_UNIT_JOURNAL, "mcelog.service"))
        self.assertIsNone(sc.unit_journal(KNOWN_UNIT_JOURNAL, "tuned.service"))


if __name__ == "__main__":
    unittest.main()


class LockTest(unittest.TestCase):
    """A lock is enforcement: the session must not be able to change the key."""

    def lock_check(self, values):
        return next(c for c in sc.evaluate(values, PLAN) if c["check"].startswith("plan lock "))

    def test_a_locked_key_is_enforced(self):
        check = self.lock_check(dict(GOOD))
        self.assertTrue(check["pass"], check)
        self.assertIn("write=locked", check["detail"])

    def test_a_writable_key_fails(self):
        check = self.lock_check(dict(GOOD, lock_0="writable"))
        self.assertFalse(check["pass"], check)
        self.assertIn("write=writable", check["detail"])

    def test_a_lock_that_changes_the_value_fails(self):
        check = self.lock_check(dict(GOOD, lock_after_0="['other.desktop']"))
        self.assertFalse(check["pass"], check)

    def test_a_key_that_cannot_be_read_is_not_a_pass(self):
        check = self.lock_check(dict(GOOD, lock_0="unknown", lock_before_0=""))
        self.assertFalse(check["pass"], check)


JOIN = {
    "domain": "idm.example.com", "realm": "IDM.EXAMPLE.COM", "server": "idm1.idm.example.com",
    "principal": "admin", "password": "throwaway", "user": "qa",
}


class JoinTest(unittest.TestCase):
    def test_the_join_tolerates_a_realm_without_dns(self):
        client = sc.join_client_script("ipa")
        for want in ["--force ", "--hostname=", "--server=", "--force-join"]:
            self.assertIn(want, client)
        for kind in ("ipa", "ad"):
            # The driver is what waits for the client and reports.
            self.assertIn("join-client.sh", sc.join_script())

    def test_the_ipa_client_join_reads_the_password_from_stdin(self):
        client = sc.join_client_script("ipa")
        self.assertNotIn("--password", client)
        self.assertIn("printf '%s\\n' \"$JOIN_PASSWORD\" |", client)
        self.assertIn('--principal="$JOIN_PRINCIPAL"', client)

    def test_a_boot_that_never_reports_still_leaves_evidence(self):
        c = sc.credentials("session", join=JOIN)
        self.assertIn(sc.WATCHDOG_SCRIPT_PATH, c["tmpfiles.extra"])
        self.assertIn("OnBootSec=11min", c["systemd.extra-unit.deskos-qa-watchdog.timer"])
        self.assertIn(sc.WATCHDOG_SCRIPT_PATH,
                      c["systemd.extra-unit.deskos-qa-watchdog.service"])
        self.assertIn("deskos-qa-watchdog.timer", c["systemd.unit-dropin.timers.target"])
        # It must not overwrite a real report, and it must say what stalled.
        self.assertIn("session_results=missing", sc.WATCHDOG_SCRIPT)
        self.assertIn("join.status", sc.WATCHDOG_SCRIPT)

    def test_a_join_boot_carries_no_lock_probe(self):
        # A joined session is about the realm, not the lock screen, and the
        # probe would run before the directory user can log in.
        c = sc.credentials("session", join=JOIN)
        self.assertNotIn(sc.LOCK_PROBE_PATH, c["tmpfiles.extra"])
        self.assertNotIn("systemd.extra-unit.deskos-qa-password.service", c)
        self.assertNotIn("deskos-qa-password.service", c["systemd.unit-dropin.graphical.target"])
        self.assertNotIn(sc.LOCK_SIGNAL_PATH, c["tmpfiles.extra"])
        self.assertNotIn("deskos-qa-lock-signal.service", c["systemd.unit-dropin.graphical.target"])

    def test_credentials_install_the_join_before_gdm(self):
        c = sc.credentials("session", join=JOIN)
        unit = c["systemd.extra-unit.deskos-qa-join.service"]
        # /bin/bash, not the script: under /var the file is var_lib_t and the
        # unit runs as init_t, so exec'ing it is denied and only reading works.
        self.assertIn(f"ExecStart=/bin/bash {sc.JOIN_SCRIPT_PATH}", unit)
        for want in ["Before=gdm.service", f"EnvironmentFile={sc.JOIN_ENV_PATH}", sc.JOIN_SCRIPT_PATH]:
            self.assertIn(want, unit)
        self.assertIn("deskos-qa-join.service", c["systemd.unit-dropin.graphical.target"])
        files = c["tmpfiles.extra"]
        self.assertIn(sc.JOIN_SCRIPT_PATH, files)
        self.assertIn(sc.JOIN_ENV_PATH, files)
        self.assertIn("REALM_DOMAIN=idm.example.com", files)
        self.assertIn(sc.JOIN_STATUS_PATH, files)

    def join_checks(self, **extra):
        values = dict(GOOD)
        values.update(join_ok="yes", join_sssd="active",
                      join_user="qa:1500:/home/qa:/bin/bash")
        values.update(extra)
        return {c["check"]: c for c in sc.evaluate(values, PLAN, join_user="qa")}

    def test_a_successful_join_passes(self):
        checks = self.join_checks()
        for name in ["domain join completed", "SSSD is active after the join", "directory user resolves"]:
            self.assertTrue(checks[name]["pass"], checks[name])

    def test_a_failed_join_fails(self):
        self.assertFalse(self.join_checks(join_ok="no")["domain join completed"]["pass"])

    def test_inactive_sssd_fails(self):
        self.assertFalse(self.join_checks(join_sssd="inactive")["SSSD is active after the join"]["pass"])

    def test_a_missing_directory_user_fails(self):
        self.assertFalse(self.join_checks(join_user="")["directory user resolves"]["pass"])

    def test_gdm_autologin_names_the_directory_user(self):
        c = sc.credentials("session", join=JOIN, gdm_user="qa")
        files = c["tmpfiles.extra"]
        for path in ("/etc/gdm/custom.conf", "/etc/gdm3/custom.conf"):
            entry = next(l for l in files.split("\n") if l.startswith(f"f+ {path} "))
            self.assertIn("AutomaticLogin=qa", entry.replace("\\n", "\n"))
            self.assertNotIn(f"AutomaticLogin={sc.USER}", entry.replace("\\n", "\n"))

    def test_the_probes_run_from_outside_the_home(self):
        c = sc.credentials("session", join=JOIN, gdm_user="qa")
        files = c["tmpfiles.extra"]
        # A directory user's home does not exist before its first login, so a
        # probe placed there would never run; the autostart is system-wide.
        for path in (sc.QA_SCRIPT_PATH, sc.QA_PROBE_PATH, sc.QA_BROWSER_PATH):
            self.assertIn(f"f {path} ", files)
            self.assertNotIn(f"f {sc.HOME}/{path.rsplit('/', 1)[-1]} ", files)
        self.assertIn(f"f {sc.AUTOSTART_PATH} ", files)
        self.assertIn("Exec=/bin/bash " + sc.QA_SCRIPT_PATH, files)

    def test_a_directory_home_gets_the_initial_setup_marker_from_skel(self):
        c = sc.credentials("session", join=JOIN, gdm_user="qa")
        self.assertIn("/etc/skel/.config/gnome-initial-setup-done", c["tmpfiles.extra"])
        plain = sc.credentials("session", join=JOIN)
        self.assertNotIn("/etc/skel/.config/gnome-initial-setup-done", plain["tmpfiles.extra"])

    def test_an_ad_join_carries_its_kind_and_dns(self):
        ad = dict(JOIN, kind="ad", dns="10.0.2.2", user="qa@ad.example.com")
        files = sc.credentials("session", join=ad, gdm_user="qa@ad.example.com")["tmpfiles.extra"]
        self.assertIn("JOIN_KIND=ad", files)
        self.assertIn("JOIN_DNS=10.0.2.2", files)
        self.assertIn("JOIN_USER=qa@ad.example.com", files)
        # Only the branch the guest runs is delivered: together they do not fit
        # one tmpfiles argument.
        self.assertIn("realm join", sc.join_client_script("ad"))
        self.assertNotIn("ipa-client-install", sc.join_client_script("ad"))
        self.assertIn("ipa-client-install", sc.join_client_script("ipa"))
        self.assertNotIn("realm join", sc.join_client_script("ipa"))
        # The driver names no client: it runs whichever one was delivered.
        self.assertIn("join-client.sh", sc.join_script())
        self.assertNotIn("realm join", sc.join_script())

    def test_an_ad_join_waits_for_authentication_and_is_bounded(self):
        # The DC can serve DNS and SRV while it still refuses authentication, and
        # a join that fails there asks for the password again with stdin drained
        # (issue #312). The client waits for a kinit that succeeds, and both the
        # wait and the join carry a deadline.
        script = sc.join_client_script("ad")
        self.assertIn('timeout 10 kinit "$JOIN_PRINCIPAL@$REALM_NAME"', script)
        self.assertIn("timeout 120 realm join", script)
        self.assertIn("does not wait on a prompt", script)
        self.assertIn('tr \'\\n\' \' \' < /tmp/kinit.log', script)
        # The driver leaves room for the wait and the join.
        self.assertIn("timeout 480 /bin/bash /var/lib/deskos-qa/join-client.sh", sc.join_script())

    def test_a_joined_machine_is_not_joined_to_a_second_realm(self):
        # One machine, one realm: the guard runs before either client.
        for kind in ("ipa", "ad"):
            self.assertIn("already joined", sc.join_script())
            self.assertIn("realm list", sc.join_script())

    def test_an_ipa_join_has_no_dns_to_set(self):
        files = sc.credentials("session", join=JOIN)["tmpfiles.extra"]
        self.assertIn("JOIN_KIND=ipa", files)
        self.assertNotIn("JOIN_DNS=", files)

    def gdm_checks(self, **extra):
        values = dict(GOOD)
        values.update(join_ok="yes", join_sssd="active",
                      join_user="qa:1388400003:/home/qa:/bin/sh",
                      join_home_before="missing", session_user="qa", session_uid="1388400003",
                      session_home="/home/qa", home_owner="1388400003:1388400003",
                      oddjobd="active")
        values.update(extra)
        return {c["check"]: c for c in sc.evaluate(values, PLAN, join_user="qa", gdm_user="qa")}

    def test_a_directory_session_passes(self):
        checks = self.gdm_checks()
        for name in ["the session is the directory user", "the login created the home for that user",
                     "oddjobd is active"]:
            self.assertTrue(checks[name]["pass"], checks[name])

    def test_a_local_session_is_not_a_directory_session(self):
        self.assertFalse(self.gdm_checks(session_user="deskos-qa")["the session is the directory user"]["pass"])

    def test_a_pre_existing_home_is_not_created_at_login(self):
        self.assertFalse(self.gdm_checks(join_home_before="present")["the login created the home for that user"]["pass"])

    def test_a_home_owned_by_another_uid_fails(self):
        self.assertFalse(self.gdm_checks(home_owner="0:0")["the login created the home for that user"]["pass"])

    def test_inactive_oddjobd_fails(self):
        self.assertFalse(self.gdm_checks(oddjobd="inactive")["oddjobd is active"]["pass"])

    def test_an_ad_session_may_report_the_short_name(self):
        # sssd can answer with the short name while GDM was configured with the
        # qualified one; it is the same account, resolved in the guest.
        checks = self.gdm_checks(session_user="qa", join_user="qa:10000:/home/qa:/bin/bash")
        self.assertTrue(checks["the session is the directory user"]["pass"], checks["the session is the directory user"])

    def test_an_ad_session_with_the_qualified_name_passes(self):
        checks = self.gdm_checks(session_user="qa@ad.example.com",
                                 join_user="qa@ad.example.com:10000:/home/qa:/bin/bash",
                                 home_owner="10000:10000")
        self.assertTrue(checks["the session is the directory user"]["pass"])
        self.assertTrue(checks["the login created the home for that user"]["pass"])

class SecretArgsTest(unittest.TestCase):
    def setUp(self):
        self.argv = sys.argv
        self.environ = dict(os.environ)
        os.environ.pop(sc.JOIN_PASSWORD_ENV, None)
        os.environ.pop(sc.GDM_PASSWORD_ENV, None)

    def tearDown(self):
        sys.argv = self.argv
        os.environ.clear()
        os.environ.update(self.environ)

    @staticmethod
    def smbios_texts(args):
        prefix = "type=11,value=io.systemd.credential.binary:"
        texts = []
        for i, arg in enumerate(args):
            if arg != "-smbios":
                continue
            payload = args[i + 1]
            if not payload.startswith(prefix):
                raise AssertionError(payload)
            name, b64 = payload[len(prefix):].split("=", 1)
            texts.append((name, base64.b64decode(b64).decode()))
        return texts

    def test_secret_credential_is_file_backed_and_not_in_qemu_args(self):
        secrets = {"join": "join-secret-value", "gdm": "gdm-secret-value"}
        join = dict(JOIN, password=secrets["join"], user_password=secrets["gdm"])
        creds = sc.credentials("session", join=join, gdm_user="qa", gdm_login=True)
        args, directory = sc.credential_args(creds)
        self.addCleanup(shutil.rmtree, directory, True)
        joined = " ".join(args)
        for value in secrets.values():
            self.assertNotIn(value, joined)
        smbios = self.smbios_texts(args)
        self.assertTrue(smbios)
        for name, text in smbios:
            for value in secrets.values():
                self.assertNotIn(value, text, name)
        fw = next(a for a in args if a.startswith("name=opt/io.systemd.credentials/tmpfiles.extra,file="))
        self.assertLessEqual(len(fw.split(",", 1)[0].removeprefix("name=")), 55)
        path = fw.split(",file=", 1)[1]
        self.assertEqual(os.path.dirname(path), directory)
        self.assertEqual(os.stat(directory).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), creds["tmpfiles.extra"])
        self.assertIn(f"JOIN_PASSWORD={secrets['join']}", creds["tmpfiles.extra"])
        self.assertIn(f"JOIN_USER_PASSWORD={secrets['gdm']}", creds["tmpfiles.extra"])

    def run_cli_error(self, args, env=None):
        sys.argv = ["sessioncheck.py", *args]
        os.environ.pop(sc.JOIN_PASSWORD_ENV, None)
        os.environ.pop(sc.GDM_PASSWORD_ENV, None)
        os.environ.update(env or {})
        with contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit) as caught:
                sc.main()
        self.assertEqual(caught.exception.code, 2)
        return err.getvalue()

    JOIN_ARGS = [
        "--mode", "journal", "--disk", "x", "--out", "y",
        "--join-domain", "idm.example.com", "--join-realm", "IDM.EXAMPLE.COM",
        "--join-server", "idm1.idm.example.com", "--join-principal", "admin",
        "--join-user", "qa",
    ]

    def test_missing_join_password_is_an_argparse_error(self):
        err = self.run_cli_error(self.JOIN_ARGS)
        self.assertIn("DESKOS_JOIN_PASSWORD", err)

    def test_newline_join_password_is_an_argparse_error(self):
        err = self.run_cli_error(self.JOIN_ARGS, {sc.JOIN_PASSWORD_ENV: "bad\nvalue"})
        self.assertIn("DESKOS_JOIN_PASSWORD", err)
        self.assertIn("newline", err)
        self.assertNotIn(sc.JOIN_PASSWORD_ENV, os.environ)

    def test_missing_gdm_password_is_an_argparse_error(self):
        err = self.run_cli_error(["--mode", "journal", "--disk", "x", "--out", "y", "--gdm-login"])
        self.assertIn("DESKOS_GDM_PASSWORD", err)

    def test_newline_gdm_password_is_an_argparse_error(self):
        err = self.run_cli_error(
            ["--mode", "journal", "--disk", "x", "--out", "y", "--gdm-login"],
            {sc.GDM_PASSWORD_ENV: "bad\rvalue"},
        )
        self.assertIn("DESKOS_GDM_PASSWORD", err)
        self.assertIn("newline", err)
        self.assertNotIn(sc.GDM_PASSWORD_ENV, os.environ)

    def test_invalid_join_combinations_are_argparse_errors(self):
        err = self.run_cli_error(
            ["--mode", "journal", "--disk", "x", "--out", "y",
             "--join-domain", "idm.example.com", "--join-user", "qa"],
            {sc.JOIN_PASSWORD_ENV: "secret"},
        )
        self.assertIn("go together", err)
        err = self.run_cli_error(
            self.JOIN_ARGS + ["--join-gdm", "--gdm-login"],
            {sc.JOIN_PASSWORD_ENV: "secret", sc.GDM_PASSWORD_ENV: "secret2"},
        )
        self.assertIn("alternatives", err)

    def test_main_reads_passwords_from_env_removes_them_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan_path = os.path.join(tmp, "plan.json")
            with open(plan_path, "w") as f:
                json.dump(PLAN, f)
            secrets = {"join": "join-secret-value", "gdm": "gdm-secret-value"}
            sys.argv = [
                "sessioncheck.py", "--mode", "session", "--offline",
                "--disk", "missing.qcow2", "--out", os.path.join(tmp, "out"),
                "--plan", plan_path,
                "--join-domain", "idm.example.com", "--join-realm", "IDM.EXAMPLE.COM",
                "--join-server", "idm1.idm.example.com", "--join-principal", "admin",
                "--join-user", "qa", "--gdm-login",
            ]
            os.environ[sc.JOIN_PASSWORD_ENV] = secrets["join"]
            os.environ[sc.GDM_PASSWORD_ENV] = secrets["gdm"]
            captured = {}
            old_run = sc.bootcheck.run

            def fake_run(args):
                captured["args"] = args
                captured["env"] = dict(os.environ)
                fw = next(a for a in args.extra_qemu
                          if a.startswith("name=opt/io.systemd.credentials/tmpfiles.extra,file="))
                path = fw.split(",file=", 1)[1]
                captured["credential_path"] = path
                with open(path, encoding="utf-8") as f:
                    captured["credential"] = f.read()
                self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
                self.assertEqual(os.stat(os.path.dirname(path)).st_mode & 0o777, 0o700)
                raise sc.bootcheck.HarnessError("stop before QEMU")

            sc.bootcheck.run = fake_run
            try:
                with contextlib.redirect_stderr(io.StringIO()):
                    rc = sc.main()
            finally:
                sc.bootcheck.run = old_run
            self.assertEqual(rc, 2)
            self.assertFalse(captured["credential_path"].startswith(os.path.join(tmp, "out")))
            self.assertNotIn(sc.JOIN_PASSWORD_ENV, os.environ)
            self.assertNotIn(sc.GDM_PASSWORD_ENV, os.environ)
            self.assertNotIn(sc.JOIN_PASSWORD_ENV, captured["env"])
            self.assertNotIn(sc.GDM_PASSWORD_ENV, captured["env"])
            joined = " ".join(captured["args"].extra_qemu)
            for value in secrets.values():
                self.assertNotIn(value, joined)
            for name, text in self.smbios_texts(captured["args"].extra_qemu):
                for value in secrets.values():
                    self.assertNotIn(value, text, name)
            self.assertIn(f"JOIN_PASSWORD={secrets['join']}", captured["credential"])
            self.assertIn(f"JOIN_USER_PASSWORD={secrets['gdm']}", captured["credential"])
            self.assertFalse(os.path.exists(captured["credential_path"]))
            self.assertFalse(os.path.exists(os.path.dirname(captured["credential_path"])))

    def test_an_online_interrupted_server_close_still_removes_the_credential(self):
        old_browser = sc.browser_fixture
        old_run = sc.bootcheck.run
        try:
            for interrupt in ("shutdown", "server_close"):
                with self.subTest(interrupt=interrupt), tempfile.TemporaryDirectory() as tmp:
                    plan_path = os.path.join(tmp, "plan.json")
                    with open(plan_path, "w") as f:
                        json.dump(PLAN, f)
                    sys.argv = [
                        "sessioncheck.py", "--mode", "session",
                        "--disk", "missing.qcow2", "--out", os.path.join(tmp, "out"),
                        "--plan", plan_path,
                    ]
                    os.environ.pop(sc.JOIN_PASSWORD_ENV, None)
                    os.environ.pop(sc.GDM_PASSWORD_ENV, None)

                    class FakeServer:
                        def __init__(self):
                            self.hits = []
                            self.shutdown_calls = 0
                            self.close_calls = 0

                        def shutdown(self):
                            self.shutdown_calls += 1
                            if interrupt == "shutdown":
                                raise KeyboardInterrupt

                        def server_close(self):
                            self.close_calls += 1
                            if interrupt == "server_close":
                                raise KeyboardInterrupt

                    server = FakeServer()
                    captured = {}

                    def fake_fixture():
                        return server, "http://10.0.2.2:8080/"

                    def fake_run(args):
                        captured["args"] = args
                        fw = next(a for a in args.extra_qemu
                                  if a.startswith("name=opt/io.systemd.credentials/tmpfiles.extra,file="))
                        path = fw.split(",file=", 1)[1]
                        captured["path"] = path
                        self.assertTrue(os.path.exists(path))
                        raise sc.bootcheck.HarnessError("stop before QEMU")

                    sc.browser_fixture = fake_fixture
                    sc.bootcheck.run = fake_run
                    with contextlib.redirect_stderr(io.StringIO()):
                        with self.assertRaises(KeyboardInterrupt):
                            sc.main()
                    self.assertEqual(server.shutdown_calls, 1)
                    self.assertEqual(server.close_calls, 1)
                    self.assertFalse(os.path.exists(captured["path"]))
                    self.assertFalse(os.path.exists(os.path.dirname(captured["path"])))
        finally:
            sc.browser_fixture = old_browser
            sc.bootcheck.run = old_run
